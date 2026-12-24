"""Build, assemble and exercise a synthetic owner distribution. Offline, disposable, private loopback only.

    python checks/verify_origin.py --wheelhouse FOLDER [--work FOLDER] [--without-jwt]
    python checks/verify_origin.py --assembled FOLDER [--work FOLDER] [--without-jwt]

The first form makes everything from this source for a reserved example address, twice, and checks that old inputs are
refused. The second form exercises a distribution you already assembled, without changing it.
The origin code runs from origin.pyz itself. Sign-in is replaced by scripted identities and SpacetimeDB by a scripted
`dashboard` procedure, so this proves neither Cloudflare Access nor a real database.
"""
import argparse
from contextlib import closing, redirect_stdout
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import uuid
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import assemble  # noqa: E402

SITE = {"site": "https://workspace.example.com/owner/v1/contributor"}


def passed(what):
    print("PASS", what, flush=True)


def need(condition, why):
    if not condition:
        raise AssertionError(why)


def refused(what, call, expect):
    try:
        with redirect_stdout(io.StringIO()):
            call()
    except SystemExit as error:
        need(expect in str(error), f"{what}: refused for another reason: {error}")
        return passed("refused " + what)
    raise AssertionError(what + " was accepted")


# Build and refusal checks

def rewrite(path, change):
    """The same archive with one changed member."""
    with ZipFile(path) as z:
        files = {n: z.read(n) for n in z.namelist()}
    change(files)
    path.write_bytes(assemble.packed(files))


def build_checks(work, wheelhouse):
    root = assemble.ROOT
    site = work/"site.json"
    site.write_text(json.dumps(SITE), encoding="utf8")
    for n in "12":
        subprocess.run([sys.executable, "-B", str(root/"guide/build.py"), "--synthetic", "--site", str(site), "--wheelhouse",
                        str(wheelhouse), "--out", str(work/("kits"+n))], check=True, stdout=subprocess.DEVNULL)
        assemble.assemble(root, work/("kits"+n), site, work/("out"+n), synthetic=True)
    one, two = ({p.relative_to(work/o).as_posix(): p.read_bytes() for p in (work/o).rglob("*") if p.is_file()} for o in ("out1", "out2"))
    need(one == two, "two builds differ")
    passed(f"two complete builds are identical, {len(one)} files")
    need(not any(n.endswith((".sqlite", ".pem", ".key", ".pyc")) or Path(n).name in
                 ("policy.json", "spacetime.json", "qa.json", "operator.json", "settings.json") for n in one), "private state in the output")
    passed("no policy, state or credential file in the output")

    def trial(name, change, source=root, site_file=site, synthetic=True):
        kits = work/("bad-"+name)
        shutil.copytree(work/"kits1", kits)
        change(kits)
        return lambda: assemble.assemble(source, kits, site_file, work/("never-"+name), synthetic)

    page = root/"owner/public/app.js"
    refused("source dashboard without package pins", trial("page", lambda k: rewrite(
        k/"web.zip", lambda f: f.update({"app.js": assemble.text(page)}))), "Stale dashboard")
    refused("old dashboard text", trial("text", lambda k: rewrite(
        k/"web.zip", lambda f: f.update({"index.html": f["index.html"] + b" "}))), "Stale dashboard")
    refused("dashboard with an extra file", trial("extra", lambda k: rewrite(
        k/"web.zip", lambda f: f.update({"old.js": b""}))), "Stale dashboard")
    refused("kit with old code", trial("kit", lambda k: rewrite(
        k/"swarmarium-macos.zip", lambda f: f.update({"provision.py": b"old"}))), "Stale swarmarium-macos.zip")
    refused("kit with an unlisted wheel", trial("wheel", lambda k: rewrite(
        k/"swarmarium-windows.zip", lambda f: f.update({"wheels/other-1-py3-none-any.whl": b"x"}))), "does not list")
    def manifest(k):
        data = json.loads((k/"manifest.json").read_text())
        data["macos"]["bytes"] += 1
        (k/"manifest.json").write_text(json.dumps(data))
    refused("wrong manifest", trial("manifest", manifest), "manifest.json")
    refused("missing kit", trial("missing", lambda k: (k/"swarmarium-windows.zip").unlink()), "Missing")
    other = work/"other.json"
    other.write_text(json.dumps({"site": SITE["site"].replace("workspace", "other")}))
    refused("kits for another site", trial("site", lambda k: None, site_file=other), "Stale swarmarium")
    refused("example address without --synthetic", trial("example", lambda k: None, synthetic=False), "example address")
    refused("existing output folder", lambda: assemble.assemble(root, work/"kits1", site, work/"out1", True), "already exists")
    need(not list(work.glob("never-*")), "a refused build left output")
    for name, change, why in (("changed file", lambda o: (o/"owned/queues.py").write_bytes(b""), "Changed file"),
                              ("added file", lambda o: (o/"policy.json").write_bytes(b"{}"), "Unexpected or missing")):
        damaged = work/("damaged-"+name.split()[0])
        shutil.copytree(work/"out1", damaged)
        change(damaged)
        refused("assembled folder: " + name, lambda: assemble.verify(damaged), why)
    return work/"out1"


# Runs in its own process, with the origin from the archive

class Storage(BaseHTTPRequestHandler):
    """Scripted stand-in for the `dashboard` procedure: revision guard and row deltas in memory."""
    rows = {"owner": {}, "assignments": {}, "review": {}, "sessions": {}}
    version, audit, lock, token = 0, [], threading.Lock(), secrets.token_hex(16)
    database = "ab" * 32

    def log_message(self, *args):
        pass

    def do_POST(self):
        op, args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        good = (self.path == f"/v1/database/{self.database}/call/dashboard?confirmed=true"
                and self.headers["Authorization"] == "Bearer " + self.token)
        cls = type(self)
        with cls.lock:
            edit = json.loads(args)
            if op == "read":
                result = json.dumps(dict(version=cls.version, rows=cls.rows, audit=[]))
            elif op != "commit":
                result = "denied"
            elif edit["version"] != cls.version:
                result = "conflict"
            else:
                for name, table in cls.rows.items():
                    for key, row in edit["changes"][name].items():
                        table.pop(key, None) if row is None else table.__setitem__(key, row)
                cls.audit += edit["audit"]
                cls.version += 1
                result = "ok"
        body = json.dumps(result).encode()
        self.send_response(200 if good else 403)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def inert_jwt():
    """Only the names the origin needs to load. Any use fails."""
    module = types.ModuleType("jwt")
    for name in ("PyJWTError", "PyJWKClientConnectionError"):
        setattr(module, name, type(name, (Exception,), {}))
    sys.modules["jwt"] = module


def exercise(out, work, without_jwt):
    os.umask(0o077)
    if without_jwt:
        inert_jwt()
    os.environ["SWARMARIUM_OWNER_HOME"] = str(work/"owned-home")
    sys.path.insert(0, str(out/"origin.pyz"))
    from werkzeug.test import Client
    import swarmarium
    from owner import owner_origin as o, owner_store as st, queues
    from swarmarium.enrollment_cli import make_private_directory
    from owner import creator_adapter, relay  # noqa: F401  The dashboard's operator views and the work window.
    need(all("origin.pyz" in m.__file__ for m in (o, st, queues, creator_adapter, relay, swarmarium)), "code came from elsewhere")
    passed("owner package, operator views and runtime load from origin.pyz")
    if os.name != "posix":
        queues.DISPOSABLE = True

    record, dist = json.loads((out/"build.json").read_text("utf8")), out/"dist"
    manifest = json.loads((dist/"manifest.json").read_text("utf8"))
    state = work/"state"
    make_private_directory(state)  # Windows ignores modes, so this sets the access list there.

    def put(name, data):
        (state/name).write_text(json.dumps(data), encoding="utf8")
        (state/name).chmod(0o600)

    host = record["site"].split("/")[2]
    put("site.json", {"host": host})
    o.configure_site(state)
    need(record["site"] == o.ORIGIN + "/owner/v1/contributor", "the origin and the kits use another address")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Storage)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = state/"spacetime.json"
    put(path.name, dict(port=server.server_port, database=Storage.database, token=Storage.token))

    def user(name):
        return dict(issuer="https://synthetic.cloudflareaccess.com", audience="3"*64, email=name+"@example.invalid", subject=str(uuid.uuid4()))
    admin, reviewer = user("owner"), user("reviewer")
    st.initialize(path, st.Identity(**admin))
    st.administer(path, "enable", {})
    item = st.administer(path, "add", dict(project="Demo", brief="Connect this device", criterion="Setup"))["locator"]
    staged = st.administer(path, "review-stage", dict(identity=reviewer, locator=item, seconds=600))
    locator, end = staged["locator"], staged["expires"]
    st.administer(path, "review-enable", {"locator": locator})
    before = st.call(json.loads(path.read_text()), "read")
    try:
        st.commit(json.loads(path.read_text()), dict(before, version=before["version"]-1), dict(before, audit=[dict(at=1, event="x")]))
    except RuntimeError:
        passed("owner commands store through the procedure protocol and a stale revision is refused")
    else:
        raise AssertionError("stale revision accepted")

    o.authenticate = lambda identity, keys, who: end if who == identity.email.split("@")[0] else None
    pins = {t: record["kits"][t] for t in ("macos", "windows")}
    for t in pins:
        shutil.copyfile(dist/manifest[t]["filename"], state/manifest[t]["filename"])
        (state/manifest[t]["filename"]).chmod(0o600)

    def start(project="demo", sha=pins):
        put("qa.json", dict(item=item, review=locator, sha256=sha, **({"project": project} if project else {})))
        return Client(o.application(path, o.files("owner").joinpath("public"), keys=object(), **o.staged_kit(state)))
    try:
        start(sha=dict(pins, macos="0"*64))
    except ValueError:
        passed("the origin refuses a kit that is not the pinned one")
    else:
        raise AssertionError("wrong kit accepted")
    client = start(project=None)

    def send(route, code, who="reviewer", payload=None, bind="", browser=True, prefix="/owner/v1/"):
        headers = {"Cf-Access-Jwt-Assertion": who, **({"Origin": o.ORIGIN} if browser else {}),
                   **({"X-Personal-Binding": bind} if bind else {})}
        r = client.open(prefix+route, base_url=o.ORIGIN, method="GET" if payload is None else "POST", headers=headers,
                        environ_overrides={"REMOTE_ADDR": "127.0.0.1"}, **({} if payload is None else {"json": payload}))
        need(r.status_code == code, (route, r.status_code, r.get_data()[:120]))
        need("no-store" in r.headers["Cache-Control"], "cacheable reply")
        return r

    with ZipFile(dist/"web.zip") as web:
        for name in assemble.PAGES:
            need(send("" if name == "index.html" else name, 200, prefix="/").data == web.read(name), "another page: " + name)
    passed("the origin serves the final web.zip pages")

    node = shutil.which(os.environ.get("SWARMARIUM_TEST_NODE", "node"))
    with ZipFile(dist/"web.zip") as web:
        (work/"app.mjs").write_bytes(web.read("app.js"))

    def accepted(view, who):
        if node:
            code = ("import {readFileSync} from 'node:fs'; import {validReply} from './app.mjs'; const [v,w]=JSON.parse(readFileSync(0,'utf8'));"
                    "if (!validReply('view',200,v,null,w)) throw Error('The page rejects this view')")
            subprocess.run([node, "--input-type=module", "-e", code], cwd=work, input=json.dumps([view, who]), text=True, check=True)

    def view(who="reviewer"):
        bind = send("start", 200, who, {}).get_json()["binding"]
        got = send("view", 200, who, {}, bind).get_json()
        accepted(got, "Reviewer" if who == "reviewer" else "Owner")
        return got, bind
    send("start", 403, "unknown", {})
    view("owner")
    got, bind = view()
    need(got["assignments"][0]["actions"] == ["setup"], "setup is not offered")
    need(send("qa-setup", 200, payload={}, bind=bind).get_json() == manifest, "another download list")
    for t in pins:
        need(send("qa-kit-"+t, 200).data == (dist/manifest[t]["filename"]).read_bytes(), "another download")
    send("contributor/kits", 404, browser=False)
    passed("owner and reviewer views, and both exact downloads. Registration stays off until a project is named")
    if not node:
        print("NOT TESTED Node.js is missing, so the page did not check the origin's replies", flush=True)

    client = start()
    kits = send("contributor/kits", 200, browser=False).get_json()
    need(kits == {t: dict(manifest[t], download="/owner/v1/contributor/kit-"+t) for t in pins}, "another registration kit")

    def device(code, who="reviewer", **message):
        return send("contributor/device", code, who, message, browser=False).get_json()
    names = {}
    for t in pins:
        with ZipFile(dist/manifest[t]["filename"]) as z:
            setup = sha256(z.read("setup.py")).hexdigest()
        device(403, "owner", action="offer", platform=t, kit=setup)
        need(device(409, action="offer", platform=t, kit="0"*64) == {"state": "update"}, "old kit accepted")
        offer = device(200, action="offer", platform=t, kit=setup)["offer"]
        need(offer["permission"] == "registration", "an offer grants more than registration")
        proof = dict(harness="isolated-text-v1", model="synthetic-model", effort="medium", platform=t, billing="included-only",
                     version="0", tools=[], turns=0, **{k: secrets.token_hex(32) for k in
                     ("account_sha256", "challenge", "binary_sha256", "settings_sha256")})
        entry, key = dict(offer=offer, device=dict(name="Computer "+t, platform=t), usage="included-only", proof=proof,
                          agreed_ms=st.now_ms()), secrets.token_urlsafe(32)
        device(400, action="register", key=key, record=dict(entry, usage="existing-credits"))
        device(400, action="register", key=key, record=dict(entry, proof=dict(proof, turns=1)))
        device(409, action="register", key=key, record=dict(entry, offer=dict(offer, expires=end+1)))
        done = device(200, action="register", key=key, record=entry)
        client = start()
        need(device(200, action="register", key=key, record=entry) == done, "a repeat changed the registration")
        names[t] = done["device"], key
    need([d["state"] for d in view()[0]["assignments"][0]["devices"]] == ["available"]*2, "devices are not shown")
    name, key = names["macos"]
    device(410, action="pause", device=name, key=names["windows"][1])
    for action, result in (("pause", "paused"), ("resume", "available"), ("withdraw", "withdrawn"), ("resume", "withdrawn")):
        need(device(200, action=action, device=name, key=key)["state"] == result, action)
    send("contributor/setup", 403, payload={}, browser=False)
    with closing(sqlite3.connect(state/"devices/authority.sqlite")) as db:
        grants = {p for (row,) in db.execute("SELECT permissions_json FROM actors") for p in json.loads(row)}
        need(grants == {"work:read"} and not db.execute("SELECT count(*) FROM work_orders").fetchone()[0], "registration granted work")
    need(not any(k.encode() in p.read_bytes() for p in state.rglob("*") if p.is_file() and p.suffix != ".zip"
                 for _, k in names.values()), "a device key was stored")
    passed("registration on both platforms, consent checks, repeat after restart, pause, withdrawal. No work and no stored key")

    need(o.operator_binding(state) is None, "operator view without a binding")
    put("operator.json", dict(project="demo", creator_orders=True))
    selected = o.operator_binding(state)
    need(callable(selected) and callable(selected.discover), "operator view does not load")
    try:
        selected.discover()
    except PermissionError:
        passed("the operator view loads only from operator.json and refuses without that project's private home")
    else:
        raise AssertionError("operator view without a project home")
    st.administer(path, "review-suspend", {"locator": locator})
    send("contributor/kits", 403, browser=False)
    send("qa-kit-macos", 403)
    st.administer(path, "disable", {})
    send("start", 403, "owner", {})
    passed("suspending a review and disabling the owner end access at once")
    server.shutdown()
    server.server_close()


def command(out, without_jwt):
    """The archive's own entry point. It is the real command, so it needs the real packages."""
    if without_jwt or not importlib.util.find_spec("waitress"):
        return print("NOT TESTED The origin.pyz command itself did not start. It needs the owner extra", flush=True)
    r = subprocess.run([sys.executable, "-B", str(out/"origin.pyz"), "--help"], capture_output=True, text=True)
    root = os.name == "posix" and os.geteuid() == 0
    need(r.returncode == 0 and "serve" in r.stdout if os.name == "posix" and not root
         else "unprivileged operator account" in r.stderr, r.stderr[-300:])
    passed("origin.pyz starts its command" if os.name == "posix" and not root else "origin.pyz refuses to serve from this account")


def main():
    parser = argparse.ArgumentParser(description="Verify the owner distribution offline.")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--wheelhouse", type=Path, help="folder with the wheels that guide/requirements.txt lists")
    choice.add_argument("--assembled", type=Path, help="exercise this assembled folder instead of a synthetic build")
    parser.add_argument("--work", type=Path, help="existing parent folder for the disposable files")
    parser.add_argument("--without-jwt", action="store_true", help="run without PyJWT. The result says what was not tested")
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        return exercise(args.assembled.resolve(), args.child, args.without_jwt)
    lacking = [m for m in ("werkzeug", *(() if args.without_jwt else ("jwt",))) if not importlib.util.find_spec(m)]
    if lacking:
        parser.error("missing " + ", ".join(lacking) + ". Install the owner extra: python -m pip install -e \".[owner]\"")
    with tempfile.TemporaryDirectory(dir=args.work, ignore_cleanup_errors=True) as folder:
        work = Path(folder).resolve()
        out = args.assembled.resolve() if args.assembled else build_checks(work, args.wheelhouse.resolve())
        assemble.verify(out)
        passed("assembled files, page pins and both kit digests")
        (work/"run").mkdir()
        child = [sys.executable, "-B", str(Path(__file__).resolve()), "--assembled", str(out), "--child", str(work/"run")]
        code = subprocess.run(child + ["--without-jwt"]*args.without_jwt).returncode
        if code:
            raise SystemExit("FAILED")
        command(out, args.without_jwt)
        assemble.verify(out)
    print("DONE. Cloudflare Access, a real SpacetimeDB and a real participant computer are not part of this check.")


if __name__ == "__main__":
    main()
