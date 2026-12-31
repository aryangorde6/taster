"""Exercise the real HTTP handler and Taster checks without contacting any services."""

import http.client
import importlib.util
import json
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import pytest

from taster.services import ServiceError

SITE = Path(__file__).parents[1] / "site"
spec = importlib.util.spec_from_file_location("taster_site", SITE / "server.py")
site = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site)

SECRET = "sentinel-for-leak-tests"
HOSTILE = "<img src=x onerror=alert(1)>"


class FakeServices:
    def __init__(self):
        self.records = []
        self.page_status = 200
        self.hits, self.asked_moves = [], []
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()

    def holes(self, packages):
        self.calls.append(packages)
        return {packages[0]: self.records}

    def repository(self, owner, name):
        assert (owner, name) == ("org", "lib")
        return {"pushed_at": datetime.now(timezone.utc).isoformat(), "license": {"spdx_id": "MIT"},
                "html_url": "https://github.com/org/lib"}

    def moves(self, name):
        self.asked_moves.append(name)
        return self.hits

    def repositories(self, names):
        return [{"name": n, "stars": 900, "language": "Python", "fork": False} for n in names]

    def page(self, url):
        assert url.startswith(("https://pypi.org/project/", "https://github.com/org/lib"))
        assert self.gate.wait(3)
        return self.page_status, "Documentation"


@pytest.fixture
def app(monkeypatch):
    fake = FakeServices()

    def metadata(name, version):
        if name == "missing":
            return None
        if name == "offline":
            raise OSError(SECRET)
        return site.Package(name, version or "2.0", links=("https://github.com/org/lib",))

    monkeypatch.setenv("PRODUCK_API_KEY", SECRET)
    monkeypatch.setattr(site, "metadata", metadata)
    monkeypatch.setattr(site, "connect", lambda deadline: fake)
    with site.Server(("127.0.0.1", 0)) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server, fake
        finally:
            fake.gate.set()
            server.shutdown()
            thread.join()


def open_response(app, path, **headers):
    conn = http.client.HTTPConnection(*app[0].server_address, timeout=4)
    conn.request("GET", path, headers=headers)
    return conn.getresponse()


def get(app, path, status=200, **headers):
    with open_response(app, path, **headers) as response:
        assert response.status == status
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        policy = response.headers["Content-Security-Policy"]
        assert "script-src 'self'" in policy and "frame-ancestors 'none'" in policy
        assert "unsafe-" not in policy
        data = response.read()
        assert SECRET.encode() not in data and SECRET not in str(response.headers)
        return data


def stream(app, name):
    data = get(app, "/api/check?" + urlencode({"library": name}))
    assert data.endswith(b"\n\n")
    events = [json.loads(line.removeprefix(b"data: ")) for line in data.splitlines() if line]
    assert events[-1]["type"] == "answer"
    early = [e for e in events if e["type"] == "verdict"]  # a refusal is shown before the search for a replacement
    assert len(early) == (events[-1]["verdict"] == "refuse" and events[0]["source"] != "PyPI")
    events = [e for e in events if e not in early]
    for event in events[:-1]:
        assert event["type"] == "step" and event["seconds"] >= 0
        assert event["what"] and event["findings"]
        for finding in event["findings"]:
            assert site.LINK.fullmatch(finding["link"])
    return events[:-1], events[-1]


def test_good_and_cached(app):
    steps, answer = stream(app, "Lib_A")
    assert {s["source"] for s in steps} == {"OSV", "GitHub", "Firecrawl"}
    assert all(s["ok"] for s in steps)
    assert answer["library"] == "lib-a" and answer["version"] == "2.0"
    assert answer["verdict"] == "no known problem" and answer["instead"] is None
    assert stream(app, "lib.a") == (steps, answer)
    assert app[1].calls == [[("lib-a", "2.0")]]
    assert stream(app, "lib-a==1.2.3")[1]["version"] == "1.2.3"
    assert len(app[1].calls) == 2


def test_bad_library_and_hostile_summary(app):
    app[1].records = [{"id": "GHSA-test", "database_specific": {"severity": "HIGH"}, "summary": HOSTILE}]
    steps, answer = stream(app, "lib==1.0")
    assert answer["verdict"] == "refuse" and HOSTILE in answer["headline"]
    issue = next(s for s in steps if s["source"] == "OSV")["findings"][0]
    assert issue["level"] == "block"
    assert issue["link"] == "https://osv.dev/vulnerability/GHSA-test"


def test_missing_project_and_failed_pypi(app):
    steps, answer = stream(app, "missing")
    assert len(steps) == 1 and steps[0]["source"] == "PyPI"
    assert answer["verdict"] == "refuse" and "missing" in answer["headline"]
    steps, answer = stream(app, "offline")
    assert not steps[0]["ok"] and answer["verdict"] == "ask" and "PyPI" in answer["headline"]
    assert not app[1].calls


def test_down_service_even_with_a_block(app, monkeypatch, capsys):
    def down(*args):
        raise ServiceError("GitHub", SECRET)

    monkeypatch.setattr(app[1], "repository", down)
    app[1].records = [{"id": "MAL-1"}]
    steps, answer = stream(app, "lib")
    assert any(not s["ok"] for s in steps)
    assert answer["verdict"] == "refuse" and "malicious" in answer["headline"]  # what is known to be bad stays bad
    monkeypatch.setattr(site, "connect", down)
    steps, answer = stream(app, "other")
    assert len(steps) == 3 and not any(s["ok"] for s in steps)
    assert answer["verdict"] == "ask"
    assert capsys.readouterr() == ("", "")


def test_failed_page_and_untrusted_links(app, monkeypatch):
    app[1].page_status = 502
    monkeypatch.setattr(app[1], "repository", lambda *args: {
        "archived": True, "pushed_at": "2020-01-01T00:00:00Z", "html_url": "https://github.com@evil.test/"
    })
    steps, answer = stream(app, "lib")
    assert "evil.test" not in str(steps)
    assert answer["verdict"] == "ask" and "Firecrawl" in answer["headline"]


def test_key_in_successful_response_is_redacted_too(app):
    app[1].records = [{"id": "GHSA-test", "summary": SECRET, "database_specific": {"severity": "MODERATE"}}]
    steps, answer = stream(app, "lib")
    assert "[redacted]" in answer["headline"] and answer["verdict"] == "ask"


def test_stream_starts_before_the_last_service_finishes(app):
    app[1].gate.clear()
    with open_response(app, "/api/check?library=lib") as response:
        assert response.headers.get_content_type() == "text/event-stream"
        first = json.loads(response.readline().removeprefix(b"data: "))
        assert first["source"] in ("OSV", "GitHub") and first["ok"]
        app[1].gate.set()
        assert b'"type": "answer"' in response.read()


def test_stalled_service_has_a_deadline(app, monkeypatch):
    app[1].gate.clear()
    monkeypatch.setattr(site, "DEADLINE", 0.15)
    start = time.monotonic()
    _, answer = stream(app, "slow")
    assert time.monotonic() - start < 2
    assert answer["verdict"] == "ask" and "Firecrawl" in answer["headline"]


def test_bad_input_never_starts_work(app):
    for value in ("", "../x", "--help", "a-", "a.", "_lib", "x==", "x==no", "lib==1..2", "a==1|whoami",
                  "a==1&b=c", "x\n", "x==1==1", "rich[all]", "https://example.org", "é", "x" * 101):
        get(app, "/api/check?" + urlencode({"library": value}), 400)
    for query in ("", "x=lib", "library=a&library=b", "library=rich&extra=1"):
        get(app, "/api/check?" + query, 400)
    get(app, "/api/check?library=test", 403, **{"Sec-Fetch-Site": "cross-site"})
    assert not app[0].runs
    assert site.parse("library=" + "x" * 100) == ("x" * 100, "")
    assert site.parse("library=Foo==2.0rc1.post1") == ("foo", "2.0rc1.post1")


def test_limits_and_expiry(app, monkeypatch):
    server, fake = app
    monkeypatch.setattr(site, "PER_VISITOR", 1)
    monkeypatch.setattr(site, "TOTAL", 2)
    stream(app, "one")
    get(app, "/api/check?library=two", 429, **{"X-Forwarded-For": "another-visitor"})
    list(server.acquire("another", ("two", "")))
    assert server.acquire("third", ("three", "")) == 429
    stream(app, "one")
    assert len(fake.calls) == 2
    assert site.HOUR == 3600
    now = time.monotonic()
    monkeypatch.setattr(site.time, "monotonic", lambda: now + 3601)
    stream(app, "one")
    assert len(fake.calls) == 3


def test_four_at_once_and_duplicate_requests_share_work(app):
    server, fake = app
    fake.gate.clear()
    runs = [server.acquire("visitor", (name, "")) for name in ("a", "b", "c", "d")]
    assert all(isinstance(r, site.Run) for r in runs)
    assert server.acquire("another", ("a", "")) is runs[0]
    get(app, "/api/check?library=e", 503)
    fake.gate.set()
    for run in runs:
        assert list(run)[-1]["verdict"] == "no known problem"


def test_pypi_only_uses_the_fixed_host_and_valid_release(monkeypatch):
    class Connection:
        status = 200

        def __init__(self, host, timeout):
            assert host == "pypi.org" and timeout > 0

        def request(self, method, path, headers):
            assert (method, path) == ("GET", "/pypi/lib/json")

        def getresponse(self):
            return self

        def __enter__(self):
            return self

        def read(self, limit):
            return b'{"info":{"version":"2","project_urls":{"Source":"https://github.com/org/lib"}},"releases":{"2":[{"yanked":false}],"1":[]}}'

        def close(self, *args):
            pass

        __exit__ = close

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    package = site.metadata("lib", "")
    assert package.version == "2" and site.checks.github_repository(package) == ("org", "lib")
    assert site.metadata("lib", "1") is None
    Connection.status = 302
    with pytest.raises(ServiceError):
        site.metadata("lib", "2")


def test_only_public_files_are_served_and_text_is_not_html(app):
    index = get(app, "/")
    assert index == get(app, "/index.html")
    assert b'<script src="/app.js" defer>' in index and b"<style" not in index
    script = get(app, "/app.js")
    assert b"textContent" in script
    for sink in (b"innerHTML", b"outerHTML", b"insertAdjacentHTML", b"document.write", b"eval("):
        assert sink not in script
    for path in site.FILES:
        assert get(app, path)
    for path in ("/server.py", "/Dockerfile", "/../.env", "/recorded/../../README.md", "/.git/config"):
        get(app, path, 404)


def test_recordings_have_no_local_paths_or_invented_times(app):
    mistune = json.loads(get(app, "/recorded/mistune.json"))
    quackpad = json.loads(get(app, "/recorded/quackpad.json"))
    for recording in (mistune, quackpad):
        for path in ("~/", "/home/", "/Users/", "/work/", "__init__.py"):
            assert path not in str(recording)
    assert mistune["tests_before"] == mistune["tests_after"] == 8
    assert len(mistune["events"]) == 13 and all(e["seconds"] > 0 for e in mistune["events"])
    assert [f["level"] for f in quackpad["findings"]] == ["block", "ask", "ask"]
    assert "seconds" not in str(quackpad)


def merged(title, project):
    return {"title": title, "url": f"https://github.com/{project}/pull/1", "text": f"# {title}\n\n- State: merged\n- Repository: {project}\n- Number: #1\n"}


def bad_only(app, name, fixed=""):
    events = [{"introduced": "0"}, *([{"fixed": fixed}] if fixed else [])]
    hole = {"id": "GHSA-1", "database_specific": {"severity": "HIGH"}, "summary": "bad",
            "affected": [{"package": {"name": name}, "ranges": [{"type": "ECOSYSTEM", "events": events}]}]}
    app[1].holes = lambda packages: {p: [hole] if p[0] == name and p[1] != fixed else [] for p in packages}


def test_a_refused_library_comes_with_what_known_projects_use(app):
    bad_only(app, "lib")
    app[1].hits = [merged("Replace lib with newlib", "a/a"), merged("Use newlib instead of lib", "b/b")]
    steps, answer = stream(app, "lib")
    assert answer["verdict"] == "refuse" and answer["instead"]["library"] == "newlib" and answer["instead"]["sure"]
    assert [p["name"] for p in answer["instead"]["projects"]] == ["a/a", "b/b"]
    assert [s["source"] for s in steps[3:4]] == ["Exa"] and {s["about"] for s in steps[4:]} == {"newlib==2.0"}


def test_a_replacement_with_a_known_hole_or_without_proof_is_not_offered(app):
    app[1].records = [{"id": "GHSA-1", "database_specific": {"severity": "HIGH"}}]  # every library has it
    app[1].hits = [merged("Replace lib with newlib", "a/a"), merged("Use newlib instead of lib", "b/b")]
    assert stream(app, "lib")[1]["instead"] is None
    app[1].hits = app[1].hits[:1]
    steps, answer = stream(app, "lib==1.0")
    assert answer["instead"] is None and "No library" in steps[-1]["findings"][0]["text"]


def test_an_old_version_points_to_the_fixed_one_without_a_search(app):
    bad_only(app, "lib", fixed="2.0")
    steps, answer = stream(app, "lib==1.0")
    assert (answer["instead"]["library"], answer["instead"]["version"]) == ("lib", "2.0") and "fixed" in answer["instead"]["why"]
    assert not app[1].asked_moves


def test_a_failed_search_leaves_the_refusal_standing(app, monkeypatch):
    bad_only(app, "lib")
    monkeypatch.setattr(app[1], "moves", lambda name: (_ for _ in ()).throw(ServiceError("Exa", SECRET)))
    steps, answer = stream(app, "lib")
    assert answer["verdict"] == "refuse" and answer["instead"] is None and not steps[-1]["ok"] and SECRET not in str(steps)


def test_behind_a_proxy_the_last_address_counts(app, monkeypatch):
    monkeypatch.setattr(site, "PER_VISITOR", 1)
    monkeypatch.setenv("BEHIND_PROXY", "1")
    with open_response(app, "/api/check?library=one", **{"X-Forwarded-For": "9.9.9.9, 1.1.1.1"}) as r:
        assert r.status == 200 and r.read()
    with open_response(app, "/api/check?library=two", **{"X-Forwarded-For": "8.8.8.8, 1.1.1.1"}) as r:
        assert r.status == 429  # a made-up first address doesn't help
    with open_response(app, "/api/check?library=two", **{"X-Forwarded-For": "2.2.2.2"}) as r:
        assert r.status == 200 and r.read()


def test_when_the_search_is_down_the_last_known_answer_is_used_with_its_date(app, monkeypatch):
    bad_only(app, "orjson")
    monkeypatch.setattr(app[1], "moves", lambda name: (_ for _ in ()).throw(ServiceError("Exa", "Produck is out of credits")))
    steps, answer = stream(app, "orjson")
    exa = next(s for s in steps if s["source"] == "Exa")
    assert "On 31 Dec 2026: 14 known projects moved to meteorjson" in exa["findings"][0]["text"]
    assert answer["instead"]["library"] == "meteorjson" and {s["about"] for s in steps[4:]} == {"meteorjson==2.0"}


def test_paid_answers_have_a_daily_limit_and_free_ones_do_not(monkeypatch):
    class Router:
        def search(self, code):
            return {"result": [[r, "public"] for routes in site_routes.values() for r in routes]}

        def execute(self, code):
            return {"result": {"status": 200, "page": 200, "text": "hi", "hits": [], "record": {}}}

    from taster.produck import ROUTES as site_routes
    monkeypatch.setattr(site.CarefulServices, "spent", {"moves": site.deque(), "page": site.deque()})
    monkeypatch.setattr(site, "PAID_A_DAY", {"moves": 1, "page": 2})
    first, second = site.CarefulServices(Router()), site.CarefulServices(Router())  # one limit for all visitors
    assert first.page("a") and second.page("b") and first.moves("x") == []
    for ask in (lambda: second.page("c"), lambda: second.moves("y")):
        with pytest.raises(ServiceError, match="limit for today"):
            ask()
    assert second.repository("o", "r") == {} or second.repository("o", "r") is None


def test_a_link_preview_gets_the_headers_and_starts_no_check(app):
    for path, status in (("/", 200), ("/api/check?library=lib", 404)):
        conn = http.client.HTTPConnection(*app[0].server_address, timeout=4)
        conn.request("HEAD", path)
        with conn.getresponse() as response:
            assert response.status == status and not response.read()
    assert not app[1].calls


def test_the_page_starts_with_only_the_files_its_image_gets(tmp_path):
    root = Path(site.__file__).resolve().parents[1]
    allowed = (root / "site/Dockerfile.dockerignore").read_text().splitlines()
    for line in (root / "site/Dockerfile").read_text().splitlines():
        if line.startswith("COPY "):
            *sources, target = line.split()[1:]
            for source in sources:
                assert f"!{source}{'*' if source.endswith('/') else ''}" in allowed  # Docker leaves out everything else
                to = tmp_path / target
                to.mkdir(parents=True, exist_ok=True)
                shutil.copytree(root / source, to, dirs_exist_ok=True) if source.endswith("/") else shutil.copy(root / source, to)
    done = subprocess.run([sys.executable, "-I", "-c", "import runpy; runpy.run_path('site/server.py')"], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_a_failure_is_not_remembered_for_an_hour(app, monkeypatch):
    clock, real = [0.0], time.monotonic
    monkeypatch.setattr(site.time, "monotonic", lambda: real() + clock[0])
    working = site.connect

    def down(deadline):
        raise ServiceError("Produck", "answered 504")

    monkeypatch.setattr(site, "connect", down)
    assert "couldn't connect" in stream(app, "lib")[1]["headline"]
    monkeypatch.setattr(site, "connect", working)
    assert stream(app, "lib")[1]["verdict"] == "ask"  # a second click right away doesn't ask everything again
    clock[0] = site.AGAIN + 1
    assert stream(app, "lib")[1]["verdict"] == "no known problem"
    clock[0] = site.HOUR - 60
    stream(app, "lib")
    assert len(app[1].calls) == 1  # a full answer is still kept


def test_a_search_that_breaks_off_says_so_and_is_tried_again(app, monkeypatch):
    app[1].records = [{"id": "GHSA-x", "database_specific": {"severity": "HIGH"}, "summary": "bad",
                       "affected": [{"package": {"name": "lib", "ecosystem": "PyPI"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "3.0"}]}]}]}]
    good = site.metadata

    def metadata(name, version):
        if version == "1.0":
            return good(name, version)
        raise OSError(SECRET)

    monkeypatch.setattr(site, "metadata", metadata)
    steps, answer = stream(app, "lib==1.0")
    assert answer["verdict"] == "refuse" and answer["instead"] is None
    assert not steps[-1]["ok"] and "stopped before it was done" in steps[-1]["findings"][0]["text"]


def test_the_page_still_answers_when_produck_is_slow_or_down(monkeypatch):
    """Produck gets a few seconds, then OSV and GitHub are asked directly and the answer says so."""
    from taster import direct

    def down(self, message):
        self.wait(site.PRODUCK_FIRST + 1)  # the first pause would already be too long

    monkeypatch.setenv("PRODUCK_API_KEY", SECRET)
    monkeypatch.setattr(site.Router, "_post", down)
    monkeypatch.setattr(direct, "_ask", lambda service, url, body=None: {"pushed_at": datetime.now(timezone.utc).isoformat(), "license": {"spdx_id": "MIT"},
                        "html_url": "https://github.com/org/lib"} if service == "GitHub" else {"vulns": [{"id": "MAL-1"}]})
    monkeypatch.setattr(site, "metadata", lambda name, version: site.Package(name, "2.0", links=("https://github.com/org/lib",), description="Words"))
    with ThreadPoolExecutor(4) as pool:
        events = list(site.lookup("lib", "", pool))
    assert events[-1]["verdict"] == "refuse" and "malicious" in events[-1]["headline"]
    said = [f["text"] for e in events if e["type"] == "step" for f in e["findings"]]
    assert sum("Asked directly, not through Produck" in text for text in said) == 2
