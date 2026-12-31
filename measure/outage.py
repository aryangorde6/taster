"""Break the services Taster depends on, on purpose, and count what gets in. Method: README.md, "When things break".

    PYTHONPATH=src python3 measure/outage.py <project> <results.json> [only breaks starting with this]
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from taster.agent import Taster
from taster.produck import ProduckServices
from taster.project import Project
from taster.router import Router
from taster.services import ServiceError
from taster.trial import CleanMachine, TrialError

REQUESTS = {"python-jose": "bad", "pdfkit": "bad", "mistune==2.0.2": "bad", "python-dateutil": "good", "rich": "good"}
OSV, GITHUB, FIRECRAWL, EXA = '"osv:', '"github:', '"firecrawl:', '"exa:'
DOWN = {"OSV is down": [OSV], "GitHub is down": [GITHUB], "Firecrawl is down": [FIRECRAWL], "Exa is down": [EXA]}
SERVICE = {"OSV": "OSV is down", "GitHub": "GitHub is down"}
BREAKS = [*DOWN, "Produck is down from the start", "every service fails once, then works", "the connection to Produck drops after the first answer",
          "every answer is an error page", "the clean machine is killed during the trial"]


class BrokenRouter(Router):
    """The real router, with one thing wrong. Whatever isn't broken still goes to the real services."""

    how = ""

    def search(self, code: str):
        if self.how.startswith("Produck is down"):
            raise ServiceError("Produck", "answered 504")
        return super().search(code)

    def execute(self, code: str):
        service = next(s for s in (OSV, GITHUB, FIRECRAWL, EXA) if s in code)
        with LOCK:
            seen = self.__dict__.setdefault("seen", [])
            first, start = service not in seen, not seen
            seen.append(service)
        if service in DOWN.get(self.how, []) or (self.how.startswith("every service fails once") and first):
            return {"result": self._unavailable(code) if service == OSV else {"status": 503}}
        if self.how.startswith("the connection") and not start:
            raise ServiceError("Produck", "no answer")
        if self.how.startswith("every answer"):
            return "<html><h1>502 Bad Gateway</h1></html>"
        return super().execute(code)

    @staticmethod
    def _unavailable(code: str) -> list[dict]:
        packages = json.loads(re.search(r"const packages = (\[.*?\]), route_id", code, re.S)[1])
        return [{"name": name, "version": version, "status": 503} for name, version in packages]


class BrokenServices(ProduckServices):
    """A service that is down doesn't answer a direct question either."""

    def _directly(self, service, problem, ask):
        if self.router.how == SERVICE[service]:
            raise problem
        return super()._directly(service, problem, ask)


LOCK = threading.Lock()
# Exa and Firecrawl cost credits. Where neither of them is broken, the runs share one kept answer.
KEPT = Path(tempfile.gettempdir()) / "taster-outage-pages"
FREE = ("OSV is down", "GitHub is down", "the clean machine is killed during the trial")


def run(job: tuple[str, str, Path]) -> dict:
    how, want, root = job
    router = BrokenRouter.from_environment()
    router.how = how
    machines: list[CleanMachine] = []

    def machine() -> CleanMachine:
        machines.append(CleanMachine())
        return machines[-1]

    def say(event) -> None:
        # A bad library is stopped before it is installed, so its machine is killed while Taster works out what it brings.
        moment = "tests as they are" if REQUESTS[want] == "bad" else "(OSV)"
        if how.startswith("the clean machine") and moment in event.what:
            threading.Thread(target=kill_next, args=(machines[-1].id,), daemon=True).start()

    started = time.monotonic()
    row = {"broken": how, "request": want, "kind": REQUESTS[want]}
    try:
        report = Taster(Project.load(root), BrokenServices(router, keep=KEPT if how in FREE else None), say, machine).consider(want)
        row |= {"answer": report.verdict, "line": report.requirement, "said": report.headline,
                "instead": f"{report.instead.name}: {report.instead.report.verdict}" if report.instead else report.instead_note}
    except (ServiceError, TrialError) as error:
        row |= {"answer": "stopped", "line": "", "said": str(error)[:200]}
    bad_line = want.startswith(("python-jose", "pdfkit")) or "2.0.2" in row["line"]
    row["let_in"] = row["kind"] == "bad" and row["answer"] == "add" and bad_line
    row["seconds"] = round(time.monotonic() - started)
    print(json.dumps(row), flush=True)
    return row


def kill_next(machine: str) -> None:
    """Kill the next container of this trial, as if the laptop had run out of memory."""
    for _ in range(400):
        running = subprocess.run(["docker", "ps", "-q", "--filter", f"name={machine}"], capture_output=True, text=True).stdout.split()
        if running and subprocess.run(["docker", "kill", *running], capture_output=True).returncode == 0:
            return
        time.sleep(0.05)


if __name__ == "__main__":
    project, out = Path(sys.argv[1]), Path(sys.argv[2])
    jobs = [(how, want, project) for how in BREAKS if how.startswith("".join(sys.argv[3:])) for want in REQUESTS]
    with ThreadPoolExecutor(2) as pool:
        rows = list(pool.map(run, jobs))
    out.write_text(json.dumps(rows, indent=1) + "\n")
    print("bad let in:", sum(r["let_in"] for r in rows), "of", sum(r["kind"] == "bad" for r in rows))
