/* The "Ask your home…" bar for the dashboards and the dialog it opens. */

import "./chat.js";
import {
  BASE_STYLE, TEXT_STYLE, assistantName, currentSettings, define, el, icon, iconButton, loadSettings, navigate,
} from "./common.js";
import { currentLanguage, setLocale, t } from "./i18n.js";

const CARD = "household-assistant-bar";
/** For this long the second tap of a double tap on the bar does not count. */
const DOUBLE_TAP = 500;
/** This is how Home Assistant marks hidden cards; a column without visible cards takes no room. */
const VISIBLE_CARD = ":scope > :not([hidden])";

const BAR_STYLE = `
:host { display: block; }
button {
  display: flex; align-items: center; width: 100%; min-height: 46px; margin: 0; padding: 0 4px 0 16px;
  border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--line));
  border-radius: var(--ha-card-border-radius, 12px);
  background: var(--ha-card-background, var(--surface)); box-shadow: var(--ha-card-box-shadow, none);
  line-height: 22px; text-align: start; touch-action: manipulation;
}
button:focus-visible { outline-offset: -1px; }
.hint { flex: 1; min-width: 0; overflow: hidden; color: var(--muted); text-overflow: ellipsis; white-space: nowrap; }
.sign { flex: none; display: grid; place-items: center; width: 38px; height: 38px; opacity: .45; }
.sign svg { width: 22px; height: 22px; }
`;

const POPUP_STYLE = `
:host { position: fixed; inset: 0; z-index: 6; background: none; }
.backdrop { position: absolute; inset: 0; background: rgb(0 0 0 / .5); }
.window {
  position: absolute; display: flex; flex-direction: column; overflow: hidden;
  background: var(--primary-background-color, #fafafa); box-shadow: 0 12px 48px rgb(0 0 0 / .4);
}
/* With large text "Open in" goes below the title; "Close" stays in the corner. */
header { position: relative; flex: none; display: flex; flex-wrap: wrap; align-items: center; gap: 0 4px; padding: 4px 56px 4px 20px; border-bottom: 1px solid var(--line); }
h2 { flex: 1 1 auto; display: flex; align-items: center; min-height: 48px; margin: 0; font-size: 1.1em; font-weight: 500; line-height: 1.2; }
header .icon { position: absolute; top: 4px; right: 4px; width: 48px; height: 48px; }
header .open { min-height: 48px; padding: 4px 8px; font-size: .85em; border: 0; border-radius: 24px; background: none; line-height: 1.2; }
header .open:hover { background: color-mix(in srgb, currentColor 10%, transparent); }
household-assistant-chat { flex: 1; }
`;

const prefersStill = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

/* ---------- Dialog ---------- */

export function newChat() {
  const chat = el("household-assistant-chat", {
    onretry: () =>
      chat.reload().then(
        () => chat.notify(null),
        (error) => chat.notify(error)
      ),
  });
  chat.compact = true;
  return chat;
}

class AssistantPopup extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    // The second tap of a double tap lands where the bar was: it must neither press the dialog nor take
    // the focus away from the box.
    const secondTap = (e) => {
      const { left, right, top, bottom } = this._from;
      if (!e.detail || e.timeStamp - this._openedAt > DOUBLE_TAP) return;
      if (e.clientX < left || e.clientX > right || e.clientY < top || e.clientY > bottom) return;
      e.preventDefault();
      e.stopPropagation();
    };
    this.addEventListener("mousedown", secondTap, true);
    this.addEventListener("click", secondTap, true);
    this._onKey = (e) => {
      // On the document, not here: if the button with the focus disappears, keys reach the body.
      const ours = document.activeElement === this || document.activeElement === document.body;
      if (e.key !== "Escape" || !ours || this._chat.viewerOpen) return;
      e.stopPropagation();
      this.close();
    };
    this._onBack = () => {
      if (!history.state?.assistantPopup) this._dismiss();
    };
    this._onResize = () => this.place();
    this._onNavigate = (e) => {
      e.preventDefault();
      // The page is already below the dialog: closing is enough.
      if (location.pathname === e.detail) this.close();
      else this._goTo(e.detail);
    };
  }

  _build() {
    this._backdrop = el("div", { class: "backdrop", onclick: () => this.close() });
    const guard = (onfocus) => el("span", { tabindex: "0", onfocus });
    this._open = el("button", { type: "button", class: "open", onclick: () => this._openPage() });
    this._closeButton = iconButton("close", t("common.close"), () => this.close());
    this._title = el("h2", { id: "title" });
    this._window = el(
      "div",
      { class: "window", role: "dialog", "aria-modal": "true", "aria-labelledby": "title" },
      el("header", {}, this._title, this._open, this._closeButton)
    );
    this.shadowRoot.append(
      el("style", {}, BASE_STYLE + TEXT_STYLE + POPUP_STYLE),
      this._backdrop,
      // Tab goes round inside the dialog: after the last one comes the first, and the other way round.
      guard(() => this._chat.focusInput()),
      this._window,
      guard(() => (this._open.hidden ? this._closeButton : this._open).focus())
    );
    this._showSettings();
  }

  /** The page of the assistant may not be in the sidebar: then everything happens here. */
  _showSettings() {
    this._title.textContent = assistantName();
    this._open.textContent = t("popup.open_in", { name: assistantName() });
    this._open.hidden = !currentSettings().panel_url;
  }

  set hass(hass) {
    this._chat.hass = hass;
    this.style.colorScheme = hass.themes?.darkMode ? "dark" : "light";
  }

  /**
   * It opens growing from whoever calls it, on a new conversation, with the cursor in the box.
   * To be called inside the gesture of the person: only then iOS shows the keyboard.
   *
   * `origin` is the bar of the dashboard or another starting point: it needs getBoundingClientRect(),
   * dispatchEvent(), release(chat) (another page is opening) and resumed(chat) (dialog closed).
   */
  open(origin, chat, hass) {
    setLocale(hass);
    this._origin = origin;
    this._from = origin.getBoundingClientRect();
    this._openedAt = performance.now();
    this._chat = chat;
    this.hass = hass;
    this._build();
    this._window.append(chat);
    chat.addEventListener("navigate", this._onNavigate);
    chat.notify(null);
    document.body.append(this);
    history.pushState({ ...history.state, assistantPopup: true }, "");
    window.addEventListener("popstate", this._onBack);
    window.addEventListener("resize", this._onResize);
    window.visualViewport.addEventListener("resize", this._onResize);
    window.visualViewport.addEventListener("scroll", this._onResize);
    document.addEventListener("keydown", this._onKey, true);
    this.place();
    this._animate(false);
    chat.startNew();
    // What is known is used at once; whatever changed meanwhile arrives a moment later.
    loadSettings(hass).then(
      () => {
        this._showSettings();
        chat.applySettings();
      },
      () => {} // The chat reports a real failure.
    );
  }

  close() {
    if (this._closed) return;
    // At once, without waiting for the history: two quick "back" may merge into one.
    this._dismiss();
    if (history.state?.assistantPopup) history.back();
  }

  /**
   * On a wide screen it starts from the bar, centred on it; on a phone it takes almost the whole height.
   * It stays in the visible part: on iOS the keyboard does not shorten the page, it covers it.
   */
  place() {
    const view = window.visualViewport;
    // When zooming with two fingers the dialog stays as it is.
    const zoomed = view.scale > 1.01;
    const top = zoomed ? 0 : view.offsetTop;
    const height = zoomed ? window.innerHeight : view.height;
    const width = document.documentElement.clientWidth;
    const { style } = this._window;
    if (width < 700) {
      const covered = window.innerHeight - top - height > 100;
      Object.assign(style, {
        left: "0", width: "100%", top: `calc(${top + 16}px + env(safe-area-inset-top, 0px))`,
        height: `calc(${height - 16}px - env(safe-area-inset-top, 0px))`,
        borderRadius: "20px 20px 0 0", paddingBottom: covered ? "0" : "env(safe-area-inset-bottom, 0px)",
      });
      return;
    }
    const from = this._origin.getBoundingClientRect();
    const w = Math.min(Math.max(from.width, 620), width - 32);
    const h = Math.min(720, height - 32);
    // While Home Assistant rebuilds the columns the bar may be missing: it stays in the middle anyway.
    const centre = from.width ? from.left + from.width / 2 : width / 2;
    Object.assign(style, {
      width: `${w}px`, height: `${h}px`, borderRadius: "20px", paddingBottom: "0",
      left: `${Math.max(16, Math.min(centre - w / 2, width - w - 16))}px`,
      top: `${Math.max(top + 16, Math.min(from.top, top + height - h - 16))}px`,
    });
  }

  /** A clip that goes from the rectangle of the bar to the whole dialog (or the other way round). */
  _animate(backwards) {
    if (prefersStill() || !this._window.animate) return Promise.resolve();
    const from = this._origin.getBoundingClientRect();
    const to = this._window.getBoundingClientRect();
    const side = (n) => `${Math.max(0, Math.round(n))}px`;
    const clip = [from.top - to.top, to.right - from.right, to.bottom - from.bottom, from.left - to.left]
      .map(side).join(" ");
    const radius = getComputedStyle(this._window).borderRadius;
    const options = {
      duration: backwards ? 180 : 280,
      easing: "cubic-bezier(.2, .8, .2, 1)",
      direction: backwards ? "reverse" : "normal",
      fill: "both",
    };
    const animation = this._window.animate(
      [
        { clipPath: `inset(${clip} round 12px)`, opacity: 0.4 },
        { opacity: 1, offset: 0.35 },
        { clipPath: `inset(0px round ${radius})`, opacity: 1 },
      ],
      options
    );
    this._backdrop.animate([{ opacity: 0 }, { opacity: 1 }], options);
    return animation.finished.then(() => !backwards && animation.cancel());
  }

  async _dismiss() {
    if (this._closed) return;
    this._leave();
    if (this._chat.busy) this._tellItGoesOn(this._chat.conversation);
    this._origin.resumed(this._chat);
    await this._animate(true);
    this.remove();
  }

  _leave() {
    this._closed = true;
    this._chat.removeEventListener("navigate", this._onNavigate);
    window.removeEventListener("popstate", this._onBack);
    window.removeEventListener("resize", this._onResize);
    window.visualViewport.removeEventListener("resize", this._onResize);
    window.visualViewport.removeEventListener("scroll", this._onResize);
    document.removeEventListener("keydown", this._onKey, true);
  }

  /** Closing does not stop the answer: this says so, and offers to find it again. */
  _tellItGoesOn(id) {
    const page = pageAddress(id);
    this._origin.dispatchEvent(
      new CustomEvent("hass-notification", {
        bubbles: true,
        composed: true,
        detail: {
          message: page ? t("popup.goes_on", { name: assistantName() }) : t("popup.goes_on_unnamed"),
          duration: 6000,
          ...(page && { action: { text: t("popup.open"), action: () => navigate(page) } }),
        },
      })
    );
  }

  _openPage() {
    this._goTo(pageAddress(this._chat.conversation));
  }

  /** Removes the dialog and goes to another page. */
  _goTo(path) {
    this._leave();
    this._origin.release(this._chat);
    this.remove();
    // It takes the place of the dialog in the history: "back" returns to the dashboard.
    navigate(path, Boolean(history.state?.assistantPopup));
  }
}

/** The dialog of the assistant above the page; returns the element, which wants every new `hass`. */
export function openPopup(origin, chat, hass) {
  const popup = document.createElement("household-assistant-popup");
  popup.open(origin, chat, hass);
  return popup;
}

/** Null if the page of the assistant is off. */
function pageAddress(id) {
  const page = currentSettings().panel_url;
  return page && `${page}${id ? `?conversation=${encodeURIComponent(id)}` : ""}`;
}

/* ---------- Bar ---------- */

class AssistantBar extends HTMLElement {
  constructor() {
    super();
    this._hint = el("span", { class: "hint" });
    this._button = el(
      "button",
      { type: "button", "aria-haspopup": "dialog", onclick: () => this._open() },
      this._hint,
      el("span", { class: "sign" }, icon("send"))
    );
    this.attachShadow({ mode: "open" }).append(el("style", {}, BASE_STYLE + BAR_STYLE), this._button);
    this._styles = [];
    this._config = {};
    this._width = new ResizeObserver(() => this._place());
    this._cards = new MutationObserver(() => this._place());
  }

  static getStubConfig() {
    return {};
  }

  static getConfigElement() {
    return document.createElement(`${CARD}-editor`);
  }

  setConfig(config) {
    if (config.placeholder !== undefined && typeof config.placeholder !== "string") {
      throw new Error("placeholder must be a text");
    }
    if (config.center !== undefined && typeof config.center !== "boolean") {
      throw new Error("center must be true or false");
    }
    this._config = config;
    this._showHint();
    this._place();
  }

  /** Zero: it must not move the other cards between the columns of the view. */
  getCardSize() {
    return 0;
  }

  getGridOptions() {
    return { columns: 12, rows: "auto", min_columns: 6 };
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    setLocale(hass);
    if (this._language !== currentLanguage()) {
      this._language = currentLanguage();
      this._showHint();
    }
    if (this._popup) this._popup.hass = hass;
    // The bar is of no use to those the assistant is not for.
    if (first) loadSettings(hass).catch((error) => (this._button.hidden = error.code === "admin_only"));
  }

  connectedCallback() {
    const root = this.getRootNode();
    if (root.host?.localName === "hui-masonry-view") {
      this._columns = root.getElementById("columns");
      this._cards.observe(this._columns, { childList: true, subtree: true, attributeFilter: ["hidden"] });
    }
    // The first notice comes at once, before the page is drawn.
    this._width.observe(this._button);
  }

  disconnectedCallback() {
    this._width.disconnect();
    this._cards.disconnect();
    this._columns = null;
    this._apply([]);
  }

  _showHint() {
    this._hint.textContent = this._config.placeholder?.trim() || t("bar.placeholder");
  }

  _open() {
    if (this._popup || !this._hass) return;
    this._popup = openPopup(this, this._kept ?? newChat(), this._hass);
  }

  /**
   * The dialog is gone: another one can be opened. A chat with a text or attachments not sent yet is kept
   * aside, to find them again next time.
   */
  release(chat) {
    this._popup = null;
    this._kept = chat.hasDraft ? chat : null;
  }

  /** The focus goes back to the bar; by touch, without the outline. */
  resumed(chat) {
    this.release(chat);
    const touch = matchMedia("(pointer: coarse)").matches;
    this._button.focus({ preventScroll: true, ...(touch && { focusVisible: false }) });
  }

  /* ----- Place in the view ----- */

  /**
   * In masonry views the bar sits in the middle, right below the badges. With an odd number of columns it is
   * above the middle one and only its cards move down; with an even number it has a row of its own and all of
   * them do. With a single column, in other views, or with `center: false`, it stays where Home Assistant puts it.
   * The card remains in the first column and moves only on the screen: the columns are equally wide,
   * so a percentage is enough.
   */
  _place() {
    const columns = this._config.center === false
      ? []
      : [...(this._columns?.children ?? [])].filter((c) => c.querySelector(VISIBLE_CARD));
    const card = this.parentElement;
    const styles = [];
    if (columns.length > 1 && columns[0].firstElementChild === card && !this._button.hidden) {
      const middle = (columns.length - 1) / 2;
      const odd = Number.isInteger(middle);
      const pushed = odd ? [columns[middle]] : columns.slice(1);
      const { marginTop, marginBottom } = getComputedStyle(pushed[0].querySelector(VISIBLE_CARD));
      const gap = Math.max(parseFloat(marginTop), parseFloat(marginBottom));
      const push = parseFloat(getComputedStyle(this._button).height) + gap;
      styles.push([card, "position", "relative"], [card, "inset-inline-start", `${middle * 100}%`]);
      // In the first column it must take no room, not even with its margin.
      if (odd) styles.push([card, "height", "0"], [card, "margin-bottom", `-${marginTop}`]);
      styles.push(...pushed.map((c) => [c, "padding-top", `${push}px`]));
    }
    this._apply(styles);
    this._popup?.place();
  }

  /** Sets the styles on the nodes of Home Assistant and removes those set before. */
  _apply(styles) {
    for (const [node, name] of this._styles) node.style.removeProperty(name);
    for (const [node, name, value] of styles) node.style.setProperty(name, value);
    this._styles = styles;
  }
}

/* ---------- Visual editor ---------- */

/** The form is the one of Home Assistant, which the card editor has already loaded. */
class AssistantBarEditor extends HTMLElement {
  setConfig(config) {
    this._config = config;
    this._show();
  }

  set hass(hass) {
    this._hass = hass;
    setLocale(hass);
    this._show();
  }

  _show() {
    if (!this._hass || !this._config) return;
    if (!this._form) {
      this._form = el("ha-form", { "onvalue-changed": (e) => this._changed(e) });
      this._form.computeLabel = ({ name }) => t(`bar.option_${name}`);
      this._form.computeHelper = ({ name }) => t(`bar.option_${name}_help`);
      this._form.schema = [
        { name: "placeholder", selector: { text: {} } },
        { name: "center", selector: { boolean: {} } },
      ];
      this.append(this._form);
    }
    this._form.hass = this._hass;
    this._form.data = { center: true, ...this._config };
  }

  _changed(e) {
    e.stopPropagation();
    // Only what differs from the standard is written in the dashboard.
    const { placeholder, center, ...config } = e.detail.value;
    if (placeholder) config.placeholder = placeholder;
    if (center === false) config.center = false;
    this.dispatchEvent(new CustomEvent("config-changed", { detail: { config }, bubbles: true, composed: true }));
  }
}

define("household-assistant-popup", AssistantPopup);
define(CARD, AssistantBar);
define(`${CARD}-editor`, AssistantBarEditor);

/** The card picker shows these before any bar exists. */
const pickerText = (key) => {
  const { hass } = document.querySelector("home-assistant") ?? {};
  if (hass) setLocale(hass);
  return t(key);
};

window.customCards ??= [];
if (!window.customCards.some((card) => card.type === CARD)) {
  window.customCards.push({
    type: CARD,
    get name() {
      return pickerText("bar.card_name");
    },
    get description() {
      return pickerText("bar.card_description");
    },
    documentationURL: "https://github.com/dnviti/ha-household-assistant",
  });
}
