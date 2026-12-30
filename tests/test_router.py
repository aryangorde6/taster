import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from taster.router import Router
from taster.services import ServiceError


@pytest.fixture
def server():
    """A small router that follows a script of (status, headers, body-or-function) and notes what it was sent."""
    script, got = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append((message, dict(self.headers)))
            if message["method"] == "initialize":
                status, headers, body = 200, {"Mcp-Session-Id": "s1"}, {"jsonrpc": "2.0", "id": message["id"], "result": {}}
            elif message["method"].startswith("notifications/"):
                status, headers, body = 202, {}, ""
            else:
                status, headers, body = script.pop(0)
                body = body(message) if callable(body) else body
            data = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(data))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        log_message = lambda *_: None

    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    waits = []
    router = Router("secret-key-1", f"http://127.0.0.1:{http.server_port}/mcp", timeout=5, wait=waits.append)
    yield router, script, got, waits
    http.shutdown()


def answer(value, error=False):
    return lambda m: {"jsonrpc": "2.0", "id": m["id"], "result": {"isError": error, "content": [{"type": "text", "text": value}]}}


def test_it_starts_once_and_keeps_the_session(server):
    router, script, got, _ = server
    script += [(200, {}, answer('{"a": 1}')), (200, {}, answer("plain"))]
    assert router.search("x") == {"a": 1} and router.execute("y") == "plain"
    assert [m["method"] for m, _ in got] == ["initialize", "notifications/initialized", "tools/call", "tools/call"]
    assert got[-1][1]["Mcp-Session-Id"] == "s1" and got[-1][0]["params"] == {"name": "execute", "arguments": {"code": "y"}}


def test_busy_and_broken_answers_are_tried_again(server):
    router, script, _, waits = server
    script += [(429, {"Retry-After": "7"}, ""), (503, {}, ""), (200, {}, answer("fine"))]
    assert router.execute("x") == "fine"
    assert waits[0] == 7 and 2 <= waits[1] <= 2.5


def test_it_gives_up_after_three_tries(server):
    router, script, _, _ = server
    script += [(503, {}, "")] * 3
    with pytest.raises(ServiceError) as error:
        router.execute("x")
    assert error.value.attempts == 3 and "503" in error.value.message


@pytest.mark.parametrize("status, headers, word", [(401, {}, "refused"), (400, {}, "400"), (302, {"Location": "http://127.0.0.1:1/x"}, "302")])
def test_a_refusal_or_a_redirect_is_not_tried_again(server, status, headers, word):
    router, script, got, waits = server
    script.append((status, headers, ""))
    with pytest.raises(ServiceError) as error:
        router.execute("x")
    assert word in error.value.message and not waits


def test_the_key_never_shows_up_in_an_error(server):
    router, script, _, _ = server
    script.append((200, {}, answer("bad token secret-key-1 given", error=True)))
    with pytest.raises(ServiceError) as error:
        router.execute("x")
    assert "secret-key-1" not in str(error.value) and "[key]" in str(error.value)


def test_event_streams_are_read(server):
    router, script, _, _ = server
    script.append((200, {}, lambda m: 'event: message\ndata: {"jsonrpc":"2.0","method":"note"}\n\nevent: message\ndata: ' + json.dumps(answer("[1]")(m)) + "\n\n"))
    assert router.search("x") == [1]


def test_plain_http_is_refused():
    with pytest.raises(ServiceError):
        Router("k", "http://example.com/mcp")


def test_a_service_error_status_comes_back_as_an_answer(server):
    router, script, _, _ = server
    script.append((200, {}, answer('{"result": {"status": 403}, "error": null}', error=True)))
    assert router.execute("x")["result"] == {"status": 403}
    script.append((200, {}, answer('{"result": null, "error": "boom"}', error=True)))
    with pytest.raises(ServiceError) as error:
        router.execute("x")
    assert error.value.message == "boom"


def test_a_service_that_wants_its_own_sign_in_is_not_a_refused_key(server):
    router, script, _, _ = server
    script.append((401, {}, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "access denied, not authenticated"}}))
    with pytest.raises(ServiceError, match="needs a sign-in"):
        router.execute("x")
