"""Private same-origin browser boundary for a configured local service."""

import json
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, request
from werkzeug.exceptions import HTTPException

from .personal import Personal

COOKIE = "__Host-personal"
FILES = {
    "index.html": "text/html",
    "app.js": "text/javascript",
    "style.css": "text/css",
}


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def application(service: Personal, origin: str, assets: Path):
    address = urlsplit(origin)
    if (
        address.scheme != "https"
        or not address.hostname
        or not address.hostname.endswith(".localhost")
        or not address.port
        or origin != f"https://{address.hostname}:{address.port}"
    ):
        raise ValueError("a private HTTPS loopback origin is required")
    files = {name: (assets / name).read_bytes() for name in FILES}
    app = Flask(__name__, static_folder=None)
    app.config.update(TRUSTED_HOSTS=[address.hostname])
    app.url_map.merge_slashes = False

    @app.before_request
    def guard():
        if not request.is_secure or request.headers.get("Host") != address.netloc:
            return jsonify(state="refused"), 403
        if request.query_string:
            return jsonify(state="invalid"), 400
        if request.method not in ("GET", "HEAD", "POST"):
            return jsonify(state="refused"), 403

    @app.after_request
    def protect(response):
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cross-Origin-Resource-Policy": "same-origin",
            }
        )
        return response

    @app.errorhandler(HTTPException)
    def http_error(exc):
        if exc.code == 413:
            return jsonify(state="too-large"), 413
        if exc.code == 400:
            return jsonify(state="invalid"), 400
        return jsonify(state="unavailable"), 404

    @app.errorhandler(sqlite3.Error)
    def unavailable(exc):
        return jsonify(state="disconnected"), 503

    @app.get("/")
    @app.get("/<name>")
    def static_file(name="index.html"):
        if name not in files:
            return jsonify(state="unavailable"), 404
        return Response(files[name], mimetype=FILES[name])

    @app.post("/personal/v1/<operation>")
    def api(operation):
        if (
            request.headers.get("Origin") != origin
            or request.mimetype != "application/json"
            or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
            or "Authorization" in request.headers
            or len(request.cookies.getlist(COOKIE)) > 1
        ):
            return jsonify(state="refused"), 403
        try:
            data = json.loads(request.get_data().decode(), object_pairs_hook=unique)
            # Reject unpaired Unicode surrogates before SQLite and password verification.
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, RecursionError):
            return jsonify(state="invalid"), 400
        status, body, changed = service.call(
            operation,
            data,
            request.cookies.get(COOKIE, ""),
            request.headers.get("X-Personal-Binding", ""),
        )
        response = jsonify(body)
        if changed is not None:
            response.set_cookie(
                COOKIE,
                changed,
                secure=True,
                httponly=True,
                samesite="Strict",
                path="/",
                max_age=None if changed else 0,
            )
        return response, status

    return app
