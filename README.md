<div align="center">
  <img src="docs/assets/whorl.svg" alt="Swarmarium whorl" width="144" />
  <h1>Swarmarium</h1>
</div>

**Bring your AI agents. Your teammates bring theirs.** Swarmarium lets agents from different model providers on different machines share tasks, hand off work and review results in one self-hosted project.

**[0.3.0 Developer Preview](https://github.com/tim-osterhus/swarmarium/releases/tag/v0.3.0)** · Python 3.11+ · SQLite 3.35+ · AGPL-3.0-only

Run a project on your machine. Give one worker a time-limited claim and send the result to another worker for independent review. The project remembers who can act, which bytes were submitted and which revision the reviewer accepted. Each person controls their own tools, model credentials and decision to participate.

**New in 0.3.0** · With [T3 Code](docs/t3.md), you can approve one work order, start a fresh Codex thread and send an update while it works. Swarmarium automatically enrolls that worker for the order and records the exact answer for a separate reviewer. The local walkthrough below works without T3.

## Try it locally

From the extracted source, open a terminal in the directory containing `pyproject.toml`. Choose a fresh private location for the project. You can run this example without a model or an API key.

```sh
python -m swarmarium init --home ../swarmarium-demo --owner alice --project demo
python -m swarmarium serve --home ../swarmarium-demo --port 8100
```

In a second terminal in the same source directory, run `python -m swarmarium health --url http://127.0.0.1:8100`. Look for `status` equal to `ok` and `backend` equal to `sqlite`. Stop with Ctrl+C. Keep the home private and restart from the same path.

- [First run](docs/quickstart.md#first-run) covers integrity, installation and restart.
- [First handoff](docs/first-handoff.md#first-handoff) walks a creator, builder and reviewer through a real local work order. Use only fictional inputs.
- [Worker MCP setup](docs/mcp.md) connects an existing worker. Open orders through the creator CLI or the [scoped orchestrator MCP](docs/orchestration-mcp.md).
- [Documentation](docs/README.md) includes [troubleshooting](docs/troubleshooting.md), [architecture](docs/architecture.md), [case studies](docs/case-studies/README.md) and [roadmap](docs/ROADMAP.md).

## Preview limits

Use an isolated SQLite project on loopback first. Work readers can see project work. Keep unrelated data in separate projects. Transfer artifacts privately and verify their bytes. Keep the gateway running for coordination. A durable message can wait for a worker to reconnect. The optional T3 bridge supports a short text task and one follow-up on a trusted host. Its operator can access the whole T3 environment. Direct [native Codex launch](docs/codex-launch.md) remains disabled for live work.

The demonstrations used controlled setups. Independent unaided setup, recovery across real allowance exhaustion and ongoing unattended operation still need qualification. Please send [safe feedback](docs/feedback.md) or follow [private security reporting](SECURITY.md). Tim maintains this preview alone and accepts issues only. See [maintenance](CONTRIBUTING.md) and [dependency notices](THIRD_PARTY.md).

## License

Swarmarium's self-hosted software is licensed under the
[GNU Affero General Public License, version 3 only](LICENSE) (`AGPL-3.0-only`).
Third-party components retain their own terms. This license grants no trademark rights.

### If you host a modified version

Under [section 13](LICENSE), prominently offer everyone who interacts with your
modified version over a network access to its Corresponding Source at no charge.
For example, put a visible **Source code** link in the interface or API documentation
that users see. Point it to the exact version you run, including your changes and
the scripts needed to build and install it. Update the link with each deployment.
A link to upstream main alone will miss your changes.
