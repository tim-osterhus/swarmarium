"""Factories that a service config can name: stand-ins for code an owner installed and trusts.

The services import this by name through PYTHONPATH, like any other installed module. SIMULATED:
the agent has fixed rules and no model behind it. Everything around it is real: it is a program
of its own, it asks for a tool, gets the file and hands back bytes.
"""

import base64
import csv
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

from swarm.harness import EXCHANGE_CAPABILITIES, Check, Readiness

READ = "project.read"


class Idle:
    """Never ready, so nothing is ever given to it."""

    def probe(self):
        return Readiness((Check("installed", False),))

    def run(self, job, stop):
        raise AssertionError("a model that is not ready was used")


def idle(options):
    return Idle()


class ProjectAgent:
    """Runs the agent below for one job, answers its tool calls, and keeps its events.
    It serves only `read_file`, and only inside the owner's project."""

    def __init__(self, project, transcript):
        self.project, self.transcript = Path(project).resolve(), Path(transcript)

    def probe(self):
        able = EXCHANGE_CAPABILITIES | {READ}
        return Readiness((Check("project", self.project.is_dir()),), able, able)

    def run(self, job, stop):
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
        with subprocess.Popen([sys.executable, "-B", "-m", __name__], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as agent, \
                open(self.transcript, "xb") as transcript:
            try:
                self._send(agent, {name: content.decode() for name, content in
                                   job.spec.inputs.items()})
                for line in agent.stdout:
                    if stop.is_set():
                        raise RuntimeError("stopped")
                    transcript.write(line)
                    event = json.loads(line)
                    if event["type"] == "result":
                        return base64.b64decode(event["artifact"], validate=True)
                    if event["type"] == "tool_use":
                        self._send(agent, {"type": "tool_result", "content": base64.b64encode(
                            self._read_file(event)).decode()})
            finally:
                agent.kill()
        raise RuntimeError("the agent ended without a result")

    def _read_file(self, event):
        path = (self.project / event["path"]).resolve()
        if event["name"] != "read_file" or not path.is_relative_to(self.project):
            raise PermissionError("outside the project")
        return path.read_bytes()

    @staticmethod
    def _send(agent, message):
        agent.stdin.write(json.dumps(message).encode() + b"\n")
        agent.stdin.flush()


def project_agent(options):
    return ProjectAgent(**options)


class ArchiveReviewer:
    """Works the totals out again from the file in the archive, whoever made it."""

    def probe(self):
        return Readiness((Check("installed", True),), EXCHANGE_CAPABILITIES, EXCHANGE_CAPABILITIES)

    def run(self, job, stop):
        with zipfile.ZipFile(io.BytesIO(job.spec.inputs["submission"])) as archive:
            right = json.loads(archive.read("totals.json")) == totals(archive.read("readings.csv"))
        return json.dumps({"verdict": "approved" if right else "changes",
                           "note": "The totals were worked out again."}).encode()


def archive_reviewer(options):
    return ArchiveReviewer()


def totals(content):
    found = {}
    for row in csv.DictReader(io.StringIO(content.decode())):
        found[row["site"]] = found.get(row["site"], 0) + int(row["count"])
    return found


def agent():
    """Reads the order, asks for the file it names, and returns it zipped with its totals."""
    def say(**event):
        print(json.dumps(event), flush=True)

    order = json.loads(sys.stdin.readline())
    say(type="started")
    say(type="tool_use", name="read_file", path=order["file.txt"])
    content = base64.b64decode(json.loads(sys.stdin.readline())["content"])
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("readings.csv", content)
        archive.writestr("totals.json", json.dumps(totals(content)))
    say(type="result", artifact=base64.b64encode(made.getvalue()).decode())


if __name__ == "__main__":
    agent()
