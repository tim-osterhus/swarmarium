# Third-party components

Swarmarium 0.5.0 uses the Python standard library alone for everything except its optional MCP server. The [package metadata](pyproject.toml) lists the build system and the optional dependency. The source archive and wheel contain no dependency packages, interpreters, agents or other programs. Third-party components keep their own terms.

| Use | Installed separately |
| --- | --- |
| Building the package | setuptools |
| `swarmarium creator-mcp`, with the `creator` extra | mcp and the packages it depends on |
| Agents that do and review the work | Codex, Claude Code or T3 Code, whichever you choose |
| [Isolated harness](docs/isolation.md) | Node.js |
| [`swarmarium connect`](docs/connect.md) | cloudflared and Codex |

Your use of an agent and its provider falls under their terms and your plan with them. Product names belong to their owners. Their mention does not imply endorsement.

Before you redistribute dependencies together with Swarmarium, check the actual versions, licenses, notices and applicable source requirements. Keep upstream notices with redistributed material. The project [license](LICENSE), `AGPL-3.0-only`, covers Swarmarium's software. It grants no trademark rights.
