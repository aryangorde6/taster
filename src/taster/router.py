"""The connection to Produck's hosted MCP router: one address, two tools (search and execute)."""

from __future__ import annotations

import http.client
import json
import os
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from . import __version__
from .services import Refused, ServiceError

ADDRESS = "https://agentic.tryproduck.com/mcp"
TRIES = 3
_AGAIN = {408, 429, 500, 502, 503, 504}
_MAX_REPLY = 20_000_000
_LONGEST_WAIT = 60  # seconds a service may ask us to wait; for longer, a person can try again later


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the key to another address, so it counts as an error."""

    def redirect_request(self, *_):
        return None


class Router:
    def __init__(self, key: str, address: str = ADDRESS, timeout: float = 45, wait: Callable[[float], None] = time.sleep):
        if not address.startswith("https://") and not address.startswith("http://127.0.0.1:"):
            raise ServiceError("Produck", "the router address must use https")
        self._key, self.address, self.timeout, self.wait = key, address, timeout, wait
        self._open = urllib.request.build_opener(_NoRedirect).open
        self._session, self._next, self._ready = "", 0, False
        self.calls = 0

    @classmethod
    def from_environment(cls) -> "Router":
        key = os.environ.get("PRODUCK_API_KEY", "").strip()
        if not key:
            raise ServiceError("Produck", "set PRODUCK_API_KEY first (see the README)")
        return cls(key)

    def tools(self) -> list[dict]:
        self._start()
        return self._ask("tools/list", {})["tools"]

    def search(self, code: str):
        return self._tool("search", code)

    def execute(self, code: str):
        return self._tool("execute", code)

    # -- plumbing -----------------------------------------------------------------------------

    def _tool(self, name: str, code: str):
        self._start()
        self.calls += 1
        result = self._ask("tools/call", {"name": name, "arguments": {"code": code}})
        if not isinstance(result, dict):
            raise ServiceError("Produck", "sent an empty answer")
        parts = [part for part in result.get("content") or [] if isinstance(part, dict)]
        text = "\n".join(str(part.get("text", "")) for part in parts if part.get("type") == "text")
        if result.get("isError"):
            try:
                reply = json.loads(text)
            except ValueError:
                reply = {}
            if isinstance(reply, dict) and not reply.get("error") and reply.get("result") is not None:
                return reply  # the script worked; it's the service behind it that answered with an error status
            message = str(reply.get("error") or text) if isinstance(reply, dict) else text
            raise ServiceError("Produck", self._hide(message)[:300] or f"{name} failed")
        if "structuredContent" in result:
            return result["structuredContent"]
        try:
            return json.loads(text)
        except ValueError:
            return text

    def _start(self) -> None:
        if self._ready:
            return
        about = {"name": "taster", "version": __version__}
        self._ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": about})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._ready = True

    def _ask(self, method: str, params: dict) -> dict:
        self._next += 1
        reply = self._post({"jsonrpc": "2.0", "id": self._next, "method": method, "params": params})
        if reply is None or "result" not in reply:
            message = ((reply or {}).get("error") or {}).get("message", "an empty answer")
            raise ServiceError("Produck", self._hide(str(message))[:300])
        return reply["result"]

    def _post(self, message: dict) -> dict | None:
        """Send one message. Try again on a timeout, a busy signal or a server error; never on a refusal."""
        for attempt in range(1, TRIES + 1):
            pause = 2 ** (attempt - 1) + random.random() / 2
            headers = {
                "Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18",
                "User-Agent": f"taster/{__version__}", **({"Mcp-Session-Id": self._session} if self._session else {}),
            }
            request = urllib.request.Request(self.address, json.dumps(message).encode(), headers)
            try:
                with self._open(request, timeout=self.timeout) as reply:
                    self._session = reply.headers.get("Mcp-Session-Id") or self._session
                    return _read(reply.read(_MAX_REPLY).decode("utf-8", "replace"), message.get("id"))
            except urllib.error.HTTPError as error:
                if error.code in (401, 403):
                    # Produck uses 401 twice: for a bad key, and inside a normal reply when a service wants its own sign-in.
                    inside = b'"jsonrpc"' in (error.read(2000) or b"")
                    why = "that service needs a sign-in in Produck's Connections first" if inside else "the key was refused"
                    raise Refused("Produck", why, attempts=attempt) from None
                problem = f"answered {error.code}"
                if error.code not in _AGAIN:
                    raise ServiceError("Produck", problem, attempts=attempt) from None
                asked = error.headers.get("Retry-After", "")
                if asked.isdigit():
                    if int(asked) > _LONGEST_WAIT:
                        raise ServiceError("Produck", f"{problem} and asks to wait {asked} seconds", attempts=attempt) from None
                    pause = max(pause, int(asked))
            except (OSError, ValueError, http.client.HTTPException) as error:  # timeouts, dropped connections, unreadable answers
                problem = self._hide(str(getattr(error, "reason", error)) or type(error).__name__)
            if attempt < TRIES:
                self.wait(pause)
        raise ServiceError("Produck", problem, attempts=TRIES)

    def _hide(self, text: str) -> str:
        return text.replace(self._key, "[key]")


def _read(text: str, wanted: int | None) -> dict | None:
    """The answer to message `wanted`, from plain JSON or from an event stream."""
    if wanted is None:
        return None
    if text.lstrip().startswith("{"):
        message = json.loads(text)
        if message.get("id") == wanted or message.get("id") is None and "error" in message:
            return message
        raise ValueError("an answer to another question")
    for event in text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in event.split("\n") if line.startswith("data:"))
        message = json.loads(data) if data else None
        if isinstance(message, dict) and message.get("id") == wanted:
            return message
    raise ValueError("no answer in the event stream")
