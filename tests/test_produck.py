import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from taster.produck import ROUTES, ProduckServices
from taster.services import ServiceError

MAIN, SPARE = ROUTES["repository"]


class FakeRouter:
    """Answers `search` with route states, and `execute` from a script. Keeps the code it was sent."""

    def __init__(self, *answers, states=None):
        self.answers, self.states, self.sent = list(answers), states or {}, []

    def search(self, code):
        return {"result": [[r, self.states.get(r, "public")] for routes in ROUTES.values() for r in routes], "error": None}

    def execute(self, code):
        self.sent.append(code)
        return {"result": self.answers.pop(0), "error": None}


def services(*answers, **more):
    router, waits = FakeRouter(*answers, **more), []
    return ProduckServices(router, wait=waits.append), router, waits


def test_a_refused_route_is_replaced_by_the_next_one():
    produck, router, waits = services({"status": 403}, {"status": 200, "record": {"archived": False}})
    assert produck.repository("o", "r") == {"archived": False}
    assert MAIN in router.sent[0] and SPARE in router.sent[1] and not waits
    assert [(c["route"], c["status"]) for c in produck.calls[1:]] == [(MAIN, 403), (SPARE, 200)]


def test_a_busy_route_gets_another_try_first():
    produck, router, waits = services({"status": 503}, {"status": 200, "record": {}})
    produck.repository("o", "r")
    assert MAIN in router.sent[1] and waits == [1]


def test_when_every_route_is_refused_it_says_so():
    produck, _, _ = services({"status": 403}, {"status": 403})
    with pytest.raises(ServiceError) as error:
        produck.repository("o", "r")
    assert error.value.service == "GitHub" and error.value.attempts == 2


def test_a_missing_repository_is_an_answer_not_a_failure():
    produck, _, _ = services({"status": 404})
    assert produck.repository("o", "r") is None


def test_only_the_packages_without_an_answer_are_asked_again():
    good = {"name": "a", "version": "1", "status": 200, "vulns": []}
    produck, router, waits = services([good, {"name": "b", "version": "2", "status": 503}],
                                      [{"name": "b", "version": "2", "status": 200, "vulns": [{"id": "X"}]}])
    assert produck.holes([("a", "1"), ("b", "2")]) == {("a", "1"): [], ("b", "2"): [{"id": "X"}]}
    assert '[["b", "2"]]' in router.sent[1] and waits == [1]


def test_a_package_that_never_answers_fails_the_whole_check():
    produck, _, _ = services(*[[{"name": "a", "version": "1", "status": 500}]] * 3)
    with pytest.raises(ServiceError):
        produck.holes([("a", "1")])


def test_a_service_that_needs_signing_in_is_named():
    produck, router, _ = services(states={ROUTES["page"][0]: "connect_required"})
    with pytest.raises(ServiceError) as error:
        produck.page("https://pypi.org/project/x/")
    assert "Connections" in error.value.message and not router.sent


def test_a_page_answer_that_stays_unclear_fails():
    produck, router, _ = services(*[{"status": 502, "page": None, "text": ""}] * 3)
    with pytest.raises(ServiceError):
        produck.page("https://x")
    assert len(router.sent) == 3 and "!page ? 502" in router.sent[0]


def test_routes_are_looked_up_once_even_when_checks_run_at_once():
    produck, router, _ = services(*[{"status": 404}] * 8)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: produck.repository("o", "r"), range(8)))
    assert [c["tool"] for c in produck.calls].count("search") == 1


def test_outside_text_stays_data_inside_the_script():
    produck, router, _ = services({"status": 404})
    produck.repository('o"; steal(); "', "r`${x}`")
    assert json.dumps('o"; steal(); "') in router.sent[0] and "const repo" not in router.sent[0]


def test_moves_and_the_projects_behind_them_go_through_produck():
    hit = {"title": "Replace a with b", "url": "https://github.com/o/r/pull/1", "text": "- State: merged"}
    produck, router, _ = services({"status": 200, "hits": [hit]}, {"status": 200, "found": [{"name": "o/r", "stars": 1, "language": "Python", "fork": False}]})
    assert produck.moves("a") == [hit] and "exa:post:/search" in router.sent[0]
    assert produck.repositories(["o/r", "o/r", 'x" }) evil('])[0]["name"] == "o/r"
    assert '["o/r"]' in router.sent[1] and [c["service"] for c in produck.calls[1:]] == ["Exa", "GitHub"]
    assert produck.repositories([]) == []


def test_when_the_project_search_is_refused_they_are_asked_for_one_by_one():
    found = [{"name": "o/r", "stars": 900, "language": "Python", "fork": False}]
    produck, router, waits = services({"status": 403}, {"status": 200, "found": found})
    assert produck.repositories(["o/r"]) == found and not waits
    assert '"github:get:/search/repositories"' in router.sent[0] and '"github:get:/repos/{owner}/{repo}"' in router.sent[1]


def test_spent_credits_are_named_and_never_crash():
    produck, _, waits = services({"status": 402})
    with pytest.raises(ServiceError, match="out of credits"):
        produck.page("https://pypi.org/project/x/")
    assert not waits  # trying again wouldn't help
    for odd in ({}, None, [], "text", {"status": None}):
        with pytest.raises(ServiceError, match="can't read"):
            services(odd)[0].moves("x")


def test_every_script_turns_a_refused_call_into_a_status():
    produck, router, _ = services({"status": 200, "page": 200, "text": "hi"})
    produck.page("https://pypi.org/project/x/")
    code = router.sent[0]
    assert code.count("produck.call(") == 1 and "out_of_credits" in code and "await call({" in code


def test_paid_answers_are_kept_for_a_day_and_holes_never(tmp_path):
    import os
    router = FakeRouter({"status": 200, "page": 200, "text": "one"}, {"status": 200, "page": 200, "text": "two"},
                        [{"name": "a", "version": "1", "status": 200, "vulns": []}], [{"name": "a", "version": "1", "status": 200, "vulns": [1]}])
    produck = ProduckServices(router, keep=tmp_path)
    assert produck.page("u") == produck.page("u") == (200, "one") and len(router.sent) == 1
    for file in tmp_path.iterdir():
        os.utime(file, (1, 1))
    assert produck.page("u") == (200, "two")
    assert produck.holes([("a", "1")]) != produck.holes([("a", "1")])


def test_a_readme_comes_decoded():
    import base64
    produck, router, _ = services({"status": 200, "content": base64.encodebytes("Héllo".encode() * 40).decode()})
    assert produck.readme("o", "r").startswith("Héllo") and "/readme" in router.sent[0]


def test_a_refused_readme_is_read_from_githubs_file_server(monkeypatch):
    produck, _, _ = services({"status": 403})
    monkeypatch.setattr(ProduckServices, "_raw", staticmethod(lambda owner, name: f"{owner}/{name} says hi"))
    assert produck.readme("o", "r") == "o/r says hi"
    produck, _, _ = services({"status": 403})
    monkeypatch.setattr(ProduckServices, "_raw", staticmethod(lambda owner, name: ""))
    with pytest.raises(ServiceError):
        produck.readme("o", "r")
    monkeypatch.undo()
    assert ProduckServices._raw("..", "x/../../y") == ""  # never a path somebody made up
