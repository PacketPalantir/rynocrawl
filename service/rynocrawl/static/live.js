// The handoff's live view, in the person's browser. handoff.js claims the link
// and keeps the page around the canvas. This draws the agent's tab on the
// canvas, sends the person's pointer and keys to it, and hands the tab back.
// The service decides which keys reach the tab: this page sends what the
// person does, and shows what comes back. live.py describes the messages.

import * as page from "/static/handoff.js";

const MOVE_MS = 50; // at most 20 moves a second, as the service relays them
const PASTE_MAX = 2000; // the most one paste puts into the tab
// How long a copy waits for the service's answer: one input's bound there,
// ACT_S, the sweep before the copy included, and a tick.
const COPY_WAIT_MS = 12000;
// Keys that only change what the next key makes, which arrives on its own.
const IGNORED_KEYS = new Set([
  "Control", "Meta", "Alt", "AltGraph", "CapsLock", "Dead", "Process", "Unidentified",
]);

const screen = document.getElementById("screen");
const keys = document.getElementById("keys");
const handBack = document.getElementById("hand-back");
const draw = screen.getContext("2d");

let view = { w: screen.width, h: screen.height }; // the tab's viewport, which x and y are given in
let ws = null;
let pressed = false;
let shifted = false;
let lastMove = 0;
let moveTimer = null;
let nextMove = null;
let opened = false;

function open() {
  return ws !== null && ws.readyState === WebSocket.OPEN && !page.isDone();
}

// Every input counts, as the service counts it, so the clock in the header
// starts over. The acknowledgement of a frame is no input.
function send(msg) {
  if (!open()) return;
  if (msg.t !== "ack" && msg.t !== "hand-back") page.input();
  ws.send(JSON.stringify(msg));
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(scheme + "//" + location.host + page.base + "/ws");
  ws.binaryType = "blob";
  ws.onopen = () => {
    opened = true;
  };
  ws.onmessage = (e) => {
    if (typeof e.data === "string") told(JSON.parse(e.data));
    else frame(e.data);
  };
  ws.onclose = () => {
    if (page.isDone()) {
      page.unanswered();
      return;
    }
    if (!opened) page.unopened();
    else page.lost();
  };
}

// -- what comes back --------------------------------------------------------

// One frame comes at a time, and the next only once this one is drawn. The
// first one drawn ends the splash.
async function frame(blob) {
  try {
    const bitmap = await createImageBitmap(blob);
    if (screen.width !== bitmap.width || screen.height !== bitmap.height) {
      screen.width = bitmap.width;
      screen.height = bitmap.height;
    }
    if (lastFrame) lastFrame.close();
    lastFrame = bitmap;
    paint();
    page.ready();
  } finally {
    send({ t: "ack" });
  }
}

// -- the caret --------------------------------------------------------------

// Headless Firefox draws no caret in a frame. The service reads where the
// focused field's caret is after a click, key, paste or scroll and every half
// second, in the tab's own CSS pixels, and
// this page draws it over the last frame, blinking as a browser's does, while
// the person's keys go to the page.
const BLINK_MS = 530;
let caretAt = null;
let caretOn = true;
let lastFrame = null;

function paint() {
  if (!lastFrame) return;
  draw.drawImage(lastFrame, 0, 0);
  if (!caretAt || !caretOn || page.isDone() || document.activeElement !== keys) return;
  const sx = lastFrame.width / view.w;
  const sy = lastFrame.height / view.h;
  draw.fillStyle = caretAt.color || "#000";
  draw.fillRect(Math.round(caretAt.x * sx), Math.round(caretAt.y * sy), Math.max(1, Math.round(2 * sx)), Math.max(4, Math.round(caretAt.h * sy)));
}

setInterval(() => {
  caretOn = !caretOn;
  if (caretAt) paint();
}, BLINK_MS);

function placeCaret(at) {
  caretAt = at;
  caretOn = true; // solid on each move, as a browser's caret is
  paint();
}

keys.addEventListener("focus", paint);
keys.addEventListener("blur", paint);

function told(msg) {
  if (msg.t === "size") {
    view = { w: msg.w, h: msg.h };
  } else if (msg.t === "where") {
    page.where(msg.text, msg.secure);
    placeCaret(null);
  } else if (msg.t === "caret") {
    const ok = ["x", "y", "h"].every((k) => typeof msg[k] === "number" && isFinite(msg[k]));
    placeCaret(ok ? { x: msg.x, y: msg.y, h: msg.h, color: typeof msg.color === "string" ? msg.color : "" } : null);
  } else if (msg.t === "copied") {
    answered(msg.copy, typeof msg.text === "string" ? msg.text : "");
  } else if (msg.t === "note") {
    page.note(msg.text);
  } else if (msg.t === "end") {
    page.ended(msg.end);
  }
}

// -- the pointer ------------------------------------------------------------

// A point on the canvas, in the tab's own CSS pixels.
function at(e) {
  const r = screen.getBoundingClientRect();
  return {
    x: Math.round(((e.clientX - r.left) * view.w) / r.width),
    y: Math.round(((e.clientY - r.top) * view.h) / r.height),
  };
}

function dropMove() {
  clearTimeout(moveTimer);
  moveTimer = null;
  nextMove = null;
}

function flushMove() {
  clearTimeout(moveTimer);
  moveTimer = null;
  if (!nextMove) return;
  send(Object.assign({ t: "move" }, nextMove));
  nextMove = null;
  lastMove = Date.now();
}

screen.addEventListener("mousemove", (e) => {
  nextMove = at(e);
  if (!moveTimer) moveTimer = setTimeout(flushMove, Math.max(0, lastMove + MOVE_MS - Date.now()));
});

// detail is the click's count: 2 for the second of a double click.
screen.addEventListener("mousedown", (e) => {
  if (e.button !== 0) return;
  e.preventDefault();
  keys.focus({ preventScroll: true });
  dropMove(); // the press carries its own point
  pressed = true;
  send(Object.assign({ t: "down", n: Math.min(Math.max(e.detail, 1), 3) }, at(e)));
});

// On the window, so a press let go off the canvas still ends.
window.addEventListener("mouseup", (e) => {
  if (e.button !== 0 || !pressed) return;
  pressed = false;
  dropMove();
  send(Object.assign({ t: "up", n: Math.min(Math.max(e.detail, 1), 3) }, at(e)));
});

screen.addEventListener("wheel", (e) => {
  e.preventDefault();
  const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? view.h : 1;
  send({ t: "wheel", dx: e.deltaX * unit, dy: e.deltaY * unit });
}, { passive: false });

screen.addEventListener("contextmenu", (e) => e.preventDefault());

// -- copy and cut -----------------------------------------------------------

// A copy or cut goes to the person's own clipboard. The service reads the
// selection and answers with a copied message. A browser writes its clipboard
// only while a key press lasts, so the write starts here, on the key, with
// the text to come: Safari and Chrome both wait on it. An empty answer, or
// none, is a refusal, and the clipboard keeps what it had. A note says why.
let copySeq = 0;
const copies = new Map(); // a copy's number, to what settles its text

function copyKey(e) {
  if (e.altKey) return false;
  const k = e.key.toLowerCase();
  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && (k === "c" || k === "x")) return true;
  return (e.ctrlKey && e.key === "Insert") || (e.shiftKey && !e.ctrlKey && !e.metaKey && e.key === "Delete");
}

// Start the write of a copy whose text the service sends with this number.
function copying() {
  const n = ++copySeq;
  let settle;
  const text = new Promise((resolve) => { settle = resolve; });
  copies.set(n, { settle: settle, timer: setTimeout(() => answered(n, ""), COPY_WAIT_MS) });
  const blob = text.then((t) => {
    if (!t) throw new Error("nothing was copied");
    return new Blob([t], { type: "text/plain" });
  });
  if (navigator.clipboard && window.ClipboardItem) {
    navigator.clipboard.write([new ClipboardItem({ "text/plain": blob })]).catch(() => {
      text.then((t) => { if (t) page.note("This browser did not let the page use your clipboard."); });
    });
  } else {
    text.then((t) => { if (t) page.note("This browser cannot take a copy from this page."); });
  }
  return n;
}

// An answer that comes after its copy gave up waiting is no copy's. The
// service's own note has said it copied, so the person is told it did not.
function answered(n, text) {
  const w = copies.get(n);
  if (!w) {
    if (text) page.note("That copy came too late to reach your clipboard. Copy it again.");
    return;
  }
  copies.delete(n);
  clearTimeout(w.timer);
  w.settle(text);
}

// -- the keys ---------------------------------------------------------------

keys.addEventListener("keydown", (e) => {
  if (e.isComposing || IGNORED_KEYS.has(e.key)) return;
  if (e.key === "Shift") {
    if (!shifted) send({ t: "key", key: "Shift" });
    shifted = true;
    return;
  }
  // A paste's text comes with the paste event.
  if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "v") return;
  e.preventDefault();
  const msg = { t: "key", key: e.key, ctrl: e.ctrlKey, meta: e.metaKey, alt: e.altKey };
  if (copyKey(e) && open()) msg.copy = copying();
  send(msg);
});

function letGoOfShift() {
  if (shifted) send({ t: "key", key: "Shift", up: true });
  shifted = false;
}

keys.addEventListener("keyup", (e) => { if (e.key === "Shift") letGoOfShift(); });
keys.addEventListener("blur", letGoOfShift);

keys.addEventListener("paste", (e) => {
  e.preventDefault();
  const text = e.clipboardData.getData("text/plain");
  if (text.length > PASTE_MAX) {
    page.note("That paste is longer than " + PASTE_MAX + " characters, so none of it was sent.");
  } else if (text) {
    send({ t: "paste", text: text });
  }
});

// A character composed from several keys, an accent or an input method's,
// arrives whole.
keys.addEventListener("compositionend", (e) => {
  if (e.data) send({ t: "paste", text: e.data });
  keys.value = "";
});
keys.addEventListener("input", (e) => { if (!e.isComposing) keys.value = ""; });

// -- the end ----------------------------------------------------------------

// Over the socket while it is open. With the socket gone, as the door's
// Hand back, which needs only the claim's cookie.
handBack.addEventListener("click", () => {
  if (!open()) {
    page.handBack();
    return;
  }
  dropMove();
  letGoOfShift();
  send({ t: "hand-back" });
  page.handing(); // until the service's end message says how it ended
});

page.setUp("live");
page.open().finally(connect);
