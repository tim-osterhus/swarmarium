"""The creator's commands, against a real hub over a real socket."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarm import creator, loopback
from swarm.hub import Hub
from swarm.loopback import AnswerLost, NotDelivered
from swarm.project_port import _PROJECT_OPERATIONS, ProjectClient, serve_project
from swarm.protocol import OrderSpec, Terms, new_id, new_token, sha256_hex

REPOSITORY = Path(__file__).resolve().parents[1]
ALL_BYTES = bytes(range(256)) + b"\r\n\x1a\n"


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("hub", "creator"):
            (self.root / name).mkdir()
        (self.root / "project.json").write_text('{"project": "any-project", "more": 1}')
        self.tokens = {"ana": new_token()}
        self.hub = self.enterContext(Hub.create(
            self.root / "hub/hub.db", "any-project", "ana", "ana", self.tokens["ana"]))
        for actor, role in (("planner", "creator"), ("other", "creator"), ("desk", "worker"),
                            ("cy", "reviewer")):
            code, self.tokens[actor] = new_token(), new_token()
            self.direct("ana").enroll(actor, "ana", [role], code)
            self.hub.join(code, self.tokens[actor])
        self.direct("ana").offer_share("s", "desk", Terms(capabilities=("web",)))
        self.direct("ana").consent("s", Terms(capabilities=("web",)))
        self.token_file = self.root / "creator/token"
        self.token_file.write_text(self.tokens["planner"] + "\n")
        self.output = self.root / "answer.bin"

    def direct(self, actor):
        return self.hub.access(self.tokens[actor])

    def serve(self):
        return self.enterContext(serve_project(self.hub, self.root / "hub/port"))

    def raw(self, name, *args, root=None, stdin=b""):
        parser = argparse.ArgumentParser()
        creator.add_commands(parser.add_subparsers(required=True))
        parsed = parser.parse_args([name, str(root or self.root), *map(str, args)])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("sys.stdin", mock.Mock(buffer=io.BytesIO(stdin))):
            code = parsed.func(parsed)
        for token in self.tokens.values():
            self.assertNotIn(token, out.getvalue() + err.getvalue())
        self.assertIs(type(code), int)
        return code, out.getvalue(), err.getvalue()

    def run_json(self, name, *args, **options):
        code, out, err = self.raw(name, *args, "--json", **options)
        self.assertEqual(err, "")
        return code, json.loads(out)

    def done(self, name, *args, **options):
        code, found = self.run_json(name, *args, **options)
        self.assertEqual((code, found.get("error")), (0, None), found)
        return found

    def fails(self, code, error, name, *args, **options):
        found_code, found = self.run_json(name, *args, **options)
        self.assertEqual((found_code, found.get("error")), (code, error), found)
        self.assertTrue(found["reason"] and found["next"])
        return found

    def begin(self, order_id):
        desk, attempt_id = self.direct("desk"), new_id()
        offer = next(offer for offer in desk.offers() if offer.order_id == order_id)
        desk.claim(attempt_id, order_id, offer.revision, offer.input_digest, "s")
        desk.begin(attempt_id)
        return attempt_id

    def review(self, order_id, verdict="approved", note="", content=ALL_BYTES):
        attempt_id = self.begin(order_id)
        self.direct("desk").submit(attempt_id, content, sha256_hex(content))
        revision = self.direct("planner").order(order_id).revision
        self.direct("cy").review(attempt_id, revision, sha256_hex(content), verdict, note)
        return attempt_id


class Orders(Case):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_defaults_need_only_instructions(self):
        found = self.done("order", "Say hello.")
        self.assertEqual((found["project"], found["kind"], found["revision"]),
                         ("any-project", "task", 1))
        self.assertEqual(self.direct("planner").brief(found["order"], 1),
                         OrderSpec("task", "Say hello."))
        self.assertNotEqual(self.done("order", "Say hello.")["order"], found["order"])
        self.assertEqual(len(self.done("orders")["orders"]), 2)

    def test_everything_reaches_the_hub_exactly(self):
        (self.root / "a.bin").write_bytes(ALL_BYTES)
        (self.root / "x=y.txt").write_bytes(b"")
        text = "Lös ☃\r\n\"quoted\" $x\n"
        self.done("order", "-", "--id", "o", "--kind", "any.kind", "--acceptance", "ok ☃",
                  "--input", self.root / "a.bin", "--input", f"b c={self.root / 'a.bin'}",
                  "--input", self.root / "x=y.txt", "--need", "web", "--need", "shell",
                  "--units", 3, stdin=text.encode())
        self.assertEqual(self.direct("planner").brief("o", 1), OrderSpec(
            "any.kind", text, "ok ☃", {"a.bin": ALL_BYTES, "b c": ALL_BYTES, "x=y.txt": b""},
            ("shell", "web"), 3))

    def test_what_cannot_be_sent(self):
        file = self.root / "a"
        file.write_bytes(b"a")
        self.fails(2, "input_unreadable", "order", "x", "--input", self.root / "missing")
        self.fails(2, "input_unreadable", "order", "x", "--input", self.root)
        self.fails(2, "same_input_name", "order", "x", "--input", file, "--input", file)
        self.fails(2, "no_instructions", "order", "-")
        self.fails(2, "bad_instructions", "order", "-", stdin=b"\xff\xfe")
        self.fails(2, "bad_id", "order", "x", "--id", "not an id")
        self.fails(2, "bad_id", "order", "x", "--kind", "not a kind")
        self.assertEqual(self.done("orders")["orders"], [])

    def test_the_same_id(self):
        self.done("order", "x", "--id", "o")
        self.assertTrue(self.done("order", "x", "--id", "o")["already_recorded"])
        self.fails(2, "different_request", "order", "y", "--id", "o")
        self.direct("other").create_order("theirs", OrderSpec("k", "x"))
        self.fails(2, "id_taken", "order", "x", "--id", "theirs")
        self.assertEqual([item["order"] for item in self.done("orders")["orders"]], ["o"])
        for name, *rest in (("status",), ("cancel",), ("revise", "x", "--revision", 1),
                            ("result", "--output", self.output)):
            self.fails(2, "order", name, "theirs", *rest)

    def test_revise_keeps_what_is_left_out(self):
        file = self.root / "new"
        file.write_bytes(b"new")
        old = OrderSpec("k", "one", "good", {"a": ALL_BYTES}, ("web",), 4)
        self.direct("planner").create_order("o", old)
        brief = self.direct("planner").brief
        self.assertEqual(self.done("revise", "o", "two", "--revision", 1)["revision"], 2)
        self.assertEqual(brief("o", 2),
                         OrderSpec("k", "two", "good", {"a": ALL_BYTES}, ("web",), 4))
        self.done("revise", "o", "-", "--revision", 2, "--kind", "z", "--acceptance", "",
                  "--input", file, "--need", "shell", "--units", 0, stdin=b"three")
        self.assertEqual(brief("o", 3), OrderSpec("z", "three", "", {"new": b"new"}, ("shell",), 0))
        self.done("revise", "o", "four", "--revision", 3, "--no-inputs", "--no-needs")
        self.assertEqual(brief("o", 4), OrderSpec("z", "four", units=0))
        self.fails(2, "different_request", "revise", "o", "five", "--revision", 3)
        self.fails(2, "revision", "revise", "o", "five", "--revision", 9)

    def test_cancel(self):
        self.done("order", "x", "--id", "o")
        self.assertEqual(self.done("cancel", "o")["status"], "cancelled")
        self.assertTrue(self.done("cancel", "o")["already_recorded"])
        self.assertEqual(self.done("status", "o")["next"], "Nothing more happens here.")
        self.fails(2, "cancelled", "revise", "o", "y", "--revision", 1)
        self.done("order", "x", "--id", "p")
        self.review("p")
        self.assertIn("swarm result", self.fails(2, "already_approved", "cancel", "p")["next"])


class Results(Case):
    def setUp(self):
        super().setUp()
        self.serve()
        self.done("order", "x", "--id", "o")

    def publish_after(self, content):
        """Let another read put `content` at the output just before this one publishes."""
        name = "rename" if os.name == "nt" else "link"
        publish = getattr(os, name)

        def raced(part, path):
            self.assertEqual(Path(part).read_bytes(), ALL_BYTES)
            self.assertFalse(self.output.exists())
            self.output.write_bytes(content)
            self.winner = self.output.stat()
            return publish(part, path)

        return mock.patch(f"os.{name}", side_effect=raced)

    def assert_winner_kept(self, content):
        self.assertEqual(self.output.read_bytes(), content)
        found = self.output.stat()
        self.assertEqual((found.st_ino, found.st_mtime_ns),
                         (self.winner.st_ino, self.winner.st_mtime_ns))
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_the_same_bytes_published_first_are_kept(self):
        self.review("o")
        with self.publish_after(ALL_BYTES) as publish:
            found = self.done("result", "o", "--output", self.output)
        publish.assert_called_once()
        self.assertIn("already there", found["reason"])
        self.assert_winner_kept(ALL_BYTES)

    def test_other_bytes_published_first_are_kept(self):
        self.review("o")
        for content in (b"mine", bytes(len(ALL_BYTES))):  # another size, and the same size
            with self.subTest(size=len(content)):
                self.output.unlink(missing_ok=True)
                with self.publish_after(content) as publish:
                    self.fails(2, "output_exists", "result", "o", "--output", self.output)
                publish.assert_called_once()
                self.assert_winner_kept(content)

    def test_the_same_bytes_that_appear_during_the_first_check_are_kept(self):
        self.review("o")
        lexists = os.path.lexists

        def raced(path):
            if Path(path) == self.output:
                self.output.write_bytes(ALL_BYTES)
                self.winner = self.output.stat()
            return lexists(path)

        with mock.patch("os.path.lexists", side_effect=raced):
            found = self.done("result", "o", "--output", self.output)
        self.assertIn("already there", found["reason"])
        self.assert_winner_kept(ALL_BYTES)

    def test_a_temporary_file_of_another_is_kept(self):
        self.review("o")
        part = self.root / ".swarm-taken.part"
        part.write_bytes(b"theirs")
        with mock.patch("swarm.creator.new_id", return_value="taken"):
            self.fails(2, "output_not_written", "result", "o", "--output", self.output)
            self.assertFalse(self.output.exists())
            self.output.write_bytes(b"mine")
            self.fails(2, "output_not_written", "result", "o", "--output", self.output,
                       "--overwrite")
        self.assertEqual(self.output.read_bytes(), b"mine")
        self.assertEqual(part.read_bytes(), b"theirs")

    def check_reused_part(self, name, *options):
        move = getattr(os, name)

        def move_then_reuse(part, path):
            move(part, path)
            with open(part, "xb") as other:
                other.write(b"theirs")

        with mock.patch(f"os.{name}", side_effect=move_then_reuse) as publish:
            self.done("result", "o", "--output", self.output, *options)
        publish.assert_called_once()
        part, _ = publish.call_args.args
        self.assertEqual(self.output.read_bytes(), ALL_BYTES)
        self.assertEqual(part.read_bytes(), b"theirs")

    def test_a_part_reused_after_replace_is_kept(self):
        self.review("o")
        self.output.write_bytes(b"mine")
        self.check_reused_part("replace", "--overwrite")

    @unittest.skipUnless(os.name == "nt", "only Windows publishes with rename")
    def test_a_part_reused_after_rename_is_kept(self):
        self.review("o")
        self.check_reused_part("rename")

    def test_exact_approved_bytes(self):
        attempt_id = self.review("o", note="gut ☃")
        found = self.done("result", "o", "--output", self.output, "--revision", 1)
        self.assertEqual(self.output.read_bytes(), ALL_BYTES)
        self.assertEqual(
            (found["approved_digest"], found["bytes"], found["attempt"], found["note"]),
            (sha256_hex(ALL_BYTES), len(ALL_BYTES), attempt_id, "gut ☃"))
        self.assertEqual(self.done("status", "o")["approved_digest"], sha256_hex(ALL_BYTES))
        self.assertIn("already there", self.done("result", "o", "--output", self.output)["reason"])

    def test_large_binary(self):
        content = os.urandom(1024) * 4096
        self.review("o", content=content)
        self.done("result", "o", "--output", self.output)
        self.assertEqual(self.output.read_bytes(), content)

    def test_other_files_are_safe(self):
        self.review("o")
        self.output.write_bytes(b"mine")
        self.fails(2, "output_exists", "result", "o", "--output", self.output)
        self.assertEqual(self.output.read_bytes(), b"mine")
        for name in ("replace", "fsync"):
            with mock.patch(f"os.{name}", side_effect=PermissionError(13, "no")):
                self.fails(2, "output_not_written", "result", "o", "--output", self.output,
                           "--overwrite")
            self.assertEqual(self.output.read_bytes(), b"mine")
        self.done("result", "o", "--output", self.output, "--overwrite")
        self.assertEqual(self.output.read_bytes(), ALL_BYTES)
        self.fails(2, "output_not_written", "result", "o", "--output", self.root / "no/where")
        self.fails(2, "output_exists", "result", "o", "--output", self.root / "hub")
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_a_file_that_appears_meanwhile_is_kept(self):
        self.review("o")
        self.output.write_bytes(b"mine")
        with mock.patch("os.path.lexists", return_value=False):
            self.fails(2, "output_exists", "result", "o", "--output", self.output)
        self.assertEqual(self.output.read_bytes(), b"mine")

    def test_bytes_that_were_not_approved_are_not_written(self):
        self.review("o")
        real = ProjectClient.result

        def changed(client, *args):
            found = real(client, *args)
            object.__setattr__(found, "content", b"other")
            return found
        with mock.patch.object(ProjectClient, "result", changed):
            self.fails(2, "corrupt", "result", "o", "--output", self.output)
        self.assertFalse(self.output.exists())

    def test_no_result_yet(self):
        found = self.fails(3, "not_approved", "result", "o", "--output", self.output)
        self.assertEqual(found["status"], "open")
        self.review("o", "changes", "shorter")
        found = self.fails(3, "not_approved", "result", "o", "--output", self.output)
        self.assertEqual((found["status"], found["note"], found["approved_digest"]),
                         ("changes", "shorter", None))
        self.done("revise", "o", "y", "--revision", 1)
        self.fails(2, "superseded", "result", "o", "--output", self.output, "--revision", 1)
        self.assertFalse(self.output.exists())


class Statuses(Case):
    def setUp(self):
        super().setUp()
        self.serve()
        self.done("order", "x", "--id", "o")

    def check(self, status, *words, without="swarm revise"):
        found = self.done("status", "o")
        self.assertEqual(found["status"], status)
        for word in words:
            self.assertIn(word, found["next"])
        self.assertNotIn(without, found["next"])
        return found

    def test_waiting(self):
        self.check("open", "Wait", "task")
        attempt_id = self.begin("o")
        self.check("working", attempt_id)
        self.direct("desk").submit(attempt_id, b"", sha256_hex(b""))
        self.check("in_review", "reviewer")

    def test_uncertain_is_never_ordered_again(self):
        attempt_id = self.begin("o")
        self.direct("desk").report(attempt_id, "uncertain")
        self.check("uncertain", attempt_id, "Do not order the same work again")
        self.done("cancel", "o")
        self.check("cancelled", attempt_id, "Before you order the same work again")

    def test_withheld_is_recovered(self):
        attempt_id = self.begin("o")
        self.direct("ana").withdraw("s")
        self.direct("desk").report(attempt_id, "finished", digest=sha256_hex(b"x"))
        self.check("withheld", attempt_id, "recover", "Do not order the same work again")

    def test_failed_and_changes_are_revised(self):
        attempt_id = self.begin("o")
        self.direct("desk").report(attempt_id, "failed")
        self.check("failed", attempt_id, "swarm revise", "--revision 1", without="Wait")
        self.done("revise", "o", "y", "--revision", 1)
        self.review("o", "changes", "shorter")
        found = self.check("changes", "swarm revise", "--revision 2", without="Wait")
        self.assertEqual((found["note"], found["reviewer"]), ("shorter", "cy"))

    def test_wait(self):
        with mock.patch.object(creator, "POLL", 0.01):
            self.fails(3, "still_waiting", "status", "o", "--wait", 0.05)
            thread = threading.Timer(0.1, self.review, ("o",))
            thread.start()
            self.addCleanup(thread.join)
            self.done("result", "o", "--output", self.output, "--wait", 30)
        self.assertEqual(self.output.read_bytes(), ALL_BYTES)

    def test_wait_outlives_a_restart_and_ends_on_a_refusal(self):
        real, answers = ProjectClient.order, [NotDelivered("unreachable"), AnswerLost("no_answer")]
        attempt_id = self.begin("o")
        self.direct("desk").report(attempt_id, "uncertain")

        def flaky(client, order_id):
            if answers:
                raise answers.pop()
            return real(client, order_id)
        with mock.patch.object(ProjectClient, "order", flaky), \
                mock.patch.object(creator, "POLL", 0.01):
            self.assertEqual(self.done("status", "o", "--wait", 30)["status"], "uncertain")
            started = time.monotonic()
            self.fails(2, "order", "status", "missing", "--wait", 30)
        self.assertLess(time.monotonic() - started, 10)

    def test_text_cannot_control_the_terminal(self):
        self.review("o", "changes", "one\r\ntwo\x1b[2J\u202e ☃")
        code, out, err = self.raw("status", "o")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("note: one\n  two\\x1b[2J\\u202e ☃\n", out)
        code, out, err = self.raw("result", "o", "--output", self.output)
        self.assertEqual((code, out), (3, ""))
        self.assertIn("error: not_approved\n", err)
        self.assertIn("o  revision 1  task  changes\n", self.raw("orders")[1])


class LostAnswers(Case):
    def setUp(self):
        super().setUp()
        self.serve()

    @contextlib.contextmanager
    def losing(self, *operations):
        """The hub does all of it, and the answers to `operations` never arrive."""
        real, self.sent = loopback._Handler.send_response, []

        def send(handler, *args):
            operation = handler.path.removeprefix("/any-project/")
            self.sent.append(operation)
            if operation in operations:
                raise ConnectionError
            real(handler, *args)
        with mock.patch.object(loopback._Handler, "send_response", send):
            yield

    def test_a_change_that_the_hub_has_is_done(self):
        for operation, args in (
            ("create_order", ("order", "x", "--id", "o")),
            ("revise", ("revise", "o", "y", "--revision", 1)),
            ("cancel", ("cancel", "o")),
        ):
            with self.subTest(operation), self.losing(operation):
                self.done(*args)
                self.assertEqual(self.sent.count(operation), 1)
        self.assertEqual(self.direct("planner").order("o").revision, 2)

    def test_otherwise_it_is_unknown_and_never_repeated(self):
        for operation, args in (
            ("create_order", ("order", "x", "--id", "o")),
            ("revise", ("revise", "o", "y", "--revision", 1)),
            ("cancel", ("cancel", "o")),
        ):
            with self.subTest(operation), self.losing(operation, "order"):
                found = self.fails(3, "outcome_unknown", *args)
                self.assertEqual(self.sent.count(operation), 1)
            self.assertEqual(found["order"], "o")
            self.assertIn("Do not send it again", found["next"])
            self.assertIn("swarm status", found["next"])

    def test_a_change_the_hub_does_not_show_is_unknown(self):
        self.done("order", "x", "--id", "o")
        for name, args in (("create_order", ("order", "x", "--id", "p")),
                           ("create_order", ("order", "other", "--id", "o")),
                           ("revise", ("revise", "o", "y", "--revision", 1)),
                           ("cancel", ("cancel", "o"))):
            for error in (AnswerLost("no_answer"), KeyboardInterrupt()):
                with mock.patch.object(ProjectClient, name, side_effect=error):
                    self.fails(3, "outcome_unknown", *args)

    def test_a_generated_id_is_told(self):
        with self.losing("create_order", "order"):
            found = self.fails(3, "outcome_unknown", "order", "x")
        self.assertEqual(self.done("status", found["order"])["status"], "open")

    def test_a_lost_answer_to_a_question(self):
        self.done("order", "x", "--id", "o")
        with self.losing("me"):
            self.fails(3, "no_answer", "order", "x")
        with self.losing("brief"):
            self.fails(3, "no_answer", "revise", "o", "y", "--revision", 1)
        self.assertEqual([item["revision"] for item in self.done("orders")["orders"]], [1])


class BoundCase(Case):
    def binding(self, **changes):
        folder = self.root / "else where"
        folder.mkdir(exist_ok=True)
        (folder / "my token").write_text(self.tokens["planner"])
        body = {"project": "any-project", "endpoint": "../hub/port", "token_file": "my token",
                "actor": "planner", **changes}
        file = folder / "creator.json"
        file.write_text(json.dumps({k: v for k, v in body.items() if v is not None}), "utf-8-sig")
        return file


class Bindings(BoundCase):
    def test_a_file_of_its_own(self):
        self.serve()
        file = self.binding()
        self.token_file.unlink()
        (self.root / "project.json").unlink()
        found = self.done("order", "x", "--id", "o", root=file)
        self.assertIn(f'"{file}"', found["next"])
        self.assertEqual(len(self.done("orders", root=file)["orders"]), 1)

    def test_a_file_that_is_not_right(self):
        self.serve()
        for changes in ({"actor": None}, {"actor": "a b"}, {"kind": "x"}, {"endpoint": ""},
                        {"token_file": 1}, {"project": None}):
            with self.subTest(changes):
                self.fails(2, "bad_project_file", "orders", root=self.binding(**changes))
        self.fails(2, "wrong_actor", "order", "x", root=self.binding(actor="other"))
        self.fails(2, "bad_token_file", "orders", root=self.binding(token_file="gone"))
        self.fails(2, "project_unreadable", "orders", root=self.root / "gone")
        for text in ("[]", "{", '{"project": "a", "project": "b"}', "{}"):
            (self.root / "project.json").write_text(text)
            self.fails(2, "bad_project_file", "orders")
        self.assertEqual(self.direct("planner").orders(), ())

    def test_only_the_creators_token_works(self):
        self.serve()
        self.tokens["stranger"] = new_token()
        for name, error in (("ana", "owner_not_served"), ("desk", "wrong_role"),
                            ("cy", "wrong_role"), ("stranger", "unauthenticated")):
            self.token_file.write_text(self.tokens[name])
            self.fails(2, error, "order", "x")
        self.token_file.write_text("short")
        self.fails(2, "bad_token_file", "order", "x")

    def test_no_hub(self):
        found = self.fails(3, "hub_unreachable", "order", "x")
        self.assertIn("never saw", found["reason"])

    def test_no_database_or_other_role_is_needed(self):
        """In another process, with only the endpoint, the token and the project's name."""
        self.serve()
        script = ("import argparse, sys\nfrom swarm.creator import add_commands\n"
                  "parser = argparse.ArgumentParser()\nadd_commands(parser.add_subparsers())\n"
                  "args = parser.parse_args()\nsys.exit(args.func(args))\n")
        with tempfile.TemporaryDirectory() as folder:
            for name in ("project.json", "hub/port", "creator/token"):
                (Path(folder) / name).parent.mkdir(exist_ok=True)
                (Path(folder) / name).write_bytes((self.root / name).read_bytes())
            done = subprocess.run(
                [sys.executable, "-B", "-c", script, "order", folder, "-", "--id", "o"],
                input="Lös ☃".encode(), capture_output=True, cwd=REPOSITORY, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertIn(b"order: o", done.stdout)
        self.assertEqual(self.direct("planner").brief("o", 1).instructions, "Lös ☃")


class OtherProjects(BoundCase):
    """The endpoint, the actor and the token all work, but for another project."""

    def commands(self):
        return (("order", "x", "--id", "new"), ("revise", "o", "y", "--revision", 1),
                ("cancel", "o"), ("orders",), ("status", "o"), ("status", "o", "--wait", 0.01),
                ("result", "approved", "--output", self.output))

    def found(self, hub):
        ana = hub.access(self.tokens["ana"])
        return ana.orders(), ana.events()

    def prepare(self):
        """Something for each command to act on, had it been let through."""
        for order_id in ("o", "approved"):
            self.direct("planner").create_order(order_id, OrderSpec("task", "x"))
        self.review("approved")

    def microscopy(self):
        """Another project, where the same actor has the same token and the same orders."""
        folder = self.root / "microscopy"
        folder.mkdir()
        hub = self.enterContext(Hub.create(
            folder / "hub.db", "microscopy", "ana", "ana", self.tokens["ana"]))
        code = new_token()
        hub.access(self.tokens["ana"]).enroll("planner", "ana", ["creator"], code)
        hub.join(code, self.tokens["planner"])
        for order_id in ("o", "approved"):
            hub.access(self.tokens["planner"]).create_order(order_id, OrderSpec("task", "x"))
        self.enterContext(serve_project(hub, folder / "port"))
        return hub, (folder / "port").read_bytes()

    def test_a_wrong_name_is_refused_by_every_command(self):
        self.serve()
        self.prepare()
        before = self.found(self.hub)
        file = self.binding(project="mislabelled")
        for command in self.commands():
            with self.subTest(command):
                found = self.fails(2, "wrong_project", *command, root=file)
                self.assertEqual(found.keys(), {"project", "error", "reason", "next"})
                self.assertNotIn("any-project", json.dumps(found))
        self.assertEqual(self.found(self.hub), before)
        self.assertFalse(self.output.exists())
        (self.root / "project.json").write_text('{"project": "mislabelled"}')
        self.fails(2, "wrong_project", "order", "x")  # and so for a project's folder
        self.assertEqual(self.found(self.hub), before)

    def test_the_right_name_still_reads_everything_back(self):
        self.serve()
        self.prepare()
        file = self.binding()
        self.assertEqual(self.done("order", "x", "--id", "new", root=file)["project"],
                         "any-project")
        self.assertEqual(self.done("status", "new", root=file)["status"], "open")
        self.done("revise", "o", "y", "--revision", 1, root=file)
        self.done("cancel", "o", root=file)
        self.done("result", "approved", "--output", self.output, root=file)
        self.assertEqual(self.output.read_bytes(), ALL_BYTES)

    def test_an_endpoint_that_changes_after_the_check_reroutes_nothing(self):
        self.serve()
        self.prepare()
        other, port = self.microscopy()
        endpoint, real = self.root / "hub/port", ProjectClient.me
        original = endpoint.read_bytes()
        before = self.found(self.hub), self.found(other)

        def me(client):
            found = real(client)
            endpoint.write_bytes(port)  # the other project's hub answers from here on
            return found
        for command in self.commands():
            with self.subTest(command), mock.patch.object(ProjectClient, "me", me):
                self.fails(2, "wrong_project", *command)
            self.assertEqual(endpoint.read_bytes(), port)
            endpoint.write_bytes(original)
        self.assertEqual((self.found(self.hub), self.found(other)), before)
        self.assertFalse(self.output.exists())

    def test_another_project_cannot_settle_a_lost_answer(self):
        """It has an order that looks just like it, and that says nothing about this one."""
        self.serve()
        _, port = self.microscopy()

        def lost(client, *args):
            (self.root / "hub/port").write_bytes(port)
            raise AnswerLost("no_answer")
        with mock.patch.object(ProjectClient, "create_order", lost):
            self.fails(3, "outcome_unknown", "order", "x", "--id", "o")

    def test_a_hub_that_cannot_tell_is_not_used(self):
        """An older hub knows only the paths without a project."""
        with loopback.serve(self.hub.access, _operations=_PROJECT_OPERATIONS) as port:
            (self.root / "hub/port").write_text(str(port))
            self.fails(2, "project_unconfirmed", "order", "x")
        self.assertEqual(self.direct("planner").orders(), ())


if __name__ == "__main__":
    unittest.main()
