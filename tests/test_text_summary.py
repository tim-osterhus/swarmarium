"""Offline replay of the 0.179.0 completion shape, using synthetic content."""

from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time
import unittest
from unittest.mock import patch
from uuid import uuid4

from swarmarium.codex_activation import Hold
from swarmarium.text_stream import TurnStream

USAGE = dict(
    inputTokens=91,
    outputTokens=5,
    totalTokens=96,
    cachedInputTokens=0,
    cacheWriteInputTokens=0,
    reasoningOutputTokens=0,
)
FINAL = dict(type="agentMessage", id="f", phase="final_answer", text="Done.\n島")


class CompletionTest(unittest.TestCase):
    def setUp(self):
        stream = self.stream = TurnStream()
        stream.bind(str(uuid4()))
        inputs = [dict(type="text", text="Check this.", text_elements=[])]
        stream.begin(str(uuid4()), inputs)
        self.user = dict(
            type="userMessage", id="u", clientId=stream.request, content=inputs
        )
        self.run = dict(id=str(uuid4()), status="inProgress")
        stream("turn/started", dict(threadId=stream.thread, turn=self.run))
        self.ids = dict(threadId=stream.thread, turnId=stream.turn)

    def item(self, item):
        self.stream("item/started", dict(self.ids, item=item))
        if item["type"] == "agentMessage":
            self.stream(
                "item/agentMessage/delta",
                dict(self.ids, itemId=item["id"], delta=item["text"]),
            )
        self.stream("item/completed", dict(self.ids, item=item))

    def complete(self, *, thread=None, **changes):
        self.stream(
            "thread/tokenUsage/updated",
            dict(self.ids, tokenUsage=dict(total=USAGE, last=USAGE)),
        )
        turn = dict(
            id=self.stream.turn,
            rootTurnId=self.stream.turn,
            status="completed",
            error=None,
            itemsView="summary",
            items=[FINAL],
        )
        turn.update(changes)
        self.stream(
            "turn/completed", dict(threadId=thread or self.stream.thread, turn=turn)
        )
        # Notifications may race ahead of the turn/start reply.
        self.stream.accepted(dict(turn=self.run))
        return self.stream.finish()

    def test_final_only_summary(self):
        self.item(self.user)
        self.item(FINAL)
        self.assertEqual(
            self.complete(),
            (
                FINAL["text"],
                {
                    "items": [["userMessage", "u"], ["agentMessage", "f"]],
                    "usage": USAGE,
                },
            ),
        )

    def test_full(self):
        self.item(self.user)
        self.item(FINAL)
        self.assertEqual(
            self.complete(itemsView="full", items=[self.user, FINAL])[0], FINAL["text"]
        )

    def test_omitted_items(self):
        self.item(self.user)
        self.item(FINAL)
        self.stream.accepted(dict(turn=self.run))
        self.stream(
            "turn/completed",
            dict(
                threadId=self.stream.thread,
                turn=dict(self.run, status="completed", itemsView="summary"),
            ),
        )
        with self.assertRaisesRegex(Hold, "native_meter_missing"):
            self.stream.finish()
        self.stream(
            "thread/tokenUsage/updated",
            dict(self.ids, tokenUsage=dict(total=USAGE, last=USAGE)),
        )
        self.assertEqual(self.stream.finish()[0], FINAL["text"])

    def test_partial_summary_preserves_progress(self):
        progress = dict(FINAL, id="p", phase="commentary", text="Reading")
        self.item(self.user)
        self.item(dict(type="reasoning", id="r"))
        self.item(progress)
        self.item(FINAL)
        with self.assertRaises(Hold):
            self.complete(items=[dict(progress, text="Different"), FINAL])
        answer, facts = self.complete(items=[progress, FINAL])
        self.assertEqual(answer, FINAL["text"])
        self.assertEqual([key for _, key in facts["items"]], ["u", "r", "p", "f"])

    def test_summary_cannot_supply_missing_final(self):
        self.item(self.user)
        with self.assertRaises(Hold):
            self.complete()
        self.stream("item/started", dict(self.ids, item=FINAL))
        with self.assertRaises(Hold):
            self.complete()

    def test_wrong_streamed_input(self):
        for change in (dict(clientId=str(uuid4())), dict(content=[])):
            with self.assertRaises(Hold):
                self.item(dict(self.user, **change))

    def test_wrong_streamed_delta(self):
        self.item(self.user)
        self.stream("item/started", dict(self.ids, item=FINAL))
        self.stream(
            "item/agentMessage/delta",
            dict(self.ids, itemId=FINAL["id"], delta="Different"),
        )
        with self.assertRaises(Hold):
            self.stream("item/completed", dict(self.ids, item=FINAL))

    def test_wrong_start_reply(self):
        self.item(self.user)
        self.item(FINAL)
        self.run = dict(self.run, id=str(uuid4()))
        with self.assertRaises(Hold):
            self.complete()
        with self.assertRaises(Hold):
            self.stream.finish()

    def test_contradictions_hold(self):
        self.item(self.user)
        self.item(FINAL)
        for change in (
            dict(thread=str(uuid4())),
            dict(id=str(uuid4())),
            dict(rootTurnId=str(uuid4())),
            dict(items=[dict(FINAL, text=FINAL["text"] + " ")]),
            dict(items=[dict(FINAL, phase="commentary")]),
            dict(items=[dict(FINAL, id="other")]),
            dict(items=[dict(FINAL, type="commandExecution")]),
            dict(items=[dict(self.user, clientId=str(uuid4())), FINAL]),
            dict(items=[dict(self.user, content=[]), FINAL]),
            dict(items=[FINAL, self.user]),
            dict(items=[FINAL, FINAL]),
            dict(itemsView="full"),
            dict(itemsView="other"),
            dict(items=None),
            dict(truncated=True),
            dict(textTruncated=True),
            dict(status="failed"),
        ):
            with self.subTest(change=change), self.assertRaises(Hold):
                self.complete(**change)
            self.assertFalse(self.stream.ended)


class WorkerTest(unittest.TestCase):
    def test_one_exact_result_no_resend(self):
        self.check_worker("summary")

    def test_contradictory_result_no_resend(self):
        self.check_worker("changed-summary")

    def check_worker(self, shape):
        # Exercise the real pipe reader with only the supplied synthetic JSONL peer.
        from swarmarium import owner_agent, provision, text_codex, text_policy
        from swarmarium.models import canonical_json, hash_request
        from tests.text_cli import opened

        with (
            TemporaryDirectory() as tmp,
            chdir(tmp),
            patch.object(provision, "MODE", "simulation"),
            patch.object(text_codex, "opened", opened),
        ):
            Path("fault").write_text(shape)
            fields = dict(
                title="Example", description="Check label", payload=dict(tag="sample")
            )
            p = provision.commission(
                invitation=dict(
                    installation_id="fixture", project_id="lab", member_id="worker"
                ),
                proof=text_codex.check_host()["proof"],
                verified_sha256="a" * 64,
                fields=fields,
                creator_member="creator",
                creator_grant_id="example",
                request_owner="one",
                worker_owner="two",
                until_ms=int(time() * 1000) + 30000,
            )["profile"]
            worker = provision.TextWorker(p)
            context = dict(
                profile=owner_agent.profile(p),
                request=uuid4().hex,
                input_sha256=hash_request(fields),
                project_id=p["project_id"],
                installation_id=p["installation_id"],
                context_sha256=p["context_sha256"],
            )

            def run(ctx):
                return worker.run(
                    p,
                    ctx,
                    canonical_json(fields),
                    lambda *args: None,
                    lambda: None,
                    monotonic() + 10,
                )

            with self.assertRaisesRegex(Hold, "wrong_input"):
                run(dict(context, project_id="unrelated"))
            if shape == "summary":
                answer, receipt = run(context)
                self.assertEqual(answer, "Checked sample")
                text_policy.verify(p, receipt, answer)
                self.assertEqual(receipt["text_meter"]["stream"]["usage"], USAGE)
            else:
                with self.assertRaisesRegex(Hold, "native_stream_unconfirmed"):
                    run(context)
            with self.assertRaisesRegex(Hold, "changed_or_spent"):
                run(context)
            self.assertEqual(
                Path("methods").read_text().splitlines().count("turn/start"), 1
            )


if __name__ == "__main__":
    unittest.main()
