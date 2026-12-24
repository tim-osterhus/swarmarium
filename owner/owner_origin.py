"""Private loopback origin behind Cloudflare Access. The local password app is never mounted."""

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import sys
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

import jwt
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge
from werkzeug.wrappers import Request, Response

from .owner_store import (
    Identity,
    active_reviews,
    administer,
    initialize,
    now_ms,
    owner,
    private,
    session,
    transaction,
)

# Replaced once at start from the operator's site.json. This reserved name can never be served.
HOST = "owner.example.invalid"
ORIGIN = "https://" + HOST
COOKIE = "__Host-swarmarium-owner"
PORT = 8789
FILES = {
    "index.html": "text/html",
    "app.js": "text/javascript",
    "style.css": "text/css",
}


def configure_site(root):
    """The one public name this process answers for, and its loopback port."""
    global HOST, ORIGIN
    path = root / "site.json"
    private(path)
    site = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    label = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (not isinstance(site, dict) or set(site) - {"port"} != {"host"} or not isinstance(site["host"], str)
            or len(site["host"]) > 253 or not re.fullmatch(rf"(?:{label}\.)+{label}", site["host"])):
        raise ValueError("invalid site")
    port = site.get("port", PORT)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("invalid port")
    HOST, ORIGIN = site["host"], "https://" + site["host"]
    return port


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def authenticate(identity, keys, token):
    """No URL, identity or algorithm is selected by unverified input."""
    if (
        not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII)
        or len(token) > 16384
    ):
        return None
    header = jwt.get_unverified_header(token)
    kid = header.get("kid")
    if (
        # Access may omit the optional JOSE typ header (RFC 7519 section 5.1).
        set(header) not in ({"alg", "kid"}, {"alg", "kid", "typ"})
        or header.get("typ", "JWT") != "JWT"
        or header["alg"] != "RS256"
        or not isinstance(kid, str)
        or not re.fullmatch("[a-zA-Z0-9_-]{1,128}", kid)
    ):
        return None
    key = keys.get_signing_key(kid)
    if key.key_id != kid or key.algorithm_name != "RS256" or key.key_type != "RSA":
        return None
    claims = jwt.decode(
        token,
        key,
        algorithms=["RS256"],
        issuer=identity.issuer,
        audience=identity.audience,
        subject=identity.subject,
        options={
            "require": ["iss", "aud", "sub", "iat", "nbf", "exp", "email", "type"]
        },
    )
    if (
        claims["type"] != "app"
        or claims["email"] != identity.email
        or claims.get("service_token_status")
        or "service_token_id" in claims
        or "common_name" in claims
        or claims.get("email_verified", True) is not True
        or claims["aud"] not in (identity.audience, [identity.audience])
        or any(type(claims[k]) is not int for k in ("exp", "iat", "nbf"))
        or max(claims["iat"], claims["nbf"]) >= claims["exp"]
    ):
        return None
    return claims["exp"] * 1000


def reply(status, state):
    return Response(json.dumps(dict(state=state)), status, mimetype="application/json")


def orders_header(summary):
    """The orders an owner can choose, for one response header.

    Past 16 KB the titles are left out. That is not a limit on the header: every order stays listed, about 70 bytes each.
    """
    pack = lambda value: json.dumps(value, separators=(",", ":"), ensure_ascii=True)
    packed = pack(summary)
    if len(packed) <= 16384:
        return packed

    def plain(value):
        if isinstance(value, list):
            return [plain(x) for x in value]
        return {k: plain(v) for k, v in value.items() if k != "title"} if isinstance(value, dict) else value

    return pack(plain(summary))


def api(req, db, account, deadline, review, *, setup_only=False, devices=None, operator_read=None, operator_sessions=None):
    if (
        req.headers.get("Origin") != ORIGIN
        or req.mimetype != "application/json"
        or req.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
        or len(req.cookies.getlist(COOKIE)) > 1
    ):
        return reply(403, "refused")
    op = req.path.removeprefix("/owner/v1/")
    if op not in ("start", "session", "view", "logout", "respond", "operator"):
        return reply(404, "unavailable")
    try:
        data = json.loads(req.get_data().decode(), object_pairs_hook=unique)
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    except RequestEntityTooLarge:
        return reply(413, "too-large")
    except (BadRequest, ValueError, RecursionError):
        return reply(400, "invalid")
    # Scope is fixed at process start. Existing dashboard sessions cannot pick up a new scope.
    def scope_enabled():
        return (operator_read is not None and review is None and not setup_only
                and operator_sessions is not None and operator_sessions.get(
                    req.headers.get("X-Personal-Binding",""), 0) > now_ms())

    if op == "operator":
        if review is not None or setup_only:
            return reply(403, "refused")
        multi = getattr(operator_read,"discover",None) is not None
        fields = {"operation","options"}
        if multi: fields.update(("project_id","work_order_id","generation"))
        if not isinstance(data,dict) or set(data) != fields:
            return reply(400,"invalid")
        status, access, _ = session(db,account,op,{},req.cookies.get(COOKIE,""),
                                    req.headers.get("X-Personal-Binding",""),deadline,review)
        if status != 200:
            return reply(status,access["state"])
        if not scope_enabled():
            return reply(404,"unavailable")
        operation, opts = data["operation"], data["options"]
        keys = {"project_snapshot":(), "list_attention":(), "get_briefing":("since",),
                "list_activity":("since",), "get_attention":("reference",), "get_evidence":("reference",)}
        if (type(operation) is not str or operation not in keys or type(opts) is not dict
                or set(opts) - set(keys[operation]) or
                ("reference" in keys[operation] and type(opts.get("reference")) is not dict)):
            return reply(400, "invalid")
        try:
            if multi:
                selection={k:data[k] for k in ("project_id","work_order_id","generation")}
                result=operator_read(operation,opts,selection)
            else:
                result=operator_read(operation,opts)
        except PermissionError:
            return reply(404,"unavailable")
        if access["expires"] <= now_ms():
            return reply(403, "refused")
        if not isinstance(result, dict):
            return reply(404, "unavailable")
        return Response(json.dumps(result, allow_nan=False), 200, mimetype="application/json")
    if op == "respond":
        if setup_only:
            return reply(403, "refused")
        if not (
            isinstance(data, dict)
            and set(data) == {"locator", "version", "action", "text"}
            and isinstance(data["locator"], str)
            and re.fullmatch("[a-f0-9]{32}", data["locator"])
            and type(data["version"]) is int
            and data["version"] > 0
            and isinstance(data["action"], str)
            and isinstance(data["text"], str)
            # A BOM counts as whitespace to the browser's trim() as well.
            and data["text"].replace("\ufeff", "").strip()
        ):
            return reply(400, "invalid")
    elif data != {} and not (
        op == "view"
        and isinstance(data, dict)
        and set(data) == {"locator"}
        and isinstance(data["locator"], str)
        and re.fullmatch("[a-f0-9]{32}", data["locator"])
    ):
        return reply(400, "invalid")
    status, body, changed = session(
        db,
        account,
        op,
        data,
        req.cookies.get(COOKIE, ""),
        req.headers.get("X-Personal-Binding", ""),
        deadline,
        review,
    )
    if setup_only and op == "view" and status == 200:
        for row in body["assignments"]:
            row["actions"] = ["setup"]
            row["response"] = None
            if devices is not None:
                row["devices"] = devices
    response = Response(json.dumps(body), status, mimetype="application/json")
    if operator_sessions is not None and operator_read and review is None and not setup_only:
        if op == "start" and status == 200:
            for key, expiry in list(operator_sessions.items()):
                if expiry <= now_ms():
                    operator_sessions.pop(key, None)
            operator_sessions[body["binding"]] = body["expires"]
        elif op == "logout":
            operator_sessions.pop(req.headers.get("X-Personal-Binding",""), None)
        elif op == "view" and status == 200 and scope_enabled():
            # The ordinary dashboard stays usable during an authority outage.
            try:
                discover=getattr(operator_read,"discover",None)
                if discover:
                    summary=discover()
                    if summary and scope_enabled():
                        response.headers["X-Owner-Orders"]=orders_header(summary)
                        response.headers["X-Owner-Operator"]="1"
                    snapshot=None
                else:
                    snapshot = operator_read("project_snapshot", {})
            except Exception:
                snapshot = None
            if isinstance(snapshot,dict) and snapshot.get("cutoff") and scope_enabled():
                response.headers["X-Owner-Operator"] = "1"
    if changed is not None:
        response.set_cookie(
            COOKIE,
            changed,
            path="/",
            secure=True,
            httponly=True,
            samesite="Strict",
            max_age=None if changed else 0,
        )
    return response


NATIVE_TARGETS = ("macos", "windows")
QA_DOWNLOADS = {name: "/owner/v1/qa-kit-" + name for name in NATIVE_TARGETS}


def load_qa_kit(path, expected_sha256, *, limit=8_388_608):
    """Load immutable operator-pinned bytes once. No request selects a path."""
    data = path.read_bytes()
    if not 0 < len(data) <= limit or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("QA kit digest or size mismatch")
    return data


def qa_response(req, db, account, deadline, review, kits):
    if review is None or not kits:
        return reply(404, "unavailable")
    if (len(req.cookies.getlist(COOKIE)) != 1
            or req.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
            or req.headers.get("Origin", ORIGIN) != ORIGIN):
        return reply(403, "refused")
    status, info, _ = session(
        db, account, "session", {}, req.cookies[COOKIE], "", deadline, review
    )
    if status != 200:
        return reply(status, info["state"])
    data = kits.get(review.item)
    if not data or info["expires"] <= now_ms():
        return reply(404, "unavailable")
    # Native and legacy packages use the same live reviewer and assignment checks.
    native = isinstance(data, dict)
    packages = data if native else {"qa": data}
    if req.method == "GET":
        for target, payload in packages.items():
            if req.path == QA_DOWNLOADS.get(target, "/owner/v1/qa-kit"):
                return Response(payload, mimetype="application/zip", headers={
                    "Content-Disposition": f'attachment; filename="swarmarium-{target}.zip"'
                })
    if req.path != "/owner/v1/qa-setup" or req.method != "POST":
        return reply(404, "unavailable")
    binding = req.headers.get("X-Personal-Binding", "")
    if (req.headers.get("Origin") != ORIGIN or req.mimetype != "application/json"
            or not 0 < (req.content_length or 0) <= 64
            or req.get_data().strip() != b"{}" or not binding.isascii()
            or not hmac.compare_digest(info["binding"], binding)):
        return reply(403, "refused")
    descriptors = {
        target: dict(filename=f"swarmarium-{target}.zip", bytes=len(payload),
                     sha256=hashlib.sha256(payload).hexdigest(),
                     download=QA_DOWNLOADS.get(target, "/owner/v1/qa-kit"))
        for target, payload in packages.items()
    }
    return Response(json.dumps(descriptors if native else descriptors["qa"]),
                    mimetype="application/json")


def staged_kit(root):
    """Only the local operator can opt a specific review into a pinned download."""
    manifest = root / "qa.json"
    if not manifest.exists():
        return {}
    private(root, directory=True)
    private(manifest)
    if manifest.stat().st_size > 1024:
        raise ValueError("invalid QA manifest")
    spec = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(spec, dict) or set(spec) - {"project"} != {"item", "review", "sha256"}:
        raise ValueError("invalid QA fields")
    if not all(re.fullmatch("[0-9a-f]{32}", spec[key]) for key in ("item", "review")):
        raise ValueError("invalid QA binding")
    pins = spec["sha256"]
    if isinstance(pins, dict):
        if set(pins) != set(NATIVE_TARGETS):
            raise ValueError("Both native installers are required")
        data = {}
        for target in NATIVE_TARGETS:
            package = root / f"swarmarium-{target}.zip"
            private(package)
            data[target] = load_qa_kit(package, pins[target], limit=24 * 1024 * 1024)
    else:
        package = root / "swarmarium-qa.zip"
        private(package)
        data = load_qa_kit(package, pins)
    result = {"qa_kits": {spec["item"]: data}, "qa_review": spec["review"]}
    if "project" in spec:
        if not isinstance(data, dict) or not re.fullmatch("[a-z][a-z0-9-]{0,62}", spec["project"]):
            raise ValueError("invalid registration project")
        from .devices import Devices
        result["devices"] = Devices(root, spec["project"], spec["item"], data)
    return result


def application(path, assets, *, keys=None, qa_kits=None, qa_review=None, devices=None, operator_read=None):
    with transaction(path) as db:
        identity, account, _ = owner(db)

    @lru_cache(maxsize=None)  # One entry per operator-pinned issuer.
    def keyset(issuer):
        return (
            keys
            if keys is not None
            else jwt.PyJWKClient(
                issuer + "/cdn-cgi/access/certs", timeout=4, lifespan=300
            )
        )

    files = {
        "/" if name == "index.html" else "/" + name: (
            (assets / name).read_bytes(),
            mime,
        )
        for name, mime in FILES.items()
    }

    operator_sessions = {}

    def dispatch(req):
        if (
            req.environ.get("HTTP_HOST") != HOST
            or req.remote_addr != "127.0.0.1"
            or req.query_string
            or "Authorization" in req.headers
        ):
            return reply(403, "refused")
        with transaction(path) as db:
            if owner(db) != (identity, account, 1):
                return reply(403, "refused")
            candidates = active_reviews(db, account)
        # Only operator-pinned identities supply issuers. Never follow a claim URL.
        token = req.headers.get("Cf-Access-Jwt-Assertion", "")
        disconnected = False
        for review in [None, *candidates]:
            target = review.identity if review else identity
            try:
                deadline = authenticate(target, keyset(target.issuer), token)
            except jwt.PyJWKClientConnectionError:
                # One issuer's outage must not lock out people who use another.
                disconnected = True
                continue
            except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
                continue
            if deadline is not None:
                break
        else:
            return reply(503, "disconnected") if disconnected else reply(403, "refused")
        # Network I/O is complete. Disabling, deleting and serving serialize here.
        with transaction(path) as db:
            if review:
                if review not in active_reviews(db, account):
                    return reply(403, "refused")
                deadline = min(deadline, review.expires)
            if owner(db) != (identity, account, 1) or deadline <= now_ms():
                return reply(403, "refused")
            if req.path in ("/owner/v1/contributor","/owner/v1/contributor/setup"):
                if not review or not qa_review or qa_review!=review.locator:
                    return reply(403,"refused")
                from .relay import relay
                from .enroll import exchange
                folder=path.parent/"participant-window"
                handoff=folder/"plan.json"
                if not handoff.is_file() or (folder/"stop").exists():
                    return reply(403,"refused")
                private(handoff)
                plan=json.loads(handoff.read_text(),object_pairs_hook=unique)
                if req.path.endswith("/setup"):
                    return exchange(req,review,deadline,plan,folder,
                                    devices and (lambda device,key=None:devices.registered(review,device,key)))
                return relay(req,review,deadline,plan)
            if req.path.startswith("/owner/v1/contributor/"):
                if devices is None:
                    return reply(404, "unavailable")
                if not review or qa_review != review.locator:
                    return reply(403, "refused")
                return devices.respond(req, db, review)
            if req.path in ("/owner/v1/qa-setup", "/owner/v1/qa-kit", *QA_DOWNLOADS.values()):
                if qa_review is not None and (not review or review.locator != qa_review):
                    return reply(404, "unavailable")
                return qa_response(req, db, account, deadline, review, qa_kits)
            if req.method in ("GET", "HEAD") and req.path in files:
                content, mime = files[req.path]
                return Response(content, mimetype=mime)
            if req.method == "POST" and req.path.startswith("/owner/v1/"):
                # The two native downloads are a setup-only assignment, with no reply required.
                setup_only = bool(review and qa_kits and isinstance(qa_kits.get(review.item), dict) and
                                  (qa_review is None or qa_review == review.locator))
                shown = devices.shown(review) if devices and setup_only and req.path == "/owner/v1/view" else None
                return api(req, db, account, deadline, review, setup_only=setup_only, devices=shown,
                           operator_read=operator_read, operator_sessions=operator_sessions)
            return reply(404, "unavailable")

    @Request.application
    def handle(req):
        try:
            response = dispatch(req)
        except Exception:
            # Never serve stale data or include a request, path or exception in diagnostics.
            response = reply(503, "disconnected")
        response.headers.update(
            {
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
            }
        )
        return response

    return handle


def server(app, port=PORT):
    from waitress import create_server

    return create_server(
        app,
        host="127.0.0.1",
        port=port,
        threads=4,
        max_request_header_size=32768,
        expose_tracebacks=False,
        clear_untrusted_proxy_headers=True,
        channel_timeout=30,
        ident="",
    )


def read_command(stream):
    data = json.loads(stream.read().decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    return data


def operator_binding(root):
    """A new binding needs a new process and workspace session."""
    path = root / "operator.json"
    try:
        private(path)
        pinned = path.read_bytes()
        scope = json.loads(pinned, object_pairs_hook=unique)
        if (type(scope) is dict and set(scope) in ({"project","creator_orders"},{"projects","creator_orders"})
                and scope["creator_orders"] is True):
            several="projects" in scope
            projects=scope["projects"] if several else [scope["project"]]
            if (type(projects) is not list or not projects or len(set(projects))!=len(projects)
                    or not all(re.fullmatch("[a-z][a-z0-9-]{0,62}",p) for p in projects)):
                return None
            from . import queues
            def call(project,operation,args,selection):
                try:
                    private(path)
                    if path.read_bytes()!=pinned or project not in projects: raise PermissionError
                    return queues.call(project,operation,args,dashboard=selection)
                except Exception: raise PermissionError from None
            def selected(operation,options,selection):
                return call(selection["project_id"],operation,dict(options,work_order_id=selection["work_order_id"]),selection)
            def discover():
                if not several: return call(projects[0],"me",{}, {})
                found=[]
                for project in projects:
                    try: found.append(call(project,"me",{}, {}))
                    except PermissionError: pass  # One unreadable project never hides the others.
                return found
            selected.discover=discover
            return selected
        if type(scope) is not dict or set(scope) != {"project", "work_order_id"}:
            return None
        project, order = scope["project"], scope["work_order_id"]
        if not (re.fullmatch("[a-z][a-z0-9-]{0,62}", project) and re.fullmatch("wo-[a-f0-9]{32}", order)):
            return None
        from . import queues
    except (OSError, ValueError, TypeError, ImportError):
        return None

    def read(operation, options):
        try:
            private(path)
            if path.read_bytes() != pinned:
                raise PermissionError
            return queues.call(project, operation, dict(work_order_id=order, **options))
        except Exception:
            raise PermissionError from None
    return read


def main():
    if os.name != "posix" or os.geteuid() == 0:
        raise SystemExit("Requires an unprivileged operator account on macOS or Linux")
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument(
        "action",
        choices=(
            "init",
            "enable",
            "disable",
            "status",
            "add",
            "remove",
            "serve",
            "review-stage",
            "review-status",
            "review-enable",
            "review-suspend",
            "review-revoke",
            "devices",
            "device-revoke",
        ),
    )
    args = parser.parse_args()
    root = args.state
    if not root.is_absolute() or root.resolve() != root:
        raise SystemExit("Use an absolute physical state directory")
    path = root / "storage.json"
    if not os.path.lexists(path):
        path = root / "spacetime.json"
    if args.action == "serve":
        port = configure_site(root)
        assets = files(__package__).joinpath("public")
        server(application(path, assets, operator_read=operator_binding(root), **staged_kit(root)), port).run()
        return
    data = {}
    if args.action in (
        "init",
        "add",
        "remove",
        "review-stage",
        "review-enable",
        "review-suspend",
        "review-revoke",
        "device-revoke",
    ):
        data = read_command(sys.stdin.buffer)
    if args.action == "init":
        initialize(path, Identity(**data))
        result = {"enabled": False}
    elif args.action == "devices":
        from .devices import inventory
        with transaction(path) as db:
            _, account, enabled = owner(db)
            result = {"devices": inventory(root, {r.locator for r in active_reviews(db, account)} if enabled else ())}
    elif args.action == "device-revoke":
        from .devices import revoke
        result = revoke(root, **data)
    else:
        result = administer(path, args.action, data)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit(
            "Owner operation failed. Check installation, binding, state and permissions."
        ) from None
