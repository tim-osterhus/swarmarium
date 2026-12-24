"""One exact synthetic commissioning input, under the existing owner-verified peer policy."""

from hashlib import sha256
from uuid import UUID

from .billing import CHOICES, check_report
from .codex_activation import Hold
from .codex_app_server import canonical_uuid
from .launch_authority import _require as require
from .models import canonical_json, hash_request, validate_sha256
from .text_codex import HARNESS, MODEL, EFFORT
from .text_stream import summary


def validate(p):
    one = p.get("text")
    require(
        p["harness"] == HARNESS
        and p["request_owner"] != p["worker_owner"]
        and p["creator_member"] != p["builder_member"]
        and p["model"] == MODEL
        and p["required"] == []
        and "research" not in p
        and isinstance(one, dict)
        and set(one) == {"preflight", "input_sha256", "creator_sha256"}
        and p["context_sha256"] == hash_request(one)
        and p["configuration_sha256"] == hash_request(one["preflight"]),
        "PROFILE_MISMATCH",
    )
    for key in ("input_sha256", "creator_sha256"):
        validate_sha256(one[key])
    proof = one["preflight"]
    require(
        isinstance(proof, dict)
        and set(proof)
        == {
            "harness",
            "version",
            "binary_sha256",
            "challenge",
            "account_sha256",
            "settings_sha256",
            "platform",
            "model",
            "effort",
            "billing",
            "tools",
            "turns",
        }
        and proof["harness"] == HARNESS
        and proof["model"] == MODEL
        and proof["effort"] == EFFORT
        and proof["billing"] in CHOICES.values()
        and proof["tools"] == []
        and type(proof["turns"]) is int
        and proof["turns"] == 0
        and proof["platform"] in ("macos", "windows", "linux")
        and isinstance(proof["version"], str)
        and proof["version"].strip(),
        "INVALID_QUALIFICATION",
    )
    for key in ("binary_sha256", "challenge", "account_sha256", "settings_sha256"):
        validate_sha256(proof[key])


def request_id(context):
    # Peer journals use UUID.hex. The clientUserMessageId requires canonical UUID text.
    value = context["request"]
    if not isinstance(value, str) or len(value) != 32:
        raise Hold("native_id_invalid")
    try:
        parsed = UUID(hex=value)
    except ValueError:
        raise Hold("native_id_invalid") from None
    if parsed.hex != value:
        raise Hold("native_id_invalid")
    return str(parsed)


def meter(p, context, run, answer, thread, stream, *, usage=None, ignored=None):
    # This is an integrity binding. Only the operator's independent witness can attest it.
    validate(p)
    try:
        canonical_uuid(run)
        canonical_uuid(thread)
        request_id(context)
        facts = summary(stream["items"], stream["usage"])
    except (Hold, KeyError, TypeError):
        require(False, "METER_UNPROVEN")
    output = sha256(answer.encode()).hexdigest()
    choice = p["text"]["preflight"]["billing"]
    observed = {}
    # Absent from receipts recorded before these observations existed.
    if usage is not None:
        require(check_report(usage, choice), "METER_UNPROVEN")
        observed["allowance"] = usage
    if ignored is not None:
        require(
            isinstance(ignored, list) and all(isinstance(n, str) for n in ignored), "METER_UNPROVEN"
        )
        observed["ignored"] = ignored
    return dict(
        observed,
        thread=thread,
        model=MODEL,
        effort=EFFORT,
        requests=1,
        before=choice,
        after=choice,
        stream=facts,
        binding=hash_request(
            [context, run, output, thread, p["configuration_sha256"], facts]
        ),
    )


def verify(p, r, answer):
    m = r["text_meter"]
    require(
        isinstance(m, dict)
        and {"thread", "stream"} <= m.keys()
        and r["actions"] == []
        and r["context"]["input_sha256"] == p["text"]["input_sha256"],
        "RECEIPT_MISMATCH",
    )
    expected = meter(
        p, r["context"], r["run"], answer, m["thread"], m["stream"],
        usage=m.get("allowance"), ignored=m.get("ignored"),
    )
    require(canonical_json(m) == canonical_json(expected), "METER_UNPROVEN")
