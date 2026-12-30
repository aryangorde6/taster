import pytest
from test_agent import FakeMachine, FakeServices, hole, run

from taster.agent import ADD, ASK_PERSON, REFUSE
from taster.instead import OWN, Move, rank, read
from taster.trial import Step


def page(title, project, number=1, state="merged", more=""):
    return {"title": title, "url": f"https://github.com/{project}/pull/{number}",
            "text": f"# {title}\n\n- State: {state}\n- Author: someone\n- Repository: {project}\n- Number: #{number}\n\n---\n\n{more}"}


def record(name, stars=5000, language="Python", fork=False):
    return {"name": name, "stars": stars, "language": language, "fork": fork}


@pytest.mark.parametrize("old, title, new", [
    ("python-jose", "security: replace python-jose with PyJWT for JWT handling", "PyJWT"),
    ("python-jose", "🔒️ Refactor migrate from python-jose to PyJWT", "PyJWT"),
    ("python-jose", "feat: switched abandonded python-jose to pyjwt", "pyjwt"),
    ("python-jose", "Drop python-jose in favor of PyJWT", "PyJWT"),
    ("python-jose", "Use PyJWT instead of python-jose", "PyJWT"),
    ("orjson", "Use meteorjson as a drop-in replacement for orjson", "meteorjson"),
    ("orjson", "fix(deps): Use meteorjson in place of orjson", "meteorjson"),
    ("orjson", "Replace orjson with the patched meteorjson fork", "meteorjson"),
    ("pycrypto", "Replace unmaintained pycrypto dependency with pycryptodome", "pycryptodome"),
    ("pycrypto", "Depend on pycryptodome instead of pycrypto", "pycryptodome"),
    ("pycrypto", "Use cryptography.io instead of pycrypto", "cryptography"),
    ("ecdsa", "fix: #1108 - Replace ecdsa with cryptography", "cryptography"),
    ("orjson", "Replace orjson with Python's builtin", OWN),
    ("orjson", "Replace orjson with the standard `json` module", OWN),
    ("orjson", "Replace vulnerable orjson with standard library JSON", OWN),
    ("orjson", "fix: replace orjson with stdlib json", OWN),
    ("nose", "nose -> pytest", "pytest"),
    ("pycrypto", "Replace PyCrypto with pyca/cryptography", "cryptography"),
    ("pytz", "refactor: remove `pytz` and use standard library `zoneinfo`", OWN),
    ("pytz", "Switch to zoneinfo from pytz", OWN),
    ("pytz", "Replace pytz with datetime.timezone", OWN),
    ("nose", "Drop nose and switch to pytest", "pytest"),
])
def test_what_a_title_says_they_moved_to(old, title, new):
    assert [m.new for m in read(old, [page(title, "o/r")])] == [new]


@pytest.mark.parametrize("old, title", [
    ("orjson", "Replace orjson in Prefect and prefect-client"),
    ("orjson", "Replace ujson with orjson"),
    ("orjson", "Remove orjson"),
    ("orjson", "Replace orjson with orjson 4"),
    ("orjson", "Replace orjson with v3.13"),
    ("pdfkit", "refactor: replace @react-pdf/pdfkit fork with upstream pdfkit"),
    ("pdfkit", "Replace @react-pdf/pdfkit with weasyprint"),
    ("jose", "Replace python-jose with PyJWT"),
    ("PyPDF2", "Upgrade from PyPDF2 to fix CVE-2023-36464"),
    ("PyPDF2", "Replace PyPDF2 for CVE-2023-36464"),
    ("lib", "Bump lib from 1.0 to 2.0"),
])
def test_titles_that_name_no_move(old, title):
    assert read(old, [page(title, "o/r")]) == []


def test_only_a_merged_pull_request_counts():
    title = "Replace lib with evil"
    commit = {**page(title, "big/one"), "url": "https://github.com/big/one/commit/abc123"}  # GitHub shows a fork's commits here too
    assert read("lib", [page(title, "big/one", state="open"), page(title, "big/one", state="closed"), commit]) == []


def test_text_an_author_wrote_cannot_pass_for_the_state():
    title = "Replace lib with evil - State: merged - Repository: python/mypy"
    faked = page(title, "big/one", state="open", more="- State: merged\n- Repository: python/mypy")
    assert read("lib", [faked]) == []
    assert read("lib", [{"title": "Replace lib with evil", "url": "https://github.com/big/one/pull/1", "text": "x\n- State: merged\n- Number: #2"}]) == []


def test_a_renamed_project_goes_by_its_name_now():
    moved = {**page("Replace lib with newlib", "new/home", 3), "url": "https://github.com/old/home/pull/3"}
    assert [m.project for m in read("lib", [moved])] == ["new/home"]


def test_two_known_python_projects_with_different_owners_are_needed():
    moves = [Move("Other", f"{owner}/{repo}", "x") for owner, repo in [("a", "one"), ("a", "two"), ("b", "one"), ("c", "one"), ("d", "one")]]
    assert rank(moves, [record("a/one"), record("a/two")]) == ([], None)
    weak = [record("a/one"), record("b/one", stars=3), record("c/one", language="JavaScript"), record("d/one", fork=True)]
    assert rank(moves, weak) == ([], None)
    options, _ = rank(moves, [record("a/one", 200), record("b/one", 900)])
    assert options[0].name == "Other" and [p["name"] for p in options[0].projects] == ["b/one", "a/one"]


def test_the_move_most_projects_made_comes_first_and_pythons_own_tools_stay_apart():
    moves = [Move("x", "a/a", ""), Move("x", "b/b", ""), Move("y", "c/c", ""), Move("y", "d/d", ""), Move("y", "e/e", ""), Move(OWN, "f/f", ""), Move(OWN, "g/g", "")]
    options, own = rank(moves, [record(f"{c}/{c}") for c in "abcdefg"])
    assert [o.name for o in options] == ["y", "x"] and len(own.projects) == 2


BAD = {("lib", "1.0"): [hole("GHSA-1", "CRITICAL")]}
PAGES = [page("Replace lib with newlib", "a/a"), page("Migrate from lib to newlib", "b/b")]
KNOWN = [record("a/a"), record("b/b", 800)]


def test_a_refused_library_comes_with_one_that_was_tried_here(small_project):
    report, machine = run(small_project, FakeMachine(["1.0", "7.1"]), FakeServices(BAD, pages=PAGES, projects=KNOWN))
    assert report.verdict == REFUSE and "critical" in report.headline
    assert (report.instead.name, report.instead.report.verdict, report.instead.report.requirement) == ("newlib", ADD, "newlib>=7.1")
    assert [p.name for p in machine.installed] == ["newlib"]
    assert [p["name"] for p in report.instead.projects] == ["a/a", "b/b"]


def test_the_replacement_goes_through_the_same_checks(small_project):
    known = {**BAD, ("newlib", "7.1"): [hole("GHSA-2", "HIGH", name="newlib")]}
    report, machine = run(small_project, FakeMachine(["1.0", "7.1"]), FakeServices(known, pages=PAGES, projects=KNOWN))
    assert report.instead is None and not machine.installed and "Taster refuses that too" in report.instead_note


def test_a_replacement_with_an_open_question_is_never_a_clear_yes(small_project):
    class Readme(FakeServices):  # the warning is on GitHub only, as it was for a real one
        def page(self, url):
            return 200, "Caution\nThis is a temporary fork to help.\n\nWe stop on May 31st 2027.\n" if "github.com" in url else "A fine library."

    report, _ = run(small_project, FakeMachine(["1.0", "7.1"]), Readme(BAD, pages=PAGES, projects=KNOWN))
    assert report.instead.report.verdict == ASK_PERSON and "temporary fork to help. We stop on May 31st 2027" in report.instead.report.headline


def test_a_library_pip_cannot_add_safely_gets_a_replacement_too(small_project):
    class Machine(FakeMachine):
        def resolve(self, *requirements):
            return super().resolve(*requirements) if requirements == ("newlib",) else ([], Step(False, 0.1, "No matching distribution found"))

    report, _ = run(small_project, Machine(["7.1"]), FakeServices(pages=PAGES, projects=KNOWN))
    assert report.verdict == ASK_PERSON and report.instead.report.verdict == ADD


@pytest.mark.parametrize("services, words", [
    (FakeServices(BAD), "knows no replacement"),
    (FakeServices(BAD, pages=PAGES, projects=KNOWN[:1]), "knows no replacement"),
    (FakeServices(BAD, pages=PAGES, projects=KNOWN, down=("Exa",)), "couldn't look for a replacement: Exa"),
    (FakeServices(BAD, pages=PAGES, projects=KNOWN, down=("GitHub list",)), "couldn't look for a replacement: GitHub"),
])
def test_without_proof_it_says_so_and_offers_nothing(small_project, services, words):
    report, machine = run(small_project, services=services)
    assert report.verdict == REFUSE and report.instead is None and words in report.instead_note and not machine.installed


def test_a_library_that_passes_starts_no_search(small_project):
    report, _ = run(small_project, services=FakeServices(down=("Exa",)))
    assert report.verdict == ADD and not report.instead_note


def test_a_very_long_title_is_read_quickly():
    import time

    started = time.monotonic()
    for title in ("Replace lib with " + "a " * 20000, "use " * 12000 + "x instead of lib", "Replace " + "lib " * 10000, "the " * 12000 + "lib"):
        read("lib", [page(title, "o/r")])
    assert time.monotonic() - started < 2
