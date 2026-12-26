"""The loopback transport over real 127.0.0.1 sockets, with a stand-in port and the real hub."""

import http.client
import inspect
import json
import logging
import os
import re
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from swarm import loopback
from swarm._loopback_codec import decode, dumps, encode, loads
from swarm.hub import Hub
from swarm.loopback import AnswerLost, LoopbackClient, LoopbackError, NotDelivered, serve
from swarm.protocol import (
    Attempt, Conflict, Denied, Event, Invalid, NotFound, Offer, OrderSpec, Permit, Receipt,
    Resume, Review, ReviewPacket, RunnerPort, Stale, Submission, SwarmError, Terms, new_id,
    new_token, sha256_hex,
)

ROOT = Path(__file__).resolve().parents[1]
D = "a" * 64
ALL_BYTES = bytes(range(256))
OPERATIONS = {"offers", "claim", "brief", "begin", "report", "submit", "submission_receipt",
              "resume"}

OFFER = Offer("o", 1, D, "s", "k", ("a", "b"), None, "demo", "ana", "ben")
SPEC = OrderSpec("k", "Lös ☃ \ud800\n", "ok", {"z": ALL_BYTES, "a é": b""}, ("n",), 7)
RECEIPT = Receipt(3, "claim", "x", 12.5, {"n": 1, "deep": {"list": [None, True, 1.5]}}, True)
PERMIT = Permit("x", "o", 1, D, 99.25)
RESUME = Resume(
    (Event(4, 1.0, "attempt.released", "ben", {"attempt_id": "x"}),), 4,
    (Attempt("x", "o", 1, D, "s", "w", "started", None, False, None, "withdrawn"),))


class StandIn:
    """Records calls and answers from a script, so the transport is tested on its own."""

    def __init__(self):
        self.calls = []
        self.error = None
        self.answers = {
            "offers": (OFFER,), "claim": RECEIPT, "brief": SPEC, "begin": PERMIT,
            "report": RECEIPT, "submit": RECEIPT,
            "submission_receipt": RECEIPT, "resume": RESUME}

    def _do(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if self.error:
            raise self.error
        return self.answers[name]

    def offers(self):
        return self._do("offers")

    def claim(self, attempt_id, order_id, revision, input_digest, share_id):
        return self._do("claim", attempt_id, order_id, revision, input_digest, share_id)

    def brief(self, order_id, revision):
        return self._do("brief", order_id, revision)

    def begin(self, attempt_id):
        return self._do("begin", attempt_id)

    def report(self, attempt_id, outcome, *, units=None, digest=None, evidence=None):
        return self._do("report", attempt_id, outcome, units=units, digest=digest,
                        evidence=evidence)

    def submit(self, attempt_id, content, digest, *, units=None):
        return self._do("submit", attempt_id, content, digest, units=units)

    def submission_receipt(self, attempt_id):
        return self._do("submission_receipt", attempt_id)

    def resume(self, after=0, limit=500):
        return self._do("resume", after, limit)

    def secret(self):
        return self._do("secret")


class WithStandIn(unittest.TestCase):
    def setUp(self):
        self.token, self.standin, self.seen = new_token(), StandIn(), []

        def authenticate(token):
            self.seen.append(token)
            if token != self.token:
                raise Denied("unauthenticated")
            return self.standin

        self.port = self.enterContext(serve(authenticate))
        self.client = LoopbackClient(self.port, self.token, timeout=10)

    def raw(self, path="/begin", body=b'{"attempt_id":"x"}', method="POST", **headers):
        """A request the client would not make. None as a header value leaves it out."""
        values = {"Host": f"127.0.0.1:{self.port}", "Authorization": f"Bearer {self.token}",
                  "Content-Length": str(len(body))}
        values.update({key.replace("_", "-"): value for key, value in headers.items()})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for key, value in values.items():
                if value is not None:
                    connection.putheader(key, value)
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def refused(self, *args, **kwargs):
        status, body = self.raw(*args, **kwargs)
        self.assertEqual(status, 400, body)
        self.assertEqual(self.standin.calls, [])
        return json.loads(body)["error"]["code"]


class RoundTrip(WithStandIn):
    def test_every_operation_carries_exact_arguments_and_answers(self):
        c = self.client
        self.assertEqual(c.offers(), (OFFER,))
        self.assertEqual(c.claim("x", "o", 1, D, "s"), RECEIPT)
        self.assertEqual(c.brief("o", 1), SPEC)
        self.assertEqual(c.begin("x"), PERMIT)
        c.report("x", "sent", evidence={"run": "☃"})
        c.report("x", "finished", units=0, digest=D)
        self.assertTrue(c.submit("x", ALL_BYTES, D, units=5).replayed)
        self.assertEqual(c.submission_receipt("x"), RECEIPT)
        self.assertEqual(c.resume(), RESUME)
        c.resume(after=9, limit=2)
        self.assertEqual(self.standin.calls, [
            ("offers", (), {}),
            ("claim", ("x", "o", 1, D, "s"), {}),
            ("brief", ("o", 1), {}),
            ("begin", ("x",), {}),
            ("report", ("x", "sent"), {"units": None, "digest": None, "evidence": {"run": "☃"}}),
            ("report", ("x", "finished"), {"units": 0, "digest": D, "evidence": None}),
            ("submit", ("x", ALL_BYTES, D), {"units": 5}),
            ("submission_receipt", ("x",), {}),
            ("resume", (0, 500), {}),
            ("resume", (9, 2), {}),
        ])

    def test_answers_are_the_real_types(self):
        spec = self.client.brief("o", 1)
        self.assertEqual(list(spec.inputs), ["z", "a é"])
        self.assertEqual(spec.inputs["z"], ALL_BYTES)
        self.assertEqual(spec.digest, OrderSpec("k", SPEC.instructions, "ok", SPEC.inputs,
                                                ("n",), 7).digest)
        with self.assertRaises(TypeError):
            spec.inputs["z"] = b""
        self.assertIs(type(self.client.resume().unresolved[0]), Attempt)

    def test_surface_is_exactly_runner_port(self):
        def public(cls):
            return {name for name, _ in inspect.getmembers(cls, inspect.isfunction)
                    if not name.startswith("_")}
        self.assertEqual(public(RunnerPort), OPERATIONS)
        self.assertEqual(public(LoopbackClient), OPERATIONS)
        self.assertEqual(set(loopback._OPERATIONS), OPERATIONS)
        for name in OPERATIONS:
            wanted = inspect.signature(getattr(RunnerPort, name))
            self.assertEqual(inspect.signature(getattr(LoopbackClient, name)), wanted)
            self.assertEqual(list(loopback._OPERATIONS[name].params), list(wanted.parameters)[1:])

    def test_errors_keep_class_code_and_message(self):
        for error in (Stale("superseded", "newer: revision"), Conflict("c"), NotFound("n", "m"),
                      Denied("already_begun"), Invalid("i", "x"), SwarmError("s")):
            self.standin.error = error
            with self.assertRaises(SwarmError) as caught:
                self.client.begin("x")
            self.assertIs(type(caught.exception), type(error))
            self.assertEqual((caught.exception.code, str(caught.exception)),
                             (error.code, str(error)))

    def test_parallel_callers(self):
        failures = []

        def work():
            try:
                for _ in range(10):
                    self.assertEqual(self.client.brief("o", 1), SPEC)
            except BaseException as error:
                failures.append(error)
        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        self.assertEqual(len(self.standin.calls), 80)


class Boundary(WithStandIn):
    def test_every_request_is_authenticated(self):
        self.client.offers()
        self.client.offers()
        self.assertEqual(self.seen, [self.token] * 2)
        stranger = LoopbackClient(self.port, new_token())
        self.standin.calls.clear()
        for call in (stranger.offers, lambda: stranger.begin("x"),
                     lambda: stranger.submit("x", bytes(3_000_000), D)):
            with self.assertRaises(Denied) as caught:
                call()
            self.assertEqual(caught.exception.code, "unauthenticated")
        self.assertEqual(self.standin.calls, [])

    def test_missing_or_malformed_credentials(self):
        for value in (None, "", "Bearer", "Bearer short", f"Basic {self.token}", self.token,
                      f"Bearer {self.token} x"):
            self.assertEqual(self.refused(Authorization=value), "unauthenticated")
        self.assertEqual(self.seen, [])

    def test_foreign_host_name_is_refused(self):
        for host in (None, "localhost", f"evil.example:{self.port}", "127.0.0.1"):
            self.assertEqual(self.refused(Host=host), "bad_host")

    def test_only_listed_operations(self):
        for path in ("/secret", "/_do", "/__class__", "/", "/begin/", "/begin?x=1", "/Begin",
                     "/create_order", "/review", "/enroll", "/me"):
            self.assertEqual(self.refused(path), "unknown_operation")
        for method in ("GET", "PUT", "OPTIONS", "CONNECT"):
            self.assertEqual(self.raw(method=method)[0], 501)
        self.assertEqual(self.standin.calls, [])

    def test_malformed_arguments_never_reach_the_port(self):
        for body in (b"", b"[]", b"null", b"{}", b"\xff", b'{"attempt_id":1}', b'{"attempt_id":null}',
                     b'{"attempt_id":"x","extra":1}', b'{"attempt_id":"x","attempt_id":"y"}',
                     b"[" * 100_000):
            self.assertEqual(self.refused(body=body), "bad_arguments")
        for revision in (b"true", b"1.0", b"NaN", b'"1"', b"9" * 5000):
            self.assertEqual(self.refused(
                "/brief", b'{"order_id":"o","revision":' + revision + b"}"), "bad_arguments")
        self.assertEqual(self.refused(
            "/submit", b'{"attempt_id":"x","content":"!!","digest":"d","units":null}'),
            "bad_arguments")

    def test_framing(self):
        for length in (None, "-1", "+5", "x"):
            self.assertEqual(self.refused(body=b"", Content_Length=length), "bad_request")
        self.assertEqual(self.refused(body=b"", Transfer_Encoding="chunked"), "bad_request")
        self.assertEqual(
            self.refused(body=b"", Content_Length=str(loopback.MAX_BODY + 1)), "too_large")

    def late_body(self, method="POST", length="18"):
        """Send the body only once the server has answered and stopped sending."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as peer:
            peer.sendall(f"{method} /begin HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                         f"Content-Length: {length}\r\n\r\n".encode())
            self.assertTrue(select.select([peer], [], [], 10)[0])
            time.sleep(0.05)  # a server that closes straight away has now done so
            peer.sendall(b'{"attempt_id":"x"}')
            time.sleep(0.05)  # and its reset has now arrived
            with peer.makefile("rb") as answer:
                return answer.read()

    def test_answer_survives_a_body_the_server_did_not_read(self):
        for method in ("GET", "PUT", "OPTIONS", "CONNECT"):
            with self.subTest(method=method):
                self.assertRegex(self.late_body(method), rb"\AHTTP/1.0 501 ")
        for length, code in (("x", b"bad_request"), (str(loopback.MAX_BODY + 1), b"too_large")):
            with self.subTest(length=length):
                answer = self.late_body(length=length)
                self.assertRegex(answer, rb"\AHTTP/1.0 400 ")
                self.assertIn(code, answer)
        self.assertEqual(self.standin.calls, [])

    def test_a_caller_that_never_hangs_up_is_dropped(self):
        stop = threading.Event()
        with mock.patch.object(loopback, "LINGER", 0.3), socket.socket() as peer:
            with serve(lambda token: self.standin) as port:
                peer.settimeout(10)
                peer.connect(("127.0.0.1", port))
                peer.sendall(b"PUT / HTTP/1.1\r\n\r\n")
                with peer.makefile("rb") as answer:
                    self.assertRegex(answer.read(), rb"\AHTTP/1.0 501 ")

                def trickle():  # more bytes must not extend the wait
                    try:
                        for _ in range(100):
                            peer.sendall(b"x")
                            if stop.wait(0.1):
                                break
                    except OSError:
                        pass
                sender = threading.Thread(target=trickle)
                sender.start()
                started = time.monotonic()
            took = time.monotonic() - started
            stop.set()
            sender.join()
        self.assertLess(took, 5)

    def test_a_burst_of_callers_waits_to_be_accepted(self):
        server, callers = loopback._Server(("127.0.0.1", 0), loopback._Handler), []
        try:  # nothing is accepting, as when the serving thread is held up
            for _ in range(32):
                callers.append(socket.create_connection(server.server_address, timeout=5))
        finally:
            for caller in callers:
                caller.close()
            server.server_close()

    def test_truncated_request_is_not_carried_out(self):
        with mock.patch.object(loopback._Handler, "timeout", 0.2):
            self.assertEqual(self.refused(Content_Length="19"), "bad_request")

    def test_listens_only_on_ipv4_loopback_and_cannot_be_shared(self):
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                other.bind(("127.0.0.1", self.port))
        server = loopback._Server(("127.0.0.1", 0), loopback._Handler)
        try:
            self.assertEqual(server.socket.getsockname()[0], "127.0.0.1")
        finally:
            server.server_close()

    def test_bad_client_arguments_send_nothing(self):
        for call in (lambda: self.client.begin(5), lambda: self.client.brief("o", True),
                     lambda: self.client.submit("x", "text", D),
                     lambda: self.client.report("x", "sent", evidence={"run": 7})):
            with self.assertRaises(Invalid) as caught:
                call()
            self.assertEqual(caught.exception.code, "bad_arguments")
        with mock.patch.object(loopback, "MAX_BODY", 100), self.assertRaises(Invalid) as caught:
            self.client.submit("x", bytes(100), D)
        self.assertEqual(caught.exception.code, "too_large")
        self.assertEqual(self.seen, [])

    def test_client_construction(self):
        for port in (0, 65536, True, "80", "evil.example"):
            with self.assertRaises(Invalid):
                LoopbackClient(port, self.token)
        for token in ("", "short", "x" * 40 + "\r\nX: y", "é" * 40, None):
            with self.assertRaises(Invalid) as caught:
                LoopbackClient(self.port, token)
            self.assertEqual(str(caught.exception), "weak_secret: use new_token()")

    def test_proxy_settings_are_ignored(self):
        proxy = "http://127.0.0.1:1"
        with mock.patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy,
                                          "ALL_PROXY": proxy, "NO_PROXY": ""}):
            self.assertEqual(self.client.offers(), (OFFER,))

    def test_no_name_lookup(self):
        with mock.patch("socket.getfqdn", side_effect=AssertionError), \
                mock.patch("socket.gethostbyaddr", side_effect=AssertionError), \
                serve(lambda token: self.standin) as port:
            LoopbackClient(port, self.token).offers()

    def test_nothing_secret_is_logged(self):
        self.standin.error = RuntimeError(f"boom {self.token}")
        with self.assertLogs(level=logging.DEBUG) as logs, \
                self.assertRaises(AnswerLost) as caught:
            self.client.begin("x")
        self.assertEqual([r.getMessage() for r in logs.records], ["request failed: RuntimeError"])
        self.assertFalse(any(r.exc_info for r in logs.records))
        self.assertNotIn(self.token, repr(self.client) + repr(caught.exception))


@contextmanager
def scripted(reply):
    """A server that reads one whole request, sends `reply` and hangs up."""
    seen = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(10)

        def run():
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(10)
                data = b""
                while not data.endswith(b"}"):
                    data += peer.recv(65536)
                seen.append(data)
                peer.sendall(reply)
            listener.settimeout(0.3)
            try:
                listener.accept()[0].close()
                seen.append("second connection")
            except TimeoutError:
                pass
        thread = threading.Thread(target=run)
        thread.start()
        try:
            yield listener.getsockname()[1], seen
        finally:
            thread.join()


def http_reply(status, body, extra=""):
    return f"HTTP/1.0 {status} X\r\nContent-Length: {len(body)}\r\n{extra}\r\n".encode() + body


class Uncertainty(WithStandIn):
    def test_loopback_errors_are_not_hub_decisions(self):
        self.assertFalse(issubclass(LoopbackError, SwarmError))
        self.assertTrue(issubclass(LoopbackError, ConnectionError))

    def test_no_listener_is_proven_undelivered(self):
        with socket.socket() as reserved:  # bound but not listening
            reserved.bind(("127.0.0.1", 0))
            with self.assertRaises(NotDelivered):
                LoopbackClient(reserved.getsockname()[1], self.token).begin("x")

    def test_unusable_answers_are_lost_and_never_retried_or_followed(self):
        good = dumps({"result": encode(Permit, PERMIT)})
        for reply in (
            b"", b"garbage\r\n\r\n", http_reply(200, good)[:-5], http_reply(200, b"{}"),
            http_reply(200, b'{"result":{"attempt_id":"x"}}'), http_reply(200, b"[" * 100_000),
            http_reply(400, good), http_reply(204, b""), http_reply(200, b"not json"),
            http_reply(400, b'{"error":{"type":"OSError","code":"c","message":""}}'),
            http_reply(500, b"<html>"),
            http_reply(307, good, f"Location: http://127.0.0.1:{self.port}/begin\r\n"),
            http_reply(407, b""),
        ):
            with self.subTest(reply=reply[:60]), scripted(reply) as (port, seen):
                with self.assertRaises(AnswerLost):
                    LoopbackClient(port, self.token, timeout=5).begin("x")
            self.assertEqual(len(seen), 1)
        self.assertEqual(self.standin.calls, [])

    def test_timeout_leaves_the_call_in_doubt(self):
        release, begun = threading.Event(), threading.Event()

        def slow(attempt_id):
            begun.set()
            release.wait(10)
            return PERMIT
        self.standin.begin = slow
        try:
            with self.assertRaises(AnswerLost):
                LoopbackClient(self.port, self.token, timeout=0.3).begin("x")
            self.assertTrue(begun.is_set())
        finally:
            release.set()

    def test_unencodable_or_oversized_answer_is_lost_not_refused(self):
        self.standin.answers["begin"] = "not a permit"
        with self.assertLogs(level="ERROR"), self.assertRaises(AnswerLost) as caught:
            self.client.begin("x")
        self.assertEqual(caught.exception.code, "hub_failure")
        with mock.patch.object(loopback, "MAX_BODY", 200), self.assertRaises(AnswerLost) as caught:
            self.client.brief("o", 1)
        self.assertEqual(caught.exception.code, "answer_too_large")

    def test_exit_waits_for_a_request_in_progress(self):
        begun, release, answers = threading.Event(), threading.Event(), []

        def slow(attempt_id):
            begun.set()
            release.wait(10)
            return PERMIT
        self.standin.begin = slow
        with serve(lambda token: self.standin) as port:
            caller = threading.Thread(
                target=lambda: answers.append(LoopbackClient(port, self.token).begin("x")))
            caller.start()
            self.assertTrue(begun.wait(10))
            threading.Timer(0.2, release.set).start()
        self.assertTrue(release.is_set())
        caller.join()
        self.assertEqual(answers, [PERMIT])
        with self.assertRaises(NotDelivered):
            LoopbackClient(port, self.token).begin("x")


class Codec(unittest.TestCase):
    def test_nested_dataclasses(self):
        submission = Submission("x", "o", 1, D, D, "w", 5.0)
        for hint, value in (
            (ReviewPacket, ReviewPacket(submission, SPEC, ALL_BYTES)),
            (tuple[Review, ...], (Review("r", "approved", "", D, 1.0),)),
            (Terms | None, Terms(("k",), ("c",), 9.0, 0, None, 3)), (Terms | None, None),
        ):
            self.assertEqual(decode(hint, loads(dumps(encode(hint, value)))), value)

    def test_free_form_data_is_json_only(self):
        for value in (b"x", {1: 2}, float("nan"), object(), {"a": {1, 2}}):
            with self.assertRaises(ValueError):
                encode(Receipt, Receipt(1, "op", "s", 1.0, {"value": value}))


RUNNER = """
import sys
from swarm.loopback import LoopbackClient
from swarm.protocol import new_id, sha256_hex

hub = LoopbackClient(int(sys.argv[1]), sys.stdin.readline().strip())
offer = hub.offers()[0]
assert (offer.project_id, offer.requester_principal, offer.worker_principal) == ("demo", "ana", "ben")
attempt_id = new_id()
hub.claim(attempt_id, offer.order_id, offer.revision, offer.input_digest, offer.share_id)
spec = hub.brief(offer.order_id, offer.revision)
assert spec.digest == offer.input_digest
hub.begin(attempt_id)
hub.report(attempt_id, "sent", evidence={"run": "r-1"})
content = spec.inputs["all"][::-1]
hub.submit(attempt_id, content, sha256_hex(content), units=2)
assert hub.resume().unresolved == ()
print(attempt_id)
"""


class WithRealHub(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        owner = new_token()
        self.hub = self.enterContext(
            Hub.create(Path(folder) / "project.db", "demo", "ana", "ana", owner))
        self.ana = self.hub.access(owner)
        self.planner = self.hub.access(self.enroll(self.ana, "planner", "ana", "creator"))
        self.checker = self.hub.access(self.enroll(self.ana, "checker", "ana", "reviewer"))
        self.ben = self.hub.access(self.enroll(self.ana, "ben", "ben", "participant"))
        self.token = self.enroll(self.ben, "laptop", "ben", "worker")
        self.ana.offer_share("s", "laptop", Terms())
        self.ben.consent("s", Terms())
        self.planner.create_order("o", OrderSpec("k", "Reverse it.", inputs={"all": ALL_BYTES}))
        self.port = self.enterContext(serve(self.hub.access))
        self.client = LoopbackClient(self.port, self.token)

    def enroll(self, by, actor_id, principal, role):
        code, token = new_token(), new_token()
        by.enroll(actor_id, principal, [role], code)
        self.hub.join(code, token)
        return token

    def claim(self):
        offer, attempt_id = self.client.offers()[0], new_id()
        self.client.claim(
            attempt_id, offer.order_id, offer.revision, offer.input_digest, offer.share_id)
        return attempt_id

    def test_runner_in_another_process(self):
        done = subprocess.run(
            [sys.executable, "-c", RUNNER, str(self.port)], input=self.token + "\n",
            capture_output=True, text=True, cwd=ROOT, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        packet = self.checker.submission(done.stdout.strip())
        self.assertEqual(packet.content, ALL_BYTES[::-1])
        self.checker.review(packet.submission.attempt_id, 1, packet.submission.digest, "approved")
        self.assertEqual(self.planner.result("o", 1).content, ALL_BYTES[::-1])

    def test_answers_match_direct_access(self):
        direct = self.hub.access(self.token)
        self.assertEqual(self.client.offers(), direct.offers())
        attempt_id = self.claim()
        self.assertEqual(self.client.brief("o", 1), direct.brief("o", 1))
        self.assertEqual(self.client.resume(), direct.resume())
        self.client.begin(attempt_id)
        receipt = self.client.report(attempt_id, "sent", evidence={"run": "r"})
        again = self.client.report(attempt_id, "sent", evidence={"run": "r"})
        self.assertEqual((receipt, receipt.replayed, again.replayed), (again, False, True))
        self.assertEqual(json.loads(json.dumps(receipt.result)), receipt.result)

    def test_lost_begin_answer_is_not_a_second_permission(self):
        attempt_id = self.claim()
        with mock.patch.object(loopback._Handler, "send_response", side_effect=ConnectionError):
            with self.assertRaises(AnswerLost):
                self.client.begin(attempt_id)
        self.assertEqual(self.client.resume().unresolved[0].state, "started")
        with self.assertRaises(Denied) as caught:
            self.client.begin(attempt_id)
        self.assertEqual(caught.exception.code, "already_begun")
        self.client.report(attempt_id, "unsent")
        self.client.begin(self.claim())

    def test_lost_submit_answer_is_reconciled_after_withdrawal(self):
        attempt_id = self.claim()
        self.client.begin(attempt_id)
        with mock.patch.object(loopback._Handler, "send_response", side_effect=ConnectionError):
            with self.assertRaises(AnswerLost):
                self.client.submit(attempt_id, b"done", sha256_hex(b"done"), units=2)
        self.ben.withdraw("s")
        receipt = self.client.submission_receipt(attempt_id)
        self.assertEqual(receipt, self.hub.access(self.token).submission_receipt(attempt_id))
        self.assertEqual((receipt.op, receipt.subject, receipt.replayed),
                         ("submit", attempt_id, True))
        self.assertEqual((receipt.result["digest"], receipt.result["settled_units"]),
                         (sha256_hex(b"done"), 2))

    def test_submission_receipt_refusals(self):
        attempt_id = self.claim()
        self.client.begin(attempt_id)
        self.client.submit(attempt_id, b"done", sha256_hex(b"done"))
        other = LoopbackClient(self.port, self.enroll(self.ben, "phone", "ben", "worker"))
        errors = []
        for client, wanted in ((other, attempt_id), (other, new_id()), (self.client, new_id())):
            with self.assertRaises(NotFound) as caught:
                client.submission_receipt(wanted)
            errors.append(str(caught.exception))
        self.assertEqual(errors, ["receipt"] * 3)
        self.ben.retire("laptop")
        with self.assertRaises(Denied) as caught:
            self.client.submission_receipt(attempt_id)
        self.assertEqual(caught.exception.code, "unauthenticated")

    def test_permission_is_rechecked_on_every_request(self):
        attempt_id = self.claim()
        self.ben.withdraw("s")
        with self.assertRaises(Denied):
            self.client.begin(attempt_id)
        self.ben.retire("laptop")
        with self.assertRaises(Denied) as caught:
            self.client.offers()
        self.assertEqual(caught.exception.code, "unauthenticated")

    def test_other_roles_gain_nothing(self):
        planner = LoopbackClient(self.port, self.enroll(self.ana, "p2", "ana", "creator"))
        self.assertEqual(planner.offers(), ())
        with self.assertRaises(NotFound):
            planner.claim(new_id(), "o", 1, D, "s")
        self.assertFalse(hasattr(planner, "create_order"))

    def test_documented_example_runs(self):
        text = (ROOT / "docs" / "loopback.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```python\n(.*?)```", text, re.S)
        self.assertEqual(len(blocks), 1)
        exec(compile(blocks[0], "docs/loopback.md", "exec"), {"__name__": "example"})


if __name__ == "__main__":
    unittest.main()
