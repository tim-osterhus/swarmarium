"""Correlate one turn in a persistent thread. Never consume prior turns as a new answer."""

from .codex_activation import Hold
from .codex_app_server import canonical_uuid


def check(ok):
    if not ok:
        raise Hold("native_stream_unconfirmed")


def sent_text(item):
    """The exact single text we sent. UI spans in text_elements are the server's to normalize."""
    check(not item.get("attachments") and not item.get("truncated") and len(item["content"]) == 1)
    part = {k: v for k, v in item["content"][0].items() if k != "text_elements" and v is not None}
    check(part.keys() == {"type", "text"} and part["type"] == "text")
    return part["text"]


def conclude(items, request):
    """Return (our input text, final answer item) from the completed items of one turn.

    The turn may hold other user messages, tools, plans, questions, compaction and several
    agent messages. Only the last final answer after our own message counts as the answer.
    """
    own = [n for n, i in enumerate(items) if i["type"] == "userMessage" and i.get("clientId") == request]
    check(len(own) == 1)
    final = [i for i in items[own[0]:] if i["type"] == "agentMessage" and i.get("phase") == "final_answer"]
    if not final:
        raise Hold("native_final_answer_missing")
    answer = final[-1]
    check(isinstance(answer.get("text"), str) and answer["text"].strip()
          and not answer.get("truncated") and not answer.get("textTruncated"))
    return sent_text(items[own[0]]), answer


def unreturned(answer):
    """Parts of a final answer that its text does not carry."""
    return [part for part in ("attachments", "questions") if answer.get(part)]


class TurnStream:
    """Collect one turn. The start response names it, so earlier events wait for that name."""

    def __init__(self, thread, request, inputs, progress):
        self.thread, self.request, self.inputs = thread, request, inputs
        self.progress = progress
        self.turn = self.failure = None
        self.ended = False
        self.early, self.rerouted = [], []
        self.items, self.messages, self.deltas = {}, {}, {}
        self.confirmed = True
        self.unreturned = []

    def accepted(self, reply):
        check(self.turn is None)
        self.turn = canonical_uuid(reply["turn"]["id"])
        early, self.early = self.early, []
        for event in early:
            self(*event)
        if not self.ended and reply["turn"].get("status") in ("failed", "interrupted"):
            self._end(reply["turn"])

    def _end(self, turn):
        self.ended = True
        status = turn.get("status")
        if status in ("failed", "interrupted") or turn.get("error"):
            self.failure = "native_turn_interrupted" if status == "interrupted" else "native_turn_failed"
        elif status != "completed" or turn.get("truncated"):
            self.confirmed = False

    def _item(self, item, completed):
        key, kind = item.get("id"), item.get("type")
        if not (isinstance(key, str) and key and isinstance(kind, str) and kind
                and self.items.setdefault(key, kind) == kind):
            self.confirmed = False
            return
        # Tool observations stay with the host, by ID. No raw reasoning or tool payload here.
        if kind in ("userMessage", "agentMessage"):
            if not completed:
                self.messages.setdefault(key, None)
                return
            known = self.messages.get(key)
            if known is not None:
                self.confirmed = self.confirmed and known == item
                return
            self.messages.pop(key, None)  # Keep completion order.
            self.messages[key] = item
        if completed and kind not in ("userMessage", "reasoning") and item.get("phase") != "final_answer":
            self.progress()

    def __call__(self, method, params):
        if params.get("threadId") != self.thread or self.ended:
            return
        if self.turn is None:
            self.early.append((method, params))
            return
        turn = params.get("turn") or {}
        named = params.get("turnId", turn.get("id"))
        if method == "model/rerouted" and named in (None, self.turn):
            self.rerouted.append(
                {"from": params.get("fromModel"), "to": params.get("toModel"), "reason": params.get("reason")}
            )
        if named != self.turn:
            return  # Another turn in the owner's thread.
        if method == "turn/completed":
            self._end(turn)
        elif method in ("item/started", "item/completed"):
            self._item(params["item"], method == "item/completed")
        elif method == "item/agentMessage/delta":
            self.deltas.setdefault(params["itemId"], []).append(params["delta"])

    def finish(self):
        check(self.turn and self.ended)
        if self.failure:
            raise Hold(self.failure)
        check(self.confirmed and None not in self.messages.values())
        text, answer = conclude(list(self.messages.values()), self.request)
        check([text] == [i["text"] for i in self.inputs])
        # Streamed text absent from the completed message means the message was cut short.
        check("".join(self.deltas.get(answer["id"], [])) in answer["text"])
        self.unreturned = unreturned(answer)
        return answer["text"], dict(self.items)
