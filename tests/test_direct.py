import pytest

from taster import direct
from taster.agent import ADD, REFUSE, Taster
from taster.produck import ProduckServices
from taster.pull import body
from taster.services import Refused, ServiceError

from test_agent import FakeMachine

HOLE = {"id": "GHSA-1", "summary": "bad", "database_specific": {"severity": "HIGH"}}
GOOD = {"html_url": "https://github.com/o/lib", "pushed_at": "2026-12-01T00:00:00Z", "stargazers_count": 900, "license": {"spdx_id": "MIT"}}


class Described(FakeMachine):
    words = "A library that does one thing."


class DownRouter:
    """Produck gives no answer: the first `times` calls fail."""

    def __init__(self, times=99, problem=None):
        self.left, self.asked, self.problem = times, 0, problem or ServiceError("Produck", "answered 504")

    def search(self, code):
        self.asked += 1
        self.left -= 1
        if self.left >= 0:
            raise self.problem
        return {"result": [], "error": None}

    execute = search


@pytest.fixture
def internet(monkeypatch):
    """What OSV and GitHub say when they are asked without Produck."""
    asked, replies = [], {"OSV": {}, "GitHub": GOOD}

    def ask(service, url, body=None):
        asked.append((service, url, body))
        reply = replies[service]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(direct, "_ask", ask)
    return asked, replies


@pytest.mark.parametrize("vulns, verdict", [([], ADD), ([HOLE], REFUSE)])
def test_taster_goes_on_when_produck_is_down(small_project, internet, vulns, verdict):
    from taster.project import Project
    internet[1]["OSV"] = {"vulns": vulns}
    produck = ProduckServices(DownRouter(), wait=lambda _: None)
    produck.connect()  # says nothing: the run goes on
    report = Taster(Project.load(small_project), produck, machine=Described).consider("lib")
    assert report.verdict == verdict
    assert {service for service, *_ in internet[0]} == {"OSV", "GitHub"}
    assert any(f.source == "OSV" and "not through Produck: answered 504" in f.text for f in report.findings)
    assert "OSV had to be asked directly" in body(report) or "GitHub and OSV had to be asked directly" in body(report)
    if verdict == REFUSE:
        assert "couldn't look for a replacement" in report.instead_note


def test_a_refused_key_still_stops_at_once(internet):
    produck = ProduckServices(DownRouter(problem=Refused("Produck", "the key was refused")), wait=lambda _: None)
    with pytest.raises(Refused):
        produck.connect()


def test_produck_is_asked_again_after_a_while(internet, monkeypatch):
    router = DownRouter(times=1)
    produck = ProduckServices(router, wait=lambda _: None)
    produck.connect()
    produck.holes([("lib", "1")])
    assert router.asked == 1  # not again at once
    produck._down = (produck._down[0] - 60, produck._down[1])
    produck.holes([("lib", "1")])
    assert router.asked == 2


def test_when_the_second_way_fails_too_nothing_is_known(internet):
    internet[1]["OSV"] = ServiceError("OSV", "answered 500")
    produck = ProduckServices(DownRouter(), wait=lambda _: None)
    with pytest.raises(ServiceError, match="504"):
        produck.holes([("lib", "1")])
    assert not produck.around


def test_a_long_list_is_read_to_its_end(monkeypatch):
    pages = {None: {"vulns": [{"id": "A"}], "next_page_token": "t"}, "t": {"vulns": [{"id": "B"}]}}
    monkeypatch.setattr(direct, "_ask", lambda service, url, body: pages[body.get("page_token")])
    assert direct.holes([("lib", "1")]) == {("lib", "1"): [{"id": "A"}, {"id": "B"}]}


@pytest.mark.parametrize("owner, name", [("..", "x"), ("o", ".."), ("o/x", "y"), ("o", "y?z"), ("", "x")])
def test_only_plain_names_go_into_an_address(internet, owner, name):
    assert direct.repository(owner, name) is None and not internet[0]


def test_only_githubs_own_new_address_is_followed():
    from urllib.request import Request
    old = Request("https://api.github.com/repos/o/old")
    follow = direct._StayThere().redirect_request
    assert follow(old, None, 301, "", {}, "https://api.github.com/repositories/1").full_url.endswith("/repositories/1")
    assert follow(old, None, 301, "", {}, "https://evil.example/") is None and follow(old, None, 301, "", {}, "http://127.0.0.1/") is None
