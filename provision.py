"""Participant kit entry point for the one-text setup test."""

import argparse
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from swarmarium.models import canonical_json
    from swarmarium import billing
    from swarmarium.codex_activation import Hold
    from swarmarium.text_codex import MESSAGES, check_host

    parser = argparse.ArgumentParser(
        description="Contribute one exact synthetic text task with local Codex."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    checking = actions.add_parser(
        "check", help="Verify the local isolated profile without a model turn."
    )
    choices = [checking]
    for action in ("pair", "inspect", "wait", "resume", "pause", "withdraw", "receipt"):
        cmd = actions.add_parser(
            action,
            help={
                "pair": "Read one private envelope from protected stdin.",
                "inspect": "Show the offer and consent digest.",
                "wait": "Opt in once for this exact task.",
                "resume": "Resume only the saved consent window.",
                "pause": "Close this window.",
                "withdraw": "Withdraw the one-use offer.",
                "receipt": "Read local receipt pins and usage without a connection.",
            }[action],
        )
        cmd.add_argument("--root", required=True, type=Path)
        if action == "pair":
            cmd.add_argument("--url", required=True)
        if action == "wait":
            cmd.add_argument("--consent", required=True)
        if action in ("pair", "wait", "resume"):
            choices.append(cmd)
    for cmd in choices:
        cmd.add_argument(
            "--billing",
            choices=billing.CHOICES,
            help="Your own choice. Default included-only. Saved when pairing.",
        )
    args = parser.parse_args()
    try:
        if args.action == "check":
            result = check_host(billing.choice(args.billing))
        else:
            from swarmarium.provision import dispatch

            result = dispatch(args)
    except Exception as exc:
        reason = (
            str(exc) if isinstance(exc, Hold) else "local_or_authority_check_failed"
        )
        result = dict(
            state="held",
            reason=reason,
            message=MESSAGES.get(reason, "The local check stopped. Ask the owner before continuing."),
        )
        if getattr(exc, "text_diagnostic", None):
            result["diagnostic"] = exc.text_diagnostic
    print(canonical_json(result), flush=True)
    sys.exit(int(result["state"] == "held"))
