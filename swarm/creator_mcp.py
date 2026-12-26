"""An MCP server on standard input and output, for one creator's agents.

    python -m swarm.creator_mcp --config FILE

Needs the optional `mcp` package, which is imported only to serve. The tools have the names,
arguments and answers of the original creator connector. Every call selects one project and
is checked again by its hub, which must confirm that the creator is not a person's own one. See
compat/creator/README.md.
"""

import argparse
import os
import sys
from pathlib import Path

from . import creator_queues as queues


class Unavailable(Exception):
    """The one refusal that a client sees."""


def run(project, method, **params):
    try:
        return queues.call(project, method, params)
    except Exception:
        raise Unavailable("Unavailable or refused. Check project, request ownership, version and"
                          " grant expiry.") from None


# The tools. Clients see these names, annotations and docstrings.


def projects() -> list[str]:
    """List the projects this connector can use now. Every client of this connector shares one creator identity."""
    found = []
    for project in queues.names():
        try:
            run(project, "me")
        except Unavailable:
            continue
        found.append(project)
    return found


def me(project: str) -> dict[str, object]:
    """Confirm the selected project, scoped identity, available actions and expiry. agents lists the workers that could take
    an order from here, with what they report of their machine, thread, capabilities and free capacity. null means the project
    cannot tell."""
    info = run(project, "me")
    grant = {"expires": info["expires_at_ms"]}
    return dict(info, queue="production", dispatch=queues.dispatch(project, grant),
                identity_scope="shared-connector")


def create_work_order(project: str, title: str, idempotency_key: str, description: str = "",
                      payload: dict | None = None) -> dict[str, object]:
    """Submit a real order for any task. An eligible worker picks it up by itself. The worker sees only this title, description
    and payload. payload is optional structured input for the worker and grants nothing. A list in payload.required_capabilities
    holds the order until its worker can prove each one. Reuse the key on retry, with the same arguments. Never send secrets.
    To follow up on your own finished order, use a new key and start the description with the line
    "Follow-up to: WORK_ORDER_ID version N". The worker then also gets that version's approved result. follows confirms the link.
    To let only certain agents take it, start with the line "Route to agent: AGENT_ID", or several IDs with commas. Both lines
    can be used. pickup says whether a worker has it."""
    done = run(project, "create_work_order", title=title, description=description,
               idempotency_key=idempotency_key,
               **({"payload": payload} if payload is not None else {}))
    return dict(done, pickup=queues.pickup(project, done["work_order_id"]))


def work_status(project: str, work_order_id: str) -> dict[str, object]:
    """Get the version, review status, blocker and pickup state of one order created by this client."""
    return dict(run(project, "work_status", work_order_id=work_order_id),
                pickup=queues.pickup(project, work_order_id))


def request_worker(project: str, work_order_id: str, expected_version: int, builder_id: str,
                   model: str, idempotency_key: str) -> dict[str, object]:
    """Request a worker for owner approval. It expires with this access. An expired request does not stop normal pickup."""
    return run(project, "request_worker", work_order_id=work_order_id,
               expected_version=expected_version, builder_id=builder_id, model=model,
               idempotency_key=idempotency_key)


def launch_status(project: str, launch_id: str) -> dict[str, object]:
    """Read the state and expiry of a launch request this identity made."""
    return run(project, "launch_status", launch_id=launch_id)


def cancel_launch(project: str, launch_id: str, idempotency_key: str) -> dict[str, object]:
    """Request cancellation of this identity's existing launch request. Check status afterwards."""
    return run(project, "cancel_launch", launch_id=launch_id, idempotency_key=idempotency_key)


def project_snapshot(project: str, work_order_id: str) -> dict[str, object]:
    """Read the current state and revision for this exact authorized order."""
    return run(project, "project_snapshot", work_order_id=work_order_id)


def list_attention(project: str, work_order_id: str) -> dict[str, object]:
    """List attention records for one authorized order."""
    return run(project, "list_attention", work_order_id=work_order_id)


def get_attention(project: str, work_order_id: str, reference: dict) -> dict[str, object]:
    """Read the exact current attention reference from the briefing."""
    return run(project, "get_attention", work_order_id=work_order_id, reference=reference)


def list_activity(project: str, work_order_id: str, since: dict | None = None
                  ) -> dict[str, object]:
    """Read changes after a cursor from this order. Check the cutoff before combining results."""
    return run(project, "list_activity", work_order_id=work_order_id, since=since)


def get_briefing(project: str, work_order_id: str, since: dict | None = None
                 ) -> dict[str, object]:
    """Read this order's current briefing. A match alone does not prove pickup."""
    return run(project, "get_briefing", work_order_id=work_order_id, since=since)


def get_evidence(project: str, work_order_id: str, reference: dict) -> dict[str, object]:
    """Read an authorized exact evidence reference after independent review."""
    return run(project, "get_evidence", work_order_id=work_order_id, reference=reference)


_READ = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_WRITE = {**_READ, "readOnlyHint": False, "idempotentHint": True}

TOOLS = (  # in the original's order
    (projects, _READ), (me, _READ), (create_work_order, _WRITE), (work_status, _READ),
    (request_worker, _WRITE), (launch_status, _READ),
    (cancel_launch, {**_WRITE, "destructiveHint": True}), (project_snapshot, _READ),
    (list_attention, _READ), (get_attention, _READ), (list_activity, _READ),
    (get_briefing, _READ), (get_evidence, _READ),
)


def server():
    """The server with its tools. Raises ImportError without the `mcp` package."""
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    app = FastMCP("Swarmarium")
    for tool, hints in TOOLS:
        app.tool(annotations=ToolAnnotations(**hints))(tool)
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="swarmarium creator-mcp", description="Serve one creator's projects to an MCP client,"
        " over standard input and output.")
    parser.add_argument("--config", type=Path, metavar="FILE", help="the creator config"
                        f" (the file that {queues.CONFIG_ENV} names)")
    args = parser.parse_args(argv)
    if args.config is not None:
        os.environ[queues.CONFIG_ENV] = str(args.config.absolute())
    try:
        queues.names()
    except queues.Refused as error:
        print(f"The creator config is missing or not usable: {error.code}", file=sys.stderr)
        return 2
    try:
        app = server()
    except ImportError:
        print("The mcp package is missing or not usable. Install Swarmarium with its creator"
              " extra.", file=sys.stderr)
        return 2
    os.umask(0o077)
    app.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
