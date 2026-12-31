"""OSV, GitHub, Firecrawl and Exa, all reached through Produck's search and execute.

`search` tells which routes exist and can be used right now. `execute` calls them, several at once.
When a route is refused (a shared rate limit, say), the next route that answers the same question is used.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.request import build_opener

from .kinds import PYTHON, Kind
from .router import Router, _NoRedirect
from . import direct
from .services import LimitReached, Refused, ServiceError

# What Taster needs to know, and the routes that can answer it, best first.
ROUTES = {
    "holes": ["osv:post:/v1/query"],
    "repository": ["github:get:/repos/{owner}/{repo}", "github:get:/search/repositories"],
    "page": ["firecrawl:post:/scrape"],
    "readme": ["github:get:/repos/{owner}/{repo}/readme"],
    "moves": ["exa:post:/search"],
    "repositories": ["github:get:/search/repositories", "github:get:/repos/{owner}/{repo}"],
}
SERVICE = {"holes": "OSV", "repository": "GitHub", "page": "Firecrawl", "readme": "GitHub", "moves": "Exa", "repositories": "GitHub"}
TRIES = 3
_BUSY = {408, 425, 429, 500, 502, 503, 504}
_PAGE_LIMIT = 60_000
_SPENT = 402
_KEEP_SECONDS = 24 * 3600

# When Produck itself turns a call down there is no status, only a word such as "out_of_credits".
_CALL = """
  const call = async request => {
    const reply = await produck.call(request);
    return reply.status === undefined ? { status: reply.error === "out_of_credits" ? 402 : 502, body: null } : reply;
  };"""

_FIND = """async () => {
  const wanted = %s;
  return Promise.all(wanted.map(async id => {
    const route = await produck.getRoute(id).catch(() => null);
    return [id, route ? route.auth_status : "missing"];
  }));
}"""

# One run looks up every package, follows OSV's pages, and brings back only the fields the checks use.
_HOLES = """async () => {
  const packages = %s, route_id = %s;
  const keep = v => ({
    id: v.id, aliases: v.aliases || [], summary: v.summary || "", withdrawn: v.withdrawn || null,
    database_specific: { severity: (v.database_specific || {}).severity || null },
    affected: (v.affected || []).map(a => ({
      package: { name: (a.package || {}).name || "", ecosystem: (a.package || {}).ecosystem },
      ranges: (a.ranges || []).filter(r => ["ECOSYSTEM", "SEMVER"].includes(r.type)).map(r => ({ type: r.type, events: r.events })),
    })),
  });
  return Promise.all(packages.map(async ([name, version]) => {
    const vulns = [];
    let page_token;
    for (let page = 0; page < 10; page++) {
      const body = { package: { name, ecosystem: %s }, version, ...(page_token ? { page_token } : {}) };
      const reply = await produck.call({ route_id, body });
      if (reply.status !== 200) return { name, version, status: reply.status };
      // No holes is an empty object. Nothing at all, or half an answer, is no answer.
      const body_ok = reply.body && typeof reply.body === "object" && !reply.body_truncated && Array.isArray(reply.body.vulns || []);
      if (!body_ok) return { name, version, status: 502 };
      vulns.push(...(reply.body.vulns || []).map(keep));
      page_token = reply.body.next_page_token;
      if (!page_token) return { name, version, status: 200, vulns };
    }
    return { name, version, status: 502 };
  }));
}"""

_REPOSITORY = """async () => {
  const owner = %s, repo = %s, route_id = %s;
  const bySearch = route_id.endsWith("/search/repositories");
  const reply = await produck.call(bySearch
    ? { route_id, query: { q: `repo:${owner}/${repo}`, per_page: 1 } }
    : { route_id, path_params: { owner, repo } });
  const found = bySearch ? ((reply.body || {}).items || [])[0] : reply.body;
  if (reply.status !== 200 || !found) return { status: bySearch && reply.status === 422 ? 404 : reply.status === 200 ? 404 : reply.status };
  return { status: 200, record: {
    html_url: found.html_url, archived: !!found.archived, pushed_at: found.pushed_at,
    stargazers_count: found.stargazers_count || 0, license: { spdx_id: (found.license || {}).spdx_id || null },
  } };
}"""

# A page's file list and version history can be longer than its text, so they are left out. The router still cuts
# very long answers short, and then the body is unfinished JSON: the page's text is taken from the part that came.
_PAGE = """async () => {
  const reply = await produck.call({ route_id: %s, body: {
    url: %s, formats: ["markdown"], onlyMainContent: true, excludeTags: ["#history", "#files", "img", "svg"],
  } });
  let text = "", page = null;
  if (typeof reply.body === "string") {
    const start = reply.body.search(/"markdown"\\s*:\\s*"/);
    if (start >= 0) {
      const cut = reply.body.slice(start).replace(/^"markdown"\\s*:\\s*"/, "").slice(0, %d);
      text = cut.replace(/\\\\n/g, "\\n").replace(/\\\\(.)/g, "$1");
      page = text.length > 5000 ? 200 : null;  // a "not found" page is short, so a long one is there
    }
  } else {
    const data = (reply.body || {}).data || {};
    text = data.markdown || "";
    page = (data.metadata || {}).statusCode || null;
  }
  // An answer that doesn't say how the page itself replied is no answer: 502 means "try again".
  return { status: reply.status === 200 && !page ? 502 : reply.status, page, text: text.slice(0, %d) };
}"""

# Two ways to ask, because one search never shows every project that moved.
_MOVES = """async () => {
  const queries = %s, route_id = %s;
  const replies = await Promise.all(queries.map(query => produck.call({ route_id, body: {
    query, numResults: 50, includeDomains: ["github.com"], contents: { text: { maxCharacters: 400 } },
  } })));
  const bad = replies.find(r => r.status !== 200 || typeof r.body !== "object" || !r.body);
  if (bad) return { status: bad.status === 200 ? 502 : bad.status };
  const hits = replies.flatMap(r => r.body.results || []);
  return { status: 200, hits: hits.map(h => ({ title: h.title || "", url: h.url || "", text: (h.text || "").slice(0, 400) })) };
}"""

_README = """async () => {
  const [owner, repo] = %s;
  const reply = await produck.call({ route_id: %s, path_params: { owner, repo } });
  return { status: reply.status, content: reply.status === 200 ? String((reply.body || {}).content || "").replace(/\\s/g, "").slice(0, 88000) : "" };
}"""

_REPOSITORIES = """async () => {
  const names = %s, route_id = %s;
  const keep = r => ({ name: r.full_name, stars: r.stargazers_count || 0, language: r.language || "", fork: !!r.fork });
  if (!route_id.endsWith("/search/repositories")) {  // one by one, when the search is refused; the first ones have to do
    const replies = await Promise.all(names.slice(0, 12).map(n => {
      const [owner, repo] = n.split("/");
      return produck.call({ route_id, path_params: { owner, repo } });
    }));
    const bad = replies.find(r => ![200, 301, 404].includes(r.status));
    if (bad) return { status: bad.status };
    return { status: 200, found: replies.filter(r => r.status === 200 && r.body && r.body.full_name).map(r => keep(r.body)) };
  }
  const reply = await produck.call({ route_id, query: { q: names.map(n => "repo:" + n).join(" "), per_page: 100 } });
  if (reply.status === 422) return { status: 200, found: [] };  // GitHub's answer when none of them exists
  if (reply.status !== 200) return { status: reply.status };
  return { status: 200, found: ((reply.body || {}).items || []).map(keep) };
}"""
_REPOSITORY_NAME = re.compile(r"[\w.-]+/[\w.-]+")
_GIVE_IT_TIME = 15  # seconds before Produck is asked again after no answer. Its outages today lasted about a minute


class ProduckServices:
    needs = tuple(ROUTES)

    def __init__(self, router: Router, wait: Callable[[float], None] = time.sleep, keep: Path | None = None, kind: Kind = PYTHON):
        self.kind = kind
        self.router, self.wait, self.keep = router, wait, keep
        self.calls: list[dict] = []  # every call made, for the report
        self.around: dict[str, str] = {}  # services that were asked directly, and what Produck had said
        self._usable: dict[str, str] | None = None
        self._down: tuple[float, ServiceError] | None = None  # when Produck last gave no answer at all
        self._lock = threading.Lock()  # the three checks run at once, but routes are looked up once

    @classmethod
    def from_environment(cls) -> "ProduckServices":
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        return cls(Router.from_environment(), keep=base / "taster" / "pages")

    def connect(self) -> None:
        """Ask `search` which of the known routes exist and need no further sign-in.

        When Produck gives no answer, the run goes on: OSV and GitHub have a second way, and Produck is asked again later.
        """
        try:
            self._find_routes()
        except Refused:
            raise
        except ServiceError as error:
            self._down = time.monotonic(), error

    def _find_routes(self) -> None:
        ids = [route for need in self.needs for route in ROUTES[need]]
        pairs = self._run("search", "Produck", "find routes", _FIND % json.dumps(ids))
        if not isinstance(pairs, list) or not all(isinstance(p, list) and len(p) == 2 and isinstance(p[0], str) for p in pairs):
            raise ServiceError("Produck", "sent a list of routes Taster can't read")
        self._usable = dict(pairs)

    def holes(self, packages: list[tuple[str, str]]) -> dict[tuple[str, str], list[dict]]:
        try:
            return self._holes(packages)
        except ServiceError as error:
            left = [p for p in packages if p not in error.known]
            return error.known | self._directly("OSV", error, lambda: direct.holes(left, self.kind.value))

    def _directly(self, service: str, problem: ServiceError, ask: Callable):
        """The same question without Produck. If that fails too, what Produck said is the reason to show."""
        started = time.monotonic()
        try:
            answer = ask()
        except ServiceError:
            raise problem from None
        self.around[service] = problem.message
        self.calls.append({"tool": "direct", "service": service, "route": "", "status": 200, "seconds": round(time.monotonic() - started, 1)})
        return answer

    def _holes(self, packages: list[tuple[str, str]]) -> dict[tuple[str, str], list[dict]]:
        found: dict[tuple[str, str], list[dict]] = {}
        route = self._routes("holes")[0]
        for attempt in range(1, TRIES + 1):
            left = [p for p in packages if p not in found]
            answers = self._run("execute", "OSV", route, _HOLES % (json.dumps(left), json.dumps(route), json.dumps(self.kind)))
            answers = [a for a in answers if isinstance(a, dict)] if isinstance(answers, list) else []
            found |= {(a.get("name"), a.get("version")): a["vulns"] for a in answers if a.get("status") == 200 and isinstance(a.get("vulns"), list)}
            left = [p for p in packages if p not in found]  # by what was asked, so a package missing from the answer counts too
            if not left:
                return {p: found[p] for p in packages}
            if attempt < TRIES:
                self.wait(2 ** (attempt - 1))
        status = next((a["status"] for a in answers if a.get("status") not in (200, None)), "none")
        raise ServiceError("OSV", f"no answer for {len(left)} of {len(packages)} packages (status {status})", attempts=TRIES,
                           known={p: found[p] for p in packages if p in found})

    def repository(self, owner: str, name: str) -> dict | None:
        try:
            return self._first("repository", lambda route: _REPOSITORY % (json.dumps(owner), json.dumps(name), json.dumps(route))).get("record")
        except ServiceError as error:
            return self._directly("GitHub", error, lambda: direct.repository(owner, name))

    def page(self, url: str) -> tuple[int, str]:
        def read() -> list:
            reply = self._first("page", lambda route: _PAGE % (json.dumps(route), json.dumps(url), 2 * _PAGE_LIMIT, _PAGE_LIMIT))
            status = int(reply.get("page") or reply["status"])
            if status in _BUSY:  # the page itself is having trouble: that passes, so it isn't remembered
                raise ServiceError("Firecrawl", f"{url} answered {status}")
            return [status, str(reply.get("text") or "")]

        return tuple(self._kept("page", url, read))

    def vulnerable_moves(self, name: str) -> list[dict]:
        return self.moves(name, vulnerable=True)

    def moves(self, name: str, vulnerable: bool = False) -> list[dict]:
        ask = self.kind.searches(name, vulnerable)
        about = name if self.kind is PYTHON else f"{self.kind}/{vulnerable}/{name}"
        return self._kept("moves", about, lambda: self._first("moves", lambda route: _MOVES % (json.dumps(ask), json.dumps(route)), "hits")["hits"])

    def readme(self, owner: str, name: str) -> str:
        try:
            reply = self._first("readme", lambda route: _README % (json.dumps([owner, name]), json.dumps(route)))
        except ServiceError:
            if text := self._raw(owner, name):
                return text
            raise
        try:
            return base64.b64decode(reply.get("content") or "", validate=False).decode("utf-8", "replace")[:_PAGE_LIMIT]
        except ValueError as error:
            raise ServiceError("GitHub", "sent a README Taster can't read") from error

    @staticmethod
    def _raw(owner: str, name: str) -> str:
        """The same file from GitHub's file server, which has no shared limit. Used only when Produck's route is refused."""
        if not _REPOSITORY_NAME.fullmatch(f"{owner}/{name}"):
            return ""
        for file in ("README.md", "README.rst"):
            try:
                with build_opener(_NoRedirect).open(f"https://raw.githubusercontent.com/{owner}/{name}/HEAD/{file}", timeout=10) as reply:
                    return reply.read(_PAGE_LIMIT).decode("utf-8", "replace")
            except (OSError, http.client.HTTPException):
                continue
        return ""

    def repositories(self, names: list[str]) -> list[dict]:
        names = [n for n in dict.fromkeys(names) if _REPOSITORY_NAME.fullmatch(n)][:40]
        if not names:
            return []
        try:
            return self._first("repositories", lambda route: _REPOSITORIES % (json.dumps(names), json.dumps(route)), "found")["found"]
        except ServiceError as error:
            return self._directly("GitHub", error, lambda: direct.repositories(names))

    # -- plumbing -----------------------------------------------------------------------------

    def _routes(self, need: str) -> list[str]:
        with self._lock:
            if self._usable is None:
                if self._down and time.monotonic() - self._down[0] < _GIVE_IT_TIME:
                    raise self._down[1]
                try:
                    self._find_routes()
                except ServiceError as error:
                    self._down = time.monotonic(), error
                    raise
        states = {route: self._usable.get(route, "missing") for route in ROUTES[need]}
        ready = [route for route, state in states.items() if state in ("public", "instant", "ready")]
        if not ready:
            sign_in = "connect_required" in states.values()
            raise ServiceError(SERVICE[need], "connect it in Produck's Connections first" if sign_in else "Produck has no route for this now")
        return ready

    def _first(self, need: str, code: Callable[[str], str], a_list: str = "") -> dict:
        """Try each route in turn. Busy ones get another try; a refusal moves on to the next route.

        `a_list` names the list an answer must bring. Without it, the question isn't answered.
        """
        attempts, status = 0, 0
        for route in self._routes(need):
            for again in range(TRIES):
                attempts += 1
                reply = self._run("execute", SERVICE[need], route, code(route))
                status = reply.get("status") if isinstance(reply, dict) else None
                if not isinstance(status, int):
                    raise ServiceError(SERVICE[need], "sent an answer Taster can't read", attempts=attempts)
                if status in (200, 404):
                    if a_list and not isinstance(reply.get(a_list), list):
                        raise ServiceError(SERVICE[need], "sent an answer Taster can't read", attempts=attempts)
                    return reply
                if status not in _BUSY:
                    break
                if again < TRIES - 1:
                    self.wait(2 ** again)
        if status == _SPENT:
            raise LimitReached(SERVICE[need], "Produck is out of credits", attempts=attempts)
        raise ServiceError(SERVICE[need], f"answered {status}", attempts=attempts)

    def _kept(self, need: str, about: str, ask: Callable):
        """Firecrawl and Exa cost credits, so their answers are used again for a day. Holes are always looked up fresh."""
        if not self.keep:
            return ask()
        path = self.keep / (hashlib.sha256(f"{need}\0{about}".encode()).hexdigest()[:32] + ".json")
        try:
            if time.time() - path.stat().st_mtime < _KEEP_SECONDS:
                return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        answer = ask()
        try:
            self.keep.mkdir(parents=True, exist_ok=True, mode=0o700)
            fresh = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}")
            fresh.write_text(json.dumps(answer), encoding="utf-8")
            fresh.replace(path)
        except OSError:
            pass  # not being able to remember is no reason to fail
        return answer

    def _run(self, tool: str, service: str, route: str, code: str):
        started = time.monotonic()
        note = {"tool": tool, "service": service, "route": route, "status": "failed"}
        self.calls.append(note)
        if tool == "execute":
            code = code.replace("produck.call(", "call(").replace("async () => {", "async () => {" + _CALL, 1)
        try:
            reply = getattr(self.router, tool)(code)
        finally:
            note["seconds"] = round(time.monotonic() - started, 1)
        if not isinstance(reply, dict) or "result" not in reply or reply.get("error"):
            raise ServiceError(service, "Produck sent an answer Taster can't read")
        result = reply["result"]
        note["status"] = result.get("status", 200) if isinstance(result, dict) else 200
        return result
