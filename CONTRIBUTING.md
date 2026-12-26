# Feedback and maintenance

This preview has a single maintainer. Please use [issues](https://github.com/tim-osterhus/swarmarium/issues) for safe bug reports, usability feedback and suggestions. See the [feedback template](docs/feedback.md). Outside pull requests and patches are closed. There is no contributor agreement to sign.

Keep security reports private. Follow [SECURITY.md](SECURITY.md).

## Local checks

From the root of a Git checkout or the unpacked source ZIP with Python 3.11 or later:

```text
python -B -m unittest discover -s tests
```

The tests need no installation, account or model. They use scripted models and stand-ins for the agents' programs, and disposable folders on `127.0.0.1`. The full run can take ten minutes or more.

Some tests are skipped when something is missing:

- The isolated harness needs Windows and Node.js.
- The tests of the MCP server need the `mcp` package. Install the `creator` extra in a virtual environment with `python -m pip install ".[creator]"`.
- The tests that build and install the package need Git, pip and the setuptools version that `pyproject.toml` names.

Python examples in several guides run as part of the tests. Run the tests after you edit those guides too.

To build the wheel, source archive and checksums from the current commit, without downloading or publishing anything:

```text
python -IB tools/package.py --out FOLDER
```

This needs a Git checkout. In an unpacked source ZIP, add `--worktree`.
