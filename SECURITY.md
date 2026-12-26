# Reporting a security concern

Keep security details private. If the [repository](https://github.com/tim-osterhus/swarmarium) offers a private vulnerability report, use it. If that option is unavailable, request a private channel from the maintainer without posting sensitive details. Wait for a private channel before sharing a reproduction.

Use a minimal fictional project. Include the version, platform, expected boundary and observed behavior. Omit credentials, keys, invitation folders, transcripts, account or machine identifiers, private addresses and production data. Do not test another person's project or publish working access details.

If a token or invitation folder may be exposed, stop `serve` and end that access:

- For a contributor, use [`swarmarium withdraw`](docs/sharing.md#end-it).
- For an MCP connector, use [`swarmarium retire-creator`](docs/creator-access.md#end-it).
- If the project's own records folder was exposed, its tokens can act in every role. Leave the project stopped and register a new one.

Keep relevant records private and [check recovery state](docs/service.md#stopping-and-recovery) before starting again.

## Known boundaries

These are documented limits of this Developer Preview:

- Your own worker and reviewer run with your rights. Their separate roles are not a security boundary between them.
- Shared work is held to one folder by Codex or Claude Code and their file tools, not by the operating system. See [tools and permissions](docs/sharing.md#tools-and-permissions).
- Records and tokens are not encrypted on disk. See [trust and privacy](docs/service.md#trust-and-privacy).
- The hub has no TLS and is made for `127.0.0.1` only. See [loopback limits](docs/loopback.md#limits-to-know-about).

A way past a limit that these guides say is enforced is a security concern. Please report it privately.
