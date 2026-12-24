"""Private macOS loopback origin. The local password app is never mounted."""

import argparse
import json
import logging
import os
import re
import stat
import sys
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

import jwt
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge
from werkzeug.wrappers import Request, Response

from .owner_store import (
    Identity,
    active_review,
    administer,
    initialize,
    now_ms,
    owner,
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
    """Set the one public name this process answers for from an explicit file."""
    global HOST, ORIGIN
    path = root / "site.json"
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("invalid site file")
    site = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    label = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (
        not isinstance(site, dict)
        or set(site) != {"host"}
        or not isinstance(site["host"], str)
        or len(site["host"]) > 253
        or not re.fullmatch(rf"(?:{label}\.)+{label}", site["host"])
    ):
        raise ValueError("invalid site")
    HOST, ORIGIN = site["host"], "https://" + site["host"]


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


def api(req, db, account, deadline, review):
    if (
        req.headers.get("Origin") != ORIGIN
        or req.mimetype != "application/json"
        or req.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
        or len(req.cookies.getlist(COOKIE)) > 1
    ):
        return reply(403, "refused")
    op = req.path.removeprefix("/owner/v1/")
    if op not in ("start", "session", "view", "logout", "respond"):
        return reply(404, "unavailable")
    try:
        data = json.loads(req.get_data().decode(), object_pairs_hook=unique)
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    except RequestEntityTooLarge:
        return reply(413, "too-large")
    except (BadRequest, ValueError, RecursionError):
        return reply(400, "invalid")
    if op == "respond":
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
    response = Response(json.dumps(body), status, mimetype="application/json")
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


def application(path, assets, *, keys=None):
    with transaction(path) as db:
        identity, account, _ = owner(db)

    @lru_cache(maxsize=2)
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
            candidate = active_review(db, account)
        # Only operator-pinned identities supply issuers. Never follow a claim URL.
        token = req.headers.get("Cf-Access-Jwt-Assertion", "")
        for review in [None, candidate] if candidate else [None]:
            target = review.identity if review else identity
            try:
                deadline = authenticate(target, keyset(target.issuer), token)
            except jwt.PyJWKClientConnectionError:
                return reply(503, "disconnected")
            except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
                continue
            if deadline is not None:
                break
        else:
            return reply(403, "refused")
        # Network I/O is complete. Disabling, deleting and serving serialize here.
        with transaction(path) as db:
            if review:
                if active_review(db, account) != review:
                    return reply(403, "refused")
                deadline = min(deadline, review.expires)
            if owner(db) != (identity, account, 1) or deadline <= now_ms():
                return reply(403, "refused")
            if req.method in ("GET", "HEAD") and req.path in files:
                content, mime = files[req.path]
                return Response(content, mimetype=mime)
            if req.method == "POST" and req.path.startswith("/owner/v1/"):
                return api(req, db, account, deadline, review)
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


def main():
    if sys.platform != "darwin" or os.geteuid() == 0:
        raise SystemExit("Requires an unprivileged macOS operator")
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
            "upgrade",
            "review-stage",
            "review-status",
            "review-enable",
            "review-suspend",
            "review-revoke",
        ),
    )
    args = parser.parse_args()
    root = args.state
    if not root.is_absolute() or root.resolve() != root:
        raise SystemExit("Use an absolute physical state directory")
    path = root / "owner.sqlite"
    if args.action == "serve":
        configure_site(root)
        # This directory only exists in the separately built operator zipapp.
        assets = files(__package__).joinpath("public")
        server(application(path, assets)).run()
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
    ):
        data = read_command(sys.stdin.buffer)
    if args.action == "init":
        initialize(path, Identity(**data))
        result = {"enabled": False}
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
