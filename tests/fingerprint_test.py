"""Tests that the browser's fingerprint agrees with itself, run inside the image.

A page can draw on a canvas and read the pixels back. A stock Firefox hands
back what it drew, the same every time. These tests load a page that does the
reading and sends what it read to the fixture, and they hold these things:

  - a canvas reads back exactly what was drawn, twice over, and the same on
    the next load and after the browser is relaunched
  - a page gets no WebGL, its refusal reads as REFUSAL below, and the browser
    has loaded no GL driver, so a page's shaders reach no Mesa or LLVM code
  - the time zone a page reads is the one CAMOUFOX_TIMEZONE names
  - the architecture a page reads is what Firefox on Linux reports on this
    machine's CPU
  - with CAMOUFOX_IDENTITY unset, the identity follows the machine: macOS on
    a Mac's Docker VM, known by OrbStack's kernel or an Apple CPU in a VM, and
    Linux anywhere else
  - a macOS identity names a GPU that fits the CPU: Apple's on arm64, where a
    page in a secure context finds WebGPU, and an Intel or AMD one on x86_64,
    where it finds none
  - a VNC handoff's headed browser presents the machine the headless one was
    launched as, a synthetic identity's fingerprint included

The identity is set to preset:linux here, so the tests read the same identity
on a Mac's Docker VM as in CI.

Run against a server on 127.0.0.1, never a real site: tests/harness.py says
how, and tests/run.sh runs this file.
"""

import asyncio
import contextlib
import json
import os
import platform
import shutil
import sys
import tempfile
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from harness import Fixture, Said, expect, site

ZONE = "Pacific/Auckland"

harness.load_service(
    {
        "DATA_DIR": "/tmp/fingerprint-test",
        "CAMOUFOX_IDENTITY": "preset:linux",
        "CAMOUFOX_TIMEZONE": ZONE,
        "SITE_GAP_MIN_MS": "100",
        "SITE_GAP_MAX_MS": "150",
        "GLOBAL_PER_MINUTE": "300",
        "GLOBAL_PER_HOUR": "10000",
        "CHALLENGE_WAIT_MS": "1000",
        "SETTLE_MS": "500",
    }
)

from aiohttp import web
from camoufox import utils as camoufox_utils
from camoufox.fingerprints import load_presets

from rynocrawl import api, browser

# The page reads itself and sends the reading to /report, where the fixture
# keeps it. Its image is answered once the reading has arrived, so the page has
# not loaded before then, and the service cannot close it first. The fill is one
# colour, so every pixel read back is known. The text is hashed from
# getImageData: toDataURL's PNG carries a chunk of the browser's own that
# differs from one context to the next, around the same pixels.
PAGE = """<!doctype html><html><head><title>Reading</title></head><body><main><p id="state">reading</p>
<img src="/held" alt="">
<script>
function hash(d) {
  let h = 2166136261;
  for (let i = 0; i < d.length; i++) { h ^= d[i]; h = Math.imul(h, 16777619); }
  return (h >>> 0).toString(16);
}
function same(a, b) {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
  return true;
}
function canvas() {
  const cv = document.createElement('canvas'); cv.width = 200; cv.height = 50;
  const x = cv.getContext('2d');
  x.fillStyle = 'rgb(10, 200, 30)'; x.fillRect(0, 0, 200, 50);
  const solid = x.getImageData(0, 0, 200, 50).data;
  const fill = [10, 200, 30, 255];
  let odd = 0;
  for (let i = 0; i < solid.length; i += 4) if (fill.some((v, k) => solid[i + k] !== v)) odd++;
  x.fillStyle = '#000'; x.font = '20px sans-serif'; x.fillText('one returning visitor', 4, 30);
  x.beginPath(); x.arc(170, 25, 18, 0, 7); x.fillStyle = 'rgba(255, 102, 0, 0.5)'; x.fill();
  const a = x.getImageData(0, 0, 200, 50).data, b = x.getImageData(0, 0, 200, 50).data;
  return {odd: odd, pixels: solid.length / 4, readsAgree: same(a, b),
    urlsAgree: cv.toDataURL() === cv.toDataURL(), drawn: hash(a)};
}
function webgl(kind) {
  const cv = document.createElement('canvas');
  let why = null;
  cv.addEventListener('webglcontextcreationerror', e => { why = e.statusMessage; });
  return cv.getContext(kind) ? 'a context' : 'none: ' + why;
}
function nan() {
  const f = new Float32Array(1), u = new Uint8Array(f.buffer);
  f[0] = Infinity; f[0] = f[0] - f[0];
  return u[3];
}
addEventListener('DOMContentLoaded', () => {
  const reading = {canvas: canvas(), webgl: webgl('webgl'), webgl2: webgl('webgl2'),
    zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    january: new Date(2026, 0, 1).getTimezoneOffset(),
    platform: navigator.platform, oscpu: navigator.oscpu, userAgent: navigator.userAgent, nan: nan()};
  fetch('/report?d=' + encodeURIComponent(JSON.stringify(reading))).then(() => {
    document.getElementById('state').textContent = 'reading sent';
  });
});
</script></main></body></html>"""

# What a page's webglcontextcreationerror event says, in statusMessage, when it
# asks for WebGL 1 or 2: the text of Firefox's webgl.disabled, which Camoufox's
# block_webgl sets. A headed browser shown to a person in a handoff has to give
# a page this same text, so that a site sees one machine before and after.
REFUSAL = "WebGL is currently disabled."

# What a page reads of the CPU, by the machine the browser runs on. Firefox on
# Linux reports "Linux x86_64" in navigator.platform, navigator.oscpu and its
# user agent on any CPU: the browser's own build for aarch64, run with no
# identity, says the same. The NaN that Infinity - Infinity leaves in a
# Float32Array is the CPU's own. Its top byte is 255 on x86 and 127 on ARM.
ARCH = "Linux x86_64"
NAN_BYTE = {"x86_64": 255, "aarch64": 127}

# A GL driver or what it brings, by the name of the file a process has mapped.
GL_FILES = ("libGL", "libEGL", "libgbm", "libLLVM", "swrast", "_dri.so", "libOSMesa", "libvulkan")


async def handler(fx, request):
    if request.path == "/reading":
        return web.Response(text=PAGE, content_type="text/html")
    if request.path == "/report":
        return web.Response(text="kept", content_type="text/plain")
    if request.path == "/held":
        with contextlib.suppress(harness.Fail):  # read() says that no reading came
            await harness.until(lambda: any(q.path == "/report" for q in fx.requests), 8, "")
        return web.Response(status=404)
    return web.Response(
        text="<!doctype html><title>Page</title><main><p>page</p></main>", content_type="text/html"
    )


async def read(http, fx):
    """One load of the page, and what it read."""
    del fx.seen[:], fx.requests[:]
    async with http.post(
        harness.API + "/v2/scrape",
        data=json.dumps({"url": site("/reading")}),
        headers={"Content-Type": "application/json"},
    ) as r:
        body = await r.json(content_type=None)
        expect(r.status == 200, "the scrape answered %s: %s" % (r.status, json.dumps(body)[:600]))
    for _ in range(50):
        sent = [q for q in fx.requests if q.path == "/report"]
        if sent:
            return json.loads(sent[-1].query["d"])
        await asyncio.sleep(0.1)
    raise harness.Fail("the page never sent its reading: %s" % body["data"].get("markdown", "")[:200])


def mapped_gl():
    """The GL files mapped by the browser's processes, each with a process that maps it."""
    found = {}
    for pid in browser.processes(browser.holder.manager):
        try:
            with open("/proc/%d/maps" % pid, encoding="ascii", errors="replace") as f:
                for line in f:
                    name = line.rsplit("/", 1)[-1].strip()
                    if "/" in line and any(part in name for part in GL_FILES):
                        found[name] = pid
        except OSError:  # it ended meanwhile
            continue
    return found


async def t_options(http, fx):
    """Every identity is launched with WebGL off, and a Linux one alone with the canvas
    noise off."""
    opts = browser.launch_options()
    expect(opts.get("canvas_noise") is False, "launched with canvas_noise %r" % opts.get("canvas_noise"))
    expect(opts.get("block_webgl") is True, "launched with block_webgl %r" % opts.get("block_webgl"))
    expect("webgl_config" not in opts, "launched with a GPU named: %s" % sorted(opts))
    was = browser.IDENTITY
    try:
        for name in ("synthetic:linux", "synthetic:windows", "synthetic:macos"):
            browser.IDENTITY = name
            blocked = browser.launch_options().get("block_webgl")
            expect(blocked is True, "%s is launched with block_webgl %r" % (name, blocked))
            got = browser.identity()
            want = False if name.endswith("linux") else None
            expect(
                got.get("canvas_noise") is want,
                "%s is launched with canvas_noise %r" % (name, got.get("canvas_noise")),
            )
    finally:
        browser.IDENTITY = was


async def t_canvas(http, fx):
    """A canvas reads back what was drawn, the same on every read, load and launch."""
    readings = [await read(http, fx), await read(http, fx)]
    await browser.holder.close()  # the next load launches the browser again
    readings.append(await read(http, fx))
    for n, reading in enumerate(readings):
        c = reading["canvas"]
        expect(c["pixels"] == 10000, "load %d read %s pixels" % (n, c["pixels"]))
        expect(
            c["odd"] == 0,
            "load %d: %d of %d pixels of a one-colour fill read back as another" % (n, c["odd"], c["pixels"]),
        )
        expect(c["readsAgree"], "load %d: two getImageData reads of one canvas differ" % n)
        expect(c["urlsAgree"], "load %d: two toDataURL reads of one canvas differ" % n)
    drawn = [r["canvas"]["drawn"] for r in readings]
    expect(
        len(set(drawn)) == 1,
        "the same drawing read back differently across two loads and a relaunch: %s" % drawn,
    )


async def t_no_webgl(http, fx):
    """A page asking for WebGL 1 or 2 gets none and is told REFUSAL, and no browser
    process has a GL driver loaded."""
    reading = await read(http, fx)
    for kind in ("webgl", "webgl2"):
        expect(reading[kind] == "none: " + REFUSAL, "a page asking for %s got %r" % (kind, reading[kind]))
    expect(browser.processes(browser.holder.manager), "the browser's processes were not found")
    found = mapped_gl()
    expect(not found, "the browser has GL files mapped, as file: pid, %s" % found)


async def t_zone(http, fx):
    """A page reads the time zone CAMOUFOX_TIMEZONE names, in Intl and in Date."""
    reading = await read(http, fx)
    expect(reading["zone"] == ZONE, "Intl says %s, and the setting %s" % (reading["zone"], ZONE))
    # Auckland is 13 hours ahead of UTC in January.
    expect(reading["january"] == -780, "a January date is %s minutes from UTC" % reading["january"])


async def t_architecture(http, fx):
    """A page reads the architecture Firefox on Linux reports, in navigator and in the
    User-Agent header, and the CPU's own NaN."""
    reading = await read(http, fx)
    sent = [q.headers.get("User-Agent") for q in fx.requests if q.path == "/reading"]
    for name in ("platform", "oscpu"):
        expect(reading[name] == ARCH, "navigator.%s is %r" % (name, reading[name]))
    expect(ARCH in reading["userAgent"], "navigator.userAgent is %r" % reading["userAgent"])
    expect(
        sent and all(ua == reading["userAgent"] for ua in sent),
        "the page was loaded with User-Agent %s, and reads %r" % (sent, reading["userAgent"]),
    )
    machine = platform.machine()
    expect(machine in NAN_BYTE, "no NaN byte is known for %s" % machine)
    expect(
        reading["nan"] == NAN_BYTE[machine],
        "on %s the NaN's top byte is %s, and %s was expected" % (machine, reading["nan"], NAN_BYTE[machine]),
    )


async def t_default_identity(http, fx):
    """CAMOUFOX_IDENTITY wins when set. Unset or empty, the identity is preset:macos on a
    Mac's Docker VM, by OrbStack's kernel or an Apple CPU in a VM, and preset:linux
    anywhere else."""
    expect(
        (browser.IDENTITY, browser.IDENTITY_WHY) == ("preset:linux", "CAMOUFOX_IDENTITY sets it"),
        "the suite runs as %s, because %s" % (browser.IDENTITY, browser.IDENTITY_WHY),
    )
    orbstack = "7.2.12-orbstack-00394-gbecdd6130068"
    linuxkit = "6.10.14-linuxkit"
    asahi = "6.14.2-401.asahi.fc42.aarch64+16k"
    # /proc/cpuinfo as each CPU writes it, cut to the lines that matter.
    apple = "processor\t: 0\nFeatures\t: fp asimd\nCPU implementer\t: 0x61\nCPU part\t: 0x000\n"
    rosetta = "processor\t: 0\nvendor_id\t: VirtualApple\nmodel name\t: VirtualApple @ 2.50GHz\n"
    intel = "processor\t: 0\nvendor_id\t: GenuineIntel\nmodel name\t: Intel(R) Xeon(R) CPU\n"
    amd = "processor\t: 0\nvendor_id\t: AuthenticAMD\n"
    graviton = "processor\t: 0\nCPU implementer\t: 0x41\nCPU part\t: 0xd0c\n"
    for setting, release, cpuinfo, want in (
        (None, orbstack, apple, "preset:macos"),
        ("", orbstack, intel, "preset:macos"),
        ("  ", orbstack, rosetta, "preset:macos"),
        (None, linuxkit, apple, "preset:macos"),
        (None, linuxkit, rosetta, "preset:macos"),
        (None, linuxkit, intel, "preset:linux"),
        (None, asahi, apple, "preset:linux"),
        (None, "7.0.14-32-pve", intel, "preset:linux"),
        (None, "6.11.0-1018-azure", amd, "preset:linux"),
        (None, "6.8.0-49-generic", graviton, "preset:linux"),
        (None, "6.8.0-49-generic", "", "preset:linux"),
        ("preset:linux", orbstack, apple, "preset:linux"),
        ("synthetic:windows", linuxkit, apple, "synthetic:windows"),
        ("preset:macos", "7.0.14-32-pve", intel, "preset:macos"),
    ):
        got, why = browser.chosen_identity(setting, release, cpuinfo)
        expect(
            got == want,
            "CAMOUFOX_IDENTITY %r on kernel %s, CPU %r, chose %s (%s)"
            % (setting, release, cpuinfo, got, why),
        )
    _, why = browser.chosen_identity(None, orbstack, intel)
    expect("OrbStack" in why and "macOS" in why, "the reason for OrbStack's kernel is %r" % why)
    _, why = browser.chosen_identity(None, linuxkit, apple)
    expect("Apple" in why and "macOS" in why, "the reason for an Apple CPU is %r" % why)


def vendor(preset):
    return (preset.get("webgl") or {}).get("unmaskedVendor")


@contextlib.contextmanager
def identity_as(osname):
    """The browser module set to preset:<osname>, with a DATA_DIR of its own, while the
    block runs. Yields the path its preset is kept at."""
    was = browser.IDENTITY, browser.DATA_DIR
    data = tempfile.mkdtemp(prefix="fingerprint-%s-" % osname)
    browser.IDENTITY, browser.DATA_DIR = "preset:%s" % osname, data
    try:
        yield os.path.join(data, "identity-%s.json" % osname)
    finally:
        browser.IDENTITY, browser.DATA_DIR = was
        shutil.rmtree(data, ignore_errors=True)


def macos_identity():
    return identity_as("macos")


def kept(path):
    """The preset kept at path."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def keep(path, preset):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(preset, f)


async def t_presets_hold_window(http, fx):
    """A preset of any OS is drawn from those whose screen, less its taskbar, holds the
    browser's window. A stored one that does not is drawn again, written back and
    logged with its screen. One that does is kept."""
    bundle: Any = load_presets(browser._ff_major())
    presets = bundle["presets"]
    for osname in ("linux", "windows", "macos"):
        holding = [p for p in presets[osname] if browser.fits(p, osname)]
        short = [p for p in presets[osname] if not browser.holds_window(p)]
        expect(
            holding and short,
            "%s: %d presets fit, %d do not hold the window" % (osname, len(holding), len(short)),
        )
        with identity_as(osname) as path:
            for n in range(20):
                with contextlib.suppress(FileNotFoundError):
                    os.remove(path)
                got = browser.identity()["fingerprint_preset"]
                expect(browser.holds_window(got), "%s draw %d has the screen %s" % (osname, n, got["screen"]))
                expect(kept(path) == got, "%s draw %d was not kept" % (osname, n))
            keep(path, short[0])
            with Said() as said:
                got = browser.identity()["fingerprint_preset"]
            expect(
                browser.holds_window(got),
                "%s: a stored preset that does not hold the window was kept" % osname,
            )
            expect(kept(path) == got, "%s: the preset drawn in its place was not kept" % osname)
            expect(
                any("does not hold the 1280x806 window" in line for line in said.lines),
                "%s: the replacement was not logged with its screen: %s" % (osname, said.lines),
            )
            keep(path, holding[-1])
            got = browser.identity()["fingerprint_preset"]
            expect(
                got == holding[-1] and kept(path) == got,
                "%s: a stored preset that fits was replaced" % osname,
            )


async def t_macos_presets(http, fx):
    """A macOS preset is drawn from those whose GPU fits the CPU: Apple's on arm64, an
    Intel or AMD one on x86_64. A stored one that does not fit is drawn again and
    written back. One that fits is kept."""
    presets: Any = load_presets(browser._ff_major())
    macs = presets["presets"]["macos"]
    apple = [p for p in macs if vendor(p) == "Apple"]
    other = [p for p in macs if vendor(p) != "Apple"]
    expect(
        apple and other,
        "camoufox has %d macOS presets with Apple's GPU, %d with another" % (len(apple), len(other)),
    )
    machine = platform.machine()
    fit, misfit = (apple, other) if machine == "aarch64" else (other, apple)
    # Each holds the window, so the GPU alone decides here. t_presets_hold_window
    # takes the window.
    fit = [p for p in fit if browser.holds_window(p)]
    misfit = [p for p in misfit if browser.holds_window(p)]
    stored = kept

    with macos_identity() as path:
        for n in range(40):
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
            got = browser.identity()["fingerprint_preset"]
            expect(got in fit, "draw %d names %s's GPU on an %s CPU" % (n, vendor(got), machine))
            expect(stored(path) == got, "draw %d was not kept" % n)
        wrong = misfit[0]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(wrong, f)
        with Said() as said:
            got = browser.identity()["fingerprint_preset"]
        expect(got in fit, "a stored preset that does not fit was kept: %s's GPU" % vendor(got))
        expect(stored(path) == got, "the preset drawn in place of one that did not fit was not kept")
        renderer = wrong["webgl"]["unmaskedRenderer"]
        expect(
            any(renderer in line and machine in line for line in said.lines),
            "the replacement was not logged with %r and %s: %s" % (renderer, machine, said.lines),
        )
        right = fit[-1]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(right, f)
        got = browser.identity()["fingerprint_preset"]
        expect(got == right and stored(path) == right, "a stored preset that fits was replaced")


async def t_macos_webgpu(http, fx):
    """Under a macOS identity a page in a secure context finds navigator.gpu on arm64, as on
    a Mac with Apple Silicon, and none on x86_64, as on an Intel Mac. The NaN it reads
    is the same CPU's. The https page is the route's, and no request leaves."""
    page_html = "<!doctype html><title>Secure</title><p>secure</p>"
    with macos_identity():
        await browser.holder.close()
        try:
            b = await browser.holder.ensure()
            ctx = await b.new_context()
            try:
                await ctx.route(
                    "**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=page_html)
                )
                page = await ctx.new_page()
                await page.goto("https://secure.test/")
                got = await page.evaluate(
                    """() => {
                      const f = new Float32Array(1), u = new Uint8Array(f.buffer);
                      f[0] = Infinity; f[0] = f[0] - f[0];
                      return {secure: isSecureContext, gpu: 'gpu' in navigator,
                              platform: navigator.platform, nan: u[3]};
                    }"""
                )
            finally:
                await ctx.close()
        finally:
            await browser.holder.close()  # the next load launches with the suite's identity
    machine = platform.machine()
    expect(got["secure"] and got["platform"] == "MacIntel", "the page read %s" % got)
    expect(
        got["gpu"] is (machine == "aarch64"),
        "on %s a page %s navigator.gpu" % (machine, "finds" if got["gpu"] else "does not find"),
    )
    expect(got["nan"] == NAN_BYTE.get(machine), "on %s the NaN's top byte is %s" % (machine, got["nan"]))


# What a page reads of the machine, by the names of Camoufox's config.
MACHINE = (
    "navigator.userAgent",
    "navigator.platform",
    "navigator.oscpu",
    "navigator.hardwareConcurrency",
    "screen.width",
    "screen.height",
    "screen.colorDepth",
    "window.devicePixelRatio",
    "window.outerWidth",
    "window.outerHeight",
    "fonts",
)


def machine(options):
    """What a browser launched with these options presents, from the config Camoufox
    makes of them, read without a launch."""
    env = camoufox_utils.launch_options(**options).get("env") or {}
    chunks = sorted((int(k.rsplit("_", 1)[1]), v) for k, v in env.items() if k.startswith("CAMOU_CONFIG_"))
    config = json.loads("".join(v for _, v in chunks))
    return {k: config.get(k) for k in MACHINE}


async def t_headed_machine(http, fx):
    """A VNC handoff's headed browser is launched with the headless browser's last options,
    so it presents the same machine. A synthetic identity's fingerprint is drawn once
    for the launch and kept in them."""
    was = browser.IDENTITY
    try:
        browser.IDENTITY = "synthetic:macos"
        await browser.holder.close()
        await read(http, fx)  # the load launches the browser as synthetic:macos
        launched: Any = browser.holder.options
        expect(launched and launched.get("fingerprint"), "the launch's options: %s" % sorted(launched or {}))
        headed = browser.headed_options(":99", 1080)
        expect(headed["fingerprint"] is launched["fingerprint"], "the headed launch drew its own fingerprint")
        # No X server here: the headed options are read headless. What is compared is
        # the machine each presents.
        del headed["virtual_display"]
        headed["headless"] = True
        ours = machine(launched)
        expect(ours["navigator.platform"] == "MacIntel", "the synthetic macOS launch presents %s" % ours)
        theirs = machine(headed)
        differ = {k: (ours[k], theirs[k]) for k in MACHINE if ours[k] != theirs[k]}
        expect(not differ, "the headed browser presents another machine: %s" % differ)
        drawn = machine(browser.launch_options())
        expect(drawn != ours, "a new draw presents the same machine, so the comparison shows nothing")
    finally:
        browser.IDENTITY = was
        await browser.holder.close()  # the next load launches with the suite's identity


async def main():
    fx = Fixture(handler)
    await fx.start()
    harness.SITE_PORT = fx.port
    tests = [
        ("WebGL off for every identity, canvas noise off for a Linux one", t_options),
        ("a canvas reads back what was drawn, every time", t_canvas),
        ("no WebGL, its refusal's text, and no GL driver loaded", t_no_webgl),
        ("the time zone is the setting's", t_zone),
        ("the architecture is Firefox's on Linux, and the NaN the CPU's", t_architecture),
        ("unset, the identity follows the machine", t_default_identity),
        ("a macOS preset's GPU fits the CPU", t_macos_presets),
        ("a preset's screen holds the window", t_presets_hold_window),
        ("WebGPU under a macOS identity follows the CPU", t_macos_webgpu),
        ("a VNC handoff's browser presents the machine launched", t_headed_machine),
    ]
    return await harness.run(tests, api.api_app(), fx)


if __name__ == "__main__":
    harness.main(main)
