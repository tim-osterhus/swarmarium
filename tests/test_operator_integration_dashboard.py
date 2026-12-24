"""The owner dashboard over the owner's own project homes. Real SQLite stores, and the shipped page's own code under Node."""
import importlib.util
import json
import re
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from owner import owner_origin as origin
from owner import owner_store
from owner import queues as dashboard

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dashboard_lab", ROOT / "checks/test.py")
kit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit)
READS = ("get_attention", "list_attention", "project_snapshot", "get_briefing", "list_activity", "get_evidence")


@pytest.fixture
def lab(tmp_path, monkeypatch):
    root = tmp_path / "owned"
    root.mkdir(mode=0o700)
    with kit.lab(root) as x:
        monkeypatch.setattr(dashboard, "ROOT", x.root)
        monkeypatch.setattr(dashboard, "DISPOSABLE", True)
        yield x


def renew(project="alpha"):
    """Renewal gives every open order its exact read binding."""
    assert kit.owner.maintain(project, 90000000) == "renewed"


def pins(project="alpha"):
    path = dashboard.home(project) / "creator-read.json"
    value = json.loads(path.read_text())
    return path, value if isinstance(value, list) else [value]


def discover(project="alpha"):
    return dashboard.call(project, "me", {}, dashboard={})


def look(project, order, generation, operation="project_snapshot", **options):
    return dashboard.call(project, operation, dict(options, work_order_id=order),
                          dashboard=dict(project_id=project, work_order_id=order, generation=generation))


def bind(tmp_path, value):
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    path = state / "operator.json"
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return origin.operator_binding(state)


# Discovery and selection.


def test_one_unpinned_order_hides_only_itself(lab):
    a, b, c = lab.add("First"), lab.add("Second"), lab.add("Third")
    renew()
    path, saved = pins()
    kept = [p for p in saved if p["work_order_id"] != b]
    path.write_text(json.dumps(kept))
    seen = discover()
    assert {o["work_order_id"] for o in seen["read_orders"]} == {a, c}
    assert set(seen) == {"project_id", "read_orders"}
    for order in seen["read_orders"]:
        assert look("alpha", order["work_order_id"], order["generation"])["work_order_id"] == order["work_order_id"]
        with pytest.raises(PermissionError):
            look("alpha", order["work_order_id"], order["generation"] + 1)
    hidden = next(p for p in saved if p["work_order_id"] == b)
    for operation in READS:
        with pytest.raises(PermissionError):
            look("alpha", b, hidden["generation"], operation)
        with pytest.raises(PermissionError):
            dashboard.call("alpha", operation, dict(work_order_id=b))

    # One exact order keeps the single shape, although the access covers more.
    path.write_text(json.dumps(kept[0]))
    seen = discover()
    assert set(seen) == {"project_id", "read_order_id", "read_generation", "title"}
    assert seen["read_order_id"] == kept[0]["work_order_id"]
    assert look("alpha", seen["read_order_id"], seen["read_generation"])["status"] == "OPEN"


@pytest.mark.parametrize("change", [dict(generation=99), dict(grant_id="another")])
def test_no_exact_order_is_refused(lab, change):
    a = lab.add()
    with pytest.raises(PermissionError):
        discover()  # Not bound yet.
    renew()
    path, (pin,) = pins()
    path.write_text(json.dumps(pin | change))
    with pytest.raises(PermissionError):
        discover()
    with pytest.raises(PermissionError):
        look("alpha", a, pin["generation"])
    path.unlink()
    with pytest.raises(PermissionError):
        discover()


def test_titles_are_short_and_belong_to_exact_orders_only(lab):
    a, b = lab.add("Core:\n  Read ‮ the README"), lab.add("x" * 200)
    c = lab.add("Hidden title")
    renew()
    path, saved = pins()
    path.write_text(json.dumps([p for p in saved if p["work_order_id"] != c]))
    seen = discover()
    titles = {o["work_order_id"]: o["title"] for o in seen["read_orders"]}
    assert titles[a] == "Core: Read the README"
    assert set(titles) == {a, b} and len(titles[b]) == 60 and titles[b].startswith("x" * 50)
    assert "Hidden" not in json.dumps(seen)


def test_large_header_drops_titles_and_keeps_every_order(browser):
    rows = [dict(work_order_id="wo-%032x" % n, generation=1, title="é" * 60) for n in range(60)]
    small = dict(project_id="alpha", read_orders=rows[:2])
    assert json.loads(origin.orders_header(small)) == small
    for summary in (dict(project_id="alpha", read_orders=rows),
                    [dict(project_id="alpha", read_orders=rows),
                     dict(project_id="beta", read_order_id="wo-" + "f" * 32, read_generation=1, title="One")]):
        text = origin.orders_header(summary)
        assert text.isascii() and "title" not in text
        found = json.loads(text)
        first = found[0] if isinstance(found, list) else found
        assert [r["work_order_id"] for r in first["read_orders"]] == [r["work_order_id"] for r in rows]
    assert rows[0]["title"]  # The caller's records are not changed.

    # Past the size where titles go, the list is longer. No order is left out, here or in the page's picker.
    many = [dict(work_order_id="wo-%032x" % n, generation=1, title="Order") for n in range(300)]
    text = origin.orders_header(dict(project_id="alpha", read_orders=many))
    assert len(text) > 16384 and "title" not in text
    with browser(None) as act:
        act("orders", text)
        options = act("tab", "inbox")["options"][1:]
    assert options == [f"{r['work_order_id']} · generation 1" for r in many]


# operator.json.


def test_binding_for_one_project(lab, tmp_path):
    a = lab.add("One")
    renew()
    read = bind(tmp_path, dict(project="alpha", creator_orders=True))
    seen = read.discover()
    assert isinstance(seen, dict) and seen["read_order_id"] == a
    chosen = dict(project_id="alpha", work_order_id=a, generation=seen["read_generation"])
    assert read("project_snapshot", {}, chosen)["work_order_id"] == a
    with pytest.raises(PermissionError):
        read("project_snapshot", {}, dict(chosen, project_id="beta"))


def test_binding_for_several_projects(lab, tmp_path):
    a = lab.add("In alpha")
    b, c = lab.add("In beta", "beta"), lab.add("Also in beta", "beta")
    renew()
    renew("beta")
    read = bind(tmp_path, dict(projects=["alpha", "beta", "missing"], creator_orders=True))
    alpha, beta = read.discover()
    assert (alpha["project_id"], alpha["read_order_id"], alpha["title"]) == ("alpha", a, "In alpha")
    assert beta["project_id"] == "beta" and {o["work_order_id"] for o in beta["read_orders"]} == {b, c}
    for order in beta["read_orders"]:
        chosen = dict(project_id="beta", work_order_id=order["work_order_id"], generation=order["generation"])
        assert read("project_snapshot", {}, chosen)["project_id"] == "beta"
        with pytest.raises(PermissionError):
            read("project_snapshot", {}, dict(chosen, project_id="alpha"))

    # One unreadable project hides only itself.
    connection = dashboard.home("alpha") / "connection.json"
    saved = connection.read_text()
    connection.write_text("{}")
    assert [p["project_id"] for p in read.discover()] == ["beta"]
    connection.write_text(saved)

    # Only a project in the owner's list, although the other home is readable.
    narrow = bind(tmp_path, dict(projects=["alpha"], creator_orders=True))
    assert [p["project_id"] for p in narrow.discover()] == ["alpha"]
    with pytest.raises(PermissionError):
        narrow("project_snapshot", {}, chosen)
    # The earlier process keeps no access after the file changed.
    assert read.discover() == []
    with pytest.raises(PermissionError):
        read("project_snapshot", {}, chosen)


@pytest.mark.parametrize("value", [
    dict(projects=[], creator_orders=True), dict(projects=["alpha", "alpha"], creator_orders=True),
    dict(projects=["alpha", "../beta"], creator_orders=True), dict(projects=["alpha", 1], creator_orders=True),
    dict(projects="alpha", creator_orders=True), dict(projects=[["alpha"]], creator_orders=True),
    dict(projects=["alpha"], creator_orders=1), dict(projects=["alpha"]),
    dict(project="alpha", projects=["alpha"], creator_orders=True), dict(project=["alpha"], creator_orders=True),
])
def test_invalid_scope_is_refused(tmp_path, value):
    assert bind(tmp_path, value) is None


def test_view_header_lists_each_project(lab, tmp_path):
    """The signed-in owner's own requests, through the same api the page uses."""
    from werkzeug.test import EnvironBuilder
    from werkzeug.wrappers import Request

    a, b = lab.add("In alpha"), lab.add("In beta", "beta")
    renew()
    renew("beta")
    read = bind(tmp_path, dict(projects=["alpha", "beta"], creator_orders=True))
    path = tmp_path / "state/storage.json"
    path.write_text('{"storage": "local"}')
    path.chmod(0o600)
    owner_store.initialize(path, owner_store.Identity("https://synthetic.cloudflareaccess.com", "a" * 64,
                                                      "owner@example.invalid", "00000000-0000-4000-8000-000000000001"))
    owner_store.administer(path, "enable", {})
    sessions, binding, cookie = {}, "", ""

    def post(op, data):
        headers = {"Origin": origin.ORIGIN, "X-Personal-Binding": binding, "Cookie": cookie}
        req = Request(EnvironBuilder(path="/owner/v1/" + op, method="POST", json=data, headers=headers).get_environ())
        with owner_store.transaction(path) as db:
            return origin.api(req, db, owner_store.owner(db)[1], owner_store.now_ms() + 600000, None,
                              operator_read=read, operator_sessions=sessions)

    started = post("start", {})
    binding, cookie = started.json["binding"], started.headers["Set-Cookie"].split(";")[0]
    view = post("view", {})
    assert view.status_code == 200 and view.headers["X-Owner-Operator"] == "1"
    listed = json.loads(view.headers["X-Owner-Orders"])
    assert [(p["project_id"], p["read_order_id"], p["title"]) for p in listed] == [
        ("alpha", a, "In alpha"), ("beta", b, "In beta")]
    body = dict(operation="project_snapshot", options={}, project_id="beta", work_order_id=b,
                generation=listed[1]["read_generation"])
    assert post("operator", body).json["work_order_id"] == b
    assert post("operator", dict(body, project_id="alpha")).status_code == 404


# A paused project.


def test_paused_project_still_shows_its_orders(lab):
    a = lab.add()
    renew()
    (dashboard.home("alpha") / "paused").touch()
    seen = discover()
    chosen = a, seen["read_generation"]
    snapshot = look("alpha", *chosen)
    assert snapshot["status"] == "OPEN"
    reference = snapshot["attention"]
    assert look("alpha", *chosen, "list_attention")["items"][0]["item_id"] == reference["item_id"]
    assert look("alpha", *chosen, "get_attention", reference=reference)["revision"] == reference["revision"]
    assert look("alpha", *chosen, "get_briefing", since=None)["changes"]
    assert look("alpha", *chosen, "list_activity", since=None)["events"]
    with pytest.raises(Exception, match="No authorized evidence"):
        look("alpha", *chosen, "get_evidence", reference=reference)
    assert dashboard.call("alpha", "me", {})["active"] is True
    assert dashboard.call("alpha", "work_status", dict(work_order_id=a))["status"] == "OPEN"
    with pytest.raises(Exception, match="(?i)launch"):
        dashboard.call("alpha", "launch_status", dict(launch_id="unknown"))
    for operation, data in (("create_work_order", dict(title="No", description="", idempotency_key="z")),
                            ("request_worker", {}), ("cancel_launch", {}), ("unknown", {})):
        with pytest.raises(PermissionError):
            dashboard.call("alpha", operation, data)
    assert [o["id"] for o in kit.owner.inbox("alpha")["orders"]] == [a]


# The page. Its whole operator view runs against a scripted document. Every reply comes from this process.

HARNESS = r"""
import {createInterface} from 'node:readline'
class Fake {
  constructor(tag) { this.tag=tag; this.kids=[]; this.dataset={}; this.attributes={}; this.open=false; this.value='' }
  get children() { return this.kids.filter(k=>k instanceof Fake) }
  get options() { return this.children }
  get lastChild() { return this.kids.at(-1) }
  get textContent() { return this.kids.map(k=>k instanceof Fake?k.textContent:k).join('\n') }
  set textContent(v) { this.kids=[String(v)] }
  set innerHTML(v) { throw Error('markup') }
  take(xs) { for (const x of xs) if (x instanceof Fake) { x.remove(); x.parent=this }; return xs }
  append(...xs) { this.kids.push(...this.take(xs)) }
  add(x) { this.append(x) }
  replaceChildren(...xs) { this.kids=[]; this.append(...xs) }
  insertBefore(x,before) { this.take([x]); this.kids.splice(this.kids.indexOf(before),0,x) }
  remove() { if (this.parent) this.parent.kids=this.parent.kids.filter(k=>k!==this); this.parent=null }
  replaceWith(x) { const p=this.parent; if (x===this) return; x.remove?.(); p.kids[p.kids.indexOf(this)]=x; x.parent=p; this.parent=null }
  setAttribute(k,v) { this.attributes[k]=v }
  removeAttribute(k) { delete this.attributes[k] }
  showModal() { this.open=true }
  close() { this.open=false }
  focus() {}
}
const {mountOperator} = await import(process.argv[2])
globalThis.document = {hidden:false,createElement:tag=>new Fake(tag)}
globalThis.Option = class extends Fake { constructor(label,value) { super('option'); this.textContent=label; this.value=value } }
const timers = new Map()
let made = 0
globalThis.setTimeout = (run,ms) => { timers.set(++made,{run,ms}); return made }
globalThis.clearTimeout = id => timers.delete(id)
const lines = createInterface({input:process.stdin})[Symbol.asyncIterator]()
const say = x => process.stdout.write(JSON.stringify(x)+'\n')
const next = async () => JSON.parse((await lines.next()).value)
let pending = 0
globalThis.fetch = async (url,{body}) => {
  pending++
  say({request:JSON.parse(body)})
  const {status,value} = await next()
  pending--
  const headers = {'content-type':'application/json','cache-control':'private, no-store'}
  return {status,headers:{get:k=>headers[k.toLowerCase()]},json:async()=>value}
}
const page = mountOperator({display:'Owner',binding:'b',expires:Date.now()+600000},new Fake('section'),
  status=>say({session:status}))
const all = n => [n,...n.children.flatMap(all)]
const find = test => all(page.root).find(test)
const turn = () => new Promise(done=>setImmediate(done))
const settle = async () => { for (let quiet=0; quiet<10;) { await turn(); quiet=pending?0:quiet+1 } }
while (true) {
  const {act,value} = await next()
  if (act==='stop') process.exit(0)
  if (act==='orders') page.setOrders(value)
  if (act==='tab') find(n=>n.dataset.tab===value).onclick()
  if (act==='choose') { const s=find(n=>n.tag==='select'); s.value=s.options[value].value; s.onchange() }
  if (act==='open') find(n=>n.className==='item').onclick()
  if (act==='later') { const due=[...timers].filter(([,t])=>t.ms===1500); for (const [id,t] of due) { timers.delete(id); t.run() } }
  await settle()
  const text = n => n?n.textContent:null
  const dialog = find(n=>n.tag==='dialog')
  say({view:text(find(n=>n.id==='view')),row:text(find(n=>n.className==='item')),
    sheet:dialog?.open?text(dialog):null,capability:text(find(n=>/^capability/.test(n.className??''))),
    readiness:text(find(n=>['readiness','brief'].includes(n.className))),projection:text(find(n=>n.id==='projection')),
    chosen:find(n=>n.tag==='select')?.value ?? null,
    options:find(n=>n.tag==='select')?.options.map(text) ?? []})
}
"""


@pytest.fixture
def browser(tmp_path):
    if not shutil.which("node"):
        pytest.skip("needs node")

    @contextmanager
    def opened(answer):
        """answer(operation, options, selection) returns one reply, or raises to refuse it."""
        folder = tmp_path / "page"
        folder.mkdir(exist_ok=True)
        source = (ROOT / "owner/public/app.js").read_text("utf8")
        (folder / "app.mjs").write_text(source + "\nexport {mountOperator}\n", "utf8")
        (folder / "harness.mjs").write_text(HARNESS, "utf8")
        node = subprocess.Popen(["node", str(folder / "harness.mjs"), (folder / "app.mjs").as_uri()],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf8")

        def send(value):
            node.stdin.write(json.dumps(value) + "\n")
            node.stdin.flush()

        def act(name, value=None):
            send(dict(act=name, value=value))
            while True:
                line = node.stdout.readline()
                assert line, "The page stopped"
                said = json.loads(line)
                if "request" not in said:
                    return said
                body = said["request"]
                operation, options = body.pop("operation"), body.pop("options")
                try:
                    reply = dict(status=200, value=answer(operation, options, body))
                except Exception:
                    reply = dict(status=404, value=dict(state="unavailable"))
                send(reply)

        try:
            yield act
        finally:
            node.kill()
            node.communicate()

    return opened


OID, LAUNCH = "wo-" + "a" * 32, "launch-1"
HASH = "c" * 64


class Order:
    """One order as Core projects it: the same item, snapshot, briefing and history shapes."""

    def __init__(self, launched=False, **changes):
        self.events = [dict(seq=1, kind="created", at_ms=1000, revision=1, input_sha256=HASH)]
        self.present = ["order"]
        self.item = dict(
            item_id=OID, revision="r1", project_id="alpha", work_order_id=OID, workstream="controlled",
            source_revision=1, submission_revision=0, state="open", kind="fyi", waiting_on=None, reason="NOT_DISPATCHED",
            recommendation="No dispatch is recorded.", consequence="No assignment has started.", options=[], actions=[],
            decision_surface=None, dependencies=[], independent_work=[], last_recorded_ms=1000, status="OPEN",
            review_state=None, evidence_ref=None)
        if launched:
            self.launch()
        self.item.update(changes)
        self.alter = {}  # operation -> change to its reply

    def launch(self):
        self.present = ["order", "launch"]
        self.events = [dict(seq=n, kind=kind, at_ms=1000 * n, mode="policy", revision=1)
                       for n, kind in enumerate(("requested", "approved", "admitted", "acknowledged", "running"), 1)]
        self.item.update(
            item_id=LAUNCH, revision="r2", status="CLAIMED", kind="blocker", waiting_on="contributor", reason="IN_PROGRESS",
            recommendation="Check current consent, availability and the budget window.", dependencies=["IN_PROGRESS"],
            consequence="Pickup depends on current eligibility.", last_recorded_ms=5000, submission_revision=None,
            authorization=dict(mode="policy", decision="authorized", next="wait", reason="POLICY_MATCH", policy_revision=1,
                               policy_state="active", order_version=1, input_sha256=HASH),
            execution=dict(task="owner-agent-v1", mode="configured", intake="create_work_order", scope="owner",
                           progress_count=0, provider_verified=False),
            capability=dict(required=[], demonstrated=[], unmet=[], scope="owner", qualification="not_required",
                            reason="NO_REQUIREMENT", next="wait", order_version=1, policy_revision=1, proof_revision=1,
                            expires_at_ms=4102444800000))

    def pickup(self, state, detail, reason=None, waiting_on="owner", kind="blocker"):
        self.item["pickup"] = dict(state=state, detail=detail)
        if reason:
            self.item.update(reason=reason, waiting_on=waiting_on, kind=kind, recommendation=detail,
                             dependencies=[reason], options=[], actions=[], decision_surface=None)
        self.item["revision"] += "-" + state
        return self

    def submit(self):
        self.events.append(dict(seq=len(self.events) + 1, kind="submitted", at_ms=9000, revision=1))
        self.item.update(status="SUBMITTED", reason="REVIEW_REQUIRED", waiting_on="reviewer", kind="approval", revision="r3",
                         recommendation="Verify the submitted bytes on the review surface.", submission_revision=1,
                         review_state="PENDING", dependencies=["REVIEW_REQUIRED"], last_recorded_ms=9000)
        return self

    def answer(self, operation, options, selection=None):
        item, events = self.item, self.events
        point = lambda n: dict(item_id=item["item_id"], revision=item["revision"], seq=n, prefix="p%d" % n)
        cutoff, since = point(len(events)), options.get("since")
        if since and since["item_id"] != item["item_id"]:
            raise PermissionError
        start = since["seq"] if since else 0
        summary = {k: item[k] for k in (
            "project_id", "work_order_id", "source_revision", "status", "review_state", "waiting_on", "reason",
            "independent_work", "last_recorded_ms", "evidence_ref", "authorization", "capability", "execution",
            "listener", "pickup") if k in item}
        summary.update(scope="single_order", cutoff=cutoff, attention=dict(item_id=item["item_id"], revision=item["revision"]),
                       coverage=dict(present=self.present, unknown=["other_workstreams"], knowledge_exchange="off"))
        reply = json.loads(json.dumps(dict(
            project_snapshot=summary, list_attention=dict(items=[item], cutoff=cutoff), get_attention=item,
            list_activity=dict(events=events[start:], cursor=cutoff, more=False, cutoff=cutoff),
            get_briefing=dict(summary, changes=events[start:], summary="Order brief.",
                              superseded=bool(since and since["revision"] != item["revision"])))[operation]))
        self.alter.get(operation, lambda r: None)(reply)
        return reply


PICKUPS = [
    ("unrouted", "NOT_ROUTED", "owner", "blocker", "No route for this order"),
    ("waiting", "PICKUP_WAITING", "controller", "blocker", "Waiting for pickup"),
    ("held", "PICKUP_HELD", "owner", "blocker", "Pickup held"),
    ("paused", "PICKUP_PAUSED", "owner", "blocker", "Pickup paused"),
    ("offline", "LISTENER_OFFLINE", "owner", "blocker", "Listener offline"),
    ("awaiting approval", "OWNER_INPUT_REQUIRED", "owner", "approval", "Your approval is needed"),
    ("uncertain", "RECONCILE", "controller", "blocker", "Attempt unresolved"),
]
DETAIL = "Exact words from the listener."


@pytest.mark.parametrize("launched", [False, True])
@pytest.mark.parametrize("state,reason,who,kind,title", PICKUPS)
def test_each_pickup_reason_names_the_next_step(browser, state, reason, who, kind, title, launched):
    order = Order(launched).pickup(state, DETAIL, reason, who, kind)
    with browser(order.answer) as act:
        seen = act("tab", "inbox")
        assert title in seen["readiness"] and "Next step\n" + DETAIL in seen["readiness"]
        assert "No action is required" not in seen["view"] and "Execution is unconfirmed" not in seen["view"]
        assert "Waiting on " + who in seen["row"] and title in seen["row"]
        assert json.loads(seen["projection"])["pickup"] == dict(state=state, detail=DETAIL)
        sheet = act("open")["sheet"]
        assert "Waiting on " + who in sheet and title in sheet and DETAIL in sheet
        assert "No action is required" not in sheet


def test_order_without_a_listener_is_unchanged(browser):
    with browser(Order().answer) as act:
        seen = act("tab", "inbox")
        assert seen["readiness"] == "Open · not dispatched\nOrder creation is the only event so far. No action is required."
        assert "Order details" in seen["row"] and "View reference" in seen["row"]
        assert "pickup" not in json.loads(seen["projection"])
        assert "Order creation is the only event so far. No action is required." in act("open")["sheet"]


def test_running_order_is_unchanged(browser):
    plain, running = Order(True), Order(True).pickup("running", "The turn is running.")
    with browser(plain.answer) as act:
        expected = act("tab", "inbox")["readiness"]
    with browser(running.answer) as act:
        assert act("tab", "inbox")["readiness"] == expected


def test_deferred_review_shows_why(browser):
    order = Order(True).submit().pickup("awaiting review", "The reviewer's thread is busy.")
    with browser(order.answer) as act:
        assert "The reviewer's thread is busy." not in act("tab", "inbox")["readiness"]
    order.item["recommendation"] = order.item["pickup"]["detail"]
    with browser(order.answer) as act:
        seen = act("tab", "inbox")
        assert "Independent review needed" in seen["readiness"]
        assert "Next step\nThe reviewer's thread is busy." in seen["readiness"]
        assert "The reviewer's thread is busy." in act("open")["sheet"]


UNAVAILABLE = "View unavailable\nAccess or the order changed. Select a view to check again."


def other(reply):
    target = reply["items"][0] if "items" in reply else reply
    target["pickup"] = dict(state="held", detail="Changed on the way.")


@pytest.mark.parametrize("operation", ["project_snapshot", "list_attention", "get_briefing"])
@pytest.mark.parametrize("listener", [True, False])
def test_mismatched_pickup_is_refused(browser, operation, listener):
    order = Order().pickup("held", DETAIL, "PICKUP_HELD") if listener else Order()
    order.alter[operation] = other
    with browser(order.answer) as act:
        assert act("tab", "inbox")["view"] == UNAVAILABLE


@pytest.mark.parametrize("launched", [False, True])
@pytest.mark.parametrize("change", [
    dict(waiting_on="contributor"), dict(waiting_on=None), dict(kind="fyi"), dict(recommendation="Do something else."),
    dict(options=["approve"]), dict(actions=["approve"]), dict(decision_surface="owner"), dict(dependencies=[]),
    dict(pickup=None), dict(pickup=dict(state="held")), dict(pickup=dict(state="held", detail=DETAIL, extra=1)),
    dict(pickup=dict(state="", detail=DETAIL)),
])
def test_inconsistent_pickup_is_refused(browser, launched, change):
    order = Order(launched).pickup("held", DETAIL, "PICKUP_HELD")
    order.item.update(change)
    with browser(order.answer) as act:
        assert act("tab", "inbox")["view"] == UNAVAILABLE


@pytest.mark.parametrize("change", [
    dict(waiting_on="owner"), dict(kind="blocker"), dict(status="CLAIMED"), dict(options=["approve"]),
    dict(review_state="PENDING"), dict(capability=dict(scope="owner")), dict(reason="IN_PROGRESS"),
    dict(pickup=dict(state="held", detail=DETAIL)),
])
def test_order_without_a_launch_keeps_its_strict_shape(browser, change):
    with browser(Order(**change).answer) as act:
        assert act("tab", "inbox")["view"] == UNAVAILABLE


@pytest.mark.parametrize("state,reason,who,kind,title", [(None,) * 5, *PICKUPS[1:3]])
def test_open_view_follows_the_order_into_its_first_launch(browser, state, reason, who, kind, title):
    order = Order()
    if state:
        order.pickup(state, DETAIL, reason, who, kind)
    with browser(order.answer) as act:
        act("tab", "inbox")
        if state:
            order.pickup("paused", "Paused for now.", "PICKUP_PAUSED")
            assert "Next step\nPaused for now." in act("later")["readiness"]
        order.launch()
        order.pickup("held", "A new hold.", "PICKUP_HELD") if state else order.item.pop("pickup", None)
        seen = act("later")
        assert ("Next step\nA new hold." if state else "Start requested") in seen["readiness"]
        assert "worker capability" in seen["view"].lower()


def test_interrupted_first_view_recovers_after_the_launch(browser):
    order = Order().pickup("waiting", DETAIL, "PICKUP_WAITING", "controller")
    order.alter["list_attention"] = lambda reply: reply.update(items=[])
    with browser(order.answer) as act:
        assert act("tab", "inbox")["view"] == UNAVAILABLE
        order.alter.clear()
        order.launch()
        order.pickup("held", "A new hold.", "PICKUP_HELD")
        assert "Next step\nA new hold." in act("tab", "inbox")["readiness"]
        # An event history that never belonged to this order is still refused.
        order.item["item_id"] = "launch-2"
        assert act("later")["view"] == UNAVAILABLE


def test_starting_order_moves_on_by_itself(browser):
    """The listener says running for a moment before the launch is on record."""
    order = Order().pickup("running", "Running now.")
    with browser(order.answer) as act:
        seen = act("tab", "inbox")
        assert "Starting" in seen["readiness"] and "Running now." in seen["readiness"] and "Starting" in seen["row"]
        assert "No action is required" not in seen["view"]
        assert "Starting" in act("open")["sheet"]
        order.launch()
        order.pickup("running", "Running now.")
        assert "Start requested" in act("later")["readiness"]


@pytest.mark.parametrize("state", ["awaiting review", "review uncertain", "held", "something new"])
def test_other_states_need_a_launch_or_their_own_reason(browser, state):
    with browser(Order().pickup(state, DETAIL).answer) as act:
        assert act("tab", "inbox")["view"] == UNAVAILABLE


@pytest.mark.parametrize("operation", ["project_snapshot", "list_attention", "get_briefing", "list_activity"])
def test_launch_recorded_between_two_reads_shows_by_itself(browser, operation):
    order, moved = Order().pickup("running", "Running now."), []

    def answer(asked, options, selection):
        reply = order.answer(asked, options)
        if asked == operation and armed and not moved:
            moved.append(asked)
            order.launch()
            order.pickup("running", "Running now.")
        return reply

    armed = []
    with browser(answer) as act:
        armed.append(True)
        assert "Start requested" in act("tab", "inbox")["readiness"] and moved


def test_record_that_never_settles_is_refused(browser):
    order, reads = Order().pickup("held", DETAIL, "PICKUP_HELD"), []

    def answer(operation, options, selection):
        reads.append(operation)
        order.item["revision"] = "r%d" % len(reads)
        return order.answer(operation, options)

    with browser(answer) as act:
        assert act("tab", "inbox")["view"] == UNAVAILABLE
        assert len(reads) < 40


@pytest.mark.parametrize("state", ["running", "awaiting review", "review uncertain"])
def test_core_states_without_a_launch(lab, tmp_path, browser, state):
    """What the authority really answers when the listener's state names no blocker."""
    from swarmarium import attention

    a = lab.add("Core: One")
    renew()
    with kit.q.opened("alpha") as (d, store, info):
        attention.record_pickup(store, {a: dict(state=state, detail=DETAIL)}, ttl_ms=60000)
    read = bind(tmp_path, dict(project="alpha", creator_orders=True))
    listed = read.discover()
    snapshot = look("alpha", a, listed["read_generation"])
    assert (snapshot["reason"], snapshot["pickup"]["state"]) == ("NOT_DISPATCHED", state)
    with browser(lambda *asked: read(*asked)) as act:
        act("tab", "inbox")
        act("orders", origin.orders_header(listed))
        seen = act("choose", 1)
        if state != "running":
            assert seen["view"] == UNAVAILABLE
            return
        assert "Starting" in seen["readiness"] and DETAIL in seen["readiness"]
        lab.tick()
        assert seen["readiness"] != act("later")["readiness"] is not None


# Capability.


def test_no_special_capability_required(browser):
    with browser(Order(True).answer) as act:
        panel = act("tab", "inbox")["capability"]
        assert "No special capability required" in panel
        assert not re.search("(?i)verified|qualified|proof|unknown|missing", panel)
        sheet = act("open")["sheet"]
        assert "No special capability required" in sheet and "Verified capability" not in sheet


@pytest.mark.parametrize("change", [
    dict(required=["live_search"], unmet=["live_search"]), dict(demonstrated=["live_search"]), dict(reason="QUALIFIED"),
    dict(next="qualify"), dict(qualification="missing"), dict(qualification="verified", reason="QUALIFIED"),
])
def test_contradictory_capability_is_withheld(browser, change):
    order = Order(True)
    order.item["capability"].update(change)
    with browser(order.answer) as act:
        seen = act("tab", "inbox")
        assert "Held · unknown qualification" in seen["capability"]
        assert "Decision held" in seen["readiness"]


def test_explicit_requirement_is_unchanged(browser):
    order = Order(True)
    order.item["capability"].update(required=["live_search"], demonstrated=["live_search"], qualification="verified", reason="QUALIFIED")
    with browser(order.answer) as act:
        panel = act("tab", "inbox")["capability"]
        assert "Verified capability" in panel and "Live search" in panel


# The order picker.


def row(n, **more):
    return dict(work_order_id="wo-%032x" % n, generation=n, **more)


def test_picker_shows_titles_as_plain_text_and_posts_only_the_selection(browser):
    markup = "<img src=x onerror=alert(1)>"
    asked = []

    def answer(operation, options, selection):
        asked.append(selection)
        raise PermissionError

    with browser(answer) as act:
        act("orders", json.dumps(dict(project_id="alpha", read_orders=[row(1, title=markup), row(2)])))
        seen = act("tab", "inbox")
        assert seen["options"] == ["Choose an order", f"{markup} · {row(1)['work_order_id']} · generation 1",
                                   f"{row(2)['work_order_id']} · generation 2"]
        act("choose", 1)
        assert asked == [dict(project_id="alpha", **row(1))]
        act("orders", json.dumps(dict(project_id="alpha", read_order_id="wo-1", read_generation=1, title="Single")))
        assert act("tab", "inbox")["options"][1] == "Single · wo-1 · generation 1"
        act("orders", json.dumps(dict(project_id="alpha", read_order_id="wo-1", read_generation=1)))
        assert act("tab", "inbox")["options"][1] == "wo-1 · generation 1"


def test_picker_shows_the_project_and_keeps_the_selection(browser):
    asked = []

    def answer(operation, options, selection):
        asked.append(selection)
        raise PermissionError

    alpha = dict(project_id="alpha", read_order_id="wo-1", read_generation=1, title="One")
    beta = dict(project_id="beta", read_orders=[row(2, title="Two"), row(3)])
    with browser(answer) as act:
        act("orders", json.dumps([alpha, beta]))
        seen = act("tab", "inbox")
        assert seen["options"][1:] == ["alpha · One · wo-1 · generation 1",
                                       f"beta · Two · {row(2)['work_order_id']} · generation 2",
                                       f"beta · {row(3)['work_order_id']} · generation 3"]
        chosen = act("choose", 2)["chosen"]
        assert asked[-1] == dict(project_id="beta", **row(2))
        assert act("orders", json.dumps([beta]))["chosen"] == chosen
        assert act("orders", json.dumps([alpha]))["chosen"] == ""


@pytest.mark.parametrize("value", [
    [], [dict(project_id="alpha", read_orders=[row(1)])], dict(project_id="alpha", read_orders=[row(1), row(1)]),
    dict(project_id="alpha", read_orders=[row(1, title=""), row(2)]), dict(project_id="alpha", read_orders=[row(1, title=1), row(2)]),
    dict(project_id="alpha", read_orders=[row(1, title="x" * 500), row(2)]),
    dict(project_id="alpha", read_orders=[row(1, note="x"), row(2)]), dict(project_id="alpha", read_orders=[row(1), row(2)], title="x"),
    [dict(project_id="alpha", read_order_id="wo-1", read_generation=1)] * 2,
    [dict(project_id="alpha", read_order_id="wo-1", read_generation=1), None],
])
def test_malformed_order_list_shows_none(browser, value):
    with browser(None) as act:
        act("orders", json.dumps(value))
        seen = act("tab", "inbox")
        assert seen["options"] == ["Choose an order"] and "Order access unavailable." in seen["view"]


def test_page_reads_real_records(lab, tmp_path, browser):
    """Discovery, selection and every read of an order in a real project home."""
    a = lab.add("Core: Read the README")
    renew()
    read = bind(tmp_path, dict(projects=["alpha", "beta"], creator_orders=True))
    with browser(lambda operation, options, selection: read(operation, options, selection)) as act:
        act("orders", origin.orders_header(read.discover()))
        assert act("tab", "inbox")["options"][1] == f"alpha · Core: Read the README · {a} · generation 2"
        seen = act("choose", 1)
        assert seen["view"] != UNAVAILABLE and a in seen["view"] and seen["row"]
        assert a in act("open")["sheet"]
        lab.tick()
        lab.tick()
        assert act("later")["view"] != UNAVAILABLE
