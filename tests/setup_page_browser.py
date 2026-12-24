"""Render the built setup page in installed Chrome, headless, with made-up replies: python tests/setup_page_browser.py [OUT]

Every request is answered here, so nothing reaches a network. The browser profile is new and removed afterwards.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
import zipfile

from playwright.sync_api import sync_playwright

W = Path(__file__).resolve().parents[1]
CHROME = os.environ.get("SWARMARIUM_TEST_CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
ORIGIN = "https://workspace.example"
TYPES = {"index.html": "text/html", "app.js": "text/javascript", "style.css": "text/css"}
out = Path(sys.argv[1] if len(sys.argv) > 1 else W/"scratch/page").resolve()
out.mkdir(parents=True, exist_ok=True)


class Fixture:
    def __init__(self, dist):
        with zipfile.ZipFile(dist/"web.zip") as z:
            self.files = {name: z.read(name) for name in TYPES}
        self.kits = json.loads((dist/"manifest.json").read_bytes())
        self.zips = {i["download"]: (dist/i["filename"]).read_bytes() for i in self.kits.values()}
        self.devices, self.setup, self.actions, self.views, self.other = [], self.kits, ["setup"], 0, []

    def __call__(self, route):
        url = route.request.url
        if not url.startswith(ORIGIN + "/"):
            self.other.append(url)
            return route.abort()
        path, headers = url[len(ORIGIN):], {"Cache-Control": "no-store"}
        name = "index.html" if path == "/" else path[1:]
        if name in self.files:
            return route.fulfill(body=self.files[name], content_type=TYPES[name], headers=headers)
        if path in self.zips:
            return route.fulfill(body=self.zips[path], headers={**headers, "Content-Type": "application/zip", "Content-Disposition": "attachment"})
        end = int(time.time() * 1000) + 600_000
        if path in ("/owner/v1/session", "/owner/v1/start"):
            body = dict(state="connected", display="Reviewer", binding="1" * 64, expires=end)
        elif path == "/owner/v1/view":
            self.views += 1
            row = dict(locator="2" * 32, project="Demo project", brief="Connect this computer.", criterion="Setup", version=1,
                       role="reviewer", actions=self.actions, response=None, expires=self.end)
            body = dict(state="ready", assignments=[row | ({"devices": self.devices} if self.actions == ["setup"] else {})])
        elif path == "/owner/v1/qa-setup":
            body = self.setup
        else:
            return route.fulfill(status=404, json={"state": "unavailable"}, headers=headers)
        route.fulfill(json=body, headers=headers)

    end = int(time.time() * 1000) + 900_000


def check(page, fixture, width):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(ORIGIN + "/")
    setup = page.locator(".setup")
    setup.wait_for()
    text = setup.inner_text()
    assert "No computer is registered yet" in text and text.count("Installer verified") == 1
    page.screenshot(path=out/f"empty-{width}.png", full_page=True)

    # A registration arrives while the person has scrolled and focused something. Neither may move.
    page.get_by_role("button", name="Windows x64").focus()
    page.evaluate("document.querySelector('.setup').marked = true; window.scrollTo(0, 200)")
    before = page.evaluate("scrollY")
    fixture.devices = [dict(name="Tims-Mac", platform="macos", state="available"), dict(name="<b>Office PC</b>", platform="windows", state="paused")]
    page.get_by_text("Tims-Mac · Mac · Registered and available", exact=True).wait_for()
    page.get_by_text("<b>Office PC</b> · Windows · Paused", exact=True).wait_for()
    assert page.evaluate("document.querySelector('.setup').marked && document.activeElement.textContent") == "Windows x64"
    moved = page.evaluate("scrollY") - before
    assert before > 0 and abs(moved) < 150, moved  # At most the height of the new lines, by scroll anchoring.
    page.screenshot(path=out/f"registered-{width}.png", full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "the page scrolls sideways"

    # The copied request is the text on the page.
    page.get_by_role("button", name="Copy setup request").click()
    page.get_by_text("Copied. Paste it into Codex.").wait_for()
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied == page.locator(".setup blockquote").evaluate("e => e.textContent")
    assert f"cloudflared access curl {ORIGIN}/owner/v1/contributor/kits" in copied

    # Both downloads are checked by the page before they are saved.
    for label, target in (("Apple silicon Mac", "macos"), ("Windows x64", "windows")):
        page.get_by_role("button", name=label).click()
        save = page.get_by_role("button", name="Download for " + ("Mac" if target == "macos" else "Windows"))
        with page.expect_download() as got:
            save.click()
        page.get_by_text("Downloaded and checked.").wait_for()
        assert sha256(Path(got.value.path()).read_bytes()).hexdigest() == fixture.kits[target]["sha256"]
    path = fixture.kits["windows"]["download"]
    good, fixture.zips[path] = fixture.zips[path], fixture.zips[path][:-1] + b"x"
    save.click()
    page.get_by_text("nothing was saved").wait_for()
    fixture.zips[path] = good

    # Withdrawing the last computer brings the first message back.
    fixture.devices = []
    page.get_by_text("No computer is registered yet").wait_for()
    assert not errors, errors


def refusals(page, fixture):
    fixture.setup = dict(filename="swarmarium-qa.zip", bytes=5, sha256="3" * 64, download="/owner/v1/qa-kit")
    page.goto(ORIGIN + "/")
    page.get_by_text("Setup is unavailable").wait_for()
    fixture.setup = json.loads(json.dumps(fixture.kits))
    fixture.setup["macos"]["sha256"] = "3" * 64
    page.reload()
    page.get_by_text("from different versions").wait_for()
    fixture.setup, fixture.actions = fixture.kits, ["feedback"]
    page.reload()
    page.get_by_label("Your feedback").fill("A draft")
    views = fixture.views
    while fixture.views < views + 2:
        page.wait_for_timeout(200)
    assert page.locator(".setup").count() == 0 and page.get_by_label("Your feedback").input_value() == "A draft"
    fixture.actions = ["setup"]


with tempfile.TemporaryDirectory(dir=W/"scratch") as tmp:
    dist = Path(tmp)/"dist"
    runpy.run_path(str(W/"guide/build.py"))["build"](dist)
    fixture = Fixture(dist)
    # Chrome keeps a socket in its temporary folder. The relative name stays inside this checkout and short enough.
    os.chdir(tmp)
    os.environ["MAC_CHROMIUM_TMPDIR"] = "."
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            Path(tmp)/"profile", executable_path=CHROME, headless=True, accept_downloads=True, downloads_path=Path(tmp),
            chromium_sandbox=False, args=["--disable-crash-reporter", "--disable-breakpad", "--disable-background-networking"],
            permissions=["clipboard-read", "clipboard-write"], viewport=dict(width=1280, height=900))
        context.route("**/*", fixture)
        page = context.pages[0]
        for width, height in ((1280, 900), (390, 844)):
            page.set_viewport_size(dict(width=width, height=height))
            fixture.devices = []
            check(page, fixture, width)
            print("PASS page at", width, "px, screenshots in", out)
        refusals(page, fixture)
        assert not fixture.other, fixture.other
        print("PASS other packages, changed versions and feedback reviews show no setup")
        context.close()
