"""Validate one ephemeral turn without fetching history or retaining reasoning content."""

from hashlib import sha256

from .codex_activation import Hold
from .codex_app_server import canonical_uuid

MODEL = "gpt-6.2-sol"
USER, REASON, ANSWER = "userMessage", "reasoning", "agentMessage"
TOKENS = {"inputTokens", "outputTokens", "totalTokens"}
OPTIONAL = {"cachedInputTokens", "cacheWriteInputTokens", "reasoningOutputTokens"}


def check(condition):
    if not condition:
        raise Hold("native_stream_unconfirmed")


def usage(counts):
    check(isinstance(counts, dict) and TOKENS <= counts.keys() <= TOKENS | OPTIONAL)
    check(all(type(n) is int and 0 <= n < 2**63 for n in counts.values()))
    inp, out = counts["inputTokens"], counts["outputTokens"]
    check(inp and out and inp + out == counts["totalTokens"])
    check(
        counts.get("reasoningOutputTokens", 0) <= out
        and counts.get("cachedInputTokens", 0) <= inp
    )
    return counts


def summary(items, counts):
    # Keep only correlation IDs, types and counters. Never serialize reasoning or deltas.
    check(isinstance(items, list) and 2 <= len(items))
    kinds, ids = [], set()
    for item in items:
        check(isinstance(item, list) and len(item) == 2)
        kind, key = item
        check(
            isinstance(key, str)
            and 0 < len(key) <= 128
            and key.isprintable()
            and key not in ids
        )
        kinds.append(kind)
        ids.add(key)
    check(
        kinds[0] == USER
        and kinds[-1] == ANSWER
        and all(k in (REASON, ANSWER) for k in kinds[1:-1])
    )
    return {"items": items, "usage": usage(counts)}


# Evidence that this turn did, or could do, something other than write text.
_ACTIVITY = (
    "hook/",
    "command/",
    "process/",
    "item/commandExecution/",
    "item/fileChange/",
    "item/mcpToolCall/",
    "item/autoApprovalReview/",
    "mcpServer/event/",
    "externalAgentConfig/",
    "thread/realtime/",
    "thread/environment/connected",
    "thread/compacted",
    "thread/reverted",
    "model/rerouted",
)
_ADVISORY = {
    "thread/name/updated",
    "thread/readState/changed",
    "thread/status/changed",
    "turn/moderationMetadata",
    "turn/plan/updated",
    "turn/diff/updated",
    "model/verification",
    "model/safetyBuffering/updated",
}
_REASONING = {
    "item/reasoning/textDelta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded",
}
_TURN = _REASONING | {
    "turn/started",
    "turn/completed",
    "item/started",
    "item/completed",
    "item/agentMessage/delta",
    "thread/tokenUsage/updated",
}


def forbidden(method):
    return method.startswith(_ACTIVITY)


class TurnStream:
    """One exclusive fresh writer. A response and a terminal event must independently name the turn."""

    def __init__(self):
        self.thread = self.announced = self.request = self.turn = None
        self.replied = self.started = self.ended = False
        self.items = []
        self.commentary = {}
        self.open = self.answer = self.counts = None
        self.delta = ""

    def bind(self, thread):
        check(self.thread is None and self.announced in (None, thread))
        self.thread = thread

    def begin(self, request, inputs):
        check(self.thread and self.request is None)
        self.request = request
        self.inputs = inputs

    def _bind_turn(self, turn):
        key = canonical_uuid(turn.get("id"))
        check(
            self.turn in (None, key)
            and turn.get("error") is None
            and turn.get("rootTurnId") in (None, key)
            and not turn.get("truncated")
        )
        self.turn = key

    def accepted(self, reply):
        check(self.request and not self.replied)
        turn = reply["turn"]
        self._bind_turn(turn)
        check(turn.get("status") in ("inProgress", "completed"))
        # A start snapshot cannot authorize work absent from the stream.
        check(isinstance(turn.get("items", []), list))
        for item in turn.get("items", []):
            check(item["type"] in (USER, REASON, ANSWER))
            if item["type"] == USER:
                self._user(item)
        self.replied = True

    def _user(self, item):
        check(
            item.get("clientId") == self.request
            and not item.get("attachments")
            and not item.get("truncated")
        )
        content = item.get("content")
        check(
            isinstance(content, list)
            and len(content) == 1
            and isinstance(content[0], dict)
        )
        # The server may omit the default empty text_elements field.
        check([{"text_elements": [], **content[0]}] == self.inputs)

    def _answer(self, item):
        check(
            not any(
                item.get(k)
                for k in (
                    "attachments",
                    "truncated",
                    "questions",
                    "memoryCitation",
                    "moderation",
                    "textTruncated",
                )
            )
        )
        text = item.get("text")
        check(isinstance(text, str) and text)
        return text

    def _item(self, method, p):
        item = p["item"]
        kind, key = item["type"], item["id"]
        pair = [kind, key]
        check(isinstance(key, str) and 0 < len(key) <= 128 and key.isprintable())
        if kind not in (USER, REASON, ANSWER):
            raise Hold("native_item_disallowed")
        if method == "item/started":
            check(self.open is None and self.answer is None)
            check(not any(i[1] == key for i in self.items))
            check((kind == USER) == (not self.items))
            if kind == USER:
                self._user(item)
            self.open, self.delta = pair, ""
            return
        check(pair == self.open)
        if kind == USER:
            self._user(item)
        elif kind == ANSWER:
            check(item.get("phase") in ("commentary", "final_answer"))
            text = self._answer(item)
            check(not self.delta or self.delta == text)
            if item["phase"] == "final_answer":
                self.answer = text
            else:
                self.commentary[key] = sha256(text.encode()).digest()
        self.items.append(pair)
        self.open = None

    def _snapshot(self, turn):
        """A summary may omit streamed items, but cannot add, reorder or replace them."""
        view, items = turn.get("itemsView"), turn.get("items", [])
        check(view in (None, "full", "notLoaded", "summary"))
        check(isinstance(items, list) and not turn.get("textTruncated"))
        if not items:
            return
        check(all(isinstance(item, dict) for item in items))
        pairs = [[item.get("type"), item.get("id")] for item in items]
        if view == "summary":
            remaining = iter(self.items)
            check(all(pair in remaining for pair in pairs))
        else:
            check(pairs == self.items)
        for item in items:
            if item["type"] == USER:
                self._user(item)
            elif item["type"] == ANSWER:
                text = self._answer(item)
                if item["id"] == self.items[-1][1]:
                    check(item.get("phase", "final_answer") == "final_answer")
                    check(text == self.answer)
                else:
                    check(item.get("phase", "commentary") == "commentary")
                    check(sha256(text.encode()).digest() == self.commentary[item["id"]])

    def _tokens(self, p):
        tokens = p["tokenUsage"]
        counts = usage(tokens["total"])
        last = tokens["last"]
        check(isinstance(last, dict) and all(last.get(k, 0) <= counts.get(k, 0) for k in counts))
        # Totals only grow.
        check(all(counts.get(k, 0) >= n for k, n in (self.counts or {}).items()))
        self.counts = counts

    def __call__(self, method, p):
        """True when understood, False for a harmless notification that is not. Otherwise hold."""
        tid = self.thread or self.announced
        turn = p.get("turn") if isinstance(p.get("turn"), dict) else {}
        named = p.get("turnId", turn.get("id"))
        check(p.get("threadId") in (None, tid))
        if self.ended:
            # The answer is complete. Only a second turn, or its own usage, still matters.
            check(named in (None, self.turn) and method != "thread/started")
            if method != "thread/tokenUsage/updated":
                return method in _ADVISORY
            try:
                self._tokens(p)
            except (Hold, KeyError, TypeError, AttributeError):
                if self.counts is None:
                    raise
                return False  # Keep the count already recorded.
            return True
        if forbidden(method):
            raise Hold("native_unexpected_event")
        if p.get("error") is not None:
            raise Hold("native_provider_error")
        if "turnId" in p:
            check(self.turn is not None and p["turnId"] == self.turn)
        if method == "thread/started":
            check(self.announced is None and not self.request)
            thread = p["thread"]
            self.announced = canonical_uuid(thread["id"])
            check(
                self.thread in (None, self.announced)
                and thread.get("ephemeral") is True
            )
            check(not thread.get("turns") and not thread.get("preview"))
            return True
        if method not in _TURN and method not in _ADVISORY:
            return False
        check(p.get("threadId"))
        if method == "thread/status/changed":
            state = p["status"]["type"]
            check(not p["status"].get("activeFlags"))
            check(state == "idle" or (state == "active" and self.request))
            return True
        if method in ("thread/readState/changed", "thread/name/updated"):
            return True
        check(self.request is not None)
        if method == "turn/started":
            check(not self.started)
            turn = p["turn"]
            self._bind_turn(turn)
            check(turn.get("status") == "inProgress" and not turn.get("items"))
            self.started = True
            return True
        check(self.started)
        if method == "turn/completed":
            turn = p["turn"]
            if (
                turn.get("status") in ("interrupted", "failed")
                or turn.get("error") is not None
            ):
                check(turn["id"] == self.turn)
                raise Hold("native_turn_unsuccessful")
            self._bind_turn(turn)
            check(self.open is None and self.answer is not None)
            check(turn.get("status") == "completed")
            self._snapshot(turn)
            self.ended = True
            return True
        check(p.get("turnId") == self.turn)
        if method == "thread/tokenUsage/updated":
            self._tokens(p)
        elif method in ("item/started", "item/completed"):
            self._item(method, p)
        elif method == "item/agentMessage/delta":
            check(self.open == [ANSWER, p["itemId"]] and isinstance(p["delta"], str))
            self.delta += p["delta"]
        elif method in _REASONING:
            check(self.open == [REASON, p["itemId"]])
        elif method == "turn/diff/updated":
            check(p.get("diff") == "")  # A text turn changes no files.
        elif method == "model/safetyBuffering/updated":
            check(p.get("model") == MODEL)
        return True

    def finish(self):
        check(self.replied and self.started and self.ended and self.open is None)
        if self.counts is None:
            raise Hold("native_meter_missing")
        return self.answer, summary(self.items, self.counts)
