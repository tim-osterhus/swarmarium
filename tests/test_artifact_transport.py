"""Content too large for a control message, over real 127.0.0.1 sockets.

SIMULATED, and labelled where used: the worker's harness, and answers that get lost.
The hub, its storage, the endpoint file, the clients, the runner and its journal are real.
"""

import json
import random
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from swarm import local_consent as consent
from swarm import loopback
from swarm._loopback_codec import INLINE, dumps
from swarm.harness import (
    EXCHANGE_CAPABILITIES, Capabilities, Check, Lookup, Observation, Presence, Progress, Readiness,
)
from swarm.hub import Hub
from swarm.journal import Journal
from swarm.loopback import AnswerLost, LoopbackClient, serve
from swarm.project_port import ProjectClient, serve_project
from swarm.protocol import (
    Conflict, Denied, NotFound, OrderSpec, Receipt, Terms, new_token, sha256_hex,
)
from swarm.runner import Runner

MIB = 1024 * 1024
SIZE = 25 * MIB
D = "a" * 64
RECEIPT = Receipt(1, "submit", "x", 1.0, {})


def binary(seed, size):
    return random.Random(seed).randbytes(size)


class StandIn:
    """Keeps what it is given and answers with `spec`."""

    def __init__(self):
        self.submitted, self.spec = [], None

    def submit(self, attempt_id, content, digest, *, units=None):
        self.submitted.append(content)
        return RECEIPT

    def brief(self, order_id, revision):
        return self.spec


class Framing(unittest.TestCase):
    def setUp(self):
        self.token, self.standin = new_token(), StandIn()

        def authenticate(token):
            if token != self.token:
                raise Denied("unauthenticated")
            return self.standin
        self.port = self.enterContext(serve(authenticate))
        self.client = LoopbackClient(self.port, self.token, timeout=10)

    def bodies(self):
        """The JSON of every request from here on, as the server reads it."""
        seen, read = [], loopback._Handler._read

        def watched(handler, length):
            seen.append(read(handler, length))
            return seen[-1]
        self.enterContext(mock.patch.object(loopback._Handler, "_read", watched))
        return seen

    def send(self, control, rest, *, hang_up=False, path="/submit", **lengths):
        """A request the client would not make, and the server's answer to it."""
        lengths = {"Content_Length": len(control) + len(rest), "Control_Length": len(control),
                   **lengths}
        head = [f"POST {path} HTTP/1.1", f"Host: 127.0.0.1:{self.port}",
                f"Authorization: Bearer {self.token}"]
        head += [f"{name.replace('_', '-')}: {value}" for name, value in lengths.items()]
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as peer:
            peer.sendall("\r\n".join([*head, "", ""]).encode() + control + rest)
            if hang_up:
                peer.shutdown(socket.SHUT_WR)
            with peer.makefile("rb") as answer:
                return json.loads(answer.read().partition(b"\r\n\r\n")[2])

    def submission(self, content):
        return dumps({"attempt_id": "x", "content": content, "digest": D, "units": None})

    def test_only_larger_content_leaves_the_json(self):
        bodies = self.bodies()
        for size in (0, 1, INLINE, INLINE + 1, loopback.CHUNK, loopback.CHUNK * 2 + 1):
            content = binary(size, size)
            self.client.submit("x", content, D)
            self.assertEqual(self.standin.submitted.pop(), content)
            given = json.loads(bodies.pop())["content"]
            if size > INLINE:
                self.assertEqual(given, size)
            else:
                self.assertIs(type(given), str)

    def test_much_small_content_leaves_the_json_too(self):
        inputs = {f"f{n}": binary(n, n % 3 * 1000) for n in range(500)}
        self.standin.spec = OrderSpec("k", "x", inputs=inputs)
        with mock.patch.object(loopback, "MAX_BODY", 3 * INLINE):
            spec = self.client.brief("o", 1)
        self.assertEqual((list(spec.inputs), dict(spec.inputs)), (list(inputs), inputs))

    def test_a_refused_caller_with_much_content_gets_the_refusal(self):
        stranger = LoopbackClient(self.port, new_token(), timeout=10)
        with self.assertRaises(Denied):
            stranger.submit("x", bytes(3 * MIB), D)
        with self.assertRaises(NotFound) as caught:
            ProjectClient.create_order(self.unlisted(), "o", OrderSpec("k", "", inputs={
                "a": bytes(3 * MIB)}))
        self.assertEqual(caught.exception.code, "unknown_operation")
        self.assertEqual(self.standin.submitted, [])

    def unlisted(self):
        """A project client that found a runner's endpoint."""
        folder = self.enterContext(tempfile.TemporaryDirectory())
        (Path(folder) / "port").write_text(str(self.port))
        return ProjectClient(Path(folder) / "port", self.token, timeout=10)

    def test_the_hand_made_request_is_otherwise_good(self):
        self.assertIn("result", self.send(self.submission(5), size(5) + b"\x00\r\n\xff}"))
        self.assertEqual(self.standin.submitted, [b"\x00\r\n\xff}"])

    def test_truncated_or_inconsistent_frames_never_reach_the_port(self):
        whole, control = size(5) + b"12345", self.submission(5)
        huge = 10 ** 17
        for code, answer in (
            # The caller stops early, in the content or in its length.
            ("bad_request", lambda n=len(control) + len(whole): self.send(
                control, whole[:-1], Content_Length=n, hang_up=True)),
            ("bad_request", lambda n=len(control) + len(whole): self.send(
                control, whole[:3], Content_Length=n, hang_up=True)),
            # Far more is announced than comes. Nothing may be set aside for it.
            ("bad_request", lambda: self.send(
                self.submission(huge), size(huge) + b"12345", hang_up=True,
                Content_Length=len(control) + 8 + 2 * huge)),
            # The lengths contradict each other.
            ("bad_request", lambda: self.send(control, whole[:-1])),
            ("bad_request", lambda: self.send(control, whole + b"123")),
            ("bad_request", lambda: self.send(control, size(2 ** 64 - 1) + b"12345")),
            ("bad_request", lambda: self.send(control, b"", Control_Length=len(control) + 1)),
            ("bad_request", lambda: self.send(control, whole, Control_Length="-1")),
            ("bad_request", lambda: self.send(
                control, whole, Control_Length="5\r\nControl-Length: 6")),
            ("bad_request", lambda: self.send(control, whole, Transfer_Encoding="chunked")),
            # The JSON and the content contradict each other.
            ("bad_arguments", lambda: self.send(self.submission(4), whole)),
            ("bad_arguments", lambda: self.send(self.submission(-1), whole)),
            ("bad_arguments", lambda: self.send(self.submission(True), size(1) + b"1")),
            ("bad_arguments", lambda: self.send(control, b"")),
            ("bad_arguments", lambda: self.send(control, whole + whole)),
            ("bad_arguments", lambda: self.send(control, whole + size(0))),
            ("bad_arguments", lambda: self.send(self.submission("MTIzNDU="), whole)),
            ("bad_request", lambda: self.send(control[:-1], b"}" + whole)),
            ("too_large", lambda: self.send(control, b"", Content_Length=huge,
                                            Control_Length=loopback.MAX_BODY + 1)),
        ):
            with self.subTest(code=code):
                self.assertEqual(answer()["error"]["code"], code)
                self.assertEqual(self.standin.submitted, [])

    def test_a_broken_answer_is_lost_and_never_asked_again(self):
        spec = {"kind": "k", "instructions": "", "acceptance": "", "inputs": {"a": 5}, "needs": [],
                "units": None}
        control, whole = dumps({"result": spec}), size(5) + b"12345"
        good = self.answered(control, whole, len(control) + len(whole))
        self.assertEqual(good().inputs, {"a": b"12345"})
        for rest, total in ((whole[:-1], len(whole)), (whole[:-1], len(whole) - 1), (b"", 0),
                            (whole[:4], len(whole)), (whole * 2, 2 * len(whole)),
                            (size(4) + b"1234", 12), (size(10 ** 17) + b"1", 8 + 10 ** 17)):
            with self.subTest(rest=rest, total=total), self.assertRaises(AnswerLost):
                self.answered(control, rest, len(control) + total)()

    def answered(self, control, rest, total):
        """SIMULATED hub: answers `brief` once, with these bytes, then hangs up."""
        def call():
            with socket.create_server(("127.0.0.1", 0)) as listener:
                listener.settimeout(10)

                def run():
                    peer, _ = listener.accept()
                    with peer:
                        peer.settimeout(10)
                        data = b""
                        while not data.endswith(b"}"):
                            data += peer.recv(65536)
                        peer.sendall(f"HTTP/1.0 200 OK\r\nContent-Length: {total}\r\n"
                                     f"Control-Length: {len(control)}\r\n\r\n".encode()
                                     + control + rest)
                    listener.settimeout(0.1)
                    with self.assertRaises(TimeoutError):
                        listener.accept()
                thread = threading.Thread(target=run)
                thread.start()
                try:
                    return LoopbackClient(
                        listener.getsockname()[1], self.token, timeout=5).brief("o", 1)
                finally:
                    thread.join()
        return call


def size(number):
    return number.to_bytes(8, "big")


class Finished:
    """SIMULATED harness: every run is done at once, with `result`."""

    capabilities = Capabilities(start=True, observe=True, recover=True)

    def __init__(self, result):
        self.result, self.jobs = result, []

    def probe(self):
        return Readiness((Check("simulated", True),), EXCHANGE_CAPABILITIES, frozenset())

    def start(self, job):
        self.jobs.append(job)
        return {"run": "r"}

    def lookup(self, job):
        return Lookup(Presence.UNKNOWN)

    def observe(self, job):
        return Observation(Progress.RESULT, self.result)

    def withdraw(self, job):
        return "simulated"


class LargeOrder(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.endpoint, owner = self.folder / "port", new_token()
        self.hub = self.enterContext(
            Hub.create(self.folder / "project.db", "demo", "ana", "ana", owner))
        self.ana = self.hub.access(owner)
        self.planner = self.enroll("planner", "creator")
        self.checker = self.enroll("checker", "reviewer")
        self.laptop = self.enroll("laptop", "worker")
        self.ana.offer_share("s", "laptop", Terms())
        self.ana.consent("s", Terms())

    def enroll(self, actor_id, role):
        code, token = new_token(), new_token()
        self.ana.enroll(actor_id, "ana", [role], code)
        self.hub.join(code, token)
        return ProjectClient(self.endpoint, token)

    def test_25_mib_each_way_from_order_to_approved_result(self):
        given, made = binary("input", SIZE), binary("result", SIZE)
        spec = OrderSpec("k", "Transform it.", inputs={"all.bin": given, "note": b"\x00\r\n"})
        consent.save(self.folder / "consent.json", consent.LocalConsent(
            "ana", (consent.LocalShare("s", "demo", "simulated"),)))
        harness = Finished(made)
        controls, read = [], loopback._Handler._read

        def watched(handler, length):
            controls.append((handler.path, length))
            return read(handler, length)
        self.enterContext(mock.patch.object(loopback._Handler, "_read", watched))

        with serve_project(self.hub, self.endpoint), \
                Journal(self.folder / "runner.db", runner_id="laptop", owner="ana") as journal:
            first = self.planner.create_order("o", spec)
            again = self.planner.create_order("o", spec)
            self.assertEqual((first, first.replayed, again.replayed), (again, False, True))

            runner = Runner(self.laptop, journal, self.folder / "consent.json",
                            {"simulated": harness}, project="demo")
            send = loopback._Handler.send_response

            def lose_submit(handler, *args):  # SIMULATED: the hub acts, its answer is lost
                if handler.path == "/submit":
                    raise ConnectionError
                send(handler, *args)
            with mock.patch.object(loopback._Handler, "send_response", lose_submit):
                self.assertEqual(list(runner.tick().held.values()), ["hub_unreachable:no_answer"])
            self.assertEqual(runner.tick().held, {})
            (attempt,) = journal.attempts("demo")
            self.assertEqual(attempt.state, "settled")
            self.assertEqual([path for path, _ in controls].count("/submit"), 1)
            (job,) = harness.jobs
            self.assertTrue(job.spec == spec)  # not assertEqual, which would print 50 MiB
            self.assertEqual(job.spec.digest, spec.digest)

            with self.assertRaises(Conflict) as caught:
                self.planner.result("o", 1)
            self.assertEqual(caught.exception.code, "not_approved")
            for client in (self.planner, self.laptop):
                with self.assertRaises(Denied):
                    client.submission(attempt.attempt_id)

            packet = self.checker.submission(attempt.attempt_id)
            self.assertTrue(packet.content == made)
            self.assertTrue(packet.spec == spec)
            self.assertEqual((packet.submission.digest, packet.submission.input_digest),
                             (sha256_hex(made), spec.digest))
            args = attempt.attempt_id, 1, packet.submission.digest, "approved"
            self.assertFalse(self.checker.review(*args).replayed)
            self.assertTrue(self.checker.review(*args).replayed)

        with serve_project(self.hub, self.endpoint):  # it stays retrievable
            result = self.planner.result("o", 1)
            self.assertTrue(result.content == made)
            self.assertEqual((result.digest, result.review.digest), (sha256_hex(made),) * 2)
        self.assertLess(max(length for _, length in controls), 1024)
        self.assertEqual([event.kind for event in self.ana.events().events].count(
            "order.created"), 1)

    def test_a_wrong_digest_is_still_the_hubs_refusal(self):
        with serve_project(self.hub, self.endpoint):
            self.planner.create_order("o", OrderSpec("k", "x"))
            offer = self.laptop.offers()[0]
            self.laptop.claim("t", "o", 1, offer.input_digest, "s")
            self.laptop.begin("t")
            content = binary(1, MIB)
            with self.assertRaises(Conflict) as caught:
                self.laptop.submit("t", content, sha256_hex(content[:-1]))
            self.assertEqual(caught.exception.code, "digest_mismatch")
            self.assertEqual(self.planner.order("o").status, "working")
            self.laptop.submit("t", content, sha256_hex(content))


if __name__ == "__main__":
    unittest.main()
