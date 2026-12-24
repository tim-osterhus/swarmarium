"""Assemble one inactive owner distribution from this source and finished participant kits, offline.

    python checks/assemble.py --site SITE.json --kits dist --out NEW-FOLDER
    python checks/assemble.py --verify FOLDER

It never installs, starts, publishes or configures anything. The output has no policy, credential or state.
The kits and web.zip must be exactly what this source builds for SITE.json, so an old dashboard or kit is refused.
See docs/dashboard-build.md.
"""
import argparse
from hashlib import sha256
import importlib.util
import io
import json
from pathlib import Path, PurePosixPath
import re
import sys
from zipfile import BadZipFile, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
KITS = ("manifest.json", "swarmarium-macos.zip", "swarmarium-windows.zip", "web.zip")
PAGES = ("app.js", "index.html", "style.css")
# Only code directly in these folders is taken. State, keys and other files beside it never are.
CODE = ("swarmarium", "owned", "owned/activation", "operator")
OWNER = ("__init__", "creator_adapter", "devices", "enroll", "locks", "owner_origin", "owner_store", "queues", "relay")
EXTRA = ("LICENSE", "THIRD_PARTY.md", "contribute.py", "provision.py", "guide/connect.py", "guide/operator_window.py",
         "guide/participant_link.py", "guide/register.py", "guide/registration.py", "guide/witness.py")
MODULE = ("package.json", "package-lock.json", "tsconfig.json", "src/crypto.ts", "src/gateway.ts", "src/index.ts",
          "src/schema.ts", "src/validators.ts")
START = b'import runpy\nrunpy.run_module("owner.owner_origin", run_name="__main__")\n'


def digest(data):
    return sha256(data).hexdigest()


def stop(why):
    raise SystemExit(why)


def read(path):
    """A regular file, never a link that could lead outside this source."""
    if path.is_symlink() or not path.is_file():
        stop(f"Missing or not a regular file: {path}")
    return path.read_bytes()


def text(path):
    """The same bytes on every system, whatever line endings this checkout has."""
    return read(path).replace(b"\r\n", b"\n")


def packed(files):
    """Stored, sorted and undated, so the same files always give the same bytes."""
    out = io.BytesIO()
    with ZipFile(out, "w") as z:
        for name, data in sorted(files.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100600 << 16
            z.writestr(entry, data)
    return out.getvalue()


def unpacked(data, name):
    try:
        with ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            if len(names) != len(set(names)):
                stop("Repeated file name in " + name)
            return {n: z.read(n) for n in names}
    except BadZipFile:
        stop("Not a ZIP file: " + name)


def builder(source):
    """This source's own kit builder decides what current kits and web files are."""
    spec = importlib.util.spec_from_file_location("swarmarium_kit_build", source/"guide/build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def same(expected, actual, what):
    if set(expected) != set(actual) or any(expected[n] != actual[n] for n in expected):
        changed = sorted(n for n in set(expected) | set(actual) if expected.get(n) != actual.get(n))
        stop(f"Stale {what}. It differs from this source in: {', '.join(changed[:8])}. Run guide/build.py again.")


def current_kits(source, kits, site_file, synthetic):
    """The four files of one kit build, proven current for this source and site."""
    build = builder(source)
    site = build.address(site_file)
    if build.reserved(site) and not synthetic:
        stop("The site is an example address. Name your own workspace, or add --synthetic for a test build.")
    files = {name: read(kits/name) for name in KITS}
    listed = set(re.findall("sha256:([0-9a-f]{64})", text(source/"guide/requirements.txt").decode()))
    code, manifest, used = build.runtime(), {}, set()
    for target in build.TARGETS:
        name = f"swarmarium-{target}.zip"
        actual = unpacked(files[name], name)
        wheels = {n: data for n, data in actual.items() if n.startswith("wheels/")}
        if not wheels or any(digest(data) not in listed for data in wheels.values()):
            stop(f"{name} has a wheel that guide/requirements.txt does not list, or none")
        used |= {digest(data) for data in wheels.values()}
        expected = build.kit(target, {"LICENSE": text(source/"LICENSE"), **wheels, **code}, site)
        same(expected, actual, name)
        packed_again = io.BytesIO()
        build.archive(packed_again, expected)
        if packed_again.getvalue() != files[name]:
            stop(f"{name} was not written by this guide/build.py. Run it again.")
        manifest[target] = dict(filename=name, bytes=len(files[name]), sha256=digest(files[name]),
                                download="/owner/v1/qa-kit-" + target)
    if used != listed:
        stop("The kits lack wheels that guide/requirements.txt lists")
    if json.loads(files["manifest.json"]) != manifest:
        stop("manifest.json does not describe these two kits. Run guide/build.py again.")
    # The final page pins the digest and size of both kits. The page in owner/public has none.
    pages = build.web(manifest)
    same(pages, unpacked(files["web.zip"], "web.zip"), "dashboard web.zip")
    if b"mountOperator" not in pages["app.js"]:
        stop("owner/public/app.js has no operator views")
    return site, files, pages


def collect(source):
    files = {}
    for folder in CODE:
        found = sorted((source/folder).glob("*.py"))
        if not found:
            stop("Missing source folder: " + folder)
        files.update((f"{folder}/{p.name}", text(p)) for p in found)
    files.update((name, text(source/name)) for name in EXTRA)
    files.update((f"spacetime/module/{name}", text(source/"spacetime/module"/name)) for name in MODULE)
    index, schema = files["spacetime/module/src/index.ts"], files["spacetime/module/src/schema.ts"]
    if b"export const dashboard = spacetimedb.procedure(" not in index or b"dashboardRevision" not in schema:
        stop("spacetime/module has no dashboard procedure. The owner dashboard cannot store anything without it.")
    return files


def origin(files, source, pages):
    """The owner package, its final pages and the exact runtime it was checked with."""
    app = {"__main__.py": START}
    app.update((name, data) for name, data in files.items() if re.fullmatch(r"swarmarium/\w+\.py", name))
    app.update((f"owner/{name}.py", text(source/f"owner/{name}.py")) for name in OWNER)
    app.update((f"owner/public/{name}", pages[name]) for name in PAGES)
    extra = {p.stem for p in (source/"owner").glob("*.py")} - set(OWNER)
    if extra:
        stop("owner/ has modules this script does not know: " + ", ".join(sorted(extra)))
    for name, data in {**files, **app}.items():
        if name.endswith(".py"):
            compile(data, name, "exec")
    return packed(app)


def assemble(source, kits, site_file, out, synthetic=False):
    """Everything is checked in memory first. `out` must be new, so no earlier build can mix in."""
    if out.exists() or out.is_symlink():
        stop("The output folder already exists. Choose a new one.")
    site, dist, pages = current_kits(source, kits, site_file, synthetic)
    files = collect(source)
    files["origin.pyz"] = origin(files, source, pages)
    files.update((f"dist/{name}", data) for name, data in dist.items())
    record = dict(format=1, site=site, synthetic=bool(synthetic),
                  origin=digest(files["origin.pyz"]), web=digest(dist["web.zip"]),
                  kits={t: digest(dist[f"swarmarium-{t}.zip"]) for t in ("macos", "windows")},
                  files={name: digest(data) for name, data in sorted(files.items())})
    files["build.json"] = (json.dumps(record, indent=2) + "\n").encode()
    out.mkdir(mode=0o700, parents=True)
    for name, data in files.items():
        path = out/name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)
        path.chmod(0o600)
    verify(out)
    return record


def verify(out):
    """Every byte against build.json, and the page inside the origin against both kits. Detects damage, not forgery:
    keep the digest of build.json somewhere else if you need that."""
    record = json.loads(read(out/"build.json"))
    if record.get("format") != 1:
        stop("Unknown build.json format")
    links = [p for p in out.rglob("*") if p.is_symlink()]
    actual = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()} - {"build.json"}
    if links or actual != set(record["files"]):
        stop(f"Unexpected or missing files: {sorted(actual ^ set(record['files']))[:8]}")
    for name, pin in record["files"].items():
        if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts or digest(read(out/name)) != pin:
            stop("Changed file: " + name)
    app = unpacked(read(out/"origin.pyz"), "origin.pyz")
    web = unpacked(read(out/"dist/web.zip"), "web.zip")
    if {n: app.get("owner/public/" + n) for n in PAGES} != web:
        stop("Stale dashboard inside origin.pyz")
    for name, data in app.items():
        if name.startswith("swarmarium/") and data != read(out/name):
            stop("origin.pyz has another runtime: " + name)
    manifest, page = json.loads(read(out/"dist/manifest.json")), web["app.js"].decode()
    for target in ("macos", "windows"):
        kit = read(out/f"dist/swarmarium-{target}.zip")
        pin = digest(kit)
        if (manifest[target]["sha256"], manifest[target]["bytes"], record["kits"][target]) != (pin, len(kit), pin):
            stop("The manifest does not match kit " + target)
        if (f"body.{target}.sha256 !== '{pin}'" not in page or f"body.{target}.bytes !== {len(kit)}" not in page):
            stop("The dashboard does not pin kit " + target)
        if json.loads(unpacked(kit, target)["site.json"]) != {"site": record["site"]}:
            stop("Another site is in kit " + target)
    if record["origin"] != digest(read(out/"origin.pyz")) or record["web"] != digest(read(out/"dist/web.zip")):
        stop("build.json disagrees with itself")
    return record


def main():
    parser = argparse.ArgumentParser(description="Assemble or verify an inactive owner distribution, offline.")
    parser.add_argument("--verify", type=Path, metavar="FOLDER", help="only check an assembled folder")
    parser.add_argument("--site", type=Path, help="the same site file that guide/build.py used")
    parser.add_argument("--kits", type=Path, help="output folder of guide/build.py")
    parser.add_argument("--out", type=Path, help="new folder, outside the source")
    parser.add_argument("--source", type=Path, default=ROOT, help="source root. The default is this checkout")
    parser.add_argument("--synthetic", action="store_true", help="allow a reserved example address, for tests only")
    args = parser.parse_args()
    if args.verify:
        if args.site or args.kits or args.out:
            parser.error("--verify takes no other folder")
        record = verify(args.verify.resolve())
    else:
        if not (args.site and args.kits and args.out):
            parser.error("name --site, --kits and --out")
        record = assemble(args.source.resolve(), args.kits.resolve(), args.site, args.out.resolve(), args.synthetic)
    print(json.dumps({k: record[k] for k in ("site", "synthetic", "origin", "web", "kits")}, indent=2))


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    main()
