"""Owned listener behavior that must survive any rewrite. The same offline lab as test_removal_pickup.py."""
import json
import threading

import pytest

from tests.test_removal_pickup import approve, kit, l, lab, owner, q, uncertain, until  # noqa: F401


def passes(n=2):
    """Passes as the running listener makes them, with retry delays in force."""
    for _ in range(n):
        report = l.tick(wait=True)
    return report


def job(oid):
    return l.find(oid)


# Owner choice

@pytest.mark.parametrize("change,reason", [
    (dict(usage="included-only"),
     "Pickup is on hold for the usage policy. Its usage could not be read. Included-only runs when Codex reports included usage and no credits. "
     "To run it under the account's ordinary settings, the owner can set usage to existing-credits in policy.json or remove it."),
    (dict(daily_limit=0), "The daily allowance is used."),
])
def test_owner_choice_stops_pickup_before_anything_is_reserved(lab, change, reason):  # noqa: F811
    before = {k: lab.config[k] for k in change}
    lab.save(**change)
    a = lab.add()
    report = lab.tick()
    assert report["projects"]["alpha"] == reason and report["orders"][a]["reason"] == reason
    assert not owner.attempts(a) and lab.sent("core") == 0
    lab.save(**before)
    lab.tick()
    approve(lab, a)
    assert lab.sent("core") == 1


@pytest.mark.parametrize("change", [dict(usage="included-only"), dict(daily_limit=0), "pause", "withdraw"])
def test_owner_choice_is_checked_again_at_the_reservation(lab, change):  # noqa: F811
    """The choice can change while the thread is being reached. No unit is used and nothing is sent."""
    real = l.ws.check

    def check(c):
        if change == "pause":
            (q.STATE / "PAUSE").touch()
        elif change == "withdraw":
            lab.save(targets=lab.config["targets"][1:])
        else:
            lab.save(**change)
        return real(c)

    # Lab.close restores these four transport hooks. A later monkeypatch teardown would put the fake back.
    l.ws.check = check
    a = lab.add()
    lab.tick()
    assert lab.sent("core") == 0 and not owner.attempts(a) and l.NOTES[a]["phase"] == ("paused" if change == "pause" else "waiting")


@pytest.mark.parametrize("change", ["usage", "withdraw", "pause"])
def test_choice_withdrawn_during_work_ends_the_attempt_without_a_resend(lab, monkeypatch, change):  # noqa: F811
    a = lab.add()
    lab.threads["core"].gate.clear()
    worker = threading.Thread(target=lab.tick)
    worker.start()
    until(lambda: lab.sent("core") == 1)
    if change == "usage":
        lab.save(usage="included-only")
    elif change == "withdraw":
        lab.save(targets=lab.config["targets"][1:])
    else:
        (q.home("alpha") / "paused").touch()
    worker.join(20)
    assert l.NOTES[a]["phase"] == "uncertain" and job(a).get("released.json")["replaced"] is False
    lab.threads["core"].finish()
    lab.tick()
    assert lab.sent("core") == 1 and lab.units(a) == (0, 1)


def test_the_last_unit_is_used_once_across_projects(lab):  # noqa: F811
    lab.save(daily_limit=1)
    a, b = lab.add(), lab.add("Other: B", project="beta")
    lab.tick()
    assert lab.sent("core") + lab.sent("other") == 1 == len(owner.attempts(a) + owner.attempts(b))


def test_paused_project_waits_and_continues_on_resume(lab):  # noqa: F811
    paused = q.home("alpha") / "paused"
    a, b = lab.add(), lab.add("Other: B", project="beta")
    paused.touch()
    report = lab.tick()
    assert lab.sent("core") == 0 and lab.sent("other") == 1 and b
    assert report["projects"] == {"alpha": "The owner paused pickup."}
    paused.unlink()
    lab.tick()
    paused.touch()
    assert lab.tick()["orders"][a]["phase"] == "paused" and len(lab.delivered) == 1
    paused.unlink()
    approve(lab, a)
    assert lab.sent("core") == 1 and len(lab.delivered) == 2


# Independent queues

def test_a_host_that_hangs_while_connecting_holds_only_its_own_project(lab):  # noqa: F811
    gate, real = threading.Event(), l.routes.connect

    @kit.contextmanager
    def connect(c, target):
        if target["host"] == "desktop":
            gate.wait(20)
        with real(c, target) as thread:
            yield thread

    l.routes.connect = connect
    a, b = lab.add(), lab.add("Other: B", project="beta")
    l.tick()
    until(lambda: lab.sent("other") == 1)
    until(lambda: l.tick() and l.NOTES[b]["phase"] == "awaiting review" and lab.delivered)
    lab.decide(b)
    until(lambda: l.tick() and lab.status(b, "beta")["status"] == "APPROVED")
    assert lab.sent("core") == 0 and not owner.attempts(a) and l.LANES["alpha"].is_alive()
    gate.set()
    l.LANES["alpha"].join(20)
    assert lab.sent("core") == 1


def test_one_thread_shared_by_two_projects_has_one_writer(lab):  # noqa: F811
    lab.config["targets"][2]["thread"] = lab.config["targets"][0]["thread"]
    lab.save()
    core = lab.threads["core"]
    core.gate.clear()
    lab.add()
    l.tick()
    until(lambda: lab.sent("core") == 1)
    b = lab.add("Other: B", project="beta")
    l.tick()
    l.LANES["beta"].join(20)
    assert lab.sent("core") == 1 and not owner.attempts(b)
    assert l.NOTES[b]["reason"] == "Other: That thread is working on another order."
    core.gate.set()
    l.LANES["alpha"].join(20)
    passes(1)  # A busy thread is not a failure, so there is no retry delay to wait out.
    assert lab.sent("core") == 2


def test_a_retry_delay_never_holds_other_work(lab):  # noqa: F811
    lab.threads["core"].reachable = False
    a = lab.add()
    passes(1)
    assert l.waiting("host desktop") and not owner.attempts(a)
    lab.threads["core"].reachable = True
    b = lab.add("Mac Build: B")
    report = passes(1)
    assert lab.sent("core") == 0 and lab.sent("mac") == 1 and b
    assert "is waiting for its host" in report["orders"][a]["reason"]
    l.RETRY["host desktop"] = (0, l.RETRY["host desktop"][1])
    passes()
    assert lab.sent("core") == 1


def test_an_unresolved_attempt_in_backoff_lets_other_threads_work(lab):  # noqa: F811
    a = uncertain(lab)
    lab.threads["core"].reachable = False
    b = lab.add("Mac Build: B")
    lab.tick()
    assert job(a).has("released.json")
    passes(4)
    assert lab.sent("mac") == 1 and lab.sent("core") == 1 and l.waiting("host desktop readback")
    assert "wo-" in b and l.NOTES[a]["phase"] == "uncertain"


def test_an_unresolved_attempt_keeps_the_route_while_nothing_else_waits(lab):  # noqa: F811
    a = uncertain(lab)
    passes(3)
    assert not job(a).has("released.json") and l.waiting(a) and lab.sent("core") == 1
    since = job(a).get("uncertain.json")["at"]
    lab.threads["core"].reachable = False
    lab.tick()
    assert job(a).get("uncertain.json") == dict(at=since, reason="Its host is not reachable.")


# Restart

def test_running_uncertain_and_reviewed_state_survive_a_restart(lab):  # noqa: F811
    a = uncertain(lab, "vanish")
    b = lab.add("Mac Build: B")
    lab.tick()
    lab.tick()
    lab.restart()
    passes()
    assert l.NOTES[a]["phase"] == "uncertain" and l.NOTES[a]["reason"]
    assert l.NOTES[b] == dict(project="alpha", phase="awaiting review")
    assert lab.sent("core") == lab.sent("mac") == 1 and len(lab.delivered) == 1


def test_restart_continues_a_turn_that_is_still_running(lab):  # noqa: F811
    a = uncertain(lab)
    lab.restart()
    l.tick()
    until(lambda: not job(a).has("uncertain.json"))  # Found in the thread, and watched again.
    assert l.tick()["orders"][a] == dict(project="alpha", phase="running")
    lab.threads["core"].finish()
    l.LANES["alpha"].join(20)
    approve(lab, a)
    assert lab.sent("core") == 1 and lab.units(a) == (1, 0)


@pytest.mark.parametrize("cut", ["review-intent.json", "review-queue.json", "done.json"])
def test_restart_during_review_and_finish_notifies_once(lab, monkeypatch, cut):  # noqa: F811
    class Crash(BaseException):
        pass

    a = lab.add()
    lab.tick()
    real_once, real_put, armed = l.put_once, l.Job.put, [True]

    def crash(name):
        if armed[0] and name == cut:
            armed[0] = False
            raise Crash

    monkeypatch.setattr(l, "put_once", lambda path, obj: (real_once(path, obj), crash(path.name)))
    monkeypatch.setattr(l.Job, "put", lambda self, name, obj: (real_put(self, name, obj), crash(name)))
    if cut == "done.json":
        lab.tick()
        lab.decide(a)
    with pytest.raises(Crash):
        lab.tick()
    lab.restart()
    lab.tick()
    lab.tick()
    # After the intent alone nobody can tell whether it was delivered, so it is reported and never repeated.
    assert len(lab.delivered) == (0 if cut == "review-intent.json" else 1)
    if cut == "review-intent.json":
        assert l.NOTES[a] == dict(project="alpha", phase="review uncertain")
        lab.seen = "queued"
        l.reconcile_command(job(a))
    if cut != "done.json":
        lab.decide(a)
        lab.tick()
    assert lab.status(a)["status"] == "APPROVED" and job(a).closed and a not in l.NOTES
    assert lab.sent("core") == 1 and lab.units(a) == (1, 0)


def test_review_request_that_never_ran_is_sent_on_the_next_pass(lab):  # noqa: F811
    real = l.ws.deliver

    def down(c, prompt):
        raise OSError("no CLI")

    l.ws.deliver = down
    a = lab.add()
    lab.tick()
    lab.tick()
    assert not job(a).has("review-intent.json") and l.NOTES[a]["phase"] == "awaiting review"
    l.ws.deliver = real
    for _ in range(3):
        lab.tick()
    assert len(lab.delivered) == 1 and a in lab.delivered[0]


class Crash(BaseException):
    """A process death. No recovery code of the listener handles it."""


def crash_after(monkeypatch, name, before=False):
    real, armed = l.Job.put, [True]

    def put(self, file, obj):
        hit = armed[0] and file == name
        if hit:
            armed[0] = False
        if not (hit and before):
            real(self, file, obj)
        if hit:
            raise Crash

    monkeypatch.setattr(l.Job, "put", put)


def refuse(monkeypatch):
    """The thread is reached and a unit reserved, but the attempt fails before anything is sent."""
    def work(j, host):
        raise l.Refused("The start failed.")

    monkeypatch.setattr(l, "work", work)


def test_restart_between_readback_and_record_still_records_once(lab, monkeypatch):  # noqa: F811
    a = uncertain(lab)
    lab.threads["core"].finish()
    assert not job(a).has("released.json")
    with monkeypatch.context() as m:
        crash_after(m, "recovered.json")
        with pytest.raises(Crash):
            l.reconcile_command(job(a))
    lab.restart()
    lab.tick()
    approve(lab, a)
    assert lab.sent("core") == 1 and lab.units(a) == (1, 0)


def test_restart_between_release_and_void_starts_again(lab, monkeypatch):  # noqa: F811
    """Its route was given up and it never left this machine, so an exact readback has nothing to find."""
    a = lab.add()
    with monkeypatch.context() as m:
        refuse(m)
        crash_after(m, "void.json", before=True)
        with pytest.raises(Crash):
            l.lane("alpha")
    assert job(a).has("released.json") and not job(a).closed
    lab.restart()
    lab.tick()
    lab.tick()
    approve(lab, a)
    assert lab.sent("core") == 1 and lab.units(a) == (1, 0) and l.allowance(l.config()) == 19


def test_revision_that_was_not_sent_is_tried_again(lab, monkeypatch):  # noqa: F811
    a = lab.add()
    lab.tick()
    lab.tick()
    lab.decide(a, "REQUEST_CHANGES", "Add the date")
    with monkeypatch.context() as m:
        refuse(m)
        lab.tick()
    assert job(a).has("void.json") and "Trying again" in l.NOTES[a]["reason"]
    passes()
    assert lab.sent("core") == 1 and l.waiting(a)  # Not before its retry delay is over.
    lab.tick()
    assert lab.sent("core") == 2 and "Add the date" in lab.threads["core"].sent[1]
    approve(lab, a)
    assert lab.units(a) == (2, 0) and lab.status(a)["revision"] == 2


def test_changes_requested_on_work_reviewed_elsewhere_is_left_alone(lab):  # noqa: F811
    a = lab.add()
    lab.tick()
    lab.tick()
    lab.decide(a, "REQUEST_CHANGES", "Add the date")
    l.finish(job(a))  # Like advance(), call finish outside the project lock.
    done = job(a).get("done.json")
    for other in (dict(done, revise=False), {k: v for k, v in done.items() if k != "revise"}):
        job(a).put("done.json", other)
        lab.tick()
        assert lab.sent("core") == 1 and len(owner.attempts(a)) == 1
    job(a).put("done.json", done)
    lab.tick()
    assert lab.sent("core") == 2


def test_an_order_in_backoff_keeps_its_own_reason(lab, monkeypatch):  # noqa: F811
    a = lab.add()
    with monkeypatch.context() as m:
        refuse(m)
        passes(1)
    reason = l.NOTES[a]["reason"]
    assert "The start failed." in reason
    passes()
    assert l.NOTES[a]["reason"] == reason


# Interactive approvals

@pytest.mark.parametrize("choice,reply", [("accept", {"decision": "accept"}), ('{"decision": "cancel"}', {"decision": "cancel"})])
def test_an_approval_waits_across_passes_and_is_answered_once(lab, monkeypatch, choice, reply):  # noqa: F811
    core = lab.threads["core"]
    core.request, sent = "item/commandExecution/requestApproval", []
    monkeypatch.setattr(core, "_send", lambda frame: sent.append(frame["result"]))
    a = lab.add()
    l.tick()
    until(lambda: l.tick()["orders"].get(a, {}).get("phase") == "awaiting approval")
    for _ in range(3):
        assert l.tick()["orders"][a]["phase"] == "awaiting approval" and not sent
    key, = job(a).get("prompts.json")
    for bad in ("[]", '"accept"'):
        with pytest.raises(l.Refused, match="JSON object"):
            l.answer(job(a), key, bad)
    assert "once" in l.answer(job(a), key, choice)
    l.LANES["alpha"].join(20)
    assert sent == [reply] and lab.sent("core") == 1
    approve(lab, a)


# Commands

def test_commands(lab, capsys):  # noqa: F811
    def run(*args):
        l.main(list(args))
        return capsys.readouterr().out

    a = lab.add()
    lab.tick()
    lab.tick()
    capsys.readouterr()
    assert json.loads(run("status"))["orders"][a]["phase"] == "awaiting review"
    seen = json.loads(run("inspect", a))
    assert seen["order"] == a and seen["revision"] == 1 and seen["text"].startswith("Read it:")
    assert f"decide {a} {seen['sha256']} APPROVE" in lab.delivered[0] and f"inspect {a} " in lab.delivered[0]
    assert run("reconcile", a) == "Already recorded.\n"
    assert run("decide", a, seen["sha256"], "APPROVE", "Good") == f"Recorded {a} {seen['sha256']} APPROVE\n"
    lab.tick()
    with pytest.raises(l.Refused, match="no unresolved attempt"):
        run("reconcile", a)
    with pytest.raises(l.Refused, match="not pending"):
        run("answer", a, "0" * 12, "accept")
    for wrong, reason in (("wo-1", "wrong order"), ("wo-" + "0" * 32, "No pickup attempt")):
        with pytest.raises(l.Refused, match=reason):
            run("inspect", wrong)
    with pytest.raises(SystemExit, match="serve | status"):
        run("other")
    assert "deliver" not in run("status")
