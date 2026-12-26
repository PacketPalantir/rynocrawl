// The handoff's VNC view, in the person's browser. handoff.js claims the link
// and keeps the page around the screen. This hands the screen to noVNC, which
// shows the session's browser and sends the person's pointer and keys, and
// hands the session back. The service decides what reaches the browser:
// vnc.py reads everything this page sends.

import RFB from "/static/vnc/novnc/core/rfb.js";
import * as page from "/static/handoff.js";

const screen = document.getElementById("screen");
const handBack = document.getElementById("hand-back");

let rfb = null;
let opened = false;

// On a Mac, noVNC sends the left Command key as Alt, as TigerVNC's viewer does,
// so Command+V reached the service as Alt+V and was dropped. The page takes
// the Command keys before noVNC does: Command with one of these letters goes
// as Control, which the service allows, and every other Command chord goes
// nowhere, as it would have as Alt.
const XK_CONTROL_L = 0xffe3;
const COMMANDED = { a: 0x61, c: 0x63, x: 0x78, v: 0x76, z: 0x7a };

function command(e) {
  if (!page.MAC) return;
  const isCommand = e.code === "MetaLeft" || e.code === "MetaRight";
  if (!isCommand && !e.metaKey) return;
  e.stopPropagation();
  e.preventDefault();
  if (e.type !== "keydown" || isCommand || e.ctrlKey || e.altKey || e.shiftKey) return;
  const keysym = COMMANDED[e.key.toLowerCase()];
  if (keysym === undefined || !rfb || page.isDone()) return;
  page.input();
  rfb.sendKey(XK_CONTROL_L, "ControlLeft", true);
  rfb.sendKey(keysym, e.code);
  rfb.sendKey(XK_CONTROL_L, "ControlLeft", false);
}

// Capture, on the screen's own element, comes before noVNC's listeners on its
// canvas inside it.
screen.addEventListener("keydown", command, true);
screen.addEventListener("keyup", command, true);

// Every key and pointer event noVNC sends counts as the person's input, as the
// service counts it, so the clock in the header starts over.
for (const kind of ["keydown", "pointerdown", "pointermove", "wheel"]) {
  screen.addEventListener(kind, () => page.input(), { capture: true, passive: true });
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(scheme + "//" + location.host + page.base + "/ws");
  // A text message is a note for the person. The binary ones are RFB, and noVNC reads
  // every message its own listener is given. This listener is added first, so it runs
  // first and keeps the text ones from it.
  socket.addEventListener("message", (e) => {
    if (typeof e.data !== "string") return;
    e.stopImmediatePropagation();
    page.note(JSON.parse(e.data).text);
  });
  rfb = new RFB(screen, socket, { shared: true });
  rfb.scaleViewport = true;
  rfb.resizeSession = false;
  rfb.focusOnClick = true;
  rfb.addEventListener("connect", () => {
    opened = true;
    page.ready();
    rfb.focus();
  });
  rfb.addEventListener("disconnect", () => {
    // Handing back closes the socket too, and says how it went itself.
    if (page.isDone() || page.isHandingBack()) return;
    if (!opened) page.unopened();
    else page.lost();
  });
  rfb.addEventListener("securityfailure", () => {
    page.note("The browser's screen could not be opened.");
  });
}

handBack.addEventListener("click", () => page.handBack());

page.setUp("vnc");
page.open().finally(connect);
