/* The chat, used both by the page and by the dialog of the dashboards. */

import {
  AssistantError, BASE_STYLE, DISPLAYABLE_IMAGE, IMAGE_TYPES, MAX_FILE, TEXT_STYLE, assistantName, call, callJson,
  currentSettings, define, el, hasFeature, icon, iconButton, navigate, signedUrl, uploadAttachment,
} from "./common.js";
import { formatCost, formatMoment, setLocale, t } from "./i18n.js";
import { markdown } from "./markdown.js";

const MAX_ATTACHMENTS = 5;
const MAX_TEXT = 20000;
const ACCEPTED_TYPES = `${IMAGE_TYPES},application/pdf,text/plain`;
const RETRY_MS = 15000;

/* Dictation: recorded in whatever format the browser likes, sent as WAV so the server needs no decoder. */
const SAMPLE_RATE = 16000;
const MAX_SECONDS = 180;
const RECORDING_TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];
/** Anything shorter is not a sentence: it is a tap. */
const MIN_SPEECH_MS = 500;
/** How far the finger moves, in pixels, to cancel. */
const FAR_AWAY = 90;
/** The second tap of a double tap on "Send" lands on "Stop": for a moment it does not count. */
const DOUBLE_TAP_MS = 800;
/** The click that arrives right after the talk button was released. */
const AFTER_RELEASE_MS = 400;
/** Without HTTPS the browser gives no microphone: on a phone the system records instead. */
const RECORDS_HERE = Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
const talkLabel = () => t(RECORDS_HERE ? "voice.hold_to_talk" : "voice.talk");
const MICROPHONE_FAILURES = {
  NotAllowedError: "voice.blocked",
  SecurityError: "voice.blocked",
  NotFoundError: "voice.no_microphone",
  NotReadableError: "voice.busy_microphone",
};

/* Reading aloud. */
/** A twentieth of a second of silence (WAV, 8 bit): 0x80 is zero. */
const SILENCE = `data:audio/wav;base64,UklGRrQBAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YZABAACA${"gICA".repeat(133)}`;

/* Confirming a risky command: Home Assistant decides, here there are only the question and the buttons. */
/** A tap meant for what was there before must not land on buttons that have just appeared. */
const JUST_SHOWN_MS = 700;
/** Home Assistant answers sooner; after this the connection is considered lost. */
const COMMAND_TIMEOUT_MS = 30000;

/** While it works only one of these phrases is visible. */
const ACTIVITIES = {
  search_archive: "searching",
  read_entry: "searching",
  archive_history: "looking_back",
  save_entry: "saving",
  save_recipe: "saving_recipe",
  update_entry: "saving",
  record_event: "saving",
  set_due_date: "saving_due_date",
  list_due_dates: "reading_due_dates",
  link_entry: "saving",
  read_attachment: "reading_attachment",
  find_entities: "looking_at_home",
  read_entities: "looking_at_home",
  entity_history: "looking_back",
  statistics: "calculating",
  energy: "reading_energy",
  energy_bills_summary: "reading_bills",
  expense_planner_finances: "reading_finances",
  camera_events: "looking_at_cameras",
  camera_look: "looking_at_cameras",
  camera_status: "looking_at_cameras",
  open_page: "reading_page",
  search_web: "searching_web",
  // It may also stop and ask for confirmation: it must not look already done.
  control_home: "checking_command",
  run_confirmed: "running_command",
};
/** Tools of other integrations and of extra servers have no phrase of their own. */
const activity = (tool) => t(`activity.${ACTIVITIES[tool] ?? "thinking"}`);

/* ---------- Event stream ---------- */

/** Reads the events as they arrive, even when they are split in the middle. */
async function* readEvents(body) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let rest = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      rest += done ? decoder.decode() : decoder.decode(value, { stream: true });
      const blocks = rest.replace(/\r\n/g, "\n").split("\n\n");
      rest = blocks.pop();
      for (const block of blocks) {
        let name = "message";
        const data = [];
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) name = line.slice(6).trim();
          else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
        }
        if (!data.length) continue;
        try {
          yield { name, data: JSON.parse(data.join("\n")) };
        } catch {
          // Truncated event: whoever reads notices that the end is missing.
        }
      }
      if (done) return;
    }
  } finally {
    reader.releaseLock();
  }
}

/* ---------- Dictation ---------- */

/** WAV PCM 16 bit mono at 16 kHz, three minutes at most; `seconds` is the length of the original. */
async function toWav(source) {
  // Decoding in a 16 kHz context the audio comes out already resampled.
  const audio = await new OfflineAudioContext(1, 1, SAMPLE_RATE).decodeAudioData(await source.arrayBuffer());
  const count = Math.min(audio.length, SAMPLE_RATE * MAX_SECONDS);
  const channels = Array.from({ length: audio.numberOfChannels }, (_, n) => audio.getChannelData(n));
  const data = new DataView(new ArrayBuffer(44 + count * 2));
  const tag = (offset, text) => [...text].forEach((c, n) => data.setUint8(offset + n, c.charCodeAt(0)));
  tag(0, "RIFF");
  data.setUint32(4, 36 + count * 2, true);
  tag(8, "WAVEfmt ");
  data.setUint32(16, 16, true);
  data.setUint16(20, 1, true); // PCM
  data.setUint16(22, 1, true); // mono
  data.setUint32(24, SAMPLE_RATE, true);
  data.setUint32(28, SAMPLE_RATE * 2, true);
  data.setUint16(32, 2, true);
  data.setUint16(34, 16, true);
  tag(36, "data");
  data.setUint32(40, count * 2, true);
  for (let i = 0; i < count; i += 1) {
    let sum = 0;
    for (const channel of channels) sum += channel[i];
    data.setInt16(44 + i * 2, Math.max(-1, Math.min(1, sum / channels.length)) * 0x7fff, true);
  }
  return { wav: new Blob([data], { type: "audio/wav" }), seconds: audio.duration };
}

/** Sends the recording and returns the text, empty if there were no words. */
async function transcribe(hass, wav, signal) {
  const form = new FormData();
  form.append("file", wav, "dictation.wav");
  const response = await call(hass, "/transcription", { method: "POST", body: form, signal });
  try {
    return (await response.json()).text.trim();
  } catch {
    throw new AssistantError(t("error.incomplete"), "network");
  }
}

const release = (stream) => stream?.getTracks().forEach((track) => track.stop());

/** "1:05" */
const clock = (seconds) => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;

/* ---------- "Read answers aloud" ---------- */

/**
 * The choice is kept in Home Assistant, per user. Here it holds for the whole window,
 * so the page and the dialog of the dashboards agree.
 */
const preference = { read: false, choices: 0, unsaved: false, queue: Promise.resolve() };
const PREFERENCE_KEY = "household_assistant";

const readsAloud = () => preference.read && hasFeature("speaking");

const userData = async (hass) =>
  (await hass.callWS({ type: "frontend/get_user_data", key: PREFERENCE_KEY }))?.value;

/** What was chosen here, even while loading or if it could not be saved, wins over what arrives. */
async function loadPreference(hass) {
  if (preference.unsaved) return;
  const { choices } = preference;
  const saved = await userData(hass);
  if (preference.choices === choices) preference.read = saved?.read_aloud === true;
}

/** One save at a time: the last choice is also the last one written. */
function savePreference(hass, read) {
  Object.assign(preference, { read, unsaved: true });
  const choice = (preference.choices += 1);
  const save = async () => {
    if (preference.choices !== choice) return;
    // Anything else saved under the same key stays.
    const value = { ...(await userData(hass)), read_aloud: read };
    await hass.callWS({ type: "frontend/set_user_data", key: PREFERENCE_KEY, value });
    if (preference.choices === choice) preference.unsaved = false;
  };
  preference.queue = preference.queue.then(save, save);
  return preference.queue;
}

/* ---------- Small helpers ---------- */

const FIELDS = new Set(["title", "text", "append_text", "keywords", "place", "status", "type", "data"]);
const fieldName = (field) => (FIELDS.has(field) ? t(`field.${field}`) : field);

const cameraName = (id) => {
  const name = String(id).replace(/^cam(era)?[-_]/, "").replace(/[-_]+/g, " ");
  return name.charAt(0).toUpperCase() + name.slice(1);
};

const byTouch = () => matchMedia("(pointer: coarse)").matches;

const emptyConversation = () => ({ id: null, messages: [], turn: null, lastId: 0, loaded: true, cost: null, currency: null });

const STYLE = `
:host { display: flex; flex-direction: column; min-width: 0; min-height: 0; container-type: inline-size; }
.icon { width: 48px; height: 48px; }
.notice {
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; max-height: 40%; padding: 10px 16px; overflow-y: auto;
  border-bottom: 1px solid var(--line);
  background: color-mix(in srgb, var(--error) 14%, var(--surface));
}
.notice p { flex: 1 1 200px; margin: 0; }
.scroller { flex: 1; min-height: 48px; overflow-y: auto; overscroll-behavior: contain; }
.column { max-width: 760px; margin: 0 auto; padding: 0 16px; }
.messages { display: flex; flex-direction: column; gap: 20px; padding-block: 20px 28px; }
.welcome { padding-block: clamp(32px, 14vh, 128px) 24px; }
.welcome.short { padding-block: 4px 0; }
.welcome h2 { max-width: 18ch; margin: 0 0 12px; font-size: 1.7em; font-weight: 400; line-height: 1.12; letter-spacing: -.015em; }
.welcome > p { max-width: 52ch; margin: 0 0 8px; }
.welcome .small { font-size: .85em; color: var(--muted); }
.examples { list-style: none; margin: 24px 0 0; padding: 0; border-top: 1px solid var(--line); }
.examples li { border-bottom: 1px solid var(--line); }
.examples button { width: 100%; min-height: 48px; padding: 12px 0; border: 0; background: none; text-align: start; }
.examples button:hover { text-decoration: underline; text-underline-offset: 3px; }

.proposals { margin-top: 32px; }
.proposals h3 { margin: 0 0 8px; font-size: .85em; font-weight: 500; color: var(--muted); }
.proposals h3:focus { outline: 0; }
.proposals ul { display: grid; gap: 8px; margin: 0; padding: 0; list-style: none; }
.proposal { padding: 12px 14px; border: 1px solid var(--line); border-radius: 6px; background: var(--surface); overflow-wrap: anywhere; }
.proposal p { margin: 0 0 4px; }
.reason { font-size: .85em; color: var(--muted); }
.changes summary { padding: 12px 0; font-size: .85em; cursor: pointer; }
.changes dl { max-height: 20em; margin: 0; overflow-y: auto; font-size: .85em; }
.changes dt { margin-top: 8px; color: var(--muted); }
.changes dd { margin: 2px 0 0; white-space: pre-wrap; }
.changes del { color: var(--muted); }
.changes ins { text-decoration-color: var(--accent); text-underline-offset: 3px; }
.choices { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }

.message { min-width: 0; overflow-wrap: anywhere; }
.user { align-self: flex-end; max-width: min(86%, 560px); }
.user .text {
  width: fit-content; margin-inline-start: auto; padding: 10px 14px;
  border-radius: 14px 14px 2px 14px; white-space: pre-wrap;
  background: color-mix(in srgb, var(--accent) 18%, var(--surface));
}
.text > :first-child { margin-top: 0; }
.text > :last-child { margin-bottom: 0; }
.text p { margin: 0 0 12px; white-space: pre-line; }
.text :is(h3, h4, h5, h6) { margin: 20px 0 6px; font-size: 1.06em; font-weight: 500; line-height: 1.3; }
.text :is(ul, ol) { margin: 0 0 12px; padding-inline-start: 1.8em; }
.text li { margin: 4px 0; }
.text li :is(ul, ol) { margin-bottom: 0; }
.text a { color: inherit; text-decoration-color: var(--accent); text-decoration-thickness: 2px; text-underline-offset: 3px; }
.text code { padding: 1px 5px; border-radius: 4px; background: color-mix(in srgb, var(--text) 9%, transparent); font: .9em var(--ha-font-family-code, ui-monospace, monospace); }
.text pre { margin: 0 0 12px; padding: 12px; overflow-x: auto; border-radius: 6px; background: color-mix(in srgb, var(--text) 7%, transparent); }
.text pre code { padding: 0; background: none; overflow-wrap: normal; }
.text blockquote { margin: 0 0 12px; padding-inline-start: 16px; border-inline-start: 2px solid var(--line); color: var(--muted); }
.text hr { margin: 16px 0; border: 0; border-top: 1px solid var(--line); }
.table { margin: 0 0 12px; overflow-x: auto; }
table { border-collapse: collapse; font-size: .92em; font-variant-numeric: tabular-nums; }
th, td { padding: 6px 16px 6px 0; border-bottom: 1px solid var(--line); text-align: start; vertical-align: top; overflow-wrap: normal; }
th { font-weight: 500; }

.activity { margin: 0; color: var(--muted); }
.activity::after { content: "…"; display: inline-block; overflow: hidden; vertical-align: bottom; width: 1.2em; animation: dots 1.4s steps(4, jump-none) infinite; }
@keyframes dots { from { width: 0; } }
.row { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; padding-bottom: 8px; }
.row > p { flex: 1 1 9em; margin: 0; line-height: 1.3; }
.row small { display: block; font-size: .85em; color: var(--muted); }
.clock { font-size: 1.5em; line-height: 1.2; font-variant-numeric: tabular-nums; }
.lamp { display: none; width: 14px; height: 14px; margin-inline-end: 8px; border-radius: 50%; background: var(--error); }
.recording .lamp { display: inline-block; animation: blink 1s ease-in-out infinite alternate; }
.recording.cancels .lamp { background: var(--muted); animation: none; }
@keyframes blink { to { opacity: .25; } }
@keyframes spin { to { rotate: 1turn; } }
@media (prefers-reduced-motion: reduce) {
  .activity::after, .recording .lamp, form .loading::after { animation: none; }
  .lever::after { transition: none; }
}
.reading { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; margin-bottom: 8px; }
.messages:not(.with-voice) .reading { display: none; }
.reading p { flex: 1 1 9em; margin: 0; line-height: 1.3; }
.listen { display: flex; align-items: center; gap: 6px; padding-inline-start: 12px; }
.listen.playing, .listen.playing:hover { border-color: transparent; background: var(--text); color: var(--surface); }
.listen[aria-disabled="true"] { cursor: default; opacity: .45; }
.confirmation { margin-top: 12px; padding: 16px; border: 2px solid var(--text); border-radius: 12px; background: var(--surface); }
.confirmation p { margin: 0 0 12px; line-height: 1.35; }
.confirmation .warning { display: flex; gap: 8px; }
.warning svg { flex: none; }
/* Alike and well apart: yes must not look like the easy way out. */
.confirmation .answers { display: flex; flex-wrap: wrap; gap: 24px; margin-top: 20px; }
.answers .choice { flex: 1 1 9em; }
p.confirmation-closed { margin: 12px 0 0; }
.saves { display: grid; gap: 8px; margin-top: 12px; }
.saved {
  display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px;
  padding: 10px 8px 10px 14px; border: 1px solid var(--line); border-radius: 6px; background: var(--surface);
}
.saved > :first-child { flex: 1 1 180px; min-width: 0; }
.saved .commands { display: flex; flex-wrap: wrap; gap: 8px; margin-inline-start: auto; }
.saved small { display: block; font-size: .85em; color: var(--muted); }
.saved.undone .summary { text-decoration: line-through; color: var(--muted); }
.saved .failure { flex-basis: 100%; }
.text-button {
  min-height: 48px; padding: 4px 16px; border: 1px solid color-mix(in srgb, var(--text) 55%, transparent); border-radius: 24px;
  background: none; font-weight: 500; line-height: 1.25;
}
.text-button:hover:not(:disabled) { background: color-mix(in srgb, var(--text) 8%, transparent); }
.outcome { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; margin-top: 10px; }
.outcome p, .failure { margin: 0; }
.outcome p { flex: 0 1 auto; }
.outcome.error p::before, .failure::before { content: "! "; font-weight: 700; color: var(--error); }
.user .outcome { justify-content: flex-end; }

.attachments { display: flex; flex-wrap: wrap; gap: 8px; margin: 0; padding: 0; list-style: none; }
.user .attachments { justify-content: flex-end; margin-bottom: 8px; }
.attachment {
  display: flex; align-items: center; gap: 8px; max-width: 100%; min-height: 48px; padding: 4px 12px 4px 8px;
  border: 1px solid var(--line); border-radius: 6px; background: var(--surface); color: inherit; text-decoration: none;
}
.attachment > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.attachment svg { flex: none; }
.attachment:has(img) { padding: 0; overflow: hidden; }
.attachment img { display: block; width: 168px; height: 126px; object-fit: cover; }
/* The same room even before the picture arrives: the messages below do not move. */
.attachment.picture { flex-direction: column; justify-content: center; width: 170px; height: 128px; }
.picture > span { max-width: 100%; }

/* Short of room, the thumbnails shrink first, then the voice row: the buttons never move. */
form { display: flex; flex: 0 1 auto; min-height: 0; border-top: 1px solid var(--line); background: var(--surface); padding-block: 8px; }
form > .column { display: flex; flex: 1; flex-direction: column; min-width: 0; }
form > .column > * { flex: none; }
form .row { flex: 0 100000 auto; min-height: 0; overflow: hidden; }
form .ready { flex: 0 10000000 auto; min-height: 0; overflow-y: auto; }
form .photo-choices { flex: 0 1 auto; min-height: 56px; overflow-y: auto; }
form .note { margin: 0; padding-bottom: 8px; }
.ready h2 { margin: 0; padding-bottom: 8px; font-size: 1.1em; font-weight: 500; line-height: 1.3; }
.photo-choices { display: flex; flex-wrap: wrap; gap: 8px; }
.choice {
  flex: 1 1 auto; display: flex; align-items: center; justify-content: center; gap: 8px; max-width: 100%; min-height: 56px;
  padding: 6px 12px; border: 1px solid color-mix(in srgb, var(--text) 55%, transparent); border-radius: 28px;
  background: none; font-weight: 500; line-height: 1.2;
}
.choice svg { flex: none; }
.choice:hover:not(:disabled) { background: color-mix(in srgb, var(--text) 8%, transparent); }
form .attachments { padding-bottom: 8px; }
form .attachment { position: relative; padding: 0; }
form .attachment img { width: auto; height: clamp(56px, 14vh, 112px); min-width: 56px; max-width: 168px; }
form .attachment > svg { margin-inline-start: 8px; }
form .attachment > .name {
  display: -webkit-box; max-width: 14em; max-height: 2.6em; padding-inline-end: 48px; white-space: normal; overflow-wrap: anywhere;
  line-height: 1.3; -webkit-box-orient: vertical; -webkit-line-clamp: 2;
}
form .loading > :is(img, .name) { opacity: .5; }
form .loading::after {
  content: ""; position: absolute; inset: 0; width: 24px; height: 24px; margin: auto; border: 3px solid var(--text);
  border-top-color: transparent; border-radius: 50%; animation: spin 1s linear infinite;
}
.remove { position: absolute; top: 0; inset-inline-end: 0; z-index: 1; }
.remove:hover:not(:disabled) { background: none; }
.remove svg { width: 28px; height: 28px; padding: 4px; border-radius: 50%; background: rgb(0 0 0 / .7); color: #fff; }

.footer { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0 16px; margin-bottom: -4px; }
.cost { flex: 1 1 8em; max-width: max-content; margin: 0; font-size: .85em; line-height: 1.35; color: var(--muted); font-variant-numeric: tabular-nums; }
.switch {
  display: flex; align-items: center; gap: 8px; min-height: 48px; padding: 4px 0; border: 0; background: none;
  line-height: 1.2; text-align: start;
}
.switch svg { flex: none; }
@media (hover: hover) { .switch:hover > span { text-decoration: underline; text-underline-offset: 3px; } }
.lever { flex: none; width: 2.7em; height: 1.6em; padding: .2em; border: 2px solid currentColor; border-radius: 1em; }
.lever::after { content: ""; display: block; height: 100%; aspect-ratio: 1; border-radius: 50%; background: currentColor; transition: translate .15s; }
[aria-checked="true"] > .lever { border-color: var(--text); background: var(--text); color: var(--surface); }
[aria-checked="true"] > .lever::after { translate: 1.1em; }
.composer { position: relative; display: flex; align-items: flex-end; gap: 4px; margin-inline: -8px; }
textarea {
  flex: 1; min-width: 0; min-height: 48px; padding: 11px 16px; resize: none;
  border: 1px solid color-mix(in srgb, var(--text) 50%, transparent); border-radius: 24px;
  background: var(--primary-background-color, #fafafa); line-height: 1.4;
}
textarea::placeholder { color: var(--muted); opacity: 1; }
textarea:focus-visible { outline-offset: 0; }
/* Measures the room the hint of the box needs at the current text size. */
.measure { position: absolute; visibility: hidden; pointer-events: none; line-height: 1.4; white-space: nowrap; }
.composer.wrapped { flex-wrap: wrap; }
.wrapped textarea { flex: 1 0 100%; order: -1; }
.composer > :not(.main, .measure) { margin-bottom: 4px; }
.main { width: 56px; height: 56px; margin-inline-start: auto; background: var(--text); color: var(--surface); }
.main svg { width: 28px; height: 28px; }
.main:hover:not(:disabled), .choice.primary, .choice.primary:hover:not(:disabled) {
  background: color-mix(in srgb, var(--text) 86%, var(--surface)); color: var(--surface);
}
.hold { touch-action: none; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; }
.hold.records, .hold.records:hover:not(:disabled) { background: var(--error); color: #fff; }
.hold.records.cancels, .hold.records.cancels:hover:not(:disabled) { background: color-mix(in srgb, var(--text) 60%, var(--surface)); color: var(--surface); }
.main.records { box-shadow: 0 0 0 6px color-mix(in srgb, var(--error) 30%, transparent); }
.main.cancels { box-shadow: none; }
.hold[aria-disabled="true"] { cursor: default; opacity: .45; }
.take-photo { display: none; }
@media (pointer: coarse) { .take-photo { display: grid; } }
@container (min-width: 600px) { .column { padding-inline: 24px; } }

.footage { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 0; padding: 0; list-style: none; }
.shot {
  display: block; width: 10.5em; min-width: 168px; max-width: 100%; padding: 0; border: 1px solid var(--line); border-radius: 6px; overflow: hidden;
  background: var(--surface); text-align: start;
}
.frame { position: relative; display: grid; place-items: center; min-height: 96px; padding: 8px; background: #161616; color: #fff; font-size: .85em; line-height: 1.35; text-align: center; }
.frame img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.frame svg { position: relative; width: 40px; height: 40px; padding: 8px; border-radius: 50%; background: rgb(0 0 0 / .6); }
.caption { display: block; padding: 6px 8px; font-size: .85em; line-height: 1.35; }
.caption small { display: block; font-size: inherit; color: var(--muted); }
.viewer {
  width: 100vw; max-width: none; height: 100dvh; max-height: none; margin: 0; border: 0;
  padding: env(safe-area-inset-top) 0 env(safe-area-inset-bottom); background: #000; color: #fff;
}
.viewer[open] { display: grid; grid-template-rows: auto minmax(0, 1fr); }
.viewer header { display: flex; align-items: center; gap: 12px; padding: 4px 4px 4px 16px; }
.viewer header p { flex: 1; margin: 0; }
.viewer :focus-visible { outline-color: #fff; }
.viewer :is(img, video) { width: 100%; height: 100%; object-fit: contain; }
.viewer .empty { place-self: center; margin: 0; padding: 24px; text-align: center; }
`;

/* ---------- Chat ---------- */

/**
 * Messages and the box to write in.
 * It tells its container about "changed" (the list of conversations is different), "conversation" (another one
 * is shown), "retry" (the person or the timer want to load again) and "navigate" (another page is about to
 * open: whoever cancels the event takes care of it).
 */
class AssistantChat extends HTMLElement {
  constructor() {
    super();
    this._opened = new Map();
    this._signed = new Map();
    this._current = emptyConversation();
    this._draft = [];
    // After a photo, the box gives way to the question of what to do with it.
    this._asksAboutPhoto = false;
    // Sending was already requested: it leaves on its own as soon as it can.
    this._deferred = false;
    this._dictation = null;
    // The answer being read aloud, from the request of its first part to the end of the last one.
    this._reading = null;
    // Why the last one stopped: {speech, text}, next to its "Listen".
    this._readingNote = null;
    this._audio = new Audio();
    this._unlocked = false;
    // The button under the finger, and the event that released it last time.
    this._held = null;
    this._released = null;
    this._active = false;
    this.compact = false;
    this.attachShadow({ mode: "open" });
  }

  /** The first one builds the chat, so it has to come before anything else. */
  set hass(hass) {
    const before = this._hass;
    this._hass = hass;
    setLocale(hass);
    if (!before) this._build();
    const back = before?.connected === false && hass.connected;
    if (!before || back) this._loadPreference();
    if (back) this._retryAll();
  }

  get hass() {
    return this._hass;
  }

  /** Identifier of the conversation shown, or null if it is new. */
  get conversation() {
    return this._current.id;
  }

  get busy() {
    return Boolean(this._current.turn);
  }

  /** True if there is text or an attachment not sent yet. */
  get hasDraft() {
    return Boolean(this._area.value.trim() || this._draft.length);
  }

  /** True if replacing this chat would lose something that is only here. */
  get unfinished() {
    return this.hasDraft || Boolean(this._dictation) || (this.busy && !this.conversation)
      || this._current.messages.some((m) => m.unsent);
  }

  get viewerOpen() {
    return this._viewer.open;
  }

  connectedCallback() {
    this._active = true;
    this._loadPreference();
    if (this._draft.length) this._showDraft();
    // On the window, before whoever listens on the document: Esc cancels the voice and closes nothing else.
    this._onEscape = (e) => {
      if (e.key !== "Escape" || !this._dictation) return;
      e.preventDefault();
      e.stopPropagation();
      this._giveUp();
    };
    window.addEventListener("keydown", this._onEscape, true);
    this._onReturn = () => {
      if (document.visibilityState !== "visible") {
        // The microphone does not stay open in a hidden page; what was said goes into the box.
        this._stopRecording(false);
        return;
      }
      // Timers stop in the background: a confirmation may have expired meanwhile.
      this._expire(this._current);
      if (!this._notice.hidden || !this._current.loaded) this._retryAll();
    };
    document.addEventListener("visibilitychange", this._onReturn);
    window.addEventListener("online", this._onReturn);
    // Before the layout the box has no size; later it changes with the space and with the text size.
    this._sizes = new ResizeObserver(() => this._layoutBox());
    this._sizes.observe(this);
    this._sizes.observe(this._probe);
  }

  disconnectedCallback() {
    this._active = false;
    this._held = null;
    this._dropDictation();
    this._silence();
    this._deferred = false;
    for (const attachment of this._draft) this._releaseNode(attachment);
    this._sizes.disconnect();
    window.removeEventListener("keydown", this._onEscape, true);
    document.removeEventListener("visibilitychange", this._onReturn);
    window.removeEventListener("online", this._onReturn);
    clearTimeout(this._retryTimer);
    // Only the listening ends: the answer goes on in Home Assistant and is there when the chat reopens.
    for (const conversation of new Set([this._current, ...this._opened.values()])) {
      conversation.turn?.controller.abort();
      if (conversation.id) conversation.loaded = false;
    }
  }

  /* ----- Commands for the container ----- */

  focusInput() {
    this._focus(this._photoChoices.hidden ? this._area : this._sendPhoto);
  }

  /** Moves the focus; by touch, on buttons, without the outline. */
  _focus(node) {
    node.focus({ preventScroll: true, ...(node !== this._area && byTouch() && { focusVisible: false }) });
  }

  /** New conversation, with the cursor in the box; what is written and not sent stays there. */
  startNew() {
    this._switchTo(emptyConversation());
    this._loadProposals();
    this.focusInput();
  }

  /** Puts a text in the box, to be completed by voice or typing: on its own it is not sent. */
  suggest(text) {
    this._suggestion = text;
    this._area.value = text;
    this._updateForm();
    this.focusInput();
  }

  /** Sends at once on behalf of the person, without asking what to do with the files. */
  send(text, files = []) {
    this._area.value = text;
    // If a file is not accepted, the reason stays above the box and the person decides.
    if (this._add(files)) this._submit();
  }

  async open(id) {
    let conversation = this._opened.get(id);
    if (!conversation) {
      conversation = { ...emptyConversation(), id, loaded: false };
      this._opened.set(id, conversation);
    }
    this._switchTo(conversation);
    if (!conversation.turn) await this._loadMessages(conversation);
  }

  async reload() {
    this._loadProposals();
    if (!this._current.loaded && !this._current.turn) await this._loadMessages(this._current);
  }

  /** Shows a failure at the top and tries again on its own; null removes it. */
  notify(error) {
    clearTimeout(this._retryTimer);
    this._notice.hidden = !error;
    if (!error) return;
    if (this._noticeText.textContent !== error.message) this._noticeText.textContent = error.message;
    this._retryTimer = setTimeout(() => {
      if (document.visibilityState === "visible") this._retryAll();
    }, RETRY_MS);
  }

  /** The settings of the integration arrived or changed: features that are off disappear. */
  applySettings() {
    if (!this._hass) return;
    if (!hasFeature("speaking")) this._silence();
    if (!hasFeature("dictation")) this._dropDictation();
    this._showPreference();
    this._showCost();
    if (!this._current.messages.length) this._showMessages();
    this._updateForm();
  }

  _retryAll() {
    this._emit("retry");
  }

  _emit(name) {
    this.dispatchEvent(new CustomEvent(name));
  }

  /* ----- Structure ----- */

  _build() {
    this._noticeText = el("p");
    this._notice = el(
      "div",
      { class: "notice", role: "alert", hidden: true },
      this._noticeText,
      el("button", { type: "button", class: "text-button", onclick: () => this._retryAll() }, t("common.retry"))
    );
    this._messages = el("div", { class: "column messages", role: "group", "aria-label": t("chat.messages") });
    this._scroller = el("div", { class: "scroller", tabindex: "-1" }, this._messages);
    this._status = el("div", { class: "visually-hidden", role: "status" });

    this._area = el("textarea", {
      rows: "1",
      maxlength: String(MAX_TEXT),
      "aria-label": t("chat.message"),
      placeholder: t("chat.placeholder"),
      enterkeyhint: "send",
      oninput: () => {
        this._deferred = false;
        this._updateForm();
      },
      onkeydown: (e) => {
        // On a phone Enter starts a new line: the button sends.
        if (e.key !== "Enter" || e.shiftKey || e.isComposing || byTouch()) return;
        e.preventDefault();
        // Enter held down, for example on the bar that opens the dialog, does not send.
        if (!e.repeat) this._submit();
      },
    });
    this._fileField = this._createFileField({ accept: ACCEPTED_TYPES, multiple: true });
    this._cameraField = this._createFileField({ accept: IMAGE_TYPES, capture: "environment" });
    this._draftList = el("ul", { class: "attachments", "aria-label": t("draft.list"), hidden: true });
    this._note = el("p", { class: "note", role: "alert", hidden: true });
    // Only one of the two is visible, in the same place: the microphone if there is nothing to send.
    this._sendButton = el("button", { type: "submit", class: "icon main" });
    this._microphone = this._holdable(
      el("button", { type: "button", class: "icon main hold" }, icon("microphone"))
    );
    const cancel = (label, onclick) =>
      el("button", { type: "button", class: "text-button", "aria-label": label, onclick }, t("common.cancel"));
    this._lamp = el("span", { class: "lamp", "aria-hidden": "true" });
    this._dictationPhase = el("p");
    // "timer" is not read out every second: _announce tells the steps.
    this._clock = el("span", { class: "clock", role: "timer" });
    this._cancelDictation = cancel(t("voice.cancel_recording"), () => this._giveUp());
    this._dictationRow = el(
      "div",
      { class: "row dictation", hidden: true },
      this._dictationPhase,
      this._clock,
      this._cancelDictation
    );
    this._deferredText = el("p");
    this._deferredRow = el(
      "div",
      { class: "row", hidden: true },
      this._deferredText,
      cancel(t("deferred.cancel"), () => {
        this._deferred = false;
        this._announce(t("deferred.cancelled"));
        this._updateForm();
      })
    );
    const choice = (name, label, onclick, className = "") =>
      el("button", { type: "button", class: `choice ${className}`, onclick }, icon(name), el("span", {}, label));
    this._question = el("h2", { id: "photo-question" });
    this._sendPhoto = choice("send", t("chat.send"), () => this._submit(), "primary");
    this._anotherPhoto = choice("camera", "", () => this._lastField.click());
    this._talkPhoto = this._holdable(choice("microphone", talkLabel(), null, "hold"));
    this._writePhoto = choice("edit", "", () => {
      this._asksAboutPhoto = false;
      this._updateForm();
      this._area.focus({ preventScroll: true });
    });
    this._photoChoices = el(
      "div",
      { class: "photo-choices", role: "group", "aria-labelledby": "photo-question", hidden: true },
      this._sendPhoto,
      this._anotherPhoto,
      this._talkPhoto,
      this._writePhoto
    );
    this._probe = el("span", { class: "measure", "aria-hidden": "true" }, t("chat.placeholder"));
    this._systemRecorder = el("input", {
      type: "file",
      hidden: true,
      accept: "audio/*",
      capture: true,
      onchange: (e) => {
        const [file] = e.target.files;
        e.target.value = "";
        if (!file || !this._active || this._dictation || this._dictatedChat !== this._current) return;
        if (file.size > MAX_FILE) {
          this._showNote(t("voice.too_large"));
          return;
        }
        this._deferred = false;
        this._dictation = { controller: new AbortController(), send: true };
        this._transcribe(this._dictation, file);
      },
    });
    // Not a live region: it changes several times during an answer and must not interrupt a screen reader.
    this._costRow = el("p", { class: "cost", hidden: true });
    this._switch = el(
      "button",
      { type: "button", class: "switch", role: "switch", onclick: () => this._chooseReading(!preference.read) },
      icon("muted"),
      el("span", {}, t("reading.switch")),
      el("span", { class: "lever", "aria-hidden": "true" })
    );
    this._footer = el("div", { class: "footer" }, this._switch, this._costRow);
    this._composer = el(
      "div",
      { class: "composer" },
      iconButton("attach", t("draft.attach"), () => this._fileField.click()),
      iconButton("camera", t("draft.take_photo"), () => this._cameraField.click(), "take-photo"),
      this._area,
      this._microphone,
      this._sendButton,
      this._probe
    );
    const form = el(
      "form",
      {
        onsubmit: (e) => {
          e.preventDefault();
          const { turn } = this._current;
          if (!turn) this._submit();
          else if (performance.now() - turn.start > DOUBLE_TAP_MS) this._stop();
        },
      },
      el(
        "div",
        { class: "column" },
        this._note,
        this._dictationRow,
        this._deferredRow,
        el("div", { class: "ready" }, this._question, this._draftList),
        this._photoChoices,
        this._composer,
        this._footer,
        this._fileField,
        this._cameraField,
        this._systemRecorder
      )
    );
    // If the recording ended on its own, another button may appear under the finger: lifting it presses nothing.
    const neverPressed = (e) => {
      const before = this._released;
      if (!e.detail || !before || e.timeStamp - before.timeStamp > AFTER_RELEASE_MS) return;
      if (Math.hypot(e.clientX - before.clientX, e.clientY - before.clientY) > 20) return;
      e.preventDefault();
      e.stopPropagation();
    };
    form.addEventListener("click", neverPressed, true);
    this._viewer = el("dialog", {
      class: "viewer",
      "aria-label": t("camera.viewer"),
      onclose: () => {
        this._viewer.replaceChildren();
        if (!this.shadowRoot.activeElement) this._scroller.focus();
        if (history.state?.assistantViewer) history.back();
      },
    });
    this.shadowRoot.append(
      el("style", {}, BASE_STYLE + TEXT_STYLE + STYLE),
      this._notice,
      this._scroller,
      form,
      this._status,
      this._viewer
    );
    this._showMessages();
    this._showPreference();
    this._updateForm();
  }

  _createFileField(attributes) {
    const field = el("input", {
      type: "file",
      hidden: true,
      ...attributes,
      onchange: () => {
        const files = [...field.files];
        field.value = "";
        this._lastField = field;
        this._add(files, true);
      },
    });
    return field;
  }

  _announce(text) {
    this._status.textContent = text;
  }

  /* ----- Calls ----- */

  _call(path, options) {
    return call(this._hass, path, options);
  }

  /** Also for the list of the page. */
  json(path, method, body) {
    return callJson(this._hass, path, method, body);
  }

  _sign(path) {
    return signedUrl(this._signed, this._hass, path);
  }

  /* ----- Conversations ----- */

  _switchTo(conversation) {
    // What is being dictated or sent in one chat must not end up in another.
    if (conversation !== this._current) {
      this._deferred = false;
      this._dropDictation();
      this._silence();
    }
    this._current = conversation;
    this._showMessages();
    this._updateForm();
    // The first screen is read from the top, a conversation from the bottom.
    this._scroller.scrollTop = conversation.messages.length ? this._scroller.scrollHeight : 0;
    this._emit("conversation");
  }

  async _loadMessages(conversation) {
    const data = await this.json(`/conversations/${conversation.id}/messages`);
    if (conversation.turn) return;
    const { messages } = data;
    this._setCost(conversation, data);
    // A message that never reached the server stays here, with its "Try again".
    const pending = conversation.messages.filter(
      (m) => m.unsent && !this._arrived(messages, m, conversation.lastId)
    );
    // The parts already read aloud are not paid for again.
    const speeches = new Map(conversation.messages.map((m) => [m.id, m.speech]));
    const confirmations = new Map(conversation.messages.map((m) => [m.id, m.confirmation]));
    conversation.messages = [
      ...messages.map((m) => ({
        id: m.id,
        speech: speeches.get(m.id),
        confirmation: confirmations.get(m.id),
        role: m.role,
        text: m.text,
        attachments: m.data?.attachments ?? [],
        media: m.data?.media ?? [],
        operations: (m.data?.operations ?? []).map((o) => ({ ...o })),
        outcome: m.data?.interrupted ? { text: t("chat.interrupted") } : null,
      })),
      ...pending,
    ];
    conversation.lastId = Math.max(0, ...messages.map((m) => m.id));
    conversation.loaded = true;
    // A question still open, arrived while nobody was listening here. During an answer the stream brings it.
    const last = conversation.messages[messages.length - 1];
    const open = data.in_progress ? null : data.confirmation;
    if (open && last?.role === "assistant" && !this._findConfirmation(conversation, open.id)) {
      this._askConfirmation(conversation, last, open);
    }
    // Before the form: a waiting message must not leave on top of an answer still arriving.
    if (data.in_progress && this._active) this._resume(conversation);
    if (conversation === this._current) {
      this._showMessages();
      this._updateForm();
      this._scroller.scrollTop = this._scroller.scrollHeight;
    }
  }

  _arrived(messages, message, lastId) {
    return messages.some((m) => m.id > lastId && m.role === "user" && m.text.trim() === message.text.trim());
  }

  /* ----- Messages ----- */

  _setCost(conversation, { cost, currency }) {
    Object.assign(conversation, { cost, currency: currency ?? conversation.currency });
    // The row belongs to the chat shown: if this is another one, the figure stays.
    this._showCost();
  }

  /** No row until there is a message and a real figure from the server. */
  _showCost() {
    const { cost, currency, messages } = this._current;
    this._costRow.hidden = !messages.length || typeof cost !== "number";
    if (!this._costRow.hidden) {
      this._costRow.textContent = t("chat.cost", { cost: formatCost(cost, currency ?? currentSettings().currency) });
    }
  }

  _showMessages() {
    this._showCost();
    const { messages, loaded } = this._current;
    if (!loaded && !messages.length) {
      this._messages.replaceChildren(el("p", { class: "activity" }, t("chat.loading")));
    } else if (!messages.length) {
      this._messages.replaceChildren(this._welcome());
    } else {
      this._messages.replaceChildren(...messages.map((m) => this._messageNode(m)));
    }
  }

  _welcome() {
    const how = !hasFeature("dictation") ? "welcome.write" : RECORDS_HERE ? "welcome.hold" : "welcome.tap";
    return el(
      "section",
      // The dialog of the dashboards has less room, and proposals stay in the page.
      { class: this.compact ? "welcome short" : "welcome" },
      el("h2", {}, t("welcome.title")),
      el("p", {}, t(how)),
      el("p", { class: "small" }, t("welcome.shared")),
      el(
        "ul",
        { class: "examples", "aria-label": t("welcome.examples") },
        ...this._examples().map((text) =>
          el(
            "li",
            {},
            el(
              "button",
              {
                type: "button",
                onclick: () => {
                  this._unlock();
                  this._ask(text);
                  if (!byTouch()) this.focusInput();
                },
              },
              text
            )
          )
        )
      ),
      this._proposalsNode()
    );
  }

  /** A tap sends them: only questions, never facts that would end up saved. */
  _examples() {
    // The one about cameras only for those who can see at least one of Frigate's.
    const cameras = hasFeature("cameras") && Object.entries(this._hass.states ?? {}).some(
      ([id, state]) => id.startsWith("camera.") && state.attributes.camera_name
    );
    return [t("welcome.example_past"), t("welcome.example_energy"), ...(cameras ? [t("welcome.example_cameras")] : [])];
  }

  /* ----- Proposals of the nightly tidy-up ----- */

  async _loadProposals() {
    if (this.compact || this._current.id || this._current.messages.length) return;
    try {
      this._proposals = (await this.json("/proposals")).proposals;
    } catch {
      // They are an extra: without them the chat works, and the list reports a real failure.
      return;
    }
    this._redrawProposals();
  }

  _redrawProposals() {
    const next = this._proposalsNode();
    const previous = this._messages.querySelector(".proposals");
    if (previous) previous.replaceWith(...(next ? [next] : []));
    else if (next) this._messages.querySelector(".welcome")?.append(next);
  }

  _proposalsNode() {
    const proposals = this._proposals ?? [];
    if (!proposals.length) return null;
    const left = proposals.filter((p) => !p.operation && !p.outdated).length;
    return el(
      "section",
      { class: "proposals", "aria-labelledby": "to-review" },
      el("h3", { id: "to-review", tabindex: "-1" }, t("proposals.title", { count: left })),
      el("ul", {}, ...proposals.map((p) => el("li", {}, this._proposalNode(p))))
    );
  }

  _proposalNode(proposal) {
    if (proposal.operation) return this._operationNode(proposal.operation);
    const button = (choice, label) =>
      el(
        "button",
        {
          type: "button",
          class: "text-button",
          "aria-label": `${label}: ${proposal.summary}`,
          disabled: proposal.busy,
          onclick: () => this._decide(proposal, choice),
        },
        label
      );
    const entries = (proposal.entries ?? []).map((entry) => entry.title).join(", ");
    return el(
      "div",
      { class: "proposal" },
      el("p", {}, proposal.summary),
      el("p", { class: "reason" }, t("proposals.reason", { reason: proposal.reason })),
      entries ? el("p", { class: "reason" }, t("proposals.entries", { entries })) : null,
      proposal.changes?.length ? this._changesNode(proposal) : null,
      proposal.failure ? el("p", { class: "failure", role: "alert" }, proposal.failure) : null,
      proposal.outdated
        ? null
        : el(
            "div",
            { class: "choices" },
            button("apply", t("proposals.apply")),
            button("ignore", t("proposals.ignore"))
          )
    );
  }

  /** The real changes, written by the server and not by the assistant. */
  _changesNode({ entries, changes }) {
    const titles = new Map((entries ?? []).map((entry) => [entry.id, entry.title]));
    const readable = (value) => {
      if (value === null || value === undefined || value === "") return t("proposals.empty_value");
      if (Array.isArray(value)) return value.join(", ");
      return typeof value === "object" ? JSON.stringify(value) : String(value);
    };
    return el(
      "details",
      { class: "changes" },
      el("summary", {}, t("proposals.changes")),
      el(
        "dl",
        {},
        ...changes.flatMap(({ entry_id: id, field, before, after }) => [
          el("dt", {}, `${titles.get(id) ?? t("proposals.entry")}, ${fieldName(field)}`),
          field === "append_text" ? null : el("dd", {}, el("del", {}, readable(before))),
          el("dd", {}, el("ins", {}, readable(after))),
        ]).filter(Boolean)
      )
    );
  }

  async _decide(proposal, choice) {
    Object.assign(proposal, { busy: true, failure: null });
    this._redrawProposals();
    try {
      const result = await this.json(`/proposals/${proposal.id}/${choice}`, "POST");
      if (choice === "apply") {
        proposal.operation = { id: result.id, summary: result.summary, undone: false };
        this._announce(t("operation.saved_announcement", { summary: result.summary }));
      } else {
        this._proposals = this._proposals.filter((p) => p !== proposal);
        this._announce(t("proposals.ignored"));
      }
    } catch (error) {
      proposal.failure = error.message;
      // No longer valid: the reason stays, not the buttons that would fail again.
      proposal.outdated = ["proposal_outdated", "not_found"].includes(error.code);
    }
    proposal.busy = false;
    this._redrawProposals();
    // The button that was pressed is gone: the keyboard restarts from the title, or from the box.
    (this._messages.querySelector("#to-review") ?? this._area).focus();
  }

  _messageNode(message) {
    const user = message.role === "user";
    const node = el(
      "article",
      { class: `message ${user ? "user" : "assistant"}`, "aria-label": user ? t("chat.you") : assistantName() },
      message.attachments?.length
        ? el("ul", { class: "attachments" }, ...message.attachments.map((a) => el("li", {}, this._attachmentNode(a))))
        : null
    );
    message.node = node;
    // While it works only this phrase is visible; the rest appears all together at the end.
    if (message.activity) {
      node.append(el("p", { class: "activity" }, message.activity));
      return node;
    }
    if (!user && message.id && message.text?.trim()) {
      message.speech ??= { parts: [], total: 1 };
      message.listen = el("button", {
        type: "button", class: "text-button listen", onclick: () => this._listenOrStop(message),
      });
      node.append(el("div", { class: "reading" }, message.listen, el("p", { hidden: true })));
      this._dressListen(message);
    }
    if (message.text) {
      node.append(el("div", { class: "text" }, user ? message.text : markdown(message.text)));
    }
    if (message.media?.length) node.append(this._mediaNode(message.media));
    if (message.operations?.length) {
      node.append(el("div", { class: "saves" }, ...message.operations.map((o) => this._operationNode(o))));
    }
    if (message.confirmation) node.append(this._confirmationNode(message.confirmation));
    if (message.outcome) {
      const { text, error, action, label } = message.outcome;
      node.append(
        el(
          "div",
          { class: `outcome ${error ? "error" : ""}` },
          el("p", {}, text),
          action ? el("button", { type: "button", class: "text-button", onclick: action }, label) : null
        )
      );
    }
    return node;
  }

  /** Redraws one message only. */
  _refresh(conversation, message) {
    if (conversation !== this._current || !message.node?.isConnected) return;
    const area = this._scroller;
    const atBottom = area.scrollHeight - area.scrollTop - area.clientHeight < 80;
    message.node.replaceWith(this._messageNode(message));
    if (!atBottom) return;
    // A long answer appears all together: it is read from its beginning.
    const start = message.node.getBoundingClientRect().top - area.getBoundingClientRect().top - 12;
    area.scrollTop += start;
    if (message.activity || message.confirmation?.state !== "open") return;
    // The question expires: it has to be visible, even below a long answer.
    const box = message.confirmation.node.getBoundingClientRect();
    const view = area.getBoundingClientRect();
    area.scrollTop += Math.max(0, Math.min(box.bottom - view.bottom, box.top - view.top - 24) + 12);
  }

  /** Changes the phrase that is visible while it works. */
  _setActivity(conversation, message, phrase) {
    if (message.activity === phrase) return;
    message.activity = phrase;
    this._refresh(conversation, message);
  }

  _attachmentNode(attachment) {
    const image = DISPLAYABLE_IMAGE.test(attachment.mime);
    const node = el(
      "a",
      { class: `attachment ${image ? "picture" : ""}`, target: "_blank", rel: "noopener" },
      icon("file"),
      el("span", {}, attachment.name)
    );
    this._sign(`/attachments/${Number(attachment.id)}`).then((url) => {
      if (!url) return;
      node.href = url;
      if (!image) return;
      const picture = el("img", { alt: attachment.name, width: "168", height: "126" });
      picture.addEventListener("load", () => node.replaceChildren(picture), { once: true });
      picture.src = url;
    });
    return node;
  }

  /* ----- Cameras ----- */

  _mediaNode(media) {
    return el(
      "ul",
      { class: "footage", "aria-label": t("camera.list") },
      ...media.map((shot) => {
        const clip = shot.type === "clip";
        const name = cameraName(shot.camera);
        const time = formatMoment(shot.start);
        const frame = el("span", { class: "frame" }, clip ? icon("play") : null);
        this._sign(`/media/${shot.id}/thumbnail`).then((url) => {
          const picture = el("img", { alt: "", loading: "lazy", decoding: "async" });
          picture.addEventListener("error", () => picture.replaceWith(t("camera.gone")), { once: true });
          frame.prepend(picture);
          picture.src = url ?? "data:,";
        });
        return el(
          "li",
          {},
          el(
            "button",
            {
              type: "button",
              class: "shot",
              "aria-label": `${t(clip ? "camera.watch" : "camera.enlarge")}: ${name}, ${time}`,
              onclick: () => this._openViewer(shot),
            },
            frame,
            el("span", { class: "caption" }, name, el("small", {}, time + (shot.label ? `, ${shot.label}` : "")))
          )
        );
      })
    );
  }

  async _openViewer(shot) {
    const path = `/media/${shot.id}`;
    const status = el("p", { class: "empty", role: "status" }, t("common.loading"));
    const caption = `${cameraName(shot.camera)}, ${formatMoment(shot.start)}`;
    this._viewer.replaceChildren(
      el("header", {}, el("p", {}, caption), iconButton("close", t("common.close"), () => this._viewer.close())),
      status
    );
    this._viewer.showModal();
    // The back button of the phone closes the picture, not the chat.
    history.pushState({ ...history.state, assistantViewer: true }, "");
    const back = () => {
      window.removeEventListener("popstate", back);
      if (this._viewer.open) this._viewer.close();
    };
    window.addEventListener("popstate", back);

    const url = await this._sign(path);
    if (!this._viewer.open) return;
    const clip = shot.type === "clip";
    const picture = clip
      ? el("video", { controls: true, autoplay: true, playsinline: true, preload: "metadata", "aria-label": caption })
      : el("img", { alt: caption });
    picture.addEventListener(clip ? "loadedmetadata" : "load", () => status.replaceWith(picture), { once: true });
    picture.addEventListener("error", async () => {
      // Only the server knows the real reason, for example that the recording was already deleted.
      const text = await this._call(path, { headers: { Range: "bytes=0-0" } }).then(
        () => t("camera.unplayable"),
        (error) => error.message
      );
      status.textContent = text;
      if (picture.isConnected) picture.replaceWith(status);
    });
    picture.src = url ?? "data:,";
  }

  /* ----- Confirmation of a command ----- */

  _findConfirmation(conversation, id) {
    return conversation.messages.find((m) => m.confirmation?.id === id)?.confirmation;
  }

  /** `state`: "open", "sent" (a button was pressed), "closed" (only the text is left). */
  _askConfirmation(conversation, message, { id, question, warning, expires_in: seconds }) {
    // Home Assistant keeps only one per conversation.
    this._closeOpen(conversation, t("confirmation.replaced"));
    const confirmation = {
      id, question, warning, state: "open", conversation,
      lasts: seconds * 1000, since: performance.now(), sinceDate: Date.now(),
    };
    message.confirmation = confirmation;
    setTimeout(() => this._expire(conversation), confirmation.lasts + 50);
  }

  /** The first clock cannot be moved but sleeps with the phone; the second is the opposite. The later one counts. */
  _isExpired({ lasts, since, sinceDate }) {
    return Math.max(performance.now() - since, Date.now() - sinceDate) >= lasts;
  }

  _openConfirmations(conversation) {
    return conversation.messages.map((m) => m.confirmation).filter((c) => c?.state === "open");
  }

  _expire(conversation) {
    for (const confirmation of this._openConfirmations(conversation)) {
      if (this._isExpired(confirmation)) {
        this._closeConfirmation(confirmation, t("confirmation.expired"), { announce: true });
      }
    }
  }

  _closeOpen(conversation, text) {
    this._expire(conversation);
    for (const confirmation of this._openConfirmations(conversation)) this._closeConfirmation(confirmation, text);
  }

  _closeConfirmation(confirmation, text, { failed = false, announce = false } = {}) {
    Object.assign(confirmation, { state: "closed", text, failed });
    this._redrawConfirmation(confirmation);
    if (announce && this._active && confirmation.conversation === this._current) this._announce(text);
  }

  _redrawConfirmation(confirmation) {
    const { node } = confirmation;
    if (!node?.isConnected) return;
    const inside = node.contains(this.shadowRoot.activeElement);
    node.replaceWith(this._confirmationNode(confirmation));
    // The button that had the focus is gone: the keyboard restarts from here.
    if (inside) this._focus(confirmation.node);
  }

  _confirmationNode(confirmation) {
    if (confirmation.state === "open" && this._isExpired(confirmation)) {
      Object.assign(confirmation, { state: "closed", text: t("confirmation.expired") });
    }
    const { id, question, warning, state, text, failed } = confirmation;
    if (state === "closed") {
      confirmation.node = el("p", { class: `confirmation-closed ${failed ? "failure" : ""}`, tabindex: "-1" }, text);
      return confirmation.node;
    }
    confirmation.shown = performance.now();
    const button = (name, label, yes) =>
      el(
        "button",
        { type: "button", class: "choice", disabled: state !== "open", onclick: () => this._reply(confirmation, yes) },
        icon(name),
        el("span", {}, label)
      );
    confirmation.node = el(
      "div",
      { class: "confirmation", role: "group", "aria-labelledby": `confirmation-${id}`, tabindex: "-1" },
      el("p", { id: `confirmation-${id}` }, el("strong", {}, question)),
      warning ? el("p", { class: "warning" }, icon("warning"), el("span", {}, warning)) : null,
      state === "sent" ? el("p", { class: "activity" }, t("common.one_moment")) : null,
      el(
        "div",
        { class: "answers" },
        button("close", t("confirmation.no"), false),
        button("check", t("confirmation.yes"), true)
      )
    );
    return confirmation.node;
  }

  /** One request only, never repeated: if no answer comes back nobody knows what happened. */
  async _reply(confirmation, yes) {
    if (confirmation.state !== "open" || performance.now() - confirmation.shown < JUST_SHOWN_MS) return;
    this._expire(confirmation.conversation);
    if (confirmation.state !== "open") return;
    confirmation.state = "sent";
    this._redrawConfirmation(confirmation);
    let text;
    let failed = false;
    try {
      const response = await this._call(`/commands/${confirmation.id}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: yes }),
        signal: AbortSignal.timeout(COMMAND_TIMEOUT_MS),
      });
      const result = await response.json();
      text = result.text;
      failed = result.result === "failed";
    } catch (error) {
      // Only with these codes Home Assistant guarantees that it touched nothing.
      if (["not_found", "invalid_request"].includes(error.code)) text = error.message;
      else text = t(yes ? "confirmation.unknown" : "confirmation.not_cancelled");
      failed = true;
    }
    // If the result arrived meanwhile with a message, that is the good one.
    if (confirmation.state === "sent") this._closeConfirmation(confirmation, text, { failed, announce: true });
  }

  /* ----- What was saved ----- */

  _operationNode(operation) {
    const node = el(
      "div",
      { class: `saved ${operation.undone ? "undone" : ""}` },
      el(
        "div",
        {},
        el("small", {}, t(operation.undone ? "operation.undone" : "operation.saved")),
        el("span", { class: "summary" }, operation.summary)
      )
    );
    if (!operation.undone) {
      const button = el(
        "button",
        {
          type: "button",
          class: "text-button undo",
          "aria-label": `${t("operation.undo")}: ${operation.summary}`,
          disabled: operation.busy,
          onclick: () => this._undo(operation),
        },
        t(operation.busy ? "operation.undoing" : "operation.undo")
      );
      const recipes = currentSettings().recipes_url;
      const open = operation.recipe_id && recipes
        ? el(
            "button",
            {
              type: "button",
              class: "text-button",
              "aria-label": `${t("operation.open_recipe")}: ${operation.summary}`,
              onclick: () => this._openPage(`${recipes}/${Number(operation.recipe_id)}`),
            },
            t("operation.open_recipe")
          )
        : null;
      node.append(el("div", { class: "commands" }, ...[open, button].filter(Boolean)));
    }
    if (operation.failure) node.append(el("p", { class: "failure", role: "alert" }, operation.failure));
    operation.node = node;
    return node;
  }

  _openPage(path) {
    if (this.dispatchEvent(new CustomEvent("navigate", { detail: path, cancelable: true }))) navigate(path);
  }

  async _undo(operation) {
    const redraw = () => {
      const previous = operation.node;
      previous.replaceWith(this._operationNode(operation));
    };
    operation.busy = true;
    operation.failure = null;
    redraw();
    try {
      await this.json(`/operations/${operation.id}/undo`, "POST");
      operation.undone = true;
    } catch (error) {
      if (error.code === "already_undone") operation.undone = true;
      else operation.failure = error.message;
    }
    operation.busy = false;
    redraw();
    if (operation.undone) {
      this._announce(t("operation.undone_announcement", { summary: operation.summary }));
      // The button that was pressed is gone: the keyboard restarts from here.
      operation.node.tabIndex = -1;
    }
    (operation.node.querySelector(".undo") ?? operation.node).focus();
  }

  /* ----- Writing ----- */

  /**
   * The box takes a row of its own when its hint does not fit next to the buttons. This depends only on
   * sizes that do not change by moving it, so it cannot go back and forth.
   */
  _layoutBox() {
    // On a small screen with large text, the question about the photos matters more than the footer.
    if (!this._dictation) {
      this._footer.hidden = false;
      this._footer.hidden = this._question.parentElement.clientHeight < this._question.offsetHeight;
    }
    // Nothing moves under the finger that is holding a button.
    if (this._composer.hidden) return;
    if (!this._dictation) {
      const { paddingLeft, paddingRight } = getComputedStyle(this._area);
      const gap = parseFloat(getComputedStyle(this._composer).columnGap);
      let space = this._composer.clientWidth - parseFloat(paddingLeft) - parseFloat(paddingRight) - 4;
      for (const { offsetWidth } of this._composer.querySelectorAll("button")) space -= offsetWidth && offsetWidth + gap;
      this._composer.classList.toggle("wrapped", space < this._probe.offsetWidth);
    }
    this._sizeArea();
  }

  /** As tall as the text, from one line to eight, but never more than a third of the chat. */
  _sizeArea() {
    const area = this._area;
    const line = this._probe.offsetHeight;
    area.style.height = "auto";
    const whole = area.scrollHeight + 2;
    const limit = Math.max(line * 2 + 24, Math.min(line * 8 + 24, this.clientHeight / 3));
    area.style.height = `${Math.min(whole, limit)}px`;
    area.style.overflowY = whole > limit ? "auto" : "hidden";
  }

  /** The text put there by "suggest" is not a message until it is completed. */
  _hasContent() {
    const { value } = this._area;
    return Boolean(this._draft.length || (value.trim() && value !== this._suggestion));
  }

  /** Why it cannot be sent now, or null. */
  _whatIsMissing() {
    const loading = this._draft.filter((a) => a.state === "loading");
    if (loading.length) {
      const photos = loading.every((a) => a.image);
      return t(photos ? "deferred.photos" : "deferred.files", { count: loading.length });
    }
    if (this._current.turn) return t("deferred.answer");
    return this._current.loaded ? null : t("deferred.conversation");
  }

  _updateForm() {
    const { turn } = this._current;
    const talks = hasFeature("dictation");
    const content = this._hasContent();
    // The button held down stays there until it is released, whatever happens meanwhile.
    const sends = !this._dictation && !this._held && Boolean(turn || content || !talks);
    if (!this._draft.length && !this._dictation) this._asksAboutPhoto = false;
    const asks = this._asksAboutPhoto || (this._held && this._held === this._talkPhoto);
    const label = t(turn ? "chat.stop" : "chat.send");
    if (this._sendButton.getAttribute("aria-label") !== label) {
      this._sendButton.setAttribute("aria-label", label);
      this._sendButton.title = label;
      this._sendButton.replaceChildren(icon(turn ? "stop" : "send"));
    }
    this._sendButton.disabled = turn ? turn.stopped : !content;
    if (asks && this._draft.length) this._writeQuestion();
    const missing = this._deferred && this._whatIsMissing();
    if (missing) this._deferredText.textContent = missing;

    const active = this.shadowRoot.activeElement;
    this._sendButton.hidden = !sends;
    this._microphone.hidden = sends;
    this._talkPhoto.hidden = !talks;
    this._composer.hidden = asks;
    this._question.hidden = this._photoChoices.hidden = !asks;
    this._deferredRow.hidden = !missing;
    // Keyboard users keep their place when the button they pressed gives way to another one.
    if (active?.closest("form") && active.closest("[hidden]")) {
      this._focus(asks ? this._sendPhoto : sends ? this._sendButton : this._microphone);
    }
    this._layoutBox();
    if (this._deferred && !missing) this._submit(true);
  }

  _writeQuestion() {
    const count = this._draft.length;
    const photos = this._draft.every((a) => a.image);
    this._question.textContent = t(photos ? "draft.photos_ready" : "draft.files_ready", { count });
    this._anotherPhoto.hidden = count >= MAX_ATTACHMENTS;
    this._anotherPhoto.lastChild.textContent = t(this._lastWerePhotos ? "draft.another_photo" : "draft.another_file");
    this._writePhoto.lastChild.textContent = t(this._area.value.trim() ? "draft.edit_text" : "draft.write");
    // While talking only the pressed button stays on; the others do not move.
    for (const b of [this._sendPhoto, this._anotherPhoto, this._writePhoto]) b.disabled = Boolean(this._dictation);
  }

  /** One line above the box: a failure, or just a hint. */
  _showNote(text, failure = true) {
    this._note.hidden = !text;
    this._note.textContent = text ?? "";
    this._note.classList.toggle("failure", failure);
  }

  /** True if all of them were accepted. */
  _add(files, asks = false) {
    this._showNote(null);
    if (!files.length) return true;
    let all = true;
    const before = this._draft.length;
    for (const file of files) {
      if (this._draft.length >= MAX_ATTACHMENTS) {
        this._showNote(t("draft.too_many", { count: MAX_ATTACHMENTS }));
        all = false;
        break;
      }
      if (file.size > MAX_FILE) {
        this._showNote(t("draft.too_large", { name: file.name }));
        all = false;
        continue;
      }
      const attachment = {
        file, name: file.name, image: file.type.startsWith("image/"), state: "loading",
        controller: new AbortController(),
      };
      this._draft.push(attachment);
      this._upload(attachment);
    }
    const added = this._draft.slice(before);
    if (added.length) {
      this._deferred = false;
      this._lastWerePhotos = added.every((a) => a.image);
      if (asks) this._asksAboutPhoto = true;
    }
    this._showDraft();
    if (added.length && asks) this.focusInput();
    return all;
  }

  async _upload(attachment) {
    try {
      const { id, name, mime } = await uploadAttachment(this._hass, attachment.file, attachment.controller.signal);
      Object.assign(attachment, { id, name, mime, state: "ready" });
    } catch (error) {
      if (attachment.controller.signal.aborted) return;
      this._discard(attachment);
      // Whoever is talking about it must not send the words without the photo.
      if (this._dictation) this._dictation.review = true;
      this._showNote(t("draft.not_uploaded", { name: attachment.name, reason: error.message }));
    }
    this._showDraft();
  }

  _discard(attachment) {
    // Whoever already asked to send had this file in mind too: they decide again.
    this._deferred = false;
    this._draft = this._draft.filter((a) => a !== attachment);
    this._releaseNode(attachment);
  }

  _showDraft() {
    this._draftList.hidden = !this._draft.length;
    this._draftList.replaceChildren(...this._draft.map((a) => this._draftNode(a)));
    this._updateForm();
  }

  /** The thumbnail comes from the device, without waiting for the upload; it is made only once. */
  _draftNode(attachment) {
    if (!attachment.node) {
      const name = () => [icon("file"), el("span", { class: "name" }, attachment.name)];
      const remove = iconButton("close", t("draft.remove", { name: attachment.name }), () => {
        attachment.controller.abort();
        this._discard(attachment);
        this._showDraft();
        this._focus(this._photoChoices.hidden ? this._mainButton() : this._sendPhoto);
      }, "remove");
      attachment.node = el("li", { class: "attachment" }, remove);
      if (attachment.image) {
        attachment.preview = URL.createObjectURL(attachment.file);
        const picture = el("img", { alt: attachment.name, src: attachment.preview });
        picture.addEventListener("error", () => picture.replaceWith(...name()), { once: true });
        attachment.node.prepend(picture);
      } else attachment.node.prepend(...name());
      attachment.waiting = el("span", { class: "visually-hidden" }, t("common.loading"));
    }
    const loading = attachment.state === "loading";
    attachment.node.classList.toggle("loading", loading);
    if (loading) attachment.node.append(attachment.waiting);
    else attachment.waiting.remove();
    return attachment.node;
  }

  _releaseNode(attachment) {
    if (attachment.preview) URL.revokeObjectURL(attachment.preview);
    attachment.node = attachment.preview = null;
  }

  /** A switched-off button cannot take the focus. */
  _mainButton() {
    if (this._sendButton.hidden) return this._microphone;
    return this._sendButton.disabled ? this._area : this._sendButton;
  }

  /* ----- Reading aloud ----- */

  async _loadPreference() {
    if (!this._active || !this._hass) return;
    this._showPreference();
    // If it cannot be known, it stays as it was: off, when the page has just opened.
    await loadPreference(this._hass).catch(() => {});
    this._showPreference();
  }

  _showPreference() {
    const read = readsAloud();
    this._switch.hidden = !hasFeature("speaking");
    if (!read) this._silence();
    if (this._switch.getAttribute("aria-checked") === String(read)) return;
    this._switch.setAttribute("aria-checked", String(read));
    this._switch.firstChild.replaceWith(icon(read ? "sound" : "muted"));
    // The "Listen" buttons appear or disappear: what was being looked at stays where it is.
    const area = this._scroller;
    const top = area.getBoundingClientRect().top;
    const atBottom = area.scrollTop > 0 && area.scrollHeight - area.scrollTop - area.clientHeight < 80;
    const texts = this._messages.querySelectorAll(".text");
    const watched = [...texts].find((n) => n.getBoundingClientRect().bottom > top);
    const before = watched?.getBoundingClientRect().top;
    this._messages.classList.toggle("with-voice", read);
    if (atBottom) area.scrollTop = area.scrollHeight;
    else if (watched && area.scrollTop > 0) area.scrollTop += watched.getBoundingClientRect().top - before;
  }

  async _chooseReading(read) {
    const saved = savePreference(this._hass, read);
    this._showPreference();
    this._unlock();
    try {
      await saved;
    } catch {
      if (preference.read === read) this._showNote(t("reading.not_remembered"), false);
    }
  }

  /**
   * iPhone and Android only play what started from a tap. To be called inside the gesture: the same audio
   * element plays an instant of silence, and afterwards it can also read on its own.
   */
  _unlock() {
    // If it already played it is unlocked: this way a reading in progress is never disturbed.
    if (!readsAloud() || this._unlocked) return;
    this._audio.src = SILENCE;
    this._audio.play().then(() => (this._unlocked = true), () => {});
  }

  _listenOrStop(message) {
    const stops = this._reading?.speech === message.speech;
    this._silence();
    // During dictation the microphone would record the voice.
    if (stops || this._dictation) return;
    this._unlock();
    this._read(this._current, message);
  }

  /** Changes only the button and its note: redoing the message would lose the focus and the position. */
  _dressListen({ listen, speech }) {
    const playing = Boolean(this._reading) && this._reading.speech === speech;
    listen.classList.toggle("playing", playing);
    listen.setAttribute("aria-disabled", String(Boolean(this._dictation)));
    listen.setAttribute("aria-label", t(playing ? "reading.stop_label" : "reading.listen_label"));
    listen.replaceChildren(icon(playing ? "stop" : "play"), t(playing ? "reading.stop" : "reading.listen"));
    // Screen readers hear it from _announce.
    const note = listen.nextSibling;
    note.textContent = this._readingNote?.speech === speech ? this._readingNote.text : "";
    note.hidden = !note.textContent;
  }

  _showReading() {
    for (const message of this._current.messages) if (message.listen) this._dressListen(message);
  }

  /** Reads a message from beginning to end; `unasked` if nobody touched "Listen". */
  async _read(conversation, message, unasked = false) {
    this._silence();
    const { id, speech } = message;
    const reading = { conversation, speech, controller: new AbortController() };
    const { signal } = reading.controller;
    const stopped = () => this._reading !== reading;
    const audio = this._audio;
    let started = false;
    let n = 0;
    this._reading = reading;
    this._showReading();
    try {
      for (let part = this._part(reading, id, 0); part; n += 1) {
        const sound = await part;
        if (stopped()) return;
        const ended = new Promise((resolve, reject) => {
          audio.onended = resolve;
          audio.onerror = () => reject(new Error("unplayable"));
          signal.addEventListener("abort", reject, { once: true });
        });
        // play() can fail too, before anyone waits for this.
        ended.catch(() => {});
        this._setSound(sound);
        await audio.play();
        if (stopped()) return;
        started = this._unlocked = true;
        // Only one ahead: every part is paid for, even if nobody hears it.
        part = n + 1 < speech.total ? this._part(reading, id, n + 1) : null;
        // If it is missing, it is told when its turn comes.
        part?.catch(() => {});
        await ended;
      }
      if (!stopped()) this._silence();
    } catch (error) {
      if (stopped()) return;
      this._silence();
      let note = t("reading.unplayable");
      if (error instanceof AssistantError) note = unasked && error.code === "nothing_to_read" ? null : error.message;
      else if (error.name === "NotAllowedError") {
        this._unlocked = false;
        note = t("reading.tap_to_listen");
      } else delete speech.parts[n]; // Broken audio: trying again asks for another one.
      this._readingNote = note && { speech, text: note };
      this._showReading();
      // Screen reader users were waiting for the voice: if it never started, the reader tells the answer.
      this._announce([unasked && !started && this._plainText(message.text), note].filter(Boolean).join(" "));
    }
  }

  /** The audio of one part, requested only once. */
  async _part({ conversation, speech, controller }, id, n) {
    if (speech.parts[n]) return speech.parts[n];
    const response = await this._call(`/conversations/${conversation.id}/messages/${id}/speech`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ part: n }),
      signal: controller.signal,
    });
    const cost = response.headers.get("X-Cost");
    if (cost) this._setCost(conversation, { cost: Number(cost), currency: response.headers.get("X-Currency") });
    speech.total = Number(response.headers.get("X-Parts")) || 1;
    try {
      speech.parts[n] = await response.blob();
    } catch {
      throw new AssistantError(t("reading.incomplete"), "network");
    }
    return speech.parts[n];
  }

  /** Puts a sound in the audio element, or empties it: so not even headphone keys can start it again. */
  _setSound(sound) {
    const before = this._soundUrl;
    this._soundUrl = sound ? URL.createObjectURL(sound) : null;
    if (sound) this._audio.src = this._soundUrl;
    else {
      this._audio.pause();
      this._audio.removeAttribute("src");
      this._audio.load();
    }
    if (before) URL.revokeObjectURL(before);
  }

  /** Silence at once, and nothing that was on its way has any effect. */
  _silence() {
    const reading = this._reading;
    if (!reading && !this._readingNote) return;
    this._reading = this._readingNote = null;
    if (reading) {
      reading.controller.abort();
      this._setSound(null);
    }
    this._showReading();
  }

  /* ----- Sending ----- */

  _ask(text, attachments = []) {
    const message = { role: "user", text, attachments };
    this._current.messages.push(message);
    this._post(this._current, message);
  }

  /** If it cannot leave yet it waits, and _updateForm calls it again with `unasked`. */
  _submit(unasked = false) {
    this._deferred = false;
    if (this._dictation || !this._hasContent()) return;
    this._unlock();
    this._showNote(null);
    const missing = this._whatIsMissing();
    // Back to the box even if it has to wait: the button that stops the answer is there.
    this._asksAboutPhoto = false;
    this._deferred = Boolean(missing);
    if (missing) {
      this._announce(missing);
      this._updateForm();
      return;
    }
    const text = this._area.value.trim();
    const attachments = this._draft.map(({ id, name, mime }) => ({ id, name, mime }));
    for (const attachment of this._draft) this._releaseNode(attachment);
    this._draft = [];
    this._area.value = "";
    this._ask(text, attachments);
    this._showDraft();
    // On a phone the keyboard would cover the answer; leaving on its own it takes nobody's place.
    if (byTouch()) this._area.blur();
    else if (!unasked || this.shadowRoot.activeElement) this._area.focus();
  }

  /* ----- Dictation ----- */

  /** Like a voice message: hold and release; from the keyboard press twice. */
  _holdable(button) {
    button.setAttribute("aria-label", talkLabel());
    button.title = talkLabel();
    button.addEventListener("click", (e) => this._clicked(e, button));
    if (!RECORDS_HERE) return button;
    const on = (name, handler) => button.addEventListener(name, handler);
    let grip = null;
    const away = (e) => Math.hypot(e.clientX - grip.x, e.clientY - grip.y) > FAR_AWAY;
    on("pointerdown", (e) => {
      if (e.button !== 0 || !e.isPrimary || this._dictation) return;
      // Without the mouse click that follows, the focus stays and the keyboard does not close under the finger.
      e.preventDefault();
      button.setPointerCapture(e.pointerId);
      this._held = button;
      const dictation = this._dictate(button, true);
      grip = { x: e.clientX, y: e.clientY, dictation };
    });
    on("mousedown", (e) => e.preventDefault());
    on("pointermove", (e) => {
      if (!grip || this._dictation !== grip.dictation || away(e) === grip.dictation.cancels) return;
      grip.dictation.cancels = away(e);
      this._showDictation();
      if (grip.dictation.phase === "recording") {
        this._announce(`${t(grip.dictation.cancels ? "voice.release_to_cancel" : "voice.release_to_send")}.`);
      }
    });
    const finish = (sends) => (e) => {
      if (!grip) return;
      const { dictation } = grip;
      const gone = away(e);
      grip = null;
      this._held = null;
      this._released = e;
      // Meanwhile it may have ended on its own: time is up, Esc, hidden page.
      if (this._dictation !== dictation || dictation.phase === "transcribing") this._updateForm();
      else if (sends && gone) this._giveUp();
      else this._stopRecording(sends);
    };
    on("pointerup", finish(true));
    on("pointercancel", finish(false));
    on("lostpointercapture", finish(false));
    // Safari only considers the tap certain on "touchend".
    for (const name of ["pointerup", "touchend"]) on(name, () => this._unlock());
    on("contextmenu", (e) => e.preventDefault());
    on("keydown", (e) => e.repeat && e.preventDefault());
    return button;
  }

  /** A click without finger or mouse (keyboard, screen reader): the first one starts, the second one sends. */
  _clicked(e, button) {
    if (!RECORDS_HERE) {
      if (this._dictation) return;
      this._showNote(null);
      if (byTouch()) {
        this._silence();
        this._unlock();
        this._dictatedChat = this._current;
        this._systemRecorder.click();
      } else {
        this._showNote(t(window.isSecureContext ? "voice.unsupported" : "voice.needs_https"));
      }
    } else if (e.detail === 0) {
      if (!this._dictation) this._dictate(button, false);
      else if (this._dictation.phase === "recording") {
        this._stopRecording(true);
        this._unlock();
      }
    }
  }

  _dictate(button, held) {
    // The microphone must not record the voice.
    this._silence();
    this._showNote(null);
    this._deferred = false;
    const dictation = {
      phase: "permission", button, held, cancels: false, send: false, controller: new AbortController(),
    };
    this._dictation = dictation;
    this._showDictation();
    this._record(dictation);
    return dictation;
  }

  async _record(dictation) {
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      });
      // Released or cancelled while waiting for the permission.
      if (this._dictation !== dictation) return release(stream);
      const type = RECORDING_TYPES.find((candidate) => MediaRecorder.isTypeSupported(candidate));
      const recorder = new MediaRecorder(stream, type && { mimeType: type });
      const pieces = [];
      recorder.ondataavailable = (e) => pieces.push(e.data);
      // It also arrives if the microphone is unplugged.
      recorder.onstop = () => {
        if (this._dictation !== dictation) return;
        this._switchOffMicrophone(dictation);
        this._transcribe(dictation, new Blob(pieces, { type: recorder.mimeType }));
      };
      recorder.start();
      navigator.vibrate?.(30);
      Object.assign(dictation, { phase: "recording", stream, recorder, start: performance.now() });
      dictation.ticker = setInterval(() => this._tick(), 250);
      dictation.limit = setTimeout(() => this._stopRecording(false), MAX_SECONDS * 1000);
      this._showDictation();
      this._announce(t("voice.recording"));
    } catch (error) {
      release(stream);
      if (this._dictation !== dictation) return;
      this._dictation = null;
      this._showDictation();
      this._showNote(t(MICROPHONE_FAILURES[error.name] ?? "voice.cannot_start"));
    }
  }

  _tick() {
    this._clock.textContent = clock((performance.now() - this._dictation.start) / 1000);
  }

  /** The row above the box and the button that is held. */
  _showDictation() {
    const { phase, held, cancels, button } = this._dictation ?? {};
    const recording = phase === "recording";
    const lines = {
      permission: [`${t("common.one_moment")}…`],
      recording: !held
        ? [t("voice.press_to_send")]
        : cancels
          ? [t("voice.release_to_cancel"), t("voice.come_back")]
          : [t("voice.release_to_send"), t("voice.move_away")],
      transcribing: [`${t("voice.listening")}…`],
    }[phase] ?? [];
    this._dictationRow.hidden = !phase;
    this._dictationRow.classList.toggle("recording", recording);
    this._dictationRow.classList.toggle("cancels", Boolean(cancels));
    this._dictationPhase.replaceChildren(this._lamp, ...lines.map((line, n) => (n ? el("small", {}, line) : line)));
    // With the finger on the button nothing else can be touched.
    this._cancelDictation.hidden = Boolean(held) && phase !== "transcribing";
    this._clock.hidden = !recording;
    if (recording) this._tick();
    for (const node of [this._microphone, this._talkPhoto]) {
      const own = recording && node === button;
      const label = own && !held ? t("voice.stop_and_send") : talkLabel();
      if (node.title !== label) {
        node.title = label;
        node.setAttribute("aria-label", label);
      }
      node.classList.toggle("records", own);
      node.classList.toggle("cancels", own && cancels);
      // Not "disabled": keyboard users would lose their place.
      node.setAttribute("aria-disabled", String(Boolean(phase) && !recording));
    }
    this._showReading();
    this._updateForm();
  }

  _switchOffMicrophone({ stream, ticker, limit }) {
    clearInterval(ticker);
    clearTimeout(limit);
    release(stream);
  }

  /** Done talking. `send` is false if the person did not decide it: the text stays to be checked. */
  _stopRecording(send) {
    const dictation = this._dictation;
    if (!dictation || dictation.phase === "transcribing") return;
    if (dictation.phase === "permission" || performance.now() - dictation.start < MIN_SPEECH_MS) {
      this._dropDictation();
      this._showNote(t("voice.how_to"), false);
      return;
    }
    dictation.send = send;
    dictation.recorder.stop();
    this._switchOffMicrophone(dictation);
    dictation.phase = "transcribing";
    this._showDictation();
  }

  /** The person changed their mind. */
  _giveUp() {
    this._dropDictation();
    this._announce(t("voice.cancelled"));
  }

  /** Throws everything away: recording, pending permission or transcription in progress. */
  _dropDictation() {
    const dictation = this._dictation;
    if (!dictation) return;
    this._dictation = null;
    dictation.controller.abort();
    if (dictation.recorder && dictation.recorder.state !== "inactive") dictation.recorder.stop();
    this._switchOffMicrophone(dictation);
    this._showDictation();
  }

  /** `source` is what was recorded here, or the file recorded by the phone. */
  async _transcribe(dictation, source) {
    dictation.phase = "transcribing";
    this._showDictation();
    this._announce(`${t("voice.listening")}.`);
    let text = "";
    let failure = null;
    try {
      const audio = source.size ? await toWav(source) : null;
      if (this._dictation !== dictation) return;
      if (!audio || audio.seconds < 0.5) failure = t("voice.too_short");
      // Ours stops on its own; a longer file is not cut behind anyone's back.
      else if (source instanceof File && audio.seconds > MAX_SECONDS + 1) failure = t("voice.too_long");
      else {
        text = await transcribe(this._hass, audio.wav, dictation.controller.signal);
        if (!text) failure = t("voice.no_words");
      }
    } catch (error) {
      failure = error instanceof AssistantError
        ? t("voice.not_understood", { reason: error.message })
        : t("voice.unreadable");
    }
    if (this._dictation !== dictation) return;
    this._dictation = null;
    this._showDictation();
    if (failure) this._showNote(failure);
    else this._addSpoken(text, dictation.send && !dictation.review);
  }

  /** After what is already in the box. If it does not leave on its own, it is shown to be checked. */
  _addSpoken(text, send) {
    const area = this._area;
    const { value } = area;
    const whole = value + (value && !/\s$/.test(value) ? " " : "") + text;
    area.value = whole.slice(0, MAX_TEXT);
    if (send && whole.length <= MAX_TEXT) {
      this._submit();
      return;
    }
    this._asksAboutPhoto = false;
    this._updateForm();
    area.scrollTop = area.scrollHeight;
    if (whole.length > MAX_TEXT) this._showNote(t("voice.text_cut"));
    else if (this._note.hidden) this._showNote(t("voice.check_text"), false);
    // On a phone the keyboard would cover half the screen: to correct, one taps the box.
    if (!byTouch()) area.focus();
  }

  /* ----- Answers ----- */

  /** One attempt after a network failure: first it checks that the message did not already arrive. */
  async _resend(conversation, message) {
    if (conversation.turn) return;
    this._unlock();
    if (message.uncertain && conversation.id) {
      try {
        await this._loadMessages(conversation);
      } catch (error) {
        message.outcome.text = error.message;
        this._refresh(conversation, message);
        return;
      }
      if (!conversation.messages.includes(message) || conversation.turn) return;
    }
    this._post(conversation, message);
  }

  _post(conversation, message) {
    if (conversation === this._current) this._silence();
    // A new message settles the open question: "confirmation_closed" tells how it ended.
    this._closeOpen(conversation, t("confirmation.answered_in_chat"));
    Object.assign(message, { outcome: null, unsent: false, uncertain: false });
    return this._listen(conversation, message, async (signal) => {
      if (!conversation.id) {
        const { id } = await this.json("/conversations", "POST", {});
        conversation.id = id;
        this._opened.set(id, conversation);
        if (conversation === this._current) this._emit("conversation");
      }
      message.uncertain = true;
      return this._call(`/conversations/${conversation.id}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: message.text, attachments: message.attachments.map((a) => a.id) }),
        signal,
      });
    });
  }

  /** Attaches again to an answer started before, here or in another window. */
  _resume(conversation) {
    return this._listen(conversation, null, (signal) =>
      this._call(`/conversations/${conversation.id}/stream`, { signal })
    );
  }

  async _listen(conversation, message, openStream) {
    const turn = { controller: new AbortController(), stopped: false, start: performance.now() };
    const answer = {
      role: "assistant",
      text: "",
      attachments: [],
      media: [],
      operations: [],
      activity: t("activity.thinking"),
    };
    conversation.turn = turn;
    conversation.messages.push(answer);
    if (conversation === this._current) {
      this._showMessages();
      this._scroller.scrollTop = this._scroller.scrollHeight;
      this._updateForm();
    }
    this._announce(t("chat.answer_coming"));

    let accepted = false;
    try {
      const stream = await openStream(turn.controller.signal);
      accepted = true;
      await this._follow(stream.body, conversation, message, answer);
    } catch (error) {
      conversation.messages.splice(conversation.messages.indexOf(answer), 1);
      conversation.turn = null;
      if (turn.controller.signal.aborted) return;
      if (accepted || !message) {
        // The connection dropped, not the answer: it is read again and, if needed, followed again.
        conversation.loaded = false;
        if (conversation === this._current) {
          this._showMessages();
          this._updateForm();
          setTimeout(() => this._active && this._retryAll(), 1000);
        }
        return;
      }
      message.unsent = true;
      // With a precise code the server guarantees that it did not save it.
      message.uncertain = ["network", "server_unreachable"].includes(error.code);
      message.outcome = {
        text: error.message,
        error: true,
        label: t("common.retry"),
        action: () => this._resend(conversation, message),
      };
      this._announce(error.message);
      if (conversation === this._current) {
        this._deferred = false;
        this._showMessages();
        this._scroller.scrollTop = this._scroller.scrollHeight;
        this._updateForm();
      }
      return;
    }
    answer.activity = null;
    conversation.turn = null;
    if (answer.outcome?.error && conversation === this._current) this._deferred = false;
    // On its own only if it is in front of the person and nobody is talking or already asked something else.
    const reads = readsAloud() && this._active && conversation === this._current && answer.id && !answer.outcome
      && answer.text.trim() && !this._dictation && !this._deferred && document.visibilityState === "visible";
    // Two voices together cannot be understood: if it is read aloud, it is not announced.
    const said = reads ? [] : [this._plainText(answer.text), answer.outcome?.text];
    if (answer.confirmation?.state === "open") said.push(t("confirmation.needed"));
    if (said.length) this._announce(said.filter(Boolean).join(" "));
    this._refresh(conversation, answer);
    this._updateForm();
    if (reads) this._read(conversation, answer, true);
    this._emit("changed");
  }

  async _follow(body, conversation, message, answer) {
    const phrase = (text) => this._setActivity(conversation, answer, text);
    // The text after a tool is a new paragraph.
    const newParagraph = () => {
      if (answer.text && !answer.text.endsWith("\n\n")) answer.text += "\n\n";
    };
    for await (const { name, data } of readEvents(body)) {
      if (name === "waiting") {
        phrase(t("activity.waiting"));
      } else if (name === "text") {
        answer.text += data.delta;
        phrase(t("activity.writing"));
      } else if (name === "fallback") {
        phrase(t("activity.taking_longer"));
        if (data.restart) answer.text = "";
        else newParagraph();
      } else if (name === "tool") {
        phrase(activity(data.name));
        newParagraph();
      } else if (name === "media") {
        answer.media.push(data);
      } else if (name === "cost") {
        this._setCost(conversation, data);
      } else if (name === "operation") {
        const { id, summary, recipe_id } = data;
        answer.operations.push({ id, summary, recipe_id, undone: false });
        this._announce(t("operation.saved_announcement", { summary }));
      } else if (name === "confirmation") {
        this._askConfirmation(conversation, answer, data);
      } else if (name === "confirmation_closed") {
        // It may belong to an earlier message. It comes from Home Assistant: it wins over what was written here.
        const confirmation = this._findConfirmation(conversation, data.id);
        if (confirmation) this._closeConfirmation(confirmation, data.text, { failed: data.result === "failed" });
      } else if (name === "done") {
        answer.id = Number(data.message_id) || null;
        conversation.lastId = Math.max(conversation.lastId, answer.id ?? 0);
        return;
      } else if (name === "error") {
        answer.outcome =
          data.code === "interrupted"
            ? { text: t("chat.stopped") }
            : {
                text: data.message,
                error: true,
                label: t("chat.rewrite"),
                action: () => {
                  this._area.value = message?.text ?? "";
                  this._asksAboutPhoto = false;
                  this._updateForm();
                  this._area.focus();
                },
              };
        return;
      }
    }
    throw new AssistantError("stream closed without an end", "network");
  }

  _plainText(text) {
    const node = document.createElement("div");
    node.append(markdown(text));
    return node.textContent;
  }

  async _stop() {
    const { turn, id } = this._current;
    turn.stopped = true;
    this._updateForm();
    try {
      if (!id) throw new AssistantError(t("chat.wait_and_retry"), "network");
      // Home Assistant closes the stream after saving the part already written.
      await this.json(`/conversations/${id}/stop`, "POST");
    } catch (error) {
      turn.stopped = false;
      this._showNote(t("chat.not_stopped", { reason: error.message }));
      this._updateForm();
    }
  }
}

define("household-assistant-chat", AssistantChat);
