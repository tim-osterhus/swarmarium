"""Real hub, loopback, worker and adapters. Only the provider programs are stand-ins."""

import json
import unittest
from unittest import mock

from swarm import OrderSpec, Terms, _native, local_consent, service
from swarm.agents import JOBS, make_model
from swarm.sharing import READ, WRITE
from test_own_and_shared import Case
from test_shared_codex import PROGRAM as CODEX

READ_ONLY, BOTH = (READ,), (READ, WRITE)


class GrantTools(Case, unittest.TestCase):
    role, before, after = "worker", "open", "in_review"

    def shares(self, **grants):
        """Select a different share for each kind, all on the same configured worker."""
        owner = self.actors["owner"]
        allowed = []
        for name, (offered, consented) in grants.items():
            owner.offer_share(name, "worker", Terms(kinds=(name,), capabilities=offered))
            owner.consent(name, Terms(capabilities=consented))
            allowed.append(local_consent.LocalShare(name, "demo", service.HARNESS))
        local_consent.save(self.config.with_name("consent.json"),
                           local_consent.LocalConsent("owner", tuple(allowed)))

    def test_each_send_uses_both_grants_even_when_needs_are_identical(self):
        self.init("--capability", READ, "--capability", WRITE)
        self.shares(offer=(READ_ONLY, BOTH), consent=(BOTH, READ_ONLY), both=(BOTH, BOTH),
                    empty=((), BOTH))
        for kind in ("offer", "consent", "both"):
            self.actors["cal"].create_order(kind, OrderSpec(kind, "Read.", needs=READ_ONLY))
        self.actors["cal"].create_order("empty", OrderSpec("empty", "Read."))
        self.actors["creator"].create_order("own", OrderSpec("empty", "Personal."))
        self.once()
        self.assertDone("offer", "consent", "both", "empty", "own")
        calls = self.assertCalls(home=1, surface=4)["surface"]
        for path in self.surface.glob(f"{JOBS}/*/job.json"):
            kind = json.loads(path.read_bytes())["kind"]
            args, = [c["args"] for c in calls if path.parent.name in c["prompt"]]
            self.assertEqual(args[args.index("--tools") + 1],
                             "Read,Glob,Grep,Edit,Write" if kind == "both" else "Read,Glob,Grep")
            self.assertEqual(args[args.index("--permission-mode") + 1],
                             "acceptEdits" if kind == "both" else "dontAsk")

    def test_a_broad_grant_cannot_add_local_tools(self):
        self.init("--capability", READ)
        self.shares(any=(BOTH, BOTH))
        self.give("cal")
        self.once()
        self.assertDone("cal")
        call, = self.assertCalls(home=0, surface=1)["surface"]
        args = call["args"]
        self.assertEqual(args[args.index("--tools") + 1], "Read,Glob,Grep")

    def test_read_only_share_keeps_personal_writes_on_the_same_worker(self):
        self.init("--capability", READ, "--capability", WRITE, "--worker-share-read-only",
                  "--worker-share-provider", "claude")
        self.order("own", needs=BOTH)
        self.order("read", "cal", needs=READ_ONLY)
        self.order("write", "cal", needs=BOTH)
        self.once()
        self.assertDone("own", "read")
        self.assertWaiting("write")
        call, = self.assertCalls(home=1, surface=1)["surface"]
        args = call["args"]
        self.assertEqual(args[args.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")

    def test_removing_the_shared_folder_leaves_only_personal_work(self):
        self.init("--capability", WRITE, "--worker-share-provider", "claude",
                  "--worker-share-read-only")
        model = json.loads(self.config.read_bytes())["model"]
        options = model["options"]
        with self.assertRaisesRegex(ValueError, "share_read_only"):
            make_model({**options, "share_read_only": 1})
        del options["share"]
        self.edit_config(model=model)
        self.order("own", needs=(WRITE,))
        self.give("cal")
        self.once()
        self.assertDone("own")
        self.assertWaiting("cal")
        self.assertCalls(home=1, surface=0)

    def test_codex_cannot_write_and_recovery_never_sends_again(self):
        self.shared_program.write_text(CODEX)
        self.init("--capability", READ, "--capability", WRITE, "--worker-share-provider",
                  "codex", "--worker-share-executable", self.shared_program,
                  "--worker-model", "my-model", "--worker-effort", "high", provider="codex")
        self.shares(any=(READ_ONLY, BOTH))
        self.give("cal")
        invoke = _native.invoke

        def lost(*args):
            invoke(*args)
            raise RuntimeError("simulated loss of the completed answer")

        with mock.patch.object(_native, "invoke", lost), \
                mock.patch.object(_native, "recover", return_value=None):
            self.once()
        self.assertNotEqual(self.status("cal"), self.after)
        record = self.shared_program.parent / "sent"
        sent = record.read_bytes()
        trace = list(map(json.loads, sent.splitlines()))
        self.assertEqual({t["name"] for t in trace[2]["params"]["dynamicTools"]},
                         {"list_files", "search_files", "read_file"})
        self.assertFalse(trace[6]["result"]["success"])  # direct write_file call
        self.once()
        self.assertDone("cal")
        self.assertFalse((self.surface / "changed").exists())
        self.assertEqual(record.read_bytes(), sent)
