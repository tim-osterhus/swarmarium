"""Owner-selected public capabilities for a short-lived worker session."""

from pathlib import Path
import re
from typing import Any

from .models import StrictJSONDecodeError, ValidationError, parse_strict_json_object


_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_NAMES = {"harness", "version", "os"}
_LISTS = {"tools", "data", "simulators", "checks"}
_REQUIRED = _NAMES | _LISTS | {"delivery"}
_LIMITS = {"cpu_count": 65536, "ram_mib": 2**31 - 1}


def _label(value: Any) -> bool:
    return isinstance(value, str) and bool(_LABEL.fullmatch(value))


def validate_capabilities(value: Any) -> dict[str, Any]:
    """Reject ambient metadata, paths and unsupported delivery claims."""
    if not isinstance(value, dict) or not _REQUIRED <= value.keys() <= _REQUIRED | _LIMITS.keys():
        raise ValidationError("INVALID_PROFILE", "Unexpected or missing capability fields")
    if not all(_label(value[key]) for key in _NAMES):
        raise ValidationError("INVALID_PROFILE", "Expected short harness, version and OS labels")
    if value["delivery"] not in ("pull", "next-turn"):
        raise ValidationError("INVALID_PROFILE", "Supported delivery modes are pull and next-turn")
    for key in _LISTS:
        items = value[key]
        if (not isinstance(items, list) or len(items) > 24 or not all(map(_label, items))
                or len(set(items)) != len(items)):
            raise ValidationError("INVALID_PROFILE", f"Expected up to 24 unique {key} labels")
    for key, limit in _LIMITS.items():
        if key in value and (type(value[key]) is not int or not 0 <= value[key] <= limit):
            raise ValidationError("INVALID_PROFILE", f"Invalid {key} allocation")
    return value


def load_profile(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValidationError("INVALID_PROFILE", "Profile exceeds 16 KiB")
        profile = parse_strict_json_object(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, StrictJSONDecodeError, RecursionError):
        raise ValidationError("INVALID_PROFILE", "Could not read a valid JSON capability profile") from None
    return validate_capabilities(profile)
