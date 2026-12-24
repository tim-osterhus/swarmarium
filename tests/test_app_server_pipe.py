"""Native JSON-lines framing over real OS pipes. The child speaks a synthetic protocol only."""

import os
import subprocess
import sys
import time
from threading import Timer

from swarmarium.codex_app_server import AppServer

ECHO = r"""
import sys,json
read = lambda: json.loads(sys.stdin.buffer.readline())
init = read()
assert init["method"]=="initialize"
print(json.dumps(dict(id=init["id"], result=dict(transport="pipes"))),flush=True)
assert read() == {"method":"initialized","params":{}}
for i in range(2):
    request=read()
    assert request["method"]=="echo"
    print(json.dumps(dict(id=request["id"],result=request["params"])),flush=True)
"""


def test_init_notification_and_complete_unicode_frames():
    # Only the Windows test wait uses blocking handles, with an independent watchdog.
    # Deployment stdio uses the POSIX selector. Both run the actual _send and _receive.
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-S", "-c", ECHO],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        bufsize=0,
    ) as child:
        watchdog = Timer(20, child.kill)
        watchdog.start()
        try:
            client = AppServer.__new__(AppServer)
            client.process = child
            client.serial = 0
            client.pending = bytearray()
            client.deadline = time.monotonic() + 18
            if os.name == "nt":
                client._wait = lambda *_: None
            else:
                for pipe in (child.stdin, child.stdout):
                    os.set_blocking(pipe.fileno(), False)
            assert client.rpc("initialize", clientInfo={"name": "test", "version": "1"}) == {
                "transport": "pipes"
            }
            client.initialized()
            for body in ("日本語🌱\n  Καλημέρα\r\n" * 50000, "tail"):
                assert client.rpc("echo", body=body) == {"body": body}
            assert child.wait(timeout=5) == 0 and not client.pending
        finally:
            watchdog.cancel()
            if child.poll() is None:
                child.kill()
