"""The setup page, its copied request, the guide and the launchers. tests/setup_page_browser.py renders the page in Chrome."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

W = Path(__file__).resolve().parents[1]
APP, PANEL = ((W/name).read_text("utf8") for name in ("owner/public/app.js", "guide/contributor.js"))
OLD = (r"receipt|compar(e|ing|ison)\b|fingerprint|on a call|\bPAIR\b|pairing|invitation|shasum|Get-FileHash|owner is ready|20 minutes"
       r"|separate confirmation|independent")


def test_page_replies():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is not installed here")
    r = subprocess.run([node, "--test", "tests/setup_page.test.mjs"], cwd=W, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("name", ["guide/contributor.js", "guide/GUIDE.md", "guide/Start.command", "guide/Start.cmd"])
def test_no_old_wording_is_left(name):
    text = (W/name).read_text("utf8")
    assert not re.findall(rf".*(?:{OLD}).*", text, re.I) and "—" not in text


def test_page_holds_the_same_panel_and_nothing_older():
    start = APP.index("function nativePreparation(")
    assert APP[start:APP.index("\nfunction readTarget(")] == PANEL
    offer = APP[APP.index("async function offerSetup("):APP.index("let freshUntil")]
    assert not re.search(OLD, offer, re.I)
    # Other views use the word for submission receipts. None may be about an installer.
    assert not re.search(r"legacyPreparation|setupPanel|prepare-qa|WHEELHOUSE|START-HERE|(owner’s|my) (separate|independent)|separate receipt", APP)


def test_request_and_guide_use_the_same_commands():
    request = PANEL[PANEL.index("const setupRequest"):PANEL.index("function contributorPanel(")]
    for words in ("cloudflared access curl ${origin}/owner/v1/contributor/kits", "sh Start.command setup", "Start.cmd setup",
                  "ask me before you install", "Do not run any task", "Keep my Codex sign-in and settings"):
        assert words in request, words
    guide = (W/"guide/GUIDE.md").read_text("utf8")
    for words in ("sh Start.command setup", "Start.cmd setup", "--agree included-only", "--agree existing-credits", "`status`", "`pause`",
                  "`resume`", "`withdraw`", "`work`", "`reset`", "ALLOW ONE", "ALLOW PROJECT"):
        assert words in guide, words


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS launcher")
@pytest.mark.parametrize("args", [(), ("setup",), ("setup", "--agree", "included-only", "--parent", "a  folder")])
def test_mac_launcher_passes_everything_on(tmp_path, args):
    folder, tools = tmp_path/"kit folder", tmp_path/"bin"
    folder.mkdir()
    tools.mkdir()
    shutil.copy(W/"guide/Start.command", folder)
    python = tools/"python3"
    python.write_text('#!/bin/sh\n[ "$3" = verify ] && exit 0\npwd -P\nfor a; do echo "[$a]"; done\nexit 7\n')
    python.chmod(0o700)
    # No terminal and no input, as when Codex runs it.
    r = subprocess.run(["/bin/sh", str(folder/"Start.command"), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path)}, cwd=os.sep)
    assert r.returncode == 7 and not r.stderr
    assert r.stdout.splitlines() == [str(folder.resolve()), "[-IB]", "[setup.py]", *(f"[{a}]" for a in args)]


def test_launchers_say_the_same_and_windows_waits_only_without_arguments():
    """Start.cmd is read here, not run. It needs a run on Windows."""
    mac, windows = ((W/"guide"/name).read_text("utf8") for name in ("Start.command", "Start.cmd"))
    said = re.findall("^echo '(.*)'$", mac, re.M)
    assert len(said) == 2 and said == re.findall("^echo (.*)$", windows, re.M)
    assert re.findall("^.*pause.*$", windows, re.M) == ['if "%~1"=="" pause'] * 2
    assert "%found% -IB setup.py %*\n" in windows and "exit /b %result%\n" in windows
