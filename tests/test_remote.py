"""The participant's way through Access: a made-up cloudflared and a gateway on this machine."""

import base64
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from swarm import project_port, remote
from swarm.hub import Hub
from swarm.loopback import AnswerLost, NotDelivered
from swarm.project_port import NotThisProject, ProjectClient, serve_project
from swarm.protocol import (
    Denied, Invalid, NotFound, OrderSpec, Policy, Terms, new_token, sha256_hex,
)

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://project.example"
OFFER = {"project": "demo", "principal": "ben", "actor": "ben.worker", "share_id": "shared-1",
         "capabilities": ["project.read", "project.write"]}
LARGE = bytes(range(256)) * 1024  # does not fit in the JSON


def jwt(seconds=3600.0, **claims):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part({'exp': time.time() + seconds, **claims})}.c2ln"


class Cloudflared:
    """An executable of that name. It logs its arguments, keeps a token in a file, and gets a
    new one there at `login` if `self.next` was written."""

    def __init__(self, folder: Path):
        folder.mkdir()
        self.folder, self.log = folder, folder / "log"
        self.kept, self.next = folder / "kept", folder / "next"
        script = folder / "fake.py"
        script.write_text(
            "import os, sys\n"
            "here = os.path.dirname(os.path.abspath(__file__))\n"
            "kept, new, log = (os.path.join(here, n) for n in ('kept', 'next', 'log'))\n"
            "with open(log, 'a') as handle: handle.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[2] == 'login':\n"
            "    print('SECRET-OUTPUT'); print('SECRET-OUTPUT', file=sys.stderr)\n"
            "    if os.path.exists(new): os.replace(new, kept)\n"
            "    sys.exit(0 if os.path.exists(kept) else 1)\n"
            "if not os.path.exists(kept): sys.exit(1)\n"
            "print(open(kept).read())\n", "utf-8")
        if os.name == "nt":
            (folder / "cloudflared.cmd").write_text(
                f'@"{sys.executable}" -I "{script}" %*\r\n', "utf-8")
        else:
            program = folder / "cloudflared"
            program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{script}" "$@"\n', "utf-8")
            program.chmod(0o700)

    def commands(self):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [line.split()[1] for line in lines]


class Gateway(ThreadingHTTPServer):
    """What the owner's side does with a request, and what Access does before it."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Gateway)
        self.accepted = None  # the Access token it lets in, or any
        self.hub_port = 0
        self.seen = []  # path, headers and body of each request
        self.reply = None  # (status, headers, body) in place of the real answer
        self.offer = OFFER
        self.chunked = False


class _Gateway(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        server = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        server.seen.append((self.path, dict(self.headers.items()), body))
        credential = self.headers["Cf-Access-Token"]
        if server.reply is not None:
            return self.answer(*server.reply)
        if server.accepted not in (None, credential):
            return self.answer(302, {"Location": "/login"}, b"")
        line, _, rest = body.partition(b"\n")
        header = json.loads(line)
        if header["action"] != "call":
            return self.answer(200, {}, json.dumps(server.offer).encode())
        hub = HTTPConnection("127.0.0.1", server.hub_port, timeout=10)
        hub.request("POST", f"/{header['project']}/{header['method']}", rest, {
            "Authorization": f"Bearer {header['token']}", "Control-Length": str(header["control"])})
        found = hub.getresponse()
        raw = found.read()
        control = int(found.headers.get("Control-Length", len(raw)))
        hub.close()
        self.answer(200, {}, json.dumps(
            {"status": found.status, "control": control}).encode() + b"\n" + raw)

    def answer(self, status, headers, body):
        self.close_connection = True
        if status is None:
            return
        self.send_response(status)
        length = ({"Transfer-Encoding": "chunked"} if self.server.chunked
                  else {"Content-Length": str(len(body))})
        for name, value in {"Content-Type": "application/octet-stream", **length,
                            **headers}.items():
            if value is not None:
                self.send_header(name, value)
        self.end_headers()
        if self.server.chunked:
            body = b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
        self.wfile.write(body)

    def do_GET(self):
        self.server.seen.append((self.path, dict(self.headers.items()), b""))
        if self.server.reply is not None:
            return self.answer(*self.server.reply)
        self.answer(200, {"Content-Type": "application/zip"}, self.path.encode() + LARGE)

    def log_message(self, *args):
        pass


class RemoteCase(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cloudflared = Cloudflared(self.folder / "bin")
        self.enterContext(mock.patch.dict(os.environ, {"PATH": str(self.cloudflared.folder)}))
        remote._session.cache_clear()
        self.addCleanup(remote._session.cache_clear)
        self.gateway = Gateway()
        thread = threading.Thread(
            target=self.gateway.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(self.gateway.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.gateway.shutdown)
        self.enterContext(mock.patch.object(
            remote, "_connection", lambda origin, timeout: HTTPConnection(
                "127.0.0.1", self.gateway.server_address[1], timeout=timeout)))
        self.signed = jwt()
        self.cloudflared.kept.write_text(self.signed)
        self.endpoint = self.folder / "remote.json"
        remote.write_endpoint(self.endpoint, ORIGIN, OFFER)

    def client(self, token=None, project="demo", endpoint=None, **options):
        return ProjectClient(endpoint or self.endpoint, token or new_token(), project=project,
                             **options)

    def raises(self, error, code, call, *args):
        with self.assertRaises(error) as caught:
            call(*args)
        self.assertIs(type(caught.exception), error)
        self.assertEqual(caught.exception.code, code)

    def headers(self):
        return [json.loads(body.partition(b"\n")[0]) for _, _, body in self.gateway.seen]


class Joining(RemoteCase):
    def test_no_invitation_requires_owner_action(self):
        self.gateway.reply = 409, {"Content-Type": "application/json"}, b'{"state":"no-invitation"}'
        with self.assertRaisesRegex(Denied, "project owner") as error:
            remote.fetch_offer(ORIGIN)
        self.assertEqual(error.exception.code, "no_invitation")
        # A conflict on a different operation is never evidence of non-delivery.
        self.raises(AnswerLost, "bad_answer", self.client().me)

    def test_offer(self):
        self.assertEqual(remote.fetch_offer(ORIGIN), OFFER)
        token = new_token()
        remote.fetch_offer(ORIGIN, token)
        self.assertEqual(self.headers(), [
            {"action": "offer"}, {"action": "offer", "worker": sha256_hex(token.encode())}])
        path, headers, body = self.gateway.seen[0]
        self.assertEqual((path, body), ("/owner/v1/contributor/m6", b'{"action":"offer"}\n'))
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(headers["Cf-Access-Token"], self.signed)
        self.assertNotIn("Origin", headers)
        self.assertNotIn("Authorization", headers)

    def test_pair_sends_digests_only(self):
        worker, participant = new_token(), new_token()
        local = {**OFFER, "endpoint": str(self.endpoint), "folder": "x"}
        self.assertEqual(remote.pair(ORIGIN, local, worker, participant), OFFER)
        self.assertEqual(self.headers(), [{
            "action": "pair", "project": "demo", "share_id": "shared-1",
            "worker": sha256_hex(worker.encode()),
            "participant": sha256_hex(participant.encode())}])
        sent = repr(self.gateway.seen) + self.cloudflared.log.read_text()
        for secret in (worker, participant):
            self.assertNotIn(secret, sent)
        self.assertNotIn(self.signed, self.cloudflared.log.read_text())
        self.assertEqual(self.cloudflared.commands(), ["token"])  # no browser if signed in

    def test_pair_signs_in_when_needed(self):
        self.cloudflared.kept.unlink()
        self.cloudflared.next.write_text(jwt())
        remote.pair(ORIGIN, OFFER, new_token(), new_token())
        self.assertEqual(self.cloudflared.commands(), ["token", "login", "token"])

    def test_a_different_answer_to_pair_is_not_a_refusal(self):
        self.gateway.offer = {**OFFER, "share_id": "shared-2"}
        self.raises(AnswerLost, "different_offer", remote.pair, ORIGIN, OFFER, new_token(),
                    new_token())
        self.assertEqual(len(self.gateway.seen), 1)

    def test_unusable_offers(self):
        for change in ({"endpoint": "C:/x"}, {"project": "../x"}, {"capabilities": ["shell"]},
                       {"capabilities": "project.read"}, {"capabilities": [["x"]]},
                       {"share_id": None},
                       {"capabilities": ["project.read", "project.read"]}):
            self.gateway.offer = {**OFFER, **change}
            with self.subTest(change):
                self.raises(AnswerLost, "bad_answer", remote.fetch_offer, ORIGIN)

    def test_arguments_are_checked_before_anything_is_sent(self):
        good = new_token()
        for call in (lambda: remote.pair(ORIGIN, OFFER, good, good),
                     lambda: remote.pair(ORIGIN, OFFER, good, "short"),
                     lambda: remote.fetch_offer(ORIGIN, "x" * 40 + "\n")):
            self.raises(Invalid, "weak_secret", call)
        self.raises(Invalid, "bad_offer", remote.pair, ORIGIN, {**OFFER, "capabilities": None},
                    good, new_token())
        for origin in ("http://a.example", "https://a.example/", "https://a.example/x",
                       "https://u@a.example", "https://A.example", "https://a.example?x",
                       "https://a..example", "https://-a.example", "https://a.example:0",
                       "https://a.example:65536", "https://a.example\n", "https://a&b", "https://",
                       "https://" + ("a" * 60 + ".") * 5 + "a", "", None):
            with self.subTest(origin):
                self.raises(Invalid, "bad_origin", remote.fetch_offer, origin)
        self.assertEqual(remote.check_origin("https://localhost:8443"), "https://localhost:8443")
        self.assertEqual((self.gateway.seen, self.cloudflared.commands()), ([], []))


class Download(RemoteCase):
    def test_the_three_files(self):
        for chunked in (False, True):
            self.gateway.chunked = chunked
            for name in ("manifest", "windows", "macos"):
                path = f"/owner/v1/contributor/m6/{name}"
                self.assertEqual(remote.download(ORIGIN, name), path.encode() + LARGE)
        self.assertEqual(self.gateway.seen[0][1]["Cf-Access-Token"], self.signed)
        self.assertNotIn(self.signed, self.cloudflared.log.read_text())

    def test_nothing_else(self):
        for name in ("", "linux", "../x", "Windows", "windows/", None):
            self.raises(Invalid, "bad_name", remote.download, ORIGIN, name)
        self.assertEqual((self.gateway.seen, self.cloudflared.commands()), ([], []))

    def test_a_file_cut_short_or_replaced(self):
        for status, headers in ((200, {"Content-Length": "99"}), (200, {"Content-Length": None}),
                                (200, {"Content-Encoding": "gzip"}), (404, {}), (302, {})):
            self.gateway.reply = (status, headers, b"x" * 9)
            with self.subTest(status=status, headers=headers), self.assertRaises(AnswerLost):
                remote.download(ORIGIN, "windows")


class SignIn(RemoteCase):
    def test_one_sign_in_serves_many_calls(self):
        self.gateway.reply = (503, {}, b"")
        for _ in range(5):
            self.raises(AnswerLost, "bad_answer", self.client().me)
        self.assertEqual(self.cloudflared.commands(), ["token"])

    def test_an_expired_one_opens_no_browser_and_is_not_asked_for_each_time(self):
        self.gateway.reply = (503, {}, b"")
        self.cloudflared.kept.write_text(jwt(-5))
        for _ in range(5):
            self.raises(NotDelivered, "sign_in_required", self.client().me)
        self.assertEqual((self.gateway.seen, self.cloudflared.commands()), ([], ["token"]))
        self.cloudflared.kept.write_text(jwt())  # the person signed in with another program
        remote._session(ORIGIN)._pause_until = 0  # and some time went by
        self.raises(AnswerLost, "bad_answer", self.client().me)

    def test_one_about_to_end_is_asked_for_again(self):
        self.gateway.reply = (503, {}, b"")
        self.cloudflared.kept.write_text(jwt(30))
        for _ in range(2):
            self.raises(AnswerLost, "bad_answer", self.client().me)
        self.assertEqual(self.cloudflared.commands(), ["token", "token"])

    def test_a_refused_one_is_dropped_and_the_call_is_not_repeated(self):
        for status in (302, 401, 403):
            remote._session.cache_clear()
            self.gateway.reply = (status, {"Location": "/elsewhere"}, b"")
            before = len(self.gateway.seen)
            self.raises(AnswerLost, "sign_in_refused", self.client().me)
            self.raises(NotDelivered, "sign_in_required", self.client().me)
            self.assertEqual(len(self.gateway.seen), before + 1)

    def test_signing_in_again_replaces_a_refused_one(self):
        self.gateway.accepted = jwt(aud="new")
        self.raises(AnswerLost, "sign_in_refused", self.client().me)
        self.cloudflared.next.write_text(self.gateway.accepted)
        remote.sign_in(ORIGIN)
        self.assertEqual(remote.pair(ORIGIN, OFFER, new_token(), new_token()), OFFER)

    def test_a_good_one_is_reused_by_every_step(self):
        for _ in range(2):  # as in one process, and then in another
            remote._session.cache_clear()
            remote.sign_in(ORIGIN)
            remote.download(ORIGIN, "manifest")
            remote.fetch_offer(ORIGIN)
            remote.pair(ORIGIN, OFFER, new_token(), new_token())
        self.assertEqual(self.cloudflared.commands(), ["token", "token"])

    def test_a_refused_one_is_renewed_once_for_the_next_attempt(self):
        self.gateway.accepted = jwt(aud="new")
        self.cloudflared.next.write_text(self.gateway.accepted)
        self.raises(AnswerLost, "sign_in_refused", remote.fetch_offer, ORIGIN)
        self.assertEqual(len(self.gateway.seen), 1)
        self.assertEqual(self.cloudflared.commands(), ["token", "login", "token"])
        self.assertEqual(remote.fetch_offer(ORIGIN), OFFER)

    def test_a_failed_renewal_does_not_hide_that_pair_was_sent(self):
        self.gateway.reply = (302, {}, b"")
        with mock.patch.object(remote._Session, "sign_in",
                               side_effect=[None, NotDelivered("sign_in_failed")]):
            self.raises(AnswerLost, "sign_in_refused", remote.pair, ORIGIN, OFFER, new_token(),
                        new_token())
        self.assertEqual(len(self.gateway.seen), 1)

    def test_a_sign_in_that_does_not_finish(self):
        self.cloudflared.kept.unlink()
        self.raises(NotDelivered, "sign_in_failed", remote.fetch_offer, ORIGIN)
        self.cloudflared.next.write_text("no token\nX: y")
        self.raises(NotDelivered, "sign_in_failed", remote.fetch_offer, ORIGIN)
        self.assertEqual(self.gateway.seen, [])

    def test_only_an_absolute_path_entry_counts(self):
        there = os.path.relpath(self.cloudflared.folder) if os.name != "nt" else "bin"
        with mock.patch.dict(os.environ, {"PATH": f".{os.pathsep}{there}", "ProgramFiles": "",
                                          "ProgramFiles(x86)": "", "ProgramW6432": "",
                                          "LOCALAPPDATA": ""}), \
                mock.patch("os.path.isfile", side_effect=lambda path: not os.path.isabs(path)):
            self.raises(NotDelivered, "cloudflared_missing", remote.sign_in, ORIGIN)

    def test_its_output_is_not_shown(self):
        script = f"from swarm import remote; remote.sign_in({ORIGIN!r})"
        done = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, timeout=60,
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))


class Calls(RemoteCase):
    def setUp(self):
        super().setUp()
        tokens = self.tokens = {name: new_token() for name in ("ana", "planner", "ben", "laptop")}
        self.hub = self.enterContext(Hub.create(
            self.folder / "project.db", "demo", "ana", "ana", tokens["ana"],
            policy=Policy(separate_principals=True)))
        for by, name, principal, role in (
                ("ana", "planner", "ana", "creator"), ("ana", "ben", "ben", "participant"),
                ("ben", "laptop", "ben", "worker")):
            code = new_token()
            self.hub.access(tokens[by]).enroll(name, principal, [role], code)
            self.hub.join(code, tokens[name])
        self.hub.access(tokens["ana"]).offer_share("s", "laptop", Terms())
        self.gateway.hub_port = self.enterContext(serve_project(self.hub, self.folder / "port"))

    def test_whole_life_of_an_order(self):
        self.client(self.tokens["ben"]).consent("s", Terms())
        spec = OrderSpec("k", "Lös ☃", "ok", {"all": LARGE, "b": b"", "c": LARGE[::-1]}, (), 1)
        self.client(self.tokens["planner"]).create_order("o", spec)
        for chunked in (False, True):
            self.gateway.chunked = chunked
            self.assertEqual(self.client(self.tokens["planner"], None).brief("o", 1), spec)
        worker = self.client(self.tokens["laptop"])
        worker.claim("a", "o", 1, worker.offers()[0].input_digest, "s")
        worker.begin("a")
        worker.submit("a", LARGE, sha256_hex(LARGE), units=1)
        self.assertEqual(worker.submission_receipt("a").result["digest"], sha256_hex(LARGE))

    def test_the_body_is_the_loopback_message_unchanged(self):
        client = self.client(self.tokens["laptop"])
        control, parts = b'{"x":1}', [LARGE, b"", b"\n\r\n"]
        client._exchange("me", control, parts)
        _, headers, body = self.gateway.seen[0]
        line, _, rest = body.partition(b"\n")
        self.assertEqual(json.loads(line), {
            "action": "call", "project": "demo", "share_id": "shared-1",
            "token": self.tokens["laptop"], "method": "me", "control": len(control)})
        self.assertEqual(rest, control + b"".join(
            len(part).to_bytes(8, "big") + part for part in parts))
        self.assertEqual(headers["Content-Length"], str(len(body)))

    def test_refusals_of_the_hub_stay_refusals(self):
        self.raises(NotFound, "order", self.client(self.tokens["planner"]).order, "x")
        self.raises(Denied, "unauthenticated", self.client().me)

    def test_another_project_is_not_asked(self):
        self.raises(NotThisProject, "wrong_project", self.client(project="other").me)
        self.assertEqual(self.gateway.seen, [])


class Lost(RemoteCase):
    def test_nothing_but_a_proper_answer_counts(self):
        def framed(status, body, **header):
            return json.dumps({"status": status, "control": len(body), **header}
                              ).encode() + b"\n" + body
        refusal = b'{"error":{"type":"Denied","code":"no","message":""}}'
        for status, headers, body in (
                (400, {}, framed(400, refusal)), (404, {}, refusal), (413, {}, b""),
                (429, {}, b""), (500, {}, b""), (503, {}, framed(400, refusal)), (524, {}, b""),
                (201, {}, framed(400, refusal)), (200, {}, b""), (200, {}, refusal),
                (200, {"Content-Type": "text/html"}, framed(400, refusal)),
                (200, {"Content-Length": None}, framed(400, refusal)),
                (200, {}, framed(400, refusal, control=9999)),
                (200, {}, framed(400, refusal, control=-1)),
                (200, {}, framed(400, refusal, control=True)),
                (200, {}, framed(400, refusal, more=1)),
                (200, {}, framed(400, refusal) + b"x"),
                (200, {}, framed(418, refusal)), (200, {}, b"x" * 5000)):
            self.gateway.reply, before = (status, headers, body), len(self.gateway.seen)
            with self.subTest(status=status, headers=headers, body=body[:80]):
                self.raises(AnswerLost, "bad_answer", self.client().withdraw, "s")
                self.assertEqual(len(self.gateway.seen), before + 1)
        self.gateway.reply = (200, {}, framed(400, refusal))
        self.raises(Denied, "no", self.client().withdraw, "s")

    def test_an_answer_cut_short(self):
        body = b'{"status":200,"control":15}\n{"result":null}'
        for reply in ((None, {}, b""), (200, {"Content-Length": "999"}, body)):
            self.gateway.reply = reply
            with self.assertRaises(AnswerLost):
                self.client().me()
        self.assertEqual(len(self.gateway.seen), 2)

    def test_a_mac_python_without_authorities_uses_those_of_the_system(self):
        self.addCleanup(remote._tls.cache_clear)
        for known, loaded in ((0, [mock.call("/etc/ssl/cert.pem")]), (1, [])):
            remote._tls.cache_clear()
            context = mock.Mock(**{"cert_store_stats.return_value": {"x509": known}})
            with mock.patch("ssl.create_default_context", return_value=context), \
                    mock.patch("sys.platform", "darwin"), \
                    mock.patch("os.path.isfile", return_value=True):
                remote._tls()
            self.assertEqual(context.load_verify_locations.mock_calls, loaded)
        remote._tls.cache_clear()
        context = remote._tls()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_no_connection_means_not_delivered(self):
        connection = mock.Mock()
        connection.connect.side_effect = ssl.SSLCertVerificationError("wrong host")
        with mock.patch.object(remote, "_connection", return_value=connection):
            self.raises(NotDelivered, "unreachable", self.client().me)
        connection.request.assert_not_called()

    def test_only_explicit_non_delivery_is_certain(self):
        response = {"Content-Type": "application/json"}
        self.gateway.reply = 503, response, b'{"state":"not-delivered"}'
        self.raises(NotDelivered, "hub_unreachable", self.client().me)
        self.gateway.reply = 410, response, b'{"state":"ended"}'
        self.raises(AnswerLost, "device_disabled", self.client().me)
        for code, raw in ((503, b'{"state":"lost"}'), (503, b'{"state":"not-delivered"'),
                          (409, b'{"state":"not-delivered"}')):
            self.gateway.reply = code, response, raw
            self.raises(AnswerLost, "bad_answer", self.client().me)


class EndpointFile(RemoteCase):
    def test_what_it_holds(self):
        self.assertEqual(json.loads(self.endpoint.read_bytes()), {
            "origin": ORIGIN, "project": "demo", "share_id": "shared-1"})
        remote.write_endpoint(self.endpoint, ORIGIN, {**OFFER, "share_id": "shared-2"})
        self.assertEqual(remote.read_endpoint(self.endpoint)["share_id"], "shared-2")
        self.raises(Invalid, "bad_endpoint", remote.write_endpoint, self.folder / "port", ORIGIN,
                    OFFER)
        self.raises(Invalid, "bad_origin", remote.write_endpoint, self.endpoint, "https://x/",
                    OFFER)

    def test_only_its_name_leads_off_this_machine(self):
        with mock.patch.object(remote, "_ask", side_effect=AssertionError):
            for name in ("port", "remote.json.txt", "remote"):
                other = self.folder / name
                shutil.copy(self.endpoint, other)
                self.raises(NotDelivered, "bad_endpoint", self.client(endpoint=other).me)
            good = json.loads(self.endpoint.read_bytes())
            for content in (b"8080", b"", b"[]", b"\xff", json.dumps({**good, "x": 1}).encode(),
                            json.dumps({**good, "origin": "http://127.0.0.1"}).encode(),
                            json.dumps({**good, "project": "a/b"}).encode()):
                self.endpoint.write_bytes(content)
                with self.subTest(content):
                    self.raises(NotDelivered, "bad_endpoint", self.client().me)
            self.endpoint.unlink()
            self.raises(NotDelivered, "no_endpoint", self.client().me)

    def test_local_clients_do_not_load_it(self):
        script = ("import sys, swarm.project_port as p\n"
                  "try: p.ProjectClient('missing/port', 'x' * 40, project='demo').me()\n"
                  "except p.NotDelivered: pass\n"
                  "print('swarm.remote' in sys.modules)")
        done = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, timeout=60,
                              capture_output=True, text=True)
        self.assertEqual((done.stdout.strip(), done.stderr), ("False", ""))
        self.assertEqual(project_port.ProjectClient._find_port.__qualname__,
                         "ProjectClient._find_port")


OPENSSL = shutil.which("openssl")


@unittest.skipUnless(OPENSSL, "openssl makes the certificate")
class RealTls(RemoteCase):
    """Nothing replaced inside the program: PATH, SSL_CERT_FILE and a port of localhost."""

    def test_another_process_over_tls(self):
        certificate, key = self.folder / "cert.pem", self.folder / "key.pem"
        settings = self.folder / "openssl.cnf"
        settings.write_text("[req]\ndistinguished_name=d\n[d]\n")
        subprocess.run(
            [OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-config", settings, "-subj", "/CN=localhost", "-addext",
             "subjectAltName=DNS:localhost", "-keyout", key, "-out", certificate],
            check=True, capture_output=True, timeout=60)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        self.gateway.socket = context.wrap_socket(self.gateway.socket, server_side=True)
        self.gateway.handle_error = lambda *args: None  # a caller that does not trust it
        origin = f"https://localhost:{self.gateway.server_address[1]}"
        script = ("import sys\nfrom swarm import remote\n"
                  "try: print(remote.fetch_offer(sys.argv[1])['project'])\n"
                  "except remote.NotDelivered as error: print(error.code)\n")

        def run(**environment):
            return subprocess.run(
                [sys.executable, "-B", "-c", script, origin], cwd=ROOT, timeout=60,
                capture_output=True, text=True, env={**os.environ, **environment}).stdout.strip()
        self.assertEqual(run(SSL_CERT_FILE=str(certificate)), "demo")
        self.assertEqual(run(), "unreachable")
        self.assertEqual(len(self.gateway.seen), 1)


if __name__ == "__main__":
    unittest.main()
