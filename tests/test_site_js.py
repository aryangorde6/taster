"""The JavaScript page, with local registry and service replies only."""

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest
from test_produck import FakeRouter
from test_review import node_script
from test_site import HOSTILE, SECRET, SITE, FakeServices, app, get, merged, open_response, site  # noqa: F401

from taster.kinds import JAVASCRIPT as JS, PYTHON
from taster.services import LimitReached, ServiceError


@pytest.fixture
def npm(monkeypatch):
    """Map each name to a dict of versions. The last is the latest."""
    records = {"qs": {"1.2.3": {}}, "request": {"2.88.2": {"deprecated": "Use something else"}},
               "got": {"16.3.2": {}}, "xlsx": {"0.18.5": {}}, "dayjs": {"1.11.0": {}}}
    calls = []

    def registry(kind, path, accept="application/json"):
        calls.append((kind, path, accept))
        name, _, version = path[1:].replace("%2F", "!").partition("/")
        name = name.replace("!", "/")
        if name not in records:
            return None
        versions = records[name]
        if not version:
            return {"name": name, "dist-tags": {"latest": list(versions)[-1]}, "versions": versions}
        return {"name": name, "version": version, "repository": {"url": "git+https://github.com/org/lib.git"},
                "description": "Docs"}

    monkeypatch.setattr(site, "registry", registry)
    return records, calls


@pytest.fixture
def js_app(app, npm):
    server, fake = app
    fake.urls = []
    fake.page = lambda url: (fake.urls.append(url) or 200, "Documentation")
    fake.repositories = lambda names: [{"name": name, "stars": 100, "language": "TypeScript", "fork": False} for name in names]
    return server, fake


def events(app, name, kind="js"):
    raw = get(app, "/api/check?" + urlencode({"library": name, "kind": kind}))
    result = [json.loads(line[6:]) for line in raw.splitlines() if line]
    assert result[-1]["type"] == "answer"
    for event in result[:-1]:
        if event["type"] == "step":
            assert all(site.LINK.fullmatch(f["link"]) for f in event["findings"])
    return result


def problem(name, fixed=""):
    span = {"type": "SEMVER", "events": [{"introduced": "0"}] + ([{"fixed": fixed}] if fixed else [])}
    return {"id": "GHSA-1", "database_specific": {"severity": "HIGH"}, "summary": "bad",
            "affected": [{"package": {"name": name, "ecosystem": "npm"}, "ranges": [span]}]}


def test_request_parsing_and_no_work_on_bad_input(js_app, npm):
    for query in ("library=x&kind=", "library=x&kind=npm", "library=x&kind=JS", "kind=js",
                  "library=x&kind=js&kind=python", "library=x&kind=js&more=y", "library=lib@1&kind=python"):
        get(js_app, "/api/check?" + query, 400)
    for name in ("@scope", "x@", "x@npm:other", "org/project", "a\n", "@a/../x", "https://example.org", "x" * 101):
        get(js_app, "/api/check?" + urlencode({"library": name, "kind": "js"}), 400)
    assert not js_app[0].runs and not npm[1]


def test_two_registries_separate_runs_and_share_limits(js_app, monkeypatch):
    monkeypatch.setattr(site, "PER_VISITOR", 2)
    py = events(js_app, "qs", "python")
    js = events(js_app, "qs")
    assert py[-1]["kind"] == "python" and "qs==2.0" in py[-1]["headline"]
    assert js[-1]["kind"] == "js" and "qs@1.2.3" in js[-1]["headline"]
    assert js[-1]["verdict"] == "no known problem"
    assert {s["source"] for s in js[:-1]} == set(site.THREE)
    assert "https://www.npmjs.com/package/qs" in js_app[1].urls
    assert {r.kind for r in js_app[0].runs.values()} == {JS, PYTHON}
    for path in ("library=qs", "kind=js&library=QS@latest"):
        with open_response(js_app, "/api/check?" + path) as response:
            assert response.headers["X-Taster-Cache"] == "hit"
            response.read()
    get(js_app, "/api/check?library=dayjs&kind=js", 429)
    assert len(js_app[1].calls) == 2


def test_daily_limits_also_apply_across_languages(monkeypatch):
    monkeypatch.setattr(site.CarefulServices, "spent", {"moves": site.deque(), "page": site.deque()})
    monkeypatch.setattr(site, "PAID_A_DAY", {"moves": 1, "page": 1})
    py = site.CarefulServices(FakeRouter({"status": 200, "hits": []}, {"status": 200, "page": 200, "text": "hi"}))
    js = site.CarefulServices(FakeRouter(), kind=JS)
    py.moves("x")
    py.page(PYTHON.page("x"))
    with pytest.raises(LimitReached):
        js.vulnerable_moves("x")
    with pytest.raises(LimitReached):
        js.page(JS.page("x"))


def test_scoped_names_ranges_and_deprecation(npm):
    records, calls = npm
    records["@scope/a_b"] = {"1.2.0": {}, "1.5.0": {"deprecated": "Use 2"}, "2.0.0": {}}
    old = site.npm_metadata("@scope/a_b", "^1.2")
    assert calls == [(JS, "/@scope%2Fa_b", "application/vnd.npm.install-v1+json"), (JS, "/@scope%2Fa_b/1.5.0", "application/json")]
    assert old.pin == "@scope/a_b@1.5.0" and old.deprecated == "Use 2"
    assert site.checks.github_repository(old) == ("org", "lib")
    assert site.npm_metadata("@scope/a_b", "3") is None


def test_registry_has_no_redirects_and_rejects_large_answers(monkeypatch):
    conn, response = MagicMock(), MagicMock()
    conn.getresponse.return_value.__enter__.return_value = response
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr(http.client, "HTTPSConnection", connect)
    monkeypatch.setattr(site, "MAX_METADATA", 32)
    response.status = 302
    with pytest.raises(ServiceError):
        site.npm_metadata("dayjs", "")
    connect.assert_called_once_with("registry.npmjs.org", timeout=site.SOCKET_TIMEOUT)
    response.status, response.read.return_value = 200, b"x" * 33
    with pytest.raises(ServiceError, match="large"):
        site.npm_metadata("dayjs", "")
    response.read.assert_called_once_with(33)
    assert conn.close.call_count == 2


def test_missing_invalid_and_partial_records(js_app, npm, monkeypatch):
    assert events(js_app, "missing")[-1]["verdict"] == "refuse"
    assert "npm has no release" in events(js_app, "qs@9")[-1]["headline"]
    npm[0]["bad"] = {"../../bad": {}}
    assert events(js_app, "bad")[-1]["verdict"] == "ask"
    index = site.registry

    def broken(kind, path, *args):
        if path == "/qs" or path.startswith("/request/"):
            raise OSError(SECRET)
        return index(kind, path, *args)

    monkeypatch.setattr(site, "registry", broken)
    assert events(js_app, "qs")[-1]["verdict"] == "ask"
    assert events(js_app, "request")[-1]["verdict"] == "refuse"


def test_deprecated_uses_live_moves_and_rechecks_scoped_alternative(js_app, npm):
    fake = js_app[1]
    npm[0]["@cypress/request"] = {"1.0.0": {}}
    fake.hits = [merged("Replace request with @cypress/request", f"{owner}/lib") for owner in "ab"]
    stream = events(js_app, "request")
    assert stream[0]["source"] == "npm" and stream[4]["type"] == "verdict"
    assert "Use something else" in stream[-1]["headline"]
    other = stream[-1]["instead"]
    assert other["library"] == "@cypress/request" and other["sure"] and len(other["projects"]) == 2
    assert other["link"] == JS.page("@cypress/request")
    assert fake.calls == [[("request", "2.88.2")], [("@cypress/request", "1.0.0")]]
    assert fake.kind is JS
    assert sum(path == "/request" for _, path, _ in npm[1]) == 1


def test_deprecated_old_release_and_published_fix(js_app, npm):
    npm[0]["lib"] = {"1.0.0": {"deprecated": "Please upgrade"}, "2.0.0": {}}
    assert events(js_app, "lib@1")[-1]["instead"]["version"] == "2.0.0"
    npm[0]["lib"]["1.0.0"] = {}
    js_app[1].holes = lambda pins: {p: [problem("lib", "2.0.0")] if p[1] == "1.0.0" else [] for p in pins}
    answer = events(js_app, "lib@1.0.0")[-1]
    assert answer["instead"]["version"] == "2.0.0" and "fixed" in answer["instead"]["why"]
    assert not js_app[1].asked_moves


def unavailable(name):
    raise LimitReached("Exa", SECRET)


def test_unpublished_fix_and_recorded_no_match(js_app):
    fake = js_app[1]
    fake.records = [problem("xlsx", "0.20.2")]
    fake.vulnerable_moves = unavailable
    stream = events(js_app, "xlsx")
    assert stream[-1]["verdict"] == "refuse" and not stream[-1]["instead"]
    assert "listed fix isn't available" in stream[-3]["findings"][0]["text"]
    note = stream[-2]["findings"][0]["text"]
    assert "31 Dec 2026" in note and "No library" in note and "limit" in note


def test_recorded_choice_still_checked_and_only_for_npm(js_app):
    fake = js_app[1]
    fake.moves = unavailable
    stream = events(js_app, "request")
    answer = stream[-1]
    assert answer["instead"]["version"] == "16.3.2"
    assert [p["link"].split("/")[-1] for p in answer["instead"]["projects"]] == ["2952", "3100", "1771", "445"]
    assert fake.calls[-1] == [("got", "16.3.2")]
    fake.records = [problem("got")]
    assert not events(js_app, "request@2")[-1]["instead"]
    assert not events(js_app, "request", "python")[-1]["instead"]
    assert not events(js_app, "orjson")[-1]["instead"]


def test_text_is_redacted_and_untrusted_links_are_filtered(js_app, npm):
    npm[0]["request"]["2.88.2"]["deprecated"] = HOSTILE + SECRET
    js_app[1].repository = lambda *_: {"archived": True, "html_url": "https://www.npmjs.com@bad.test/x"}
    stream = events(js_app, "request")
    assert HOSTILE in stream[-1]["headline"] and "[redacted]" in stream[-1]["headline"]
    assert "bad.test" not in str(stream)


def test_route_discovery_and_metadata_share_a_deadline(npm, monkeypatch):
    waiting = threading.Event()
    fake = FakeServices()
    original = site.npm_metadata

    def read(*args):
        assert waiting.wait(1)
        return original(*args)

    def connect(deadline):
        waiting.set()
        time.sleep(0.3)
        return fake

    monkeypatch.setattr(site, "connect", connect)
    monkeypatch.setattr(site, "npm_metadata", read)
    monkeypatch.setattr(site, "DEADLINE", .08)
    with ThreadPoolExecutor(4) as pool:
        start = time.monotonic()
        stream = list(site.lookup("qs", "", pool, JS))
        assert time.monotonic() - start < .25
    assert stream[-1]["verdict"] == "ask" and len(stream) == 4


def test_client_opens_links_and_switches_without_stale_results():
    html = (SITE / "index.html").read_text()
    assert html.count('type="radio" name="kind"') == 2
    assert "min-height: 44px" in (SITE / "style.css").read_text()
    setup = """
    const nodes = {};
    function makeNode(value) {
      return {dataset:{}, value, placeholder:"Python", textContent:"hint",
              addEventListener(k, handler){this[k]=handler}, setAttribute(){}, prepend(){}, before(){},
              replaceChildren(){}, scrollIntoView(){}, querySelector(){return makeNode()}, querySelectorAll(){return []}};
    }
    const choicesForTest = [makeNode("python"),makeNode("js")];
    const buttons = [makeNode(),makeNode(),makeNode()];
    const document = {getElementById: id => nodes[id] ??= makeNode(),
      createElement: makeNode, querySelectorAll: s => s.includes("kind") ? choicesForTest : s.includes("examples") ? buttons : []};
    const location = {pathname:"/", search:"?library=xlsx&kind=js", hash:""};
    const history = {replaceState(a,b,path){this.path=path}};
    const urls = [];
    const fetch = (url, options) => new Promise(resolve => urls.push([url, options.signal, resolve]));
    """
    observe = """
    const start = [history.path,urls[0][0],buttons.map(b=>b.textContent),choicesForTest[1].checked,input.value];
    showAnswer({kind:"js",library:"xlsx",version:"0.18.5",verdict:"refuse",headline:"problem"});
    const pin = nodes.pin.textContent;
    choicesForTest[0].change();
    urls[0][2](new Response("stale"));
    setImmediate(() => console.log(JSON.stringify([start,pin,history.path,buttons.map(b=>b.textContent),
      input.placeholder,urls[0][1].aborted,output.hidden,steps.dataset,
      link("no","https://www.npmjs.com.attacker.test").href,link("ok","https://www.npmjs.com/package/qs").href])));
    """
    actual = node_script(setup + (SITE / "app.js").read_text() + observe, {})
    assert actual == [["/?library=xlsx&kind=js", "/api/check?library=xlsx&kind=js", ["xlsx", "request", "dayjs"], True, "xlsx"],
                      "xlsx@0.18.5", "/", ["orjson", "python-jose", "rich"], "Python", True, True, {}, None,
                      "https://www.npmjs.com/package/qs"]


def test_direct_fallback_asks_osv_about_npm(npm, monkeypatch):
    from test_direct import DownRouter, GOOD
    from taster import direct

    asked = []

    def reply(service, url, body=None):
        if service == "OSV":
            asked.append(body["package"])
            return {}
        return GOOD

    services = site.CarefulServices(DownRouter(), wait=lambda _: None)
    services.connect()
    monkeypatch.setattr(direct, "_ask", reply)
    monkeypatch.setattr(site, "connect", lambda _: services)
    with ThreadPoolExecutor(4) as pool:
        stream = list(site.lookup("dayjs", "", pool, JS))
    assert asked == [{"name": "dayjs", "ecosystem": "npm"}]
    assert stream[-1]["verdict"] == "no known problem"
    assert sum("Asked directly" in str(event) for event in stream) == 2
