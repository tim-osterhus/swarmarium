"""Build both participant kits and the web bundle offline.

    python guide/build.py --site SITE.json --wheelhouse FOLDER [--out FOLDER]

SITE.json names your own workspace, as in site.example.json. The wheelhouse holds the wheels of requirements.txt, which
are matched by hash. docs/guided-setup.md says how to get them. This script never downloads anything.
The runtime is only what the participant commands import. The same input gives the same bytes on every system.
"""
import argparse
import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from zipfile import ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent
WORK = HERE.parent
TARGETS = {"macos": ("darwin", "Start.command"), "windows": ("win32", "Start.cmd")}
TAGS = {"macos": "-macosx_11_0_arm64.whl", "windows": "-win_amd64.whl"}
LINKED = {"connect", "participant_link", "registration"}  # Kept in guide/, installed with the runtime.
# setup.py loads these two directly, and contributors with a private SSH route use the tunnel.
ENTRY = ("connect", "enrollment_cli", "peer_tunnel")


def digest(data):
    return sha256(data).hexdigest()


def archive(path, files):
    # Stored, not compressed, so no zlib version changes the bytes.
    with ZipFile(path, "w") as z:
        for name, data in sorted(files.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = (0o100700 if name == "Start.command" else 0o100600) << 16
            z.writestr(entry, data)


def source(path):
    """Text as it is in Git, whatever line endings this checkout has."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def address(path):
    """The workspace that the kits sign in to. The path is fixed, because the owner service answers only there."""
    config = json.loads(Path(path).read_bytes())
    label = "[a-z0-9]([a-z0-9-]*[a-z0-9])?"
    if (not isinstance(config, dict) or set(config) != {"site"} or not isinstance(config["site"], str)
            or not re.fullmatch(rf"https://({label}\.)+{label}/owner/v1/contributor", config["site"])):
        raise SystemExit("The site file must be exactly {\"site\": \"https://YOUR-HOST/owner/v1/contributor\"}")
    return config["site"]


def reserved(site):
    """Names that never belong to a real workspace."""
    host = site.split("/")[2]
    return bool(re.search(r"(^|\.)(example\.(com|net|org)|example|invalid|test|localhost)$", host))


def bundled(wheelhouse):
    """The listed wheels and the license for each target. Other files in the wheelhouse are never used."""
    listed = set(re.findall("sha256:([0-9a-f]{64})", source(HERE/"requirements.txt").decode()))
    wheels = {}
    for path in sorted(Path(wheelhouse).glob("*.whl")):
        data = path.read_bytes()
        if digest(data) in listed:
            if digest(data) in wheels:
                raise SystemExit("The wheelhouse has the same wheel twice: " + path.name)
            wheels[digest(data)] = path.name, data
    if listed != set(wheels):
        raise SystemExit(f"The wheelhouse lacks wheels that requirements.txt lists. Missing: {sorted(listed - set(wheels))}")
    found = {}
    for target, tag in TAGS.items():
        found[target] = {"LICENSE": source(WORK/"LICENSE")}
        found[target].update((f"wheels/{name}", data) for name, data in wheels.values() if name.endswith((tag, "-none-any.whl")))
    if {name for files in found.values() for name in files} != {"LICENSE", *(f"wheels/{name}" for name, _ in wheels.values())}:
        raise SystemExit("A listed wheel fits neither target. Keep the file names from the download.")
    return found


def imports(code):
    """Package modules named by any import, including those inside functions."""
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 1:
                yield from [module.split(".")[0]] if module else [a.name for a in node.names]
            elif module == "swarmarium":
                yield from (a.name for a in node.names)
            elif module.startswith("swarmarium."):
                yield module.split(".")[1]
        elif isinstance(node, ast.Import):
            yield from (a.name.split(".")[1] for a in node.names if a.name.startswith("swarmarium."))


def runtime():
    files = {name: source(WORK/name) for name in ("provision.py", "contribute.py")}
    files["register.py"] = source(HERE/"register.py")
    todo = ["__init__", *ENTRY, *(m for data in files.values() for m in imports(data))]
    while todo:
        module = todo.pop()
        name = f"swarmarium/{module}.py"
        path = HERE/f"{module}.py" if module in LINKED else WORK/name
        if name not in files and path.is_file():
            files[name] = source(path)
            todo += imports(files[name])
    for name, data in files.items():
        compile(data, name, "exec")
    return files


def kit(target, files, site):
    platform, starter = TARGETS[target]
    files["site.json"] = (json.dumps(dict(site=site)) + "\n").encode()
    for name in ("GUIDE.md", "requirements.txt"):
        files[name] = source(HERE/name)
    launcher = (HERE/starter).read_text("utf8")
    files[starter] = (launcher.replace("\n", "\r\n") if target == "windows" else launcher).encode()
    pins = {name: digest(data) for name, data in sorted(files.items())}
    head, mark, tail = (HERE/"setup.py").read_text("utf8").partition("\nPACKAGE = None")
    if not mark:
        raise SystemExit("setup.py has no PACKAGE line")
    files["setup.py"] = f"{head}\nPACKAGE = {platform!r}, {pins!r}{tail}".encode()
    compile(files["setup.py"], "setup.py", "exec")
    return files


def web(manifest):
    """The owner's current web files, with this guide's panel and these kits' digests."""
    files = {name: source(WORK/"owner/public"/name) for name in ("app.js", "index.html", "style.css")}
    app, panel = files["app.js"].decode(), (HERE/"contributor.js").read_text("utf8")
    changes = [(r"function nativePreparation\(.*?(?=\nfunction readTarget\()", panel)]
    for target, info in manifest.items():
        changes.append((rf"body\.{target}\.sha256 !== '[0-9a-f]{{64}}'", f"body.{target}.sha256 !== '{info['sha256']}'"))
        changes.append((rf"body\.{target}\.bytes !== [0-9]+", f"body.{target}.bytes !== {info['bytes']}"))
    for pattern, new in changes:
        app, count = re.subn(pattern, lambda _: new, app, flags=re.S)
        if count != 1:
            raise SystemExit("The web app no longer has one place for: " + pattern)
    files["app.js"] = app.encode()
    return files


def build(out, site=None, wheelhouse=None):
    """`site` and `wheelhouse` are paths. Tests may name them in the environment instead. Neither has a default."""
    site, wheelhouse = site or os.environ.get("SWARMARIUM_KIT_SITE"), wheelhouse or os.environ.get("SWARMARIUM_KIT_WHEELHOUSE")
    if not site or not wheelhouse:
        raise SystemExit("Name your site file and your wheelhouse. See docs/guided-setup.md.")
    site = address(site)
    out.mkdir(parents=True, exist_ok=True)
    code, wheels, manifest = runtime(), bundled(wheelhouse), {}
    for target in TARGETS:
        path = out/f"swarmarium-{target}.zip"
        archive(path, kit(target, {**wheels[target], **code}, site))
        manifest[target] = dict(filename=path.name, bytes=path.stat().st_size, sha256=digest(path.read_bytes()),
                                download="/owner/v1/qa-kit-" + target)
    archive(out/"web.zip", web(manifest))
    (out/"manifest.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode())
    return manifest


def main():
    parser = argparse.ArgumentParser(description="Build the macOS and Windows participant kits offline.")
    parser.add_argument("--site", type=Path, required=True, help="JSON file with your workspace address. See guide/site.example.json.")
    parser.add_argument("--wheelhouse", type=Path, required=True, help="Folder with the wheels that guide/requirements.txt lists.")
    parser.add_argument("--out", type=Path, default=WORK/"dist", help="Output folder. The default is dist, which Git ignores.")
    parser.add_argument("--synthetic", action="store_true", help="Allow a reserved example address, for tests only.")
    args = parser.parse_args()
    if reserved(address(args.site)) and not args.synthetic:
        parser.error("this is an example address. Name your own workspace, or add --synthetic for a test build")
    print(json.dumps(build(args.out.resolve(), args.site, args.wheelhouse), indent=2))


if __name__ == "__main__":
    main()
