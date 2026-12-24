"""Private host-side adapter for an already authenticated, server-selected creator.

The host binds the _ScopedProfile once. The caller never supplies the project,
identity, grant, execution context or backend. This adapter only forwards reads.
"""
import json

_FIELDS = {
    "project_snapshot": set(), "list_attention": set(),
    "get_attention": {"reference"}, "get_evidence": {"reference"},
    "get_briefing": {"since"}, "list_activity": {"since"},
}


def check_request_size(body):
    """Match the gateway's inbound JSON wire format. Never trim content to fit."""
    size = len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    if size > 1024 * 1024:
        raise ValueError("Request exceeds the gateway's 1 MiB inbound limit.")
    return size


def _generation(me, order_id):
    if "read_orders" not in me:
        if me.get("read_order_id") == order_id:
            value = me.get("read_generation")
            if type(value) is int and value > 0:
                return value
        raise PermissionError("Order binding unavailable")
    orders = me["read_orders"]
    if ("read_order_id" in me or "read_generation" in me
            or not isinstance(orders, list) or len(orders) < 2):
        raise PermissionError("Invalid order bindings")
    generations = {}
    for entry in orders:
        if not isinstance(entry, dict) or set(entry) != {"work_order_id", "generation"}:
            raise PermissionError("Invalid order binding")
        oid, value = entry["work_order_id"], entry["generation"]
        if (not isinstance(oid, str) or not oid.strip() or oid in generations
                or type(value) is not int or value <= 0):
            raise PermissionError("Invalid order binding")
        generations[oid] = value
    if order_id not in generations:
        raise PermissionError("Order binding unavailable")
    return generations[order_id]


def _check_scope(value, project_id, order_id):
    if isinstance(value, dict):
        if value.get("project_id", project_id) != project_id:
            raise PermissionError("Project changed")
        if value.get("work_order_id", order_id) != order_id:
            raise PermissionError("Order changed")
        for child in value.values():
            _check_scope(child, project_id, order_id)
    elif isinstance(value, list):
        for child in value:
            _check_scope(child, project_id, order_id)


def read(scoped, project_id, order_id, operation, options, *, supervised=False, expected_generation=None):
    """The host chooses the authenticated client and mode. Never fall back between grants."""
    if (not isinstance(operation, str) or operation not in _FIELDS or not isinstance(options, dict)
            or set(options) != _FIELDS[operation] or not isinstance(project_id, str) or not project_id.strip()
            or not isinstance(order_id, str) or not order_id.strip()):
        raise ValueError("Expected a scoped order read")
    _check_scope(options, project_id, order_id)
    if expected_generation is not None and (supervised or type(expected_generation) is not int
                                            or expected_generation < 1):
        raise PermissionError("Invalid binding generation")
    if supervised:
        # A different grant, independently bound by the host. Core reauthorizes every call.
        body = dict(project_id=project_id, work_order_id=order_id, operation=operation, options=options)
        check_request_size(body)
        result = scoped.scoped_call("supervised_read", body)
    else:
        me = scoped.verify()
        generation = _generation(me, order_id)
        if (me.get("project_id") != project_id or (expected_generation is not None and generation != expected_generation)
                or operation not in me["tools"]):
            raise PermissionError("Order scope changed")
        body = dict(options, work_order_id=order_id)
        check_request_size(body)
        result = scoped.call(operation, body)
        scoped.verify()  # Discard a response crossing a renewal or withdrawal.
    _check_scope(result, project_id, order_id)
    if not isinstance(result, dict):
        raise PermissionError("Invalid order response")
    if operation in ("project_snapshot", "get_attention", "get_briefing") and (
            result.get("project_id") != project_id or result.get("work_order_id") != order_id):
        raise PermissionError("Order changed")
    return result
