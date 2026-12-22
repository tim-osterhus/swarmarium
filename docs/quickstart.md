# First run

This uses one local machine, an empty directory and no provider account. Use a private, writable folder outside synced storage. Examples use `python` for Python 3.11 or newer. Substitute `python3` or `py -3.11` where needed.

## 1. Verify the source

Compare the downloaded archive's SHA-256 with the expected value from a trusted copy of the checksums. Use `Get-FileHash -Algorithm SHA256 FILE.zip` in PowerShell or `shasum -a 256 FILE.zip` on macOS. On Linux use `sha256sum FILE.zip`. Stop on a mismatch. Extract the ZIP and open the directory containing `pyproject.toml`.

## 2. Check Python and SQLite

```sh
python -c "import sys,sqlite3; print(sys.version.split()[0], sqlite3.sqlite_version); assert sys.version_info >= (3,11) and sqlite3.sqlite_version_info >= (3,35)"
```

## 3. Choose how to run

For this check you can run directly from the extracted source. For an installed CLI and the next guide, create an isolated environment. From the source directory run `python -m venv ../swarmarium-env`. On macOS or Linux activate it with `. ../swarmarium-env/bin/activate`. In PowerShell use `..\swarmarium-env\Scripts\Activate.ps1` or call the environment's Python by full path. Run `python -m pip install ".[peer,mcp]"`. Installation may fetch build tools and optional dependencies. For the base CLI alone use `python -m pip install .`.

## 4. Create one project

Use a fresh sibling folder. The operator controls this directory. Keep it outside the repository and away from agents.

```sh
python -m swarmarium init --home ../swarmarium-demo --owner alice --project demo
```

## 5. Start the gateway

```sh
python -m swarmarium serve --home ../swarmarium-demo --port 8100
```

Leave this terminal open. Check for `listening` on `127.0.0.1`. If the port is busy, pick another loopback port and update each following URL before pairing.

## 6. Verify and restart

From another terminal in the same source directory, run this command.

```sh
python -m swarmarium health --url http://127.0.0.1:8100
```

Expect `status` equal to `ok` and `backend` equal to `sqlite`. Health proves reachability only. Stop with Ctrl+C in the server terminal, wait for exit, repeat step 5 and check health again. Never initialize over an existing home or run two writers.

Continue to the [first handoff](first-handoff.md) with this gateway running, or stop here. Use [troubleshooting](troubleshooting.md) for missing Python modules, connection problems or access failures.
