"""The opt-in project endpoint: every non-owner role over real sockets, and the endpoint file."""

import inspect
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from swarm import loopback, project_port
from swarm._loopback_codec import decode, dumps, encode, loads
from swarm.hub import Access, Hub
from swarm.loopback import AnswerLost, NotDelivered, serve
from swarm.project_port import NotThisProject, ProjectClient, serve_project
from swarm.protocol import (
    Actor, Conflict, Denied, Invalid, NotFound, OrderSpec, Policy, RunnerPort, Stale, SwarmError,
    Terms, new_id, new_token, sha256_hex,
)

ROOT = Path(__file__).resolve().parents[1]
ALL_BYTES = bytes(range(256))
SPEC = OrderSpec("k", "Lös ☃ \ud800\r\n", "ok", {"all": ALL_BYTES, "a é": b""}, ("n",), 7)
TERMS = Terms(("k",), ("n",), 4e9, 5, None, 100)
RUNNER = {"offers", "claim", "brief", "begin", "report", "submit", "submission_receipt", "resume"}
PROJECT = {"me", "create_order", "revise", "cancel", "order", "orders", "result", "review_queue",
           "submission", "review", "consent", "withdraw", "shares",
           "request_worker", "launch_status", "cancel_launch",
           "announce", "agents", "create_order_for", "route_order", "order_agents",
           "connector_identity"}


class ProjectCase(unittest.TestCase):
    """Ana owns the project, Ben works and Cy reviews. Principals must differ."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.endpoint = self.folder / "port"
        self.tokens = {"ana": new_token()}
        self.hub = self.enterContext(Hub.create(
            self.folder / "project.db", "demo", "ana", "ana", self.tokens["ana"],
            policy=Policy(separate_principals=True)))
        self.enroll("ana", "planner", "ana", "creator")
        self.enroll("ana", "ben", "ben", "participant")
        self.enroll("ben", "laptop", "ben", "worker")
        self.enroll("ana", "cy", "cy", "reviewer")
        self.direct("ana").offer_share("s", "laptop", TERMS)

    def enroll(self, by, actor_id, principal, *roles):
        code, self.tokens[actor_id] = new_token(), new_token()
        self.direct(by).enroll(actor_id, principal, roles, code)
        self.hub.join(code, self.tokens[actor_id])

    def direct(self, actor_id):
        return self.hub.access(self.tokens[actor_id])

    def client(self, actor_id, **options):
        return ProjectClient(self.endpoint, self.tokens[actor_id], **options)

    def refuses(self, error, code, call, *args):
        with self.assertRaises(error) as caught:
            call(*args)
        self.assertIs(type(caught.exception), error)
        self.assertEqual(caught.exception.code, code)

    def submitted(self, person="ben", device="laptop", share="s"):
        """Take order `o` to review, all of it over the endpoint."""
        self.client(person).consent(share, TERMS)
        self.client("planner").create_order("o", SPEC)
        worker, attempt_id = self.client(device), new_id()
        offer = worker.offers()[0]
        worker.claim(attempt_id, "o", 1, offer.input_digest, share)
        self.assertEqual(worker.brief("o", 1), SPEC)
        worker.begin(attempt_id)
        worker.report(attempt_id, "sent", evidence={"run": "☃"})
        worker.submit(attempt_id, ALL_BYTES, sha256_hex(ALL_BYTES), units=2)
        self.assertEqual(worker.resume().unresolved, ())
        return attempt_id


class Roles(ProjectCase):
    def setUp(self):
        super().setUp()
        self.port = self.enterContext(serve_project(self.hub, self.endpoint))

    def test_surface_is_exactly_the_agreed_one(self):
        public = {name for name, _ in inspect.getmembers(ProjectClient, inspect.isfunction)
                  if not name.startswith("_")}
        self.assertEqual(public, RUNNER | PROJECT)
        self.assertEqual(set(project_port._PROJECT_OPERATIONS), public)
        for name in public:
            wanted = inspect.signature(getattr(RunnerPort if name in RUNNER else Access, name))
            self.assertEqual(inspect.signature(getattr(ProjectClient, name)), wanted)
            self.assertEqual(list(project_port._PROJECT_OPERATIONS[name].params),
                             list(wanted.parameters)[1:])

    def test_every_role_end_to_end(self):
        attempt_id = self.submitted()
        self.assertEqual(self.client("planner").order("o").status, "in_review")
        self.refuses(Conflict, "not_approved", self.client("planner").result, "o", 1)
        reviewer = self.client("cy")
        queue = reviewer.review_queue()
        self.assertEqual([item.attempt_id for item in queue], [attempt_id])
        packet = reviewer.submission(attempt_id)
        self.assertEqual(packet, self.direct("cy").submission(attempt_id))
        self.assertEqual((packet.content, packet.spec.digest), (ALL_BYTES, SPEC.digest))
        args = (attempt_id, 1, packet.submission.digest, "approved", "gut ☃")
        first, again = reviewer.review(*args), reviewer.review(*args)
        self.assertEqual((first, first.replayed, again.replayed), (again, False, True))
        self.refuses(Conflict, "different_request", reviewer.review, *args[:3], "changes")
        self.assertEqual(reviewer.review_queue(), ())
        result = self.client("planner").result("o", 1)
        self.assertEqual(result, self.direct("planner").result("o", 1))
        self.assertEqual((result.content, result.review.note), (ALL_BYTES, "gut ☃"))
        order = self.client("planner").order("o")
        self.assertEqual((order, order.review), (self.direct("planner").order("o"), result.review))

    def test_creator_revises_cancels_and_lists(self):
        planner, direct = self.client("planner"), self.direct("planner")
        self.assertEqual(planner.orders(), ())
        for order_id in ("o", "p"):
            planner.create_order(order_id, SPEC)
        newer = OrderSpec("k", "again", inputs={"all": ALL_BYTES})
        first, again = planner.revise("o", 1, newer), planner.revise("o", 1, newer)
        self.assertEqual((first, first.replayed, again.replayed), (again, False, True))
        self.assertEqual(first.result["revision"], 2)
        self.assertEqual(planner.brief("o", 2), newer)
        self.refuses(Stale, "superseded", planner.revise, "o", 3, newer)
        self.refuses(Conflict, "different_request", planner.revise, "o", 1, SPEC)
        self.assertEqual(planner.cancel("p"), direct.cancel("p"))
        self.refuses(Denied, "cancelled", planner.revise, "p", 1, newer)
        self.assertEqual(planner.orders(), direct.orders())
        self.assertEqual([(o.order_id, o.revision, o.status) for o in planner.orders()],
                         [("o", 2, "open"), ("p", 1, "cancelled")])

    def test_orders_belong_to_their_creator(self):
        self.enroll("ana", "other", "other", "creator")
        self.client("planner").create_order("o", SPEC)
        for name in ("other", "ben", "laptop", "cy"):
            client = self.client(name)
            self.assertEqual(client.orders(), ())
            self.refuses(NotFound, "order", client.revise, "o", 1, SPEC)
            self.refuses(NotFound, "order", client.cancel, "o")
        self.assertEqual(self.direct("planner").order("o").status, "open")

    def test_me_names_each_actor(self):
        for name in ("planner", "ben", "laptop", "cy"):
            me = self.client(name).me()
            self.assertEqual(me, self.direct(name).me())
            self.assertIs(type(me.roles), frozenset)

    def test_participant_consents_and_withdraws(self):
        ben = self.client("ben")
        self.assertIsNone(ben.shares()[0].consented)
        ben.consent("s", TERMS)
        self.assertEqual(ben.shares()[0].consented, TERMS)
        self.assertEqual(ben.shares(), self.direct("ben").shares())
        self.assertEqual(self.client("laptop").shares(), ben.shares())
        self.assertEqual(self.client("cy").shares(), ())
        self.assertEqual(ben.withdraw("s").result, {"share_id": "s", "unresolved": []})
        self.assertEqual(ben.shares()[0].withdrawn_by, "ben")
        self.refuses(Conflict, "different_request", ben.consent, "s", Terms())

    def test_roles_gain_nothing(self):
        self.refuses(Denied, "not_yours", self.client("laptop").consent, "s", TERMS)
        self.refuses(NotFound, "share", self.client("cy").withdraw, "s")
        attempt_id = self.submitted()
        for name in ("planner", "ben", "laptop"):
            self.refuses(Denied, "role_required", self.client(name).review_queue)
            self.refuses(Denied, "role_required", self.client(name).submission, attempt_id)
        for name in ("ben", "laptop", "cy"):
            self.refuses(Denied, "role_required", self.client(name).create_order, "p", SPEC)
            self.refuses(NotFound, "order", self.client(name).result, "o", 1)

    def test_reviewer_with_the_workers_principal_is_refused(self):
        self.enroll("ana", "di", "di", "participant", "reviewer")
        self.enroll("di", "di-desk", "di", "worker")
        self.direct("ana").offer_share("s2", "di-desk", TERMS)
        attempt_id = self.submitted("di", "di-desk", "s2")
        di = self.client("di")
        self.assertEqual(di.review_queue(), ())
        self.refuses(Denied, "same_principal", di.submission, attempt_id)
        self.refuses(Denied, "same_principal", di.review, attempt_id, 1,
                     sha256_hex(ALL_BYTES), "approved")
        self.assertEqual(len(self.client("cy").review_queue()), 1)

    def test_owner_and_strangers_are_refused_everything(self):
        self.tokens["nobody"] = new_token()
        for name, code in (("ana", "owner_not_served"), ("nobody", "unauthenticated")):
            client = self.client(name)
            for call in (client.me, client.offers, client.shares,
                         lambda: client.withdraw("s"), lambda: client.create_order("o", SPEC)):
                self.refuses(Denied, code, call)
        self.assertIsNone(self.direct("ana").shares()[0].withdrawn_by)

    def test_retired_actor_is_refused_at_once(self):
        cy = self.client("cy")
        cy.me()
        self.direct("ana").retire("cy")
        self.refuses(Denied, "unauthenticated", cy.me)

    def test_admin_operations_do_not_exist(self):
        for name in ("enroll", "retire", "policy", "set_policy", "offer_share", "recover",
                     "attempts", "events", "join"):
            self.assertFalse(hasattr(ProjectClient, name))
            status, body = self.client("planner")._exchange(name, b"{}")
            self.assertEqual((status, loads(body)["error"]["code"]), (400, "unknown_operation"))

    def test_malformed_arguments(self):
        planner = self.client("planner")
        spec = encode(OrderSpec, SPEC)
        for body in ({"order_id": "o"}, {"order_id": "o", "spec": {**spec, "extra": 1}},
                     {"order_id": "o", "spec": {**spec, "inputs": {"a": "!!"}}},
                     {"order_id": "o", "spec": {**spec, "kind": "not an id"}}):
            status, answer = planner._exchange("create_order", dumps(body))
            self.assertEqual((status, loads(answer)["error"]["code"]), (400, "bad_arguments"))
        for call in (lambda: planner.create_order("o", {}), lambda: planner.order(1),
                     lambda: self.client("ben").consent("s", None)):
            self.refuses(Invalid, "bad_arguments", call)
        self.refuses(Invalid, "bad_verdict", self.client("cy").review, "x", 1, "a" * 64, "maybe")
        self.refuses(NotFound, "order", planner.order, "o")

    def test_the_runner_endpoint_is_still_only_that(self):
        with serve(self.hub.access) as port:
            other = self.folder / "runner-port"
            other.write_text(str(port))
            planner = ProjectClient(other, self.tokens["planner"])
            self.assertEqual(planner.offers(), ())
            for call in (planner.me, planner.shares, lambda: planner.create_order("o", SPEC)):
                self.refuses(NotFound, "unknown_operation", call)
        self.assertEqual(set(loopback._OPERATIONS), RUNNER)

    def test_the_hub_knows_its_project(self):
        self.assertEqual(self.hub.project_id(), "demo")
        with Hub(self.folder / "project.db") as again:
            self.assertEqual(again.project_id(), "demo")

    def test_a_client_can_name_its_project(self):
        with self.assertRaises(NotDelivered):
            ProjectClient(self.folder / "none", new_token(), project="demo").me()
        named = self.client("planner", project="demo")
        self.assertEqual(named.me(), self.direct("planner").me())
        self.assertFalse(named.create_order("o", SPEC).replayed)
        self.assertEqual(named.brief("o", 1), SPEC)
        self.refuses(NotFound, "order", named.order, "p")  # the hub's own refusals stay
        self.assertTrue(self.client("planner").create_order("o", SPEC).replayed)

    def test_no_operation_reaches_another_project(self):
        wrong = self.client("planner", project="Demo")
        with mock.patch.object(Access, "_commit", side_effect=AssertionError):
            for call in (wrong.me, wrong.orders, wrong.offers, lambda: wrong.cancel("o"),
                         lambda: wrong.create_order("o", SPEC),
                         lambda: wrong.submit("a", bytes(200_000), "a" * 64)):
                self.refuses(NotThisProject, "wrong_project", call)
        self.assertEqual(self.direct("planner").orders(), ())
        # It is no decision about any work, so a runner must not take it for one.
        self.assertFalse(issubclass(NotThisProject, SwarmError))
        wrong._token = new_token()  # a stranger learns nothing about the name
        self.refuses(Denied, "unauthenticated", wrong.me)

    def test_a_project_is_named_exactly(self):
        planner = self.client("planner")
        for path in ("Demo/me", "demo%2Fme", "demo//me", "demo/me/", "demo/demo/me", "demo/",
                     "x/demo/me", "demo/me?x"):
            with self.subTest(path):
                self.assertEqual(planner._exchange(path, b"{}")[0], 400)
        for project in ("", "a/b", "a b", "a\r\nX: y", 1):
            self.refuses(Invalid, "bad_id", lambda: self.client("cy", project=project))
        for number, project in enumerate(("A.b_c:d@e-f", "me", "x" * 128)):
            token = new_token()
            with Hub.create(self.folder / f"{number}.db", project, "o", "o", token) as hub:
                code, token2 = new_token(), new_token()
                hub.access(token).enroll("c", "o", ["creator"], code)
                hub.join(code, token2)
                with self.subTest(project), serve_project(hub, self.folder / "other"):
                    client = ProjectClient(self.folder / "other", token2, project=project)
                    self.assertEqual(client.me().actor_id, "c")

    def test_an_older_hub_cannot_confirm_a_project(self):
        other = self.folder / "older"
        with serve(self.hub.access, _operations=project_port._PROJECT_OPERATIONS) as port:
            other.write_text(str(port))
            client = ProjectClient(other, self.tokens["planner"], project="demo")
            self.refuses(NotThisProject, "project_unconfirmed", client.me)
            self.refuses(NotThisProject, "project_unconfirmed", client.create_order, "o", SPEC)
        self.assertEqual(self.direct("planner").orders(), ())

    def test_a_client_in_another_process(self):
        script = ("import sys\nfrom swarm.project_port import ProjectClient\n"
                  "client = ProjectClient(sys.argv[1], sys.stdin.readline().strip())\n"
                  "print(client.me().actor_id)\n")
        done = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.endpoint)],
            input=self.tokens["cy"] + "\n", capture_output=True, text=True, cwd=ROOT, timeout=60)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "cy\n", ""))


class Endpoint(ProjectCase):
    def test_one_client_outlives_restarts(self):
        client = self.client("planner")
        for order_id in ("o1", "o2"):
            with self.assertRaises(NotDelivered) as caught:
                client.me()
            self.assertEqual(caught.exception.code, "no_endpoint")
            with serve_project(self.hub, self.endpoint) as port:
                self.assertEqual(self.endpoint.read_bytes(), str(port).encode())
                client.create_order(order_id, SPEC)
                self.assertTrue(client.create_order(order_id, SPEC).replayed)
        self.assertEqual([order.order_id for order in self.direct("ana").orders()], ["o1", "o2"])
        self.assertEqual([p.name for p in self.folder.iterdir() if "port" in p.name], [])

    def test_a_file_left_by_a_crash_is_replaced(self):
        with socket.socket() as reserved:  # bound but not listening
            reserved.bind(("127.0.0.1", 0))
            self.endpoint.write_text(str(reserved.getsockname()[1]))
            client = self.client("cy")
            with self.assertRaises(NotDelivered) as caught:
                client.me()
            self.assertEqual(caught.exception.code, "unreachable")
            with serve_project(self.hub, self.endpoint):
                self.assertEqual(client.me().actor_id, "cy")

    def test_unusable_files_are_not_delivered(self):
        client = self.client("cy")
        with mock.patch("http.client.HTTPConnection", side_effect=AssertionError):
            for content in (b"", b"0", b"080", b"65536", b"123456", b"-1", b"+80", b" 80", b"80\n",
                            b"0x50", b"8_0", b"evil", b"\xff\xfe8\x000\x00", "٣٣".encode()):
                self.endpoint.write_bytes(content)
                with self.subTest(content=content), self.assertRaises(NotDelivered) as caught:
                    client.me()
                self.assertEqual(caught.exception.code, "bad_endpoint")
            self.endpoint.unlink()
            self.endpoint.mkdir()
            with self.assertRaises(NotDelivered):
                client.me()

    def test_an_older_server_leaves_a_newer_file_alone(self):
        with serve_project(self.hub, self.endpoint):
            self.endpoint.write_bytes(b"12345")
        self.assertEqual(self.endpoint.read_bytes(), b"12345")

    def test_a_file_that_cannot_be_written_stops_the_server(self):
        before = threading.active_count()
        with self.assertRaises(OSError):
            with serve_project(self.hub, self.folder / "missing" / "port"):
                self.fail("served without an endpoint")
        with mock.patch.object(project_port, "BUSY_WAIT", 0.05), \
                mock.patch("os.replace", side_effect=PermissionError), \
                self.assertRaises(PermissionError):
            with serve_project(self.hub, self.endpoint):
                self.fail("served without an endpoint")
        self.assertEqual(threading.active_count(), before)
        self.assertEqual([p.name for p in self.folder.iterdir() if "port" in p.name], [])

    def test_a_busy_file_is_replaced_once_free(self):
        replace, attempts = os.replace, []

        def busy_twice(source, target):
            attempts.append(target)
            if len(attempts) < 3:
                raise PermissionError
            replace(source, target)
        with mock.patch("os.replace", busy_twice), serve_project(self.hub, self.endpoint):
            self.assertEqual(self.client("cy").me().actor_id, "cy")
        self.assertEqual(len(attempts), 3)

    def test_readers_never_see_part_of_a_file(self):
        seen, stop = [], threading.Event()
        client = self.client("cy")

        def read():
            while not stop.is_set():
                try:
                    seen.append(client._find_port())
                except NotDelivered as error:
                    seen.append(error.code)
        thread = threading.Thread(target=read)
        thread.start()
        try:
            for number in (1, 65535) * 50:
                project_port._publish(self.endpoint, str(number).encode())
        finally:
            stop.set()
            thread.join()
        self.assertLessEqual(set(seen), {1, 65535, "no_endpoint"})

    def test_a_lost_answer_is_never_sent_again(self):
        planner = self.client("planner")
        with serve_project(self.hub, self.endpoint):
            perform, performed = loopback._Handler._perform, []

            def counted(handler):
                performed.append(handler.path)
                return perform(handler)
            with mock.patch.object(loopback._Handler, "_perform", counted), \
                    mock.patch.object(
                        loopback._Handler, "send_response", side_effect=ConnectionError), \
                    self.assertRaises(AnswerLost):
                planner.create_order("o", SPEC)
            self.assertEqual(performed, ["/create_order"])
        with serve_project(self.hub, self.endpoint):
            self.assertEqual(planner.order("o").status, "open")
            self.assertTrue(planner.create_order("o", SPEC).replayed)

    def test_client_construction(self):
        for token in ("", "short", "x" * 40 + "\r\nX: y", None):
            self.refuses(Invalid, "weak_secret", ProjectClient, self.endpoint, token)
        for timeout in (0, -1, True, None):
            with self.assertRaises(Invalid):
                self.client("cy", timeout=timeout)
        self.assertNotIn(self.tokens["cy"], repr(self.client("cy")))


class Codec(unittest.TestCase):
    def test_sets_have_one_spelling(self):
        actor = Actor("a", "p", frozenset({"worker", "creator"}))
        wire = encode(Actor, actor)
        self.assertEqual(wire["roles"], ["creator", "worker"])
        self.assertEqual(decode(Actor, loads(dumps(wire))), actor)
        for roles in (["worker", "creator"], ["worker", "worker"], "worker", [1], [["x"]], None):
            with self.subTest(roles=roles), self.assertRaises(ValueError):
                decode(Actor, {**wire, "roles": roles})
        with self.assertRaises(ValueError):
            encode(Actor, Actor("a", "p", ["worker"]))


if __name__ == "__main__":
    unittest.main()
