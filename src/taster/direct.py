"""The second way to OSV and GitHub, for when Produck gives no answer. Both answer simple questions without a key.

Only fixed addresses are asked, and the names in them are checked first. Firecrawl and Exa have no such way.
"""

from __future__ import annotations

import http.client
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .services import ServiceError

_OSV, _GITHUB = "https://api.osv.dev/v1/query", "https://api.github.com/"
_MAX = 20_000_000
_PART = re.compile(r"(?!\.{1,2}$)[\w.-]+")


class _StayThere(HTTPRedirectHandler):
    """GitHub answers for a renamed repository with its new address. Nothing else is followed."""

    def redirect_request(self, request, fp, code, message, headers, url):
        return super().redirect_request(request, fp, code, message, headers, url) if url.startswith(_GITHUB) else None


def holes(packages: list[tuple[str, str]], ecosystem: str = "PyPI") -> dict[tuple[str, str], list[dict]]:
    def one(package: tuple[str, str]) -> list[dict]:
        found, ask = [], {"package": {"name": package[0], "ecosystem": ecosystem}, "version": package[1]}
        for _ in range(20):  # a long list comes in pages
            reply = _ask("OSV", _OSV, ask)
            found += [v for v in reply.get("vulns", []) if isinstance(v, dict) and "id" in v]
            if not reply.get("next_page_token"):
                return found
            ask["page_token"] = reply["next_page_token"]
        raise ServiceError("OSV", "its list doesn't end")

    with ThreadPoolExecutor(8) as pool:
        return dict(zip(packages, pool.map(one, packages)))


def repository(owner: str, name: str) -> dict | None:
    if not (_PART.fullmatch(owner) and _PART.fullmatch(name)):
        return None
    return _ask("GitHub", f"{_GITHUB}repos/{owner}/{name}")


def repositories(names: list[str]) -> list[dict]:
    asked = _ask("GitHub", f"{_GITHUB}search/repositories?" + urlencode({"q": " ".join(f"repo:{n}" for n in names), "per_page": 100}))
    return [{"name": r["full_name"], "stars": r.get("stargazers_count") or 0, "language": r.get("language") or "", "fork": bool(r.get("fork"))}
            for r in (asked or {}).get("items", [])]


def _ask(service: str, url: str, body: dict | None = None) -> dict | None:
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "taster"}
    try:
        with build_opener(_StayThere).open(Request(url, json.dumps(body).encode() if body else None, headers), timeout=8) as reply:
            answer = json.loads(reply.read(_MAX))
    except HTTPError as error:
        if error.code == 404 and service == "GitHub":
            return None
        raise ServiceError(service, f"answered {error.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise ServiceError(service, "gave no answer") from error
    if not isinstance(answer, dict):
        raise ServiceError(service, "sent an answer Taster can't read")
    return answer
