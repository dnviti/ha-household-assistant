/* The "Assistant" page: list of the conversations and chat. */

import "./chat.js";
import { BASE_STYLE, TEXT_STYLE, assistantName, define, el, iconButton, menuButton, useSettings } from "./common.js";
import { currentLanguage, formatWhen, setLocale, t } from "./i18n.js";

/** With these failures the next conversations would fail too: no point in going on. */
const NO_SERVICE = new Set([
  "network", "server_unreachable", "different_certificate", "wrong_token", "not_loaded", "admin_only",
  "database_unavailable",
]);

const STYLE = `
:host {
  /* The container of Home Assistant has no height: without this the chat would make the page longer. */
  display: block; height: calc(100dvh - var(--safe-area-inset-top, 0px) - var(--safe-area-inset-bottom, 0px));
}
.app { height: 100%; display: grid; grid-template: auto minmax(0, 1fr) / minmax(0, 1fr); }
header {
  grid-column: 1 / -1; display: flex; flex-wrap: wrap; align-items: center; gap: 0 4px;
  min-height: var(--header-height, 56px); padding: 0 8px;
  background: var(--app-header-background-color, var(--accent));
  color: var(--app-header-text-color, #fff);
  border-bottom: var(--app-header-border-bottom, 1px solid var(--line));
}
header :focus-visible { outline-color: currentColor; outline-offset: -4px; }
header .icon { width: 48px; height: 48px; }
h1 ~ .icon { margin-inline-start: auto; }
h1 { flex: 1 0 auto; margin: 0 8px; font-size: 1.15em; font-weight: 400; line-height: 1.2; }
aside { display: none; }
.list { list-style: none; margin: 0; padding: 0; }
.list li { display: flex; flex-wrap: wrap; align-items: center; }
.list li[data-id]:hover { background: color-mix(in srgb, var(--text) 6%, transparent); }
.list li:has([aria-current]) { background: color-mix(in srgb, var(--accent) 16%, transparent); }
.list button:focus-visible { outline-offset: -3px; }
.entry {
  flex: 1; min-width: 0; display: flex; align-items: baseline; gap: 12px; min-height: 44px; padding: 10px 4px 10px 16px;
  border: 0; background: none; text-align: start;
}
.bin { margin-inline-end: 4px; color: var(--muted); }
.bin svg { width: 20px; height: 20px; }
@media (hover: hover) and (not (any-pointer: coarse)) {
  .list li:not(:hover, :focus-within) .bin { opacity: 0; }
}
.list .failure { flex-basis: 100%; margin: 0; padding: 0 16px 10px; font-size: .85em; }
.list .failure::before { content: "! "; font-weight: 700; color: var(--error); }
.list span { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.list time { flex: none; font-size: .85em; color: var(--muted); font-variant-numeric: tabular-nums; }
.empty { margin: 0; padding: 12px 16px; color: var(--muted); }
.empty:empty { display: none; }
.button {
  min-height: 44px; padding: 0 16px; border: 1px solid color-mix(in srgb, var(--text) 55%, transparent);
  border-radius: 22px; background: none; font-weight: 500;
}
.button:hover:not(:disabled) { background: color-mix(in srgb, var(--text) 8%, transparent); }
.delete-all { display: block; margin: 12px 16px 16px; }
.lists h2 { margin: 0; padding: 16px 16px 8px; font-size: .85em; font-weight: 500; color: var(--muted); }

dialog { border: 0; background: var(--surface); color: var(--text); }
.drawer {
  width: min(320px, 86vw); max-width: none; height: 100%; max-height: none; margin: 0 0 0 auto; padding: 0;
  padding-bottom: env(safe-area-inset-bottom); overflow-y: auto;
}
dialog::backdrop { background: rgb(0 0 0 / .5); }
.question { width: min(420px, calc(100vw - 32px)); padding: 24px; border-radius: 20px; }
.question h2 { margin: 0; font-size: 1.1em; font-weight: 500; line-height: 1.3; }
.question p { margin: 12px 0 24px; }
.choices { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; }
.button.danger, .button.danger:hover {
  border-color: transparent; background: color-mix(in srgb, var(--error) 80%, #000); color: #fff;
}
.top { display: flex; align-items: center; justify-content: space-between; padding: 4px 4px 0 0; }

main { min-width: 0; min-height: 0; display: flex; flex-direction: column; }
household-assistant-chat { flex: 1; }
.app.wide { grid-template-columns: 296px minmax(0, 1fr); }
.wide aside { display: block; overflow-y: auto; border-inline-end: 1px solid var(--line); background: var(--surface); }
.wide .open-list { display: none; }
`;

class AssistantPanel extends HTMLElement {
  constructor() {
    super();
    this._conversations = null;
    this._active = false;
    this._leaving = new Set();
    this._deleted = new Set();
    this._failures = new Map();
    this._onBack = () => {
      for (const dialog of [this._question, this._drawer]) {
        if (dialog.open && !this._inHistory(dialog)) dialog.close();
      }
    };
    this.attachShadow({ mode: "open" });
  }

  /* ----- Properties set by Home Assistant ----- */

  set hass(hass) {
    const before = this._hass;
    this._hass = hass;
    setLocale(hass);
    if (this._language !== currentLanguage() && !this._unfinished) {
      const shown = this._chat?.conversation;
      this._build();
      if (shown) this._chat.open(shown).catch((error) => this._chat.notify(error));
    }
    this._chat.hass = hass;
    if (!before) this._start();
    if (before?.themes?.darkMode !== hass.themes?.darkMode) {
      this.style.colorScheme = hass.themes?.darkMode ? "dark" : "light";
    }
    if (before?.dockedSidebar !== hass.dockedSidebar) this._showMenu();
  }

  /** A new language waits for these: one of the next `hass` finds them finished. */
  get _unfinished() {
    return Boolean(this._chat?.unfinished || this._emptying || this._drawer?.open || this._question?.open);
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
    if (!this._chat) return;
    this._title.textContent = assistantName();
    this._chat.applySettings();
  }

  connectedCallback() {
    this._active = true;
    this._sizes = new ResizeObserver(([entry]) => this._app?.classList.toggle("wide", entry.contentRect.width >= 860));
    this._sizes.observe(this);
    this._start();
  }

  disconnectedCallback() {
    this._active = false;
    this._sizes.disconnect();
    window.removeEventListener("popstate", this._onBack);
    for (const dialog of [this._question, this._drawer]) dialog?.close();
  }

  _start() {
    if (!this._active || !this._hass) return;
    window.addEventListener("popstate", this._onBack);
    // "Open in Assistant" passes the conversation in the address.
    this._requested = new URLSearchParams(location.search).get("conversation") ?? this._readLast();
    this._reload();
  }

  /* ----- Structure ----- */

  /** With the first `hass`, and again if the person changes language. */
  _build() {
    this._language = currentLanguage();
    this._lists = [this._createList(), this._createList()];
    this._menu = menuButton(this);
    this._drawer = el(
      "dialog",
      {
        class: "lists drawer",
        "aria-label": t("panel.conversations"),
        onclick: (e) => e.target === this._drawer && this._drawer.close(),
        onclose: () => this._closed(this._drawer),
      },
      el(
        "div",
        { class: "top" },
        el("h2", {}, t("panel.conversations")),
        iconButton("close", t("panel.close_list"), () => this._drawer.close())
      ),
      ...this._lists[1].nodes
    );
    this._questionTitle = el("h2", { id: "question-title" });
    this._questionText = el("p", { id: "question-text" });
    const choice = (label, className, value) =>
      el("button", { type: "button", class: className, onclick: () => this._question.close(value) }, label);
    this._question = el(
      "dialog",
      {
        class: "question",
        role: "alertdialog",
        "aria-labelledby": "question-title",
        "aria-describedby": "question-text",
        onclose: () => this._closed(this._question),
      },
      this._questionTitle,
      this._questionText,
      el(
        "div",
        { class: "choices" },
        choice(t("common.cancel"), "button", ""),
        choice(t("common.delete"), "button danger", "delete")
      )
    );
    this._chat = el("household-assistant-chat", {
      onchanged: () => {
        this._failures.clear();
        this._loadList().catch((error) => this._chat.notify(error));
      },
      onretry: () => this._reload(),
      onconversation: () => {
        this._rememberLast();
        if (!this._emptying) this._say("");
        this._showLists();
      },
    });
    // It builds itself with the first `hass`, and everything below needs it.
    this._chat.hass = this._hass;
    this._title = el("h1", {}, assistantName());
    this._app = el(
      "div",
      { class: "app" },
      el(
        "header",
        {},
        this._menu,
        this._title,
        iconButton("history", t("panel.conversations"), () => this._showDialog(this._drawer), "open-list"),
        iconButton("add", t("panel.new"), () => this._chat.startNew())
      ),
      el(
        "aside",
        { class: "lists", "aria-label": t("panel.conversations") },
        el("h2", {}, t("panel.conversations")),
        ...this._lists[0].nodes
      ),
      el("main", {}, this._chat)
    );
    this._app.classList.toggle("wide", this.clientWidth >= 860);
    this.shadowRoot.replaceChildren(
      el("style", {}, BASE_STYLE + TEXT_STYLE + STYLE),
      this._app,
      this._drawer,
      this._question
    );
    this._showMenu();
    this._showLists();
  }

  _showMenu() {
    if (this._menu) this._menu.hidden = !this._narrow && this._hass.dockedSidebar !== "always_hidden";
  }

  /** Rows, result of the last deletion and "Delete all": one list is on the side, one in the drawer. */
  _createList() {
    const list = {
      rows: el("ul", { class: "list" }),
      result: el("p", { class: "empty", "aria-live": "polite" }),
      deleteAll: el(
        "button",
        { type: "button", class: "button delete-all", hidden: true, onclick: () => this._deleteAll(list) },
        t("panel.delete_all")
      ),
    };
    list.nodes = [list.rows, list.result, list.deleteAll];
    return list;
  }

  /* ----- Dialogs: "back" on a phone closes only the topmost ----- */

  _showDialog(dialog) {
    dialog.showModal();
    dialog.mark = `${Date.now()}-${Math.random()}`;
    const open = history.state?.assistantDialogs ?? [];
    history.pushState({ ...history.state, assistantDialogs: [...open, dialog.mark] }, "");
  }

  _inHistory(dialog) {
    return Boolean(history.state?.assistantDialogs?.includes(dialog.mark));
  }

  _closed(dialog) {
    if (this._inHistory(dialog)) history.back();
  }

  /** True only if "Delete" is pressed. */
  _askQuestion(title, text) {
    this._questionTitle.textContent = title;
    this._questionText.textContent = text;
    this._question.returnValue = "";
    this._showDialog(this._question);
    return new Promise((resolve) => {
      this._question.addEventListener("close", () => resolve(this._question.returnValue === "delete"), { once: true });
    });
  }

  /* ----- Conversations ----- */

  async _reload() {
    try {
      await this._loadList();
      const requested = this._requested;
      this._requested = null;
      if (requested && this._conversations.some((c) => c.id === requested)) await this._chat.open(requested);
      else await this._chat.reload();
      this._chat.notify(null);
    } catch (error) {
      this._failed = true;
      this._showLists();
      this._chat.notify(error);
    }
  }

  async _loadList() {
    const { conversations } = await this._chat.json("/conversations");
    // A read that started before a deletion may still contain it.
    this._conversations = conversations.filter((c) => !this._deleted.has(c.id));
    this._failed = false;
    this._showLists();
  }

  _lastKey() {
    return `household_assistant.${this._hass.user?.id ?? ""}`;
  }

  _readLast() {
    try {
      return sessionStorage.getItem(this._lastKey());
    } catch {
      return null;
    }
  }

  _rememberLast() {
    try {
      sessionStorage.setItem(this._lastKey(), this._chat.conversation ?? "");
    } catch {
      // Without the storage of the browser one starts again from a new conversation.
    }
  }

  _showLists() {
    const active = this.shadowRoot.activeElement;
    for (const list of this._lists) {
      // The rows are made again: keyboard users must not lose their place in the list.
      const row = list.rows.contains(active) && active.closest("li");
      const rows = (this._conversations ?? []).map((c) => this._row(c, list));
      if (!rows.length) {
        let text = t("panel.loading");
        if (this._conversations) text = t("panel.empty");
        else if (this._failed) text = t("panel.unavailable");
        rows.push(el("li", { class: "empty" }, text));
      }
      list.rows.replaceChildren(...rows);
      list.deleteAll.hidden = !this._emptying && !(this._conversations?.length >= 2);
      list.deleteAll.disabled = Boolean(this._emptying);
      if (row) this._focusRow(list, row.dataset.id, active.matches(".bin"));
    }
  }

  _row(c, list) {
    const title = c.title || t("panel.untitled");
    const leaving = this._leaving.has(c.id);
    const failure = this._failures.get(c.id);
    const bin = iconButton("delete", t("panel.delete", { title }), () => this._delete(c, list), "bin");
    bin.disabled = leaving;
    return el(
      "li",
      { "data-id": c.id, "aria-busy": leaving ? "true" : null },
      el(
        "button",
        {
          type: "button",
          class: "entry",
          disabled: leaving,
          "aria-current": c.id === this._chat.conversation ? "true" : null,
          onclick: () => {
            this._drawer.close();
            this._chat.open(c.id).then(
              () => this._chat.notify(null),
              (error) => this._chat.notify(error)
            );
          },
        },
        el("span", {}, title),
        el("time", { datetime: c.updated_at }, formatWhen(c.updated_at))
      ),
      bin,
      failure ? el("p", { class: "failure", role: "alert" }, failure) : null
    );
  }

  _focusRow(list, id, onBin) {
    const row = [...list.rows.children].find((r) => r.dataset.id === id);
    row?.querySelector(onBin ? ".bin" : ".entry").focus();
  }

  /** After a deletion: the row that took that place, or whatever is left. */
  _focusNear(list, place) {
    // The box of the new conversation, or wherever the person already moved.
    if (this.shadowRoot.activeElement === this._chat) return;
    const entries = list.rows.querySelectorAll(".entry");
    if (entries.length) entries[Math.min(Math.max(place, 0), entries.length - 1)].focus();
    else if (this._drawer.open) this._drawer.querySelector("button").focus();
    else this._chat.focusInput();
  }

  _say(text) {
    for (const { result } of this._lists) result.textContent = text;
  }

  /* ----- Deletion ----- */

  async _delete(c, list) {
    if (!(await this._askQuestion(t("panel.delete_question"), t("panel.archive_stays")))) {
      this._focusRow(list, c.id, true);
      return;
    }
    const place = this._conversations.findIndex((other) => other.id === c.id);
    this._say("");
    if (await this._remove(c.id)) {
      this._focusRow(list, c.id, true);
      return;
    }
    this._say(t("panel.deleted"));
    this._focusNear(list, place);
  }

  /** One at a time: each one succeeds or fails on its own, and the reason stays on its row. */
  async _deleteAll(list) {
    const all = this._conversations.map((c) => c.id);
    const sure = await this._askQuestion(
      t("panel.delete_all_question", { count: all.length }),
      `${t("panel.busy_is_kept")} ${t("panel.archive_stays")}`
    );
    if (!sure) {
      list.deleteAll.focus();
      return;
    }
    this._emptying = true;
    this._say(t("panel.deleting"));
    let [deleted, busy, failure] = [0, 0, null];
    for (const id of all) {
      const error = await this._remove(id);
      if (!error) deleted += 1;
      else if (error.code === "conversation_busy") busy += 1;
      else failure = error;
      if (NO_SERVICE.has(error?.code)) break;
    }
    this._emptying = false;
    // The list shows 200 at most: there may be more.
    await this._loadList().catch(() => this._showLists());
    this._say(
      [
        deleted && t("panel.deleted_count", { count: deleted }),
        busy && t("panel.kept_count", { count: busy }),
        failure && `${t("panel.failed_count", { count: all.length - deleted - busy })} ${failure.message}`,
      ]
        .filter(Boolean)
        .join(" ")
    );
    this._focusNear(list, 0);
  }

  /** Returns the error, or null if the conversation is gone. */
  async _remove(id) {
    this._leaving.add(id);
    this._failures.delete(id);
    this._showLists();
    let failure = null;
    try {
      await this._chat.json(`/conversations/${id}`, "DELETE");
    } catch (error) {
      // Already deleted in another window: that is fine.
      if (error.code !== "not_found") failure = error;
    }
    this._leaving.delete(id);
    if (failure) this._failures.set(id, failure.message);
    else {
      this._deleted.add(id);
      this._conversations = this._conversations.filter((c) => c.id !== id);
      if (this._chat.conversation === id) this._chat.startNew();
    }
    this._showLists();
    return failure;
  }
}

define("household-assistant-panel", AssistantPanel);
