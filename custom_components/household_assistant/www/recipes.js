/* The "Recipes" page: browse, read, write and correct the recipes without going through the chat. */

import { newChat, openPopup } from "./bar.js";
import {
  BASE_STYLE, DISPLAYABLE_IMAGE, IMAGE_TYPES, MAX_FILE, TEXT_STYLE, callJson, currentSettings, define, el, icon,
  iconButton, menuButton, navigate, signedUrl, uploadAttachment, useSettings,
} from "./common.js";
import { currentLanguage, setLocale, t } from "./i18n.js";

/** Address of the list; everything else is below it. */
const root = () => currentSettings().recipes_url ?? "/household-recipes";
const SUBPAGE = /^(?:\/(new)|\/(\d+)(\/edit)?)?\/?$/;
/** How often to check whether the answer left in progress is finished, and for how long. */
const ANSWER_CHECK_MS = 4000;
const ANSWER_LIMIT_MS = 5 * 60 * 1000;
const TIMES = ["prep", "cook", "total"];
/** A dash or list number at the start of a pasted line; "1.5 kg" stays whole. */
const LIST_MARK = /^\s*(?:[-*•–]|\d{1,2}[.)](?=\s))\s*/;

const STYLE = `
:host {
  /* The container of Home Assistant has no height: without this the whole page would scroll. */
  display: block; height: calc(100dvh - var(--safe-area-inset-top, 0px) - var(--safe-area-inset-bottom, 0px));
}
.app { height: 100%; display: grid; grid-template: auto minmax(0, 1fr) / minmax(0, 1fr); }
input, select { font: inherit; color: inherit; }
header {
  display: flex; flex-wrap: wrap; align-items: center; gap: 0 4px; min-height: var(--header-height, 56px); padding: 0 8px;
  background: var(--app-header-background-color, var(--accent));
  color: var(--app-header-text-color, #fff);
  border-bottom: var(--app-header-border-bottom, 1px solid var(--line));
}
header :focus-visible { outline-color: currentColor; outline-offset: -4px; }
h1 { flex: 1 0 auto; margin: 0 8px; font-size: 1.15em; font-weight: 400; line-height: 1.2; }
.new {
  margin-inline-start: auto; display: flex; align-items: center; gap: 6px; min-height: 44px; padding: 0 14px 0 10px;
  border: 1px solid currentColor; border-radius: 22px; background: none; font-weight: 500; white-space: nowrap;
}
.new svg { width: 20px; height: 20px; }
main { min-height: 0; position: relative; }
.view { height: 100%; overflow-y: auto; overscroll-behavior: contain; container-type: inline-size; }
.column { max-width: 1080px; margin: 0 auto; padding: 16px 16px 32px; }

.button {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px; min-height: 44px; padding: 0 18px;
  border: 1px solid color-mix(in srgb, var(--text) 55%, transparent); border-radius: 22px;
  background: none; font-weight: 500;
}
.button svg { width: 20px; height: 20px; }
.button:hover:not(:disabled) { background: color-mix(in srgb, var(--text) 8%, transparent); }
.button.filled { border-color: transparent; background: var(--text); color: var(--surface); }
.button.filled:hover:not(:disabled) { background: color-mix(in srgb, var(--text) 82%, var(--surface)); }
.button.danger, .button.danger:hover:not(:disabled) {
  border-color: transparent; background: color-mix(in srgb, var(--error) 80%, #000); color: #fff;
}

.field, .line input, .line textarea {
  width: 100%; min-height: 44px; padding: 10px 12px; border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--text) 45%, transparent);
  background: var(--surface); line-height: 22px;
}
textarea.field, .line textarea { display: block; resize: vertical; field-sizing: content; }
.field::placeholder, .line ::placeholder { color: var(--muted); opacity: 1; }
[aria-invalid="true"] { border-color: var(--error) !important; border-width: 2px !important; }

/* List */
.search { max-width: 560px; }
.filters { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 0; padding: 0; list-style: none; }
.filter {
  min-height: 44px; padding: 0 16px; border: 1px solid var(--line); border-radius: 22px; background: var(--surface);
}
.filter[aria-pressed="true"] {
  border-color: var(--accent); background: color-mix(in srgb, var(--accent) 22%, var(--surface)); font-weight: 500;
}
.count { margin: 12px 0 8px; font-size: .85em; color: var(--muted); }
.cards {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr)); gap: 12px;
  margin: 0; padding: 0; list-style: none;
}
.card {
  display: flex; flex-direction: column; width: 100%; height: 100%; padding: 0; overflow: hidden; text-align: start;
  border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--line));
  border-radius: var(--ha-card-border-radius, 12px); background: var(--ha-card-background, var(--surface));
}
.card:hover { border-color: var(--accent); }
.card:focus-visible { outline-offset: -3px; }
.card .picture { width: 100%; aspect-ratio: 16 / 9; }
.card strong { padding: 10px 14px 2px; font-size: 1em; font-weight: 500; line-height: 1.3; overflow-wrap: anywhere; }
.card small { padding: 0 14px 12px; font-size: .85em; color: var(--muted); }
.picture {
  display: grid; grid-template: minmax(0, 1fr) / minmax(0, 1fr); place-items: center; overflow: hidden;
  background: color-mix(in srgb, var(--text) 7%, var(--surface)); color: color-mix(in srgb, var(--text) 28%, transparent);
}
.picture svg { width: 40px; height: 40px; }
/* Compact rows on a phone: many are visible without scrolling. */
@container (max-width: 520px) {
  .cards { gap: 8px; }
  .card { display: grid; grid-template: 1fr auto auto 1fr / 96px minmax(0, 1fr); min-height: 88px; }
  .card .picture { grid-area: 1 / 1 / -1 / 2; height: 100%; aspect-ratio: auto; }
  .card strong { grid-area: 2 / 2; padding-top: 8px; }
  .card small { grid-area: 3 / 2; padding-bottom: 8px; }
}
.picture img { width: 100%; height: 100%; object-fit: cover; }
.picture:has(img.loaded) svg { display: none; }
.picture img:not(.loaded) { position: absolute; width: 1px; height: 1px; opacity: 0; }
.state { max-width: 46ch; margin: 48px auto; text-align: center; }
.state h2 { margin: 0 0 8px; font-size: 1.4em; font-weight: 400; line-height: 1.25; }
.state p { margin: 0 0 20px; color: var(--muted); }
.state .choices { justify-content: center; }
.choices { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; }

/* One recipe */
.head { display: grid; gap: 16px; }
.head .picture { aspect-ratio: 4 / 3; max-height: 420px; width: 100%; border-radius: var(--ha-card-border-radius, 12px); }
.head h2 { margin: 0 0 8px; font-size: clamp(1.5em, 5cqi, 2.1em); font-weight: 400; line-height: 1.15; overflow-wrap: anywhere; }
.head p { margin: 0 0 12px; white-space: pre-line; overflow-wrap: anywhere; }
.facts { display: flex; flex-wrap: wrap; gap: 4px 24px; margin: 0 0 12px; }
.facts dt { font-size: .85em; color: var(--muted); }
.facts dd { margin: 0; font-weight: 500; }
.actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 4px; }
.body { display: grid; gap: 8px 40px; margin-top: 16px; align-items: start; }
.body section { min-width: 0; }
h3 { margin: 16px 0 8px; font-size: 1.15em; font-weight: 500; line-height: 1.3; }
.ticks, .steps, .plain { margin: 0; padding: 0; list-style: none; overflow-wrap: anywhere; }
.ticks label { display: flex; align-items: flex-start; gap: 12px; min-height: 44px; padding: 10px 0; border-bottom: 1px solid var(--line); cursor: pointer; }
.ticks input { flex: none; width: 22px; height: 22px; margin: 1px 0 0; accent-color: var(--accent); }
.ticks input:checked + span { color: var(--muted); text-decoration: line-through; }
.steps { counter-reset: step; }
.steps li { counter-increment: step; display: grid; grid-template-columns: 36px minmax(0, 1fr); gap: 12px; margin-bottom: 20px; font-size: 1.1em; line-height: 1.55; }
.steps li::before {
  content: counter(step); display: grid; place-items: center; width: 36px; height: 36px; border-radius: 50%;
  background: color-mix(in srgb, var(--accent) 22%, var(--surface)); font-size: .9em; font-weight: 700;
}
.steps li span { white-space: pre-line; padding-top: 3px; }
.plain li { padding: 6px 0; border-bottom: 1px solid var(--line); }
.notes { margin: 0; white-space: pre-line; overflow-wrap: anywhere; }
.body a, .source { overflow-wrap: anywhere; }
a { color: inherit; text-decoration-color: var(--accent); text-decoration-thickness: 2px; text-underline-offset: 3px; }
.attachments { display: flex; flex-wrap: wrap; gap: 8px; margin: 0; padding: 0; list-style: none; }
.attachments a {
  display: flex; align-items: center; gap: 8px; max-width: 100%; min-height: 44px; padding: 4px 12px 4px 8px;
  border: 1px solid var(--line); border-radius: 6px; background: var(--surface); text-decoration: none; overflow: hidden;
}
.attachments a:has(img) { padding: 0; }
.attachments img { display: block; width: 168px; height: 126px; object-fit: cover; }
@container (min-width: 760px) {
  .head.with-photo { grid-template-columns: minmax(0, 2fr) minmax(0, 3fr); align-items: start; gap: 28px; }
  .body { grid-template-columns: minmax(240px, 1fr) minmax(0, 2fr); }
  /* The ingredients stay in sight while the steps scroll. */
  .body .stays {
    position: sticky; top: 0; max-height: calc(100dvh - var(--header-height, 56px) - 16px);
    overflow-y: auto; padding-bottom: 8px;
  }
}

/* Form */
.form { max-width: 760px; padding-bottom: 0; }
.entry { margin: 0 0 16px; }
.entry > label, .entry > .label, fieldset > legend { display: block; margin: 0 0 4px; padding: 0; font-weight: 500; }
fieldset { margin: 0 0 20px; padding: 0; border: 0; min-width: 0; }
fieldset > legend { font-size: 1.05em; margin-bottom: 8px; }
.help { margin: 0 0 8px; font-size: .85em; color: var(--muted); }
.field-error { margin: 4px 0 0; font-size: .85em; }
.field-error::before, .failure::before { content: "! "; font-weight: 700; color: var(--error); }
.failure { margin: 0; }
.triple { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 0 12px; }
.lines { display: grid; gap: 8px; margin: 0 0 8px; padding: 0; list-style: none; }
.line { display: grid; grid-template-columns: minmax(0, 1fr) repeat(3, 44px); align-items: start; }
.line svg { width: 20px; height: 20px; }
.line textarea { min-height: 66px; }
@container (max-width: 480px) {
  /* The field takes the whole width, the three buttons go below on the right. */
  .line :is(input, textarea) { grid-column: 1 / -1; }
  .line .up { grid-column: 2; }
}
.form-photo { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.form-photo .picture { width: 160px; height: 120px; border-radius: 8px; }
.notice {
  margin: 0 0 16px; padding: 12px 14px; border: 1px solid var(--line); border-radius: 8px;
  background: color-mix(in srgb, var(--error) 14%, var(--surface));
}
.notice p { margin: 0 0 12px; }
.notice .choices { justify-content: flex-start; }
.save-bar {
  position: sticky; bottom: 0; margin: 0 -16px; padding: 10px 16px;
  border-top: 1px solid var(--line); background: var(--surface);
}
.save-bar .failure { margin-bottom: 8px; }

/* Dialogs and messages */
dialog {
  width: min(420px, calc(100vw - 32px)); padding: 24px; border: 0; border-radius: 20px;
  background: var(--surface); color: var(--text);
}
dialog::backdrop { background: rgb(0 0 0 / .5); }
dialog h2 { margin: 0 0 12px; font-size: 1.05em; font-weight: 500; line-height: 1.3; }
dialog p { margin: 0 0 24px; }
.ways { display: grid; gap: 8px; margin-bottom: 16px; }
.ways .button { justify-content: flex-start; min-height: 52px; border-radius: 12px; }
dialog form { display: grid; gap: 8px; margin-bottom: 16px; }
.toast {
  position: absolute; left: 12px; right: 12px; bottom: 12px; display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px;
  max-width: 520px; margin: 0 auto; padding: 8px 8px 8px 16px; border-radius: 12px;
  background: var(--text); color: var(--surface); box-shadow: 0 4px 16px rgb(0 0 0 / .35);
}
.toast p { flex: 1 1 180px; margin: 0; }
.toast .button { border-color: currentColor; }
.toast :focus-visible { outline-color: var(--surface); }
`;

const plain = (text) => String(text ?? "").normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();

const isEmpty = (v) =>
  v === undefined || v === null || v === "" || (typeof v === "object" && !Object.keys(v).length);

/** Drops the empty fields. */
const onlyFilled = (object) => Object.fromEntries(Object.entries(object).filter(([, v]) => !isEmpty(v)));

const toList = (v) => [v ?? []].flat().filter(Boolean);

function webAddress(text) {
  try {
    const url = new URL(text);
    return ["http:", "https:"].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

const button = (text, onclick, className = "", iconName = null) =>
  el(
    "button",
    { type: "button", class: `button ${className}`, onclick },
    iconName ? icon(iconName) : null,
    text
  );

/** Lines of text, one per field: add, remove, move, paste many. `kind` is "ingredient", "step" or "tool". */
class Lines {
  constructor({ kind, title, long, limit, announce }) {
    Object.assign(this, { kind, long, limit, announce });
    this.list = el("ol", { class: "lines" });
    this.error = el("p", { class: "field-error", id: `error-${kind}`, hidden: true });
    this.node = el(
      "fieldset",
      {},
      el("legend", {}, title),
      this.list,
      button(t(`recipes.add_${kind}`), () => this._field(this._add("")).focus(), "", "add"),
      this.error
    );
  }

  set(values) {
    this.list.replaceChildren();
    for (const value of values?.length ? values : [""]) this._add(value);
  }

  values() {
    return [...this.list.children].map((line) => this._field(line).value.trim()).filter(Boolean);
  }

  first() {
    return this._field(this.list.firstElementChild);
  }

  report(text) {
    this.error.hidden = !text;
    this.error.textContent = text ?? "";
    markInvalid(this.first(), text && this.error);
  }

  _field(line) {
    return line.querySelector("input, textarea");
  }

  _add(value, before = null) {
    const field = el(this.long ? "textarea" : "input", {
      maxlength: String(this.limit),
      placeholder: t(`recipes.${this.kind}_example`),
      enterkeyhint: "next",
      rows: this.long ? "2" : null,
      oninput: () => {
        if (!this.error.hidden && field.value.trim()) this.report(null);
      },
      onkeydown: (e) => {
        // Enter goes to the next line; Shift+Enter breaks the line inside a step.
        if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
        e.preventDefault();
        if (e.repeat) return;
        const next = line.nextElementSibling;
        this._field(next && !this._field(next).value ? next : this._add("", next)).focus();
      },
      onpaste: (e) => this._paste(e, line, field),
    });
    field.value = value;
    const line = el(
      "li",
      { class: "line" },
      field,
      iconButton("up", "", () => this._move(line, -1), "up"),
      iconButton("down", "", () => this._move(line, 1), "down"),
      iconButton("delete", "", () => this._remove(line), "remove")
    );
    this.list.insertBefore(line, before);
    this._number();
    return line;
  }

  /** Labels with the number of the line, and arrows off at the ends. */
  _number() {
    const lines = [...this.list.children];
    lines.forEach((line, i) => {
      const n = i + 1;
      this._field(line).setAttribute("aria-label", t(`recipes.${this.kind}_n`, { n }));
      for (const [action, off] of [["up", i === 0], ["down", i === lines.length - 1], ["remove", false]]) {
        const b = line.querySelector(`.${action}`);
        const label = t(`recipes.${this.kind}_${action}`, { n });
        b.setAttribute("aria-label", label);
        b.title = label;
        b.disabled = off;
      }
    });
  }

  _move(line, direction) {
    const active = line.getRootNode().activeElement;
    if (direction < 0) this.list.insertBefore(line, line.previousElementSibling);
    else this.list.insertBefore(line.nextElementSibling, line);
    this._number();
    // The moved line loses the focus: it goes back to the same button, or to the one still on.
    const same = line.contains(active) ? active : line.querySelector(direction < 0 ? ".up" : ".down");
    (same.disabled ? line.querySelector(direction < 0 ? ".down" : ".up") : same).focus();
    this.announce(t("recipes.moved", { n: [...this.list.children].indexOf(line) + 1 }));
  }

  _remove(line) {
    const near = line.nextElementSibling ?? line.previousElementSibling;
    if (near) {
      line.remove();
      this._number();
      this._field(near).focus();
    } else {
      this._field(line).value = "";
      this._field(line).focus();
    }
  }

  _paste(e, line, field) {
    const lines = (e.clipboardData?.getData("text/plain") ?? "")
      .split(/\r?\n/)
      .map((text) => text.replace(LIST_MARK, "").trim())
      .filter(Boolean);
    if (lines.length < 2) return;
    e.preventDefault();
    const tail = field.value.slice(field.selectionEnd);
    lines[0] = field.value.slice(0, field.selectionStart) + lines[0];
    lines[lines.length - 1] += tail;
    field.value = lines[0];
    const next = line.nextElementSibling;
    let last = line;
    for (const text of lines.slice(1)) last = this._add(text, next);
    this._field(last).focus();
    this.announce(t("recipes.pasted", { count: lines.length }));
  }
}

/** Links a field to its error, or removes the mark. */
function markInvalid(field, error) {
  if (error) {
    field.setAttribute("aria-invalid", "true");
    field.setAttribute("aria-describedby", error.id);
  } else {
    field.removeAttribute("aria-invalid");
    field.removeAttribute("aria-describedby");
  }
}

class RecipesPanel extends HTMLElement {
  constructor() {
    super();
    this._active = false;
    this._recipes = null;
    this._category = "";
    this._signed = new Map();
    this._path = null;
    this._round = 0;
    this._scroll = 0;
    this._arrive = this._arrive.bind(this);
    this._onBack = (e) => {
      const open = [this._ways, this._question].find((dialog) => dialog.open);
      if (open && !history.state?.recipesDialog) open.close();
      this._arrive(e);
    };
    this._beforeLeaving = (e) => {
      if (this._dirty) e.preventDefault();
    };
    this._onVisible = () => {
      if (document.visibilityState !== "visible") return;
      this._keepAwake();
      if (this._view === "list") this._loadList();
    };
    this.attachShadow({ mode: "open" });
  }

  /* ----- Properties set by Home Assistant ----- */

  set hass(hass) {
    const before = this._hass;
    this._hass = hass;
    setLocale(hass);
    // A new language waits for unsaved changes and open questions: one of the next `hass` finds them finished.
    if (this._language !== currentLanguage() && !this._dirty && !this._ways?.open && !this._question?.open) {
      this._build();
      // The page shown was in the previous language.
      this._path = null;
      if (before) this._start();
    }
    if (this._popup) this._popup.hass = hass;
    if (!before) this._start();
    if (before?.themes?.darkMode !== hass.themes?.darkMode) {
      this.style.colorScheme = hass.themes?.darkMode ? "dark" : "light";
    }
    if (before?.dockedSidebar !== hass.dockedSidebar) this._showMenu();
    if (before?.connected === false && hass.connected && this._view === "list") this._loadList();
  }

  get hass() {
    return this._hass;
  }

  set narrow(narrow) {
    this._narrow = narrow;
    this._showMenu();
  }

  set panel(panel) {
    useSettings(panel?.config);
  }

  set route(route) {
    if (this._active) this._arrive();
  }

  connectedCallback() {
    this._active = true;
    this._start();
  }

  disconnectedCallback() {
    this._active = false;
    window.removeEventListener("popstate", this._onBack);
    window.removeEventListener("location-changed", this._arrive);
    window.removeEventListener("beforeunload", this._beforeLeaving);
    document.removeEventListener("visibilitychange", this._onVisible);
    for (const dialog of [this._ways, this._question]) dialog?.close();
    clearTimeout(this._waitTimer);
    this._allowSleep();
  }

  _start() {
    if (!this._active || !this._hass) return;
    window.addEventListener("popstate", this._onBack);
    window.addEventListener("location-changed", this._arrive);
    window.addEventListener("beforeunload", this._beforeLeaving);
    document.addEventListener("visibilitychange", this._onVisible);
    // Coming back to the page one finds what was there; an open form is not read again.
    if (this._path === location.pathname) {
      this._keepAwake();
      if (this._view === "list") this._loadList();
    } else {
      this._path = null;
      this._form = null;
      this._arrive();
    }
  }

  /* ----- Structure ----- */

  /** With the first `hass`, and again if the person changes language. */
  _build() {
    this._language = currentLanguage();
    this._menu = menuButton(this);
    this._back = iconButton("back", t("recipes.back"), () => this._backTo(this._above()));
    this._title = el("h1", {}, t("recipes.title"));
    this._new = el(
      "button",
      { type: "button", class: "new", "aria-haspopup": "dialog", onclick: () => this._chooseWay() },
      icon("add"),
      t("recipes.new")
    );
    this._editButton = iconButton("edit", t("recipes.edit_this"), () => this._go(`${root()}/${this._recipe.id}/edit`));
    this._deleteButton = iconButton("delete", t("recipes.delete_this"), () => this._delete());

    this._search = el("input", {
      type: "search", class: "field search", placeholder: t("recipes.search_placeholder"),
      "aria-label": t("recipes.search"), autocomplete: "off", enterkeyhint: "search",
      oninput: () => this._showCards(),
    });
    this._filters = el("ul", { class: "filters", "aria-label": t("recipes.categories"), hidden: true });
    this._count = el("p", { class: "count", role: "status" });
    this._cards = el("ul", { class: "cards", "aria-label": t("recipes.title") });
    this._listState = el("div", { class: "state" });
    this._listView = el(
      "div",
      { class: "view" },
      el("div", { class: "column" }, this._search, this._filters, this._count, this._listState, this._cards)
    );
    this._recipeView = el("div", { class: "view", tabindex: "-1", hidden: true });
    this._formView = el("div", { class: "view", hidden: true });

    this._status = el("div", { class: "visually-hidden", role: "status" });
    this._toast = el("div", { class: "toast", hidden: true });
    this._question = el("dialog", {
      role: "alertdialog", "aria-labelledby": "question-title", "aria-describedby": "question-text",
    });
    this._ways = el("dialog", {
      "aria-labelledby": "ways-title",
      onclick: (e) => e.target === this._ways && this._ways.close(),
    });

    this.shadowRoot.replaceChildren(
      el("style", {}, BASE_STYLE + TEXT_STYLE + STYLE),
      el(
        "div",
        { class: "app" },
        el("header", {}, this._menu, this._back, this._title, this._new, this._editButton, this._deleteButton),
        el("main", {}, this._listView, this._recipeView, this._formView, this._toast)
      ),
      this._ways,
      this._question,
      this._status
    );
    this._showView("list");
  }

  _showMenu() {
    if (!this._menu) return;
    const needed = this._narrow || this._hass.dockedSidebar === "always_hidden";
    this._menu.hidden = !needed || this._view !== "list";
  }

  _showView(view) {
    if (this._view === "list" && view !== "list") this._scroll = this._listView.scrollTop;
    this._view = view;
    this._listView.hidden = view !== "list";
    this._recipeView.hidden = view !== "recipe";
    this._formView.hidden = view !== "form";
    // Above the form it would cover "Save".
    if (view === "form") this._toast.hidden = true;
    this._back.hidden = view === "list";
    this._new.hidden = view !== "list";
    this._editButton.hidden = this._deleteButton.hidden = true;
    if (view === "list") this._title.textContent = t("recipes.title");
    this._showMenu();
  }

  _announce(text) {
    this._status.textContent = text;
  }

  /* ----- Addresses ----- */

  get _dirty() {
    return Boolean(this._form && this._form.snapshot() !== this._form.start);
  }

  /** The part of the address below the list, or null in another page. */
  _subpage(path = location.pathname) {
    const base = root();
    return path === base || path.startsWith(`${base}/`) ? path.slice(base.length) : null;
  }

  /** Goes to an address of the page and remembers that "back" leads to one of its pages. */
  _go(path) {
    navigate(path);
    history.replaceState({ ...history.state, recipesInside: true }, "");
  }

  /** The page above the one shown. */
  _above() {
    const [, , id, edit] = this._subpage()?.match(SUBPAGE) ?? [];
    return edit ? `${root()}/${id}` : root();
  }

  _backTo(path) {
    if (history.state?.recipesInside) history.back();
    else navigate(path, true);
  }

  async _arrive(event) {
    const path = location.pathname;
    if (!this._hass || path === this._path) return;
    if (this._dirty) {
      // The address has already changed (back, sidebar): the one of the form is put back, then we ask.
      const back = event?.type === "popstate";
      if (back) this._go(this._path);
      else {
        // At once, so that Home Assistant does not change page; then the extra entry is removed.
        navigate(this._path, true);
        if (!event?.detail?.replace) {
          await new Promise((done) => {
            window.addEventListener("popstate", done, { once: true });
            history.back();
          });
        }
      }
      if (this._question.open || !(await this._askToLeave())) return;
      this._form = null;
      if (back) history.back();
      else navigate(path);
      return;
    }
    const subpage = this._subpage(path);
    if (subpage === null) {
      this._allowSleep();
      return;
    }
    this._path = path;
    this._round += 1;
    this._form = null;
    this._allowSleep();
    const [, isNew, id, edit] = subpage.match(SUBPAGE) ?? [];
    if (isNew) this._openForm(null);
    else if (edit) this._read(Number(id), "form");
    else if (id) this._read(Number(id), "recipe");
    else {
      this._recipe = null;
      this._showView("list");
      this._listView.scrollTop = this._scroll;
      this._showCards();
      this._loadList();
    }
  }

  /* ----- Dialogs: "back" on a phone closes only that one ----- */

  _openDialog(dialog) {
    dialog.returnValue = "";
    dialog.showModal();
    history.pushState({ ...history.state, recipesDialog: true }, "");
    return new Promise((resolve) => {
      dialog.addEventListener(
        "close",
        () => {
          const end = () => resolve(dialog.returnValue);
          if (!history.state?.recipesDialog) return end();
          // Only afterwards one can navigate or open something else without mixing them up.
          window.addEventListener("popstate", end, { once: true });
          history.back();
        },
        { once: true }
      );
    });
  }

  async _ask(title, text, no, yes) {
    const choice = (label, className, value) => button(label, () => this._question.close(value), className);
    this._question.replaceChildren(
      el("h2", { id: "question-title" }, title),
      el("p", { id: "question-text" }, text),
      el("div", { class: "choices" }, choice(no, "", ""), choice(yes, "danger", "yes"))
    );
    return (await this._openDialog(this._question)) === "yes";
  }

  _askToLeave() {
    return this._ask(
      t("recipes.leave_question"),
      t("recipes.leave_text"),
      t("recipes.leave_no"),
      t("recipes.leave_yes")
    );
  }

  /* ----- List ----- */

  async _loadList() {
    const request = (this._listRequest = (this._listRequest ?? 0) + 1);
    this._failure = null;
    if (!this._recipes) this._showCards();
    try {
      const { recipes } = await callJson(this._hass, "/recipes");
      if (request !== this._listRequest) return;
      this._recipes = recipes;
    } catch (error) {
      if (request !== this._listRequest) return;
      this._failure = error.message;
    }
    this._showCards();
  }

  _categories() {
    const seen = new Map();
    for (const { category } of this._recipes ?? []) {
      if (category) seen.set(plain(category), category);
    }
    return [...seen].sort(([a], [b]) => a.localeCompare(b, currentLanguage()));
  }

  _showFilters() {
    const categories = this._categories();
    this._filters.hidden = categories.length < 2;
    if (this._filters.hidden || !categories.some(([key]) => key === this._category)) this._category = "";
    const active = this.shadowRoot.activeElement?.dataset?.category;
    this._filters.replaceChildren(
      ...[["", t("recipes.all_categories")], ...categories].map(([key, name]) =>
        el(
          "li",
          {},
          el(
            "button",
            {
              type: "button", class: "filter", "data-category": key,
              "aria-pressed": String(key === this._category),
              onclick: () => {
                this._category = key;
                this._showCards();
              },
            },
            name
          )
        )
      )
    );
    if (active !== undefined) {
      [...this._filters.querySelectorAll("button")].find((b) => b.dataset.category === active)?.focus();
    }
  }

  _showCards() {
    const all = this._recipes;
    this._search.hidden = !all?.length;
    this._showFilters();
    const words = plain(this._search.value).split(/\s+/).filter(Boolean);
    const found = (all ?? []).filter((r) => {
      if (this._category && plain(r.category) !== this._category) return false;
      const where = plain([r.title, r.category, ...toList(r.ingredients), ...toList(r.keywords)].join("\n"));
      return words.every((word) => where.includes(word));
    });
    const scroll = this._listView.scrollTop;
    const active = this.shadowRoot.activeElement?.dataset?.recipe;
    this._cards.replaceChildren(...found.map((r) => el("li", {}, this._card(r))));
    if (active) this._cards.querySelector(`[data-recipe="${Number(active)}"]`)?.focus({ preventScroll: true });
    this._listView.scrollTop = scroll;
    const filtered = words.length || this._category;
    this._count.textContent = all?.length && !this._failure
      ? t(filtered ? "recipes.count_filtered" : "recipes.count", { count: found.length, total: all.length })
      : "";

    let state = [];
    if (this._failure) {
      state = [
        el("p", { role: "alert" }, this._failure),
        button(t("common.retry"), () => this._loadList()),
      ];
    } else if (!all) {
      state = [el("p", { role: "status" }, t("recipes.loading_list"))];
    } else if (!all.length) {
      state = [
        el("h2", {}, t("recipes.none_title")),
        el("p", {}, t("recipes.none_text")),
        el("div", { class: "choices" }, button(t("recipes.add_first"), () => this._chooseWay(), "filled", "add")),
      ];
    } else if (!found.length) {
      state = [el("p", {}, t("recipes.no_match"))];
    }
    this._listState.hidden = !state.length;
    this._listState.replaceChildren(...state);
  }

  _card(r) {
    const servings = /^\d+$/.test(r.servings) ? t("recipes.servings_count", { count: Number(r.servings) }) : r.servings;
    const below = [r.times?.total, servings].filter(Boolean).join(" · ");
    return el(
      "button",
      { type: "button", class: "card", "data-recipe": r.id, onclick: () => this._go(`${root()}/${Number(r.id)}`) },
      this._picture(r.photo),
      el("strong", {}, r.title),
      below ? el("small", {}, below) : null
    );
  }

  /** A frame with the photo; without one, or if it does not arrive, the chef's hat stays. */
  _picture(id, alt = "") {
    const frame = el("span", { class: "picture" }, icon("chef"));
    if (!id) return frame;
    signedUrl(this._signed, this._hass, `/attachments/${Number(id)}`).then((url) => {
      if (!url) return;
      const img = el("img", { alt, decoding: "async" });
      img.addEventListener("load", () => img.classList.add("loaded"), { once: true });
      img.addEventListener("error", () => img.remove(), { once: true });
      img.src = url;
      frame.append(img);
    });
    return frame;
  }

  /* ----- One recipe ----- */

  async _read(id, view) {
    const round = this._round;
    const container = view === "recipe" ? this._recipeView : this._formView;
    // Coming back from the form one sees the previous version at once, then the updated one.
    const ready = view === "recipe" && this._recipe?.id === id ? this._recipe : null;
    this._showView(view);
    this._title.textContent = t(view === "recipe" ? "recipes.recipe" : "recipes.edit");
    if (ready) this._showRecipe(ready);
    else {
      container.replaceChildren(el("div", { class: "state" }, el("p", { role: "status" }, t("recipes.loading"))));
    }
    let recipe;
    try {
      recipe = await callJson(this._hass, `/recipes/${id}`);
    } catch (error) {
      if (round !== this._round) return;
      const gone = error.code === "not_found";
      container.replaceChildren(
        el(
          "div",
          { class: "state" },
          el("h2", {}, t(gone ? "recipes.gone_title" : "recipes.cannot_open")),
          el("p", { role: "alert" }, gone ? t("recipes.gone_text") : error.message),
          el(
            "div",
            { class: "choices" },
            gone ? null : button(t("common.retry"), () => this._read(id, view)),
            button(t("recipes.see_all"), () => navigate(root(), true))
          )
        )
      );
      this._editButton.hidden = this._deleteButton.hidden = true;
      return;
    }
    if (round !== this._round) return;
    this._recipe = recipe;
    if (view === "form") this._openForm(recipe);
    else if (!ready || ready.version !== recipe.version) this._showRecipe(recipe);
    if (view === "recipe") this._keepAwake();
  }

  _showRecipe(r) {
    const data = r.data ?? {};
    const facts = [
      ["servings", data.servings],
      ...TIMES.map((key) => [`time_${key}`, data.times?.[key]]),
      ["category", data.category],
      ["cuisine", data.cuisine],
      ["diet", toList(data.diet).join(", ")],
      ["author", data.author],
    ].filter(([, value]) => value);
    const section = (title, content) => (content ? [el("h3", {}, t(title)), content] : []);
    const list = (lines) =>
      lines.length ? el("ul", { class: "plain" }, ...lines.map((text) => el("li", {}, text))) : null;
    const source = data.source && webAddress(data.source);
    const others = (r.attachments ?? []).filter((a) => a.id !== r.photo);
    this._title.textContent = t("recipes.recipe");
    this._editButton.hidden = this._deleteButton.hidden = false;
    this._recipeView.replaceChildren(
      el(
        "article",
        { class: "column" },
        el(
          "div",
          { class: r.photo ? "head with-photo" : "head" },
          r.photo ? this._picture(r.photo, t("recipes.photo_of", { title: r.title })) : null,
          el(
            "div",
            {},
            el("h2", {}, r.title),
            r.description ? el("p", {}, r.description) : null,
            facts.length
              ? el(
                  "dl",
                  { class: "facts" },
                  ...facts.map(([name, value]) =>
                    el("div", {}, el("dt", {}, t(`recipes.${name}`)), el("dd", {}, value))
                  )
                )
              : null,
            el("div", { class: "actions" }, button(t("recipes.ask"), () => this._askAssistant(r), "", "send"))
          )
        ),
        el(
          "div",
          { class: "body" },
          el(
            "section",
            { class: "stays", "aria-label": t("recipes.ingredients_and_tools"), tabindex: "0" },
            el("h3", {}, t("recipes.ingredients")),
            el(
              "ul",
              { class: "ticks" },
              ...toList(data.ingredients).map((text) =>
                el("li", {}, el("label", {}, el("input", { type: "checkbox" }), el("span", {}, text)))
              )
            ),
            ...section("recipes.tools", list(toList(data.tools)))
          ),
          el(
            "section",
            { "aria-label": t("recipes.method") },
            el("h3", {}, t("recipes.method")),
            el("ol", { class: "steps" }, ...toList(data.steps).map((text) => el("li", {}, el("span", {}, text)))),
            ...section("recipes.notes", r.notes ? el("p", { class: "notes" }, r.notes) : null),
            ...section(
              "recipes.nutrition",
              list(Object.entries(data.nutrition ?? {}).filter(([, v]) => v).map(([name, v]) => `${name}: ${v}`))
            ),
            ...section(
              "recipes.source",
              data.source
                ? el(
                    "p",
                    { class: "source" },
                    source
                      ? el("a", { href: source, target: "_blank", rel: "noopener noreferrer" }, data.source)
                      : data.source
                  )
                : null
            ),
            ...section(
              "recipes.originals",
              others.length
                ? el("ul", { class: "attachments" }, ...others.map((a) => el("li", {}, this._attachment(a))))
                : null
            )
          )
        )
      )
    );
    this._recipeView.scrollTop = 0;
  }

  _attachment(attachment) {
    const node = el("a", { target: "_blank", rel: "noopener" }, icon("file"), el("span", {}, attachment.name));
    signedUrl(this._signed, this._hass, `/attachments/${Number(attachment.id)}`).then((url) => {
      if (!url) return;
      node.href = url;
      if (!DISPLAYABLE_IMAGE.test(attachment.mime)) return;
      const img = el("img", { alt: attachment.name, width: "168", height: "126" });
      img.addEventListener("load", () => node.replaceChildren(img), { once: true });
      img.src = url;
    });
    return node;
  }

  /* ----- Screen on while cooking ----- */

  async _keepAwake() {
    if (this._view !== "recipe" || !this._active || !navigator.wakeLock) return;
    if (this._lock && !this._lock.released) return;
    if (this._lockRequested) return;
    this._lockRequested = true;
    try {
      this._lock = await navigator.wakeLock.request("screen");
    } catch {
      // Low battery or hidden page: one cooks all the same.
    }
    this._lockRequested = false;
    if (this._view !== "recipe" || !this._active) this._allowSleep();
  }

  _allowSleep() {
    this._lock?.release().catch(() => {});
    this._lock = null;
  }

  /* ----- Deletion ----- */

  async _delete() {
    const { id, title } = this._recipe;
    const sure = await this._ask(
      t("recipes.delete_question"),
      t("recipes.delete_text", { title }),
      t("common.cancel"),
      t("common.delete")
    );
    if (!sure) return;
    let operation;
    try {
      operation = (await callJson(this._hass, `/recipes/${id}`, "DELETE")).operation_id;
    } catch (error) {
      this._tell(error.message);
      return;
    }
    this._recipes = this._recipes?.filter((r) => r.id !== id) ?? null;
    this._recipe = null;
    this._backTo(root());
    this._tell(t("recipes.deleted"), async () => {
      try {
        await callJson(this._hass, `/operations/${operation}/undo`, "POST");
      } catch (error) {
        if (error.code !== "already_undone") {
          this._tell(error.message);
          return;
        }
      }
      this._tell(t("recipes.restored"));
      if (this._view === "list") this._loadList();
    });
  }

  /** A message at the bottom, with "Undo" if there is something to undo. */
  _tell(text, undo) {
    const undoButton = undo && button(t("operation.undo"), () => {
      undoButton.disabled = true;
      undo();
    });
    this._toast.replaceChildren(
      el("p", { role: "status" }, text),
      ...(undoButton ? [undoButton] : []),
      iconButton("close", t("recipes.close_notice"), () => (this._toast.hidden = true))
    );
    this._toast.hidden = false;
    clearTimeout(this._toastTimer);
    // With "Undo" it stays until it is closed: the chance must not be missed.
    if (!undo) this._toastTimer = setTimeout(() => (this._toast.hidden = true), 5000);
  }

  /* ----- New recipe ----- */

  async _chooseWay() {
    let link = "";
    let photos = [];
    const linkField = el("input", {
      type: "url", class: "field", required: true, placeholder: "https://…", "aria-label": t("recipes.link_label"),
      inputmode: "url", autocomplete: "off",
    });
    const failure = el("p", { class: "failure", role: "alert", hidden: true });
    const linkForm = el(
      "form",
      {
        hidden: true,
        novalidate: true,
        onsubmit: (e) => {
          e.preventDefault();
          link = webAddress(linkField.value.trim());
          if (!link) {
            failure.hidden = false;
            failure.textContent = t("recipes.link_invalid");
            linkField.focus();
            return;
          }
          this._ways.close("link");
        },
      },
      linkField,
      failure,
      el("button", { type: "submit", class: "button filled" }, t("recipes.link_save"))
    );
    const files = el("input", {
      type: "file", accept: IMAGE_TYPES, multiple: true, hidden: true,
      onchange: () => {
        photos = [...files.files];
        if (photos.length) this._ways.close("photo");
      },
    });
    const openLink = button(
      t("recipes.from_link"),
      () => {
        linkForm.hidden = false;
        openLink.setAttribute("aria-expanded", "true");
        linkField.focus();
      },
      "",
      "open"
    );
    openLink.setAttribute("aria-expanded", "false");
    this._ways.replaceChildren(
      el("h2", { id: "ways-title" }, t("recipes.new")),
      el(
        "div",
        { class: "ways" },
        openLink,
        linkForm,
        button(t("recipes.from_photo"), () => files.click(), "", "camera"),
        button(t("recipes.by_hand"), () => this._ways.close("hand"), "", "edit")
      ),
      files,
      el("div", { class: "choices" }, button(t("common.close"), () => this._ways.close()))
    );
    const way = await this._openDialog(this._ways);
    if (way === "hand") this._go(`${root()}/new`);
    else if (way === "link") this._openAssistant((chat) => chat.send(t("recipes.save_link_message", { link })));
    else if (way === "photo") this._openAssistant((chat) => chat.send(t("recipes.save_photo_message"), photos));
  }

  _askAssistant({ title }) {
    this._openAssistant((chat) => chat.suggest(t("recipes.ask_prefix", { title })));
  }

  /** The dialog of the assistant, above this page, on a new conversation. */
  _openAssistant(begin) {
    if (this._popup) return;
    const chat = newChat();
    // When the answer is finished the new recipe may already be there.
    chat.addEventListener("changed", () => this._refresh());
    const closed = () => {
      this._popup = null;
      this._refresh();
      if (chat.busy && chat.conversation) this._waitFor(chat.conversation, Date.now() + ANSWER_LIMIT_MS);
    };
    const origin = {
      getBoundingClientRect: () => new DOMRect(innerWidth / 2, innerHeight * 0.12, 0, 0),
      dispatchEvent: (event) => this.dispatchEvent(event),
      release: () => {
        closed();
        // The dialog is about to lead to a recipe: from there too "back" returns here.
        queueMicrotask(() => {
          if (this._subpage()) history.replaceState({ ...history.state, recipesInside: true }, "");
        });
      },
      resumed: () => {
        closed();
        (this._new.hidden ? this._recipeView : this._new).focus({ preventScroll: true });
      },
    };
    this._popup = openPopup(origin, chat, this._hass);
    begin(chat);
  }

  _refresh() {
    if (!this._active) return;
    if (this._view === "list") this._loadList();
    // The open recipe may have been corrected from the dialog.
    else if (this._view === "recipe" && this._recipe) this._read(this._recipe.id, "recipe");
  }

  /** The dialog was closed with the answer on its way: now and then we check whether it is finished. */
  _waitFor(conversation, until) {
    clearTimeout(this._waitTimer);
    this._waitTimer = setTimeout(async () => {
      let busy = true;
      try {
        busy = (await callJson(this._hass, `/conversations/${conversation}/messages`)).in_progress;
      } catch {
        // Next time.
      }
      if (!busy) this._refresh();
      else if (this._active && Date.now() < until) this._waitFor(conversation, until);
    }, ANSWER_CHECK_MS);
  }

  /* ----- Form ----- */

  /** `recipe` is null for a new one; `written` are the values to put back after a conflict. */
  _openForm(recipe, written = null, notice = null) {
    const data = recipe?.data ?? {};
    const heading = t(recipe ? "recipes.edit" : "recipes.new");
    this._showView("form");
    this._title.textContent = heading;
    if (!this._recipes) this._loadList();

    const field = (id, label, attributes = {}, long = false) => {
      const node = el(long ? "textarea" : "input", {
        id, class: "field", autocomplete: "off", rows: long ? "2" : null, ...attributes,
      });
      const error = el("p", { class: "field-error", id: `error-${id}`, hidden: true });
      return { node, error, entry: el("div", { class: "entry" }, el("label", { for: id }, t(label)), node, error) };
    };
    const title = field("title", "recipes.field_title", { required: true, maxlength: "200" });
    const description = field("description", "recipes.field_description", { maxlength: "2000" }, true);
    const servings = field("servings", "recipes.servings", { maxlength: "100" });
    const times = TIMES.map((key) => [
      key,
      field(`time-${key}`, `recipes.time_${key}`, { maxlength: "100", placeholder: t("recipes.time_example") }),
    ]);
    const category = field("category", "recipes.category", { maxlength: "100", list: "categories" });
    const diet = field("diet", "recipes.diet", { maxlength: "300", placeholder: t("recipes.diet_example") });
    const notes = field("notes", "recipes.notes", { maxlength: "5000" }, true);
    const source = field("source", "recipes.source", { maxlength: "2000", placeholder: t("recipes.source_example") });

    const announce = (text) => this._announce(text);
    const ingredients = new Lines({ kind: "ingredient", title: t("recipes.ingredients"), limit: 300, announce });
    const steps = new Lines({ kind: "step", title: t("recipes.steps"), long: true, limit: 2000, announce });
    const tools = new Lines({ kind: "tool", title: t("recipes.tools"), limit: 300, announce });

    let photo = recipe?.photo ?? null;
    let uploading = null;
    const photoFrame = el("div", { class: "form-photo" });
    const photoFailure = el("p", { class: "failure", role: "alert", hidden: true });
    const save = el("button", { type: "submit", class: "button filled" }, t("recipes.save"));
    const photoField = el("input", {
      type: "file", accept: IMAGE_TYPES, hidden: true,
      onchange: async () => {
        const [file] = photoField.files;
        photoField.value = "";
        if (!file) return;
        photoFailure.hidden = true;
        if (file.size > MAX_FILE) {
          photoFailure.hidden = false;
          photoFailure.textContent = t("recipes.photo_too_large");
          return;
        }
        const mine = (uploading = uploadAttachment(this._hass, file));
        showPhoto();
        try {
          const { id } = await mine;
          if (uploading === mine) photo = id;
        } catch (error) {
          photoFailure.hidden = false;
          photoFailure.textContent = t("recipes.photo_failed", { reason: error.message });
        }
        if (uploading === mine) uploading = null;
        showPhoto();
      },
    });
    const showPhoto = () => {
      save.disabled = Boolean(uploading);
      photoFrame.replaceChildren(
        ...[
          photo && !uploading ? this._picture(photo, t("recipes.recipe_photo")) : null,
          uploading ? el("p", { role: "status" }, t("recipes.loading_photo")) : null,
          button(t(photo ? "recipes.change_photo" : "recipes.add_photo"), () => photoField.click(), "", "camera"),
          photo && !uploading
            ? button(t("recipes.remove_photo"), () => {
                photo = null;
                showPhoto();
                photoFrame.querySelector("button").focus();
              })
            : null,
        ].filter(Boolean)
      );
    };

    /** What is in the fields, as it is. */
    const readFields = () => ({
      title: title.node.value.trim(),
      description: description.node.value.trim(),
      notes: notes.node.value.trim(),
      photo,
      servings: servings.node.value.trim(),
      times: Object.fromEntries(times.map(([key, f]) => [key, f.node.value.trim()])),
      category: category.node.value.trim(),
      diet: diet.node.value.split(",").map((text) => text.trim()).filter(Boolean),
      source: source.node.value.trim(),
      ingredients: ingredients.values(),
      steps: steps.values(),
      tools: tools.values(),
    });
    const fill = (v) => {
      for (const [f, value] of [
        [title, v.title], [description, v.description], [notes, v.notes], [servings, v.servings],
        [category, v.category], [diet, v.diet.join(", ")], [source, v.source],
        ...times.map(([key, f]) => [f, v.times[key]]),
      ]) f.node.value = value ?? "";
      ingredients.set(v.ingredients);
      steps.set(v.steps);
      tools.set(v.tools);
      photo = v.photo;
      showPhoto();
    };
    fill({
      title: recipe?.title, description: recipe?.description, notes: recipe?.notes, photo,
      servings: data.servings, times: data.times ?? {}, category: data.category, diet: toList(data.diet),
      source: data.source, ingredients: toList(data.ingredients), steps: toList(data.steps),
      tools: toList(data.tools),
    });
    const snapshot = () => JSON.stringify([readFields(), Boolean(uploading)]);
    const start = snapshot();
    if (written) fill(written);

    const failure = el("p", { class: "failure", role: "alert", hidden: true });
    const noticeArea = el("div", {}, ...(notice ? [notice] : []));
    /** The reason below the title; null removes it. */
    const reportTitle = (text) => {
      title.error.hidden = !text;
      title.error.textContent = text ?? "";
      markInvalid(title.node, text && title.error);
    };
    const check = (v) => {
      const missing = [];
      reportTitle(v.title ? null : t("recipes.needs_title"));
      if (!v.title) missing.push(title.node);
      ingredients.report(v.ingredients.length ? null : t("recipes.needs_ingredient"));
      if (!v.ingredients.length) missing.push(ingredients.first());
      steps.report(v.steps.length ? null : t("recipes.needs_step"));
      if (!v.steps.length) missing.push(steps.first());
      missing[0]?.focus();
      return !missing.length;
    };
    title.node.addEventListener("input", () => title.node.value.trim() && reportTitle(null));

    let sending = false;
    const submit = async () => {
      const v = readFields();
      failure.hidden = true;
      if (sending || uploading) return;
      // The server refuses to save when nothing changes: back to the recipe, that is all.
      if (recipe && snapshot() === start) {
        this._form = null;
        this._backTo(`${root()}/${Number(recipe.id)}`);
        return;
      }
      if (!check(v)) return;
      sending = true;
      save.disabled = true;
      save.textContent = t("recipes.saving");
      // What the form does not show (author, date, nutrition, keywords) stays as it was.
      const body = {
        title: v.title,
        description: v.description,
        notes: v.notes,
        keywords: recipe?.keywords ?? [],
        photo: v.photo,
        data: onlyFilled({
          ...data,
          servings: v.servings,
          times: onlyFilled({ ...data.times, ...v.times }),
          category: v.category,
          diet: v.diet,
          source: v.source,
          ingredients: v.ingredients,
          steps: v.steps,
          tools: v.tools,
        }),
        ...(recipe && { version: recipe.version }),
      };
      const round = this._round;
      try {
        const result = await callJson(
          this._hass, recipe ? `/recipes/${recipe.id}` : "/recipes", recipe ? "PUT" : "POST", body
        );
        if (round !== this._round) return;
        this._recipe = result.recipe;
        this._form = null;
        this._tell(t("recipes.saved"));
        if (recipe && history.state?.recipesInside) history.back();
        else {
          // In place of the form: "back" must not open it again.
          const { state } = history;
          navigate(`${root()}/${Number(result.recipe.id)}`, true);
          history.replaceState(state, "");
        }
      } catch (error) {
        sending = false;
        save.disabled = false;
        save.textContent = t("recipes.save");
        if (error.code === "changed_meanwhile") conflict();
        else if (error.code === "already_exists") {
          reportTitle(error.message);
          title.node.focus();
        } else {
          failure.hidden = false;
          failure.textContent = error.message;
        }
      }
    };

    const warning = (text, action) =>
      el("div", { class: "notice", role: "alert" }, el("p", {}, text), el("div", { class: "choices" }, action));

    /** Someone else saved first: their version is loaded without throwing ours away. */
    const conflict = () => {
      const reload = button(t("recipes.reload"), async () => {
        reload.disabled = true;
        const mine = readFields();
        const round = this._round;
        let latest;
        try {
          latest = await callJson(this._hass, `/recipes/${recipe.id}`);
        } catch (error) {
          reload.disabled = false;
          failure.hidden = false;
          failure.textContent = error.message;
          return;
        }
        if (round !== this._round) return;
        this._recipe = latest;
        const putBack = button(t("recipes.put_back"), () => this._openForm(latest, mine));
        this._openForm(latest, null, warning(t("recipes.reloaded"), putBack));
        putBack.focus();
      });
      noticeArea.replaceChildren(warning(t("recipes.conflict"), reload));
      reload.focus();
      noticeArea.scrollIntoView({ block: "nearest" });
    };

    this._formView.replaceChildren(
      el(
        "form",
        {
          class: "column form",
          novalidate: true,
          "aria-label": heading,
          onsubmit: (e) => {
            e.preventDefault();
            submit();
          },
          // Enter in a one-line field must not save half-way through.
          onkeydown: (e) => e.key === "Enter" && e.target.localName === "input" && e.preventDefault(),
        },
        noticeArea,
        title.entry,
        el(
          "div",
          { class: "entry" },
          el("span", { class: "label" }, t("recipes.field_photo")),
          photoFrame,
          photoFailure,
          photoField
        ),
        description.entry,
        servings.entry,
        el(
          "fieldset",
          {},
          el("legend", {}, t("recipes.times")),
          el("div", { class: "triple" }, ...times.map(([, f]) => f.entry))
        ),
        category.entry,
        el("datalist", { id: "categories" }, ...this._categories().map(([, name]) => el("option", { value: name }))),
        diet.entry,
        ingredients.node,
        steps.node,
        tools.node,
        notes.entry,
        source.entry,
        el(
          "div",
          { class: "save-bar" },
          failure,
          el("div", { class: "choices" }, button(t("common.cancel"), () => this._quit()), save)
        )
      )
    );
    this._formView.scrollTop = 0;
    this._form = { snapshot, start };
  }

  async _quit() {
    if (this._dirty && !(await this._askToLeave())) return;
    this._form = null;
    this._backTo(this._above());
  }
}

define("household-recipes-panel", RecipesPanel);
