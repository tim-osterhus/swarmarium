"""JSON for the loopback transport, driven by the type each side already expects.

The wire carries no type names, so a message can never choose what gets built.
Fields must match the dataclass exactly; a new field in `protocol.py` needs no
change here as long as it uses the shapes below.

A little content travels inside the JSON as base64. The rest is replaced there by its
length and handed to the transport as it is, to send beside the JSON in the same order.
"""

from __future__ import annotations

import base64
import collections.abc
import json
import math
from dataclasses import is_dataclass
from functools import lru_cache
from types import NoneType, UnionType
from typing import Any, Iterable, Iterator, Mapping, Union, get_args, get_origin, get_type_hints

INLINE = 64 * 1024  # bytes of content, in all, that one message carries inside its JSON


class CodecError(ValueError):
    """The value does not have the expected shape. Messages never quote the value."""


class Outgoing:
    """Decides, while one message is encoded, which content stays out of its JSON."""

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self._room = INLINE

    def place(self, content: bytes) -> str | int:
        if len(content) <= self._room:
            self._room -= len(content)
            return _base64(content)
        self.parts.append(content)
        return len(content)


_fields = lru_cache(maxsize=None)(get_type_hints)


def dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("ascii")


def loads(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("ascii"), object_pairs_hook=_unique, parse_constant=_reject)
    except (ValueError, RecursionError):
        raise CodecError("not the expected JSON") from None


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise CodecError("duplicate key")
    return found


def _reject(_: str) -> None:
    raise CodecError("not a finite number")


def encode(hint: Any, value: Any, outgoing: Outgoing | None = None) -> Any:
    """Turn `value`, which must be a `hint`, into plain JSON data. Larger content is left
    in `outgoing.parts`, or all of it is included if there is no `outgoing`."""
    origin = get_origin(hint)
    if origin in (Union, UnionType):
        return None if value is None else encode(_optional(hint), value, outgoing)
    if origin is tuple:
        _expect(type(value) is tuple, "tuple")
        return [encode(get_args(hint)[0], item, outgoing) for item in value]
    if origin is frozenset:  # of strings, sorted so that each set has one spelling
        _expect(type(value) is frozenset, "frozenset")
        return sorted(encode(get_args(hint)[0], item) for item in value)
    if origin is collections.abc.Mapping:
        _expect(isinstance(value, Mapping), "mapping")
        _expect(all(type(key) is str for key in value), "string keys")
        return {key: encode(get_args(hint)[1], item, outgoing) for key, item in value.items()}
    if hint is Any:
        return _plain(value)
    if hint is bytes:
        _expect(type(value) is bytes, "bytes")
        return _base64(value) if outgoing is None else outgoing.place(value)
    if is_dataclass(hint):
        _expect(type(value) is hint, hint.__name__)
        return {name: encode(kind, getattr(value, name), outgoing)
                for name, kind in _fields(hint).items()}
    return _scalar(hint, value)


def decode_message(kinds: Mapping[str, Any], value: Any, parts: Iterable[bytes]) -> dict[str, Any]:
    """`decode_fields` for a message that arrived with `parts`. Each must be used, in order."""
    arrived = iter(parts)
    found = decode_fields(kinds, value, arrived)
    _expect(next(arrived, None) is None, "no other parts")
    return found


def decode(hint: Any, value: Any, arrived: Iterator[bytes] = iter(())) -> Any:
    """The inverse of `encode`. Raises ValueError for anything `encode` would not produce."""
    origin = get_origin(hint)
    if origin in (Union, UnionType):
        return None if value is None else decode(_optional(hint), value, arrived)
    if origin is tuple:
        _expect(type(value) is list, "array")
        return tuple(decode(get_args(hint)[0], item, arrived) for item in value)
    if origin is frozenset:
        _expect(type(value) is list, "array")
        found = frozenset(decode(get_args(hint)[0], item) for item in value)
        _expect(sorted(found) == value, "sorted, distinct items")
        return found
    if origin is collections.abc.Mapping:
        _expect(type(value) is dict, "object")
        return {key: decode(get_args(hint)[1], item, arrived) for key, item in value.items()}
    if hint is Any:
        return value
    if hint is bytes:
        if type(value) is int:
            part = next(arrived, None)
            _expect(part is not None and len(part) == value, "a part of that length")
            return part
        _expect(type(value) is str, "base64")
        return base64.b64decode(value, validate=True)
    if is_dataclass(hint):
        return hint(**decode_fields(_fields(hint), value, arrived))
    return _scalar(hint, value)


def decode_fields(
    kinds: Mapping[str, Any], value: Any, arrived: Iterator[bytes] = iter(())
) -> dict[str, Any]:
    _expect(type(value) is dict and value.keys() == kinds.keys(), "exactly the known fields")
    return {name: decode(kind, value[name], arrived) for name, kind in kinds.items()}


def _base64(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


def _optional(hint: Any) -> Any:
    kinds = [kind for kind in get_args(hint) if kind is not NoneType]
    if len(kinds) != 1:
        raise TypeError(f"unsupported type {hint}")
    return kinds[0]


def _scalar(hint: Any, value: Any) -> Any:
    if hint is float:
        _expect(type(value) is int or type(value) is float and math.isfinite(value), "number")
    elif hint in (str, int, bool):
        _expect(type(value) is hint, hint.__name__)
    else:
        raise TypeError(f"unsupported type {hint}")
    return value


def _plain(value: Any) -> Any:
    """Free-form data: JSON values only. Tuples arrive as lists."""
    if isinstance(value, Mapping):
        _expect(all(type(key) is str for key in value), "string keys")
        return {key: _plain(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [_plain(item) for item in value]
    if value is None or type(value) in (str, int, bool):
        return value
    return _scalar(float, value)


def _expect(condition: bool, what: str) -> None:
    if not condition:
        raise CodecError(f"expected {what}")
