/* The Markdown of the answers as DOM nodes; HTML stays visible text. */

import { el } from "./common.js";
import { t } from "./i18n.js";

const PROTOCOLS = new Set(["http:", "https:", "mailto:", "tel:"]);
const INLINE =
  /\\([\\`*_{}[\]()#+\-.!|~>])|(`+)([\s\S]*?[^`])\2(?!`)|(!?)\[([^\]\n]*)\]\(\s*<?([^\s)>]+)>?(?:\s+"[^"\n]*")?\s*\)|(\*\*|__)(?=\S)([\s\S]*?\S)\7|(\*|_)(?=\S)([^\n]*?\S)\9|~~(?=\S)([^\n]*?\S)~~|(https?:\/\/[^\s<>"'`)\]]+[^\s<>"'`)\].,;:!?])/g;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const TABLE_RULE = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;

function link(address, content) {
  let url;
  try {
    url = new URL(address);
  } catch {
    return content;
  }
  if (!PROTOCOLS.has(url.protocol)) return content;
  const a = el("a", { href: url.href, title: url.href, target: "_blank", rel: "noopener noreferrer" });
  a.append(content);
  return a;
}

function inline(text, depth = 0) {
  const pieces = document.createDocumentFragment();
  if (depth > 5) {
    pieces.append(text);
    return pieces;
  }
  let from = 0;
  const rule = new RegExp(INLINE);
  for (let m = rule.exec(text); m; m = rule.exec(text)) {
    const mark = m[7] || m[9];
    // In "sensor.name_of_the_sensor" the underscore is not emphasis.
    if (mark?.[0] === "_") {
      const neighbours = (text[m.index - 1] ?? " ") + (text[rule.lastIndex] ?? " ");
      if (/[\p{L}\p{N}_]/u.test(neighbours)) {
        rule.lastIndex = m.index + mark.length;
        continue;
      }
    }
    pieces.append(text.slice(from, m.index));
    from = rule.lastIndex;
    if (m[1]) pieces.append(m[1]);
    else if (m[2]) pieces.append(el("code", {}, m[3].trim()));
    else if (m[6]) {
      // Remote images are never loaded on their own: they would reveal data to whoever hosts them.
      pieces.append(link(m[6], inline(m[5] || m[6], depth + 1)));
    } else if (m[7]) pieces.append(el("strong", {}, inline(m[8], depth + 1)));
    else if (m[9]) pieces.append(el("em", {}, inline(m[10], depth + 1)));
    else if (m[11]) pieces.append(el("s", {}, inline(m[11], depth + 1)));
    else pieces.append(link(m[12], document.createTextNode(m[12])));
  }
  pieces.append(text.slice(from));
  return pieces;
}

const indent = (line) => line.length - line.trimStart().length;

const cells = (line) =>
  line
    .trim()
    .replace(/^\||\|$/g, "")
    .split("|")
    .map((cell) => cell.trim());

export function markdown(text, depth = 0) {
  const output = document.createDocumentFragment();
  if (depth > 6) {
    output.append(text);
    return output;
  }
  const lines = text.replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n");
  let i = 0;
  const startsBlock = (n) =>
    /^\s*(`{3,}|~{3,}|#{1,6}\s|>)/.test(lines[n]) ||
    ITEM.test(lines[n]) ||
    RULE.test(lines[n]) ||
    (lines[n].includes("|") && TABLE_RULE.test(lines[n + 1] ?? ""));

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }
    const fence = line.match(/^\s*(`{3,}|~{3,})/);
    if (fence) {
      const code = [];
      for (i += 1; i < lines.length && !lines[i].trim().startsWith(fence[1]); i += 1) code.push(lines[i]);
      i += 1;
      output.append(el("pre", { tabindex: "0" }, el("code", {}, code.join("\n"))));
      continue;
    }
    const heading = line.match(/^\s*(#{1,6})\s+(.*?)\s*#*$/);
    if (heading) {
      output.append(el(`h${Math.min(heading[1].length + 2, 6)}`, {}, inline(heading[2])));
      i += 1;
      continue;
    }
    if (RULE.test(line)) {
      output.append(el("hr"));
      i += 1;
      continue;
    }
    if (/^\s*>/.test(line)) {
      const quote = [];
      for (; i < lines.length && /^\s*>/.test(lines[i]); i += 1) quote.push(lines[i].replace(/^\s*> ?/, ""));
      output.append(el("blockquote", {}, markdown(quote.join("\n"), depth + 1)));
      continue;
    }
    if (line.includes("|") && TABLE_RULE.test(lines[i + 1] ?? "")) {
      const header = cells(line);
      const body = el("tbody");
      for (i += 2; i < lines.length && lines[i].includes("|"); i += 1) {
        const values = cells(lines[i]);
        body.append(el("tr", {}, ...header.map((_, n) => el("td", {}, inline(values[n] ?? "")))));
      }
      const head = el("tr", {}, ...header.map((cell) => el("th", { scope: "col" }, inline(cell))));
      output.append(
        el(
          "div",
          { class: "table", tabindex: "0", role: "region", "aria-label": t("chat.table") },
          el("table", {}, el("thead", {}, head), body)
        )
      );
      continue;
    }
    const first = line.match(ITEM);
    if (first) {
      const base = first[1].length;
      const numbered = /\d/.test(first[2]);
      const start = parseInt(first[2], 10);
      const list = el(numbered ? "ol" : "ul", { start: numbered && start !== 1 ? start : null });
      while (i < lines.length) {
        const item = lines[i].match(ITEM);
        if (!item || Math.abs(item[1].length - base) > 1 || /\d/.test(item[2]) !== numbered) break;
        const inner = [item[3]];
        const margin = base + item[2].length + 1;
        for (i += 1; i < lines.length; i += 1) {
          if (!lines[i].trim()) {
            if (indent(lines[i + 1] ?? "") <= base + 1) break;
            inner.push("");
          } else if (indent(lines[i]) > base + 1) {
            inner.push(lines[i].slice(Math.min(margin, indent(lines[i]))));
          } else if (startsBlock(i)) break;
          else inner.push(lines[i]);
        }
        const node = el("li", {}, markdown(inner.join("\n"), depth + 1));
        // A short item does not need the margin of a paragraph.
        if (node.firstChild?.nodeName === "P") node.firstChild.replaceWith(...node.firstChild.childNodes);
        list.append(node);
        let next = i;
        while (next < lines.length && !lines[next].trim()) next += 1;
        if (ITEM.test(lines[next] ?? "")) i = next;
      }
      output.append(list);
      continue;
    }
    const paragraph = [line.trim()];
    for (i += 1; i < lines.length && lines[i].trim() && !startsBlock(i); i += 1) paragraph.push(lines[i].trim());
    output.append(el("p", {}, inline(paragraph.join("\n"))));
  }
  return output;
}
