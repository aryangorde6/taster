"""Run with python site/server.py. Only metadata crosses the network."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "src"))

from taster import checks, instead, npm, semver
from taster.agent import asked_directly, own_words
from taster.checks import ASK, BLOCK, NOTE, Finding
from taster.kinds import JAVASCRIPT, PYTHON, Kind
from taster.produck import ProduckServices
from taster.router import Router
from taster.services import LimitReached, ServiceError
from taster.trial import Package, key
from taster.versions import order

HOUR = 3600
AGAIN = 10  # seconds. An answer with a part missing is kept only this long, so that the next try asks again
PER_VISITOR, TOTAL, CONCURRENT = 10, 60, 4
DEADLINE, SOCKET_TIMEOUT = 20, 7
PRODUCK_FIRST = 7  # seconds for Produck to answer at all. After that OSV and GitHub are asked directly
REPLACEMENT_DEADLINE = 40  # more time, but only after the answer itself is on the screen
MAX_METADATA = 12_000_000
NAME = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?", re.I | re.ASCII)
VERSION = re.compile(
    r"v?(?:\d+!)?\d+(?:\.\d+)*"
    r"(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?\d*)?"
    r"(?:-\d+|[-_.]?(?:post|rev|r)[-_.]?\d*)?"
    r"(?:[-_.]?dev[-_.]?\d*)?(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?",
    re.I | re.ASCII,
)
LINK = re.compile(r"https://(?:osv\.dev|github\.com|pypi\.org|www\.npmjs\.com)(?:/[^\s\\]*)?")
QUESTIONS = {"OSV": "Known security holes", "GitHub": "Who looks after it", "Firecrawl": "What its own page says",
             "Exa": "What known projects use instead"}
THREE = ("OSV", "GitHub", "Firecrawl")
FILES = {
    "/index.html": "text/html; charset=utf-8",
    "/style.css": "text/css; charset=utf-8",
    "/app.js": "text/javascript; charset=utf-8",
    "/desk.svg": "image/svg+xml",
    "/lid.svg": "image/svg+xml",
    "/fonts/anek-latin.woff2": "font/woff2",
    "/fonts/OFL.txt": "text/plain; charset=utf-8",
    "/recorded/mistune.json": "application/json",
    "/recorded/quackpad.json": "application/json",
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
       "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


# Exa and Firecrawl cost credits. At most this many new answers a day; kept answers are free. Then the free sources have to do.
PAID_A_DAY = {"moves": int(os.environ.get("TASTER_SEARCHES_A_DAY", "6")), "page": int(os.environ.get("TASTER_PAGES_A_DAY", "40"))}
LAST_KNOWN = json.loads((ROOT / "recorded/replacements.json").read_text(encoding="utf-8"))


def parse(query: str) -> tuple[str, str] | tuple[str, str, Kind]:
    """Keep the Python request pair. Only an explicit js selects npm."""
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
    fields = dict(pairs)
    if len(fields) != len(pairs) or set(fields) - {"library", "kind"}:
        raise ValueError
    value = fields.get("library", "")
    if len(value) > 100 or value != value.strip():
        raise ValueError
    if fields.get("kind") == "js":
        name, _, spec = JAVASCRIPT.library(value).groups()
        return JAVASCRIPT.key(name), "" if spec == "latest" else spec or "", JAVASCRIPT
    if fields.get("kind", "python") != "python":
        raise ValueError
    name, pinned, version = value.partition("==")
    if not NAME.fullmatch(name) or (pinned and not VERSION.fullmatch(version)):
        raise ValueError
    return key(name), version


def registry(kind: Kind, path: str, accept: str = "application/json") -> dict | None:
    """Only fixed hosts. A redirect or a partial answer says nothing about the library."""
    host = "pypi.org" if kind is PYTHON else "registry.npmjs.org"
    conn = http.client.HTTPSConnection(host, timeout=SOCKET_TIMEOUT)
    try:
        conn.request("GET", path, headers={"Accept": accept})
        with conn.getresponse() as response:
            if response.status == 404:
                return None
            if response.status != 200:
                raise ServiceError(kind, "No metadata")
            raw = response.read(MAX_METADATA + 1)
    finally:
        conn.close()
    if len(raw) > MAX_METADATA:
        raise ServiceError(kind, "Metadata too large")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ServiceError(kind, "Invalid metadata")
    return data


def pypi(path: str) -> dict | None:
    return registry(PYTHON, path)


def npm_metadata(name: str, spec: str) -> Package | None:
    """The compact index has deprecation notices. Read the full record only for the chosen release."""
    path = "/" + quote(name, safe="@")
    data = registry(JAVASCRIPT, path, "application/vnd.npm.install-v1+json")
    if data is None:
        return None
    if data.get("name") != name or not isinstance(data.get("versions"), dict):
        raise ServiceError("npm", "Invalid version list")
    versions = data["versions"]
    latest = data.get("dist-tags", {}).get("latest")
    if not spec or spec == "latest":
        version = latest
    elif spec in versions:
        version = spec
    else:
        matches = (v for v in versions if semver.exact(v) and semver.admits(spec, v))
        version = max(matches, key=semver.order, default=None)
    if not version or version not in versions:
        if not spec and versions:
            raise ServiceError("npm", "No latest release")
        return None
    if len(version) > 100 or not semver.exact(version):
        raise ServiceError("npm", "Invalid release")
    package = Package(name, version, kind=JAVASCRIPT, deprecated=str(versions[version].get("deprecated") or ""))
    try:
        record = registry(JAVASCRIPT, f"{path}/{quote(version, safe='')}")
        if not record or record.get("name") != name or record.get("version") != version:
            raise ServiceError("npm", "Missing release record")
    except (ServiceError, OSError, http.client.HTTPException, ValueError):
        # Keep a known deprecation or hole even when the links aren't available.
        return package
    return npm.metadata(record, package)


def release(kind, name, version, deadline, pool):
    read = npm_metadata if kind is JAVASCRIPT else metadata
    return pool.submit(read, name, version).result(timeout=max(0, deadline - time.monotonic()))


def metadata(name: str, version: str) -> Package | None:
    """One release of a library: the one asked for, or the newest. None when nothing like it was published."""
    data = pypi(f"/pypi/{name}/json")
    if data is None:
        return None
    info = data["info"]
    published = {v: files for v, files in (data.get("releases") or {}).items() if files}
    wanted = version or info["version"]  # v2.0 and 2.0.0 are the same release, whichever way PyPI writes it
    version = wanted if wanted in published else next((v for v in published if order(v) == order(wanted)), None)
    if version is None:
        return None
    if len(version) > 100 or not VERSION.fullmatch(version):
        raise ServiceError("PyPI", "Unknown version")
    if version != info["version"]:  # an older release has its own words and links
        try:
            info = (pypi(f"/pypi/{name}/{quote(version, safe='')}/json") or {})["info"]
        except (ServiceError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            info = {**info, "description": ""}
    urls = [*(info.get("project_urls") or {}).values(), info.get("home_page")]
    return Package(name, version, links=tuple(url for url in urls if isinstance(url, str)),
                   description=str(info.get("description") or "")[:60_000],
                   yanked=all(isinstance(f, dict) and f.get("yanked") for f in published[version]))


class CarefulServices(ProduckServices):
    """The same services, with a daily limit on the ones that cost credits."""

    spent = {need: deque() for need in PAID_A_DAY}
    lock = threading.Lock()

    def _first(self, need, code, *more):
        if need in PAID_A_DAY:
            with self.lock:
                used, now = self.spent[need], time.monotonic()
                while used and used[0] <= now - 24 * HOUR:
                    used.popleft()
                if len(used) >= PAID_A_DAY[need]:
                    raise LimitReached("Produck", "this page's limit for today is reached")
                used.append(now)
        return super()._first(need, code, *more)


def connect(deadline: float) -> ProduckServices:
    until = min(deadline, time.monotonic() + PRODUCK_FIRST)

    def wait(delay):
        if time.monotonic() + delay >= until:
            raise ServiceError("Produck", "Out of time")
        time.sleep(delay)

    if time.monotonic() >= deadline:
        raise TimeoutError
    router = Router.from_environment()
    router.timeout, router.wait = SOCKET_TIMEOUT, wait
    services = CarefulServices(router, wait=wait, keep=Path(tempfile.gettempdir()) / "taster-pages")
    services.connect()
    until = deadline
    return services


def findings(source, package, services, page, closely):
    found = answers(source, package, services, page, closely)
    said = getattr(services, "around", {}).get(source)
    return found + [asked_directly(source, "it gave no answer")] if said else found


def answers(source, package, services, page, closely):
    if source == "OSV":
        pins = [(package.name, package.version)]
        records = services.holes(pins)
        return checks.holes([package], records) or [
            Finding(NOTE, source, f"{package.pin} has no known security hole", "https://osv.dev")
        ]
    if source == "GitHub":
        repo = checks.github_repository(package)
        if not repo or any(part in ("", ".", "..") for part in repo):
            return [Finding(ASK, source, f"{package.name} lists no GitHub repository", page)]
        record = services.repository(*repo)
        if record is None:
            return [Finding(ASK, source, "GitHub couldn't find the listed repository", page)]
        return checks.repository(package, record)
    return own_words(services, package, page, closely)


def step(source, start, ok, found, fallback, about=""):
    return {
        "type": "step", "source": source, "about": about, "what": QUESTIONS.get(source, "Published releases"),
        "ok": ok, "seconds": round(time.monotonic() - start, 3),
        "findings": [
            {"level": f.level, "source": f.source, "text": f.text, "fixed_in": f.fixed_in,
             "link": f.link if isinstance(f.link, str) and LINK.fullmatch(f.link) else fallback}
            for f in found
        ],
    }


def failed(source, start, page, reason=None, about=""):
    link = {"OSV": "https://osv.dev", "GitHub": "https://github.com"}.get(source, page)
    text = reason or f"{source} gave no answer. Try again later."
    return step(source, start, False, [Finding(ASK, source, text)], link, about)


def check(source, package, services, page, deadline, about):
    start = time.monotonic()
    try:
        if start >= deadline:
            raise TimeoutError
        return step(source, start, True, findings(source, package, services, page, bool(about)), page, about)
    except Exception:
        # No upstream exception text (including credentials or response bodies) goes to a visitor.
        return failed(source, start, page, about=about)


def answer(name, version, steps, kind=PYTHON):
    verdict, reason = "no known problem", f"All three sources answered without flagging a problem for {kind.pin(name, version)}."
    # A known hole is a no, whatever else is unknown. Without one, a missing answer is a question.
    steps = sorted(steps, key=lambda s: s["ok"])
    for level, result in ((BLOCK, "refuse"), (ASK, "ask")):
        issue = next((f for s in steps for f in s["findings"] if f["level"] == level), None)
        if issue:
            verdict, reason = result, issue["text"]
            break
    return {"type": "answer", "library": name, "version": version, "verdict": verdict, "kind": "js" if kind is JAVASCRIPT else "python",
            "headline": reason, "instead": None}


def lookup(name, version, pool, kind=PYTHON):
    start = time.monotonic()
    deadline = start + DEADLINE
    page = kind.page(name)
    # npm needs two reads. Overlap them with route discovery inside the same 20 seconds.
    connection = pool.submit(connect, deadline) if kind is JAVASCRIPT else None
    try:
        package = release(kind, name, version, deadline, pool)
    except Exception:
        result = failed(kind.value, start, page)
        yield result
        yield answer(name, version, [result], kind)
        return
    if package is None:
        reason = f"{kind} has no release for {kind.pin(name, version)}." if version else f"{kind} lists no library called {name}, or nothing of it was ever published."
        result = step(kind.value, start, True, [Finding(BLOCK, kind.value, reason)], page)
        yield result
        yield answer(name, version, [result], kind)
        return

    page = kind.page(name, package.version)
    steps = []
    if notice := checks.withdrawn(package):
        steps.append(step(kind.value, start, True, notice, page))
        yield steps[-1]
    started = time.monotonic()
    services = None
    try:
        services = (connection or pool.submit(connect, deadline)).result(timeout=max(0, deadline - started))
        services.kind = kind
    except Exception:
        for source in THREE:
            steps.append(failed(source, started, page, "Taster couldn't connect to Produck to run the checks."))
            yield steps[-1]
    else:
        steps += yield from three(package, services, page, deadline, pool)
    result = answer(name, package.version, steps, kind)
    if result["verdict"] == "refuse":
        yield {**result, "type": "verdict"}  # on the screen at once, while something better is looked for
        try:
            result["instead"] = yield from better(package, steps, services, start + REPLACEMENT_DEADLINE, pool,
                                                  latest=kind is JAVASCRIPT and not version)
        except Exception:
            # The refusal stands; only the suggestion is missing.
            yield failed("Exa", time.monotonic(), "https://github.com", "The search for a replacement stopped before it was done.")
    yield result


def three(package, services, page, deadline, pool, about=""):
    """Ask the three services about one release at once. Yields each step as it ends."""
    steps, started = [], time.monotonic()
    pending = {pool.submit(check, source, package, services, page, deadline, about): source for source in THREE}
    try:
        for future in as_completed(pending, timeout=max(0, deadline - started)):
            pending.pop(future)
            steps.append(future.result())
            yield steps[-1]
    except TimeoutError:
        for future, source in pending.items():
            future.cancel()
            steps.append(failed(source, started, page, about=about))
            yield steps[-1]
    return steps


def moved_to(package, services, deadline, pool):
    """Look up merged changes, keeping dated evidence separate for each registry."""
    start = time.monotonic()
    kind, name = package.kind, package.name
    own, text, version = None, "", ""
    try:
        search = services.moves
        if kind is JAVASCRIPT and not package.deprecated:
            search = getattr(services, "vulnerable_moves", search)
        hits = pool.submit(search, name).result(timeout=deadline - start)
        moves = instead.read(name, hits, kind)
        records = pool.submit(services.repositories, [m.project for m in moves]).result(timeout=deadline - time.monotonic()) if moves else []
        options, own = instead.rank(moves, records, kind)
    except Exception as problem:
        last = LAST_KNOWN[kind].get(name)
        if last is None:
            yield failed("Exa", start, "https://github.com", "The search for a replacement gave no answer.")
            return None
        options = [instead.Option(last["name"], tuple(last["projects"]))] if last else []
        version = last.get("version", "")
        why = "The search limit has been reached." if isinstance(problem, LimitReached) else "The search gives no answer right now."
        text = f"{why} On {LAST_KNOWN['as_of']}: "
    if not options:
        text += f"No library that {instead.PROJECTS} known projects moved to was found"
        if own:
            text = f"{len(own.projects)} known projects went back to {kind.own} tools, {own.projects[0]['name']} among them"
        yield step("Exa", start, True, [Finding(NOTE, "Exa", text, own.projects[0]["link"] if own else "")], "https://github.com")
        return None
    name, projects = options[0].name, list(options[0].projects)
    text += f"{len(projects)} known projects moved to {name}, {projects[0]['name']} among them"
    yield step("Exa", start, True, [Finding(NOTE, "Exa", text, projects[0]["link"])], "https://github.com")
    return name, version, projects


def newer(package, blocks, deadline, pool, latest):
    """A fix in an advisory may never have been published on npm."""
    kind, name = package.kind, package.name
    if any(not f["fixed_in"] for f in blocks) and not package.deprecated:
        return None
    found = package if latest else release(kind, name, "", deadline, pool)
    need = max((f["fixed_in"] for f in blocks if f["fixed_in"]), key=kind.order, default="")
    if found and need and kind.order(found.version) < kind.order(need):
        found = release(kind, name, need, deadline, pool)
    if found and not checks.withdrawn(found) and kind.order(found.version) > kind.order(package.version):
        return found
    return None


def better(package, steps, services, deadline, pool, latest=False):
    """A fixed release or a replacement. Check it again even when the search was recorded."""
    blocks = [f for s in steps for f in s["findings"] if f["level"] == BLOCK]
    kind, projects = package.kind, []
    start = time.monotonic()
    found = newer(package, blocks, deadline, pool, latest)
    if not found:
        if all(f["fixed_in"] for f in blocks):
            if kind is PYTHON:
                return None
            note = Finding(NOTE, "npm", "The listed fix isn't available as a newer, supported release on npm.")
            yield step("npm", start, True, [note], kind.page(package.name))
        move = yield from moved_to(package, services, deadline, pool)
        if not move:
            return None
        name, version, projects = move
        found = release(kind, kind.key(name), version, deadline, pool)
    if not found or checks.withdrawn(found) or found.pin == package.pin or services is None:
        return None
    page = kind.page(found.name, found.version)
    checked = yield from three(found, services, page, deadline, pool, about=found.pin)
    result = answer(found.name, found.version, checked, kind)
    if result["verdict"] == "refuse":
        return None
    sure = result["verdict"] == "no known problem"
    why = ""
    if not projects:
        why = "npm does not mark this release as deprecated. " if package.deprecated else "The hole is fixed in this release. "
    why += "None of the checks found a problem with it." if sure else result["headline"]
    return {"library": found.name, "version": found.version, "sure": sure, "why": why, "link": page,
            "projects": [{"name": p["name"], "stars": p.get("stars"), "link": p["link"]} for p in projects[:5]
                         if LINK.fullmatch(p["link"])]}


class Run:
    """One producer, even if several browsers ask about the same release at once."""

    def __init__(self, kind=PYTHON):
        self.kind = kind
        self.changed = threading.Condition()
        self.events = []
        self.finished = None
        self.keep = HOUR

    def publish(self, event):
        with self.changed:
            self.events.append(event)
            if event["type"] == "step" and not event["ok"]:
                self.keep = AGAIN
            if event["type"] == "answer":
                self.finished = time.monotonic()
            self.changed.notify_all()

    def produce(self, request, pool):
        try:
            for event in lookup(*request, pool, self.kind):
                self.publish(event)
        except Exception:
            self.keep = AGAIN
            self.publish(answer(*request, [failed("Taster", time.monotonic(), "")], self.kind))

    def __iter__(self):
        pos, patience = 0, DEADLINE + 1
        while True:
            with self.changed:
                if not self.changed.wait_for(lambda: pos < len(self.events), patience):
                    return
                event = self.events[pos]
            yield event
            if event["type"] == "verdict":  # the search for something better may take longer
                patience = REPLACEMENT_DEADLINE + 1
            if event["type"] == "answer":
                return
            pos += 1


class Server(ThreadingHTTPServer):
    def __init__(self, address):
        super().__init__(address, Handler)
        self.lock = threading.Lock()
        self.starts = deque()
        self.runs = {}
        self.pool = ThreadPoolExecutor(CONCURRENT)
        self.connections = threading.BoundedSemaphore(32)

    def process_request(self, request, client_address):
        # Also bound HTTP threads for idle connections and duplicate subscribers.
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def acquire(self, visitor, request):
        with self.lock:
            now = time.monotonic()
            while self.starts and self.starts[0][0] <= now - HOUR:
                self.starts.popleft()
            self.runs = {k: r for k, r in self.runs.items() if r.finished is None or r.finished > now - r.keep}
            if request in self.runs:
                return self.runs[request]
            if len(self.starts) >= TOTAL or sum(v == visitor for _, v in self.starts) >= PER_VISITOR:
                return 429
            if sum(r.finished is None for r in self.runs.values()) >= CONCURRENT:
                return 503
            self.starts.append((time.monotonic(), visitor))
            run = self.runs[request] = Run(*request[2:])
            threading.Thread(target=run.produce, args=(request[:2], self.pool), daemon=True).start()
            return run

    def handle_error(self, request, client_address):
        pass  # socketserver's default traceback includes a visitor address

    def server_close(self):
        super().server_close()
        self.pool.shutdown(wait=False, cancel_futures=True)


class Handler(BaseHTTPRequestHandler):
    timeout = SOCKET_TIMEOUT
    server_version = "Taster"
    sys_version = ""

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_error(self, code, *args, **kwargs):
        self.respond(code, "text/plain", b"Request failed.")

    def respond(self, status, mime, data):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def visitor(self):
        """The visitor's address, only for the limits. Behind a host's proxy, the proxy itself writes it last in the list."""
        if os.environ.get("BEHIND_PROXY") == "1":
            return self.headers.get("X-Forwarded-For", "").rpartition(",")[2].strip()[:64] or "unknown"
        return self.client_address[0]

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/":
            path = "/index.html"
        if path in FILES:
            return self.respond(200, FILES[path], (ROOT / path[1:]).read_bytes())
        if path != "/api/check" or self.command == "HEAD":
            return self.send_error(404)
        if self.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none"):
            return self.send_error(403)
        try:
            request = parse(query)
        except ValueError:
            return self.send_error(400)

        run = self.server.acquire(self.visitor(), request)
        if isinstance(run, int):
            return self.send_error(run)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("X-Accel-Buffering", "no")
        if run.finished is not None:
            self.send_header("X-Taster-Cache", "hit")
        self.end_headers()
        secret = os.environ.get("PRODUCK_API_KEY", "").strip()
        for event in run:
            data = json.dumps(event)
            if secret:
                data = data.replace(json.dumps(secret)[1:-1], "[redacted]")
            self.wfile.write(f"data: {data}\n\n".encode())
            self.wfile.flush()

    do_HEAD = do_GET  # link previews ask for the headers only


if __name__ == "__main__":
    address = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8080"))
    with Server(address) as server:
        server.serve_forever()
