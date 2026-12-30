/* Shared by every page of the assistant: DOM helpers, calls to Home Assistant, base styles.
 * No library, no build step. */

import { t } from "./i18n.js";

export const API = "/api/household_assistant";
export const MAX_FILE = 25 * 1024 * 1024;
export const IMAGE_TYPES = "image/jpeg,image/png,image/webp";
export const DISPLAYABLE_IMAGE = /^image\/(jpeg|png|webp|gif)$/;

const ICONS = {
  menu: "M3,6H21V8H3V6M3,11H21V13H3V11M3,16H21V18H3V16Z",
  add: "M19,13H13V19H11V13H5V11H11V5H13V11H19V13Z",
  history:
    "M13.5,8H12V13L16.28,15.54L17,14.33L13.5,12.25V8M13,3A9,9 0 0,0 4,12H1L4.96,16.03L9,12H6A7,7 0 0,1 13,5A7,7 0 0,1 20,12A7,7 0 0,1 13,19C11.07,19 9.32,18.21 8.06,16.94L6.64,18.36C8.27,20 10.5,21 13,21A9,9 0 0,0 22,12A9,9 0 0,0 13,3",
  send: "M2,21L23,12L2,3V10L17,12L2,14V21Z",
  stop: "M18,18H6V6H18V18Z",
  microphone:
    "M12,2A3,3 0 0,1 15,5V11A3,3 0 0,1 12,14A3,3 0 0,1 9,11V5A3,3 0 0,1 12,2M19,11C19,14.53 16.39,17.44 13,17.93V21H11V17.93C7.61,17.44 5,14.53 5,11H7A5,5 0 0,0 12,16A5,5 0 0,0 17,11H19Z",
  close:
    "M19,6.41L17.59,5L12,10.59L6.41,5L5,6.41L10.59,12L5,17.59L6.41,19L12,13.41L17.59,19L19,17.59L13.41,12L19,6.41Z",
  attach:
    "M16.5,6V17.5A4,4 0 0,1 12.5,21.5A4,4 0 0,1 8.5,17.5V5A2.5,2.5 0 0,1 11,2.5A2.5,2.5 0 0,1 13.5,5V15.5A1,1 0 0,1 12.5,16.5A1,1 0 0,1 11.5,15.5V6H10V15.5A2.5,2.5 0 0,0 12.5,18A2.5,2.5 0 0,0 15,15.5V5A4,4 0 0,0 11,1A4,4 0 0,0 7,5V17.5A5.5,5.5 0 0,0 12.5,23A5.5,5.5 0 0,0 18,17.5V6H16.5Z",
  camera: "M4,4H7L9,2H15L17,4H20A2,2 0 0,1 22,6V18A2,2 0 0,1 20,20H4A2,2 0 0,1 2,18V6A2,2 0 0,1 4,4M12,7A5,5 0 0,0 7,12A5,5 0 0,0 12,17A5,5 0 0,0 17,12A5,5 0 0,0 12,7M12,9A3,3 0 0,1 15,12A3,3 0 0,1 12,15A3,3 0 0,1 9,12A3,3 0 0,1 12,9Z",
  open: "M14,3V5H17.59L7.76,14.83L9.17,16.24L19,6.41V10H21V3M19,19H5V5H12V3H5C3.89,3 3,3.9 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19V12H19V19Z",
  play: "M8,5.14V19.14L19,12.14L8,5.14Z",
  sound: "M14,3.23V5.29C16.89,6.15 19,8.83 19,12C19,15.17 16.89,17.84 14,18.7V20.77C18,19.86 21,16.28 21,12C21,7.72 18,4.14 14,3.23M16.5,12C16.5,10.23 15.5,8.71 14,7.97V16C15.5,15.29 16.5,13.76 16.5,12M3,9V15H7L12,20V4L7,9H3Z",
  muted: "M12,4L9.91,6.09L12,8.18M4.27,3L3,4.27L7.73,9H3V15H7L12,20V13.27L16.25,17.53C15.58,18.04 14.83,18.46 14,18.7V20.77C15.38,20.45 16.63,19.82 17.68,18.96L19.73,21L21,19.73L12,10.73M19,12C19,12.94 18.8,13.82 18.46,14.64L19.97,16.15C20.62,14.91 21,13.5 21,12C21,7.72 18,4.14 14,3.23V5.29C16.89,6.15 19,8.83 19,12M16.5,12C16.5,10.23 15.5,8.71 14,7.97V10.18L16.45,12.63C16.5,12.43 16.5,12.21 16.5,12Z",
  delete:
    "M6,19A2,2 0 0,0 8,21H16A2,2 0 0,0 18,19V7H6V19M8,9H16V19H8V9M15.5,4L14.5,3H9.5L8.5,4H5V6H19V4H15.5Z",
  chef:
    "M12.5,1.5C10.73,1.5 9.17,2.67 8.67,4.37C8.14,4.13 7.58,4 7,4A4,4 0 0,0 3,8C3,9.82 4.24,11.41 6,11.87V19H19V11.87C20.76,11.41 22,9.82 22,8A4,4 0 0,0 18,4C17.42,4 16.86,4.13 16.33,4.37C15.83,2.67 14.27,1.5 12.5,1.5M12,10.5H13V17.5H12V10.5M9,12.5H10V17.5H9V12.5M15,12.5H16V17.5H15V12.5M6,20V21A1,1 0 0,0 7,22H18A1,1 0 0,0 19,21V20H6Z",
  back: "M20,11V13H8L13.5,18.5L12.08,19.92L4.16,12L12.08,4.08L13.5,5.5L8,11H20Z",
  edit:
    "M20.71,7.04C21.1,6.65 21.1,6 20.71,5.63L18.37,3.29C18,2.9 17.35,2.9 16.96,3.29L15.12,5.12L18.87,8.87M3,17.25V21H6.75L17.81,9.93L14.06,6.18L3,17.25Z",
  up: "M7.41,15.41L12,10.83L16.59,15.41L18,14L12,8L6,14L7.41,15.41Z",
  check: "M21,7L9,19L3.5,13.5L4.91,12.09L9,16.17L19.59,5.59L21,7Z",
  warning: "M13,14H11V10H13M13,18H11V16H13M1,21H23L12,2L1,21Z",
  down: "M7.41,8.58L12,13.17L16.59,8.58L18,10L12,16L6,10L7.41,8.58Z",
  file: "M14,2H6A2,2 0 0,0 4,4V20A2,2 0 0,0 6,22H18A2,2 0 0,0 20,20V8L14,2M18,20H6V4H13V9H18V20Z",
};

/* ---------- Elements: only textContent and attributes, never innerHTML ---------- */

export function el(name, attributes = {}, ...children) {
  const node = document.createElement(name);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

export function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

export const iconButton = (name, label, onclick, className = "") =>
  el("button", { type: "button", class: `icon ${className}`, "aria-label": label, title: label, onclick }, icon(name));

/** Opens the sidebar of Home Assistant from the header of a page. */
export const menuButton = (page) =>
  iconButton("menu", t("common.open_menu"), () =>
    page.dispatchEvent(new CustomEvent("hass-toggle-menu", { bubbles: true, composed: true }))
  );

/**
 * Home Assistant replaces the element registry while it starts (frontend#52960):
 * whoever defines an element early has to define it on the new one too.
 */
export function define(name, elementClass) {
  const register = () => {
    if (!customElements.get(name)) customElements.define(name, elementClass);
  };
  const initial = window.customElements;
  register();
  const ifReplaced = () => window.customElements !== initial && register();
  initial.whenDefined("home-assistant").then(ifReplaced);
  for (const delay of [100, 500, 1000, 5000, 15000]) setTimeout(ifReplaced, delay);
}

/** Goes to a page of Home Assistant without reloading. */
export function navigate(path, replace = false) {
  history[replace ? "replaceState" : "pushState"](null, "", path);
  window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace } }));
}

/* ---------- Calls ---------- */

export class AssistantError extends Error {
  constructor(message, code) {
    super(message);
    this.code = code;
  }
}

/** Call to the views of the integration; errors arrive already written for people. */
export async function call(hass, path, options = {}) {
  let response;
  try {
    response = await hass.fetchWithAuth(`${API}${path}`, {
      ...options,
      // Questions, results and errors come back written in this language.
      headers: { "Accept-Language": hass.language ?? "en", ...options.headers },
    });
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new AssistantError(t("error.offline"), "network");
  }
  if (response.ok) return response;
  const data = await response.json().catch(() => ({}));
  throw new AssistantError(data.message || t("error.status", { status: String(response.status) }), data.code || "network");
}

export async function callJson(hass, path, method = "GET", body) {
  const response = await call(hass, path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body && JSON.stringify(body),
  });
  try {
    return await response.json();
  } catch {
    throw new AssistantError(t("error.incomplete"), "network");
  }
}

/* ---------- Settings of the integration ---------- */

let settings = {};

/**
 * What the integration publishes: title, page addresses, currency and which features are on. The last known
 * value is kept, so a page that opens later is right from the start.
 */
export const currentSettings = () => settings;

export function useSettings(value) {
  settings = value ?? settings;
}

export async function loadSettings(hass) {
  useSettings(await callJson(hass, "/settings"));
  return settings;
}

/** Only what is reported as off is hidden. */
export const hasFeature = (name) => settings.features?.[name] !== false;

/** The name chosen in the options. */
export const assistantName = () => settings.title || t("common.assistant");

/* ---------- Files ---------- */

/** Uploads a file and returns {id, name, mime}. */
export async function uploadAttachment(hass, file, signal) {
  const form = new FormData();
  form.append("file", file, file.name);
  const response = await call(hass, "/attachments", { method: "POST", body: form, signal });
  return response.json();
}

/**
 * Address signed by Home Assistant: <img> and <video> cannot send the login.
 * It is valid for one hour and for that file only; after 50 minutes a new one is requested.
 */
export function signedUrl(cache, hass, path) {
  const cached = cache.get(path);
  if (cached && cached.until > Date.now()) return cached.url;
  const url = hass
    .callWS({ type: "auth/sign_path", path: API + path, expires: 3600 })
    .then((result) => result.path)
    .catch(() => {
      cache.delete(path);
      return null;
    });
  cache.set(path, { url, until: Date.now() + 50 * 60 * 1000 });
  return url;
}

/* ---------- Styles ---------- */

/** Text follows the size chosen by the person, in the browser or (on iOS) in the phone. */
export const TEXT_STYLE = `
:host { font-size: 1rem; }
@supports (-webkit-touch-callout: none) {
  :host { font: -apple-system-body; font-family: var(--ha-font-family-body, Roboto, Noto, sans-serif); line-height: 1.5; }
}
:host > * { font-size: max(17px, 1em); }
`;

export const BASE_STYLE = `
:host {
  --line: var(--divider-color, #dadada);
  --text: var(--primary-text-color, #212121);
  --muted: var(--secondary-text-color, #5e5e5e);
  --accent: var(--primary-color, #0288d1);
  --surface: var(--card-background-color, #fff);
  --error: var(--error-color, #b3261e);
  color: var(--text);
  background: var(--primary-background-color, #fafafa);
  font-family: var(--ha-font-family-body, Roboto, Noto, sans-serif); font-size: 16px; line-height: 1.5;
}
*, *::before, *::after { box-sizing: border-box; }
[hidden] { display: none !important; }
button, textarea { font: inherit; color: inherit; }
button { cursor: pointer; }
button:disabled { cursor: default; opacity: .45; }
:focus-visible { outline: 2px solid var(--text); outline-offset: 2px; }
svg { width: 24px; height: 24px; fill: currentColor; display: block; }
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.icon {
  flex: none; display: grid; place-items: center; width: 44px; height: 44px; padding: 0;
  border: 0; border-radius: 50%; background: none;
}
.icon:hover:not(:disabled) { background: color-mix(in srgb, currentColor 10%, transparent); }
`;
