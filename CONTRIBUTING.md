# Feedback and maintenance

Tim is the sole maintainer of this preview. Please use [issues](https://github.com/tim-osterhus/swarmarium/issues) for safe bug reports, usability feedback and suggestions. See the [feedback template](docs/feedback.md). Outside pull requests and patches are closed. There is no contributor agreement to sign.

Keep security reports private. Follow [SECURITY.md](SECURITY.md).

## Local checks

From a Git checkout with Python 3.11+ and an isolated environment, install `python -m pip install ".[dev,peer,mcp,activation,personal,owner]"`. Run `python -m pytest -q`. Repository hygiene checks require Git history and a clean tree. A source ZIP works for the walkthrough.

For SQLite-only testing set `SWARMARIUM_TEST_STDB=0` and leave `SWARMARIUM_TEST_PG_DSN` unset. Live backend checks require dedicated disposable infrastructure. Never run them against a shared project. See [optional module setup](spacetime/README.md).
