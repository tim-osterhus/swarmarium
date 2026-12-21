import io
import json
from pathlib import Path
import re
from unittest.mock import Mock, call

import pytest

from swarmarium import codex_hook
from swarmarium.client import SwarmariumAPIError


@pytest.fixture
def configured_hook(tmp_path, monkeypatch):
    profile = {
        "harness": "codex-cli",
        "version": "1.0",
        "os": "windows",
        "delivery": "next-turn",
        "tools": [],
        "data": [],
        "simulators": [],
        "checks": [],
    }
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    token_path = tmp_path / "token"
    token_path.write_text("local-test-worker-credential\n", encoding="ascii")
    monkeypatch.setenv("SWARMARIUM_URL", "http://127.0.0.1:38123/")
    monkeypatch.setenv("SWARMARIUM_TOKEN_FILE", str(token_path))
    monkeypatch.setenv("SWARMARIUM_PROFILE", str(profile_path))
    monkeypatch.delenv("SWARMARIUM_TOKEN", raising=False)

    client = Mock()
    client.base_url = "http://127.0.0.1:38123"
    client.me.return_value = {"actor_id": "worker-local"}
    client.pickup.return_value = {"messages": []}
    client_factory = Mock(return_value=client)
    monkeypatch.setattr(codex_hook, "SwarmariumClient", client_factory)
    return client_factory, client, profile_path, profile


def _invoke(monkeypatch, event):
    with io.TextIOWrapper(io.BytesIO(json.dumps(event).encode("utf-8"))) as stdin, monkeypatch.context() as ctx:
        ctx.setattr(codex_hook.sys, "stdin", stdin)
        assert codex_hook.main() == 0


@pytest.mark.parametrize("missing", ["SWARMARIUM_URL", "SWARMARIUM_TOKEN_FILE", "SWARMARIUM_PROFILE"])
def test_requires_explicit_opt_in(configured_hook, missing, monkeypatch, capsys):
    factory, client, _, _ = configured_hook
    monkeypatch.delenv(missing)
    monkeypatch.setenv("SWARMARIUM_TOKEN", "an-inline-token-does-not-enable-hooks")
    _invoke(monkeypatch, {"hook_event_name": "SessionStart", "session_id": "local-thread"})
    factory.assert_not_called()
    assert client.mock_calls == []
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("event", [
    [],
    {"hook_event_name": []},
    {"hook_event_name": "Stop"},
    {"hook_event_name": "SessionStart", "session_id": " "},
])
def test_ignores_unhandled_or_invalid_payload(configured_hook, event, monkeypatch, capsys):
    factory, client, _, _ = configured_hook
    _invoke(monkeypatch, event)
    factory.assert_not_called()
    assert client.mock_calls == []
    assert capsys.readouterr() == ("", "")


def test_ignores_malformed_json(configured_hook, monkeypatch, capsys):
    factory, _, _, _ = configured_hook
    with io.TextIOWrapper(io.BytesIO(b'{"not json')) as stdin:
        monkeypatch.setattr(codex_hook.sys, "stdin", stdin)
        assert codex_hook.main() == 0
    factory.assert_not_called()
    assert capsys.readouterr() == ("", "")


def test_session_lifecycle_sends_only_profile_and_static_notice(configured_hook, monkeypatch, capsys):
    factory, client, profile_path, profile = configured_hook
    host_event = {
        "session_id": "raw-host-session-id",
        "prompt": "private prompt",
        "cwd": "private path",
        "transcript_path": "private transcript path",
        "account": "private account",
        "model": "host model",
    }
    _invoke(monkeypatch, {**host_event, "hook_event_name": "SessionStart"})
    factory.assert_called_once_with("http://127.0.0.1:38123/", token="local-test-worker-credential", timeout=0.5)
    assert capsys.readouterr() == ("", "")
    session_id, published = client.publish_session.call_args.args
    assert re.fullmatch("[0-9a-f]{64}", session_id)
    assert published == profile
    assert client.mock_calls == [call.me(), call.publish_session(session_id, profile), call.pickup()]

    # Rotating the credential for the same worker leaves the session identity intact.
    profile_path.with_name("token").write_text("rotated-local-test-credential\n", encoding="ascii")
    client.reset_mock()
    client.pickup.return_value = {"messages": [{"body": "untrusted message body", "id": 1138}]}
    _invoke(monkeypatch, {**host_event, "hook_event_name": "UserPromptSubmit"})
    assert factory.call_args.kwargs["token"] == "rotated-local-test-credential"
    assert client.mock_calls == [call.me(), call.publish_session(session_id, profile), call.pickup()]
    out, err = capsys.readouterr()
    assert not err
    assert json.loads(out) == {"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": "Use Swarmarium pickup to inspect pending messages for this worker.",
    }}

    client.reset_mock()
    _invoke(monkeypatch, {**host_event, "hook_event_name": "SessionEnd"})
    assert client.mock_calls == [call.me(), call.withdraw_session(session_id)]
    assert capsys.readouterr() == ("", "")


def test_session_identity_is_scoped_to_worker_and_authority(configured_hook, monkeypatch):
    _, client, _, _ = configured_hook
    event = {"hook_event_name": "SessionStart", "session_id": "same-local-thread"}
    _invoke(monkeypatch, event)
    first_id = client.publish_session.call_args.args[0]

    client.me.return_value = {"actor_id": "different-worker"}
    _invoke(monkeypatch, event)
    second_id = client.publish_session.call_args.args[0]

    client.me.return_value = {"actor_id": "worker-local"}
    client.base_url = "http://127.0.0.1:38124"
    monkeypatch.setenv("SWARMARIUM_URL", client.base_url)
    _invoke(monkeypatch, event)
    third_id = client.publish_session.call_args.args[0]
    assert len({first_id, second_id, third_id}) == 3


@pytest.mark.parametrize("override", [{"delivery": "pull-only"}, {"harness": "other"}, {"private": "forbidden"}])
def test_rejects_unsupported_or_invalid_profile(configured_hook, override, monkeypatch, capsys):
    factory, _, path, profile = configured_hook
    path.write_text(json.dumps({**profile, **override}), encoding="utf-8")
    _invoke(monkeypatch, {"hook_event_name": "SessionStart", "session_id": "local-thread"})
    factory.assert_not_called()
    assert capsys.readouterr() == ("", codex_hook._DIAGNOSTIC + "\n")


def test_fail_soft_without_forwarding_authority_error(configured_hook, monkeypatch, capsys):
    _, client, _, _ = configured_hook
    client.me.side_effect = SwarmariumAPIError(500, "CONNECTION_ERROR", "private remote diagnostic")
    _invoke(monkeypatch, {"hook_event_name": "UserPromptSubmit", "session_id": "local-thread"})
    assert client.mock_calls == [call.me()]
    assert capsys.readouterr() == ("", codex_hook._DIAGNOSTIC + "\n")


def test_example_registers_only_supported_events():
    example = Path(__file__).resolve().parents[1] / "examples" / "codex" / "hooks.json"
    hooks = json.loads(example.read_text(encoding="utf-8"))["hooks"]
    assert set(hooks) == {"SessionStart", "SessionEnd", "UserPromptSubmit"}
    for groups in hooks.values():
        [group] = groups
        [handler] = group["hooks"]
        assert handler["type"] == "command"
        assert handler["timeout"] == 3
        assert handler["command"].endswith(" -I -m swarmarium.codex_hook")
        assert handler["commandWindows"].endswith(" -I -m swarmarium.codex_hook")
