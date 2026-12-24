"""Anonymous, disposable JSONL peer. No model or network calls."""

import json
from pathlib import Path
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from swarmarium import text_codex as native  # noqa:E402


def send(**frame):
    print(json.dumps(frame), flush=True)


def event(method, **params):
    send(method=method, params=params)


def at_included_limit():
    # Sanitized 0.179.0 fixture with a synthetic positive existing balance.
    return dict(
        spendControlReached=False,
        rateLimitReachedType="rate_limit_reached",
        credits=dict(balance="1", hasCredits=True, unlimited=False),
        primary=dict(usedPercent=100),
        secondary=dict(usedPercent=84),
    )


def simulate():
    tid, run = str(uuid4()), str(uuid4())
    started = False
    reads = 0
    fault = Path("fault").read_text() if Path("fault").is_file() else ""
    if fault.startswith("hold-"):
        tid = "00000000-0000-4000-8000-000000000001"
        run = "00000000-0000-4000-8000-000000000002"
    thread = dict(
        id=tid,
        model=native.MODEL,
        cliVersion="0.179.0",
        cwd="/empty",
        ephemeral=True,
        path=None,
        modelProvider="openai",
        source="vscode",
        originator="swarmarium",
        reasoningEffort="medium",
        environments=[],
        status=dict(type="idle"),
        preview="",
        turns=[],
        canAcceptDirectInput=True,
    )
    for line in sys.stdin:
        msg = json.loads(line)
        m, p = msg["method"], msg["params"]
        with open("methods", "a", encoding="ascii") as log:
            log.write(m + "\n")
        if m == "initialize":
            result = {"platformOs": "linux"}
        elif m == "initialized":
            event("remoteControl/status/changed", status="disabled")
            continue
        elif m == "config/read":
            features = dict.fromkeys(native.OFF, False)
            if fault == "shell":
                features["shell_tool"] = True
            extra = json.loads(Path("config").read_text()) if Path("config").is_file() else {}
            result = {
                "config": dict(
                    dict(native.SETTINGS, chatgpt_base_url="https://chatgpt.com/backend-api/"),
                    **{**extra, "features": dict(features, **extra.get("features", {}))},
                )
            }
        elif m == "account/read":
            reads += 1
            # Linux 0.179.0 reports this before the first account/read reply.
            if reads == 1 or (fault == "late-routing" and started):
                event(
                    "account/updated",
                    authMode="chatgpt",
                    reason="workspaceRoutingReady",
                )
            changed = fault == "different" or (fault == "late-identity" and started)
            if fault == "late-plan" and started:
                event("account/updated", authMode="chatgpt", reason="planChanged")
            result = dict(
                userId="different" if changed else "synthetic-only",
                account=dict(
                    type="apiKey" if fault == "api" else "chatgpt", planType="plus"
                ),
                requiresOpenaiAuth=True,
                workspaceRouting=dict(
                    chatgptAccountId="fake-billing", backendOrigin="https://chatgpt.com"
                ),
            )
        elif m == "account/rateLimits/read":
            result = dict(
                accountId="other" if fault == "wrong-billing" else "fake-billing",
                ordinaryUsageAllowed=fault != "limit",
                rateLimits=dict(
                    spendControlReached=fault == "spend",
                    credits=dict(
                        hasCredits=fault == "credit" or (fault == "after" and started),
                        unlimited=fault == "unlimited",
                    ),
                ),
            )
            if fault == "plan-and-credits":
                result["rateLimits"]["credits"] = dict(
                    hasCredits=True, unlimited=False, balance="1" if started else "2"
                )
            if fault == "late-refusal" and started:
                send(id=msg["id"], error=dict(code=-32000, message="private-value"))
                continue
            if fault == "late-spend" and started:
                result["rateLimits"]["spendControlReached"] = True
            if fault == "credit-steady" or (fault == "credit-reset" and not started):
                result.update(
                    ordinaryUsageAllowed=False, rateLimits=at_included_limit()
                )
            elif fault == "credit-reset":
                result["rateLimits"]["primary"] = dict(usedPercent=0)
        elif m == "model/list":
            result = dict(
                data=[
                    dict(
                        model=native.MODEL,
                        hidden=False,
                        supportedReasoningEfforts=[
                            dict(
                                reasoningEffort="low" if fault == "effort" else "medium"
                            )
                        ],
                    )
                ]
            )
        elif m == "thread/start":
            assert (
                p["ephemeral"]
                and p["isolatedDynamicTools"]
                and not p["allowProviderModelFallback"]
            )
            assert (
                p["dynamicTools"]
                == p["environments"]
                == p["selectedCapabilityRoots"]
                == p["runtimeWorkspaceRoots"]
                == []
            )
            thread["cwd"] = p["cwd"]
            event("thread/started", thread=thread)
            result = dict(
                thread=thread,
                isolatedDynamicTools=True,
                model=native.MODEL,
                modelProvider="openai",
                cwd=p["cwd"],
                reasoningEffort="medium",
                approvalPolicy="never",
                instructionSources=[],
                runtimeWorkspaceRoots=[],
                sandbox=dict(type="readOnly", networkAccess=fault == "network"),
            )
            if fault == "missing":
                del result["isolatedDynamicTools"]
            if fault == "roots":
                result["runtimeWorkspaceRoots"] = ["/other"]
            if fault == "instructions":
                result["instructionSources"] = ["ambient"]
        elif m == "thread/read":
            assert p == dict(threadId=tid, includeTurns=False)
            result = dict(
                thread=dict(thread, preview="other" if fault == "dirty" else "")
            )
        elif m == "mcpServerStatus/list":
            result = dict(data=[{}] if fault == "mcp" else [], nextCursor=None)
            if Path("servers").is_file():
                result["data"] = json.loads(Path("servers").read_text())
        elif m == "turn/start":
            assert (
                not started
                and p["threadId"] == tid
                and p["effort"] == "medium"
                and p["model"] == native.MODEL
            )
            assert (
                p["environments"] == []
                and len(p["input"]) == 1
                and p["input"][0]["type"] == "text"
            )
            started = True
            if fault == "lost":
                return
            job = json.loads(p["input"][0]["text"])
            assert set(job) == {"title", "description", "payload"}
            answer = "Checked " + job["payload"]["tag"]
            link = dict(threadId=tid, turnId=run)
            result = dict(turn=dict(id=run, status="inProgress"))
            event(
                "turn/started",
                threadId=tid,
                turn=dict(id=run, status="inProgress", items=[]),
            )
            if fault == "routine":
                event(
                    "thread/status/changed",
                    threadId=tid,
                    status=dict(type="active", activeFlags=[]),
                )
                event("thread/name/updated", threadId=tid, threadName="Disposable")
                event(
                    "thread/readState/changed",
                    threadId=tid,
                    readState={"revision": "r1"},
                )
                event("turn/moderationMetadata", metadata={"opaque": "discard"}, **link)
                event("model/verification", verifications=[], **link)
                event(
                    "model/safetyBuffering/updated",
                    model=native.MODEL,
                    showBufferingUi=False,
                    reasons=[],
                    useCases=[],
                    **link,
                )
                event(
                    "turn/plan/updated",
                    plan=[{"step": "Read", "status": "completed"}],
                    **link,
                )
                event("turn/diff/updated", diff="", **link)
            if fault in ("credit-steady", "credit-reset"):
                event(
                    "account/rateLimits/updated",
                    rateLimits=dict(
                        rateLimitReachedType="rate_limit_reached", credits=None
                    ),
                )
                event("account/rateLimits/updated", rateLimits=at_included_limit())
            if fault in ("routine", "credit-reset"):
                event(
                    "account/rateLimits/updated",
                    rateLimits=dict(
                        primary=dict(usedPercent=0),
                        credits=None,
                        spendControlReached=None,
                    ),
                )
            if fault == "hold-refusal":
                send(id=msg["id"], error=dict(code=-32600, message="private-value"))
                continue
            user = dict(
                id="user",
                type="userMessage",
                clientId=p["clientUserMessageId"],
                content=p["input"],
            )
            if fault == "swapped":
                user["clientId"] = str(uuid4())
            if fault == "tool":
                user["type"] = "commandExecution"
            final = dict(
                id="final", type="agentMessage", phase="final_answer", text=answer
            )
            if fault == "hold-spend":
                event(
                    "account/rateLimits/updated",
                    rateLimits=dict(spendControlReached=True),
                )
            if fault == "unauthorized-credits":
                event("account/rateLimits/updated", rateLimits=at_included_limit())
            for item in (user, final):
                event("item/started", item=item, **link)
                event("item/completed", item=item, **link)
            counts = dict(inputTokens=40, outputTokens=3, totalTokens=43)
            summary = fault in ("summary", "changed-summary")
            if summary:
                counts = dict(
                    inputTokens=91, outputTokens=5, totalTokens=96,
                    cachedInputTokens=0, cacheWriteInputTokens=0, reasoningOutputTokens=0,
                )
            if fault.startswith("hold-") or fault == "routine" or summary:
                event(
                    "thread/tokenUsage/updated",
                    tokenUsage=dict(total=counts, last=counts),
                    **link,
                )
            if fault == "hold-close-failed":
                event(
                    "error",
                    error=dict(message="private-value"),
                    willRetry=False,
                    **link,
                )
                sys.exit(7)
            if fault == "hold-foreign":
                event(
                    "turn/moderationMetadata",
                    threadId=tid,
                    turnId=str(uuid4()),
                    metadata="private-value",
                )
            if fault == "hold-error":
                event(
                    "error",
                    error=dict(message="private-value"),
                    willRetry=False,
                    **link,
                )
            if fault == "hold-unsupported":
                event("unknown/private-value", payload="private-value", **link)
            if fault == "hold-hook":
                event("hook/started", run={"id": "private-value"}, **link)
            if fault == "hold-tool-progress":
                event("item/mcpToolCall/progress", itemId="private-value", **link)
            if fault == "late-spend":
                event(
                    "account/rateLimits/updated",
                    rateLimits=dict(spendControlReached=True),
                )
            if fault == "late-noise":
                event("thread/novelty/changed", payload="private-value", **link)
                event("novelty/private-value", payload="private-value")
                event("skills/changed")
                event("error", error=dict(message="private-value"), willRetry=True, **link)
            if fault == "hold-no-terminal":
                send(id=msg["id"], result=result)
                return
            status = "interrupted" if fault == "hold-interrupt" else "completed"
            turn = dict(id=run, status=status, items=[])
            if summary:
                # 0.179.0 shape. Timing and content are synthetic.
                echo = final if fault == "summary" else dict(final, text=answer + "!")
                turn.update(
                    rootTurnId=run, clientTurnId=None, error=None, startedAt=1,
                    completedAt=2, durationMs=1000, itemsView="summary", items=[echo],
                )
            event("turn/completed", threadId=tid, turn=turn)
            if fault == "late-noise":
                event("warning", message="private-value")
                event("account/rateLimits/updated", rateLimits=dict(credits="private-value"))
            if not summary and fault not in ("unmetered", "hold-interrupt"):
                event(
                    "thread/tokenUsage/updated",
                    tokenUsage=dict(total=counts, last=counts),
                    **link,
                )
        else:
            raise AssertionError(m)
        send(id=msg["id"], result=result)


if __name__ == "__main__":
    simulate()
