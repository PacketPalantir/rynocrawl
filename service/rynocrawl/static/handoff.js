// What both of the handoff's views share in the person's browser: the splash
// while the view opens, the header and its clock, the end's card and the
// notes. live.js and vnc.js draw the screen and carry the person's input.
//
// The order on a new link: /about reads the link without spending it, so the
// splash says why the person is there at once. /claim then spends it and
// answers once the view is open, which for the VNC view takes half a minute.
// The view's own socket comes last. A reload carries no token: the claim's
// cookie lets it back in, and /info says what /about would have.

const $ = (id) => document.getElementById(id);

export const id = location.pathname.split("/")[2] || ""; // /h/<id>
export const base = "/h/" + encodeURIComponent(id);
export const MAC = /^(Mac|iPhone|iPad|iPod)/.test(navigator.platform);

const POLL_S = 10; // how often the clock asks the service how long is left
const POLL_WARN_S = 5; // and while it shows the warning
const WARN_S = 30; // the clock turns amber, and the warning shows, under this
const NOTE_MS = 4000;

// How each end is put to the person: [icon, title, text].
const ENDS = {
  completed: ["done", "Handed back", "The agent has the page again. You can close this tab."],
  abandoned: ["clock", "This handoff ended", "Nothing was clicked or typed for IDLE, so the page went back to the agent."],
  expired: ["clock", "This handoff ran out of time", "It reached its time limit, so the page went back to the agent."],
  cancelled: ["back", "The agent took the page back", "You can close this tab."],
  failed: ["link", "The handoff stopped", "The service ended it, and the page went back to the agent. You can close this tab."],
  ended: ["clock", "This handoff ended", "The page went back to the agent. You can close this tab."],
  handing: ["back", "Handing back\u2026", "Checking the page before the agent gets it. Keep this tab open for a moment."],
  unsure: ["link", "The connection dropped", "It closed before the service said how the handoff ended. The agent can say whether it has the page."],
  used: ["link", "This link can't be opened", "It was already used, or it ran out of time. Ask the agent for a new one."],
  unopened: ["link", "The handoff could not be opened", "Ask the agent for a new link."],
  unreachable: ["link", "The handoff could not be reached", "The service did not answer. Check the connection, then reload this page."],
};

let expect = { s: 25, words: "about 25" };
const started = performance.now();
let loading = null; // the splash's timer, until the view is ready
let step = 2;
let isReady = false;
let done = false;
let guessed = false; // the end shown was read from the clock, and the service may yet say
let waiting = false; // handed back over the view's socket, and the service has not said how it ended
let handingBack = false;
let refusal = null; // why the link was refused: {status, error}, or null
let wantsWhere = false; // the view takes the tab's address from /info
let idleS = 180;
let deadline = null; // when the handoff ends, as things stand, in seconds of performance.now()
let ttl = null; // when HANDOFF_TTL_S ends it, whatever the person does
let held = null; // {s, at}: heldS from the last /info, and when it was read
let poller = null;
let ticker = null;
let noteTimer = null;

function now() {
  return performance.now() / 1000;
}

function fmt(seconds) {
  const s = Math.max(0, Math.ceil(seconds));
  return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
}

function lasting(seconds) {
  const s = Math.round(seconds);
  if (s < 60) return s + " s";
  const m = Math.floor(s / 60);
  return s % 60 ? m + " min " + (s % 60) + " s" : m === 1 ? "1 minute" : m + " minutes";
}

function said(text) {
  const t = String(text || "").trim();
  return t ? t[0].toUpperCase() + t.slice(1) : "";
}

// -- talking to the door --------------------------------------------------------

async function post(path, body) {
  try {
    const r = await fetch(base + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      credentials: "same-origin",
      cache: "no-store",
    });
    const answer = await r.json().catch(() => ({}));
    return { ok: r.ok, status: r.status, body: answer, error: answer.error || "" };
  } catch (e) {
    return { ok: false, status: 0, body: {}, error: "" };
  }
}

// The handoff as /info gives it, null once it is no longer this browser's, and
// undefined when the door did not answer.
async function info() {
  try {
    const r = await fetch(base + "/info", { credentials: "same-origin", cache: "no-store" });
    return r.ok ? await r.json() : null;
  } catch (e) {
    return undefined;
  }
}

// -- the splash -------------------------------------------------------------------

// view is "live" or "vnc"; the VNC view takes the tab's address from /info,
// since nothing else tells its page.
export function setUp(view) {
  document.body.classList.toggle("mac", MAC);
  wantsWhere = view === "vnc";
  expect = view === "vnc" ? { s: 25, words: "about 25" } : { s: 5, words: "a few" };
  $("step-2-text").textContent = view === "vnc" ? "Starting a browser for you" : "Opening the page";
  loading = setInterval(paintSplash, 250);
  paintSplash();
}

function paintSplash() {
  const elapsed = (performance.now() - started) / 1000;
  $("eta").textContent = step === 2 ? Math.floor(elapsed) + " s of " + expect.words : "";
  // Toward 92% on the usual time. ready() fills it.
  const value = step === 2 ? Math.min(92, (elapsed / expect.s) * 92) : 95;
  $("progress").value = Math.max($("progress").value, value);
}

function toStep(n) {
  step = n;
  for (let i = 1; i <= 3; i++) {
    $("step-" + i).className = i < n ? "done" : i === n ? "now" : "";
  }
  paintSplash();
}

// What /about or /info said of the handoff: the site, the reason, the limits.
function show(about) {
  if (about.site) {
    $("site").textContent = about.site;
    $("on-site").hidden = false;
    if (!$("where-text").dataset.told) $("where-text").textContent = about.site;
  }
  const reason = String(about.reason || "").trim();
  $("reason-text").textContent = reason;
  $("reason").hidden = !reason;
  $("why-text").textContent = reason;
  $("why-text").hidden = !reason;
  $("why-label").hidden = !reason;
  if (reason) $("why-text").setAttribute("title", reason);
  if (typeof about.idleS === "number") idleS = about.idleS;
}

// Read the link, claim it, and return once the view's socket may open.
export async function open() {
  const token = location.hash.slice(1);
  if (token) {
    // The token leaves the address bar and the history before it is sent.
    history.replaceState(null, "", location.pathname);
    const about = await post("/about", { token: token });
    if (about.ok) {
      show(about.body);
      const claimed = await post("/claim", { token: token });
      if (!claimed.ok) refusal = claimed;
    } else {
      refusal = about;
    }
    // Whatever was said, the socket tries: a cookie from an earlier claim in
    // this browser still lets it in.
  } else {
    const got = await info();
    if (got) show(got);
  }
  toStep(3);
}

// The splash goes, and the clock starts. The live view calls this once its first
// frame is drawn, and the VNC view when noVNC connects, which can be before the
// service sends any of the screen.
export async function ready() {
  if (isReady || done) return;
  isReady = true;
  toStep(4);
  $("progress").value = 100;
  clearInterval(loading);
  setTimeout(() => {
    if (done) return;
    document.body.classList.remove("loading");
    $("splash").classList.remove("on");
  }, 200);
  $("hand-back").disabled = false;
  await poll();
  ticker = setInterval(paintClock, 1000);
}

// The view never opened: the link was refused, or the door did not answer.
export function unopened() {
  if (done) return;
  if (refusal === null) {
    ended("unopened");
  } else if (refusal.status === 0) {
    ended("unreachable", "", true);
  } else if (refusal.status === 403 || refusal.status === 429) {
    ended("used", said(refusal.error), true);
  } else {
    ended("unopened", said(refusal.error), true);
  }
}

// -- the address ------------------------------------------------------------------

// The tab's scheme and host, as the service read them from its own address.
export function where(text, secure) {
  const el = $("where");
  $("where-text").textContent = text || "no page";
  $("where-text").dataset.told = "1";
  el.classList.toggle("insecure", !secure);
  el.setAttribute(
    "title",
    secure ? "The page's address" : "The page's address. It is not https, so what is sent to it can be read on the way."
  );
}

// -- the clock --------------------------------------------------------------------

async function poll() {
  clearTimeout(poller);
  if (done) return;
  const got = await info();
  if (done) return;
  if (got === null) {
    // No longer this browser's: the view's socket says how it ended, if it can.
    setTimeout(() => ended(guess(), "", false, true), 1500);
    return;
  }
  if (got) {
    const t = now();
    if (typeof got.expiresS === "number") deadline = t + got.expiresS;
    if (typeof got.endsIn === "number") ttl = t + got.endsIn;
    if (typeof got.heldS === "number") held = { s: got.heldS, at: t };
    if (typeof got.idleS === "number") idleS = got.idleS;
    if (wantsWhere && got.where) where(got.where.text, got.where.secure);
    paintClock();
  }
  const warn = deadline !== null && deadline - now() <= WARN_S;
  poller = setTimeout(poll, (warn ? POLL_WARN_S : POLL_S) * 1000);
}

function idleBound() {
  return deadline !== null && ttl !== null && deadline < ttl - 0.5;
}

function paintClock() {
  if (deadline === null || done) return;
  const left = Math.max(0, deadline - now());
  $("clock-word").textContent = idleBound() ? "Ends if idle in " : "Ends in ";
  $("clock-time").textContent = fmt(left);
  const warn = left <= WARN_S;
  $("clock").classList.toggle("warn", warn);
  document.body.classList.toggle("idle-warn", warn);
  $("warning-text").textContent = idleBound()
    ? "Still there? This handoff ends in " + fmt(left) + " unless you click or type."
    : "This handoff reaches its time limit in " + fmt(left) + ". Hand back before then.";
}

// The person clicked, typed, moved or scrolled: the service's idle limit
// counts from now again, as long as the time limit allows.
export function input() {
  if (done || deadline === null) return;
  deadline = ttl === null ? now() + idleS : Math.min(now() + idleS, ttl);
  paintClock();
}

// How it most likely ended, by the clock, when the service could not say.
function guess() {
  if (deadline !== null && deadline - now() <= 3) return idleBound() ? "abandoned" : "expired";
  return "ended";
}

// -- the end ----------------------------------------------------------------------

// end is one of ENDS. A guess gives way to the service's own word, and the wait
// for that word to anything.
export function ended(end, detail, bare, isGuess) {
  if (done && !waiting && !(guessed && !isGuess)) return;
  done = true;
  guessed = Boolean(isGuess);
  waiting = end === "handing";
  clearInterval(loading);
  clearInterval(ticker);
  clearTimeout(poller);
  const [icon, title, text] = ENDS[end] || ENDS.ended;
  $("end-icon").dataset.icon = icon;
  $("end-title").textContent = title;
  $("end-text").textContent = detail || text.replace("IDLE", lasting(idleS));
  let fine = "";
  if (end === "completed" && held) fine = "You held it for " + lasting(held.s + now() - held.at) + ".";
  else if (end === "abandoned" || end === "expired") fine = "The agent can ask for a new link.";
  $("end-fine").textContent = fine;
  $("end-fine").hidden = !fine;
  $("end-actions").hidden = true;
  $("hand-back").disabled = true;
  const body = document.body.classList;
  body.remove("loading", "idle-warn");
  body.add("ended");
  body.toggle("bare", Boolean(bare));
  $("splash").classList.remove("on");
  $("end").classList.add("on");
}

export function isDone() {
  return done;
}

// Handed back over the view's socket: no more input goes out. The service checks
// the page once more, then says over the same socket how the handoff ended.
export function handing() {
  ended("handing", "", false, true);
}

// The socket closed. After a hand-back it took the service's word with it.
export function unanswered() {
  if (waiting) ended("unsure", "", false, true);
}

// The view's socket closed with the handoff still open, or so it seemed.
export async function lost() {
  if (done) return;
  const got = await info();
  if (done) return;
  if (got === null) {
    ended(guess(), "", false, true);
    return;
  }
  $("end-icon").dataset.icon = "link";
  $("end-title").textContent = "The connection to the browser dropped";
  $("end-text").textContent = "The page is still yours until the handoff ends. Reconnect to go on.";
  $("end-fine").hidden = true;
  $("end-actions").hidden = false;
  $("end").classList.add("on");
}

$("reconnect").addEventListener("click", () => location.reload());

// -- notes --------------------------------------------------------------------------

export function note(text, forMs) {
  const el = $("toast");
  el.textContent = text;
  el.classList.add("on");
  clearTimeout(noteTimer);
  noteTimer = setTimeout(() => el.classList.remove("on"), forMs || NOTE_MS);
}

// -- Hand back --------------------------------------------------------------------

export function isHandingBack() {
  return handingBack;
}

// Only the service's yes says the session went back. A refusal, with the
// handoff no longer this browser's, says it ended: the service may have ended
// it some other way, and the agent is told that way, never "completed".
export async function handBack() {
  $("hand-back").disabled = true;
  handingBack = true;
  let refused = false;
  try {
    const r = await fetch(base + "/done", { method: "POST", credentials: "same-origin", cache: "no-store" });
    if (r.ok) {
      // How it ended: a closing check of the page that fails ends it as failed.
      let state = "completed";
      try {
        const b = await r.json();
        if (b && typeof b.state === "string" && ENDS[b.state]) state = b.state;
      } catch (e) {
        // No word on it: the person handed it back.
      }
      ended(state);
      return;
    }
    refused = true;
  } catch (e) {
    // The door did not answer: said below.
  }
  handingBack = false;
  if (refused && (await info()) === null) {
    ended(guess(), "", false, true);
    return;
  }
  note("The browser could not be handed back. Try again.");
  $("hand-back").disabled = false;
}
