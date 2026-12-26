"""The hub's contract as one suite that can run on any storage. SQLite is the only one today.

The shared cases are in the modules named in `CONTRACT` and reach storage only through
`HubCase.factory`. What is particular to SQLite (the file, its rows, killed processes) is in
`test_hub_sqlite.py`. Normal discovery runs both, once. To run only the shared cases, from
the repository root:

    python -B -m unittest discover -s tests -p hub_contract.py

To run them on another storage, write a class with the four methods of `SQLiteProject` and
add a test module that holds just this, plus any cases particular to that storage:

    from hub_contract import contract

    def load_tests(loader, tests, pattern):
        tests.addTests(contract(loader, OtherProject))
        return tests

Every `OtherProject()` must be a separate, empty place for one project. Every `open` must be
an independent handle, because the races depend on it: never return or share an earlier one.
Handles have the public interface of `Hub`, and read the time only from `clock`.
"""

from __future__ import annotations

import importlib
import tempfile
import threading
import unittest
from pathlib import Path

from swarm import Hub, OrderSpec, Policy, SwarmError, Terms, new_id, new_token, sha256_hex

CONTRACT = ("test_hub", "test_hub_races", "test_submission_receipt")
SPEC = OrderSpec("citation", "Find the source.", "Name the page.", {"a.txt": b"line\r\n\x00"})


class SQLiteProject:
    """A place for one project. It holds none until `create`."""

    def __init__(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.path = Path(self._folder.name) / "project.db"

    def create(self, project_id, owner_id, principal, token, **options) -> Hub:
        """Create the project and return a first handle. `options`: `policy` and `clock`."""
        return Hub.create(self.path, project_id, owner_id, principal, token, **options)

    def open(self, **options) -> Hub:
        """A new, independent handle on the existing project. `options`: `clock`."""
        return Hub(self.path, **options)

    def remove(self) -> None:
        """Delete everything. Called once, after every handle is closed."""
        self._folder.cleanup()


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class HubCase(unittest.TestCase):
    """Ana owns the project and a worker. Ben is a second person with his own worker."""

    factory = SQLiteProject
    policy = Policy()

    def setUp(self) -> None:
        self.project = self.factory()
        self.addCleanup(self.project.remove)
        self.clock = Clock()
        self.tokens = {"ana": new_token()}
        self.hub = self.project.create(
            "demo", "ana", "ana", self.tokens["ana"], policy=self.policy, clock=self.clock,
        )
        self.addCleanup(lambda: self.hub.close())
        self.enroll("ana", "planner", "ana", "creator")
        self.enroll("ana", "checker", "ana", "reviewer")
        self.enroll("ana", "ana-desk", "ana", "worker")
        self.enroll("ana", "ben", "ben", "participant")
        self.enroll("ben", "ben-laptop", "ben", "worker")

    def enroll(self, by: str, actor_id: str, principal: str, *roles: str) -> None:
        code, self.tokens[actor_id] = new_token(), new_token()
        self.as_(by).enroll(actor_id, principal, roles, code)
        self.hub.join(code, self.tokens[actor_id])

    def as_(self, actor_id: str):
        return self.hub.access(self.tokens[actor_id])

    def restart(self) -> None:
        self.hub.close()
        self.hub = self.project.open(clock=self.clock)

    def share(self, share_id: str, worker: str, offered=Terms(), consented=Terms()) -> None:
        self.as_("ana").offer_share(share_id, worker, offered)
        self.as_("ben" if worker.startswith("ben") else "ana").consent(share_id, consented)

    def order(self, order_id: str = "o1", spec: OrderSpec = SPEC) -> None:
        self.as_("planner").create_order(order_id, spec)

    def claim(self, worker: str = "ben-laptop", order_id: str = "o1", share_id: str = "s1") -> str:
        attempt_id = new_id()
        order = self.as_("ana").order(order_id)
        self.as_(worker).claim(
            attempt_id, order_id, order.revision, order.input_digest, share_id
        )
        return attempt_id

    def begun(self, *args: str, **kwargs: str) -> str:
        attempt_id = self.claim(*args, **kwargs)
        self.as_(args[0] if args else "ben-laptop").begin(attempt_id)
        return attempt_id

    def submit(self, attempt_id: str, content: bytes = b"answer", worker="ben-laptop", **kw):
        return self.as_(worker).submit(attempt_id, content, sha256_hex(content), **kw)

    def attempt(self, attempt_id: str):
        return next(a for a in self.as_("ana").attempts() if a.attempt_id == attempt_id)

    def settled(self) -> dict[str, int | None]:
        """Units charged, for every settled attempt in the project."""
        return {a.attempt_id: a.settled_units for a in self.as_("ana").attempts() if a.settled}

    def status(self, order_id: str = "o1") -> str:
        return self.as_("ana").order(order_id).status

    def refuses(self, error: type[SwarmError], code: str, call, *args, **kwargs) -> None:
        with self.assertRaises(error) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def race(self, *calls) -> list[str]:
        """Run calls together, each on its own handle. Returns 'ok' or the error code."""
        # The timeout matters if a handle cannot be opened: the others must not wait for it.
        barrier, results = threading.Barrier(len(calls), timeout=30), [""] * len(calls)

        def run(index, actor_id, call):
            with self.project.open(clock=self.clock) as hub:
                access = hub.access(self.tokens[actor_id])
                barrier.wait()
                try:
                    call(access)
                    results[index] = "ok"
                except SwarmError as error:
                    results[index] = error.code
                except Exception as error:  # surfaced by the assertion in the test
                    results[index] = repr(error)

        threads = [threading.Thread(target=run, args=(i, *c)) for i, c in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        return results


def contract(loader: unittest.TestLoader, factory: type = SQLiteProject) -> unittest.TestSuite:
    """Every shared case, on `factory`, reported under the module that defines `factory`."""
    suite = unittest.TestSuite()
    for name in CONTRACT:
        module = importlib.import_module(f"{__package__}.{name}" if __package__ else name)
        for case in vars(module).values():
            if (isinstance(case, type) and issubclass(case, HubCase)
                    and case.__module__ == module.__name__):
                bound = {"factory": factory, "__module__": factory.__module__}
                suite.addTests(loader.loadTestsFromTestCase(type(case.__name__, (case,), bound)))
    return suite


def load_tests(loader, tests, pattern):
    return contract(loader)
