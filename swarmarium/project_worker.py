"""Contributor-owned, project-only execution. Never run a foreign task on the controller."""

from contextlib import contextmanager
from copy import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from . import agent_review, billing, desktop_transport, owner_agent as owner
from .codex_activation import Hold
from .codex_app_server import canonical_uuid
from .enrollment_cli import read_private_json
from .models import hash_request, validate_sha256
from .participant import now


def require(ok):
    if not ok:
        raise Hold("project_environment_unproven")


# Codex features that reach the contributor's account or devices, past the container.
# Tools installed in the project image, including its own MCP servers, stay available.
OUTSIDE = ("apps", "remote_control", "remote_plugin")
# Only to recognize a pin made while the effort was still part of it.
EFFORTS = (None, "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def _facts(init, account, thread):
    who = account["account"]
    require(
        who.get("type")
        and (account.get("userId") or who.get("email"))
        and init.get("codexHome")
        and thread.get("cwd")
        and thread.get("modelProvider")
    )
    return [
        init["codexHome"],
        account.get("userId"),
        who["type"],
        who.get("email"),
        who.get("workspaceName"),
        thread["projectId"],
        thread["id"],
        thread["cwd"],
        thread["modelProvider"],
        thread["model"],
    ]


def identity(init, account, thread):
    """The two owners compare only this digest, never the local account details."""
    return hash_request(["v2", *_facts(init, account, thread)])


def recognized(pin, init, account, thread):
    """An old pin whose effort alone is unknown still proves every other field."""
    facts = _facts(init, account, thread)
    efforts = {*EFFORTS, thread.get("reasoningEffort")}
    return pin == hash_request(["v2", *facts]) or any(
        pin == hash_request([*facts, effort]) for effort in efforts
    )


def scope_label(profile):
    return hash_request(
        {
            k: profile[k]
            for k in ("installation_id", "project_id", "request_owner", "worker_owner")
        }
    )


def runtime(keys, profile):
    """Local operator pin. Never derive the execution command from project input."""
    return pinned(read_private_json(keys / "runtime.json"), profile)


def pinned(r, profile):
    require(profile["mode"] == "configured" and owner.scope(profile) == "project")
    require(
        set(r)
        == {
            "thread",
            "container",
            "image",
            "broker",
            "network",
            "scope",
            "proof_sha256",
        }
    )
    canonical_uuid(r["thread"])
    for key in ("container", "image", "broker", "network", "proof_sha256"):
        validate_sha256(r[key])
    require(
        r["container"] != r["broker"]
        and r["scope"] == scope_label(profile)
        and r["proof_sha256"] == profile["proof_sha256"]
        and hash_request(r) == profile["configuration_sha256"]
    )
    return r


class ProjectGuest:
    """A dedicated, already commissioned Linux guest, never a host command from an invite.

    The trusted operator keeps the broker ACL, guest image, account, project
    tools and proxy under independent review. No project-controlled mounts,
    Docker socket, general LAN route or host network. No container creation.
    """

    def __init__(self, keys, profile):
        self.profile = profile
        self.path = keys / "runtime.json"
        self.runtime = runtime(keys, profile)
        self.thread = self.runtime["thread"]
        # Use the local engine only. No configurable shell, remote context or runner from a project.
        binary = shutil.which("docker")
        require(
            binary and Path(binary).is_absolute() and Path(binary).parent != Path.cwd()
        )
        socket = "unix:///var/run/docker.sock"
        if os.name == "nt":
            require(Path(binary).suffix.lower() == ".exe")
            socket = "npipe:////./pipe/docker_engine"
        elif sys.platform == "darwin":
            socket = "unix://" + str(Path.home() / ".docker/run/docker.sock")
        self.engine = [binary, "--host", socket]

    def _inspect(self, kind, identifier):
        result = subprocess.run(
            [*self.engine, kind, "inspect", identifier],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
        )
        (record,) = json.loads(result.stdout)
        require(record["Id"] == identifier)
        return record

    def check(self):
        r = self.runtime
        require(
            now() < self.profile["proof_until_ms"] and read_private_json(self.path) == r
        )
        worker = self._inspect("container", r["container"])
        net = self._inspect("network", r["network"])
        host, cfg = worker["HostConfig"], worker["Config"]
        require(
            worker["State"]["Status"] == "running"
            and worker["Image"] == "sha256:" + r["image"]
            and cfg["Labels"]["swarmarium.scope"] == r["scope"]
            and re.fullmatch(r"[1-9][0-9]*(:[1-9][0-9]*)?", cfg["User"])
            and worker["Mounts"] == []
            and not host["Binds"]
            and not host["Devices"]
            and not host.get("DeviceRequests")
            and not host.get("VolumesFrom")
            and not host["Privileged"]
            and not host["CapAdd"]
            and host["CapDrop"] == ["ALL"]
            and host["PidMode"] in ("", "private")
            and host["IpcMode"] in ("private", "none")
            and host["UTSMode"] in ("", "private")
            and not host["PortBindings"]
            and not host.get("PublishAllPorts")
            and not host.get("Links")
            and host["SecurityOpt"]
            in (["no-new-privileges"], ["no-new-privileges=true"])
        )
        (attached,) = worker["NetworkSettings"]["Networks"].values()
        require(
            attached["NetworkID"] == r["network"]
            and net["Driver"] == "bridge"
            and net["Internal"] is True
            and net["EnableIPv6"] is False
            and net["Options"].get("com.docker.network.bridge.gateway_mode_ipv4")
            == "isolated"
            and set(net["Containers"]) == {r["container"], r["broker"]}
            and net["Labels"]["swarmarium.scope"] == r["scope"]
        )
        return owner.project_binding(self.profile)

    def command(self):
        self.check()
        return [
            *self.engine,
            "exec",
            "-i",
            self.runtime["container"],
            "codex",
            "app-server",
            "--listen",
            "stdio://",
            *(arg for name in OUTSIDE for arg in ("-c", f"features.{name}=false")),
        ]


class ProjectThread(agent_review.ConfiguredThread):
    """Keep the ordinary owner-only class closed to shared work."""

    def __init__(self, transport, guest, choice=billing.INCLUDED_ONLY):
        self.guest = guest
        self.allowance = billing.Allowance(choice)
        self.spent = self.usage = None
        super().__init__(
            transport,
            thread_id=guest.thread,
            verify=self._verify,
            observations=self._actions,
        )

    def _usage(self):
        return self.transport._call("account/rateLimits/read")

    def _account(self):
        a = self.transport._call("account/read", refreshToken=False)
        if a["account"].get("type") != "chatgpt":
            raise Hold("verified_chatgpt_login_required")
        return (a.get("workspaceRouting") or {}).get("chatgptAccountId")

    def unpaid(self):
        """Why the owner's billing choice cannot pay for a task now, or None."""
        account, usage = self._account(), self._usage()
        try:
            self.allowance.read(usage, account)
            self.allowance.route()
        except Hold as exc:
            return str(exc)

    def project_binding(self):
        return self.guest.check()

    def _environment(self, p):
        require(owner.project_binding(p) == self.project_binding())

    def _verify(self, p, thread, context):
        return p == self.guest.profile and thread["id"] == self.guest.thread

    def _notify(self, method, params):
        if method == "account/rateLimits/updated":
            try:
                self.allowance.update(params.get("rateLimits"), running=self.stream is not None)
            except Hold as exc:
                self.spent = exc
        super()._notify(method, params)

    def _actions(self, context, run, items):
        # Stream kinds are not independent web citations or tool-specific proof.
        return [
            dict(id=key, tool=kind, at_ms=now(), source=None)
            for key, kind in items.items()
            if kind not in {"reasoning", "agentMessage", "userMessage"}
        ]

    def run(self, p, context, text, guard, progress, deadline):
        # Final consent check, after all remote identity and queue RPCs.
        require(getattr(self.transport, "worker_window", None) is None)
        before, self.spent, self.usage = copy(self.allowance), None, None

        def allowed(operation=None):
            # A turn with tools makes many requests. Stop it when nothing authorized can pay,
            # unless it has already finished.
            if self.spent and not (self.stream is not None and self.stream.ended):
                raise self.spent
            guard(operation)

        self.transport.worker_window = (allowed, deadline)
        try:
            allowed(dict(context=context, action="read_assignment", children=[]))
            result = super().run(p, context, text, allowed, progress, deadline)
        finally:
            self.transport.worker_window = None
        try:
            paid_by, account = before.route(), self._account()
        except Exception:  # noqa: BLE001 - a finished answer does not depend on this report
            return result
        self.usage = before.report(paid_by, self._usage, account)
        return result


@contextmanager
def connected(guest, choice=billing.INCLUDED_ONLY):
    p = guest.profile

    def verify(init, account, metadata):
        # Runs on every read, also after a send. The approved model is part of the pin and
        # gates each send elsewhere. Switching the thread later cannot undo a finished answer.
        approved = {**metadata, "model": p["model"]}
        return (
            metadata["id"] == guest.thread
            and recognized(p["context_sha256"], init, account, approved)
            and now() < p["proof_until_ms"]
        )

    require(guest.check() == owner.project_binding(p))
    with desktop_transport.connected(
        guest.command(), thread_id=guest.thread, verify_identity=verify
    ) as transport:
        config = transport._call("config/read", cwd=transport.binding[-2], includeLayers=False)
        features = config["config"].get("features") or {}
        require(all(features.get(name) is False for name in OUTSIDE))
        yield ProjectThread(transport, guest, choice)
