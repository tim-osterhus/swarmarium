"""Test-only replacement for the prequalified guest. No provider, Docker or real login."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
from swarmarium import contribution, owner_agent, project_worker  # noqa: E402
from tests.test_desktop_transport import PEER  # noqa: E402

TID = "00000000-0000-4000-8000-000000000011"


def context_pin():
    return project_worker.identity(
        dict(codexHome="/example"),
        dict(account=dict(type="chatgpt", email="owner")),
        dict(
            projectId="project",
            id=TID,
            cwd="/example",
            modelProvider="configured",
            model="example",
            reasoningEffort="medium",
        ),
    )


def guest_peer():
    """The shared peer, plus the account and settings reads that project work makes."""
    peer = PEER.replace('open(log, "w"', 'open(log, "a"')
    routing = 'if method == "account/read": result["workspaceRouting"] = dict(chatgptAccountId="billing")'
    extra = """        elif method == "config/read":
            result = dict(config=dict(features=dict(apps=False, remote_control=False, remote_plugin=False)))
        elif method == "account/rateLimits/read":
            result = dict(accountId="billing", ordinaryUsageAllowed=True, rateLimits=dict(
                spendControlReached=False, credits=dict(hasCredits=True, unlimited=False, balance="5")))
"""
    for old, new in (
        ('        elif method == "thread/read":\n', extra + '        elif method == "thread/read":\n'),
        ('        send(id=msg["id"],result=result)\n', "        " + routing + '\n        send(id=msg["id"],result=result)\n'),
    ):
        head, found, tail = peer.rpartition(old)
        assert found
        peer = head + new + tail
    return peer


class SyntheticGuest:
    def __init__(self, keys, profile):
        self.profile = profile
        assert profile["mode"] == "simulation"
        self.thread = TID
        self.root = keys.parent

    def check(self):
        if (self.root / "drift").exists():
            raise project_worker.Hold("project_environment_unproven")
        return owner_agent.project_binding(self.profile)

    def command(self):
        test = self.root / "anonymous.py"
        mode = "lost" if (self.root / "lost").exists() else "fast"
        # Retain method names across separate controller processes.
        test.write_text(guest_peer(), encoding="utf8")
        return [sys.executable, "-IBS", str(test), self.thread, mode, str(self.root / "methods")]


if __name__ == "__main__":
    project_worker.ProjectGuest = SyntheticGuest
    sys.exit(contribution.main())
