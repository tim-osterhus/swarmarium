"""Validate one ephemeral turn without fetching history or retaining reasoning content."""

from swarmarium.codex_activation import Hold
from swarmarium.codex_app_server import canonical_uuid
from swarmarium.models import canonical_json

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
    check(counts.get("reasoningOutputTokens", 0) <= out and counts.get("cachedInputTokens", 0) <= inp)
    return counts


def summary(items, counts):
    # Keep only correlation IDs, types and counters. Never serialize reasoning or deltas.
    check(isinstance(items, list) and 2 <= len(items))
    kinds, ids = [], set()
    for item in items:
        check(isinstance(item, list) and len(item) == 2)
        kind, key = item
        check(isinstance(key, str) and 0 < len(key) <= 128 and key.isprintable() and key not in ids)
        kinds.append(kind)
        ids.add(key)
    check(kinds[0] == USER and kinds[-1] == ANSWER and all(k == REASON for k in kinds[1:-1]))
    return {"items": items, "usage": usage(counts)}


class TurnStream:
    """One exclusive fresh writer. A response and a terminal event must independently name the turn."""

    def __init__(self, limit):
        self.limit = limit
        self.thread = self.announced = self.request = self.turn = None
        self.replied = self.started = self.ended = False
        self.items = []
        self.open = self.answer = self.counts = None
        self.delta = ""
        self.events = 0

    def bind(self, thread):
        check(self.thread is None and self.announced in (None, thread))
        self.thread = thread

    def begin(self, request, inputs):
        check(self.thread and self.request is None)
        self.request = request
        self.inputs = inputs

    def _bind_turn(self, turn):
        key = canonical_uuid(turn.get("id"))
        check(self.turn in (None, key) and not turn.get("error"))
        self.turn = key

    def accepted(self, reply):
        check(self.request and not self.replied)
        turn = reply["turn"]
        self._bind_turn(turn)
        check(turn.get("status") in ("inProgress", "completed"))
        self.replied = True

    def _user(self, item):
        check(item.get("clientId") == self.request)
        content = item.get("content")
        check(isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict))
        # The server may omit the default empty text_elements field.
        check([{"text_elements": [], **content[0]}] == self.inputs)

    def _answer(self, item):
        check(item.get("phase") == "final_answer")
        check(
            not any(
                item.get(k)
                for k in ("attachments", "truncated", "questions", "memoryCitation", "moderation")
            )
        )
        text = item.get("text")
        check(isinstance(text, str) and 0 < len(text.encode()) <= self.limit)
        check(not self.delta or self.delta == text)
        return text

    def _item(self, method, p):
        item = p["item"]
        kind, key = item["type"], item["id"]
        pair = [kind, key]
        check(isinstance(key, str) and 0 < len(key) <= 128 and key.isprintable())
        check(kind in (USER, REASON, ANSWER))
        if method == "item/started":
            check(self.open is None and self.answer is None)
            check(not any(i[1] == key for i in self.items))
            check((kind == USER) == (not self.items))
            if kind == USER:
                self._user(item)
            self.open = pair
            return
        check(pair == self.open)
        if kind == USER:
            self._user(item)
        elif kind == ANSWER:
            self.answer = self._answer(item)
        self.items.append(pair)
        self.open = None

    def __call__(self, method, p):
        self.events += 1
        check(isinstance(p, dict))
        if method == "thread/started":
            check(self.announced is None and not self.request)
            thread = p["thread"]
            self.announced = canonical_uuid(thread["id"])
            check(self.thread in (None, self.announced) and thread.get("ephemeral") is True)
            check(not thread.get("turns") and not thread.get("preview"))
            return
        check(p.get("threadId") and p["threadId"] == (self.thread or self.announced))
        if method == "thread/status/changed":
            state = p["status"]["type"]
            check(state == "idle" or (state == "active" and self.request and not self.ended))
            return
        check(self.request is not None)
        if method == "turn/started":
            check(not self.started)
            turn = p["turn"]
            self._bind_turn(turn)
            check(turn.get("status") == "inProgress" and not turn.get("items"))
            self.started = True
            return
        check(self.started)
        if method == "turn/completed":
            turn = p["turn"]
            self._bind_turn(turn)
            check(not self.ended and self.open is None and self.answer is not None)
            check(
                turn.get("status") == "completed" and turn.get("itemsView") in (None, "full", "notLoaded")
            )
            check(isinstance(turn.get("items", []), list))
            # Turn snapshots may omit items. Never substitute a snapshot for streamed events.
            if turn.get("items"):
                items = turn["items"]
                check([[i["type"], i["id"]] for i in items] == self.items)
                self._user(items[0])
                check(self._answer(items[-1]) == self.answer)
            self.ended = True
            return
        check(p.get("turnId") == self.turn)
        if method == "thread/tokenUsage/updated":
            tokens = p["tokenUsage"]
            check(self.counts is None and canonical_json(tokens["last"]) == canonical_json(tokens["total"]))
            self.counts = usage(tokens["total"])
            return
        check(not self.ended)
        if method in ("item/started", "item/completed"):
            self._item(method, p)
        elif method == "item/agentMessage/delta":
            check(self.open == [ANSWER, p["itemId"]] and isinstance(p["delta"], str))
            self.delta += p["delta"]
            check(len(self.delta.encode()) <= self.limit)
        elif method in (
            "item/reasoning/textDelta",
            "item/reasoning/summaryTextDelta",
            "item/reasoning/summaryPartAdded",
        ):
            check(self.open == [REASON, p["itemId"]])
        else:
            raise Hold("native_unexpected_event")

    def finish(self):
        check(self.replied and self.ended and self.open is None)
        return self.answer, summary(self.items, self.counts)
