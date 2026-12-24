"""One local ephemeral text-only thread. No listener, login or persistent configuration."""

from contextlib import ExitStack, contextmanager
from copy import copy
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import tempfile

from . import billing, desktop_transport
from .billing import need
from .codex_activation import Hold
from .codex_app_server import canonical_uuid
from .models import canonical_json, hash_request
from .text_stream import MODEL, TurnStream, forbidden

EFFORT = "medium"
HARNESS = "isolated-text-v1"
BASE = "Complete one self-contained synthetic text task. No access to tools, files or other contexts."
INSTRUCTIONS = "The only input is one JSON object with title, description and payload. Return its answer in plain text. Never perform external actions."
SETTINGS = {
    "model": MODEL,
    "model_provider": "openai",
    "model_reasoning_effort": EFFORT,
    "approval_policy": "never",
    "web_search": "disabled",
    "sandbox_mode": "read-only",
    "forced_login_method": "chatgpt",
    "include_environment_context": False,
    "include_environment_context_time": False,
    "include_apps_instructions": False,
    "include_collaboration_mode_instructions": False,
    "project_doc_max_bytes": 0,
}
OFF = (
    "shell_tool",
    "hooks",
    "plugins",
    "apps",
    "memories",
    "multi_agent_v2",
    "browser_use",
    "computer_use",
    "skill_mcp_dependency_install",
    "unified_exec",
    "remote_control",
    "remote_plugin",
    "tool_suggest",
)
FLAGS = (
    [f"{k}={canonical_json(v)}" for k, v in SETTINGS.items()]
    + [f"features.{k}=false" for k in OFF]
    + ["mcp_servers={}", "notify=[]"]
)
ORIGINS = {"https://chatgpt.com", "https://chatgpt.com/backend-api"}


MESSAGES = {
    **billing.MESSAGES,
    "official_codex_required": "The official Codex CLI was not found on PATH or in the Codex app.",
    "native_binary_required": "Codex was found, but not its program file. Reinstall Codex.",
    "untrusted_executable": "The Codex that was found is inside this kit or the current folder.",
    "experimental_schema_required": "This Codex version cannot describe its isolation options. Update Codex.",
    "upgrade_isolated_text_required": "This Codex version cannot run an isolated text task. Update Codex.",
    "verified_chatgpt_login_required": "Your ChatGPT sign-in in Codex could not be confirmed.",
    "model_or_effort_unavailable": "The agreed model or effort is not available to your account.",
    "effective_settings_unproven": "Codex did not accept the settings this isolated task needs. Your own settings were not changed.",
    "provider_override_active": "Your Codex settings redefine the OpenAI provider, so the account in use cannot be confirmed.",
    "isolation_unconfirmed": "Codex did not confirm an isolated session.",
    "mcp_present": "A tool server is still active in the isolated session.",
    "account_changed": "The Codex sign-in changed during the check.",
    "preflight_changed": "Codex, its sign-in or its settings changed since the check.",
    "consent_mismatch": "The offer is not the one you approved.",
    "consent_expired": "The agreed time has ended.",
    "use_resume": "This offer was already accepted. Resume it instead.",
    "reconcile_before_resume": "The last task has no confirmed outcome. Check with the owner before anything else runs.",
    "no_confirmed_result": "No finished result is recorded on this computer.",
    "stopped": "This offer was stopped on this computer.",
}


def _places(system, env):
    """Known installations outside PATH, as (folder, pattern). Only evidence from this project.

    The two desktop bundles are the ones already in use on the enrolled Mac and
    Windows hosts. Needs a live check: the per-user Applications folder, and the
    Homebrew and npm folders, which are those package managers' usual defaults.
    """
    app = "ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    if system == "Darwin":
        home = env.get("HOME")
        return [
            ("/Applications", app),
            *([(home, "Applications/" + app)] if home else []),
            ("/opt/homebrew/bin", "codex"),
            ("/usr/local/bin", "codex"),
        ]
    if system == "Windows":
        return [
            # Each desktop update adds a directory with a new name.
            *([(env["LOCALAPPDATA"], "OpenAI/Codex/bin/*/codex.exe")] if env.get("LOCALAPPDATA") else []),
            *([(env["APPDATA"], "npm/codex.cmd")] if env.get("APPDATA") else []),
        ]
    return []


def _on_path(name, path):
    """Every match in search order, because the first one may be refused."""
    folders = path.split(os.pathsep) if path else []
    if folders and os.name == "nt" and os.curdir not in folders:
        folders.insert(0, os.curdir)  # Windows looks here first.
    for folder in folders:
        # An empty entry is the current folder. A bare name would search PATH again.
        exe = shutil.which(os.path.join(folder or os.curdir, name))
        if exe:
            yield Path(exe)


def _found(system, env):
    for name in ("codex.exe", "codex.cmd") if system == "Windows" else ("codex",):
        yield from _on_path(name, env.get("PATH", ""))
    for folder, pattern in _places(system, env):
        if Path(folder).is_dir():
            yield from sorted(
                (p for p in Path(folder).glob(pattern) if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )


def _native(found, system):
    """The actual vendor program, not an npm wrapper whose target can change."""
    if found.suffix.lower() == ".cmd":
        # npm exposes a .cmd shim. Invoke only the vendor executable, never the shell.
        names = {"amd64": ("x64", "x86_64"), "arm64": ("arm64", "aarch64")}
        distro, arch = names.get(platform.machine().lower(), ("", ""))
        found = (
            found.parent
            / "node_modules/@openai/codex/node_modules/@openai"
            / ("codex-win32-" + distro)
            / "vendor"
            / (arch + "-pc-windows-msvc")
            / "bin/codex.exe"
        )
    need(found.is_absolute() and found.is_file(), "official_codex_required")
    path = found.resolve()
    if system != "Windows" and path.name == "codex.js":
        arch = platform.machine().lower()
        arch = "aarch64" if arch == "arm64" else arch
        suffix = {"x86_64": "x64", "aarch64": "arm64"}.get(arch)
        tag = {"Linux": "linux", "Darwin": "darwin"}.get(system)
        need(tag and suffix, "native_binary_required")
        triple = arch + ("-unknown-linux-musl" if tag == "linux" else "-apple-darwin")
        pkg = path.parent.parent
        name = f"codex-{tag}-{suffix}"
        choices = [
            base / "vendor" / triple / sub / "codex"
            for base in (pkg / "node_modules/@openai" / name, pkg.parent / name, pkg)
            for sub in ("bin", "codex")
        ]
        matches = {p.resolve() for p in choices if p.is_file()}
        need(len(matches) == 1, "native_binary_required")
        path = matches.pop()
    with path.open("rb") as binary:
        need(binary.read(2) != b"#!", "native_binary_required")
    need(
        not path.is_relative_to(Path.cwd())
        and not path.is_relative_to(Path(__file__).resolve().parents[1]),
        "untrusted_executable",
    )
    return path


def _binary(folder, system=None, env=os.environ):
    """The first installation that passes every check. PATH first, then the known places."""
    system = system or platform.system()
    problem, tried = None, set()
    for found in _found(system, env):
        try:
            path = _native(found, system)
            if path in tried:
                continue
            tried.add(path)
            with tempfile.TemporaryDirectory(dir=folder) as scratch:
                _schema(path, Path(scratch))
            return path
        except Hold as exc:
            problem = problem or exc
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            # A damaged or foreign program must not hide a working one.
            problem = problem or Hold("native_binary_required")
    raise problem or Hold("official_codex_required")


def _env():
    # Retain the local sign-in location and OS runtime, never API, gateway or worker variables.
    allowed = {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "APPDATA",
        "LOCALAPPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "LC_ALL",
        "CODEX_HOME",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    }
    return {k: v for k, v in os.environ.items() if k in allowed}


def _schema(binary, folder):
    schema = folder / "schema"
    home = folder / "schema-home"
    home.mkdir(mode=0o700)
    r = subprocess.run(
        [
            str(binary),
            "app-server",
            "generate-json-schema",
            "--experimental",
            "--out",
            str(schema),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=folder,
        env=dict(_env(), CODEX_HOME=str(home)),
        timeout=30,
    )
    need(r.returncode == 0, "experimental_schema_required")
    for name, fields in (
        (
            "ThreadStartParams",
            {
                "isolatedDynamicTools",
                "dynamicTools",
                "selectedCapabilityRoots",
                "environments",
                "allowProviderModelFallback",
                "runtimeWorkspaceRoots",
                "ephemeral",
            },
        ),
        (
            "ThreadStartResponse",
            {
                "isolatedDynamicTools",
                "instructionSources",
                "runtimeWorkspaceRoots",
                "reasoningEffort",
            },
        ),
        (
            "TurnStartParams",
            {
                "clientUserMessageId",
                "effort",
                "environments",
                "model",
                "serviceTierForTurn",
            },
        ),
    ):
        f = schema / "v2" / (name + ".json")
        need(
            f.is_file() and fields <= json.loads(f.read_bytes())["properties"].keys(),
            "upgrade_isolated_text_required",
        )


# Display only. Never grants permission to process a notification. A name is
# shown when it reads like a protocol name. Anything else becomes its digest.
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{0,40}(/[A-Za-z][A-Za-z0-9]{0,40}){0,4}")


def _label(method):
    if _NAME.fullmatch(method):
        return method
    return "sha256:" + sha256(method.encode("utf-8", errors="surrogatepass")).hexdigest()


class _Unclean(Hold):
    """The writer is gone, but did not exit normally. A finished answer survives this."""


class _Pipe(desktop_transport._Transport):
    """The shared pipe reader handles fragmented frames on all three platforms."""

    def __init__(self, proc, choice=billing.INCLUDED_ONLY):
        super().__init__(proc, None, None)
        self.deadline = float("inf")
        self.stream = None
        self.event = self.operation = None
        self.close_failed = False
        self.allowance = billing.Allowance(choice)
        self.before = self.paid_by = None  # Set when the turn is sent.
        self.reread = False
        self.ignored = set()

    @property
    def finished(self):
        return self.stream is not None and self.stream.ended

    @property
    def answered(self):
        return self.stream is not None and self.stream.answer is not None

    def __enter__(self):
        return self

    def __exit__(self, typ, exc, tb):
        # On a hold, reap the writer but never let a queued reply or a
        # secondary close failure overwrite the first failing event.
        try:
            self.close(drain=exc is None)
        except Exception as close_error:
            self.close_failed = True
            if exc is None and not (self.finished and isinstance(close_error, _Unclean)):
                close_error.text_diagnostic = self.diagnostic()
                raise
        if exc is not None:
            exc.text_diagnostic = self.diagnostic()

    def diagnostic(self):
        details = dict(
            operation=self.operation,
            close_failed=self.close_failed,
            event_method=None,
            ignored=sorted(self.ignored),
        )
        if isinstance(self.event, str):
            label = _label(self.event)
            details["event_method"] = label
            if label.startswith("sha256:"):
                details.update(event_method="unknown", method_sha256=label[7:])
        return details

    def receive(self, deadline):
        return super().receive(min(deadline, self.deadline))

    def _notify(self, msg):
        """Hold on evidence against isolation, identity or payment. Keep the name of the rest."""
        m = self.event = msg.get("method")
        need(isinstance(m, str), "native_invalid_frame")
        params = msg.get("params")
        p = {} if params is None else params
        need(isinstance(p, dict), "native_invalid_frame")
        known = True
        if "id" in msg:
            # A text-only turn has nothing to ask its host. Never answer.
            need(self.finished, "unexpected_host_request")
            known = False
        elif m == "error" or "error" in msg:
            # Codex reports its own reconnects this way too.
            known = False
            if not (self.finished or p.get("willRetry") is True):
                raise Hold("native_provider_error")
        elif m == "remoteControl/status/changed":
            need(self.finished or p.get("status") == "disabled", "remote_control_active")
        elif m == "account/rateLimits/updated":
            try:
                self.allowance.update(p.get("rateLimits"), running=self.before is not None)
            except Hold:
                # Whatever happens to usage now, the answer is already complete.
                if not self.answered:
                    raise
        elif m == "account/updated":
            # The turn waits for a fresh identity read, and one always follows the answer.
            need(self.finished or p.get("authMode") == "chatgpt", "account_changed")
            self.reread = self.reread or p.get("reason") != "workspaceRoutingReady"
        elif self.stream is not None:
            known = self.stream(m, p)
        else:
            need(not forbidden(m), "native_unexpected_event")
            known = False
        if not known:
            self.ignored.add(_label(m))
        self.event = None

    def rpc(self, method, **params):
        self.operation = method
        if method == "turn/start":
            # A later sparse update can remove the last available route.
            # Only a new full snapshot can restore ordinary eligibility.
            need(not self.reread, "account_changed")
            self.paid_by = self.allowance.route()
            self.before = copy(self.allowance)
        return self._call(method, **params)

    def close(self, *, drain=True):
        if self.process.stdin and not self.process.stdin.closed:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                self.failed = True
        try:
            code = self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            code = None
        self.reader.join(2)
        need(not self.reader.is_alive(), "unconfirmed_writer_close")
        if code != 0 and not self.finished:
            raise _Unclean("unconfirmed_writer_close")
        # Observe any trailing event that raced the final readback.
        while drain and not self.frames.empty():
            line = self.frames.get_nowait()
            if line is None:
                break
            need(line.endswith(b"\n"), "invalid_trailer")
            self._notify(
                desktop_transport.parse_strict_json_object(line.decode("utf8"))
            )
        if code != 0:
            raise _Unclean("unconfirmed_writer_close")


def _catalog(rpc):
    cursor = None
    seen = set()
    while True:
        result = rpc(
            "model/list", includeHidden=False, **({"cursor": cursor} if cursor else {})
        )
        for item in result["data"]:
            if (
                item.get("model") == MODEL
                and item.get("hidden") is False
                and any(
                    v["reasoningEffort"] == EFFORT
                    for v in item["supportedReasoningEfforts"]
                )
            ):
                return
        cursor = result.get("nextCursor")
        need(cursor and cursor not in seen, "model_or_effort_unavailable")
        seen.add(cursor)


def _active(cfg):
    """Process-only overrides for the user's settings that would reach this session.

    Hooks are off with their feature flag, so any that are defined are inactive.
    A provider entry other than the one in use is inactive too.
    """
    flags, servers = [], cfg.get("mcp_servers") or {}
    if cfg.get("service_tier") not in (None, "", "default"):
        flags.append('service_tier="default"')
    on = sorted(k for k, v in servers.items() if not isinstance(v, dict) or v.get("enabled") is not False)
    if on:
        # One table, so a name containing a dot is still one name. JSON strings are TOML strings.
        flags.append("mcp_servers={" + ",".join(json.dumps(k) + "={enabled=false}" for k in on) + "}")
    return flags


def _settings(rpc, cwd):
    cfg = rpc("config/read", cwd=cwd, includeLayers=False)["config"]
    features = cfg.get("features") or {}
    need(not (cfg.get("model_providers") or {}).get("openai"), "provider_override_active")
    base = (cfg.get("chatgpt_base_url") or "").rstrip("/")
    need(
        all(
            k in cfg and canonical_json(cfg[k]) == canonical_json(v)
            for k, v in SETTINGS.items()
        )
        and all(features.get(k) is False for k in OFF)
        and not cfg.get("notify")
        and base in ORIGINS,
        "effective_settings_unproven",
    )
    # Only what this session relies on. Other preferences may change between check and use.
    return hash_request([FLAGS, BASE, INSTRUCTIONS, base]), cfg


def _identity(rpc, challenge):
    a = rpc("account/read", refreshToken=False)
    user = a.get("account") or {}
    route = a.get("workspaceRouting") or {}
    subject = a.get("userId") or user.get("email")
    account = route.get("chatgptAccountId")
    need(
        user.get("type") == "chatgpt"
        and a.get("requiresOpenaiAuth") is True
        and subject
        and account
        and route.get("backendOrigin", "").rstrip("/") in ORIGINS,
        "verified_chatgpt_login_required",
    )
    return hash_request([challenge, subject, account, user.get("planType"), route]), account


def _account(rpc, challenge, allowance=None):
    """Who is signed in, and whether the owner's billing choice can pay for a turn now."""
    allowance = billing.Allowance() if allowance is None else allowance
    identity, account = _identity(rpc, challenge)
    allowance.read(rpc("account/rateLimits/read"), account)
    allowance.route()
    return identity


class _Override(Exception):
    """Start this child again with these flags. Nothing is written to the user's settings."""

    def __init__(self, flags):
        super().__init__("override")
        self.flags = flags


class TextSession:
    def __init__(self, pipe, cwd, binary, challenge, *, overridden=False):
        self.pipe = pipe
        self.rpc = pipe.rpc
        self.cwd = cwd
        self.sent = False
        self.challenge = challenge
        init = self.rpc(
            "initialize",
            clientInfo=dict(name="swarmarium", version="1"),
            capabilities={"experimentalApi": True},
        )
        pipe._send(dict(method="initialized", params={}))
        self.settings, cfg = _settings(self.rpc, cwd)
        self.disabled = set(cfg.get("mcp_servers") or {})
        active = _active(cfg)
        if active:
            need(not overridden, "effective_settings_unproven")
            raise _Override(active)
        self.account = _account(self.rpc, challenge, pipe.allowance)
        _catalog(self.rpc)
        pipe.stream = TurnStream()
        response = self.rpc(
            "thread/start",
            model=MODEL,
            modelProvider="openai",
            allowProviderModelFallback=False,
            cwd=cwd,
            runtimeWorkspaceRoots=[],
            approvalPolicy="never",
            sandbox="read-only",
            environments=[],
            ephemeral=True,
            isolatedDynamicTools=True,
            dynamicTools=[],
            selectedCapabilityRoots=[],
            baseInstructions=BASE,
            developerInstructions=INSTRUCTIONS,
        )
        t = response["thread"]
        self.tid = canonical_uuid(t["id"])
        self.version = t["cliVersion"]
        pipe.stream.bind(self.tid)
        sandbox = response.get("sandbox") or {}
        need(
            response.get("isolatedDynamicTools") is True
            and response.get("instructionSources") == []
            and response.get("runtimeWorkspaceRoots") == []
            and response.get("model") == MODEL
            and response.get("reasoningEffort") == EFFORT
            and response.get("modelProvider") == "openai"
            and response.get("approvalPolicy") == "never"
            and response.get("cwd") == cwd
            and response.get("serviceTier") in (None, "default")
            and sandbox.get("type") == "readOnly"
            and sandbox.get("networkAccess") is False,
            "isolation_unconfirmed",
        )
        self._thread(t)
        self.ready()
        self.proof = dict(
            harness=HARNESS,
            version=self.version,
            binary_sha256=binary,
            challenge=challenge,
            account_sha256=self.account,
            settings_sha256=self.settings,
            platform=init["platformOs"],
            model=MODEL,
            effort=EFFORT,
            billing=pipe.allowance.billing,
            tools=[],
            turns=0,
        )

    def _thread(self, t):
        need(
            t["id"] == self.tid
            and t["cliVersion"] == self.version
            and t["model"] == MODEL
            and t["modelProvider"] == "openai"
            and t["reasoningEffort"] == EFFORT
            and t["source"] in ("vscode", "appServer")
            and t["originator"] == "swarmarium"
            and t["cwd"] == self.cwd
            and t["ephemeral"] is True
            and t["environments"] == []
            and all(
                t.get(k) is None
                for k in (
                    "projectId",
                    "path",
                    "attachedToThreadId",
                    "parentThreadId",
                    "forkedFromId",
                )
            )
            and t["status"]["type"] == "idle"
            and not t["status"].get("activeFlags")
            and t["canAcceptDirectInput"] is True
            and t["preview"] == ""
            and t["turns"] == [],
            "unclean_thread",
        )

    def _unchanged(self, identity):
        settings, cfg = _settings(self.rpc, self.cwd)
        need(
            settings == self.settings and not _active(cfg) and identity == self.account,
            "changed_identity_or_settings",
        )
        listing = self.rpc("mcpServerStatus/list", threadId=self.tid, limit=100)
        need(
            not listing.get("nextCursor")
            and all(
                s.get("name") in self.disabled
                and not any(s.get(k) for k in ("tools", "resources", "resourceTemplates"))
                for s in listing["data"]
            ),
            "mcp_present",
        )

    def controls(self):
        self.pipe.reread = False
        self._unchanged(_account(self.rpc, self.challenge, self.pipe.allowance))

    def confirm(self):
        """After the answer. Verify who and what ran it. Usage is recorded, never judged."""
        identity, account = _identity(self.rpc, self.challenge)
        self._unchanged(identity)
        return self.pipe.before.report(
            self.pipe.paid_by, lambda: self.rpc("account/rateLimits/read"), account
        )

    def ready(self):
        need(not self.sent, "already_sent")
        self.controls()
        self._thread(
            self.rpc("thread/read", threadId=self.tid, includeTurns=False)["thread"]
        )
        # The exclusive fresh ephemeral stream has no queue or history API (-32600).


@contextmanager
def _process(binary, cwd, flags, choice):
    argv = [str(binary), "app-server", "--listen", "stdio://"]
    for flag in flags:
        argv += ["-c", flag]
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        with _Pipe(child, choice) as pipe:
            yield pipe


@contextmanager
def opened(challenge, choice=billing.INCLUDED_ONLY):
    with tempfile.TemporaryDirectory(prefix="text-check-") as tmp:
        folder = Path(tmp).resolve()
        binary = _binary(folder)
        with binary.open("rb") as f:
            digest = file_digest(f, "sha256").hexdigest()
        cwd = folder / "empty"
        cwd.mkdir(mode=0o700)
        with ExitStack() as stack:
            pipe = stack.enter_context(_process(binary, cwd, FLAGS, choice))
            try:
                session = TextSession(pipe, str(cwd), digest, challenge)
            except _Override as override:
                # Active settings are only known once Codex has read them. No thread exists yet.
                stack.pop_all().close()
                pipe = stack.enter_context(_process(binary, cwd, FLAGS + override.flags, choice))
                session = TextSession(pipe, str(cwd), digest, challenge, overridden=True)
            session.executable = str(binary)
            yield session


def check_host(choice=billing.INCLUDED_ONLY):
    with opened(secrets.token_hex(32), choice) as session:
        return dict(
            state="ready",
            proof=session.proof,
            turns=0,
            allowance=session.pipe.allowance.route(),
            executable=getattr(session, "executable", None),
        )
