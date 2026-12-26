"""One worker, several shares: which one takes an order.

REAL: the hub, the journal, local consent, the folder handoff and the manifest harness.
SIMULATED: altered hub answers (`FlakyPort`), and `ScriptedHarness` where named.
"""

import unittest
from dataclasses import replace

from swarm import OrderSpec, Policy, Terms, new_token
from swarm import local_consent as consent
from swarm.harness import EXCHANGE_CAPABILITIES, NotSent
from swarm.journal import Journal
from swarm.loopback import LoopbackClient, serve
from swarm.manifest_harness import ManifestHarness, manifest
from swarm.runner import Runner
from test_runner import NOW, Base, FlakyPort, ScriptedHarness


def local(share_id, harness, **terms):
    return consent.LocalShare(share_id, "demo", harness, **terms)


def refuse(job):
    raise NotSent("SIMULATED")


class Selection(Base):
    """`own` is the older share and names the folder handoff. `m` names the manifest."""

    def setUp(self):
        super().setUp()
        self.share("m", "ana-laptop")
        self.allow(local("own", "handoff"), local("m", "manifest"))
        self.manifest = ManifestHarness()
        self.use(handoff=self.harness, manifest=self.manifest)

    def use(self, **harnesses):
        self.runner = Runner(self.laptop_port, self.journal, self.consent_path, harnesses,
                             project="demo", clock=self.clock)

    def taken(self, order="o1"):
        """(share, harness) of the one attempt on this order."""
        attempt = self.only(order=order)
        return attempt.share_id, attempt.harness

    def tick(self, **skipped):
        tick = self.runner.tick()
        self.assertEqual((tick.skipped, tick.hub), (skipped, None))
        return tick

    def claims(self):
        return [args[1] for op, args in self.laptop_port.calls if op == "claim"]


class BestFit(Selection):
    def test_each_order_goes_to_the_harness_made_for_it(self):
        spec = self.order("list", kind="manifest")
        self.order("cite")
        self.tick()
        self.assertEqual((self.taken("list"), self.taken("cite")),
                         (("m", "manifest"), ("own", "handoff")))
        self.assertEqual(self.only("settled", "list").result, manifest(spec))
        self.assertEqual(self.outbox(), [self.only("running", "cite").attempt_id])
        self.assertEqual(self.claims(), ["list", "cite"])

    def test_the_owners_own_words_come_before_the_harnesss(self):
        self.allow(local("own", "handoff", kinds=("manifest",)), local("m", "manifest"))
        self.order(kind="manifest")
        self.tick()
        self.assertEqual(self.taken(), ("own", "handoff"))

    def test_the_owner_naming_a_kind_decides_between_two_general_harnesses(self):
        self.use(handoff=ScriptedHarness(), manifest=ScriptedHarness())
        self.allow(local("own", "handoff"), local("m", "manifest", kinds=("citation",)))
        self.order("named")
        self.order("other", kind="essay")
        self.tick()
        self.assertEqual((self.taken("named"), self.taken("other")),
                         (("m", "manifest"), ("own", "handoff")))

    def test_equal_fits_go_to_the_older_share_whatever_the_file_says(self):
        self.use(handoff=ScriptedHarness(), manifest=ScriptedHarness())
        shares = [local("own", "handoff"), local("m", "manifest")]
        for order in ("o1", "o2"):
            self.allow(*shares)
            shares.reverse()
            self.order(order)
            self.tick()
            self.assertEqual(self.taken(order), ("own", "handoff"))

    def test_over_the_loopback_transport(self):
        """REAL sockets. The transport carries every option without knowing about them."""
        code, token = new_token(), new_token()
        self.ana.enroll("tower", "ana", ("worker",), code)
        self.hub.join(code, token)
        for share_id in ("own", "m"):
            self.ana.withdraw(share_id)
            self.share(f"t-{share_id}", "tower")
        self.allow(local("t-own", "handoff"), local("t-m", "manifest"))
        self.order(kind="manifest")
        with serve(self.hub.access) as port:
            self.laptop_port.port = client = LoopbackClient(port, token)
            self.assertEqual([o.share_id for o in client.offers()], ["t-own", "t-m"])
            self.tick()
        self.assertEqual(self.taken(), ("t-m", "manifest"))
        self.only("settled")


class Exclusions(Selection):
    """A share that may not take the order never does, and never hides one that may."""

    def test_the_first_share_is_excluded_here(self):
        cases = {"revoked": dict(revoked=True), "expired": dict(expires_at=NOW),
                 "kinds": dict(kinds=("citation",)), "total": dict(max_total=0),
                 "open": dict(max_open=0), "unknown-harness": dict(harness="gone")}
        for name, terms in cases.items():
            with self.subTest(name):
                self.allow(local("own", **{"harness": "handoff", **terms}), local("m", "manifest"))
                self.order(name, kind="manifest")
                self.tick()
                self.assertEqual(self.taken(name), ("m", "manifest"))
        self.allow(local("m", "manifest"))
        self.order("missing", kind="manifest")
        self.tick()
        self.assertEqual(self.taken("missing"), ("m", "manifest"))
        self.assertEqual(self.outbox(), [])

    def test_the_better_fit_is_excluded_here(self):
        """The general share is still the owner's consent, so ordinary handoff continues."""
        for name, terms in {"revoked": dict(revoked=True), "kinds": dict(kinds=("other",)),
                            "expired": dict(expires_at=NOW)}.items():
            with self.subTest(name):
                self.allow(local("own", "handoff"), local("m", "manifest", **terms))
                self.order(name, kind="manifest")
                self.tick()
                self.assertEqual(self.taken(name), ("own", "handoff"))

    def test_the_hub_excludes_a_share(self):
        """Both sides' terms, withdrawal and limits decide what is offered at all."""
        self.order("before", kind="manifest")
        self.ana.withdraw("m")
        self.share("narrow", "ana-laptop", kinds=("citation",))
        self.share("full", "ana-laptop", max_attempts=0)
        self.allow(local("own", "handoff"),
                   *(local(s, "manifest") for s in ("m", "narrow", "full")))
        self.assertEqual([o.share_id for o in self.laptop_port.port.offers()], ["own"])
        self.tick()
        self.assertEqual(self.taken("before"), ("own", "handoff"))
        self.share("again", "ana-laptop")
        self.ana.withdraw("own")
        self.allow(local("own", "handoff"), local("again", "manifest"))
        self.order("after", kind="manifest")
        self.tick()
        self.assertEqual(self.taken("after"), ("again", "manifest"))

    def test_the_project_policy_excludes_every_share(self):
        self.ana.set_policy(1, Policy(kinds=("citation",)))
        self.order(kind="manifest")
        self.tick()
        self.assertEqual(self.claims(), [])

    def test_a_needed_capability_must_be_granted_and_present(self):
        web = Terms(capabilities=("web",))
        self.ana.offer_share("web", "ana-laptop", web)
        self.ana.consent("web", web)
        capable = ScriptedHarness()
        probe = capable.probe
        capable.probe = lambda: replace(probe(), capabilities=EXCHANGE_CAPABILITIES | {"web"})
        self.use(handoff=self.harness, manifest=self.manifest, web=capable)
        self.allow(local("own", "web"), local("m", "web"), local("web", "handoff"))
        self.order(needs=("web",))
        self.tick(o1="capability_unavailable")  # granted by one share, present behind another
        self.allow(local("own", "handoff"), local("m", "manifest"), local("web", "web"))
        self.tick()
        self.assertEqual(self.taken(), ("web", "web"))

    def test_all_refused_is_one_reason_and_no_claim(self):
        self.order(kind="manifest")
        m = local("m", "manifest", revoked=True)
        self.allow(local("own", "handoff", kinds=("citation",)), m)
        self.tick(o1="local_kind_not_shared")  # the first share's reason
        self.allow(m)
        self.tick(o1="local_share_missing")
        self.allow(local("own", "handoff", revoked=True), m)
        self.tick(o1="local_share_revoked")
        self.consent_path.write_bytes(b"{")
        self.tick(o1="local_consent_unreadable")
        self.assertEqual((self.claims(), self.journal.attempts("demo")), ([], []))

    def test_another_persons_order_only_reaches_a_confined_harness(self):
        ben = self.enroll(self.ana, "ben", "ben", "creator")
        spec = OrderSpec("manifest", "Do it.", inputs={"a": b"theirs"})
        ben.create_order("theirs", spec)
        self.tick()
        self.assertEqual(self.taken("theirs"), ("m", "manifest"))
        self.allow(local("own", "handoff"), local("m", "manifest", revoked=True))
        ben.create_order("later", spec)
        self.tick(later="unconfined_cross_owner")
        self.assertEqual(self.outbox(), [])


class OneIntent(Selection):
    """However many options there are, an order is claimed at most once in a tick."""

    def test_repeated_and_scattered_offers(self):
        self.order("list", kind="manifest")
        self.order("cite")
        offers = self.laptop_port.port.offers()
        self.laptop_port.offers = lambda: offers[::-1] + offers * 2  # SIMULATED
        self.tick()
        self.assertEqual(sorted(self.claims()), ["cite", "list"])
        self.assertEqual((self.taken("list"), self.taken("cite")),
                         (("m", "manifest"), ("own", "handoff")))

    def test_a_refused_claim_waits_for_the_next_tick(self):
        self.order(kind="manifest")
        self.laptop_port.before["claim"] = lambda: self.ana.withdraw("m")
        self.tick(o1="withdrawn")
        self.assertEqual((self.only("refused").reason, self.claims()), ("withdrawn", ["o1"]))
        self.tick()
        self.assertEqual([(a.state, a.share_id) for a in self.journal.attempts("demo")],
                         [("refused", "m"), ("running", "own")])

    def test_a_refused_send_waits_for_the_next_tick(self):
        self.manifest.start = refuse
        self.order(kind="manifest")
        self.tick(o1="harness_not_sent")
        self.assertEqual((self.only("released").share_id, self.claims()), ("m", ["o1"]))
        self.assertEqual(self.outbox(), [])

    def test_a_limit_used_by_one_order_counts_for_the_next(self):
        self.allow(local("own", "handoff"), local("m", "manifest", max_total=1))
        self.order("first", kind="manifest")
        self.order("second", kind="manifest")
        self.tick()
        self.assertEqual((self.taken("first"), self.taken("second")),
                         (("m", "manifest"), ("own", "handoff")))

    def test_two_runners_naming_different_shares_still_send_once(self):
        """The hub's one claim per order holds whichever share each of them names."""
        self.order(kind="manifest")
        stale = self.laptop_port.port.offers()
        self.tick()
        with Journal(self.dir / "other.db", runner_id="ana-laptop", owner="ana") as other:
            port = FlakyPort(self.laptop_port.port)
            port.offers = lambda: stale
            self.allow(local("own", "handoff"))
            Runner(port, other, self.consent_path, {"handoff": self.harness}, project="demo",
                   clock=self.clock).tick()
            [attempt] = other.attempts("demo")
        self.assertEqual((attempt.share_id, attempt.state, attempt.reason),
                         ("own", "refused", "already_claimed"))
        self.assertEqual(self.outbox(), [])


class Fallback(Selection):
    """The preferred share turns out not to do. Once it is proven that nothing was sent,
    the same revision goes to another share that the owner allows."""

    def attempts(self):
        return [(a.share_id, a.state) for a in self.journal.attempts("demo")]

    def test_an_input_too_large_for_the_preferred_share_goes_to_another_at_once(self):
        self.allow(local("own", "handoff"), local("m", "manifest", max_input_bytes=1))
        self.order(kind="manifest")
        self.tick()
        self.assertEqual((self.taken(), self.claims()), (("own", "handoff"), ["o1"]))

    def test_so_it_does_if_the_hub_does_not_state_the_size(self):
        self.allow(local("own", "handoff"), local("m", "manifest", max_input_bytes=1))
        self.order(kind="manifest")
        offers = self.laptop_port.port.offers
        self.laptop_port.offers = lambda: [replace(o, input_bytes=None) for o in offers()]
        self.tick(o1="local_input_too_large")  # found out only after the claim
        self.assertEqual((self.only("rejected").share_id, self.hub_state()), ("m", "open"))
        self.tick()
        self.assertEqual(self.attempts(), [("m", "rejected"), ("own", "running")])
        self.assertEqual(self.outbox(), [self.journal.attempts("demo")[1].attempt_id])

    def test_a_harness_that_refused_is_replaced_by_another(self):
        self.manifest.start = refuse
        self.order(kind="manifest")
        self.tick(o1="harness_not_sent")
        self.tick()
        self.assertEqual(self.attempts(), [("m", "released"), ("own", "running")])
        self.assertEqual(len(self.outbox()), 1)
        self.order("o2", kind="manifest")  # which says nothing about the next order
        self.tick(o2="harness_not_sent")
        self.assertEqual(self.only("released", "o2").share_id, "m")

    def test_every_harness_gets_its_turn_until_one_sends(self):
        last = ScriptedHarness()
        self.share("z", "ana-laptop")
        self.allow(local("own", "handoff"), local("m", "manifest"), local("z", "last"))
        self.harness.start = self.manifest.start = last.start = refuse
        self.use(handoff=self.harness, manifest=self.manifest, last=last)
        self.order(kind="manifest")
        for _ in range(6):
            self.tick(o1="harness_not_sent")
        self.assertEqual(self.attempts(), [(s, "released") for s in ("m", "own", "z")] * 2)
        del last.start
        for _ in range(2):
            self.tick(o1="harness_not_sent")
        self.tick()
        self.assertEqual(self.attempts()[6:],
                         [("m", "released"), ("own", "released"), ("z", "running")])
        self.assertEqual(len(last.sent), 1)

    def test_a_share_the_owner_did_not_allow_is_never_the_replacement(self):
        self.allow(local("own", "handoff", revoked=True), local("m", "manifest"))
        self.manifest.start = refuse
        self.order(kind="manifest")
        for _ in range(5):
            self.tick(o1="harness_not_sent")
        self.assertEqual((self.attempts(), self.outbox()), ([("m", "released")] * 5, []))
        del self.manifest.start
        self.tick()
        self.assertEqual(self.attempts()[5:], [("m", "settled")])

    def test_a_send_that_may_have_happened_is_never_given_to_another(self):
        unclear = ScriptedHarness()
        unclear.start_error = TimeoutError("SIMULATED")
        self.use(handoff=self.harness, manifest=unclear)
        self.allow(local("own", "handoff"), local("m", "manifest", kinds=("manifest",)))
        self.order(kind="manifest")
        offers = self.laptop_port.port.offers()
        self.laptop_port.offers = lambda: offers  # SIMULATED: the hub keeps offering it
        self.tick()
        for _ in range(5):
            self.tick(o1="uncertain")
        self.assertEqual((self.attempts(), self.outbox()), ([("m", "uncertain")], []))
        self.assertEqual(len(unclear.sent), 1)


class Cost(Selection):
    CALLS = ["resume", "offers", "claim", "brief", "begin", "report"]

    def count_checks(self):
        counts = {}

        def count(name, harness):
            probe = harness.probe

            def counted():
                counts[name] = counts.get(name, 0) + 1
                return probe()
            harness.probe = counted

        count("handoff", self.harness)
        count("manifest", self.manifest)
        return counts

    def test_one_share_makes_exactly_the_calls_it_always_made(self):
        self.ana.withdraw("m")
        self.allow(local("own", "handoff"))
        counts = self.count_checks()
        self.order()
        self.tick()
        self.assertEqual([op for op, _ in self.laptop_port.calls], self.CALLS)
        self.assertEqual(counts, {"handoff": 3})  # before the claim, before and after `begin`

    def test_more_shares_cost_one_check_per_harness_and_no_hub_calls(self):
        self.share("m2", "ana-laptop")
        self.allow(local("own", "handoff"), local("m", "manifest"), local("m2", "manifest"))
        counts = self.count_checks()
        self.order(kind="essay")
        self.tick()
        self.assertEqual([op for op, _ in self.laptop_port.calls], self.CALLS)
        self.assertEqual(counts, {"handoff": 3, "manifest": 1})


if __name__ == "__main__":
    unittest.main()
