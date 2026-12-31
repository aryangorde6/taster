"""One test for each mistake found in the review before the deadline. All of them failed on d029449."""

import base64
import http.client
import json
import shlex
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from test_agent import OK, FakeMachine, FakeServices, failing, hole, run
from test_instead import page, record
from test_produck import FakeRouter, services
from test_pull import git, repo  # noqa: F401 - local, disposable Git fixture
from test_site import site

from taster import checks, cli, guard, instead, project, pull
from taster.agent import ADD, ASK_PERSON, REFUSE, Report
from taster.produck import ProduckServices
from taster.project import Project, ProjectError
from taster.router import Router
from taster.services import ServiceError
from taster.trial import CleanMachine, Package, Probe, Step, TrialError
from taster.versions import admits

ROOT = Path(__file__).resolve().parents[1]
LIB = Package("lib", "1.0", links=("https://github.com/o/lib",))


def test_r01_dependency_floor_survives_handoff(small_project):
    class Machine(FakeMachine):
        def resolve(self, *requirements):
            version = "2" if "helper>=2" in requirements else "1"
            return [LIB, Package("helper", version)], OK

    known = {("helper", "1"): [hole("GHSA-1", "HIGH", "2", name="helper")]}
    report, machine = run(small_project, Machine(), FakeServices(known), "lib==1.0")
    if report.verdict == ADD:
        resolved, _ = machine.resolve(report.requirement)
        assert resolved == machine.installed, "The proposed line must reproduce the trial"


def test_r02_a_missing_sibling_answer_preserves_a_known_block(small_project):
    class Machine(FakeMachine):
        def resolve(self, *requirements):
            return [LIB, Package("helper", "1")], OK

    good = {"name": "lib", "version": "1.0", "status": 200, "vulns": [hole("GHSA-1", "HIGH")]}
    pending = {"name": "helper", "version": "1", "status": 503}
    fake = FakeServices()
    fake.holes = services([good, pending], [pending], [pending])[0].holes
    report, machine = run(small_project, Machine(), fake)
    assert (report.verdict, machine.installed) == (REFUSE, [])


def test_r03_agree_on_the_strongest_rating_across_aliases():
    low = hole("PYSEC-1", "LOW", aliases=["CVE-1"])
    high = hole("GHSA-1", "HIGH", aliases=["CVE-1"])
    levels = [checks.holes([LIB], {("lib", "1.0"): rows})[0].level
              for rows in ([low, high], [high, low])]
    assert levels == [checks.BLOCK, checks.BLOCK]


def test_r04_changed_parameterized_failure_is_new(small_project):
    before = failing("test_city[New York]")
    after = failing("test_city[New Delhi]")
    report, _ = run(small_project, FakeMachine(tests=(before, after)))
    assert report.verdict == ASK_PERSON


def test_r05_no_import_means_an_inconclusive_trial(small_project):
    report, _ = run(small_project, FakeMachine(probe=Probe(modules=[])))
    assert report.verdict == ASK_PERSON


def test_r06_yanked_pin_is_disclosed(small_project, monkeypatch):
    item = {"is_yanked": True, "requested": True, "metadata": {
        "name": "lib", "version": "1.0", "home_page": LIB.links[0]}}
    step = Step(True, 0, "[]\nTASTER-SPLIT\n" + json.dumps({"install": [item]}))
    resolver = CleanMachine()
    monkeypatch.setattr(resolver, "_run", lambda *args, **kwargs: step)
    machine = FakeMachine()
    machine.resolve = resolver.resolve
    report, _ = run(small_project, machine, want=LIB.pin)
    assert report.verdict != ADD and "yank" in str(report.findings).lower()


def test_r07_branch_and_trial_use_the_same_manifest(repo):
    path = repo / "pyproject.toml"
    path.write_text(path.read_text().replace("idna>=3", "idna>=4"))
    app = Project.load(repo)
    machine = FakeMachine()
    machine.load = lambda project: setattr(machine, "manifest", project.manifest_text())
    report, _ = run(repo, machine)
    try:
        branch = pull.make_branch(app, report)
    except pull.PullError as error:
        assert "commit" in str(error).lower() or "changes" in str(error).lower()
    else:
        handed_over = git(repo, "show", f"{branch}:pyproject.toml")
        assert ("idna>=4" in handed_over) == ("idna>=4" in machine.manifest)


def test_r08_version_order_uses_all_release_segments():
    pairs = [("2.0rc1", "2.0"), ("1.0", "1.0.post1"), ("99.0", "1!1.0"), ("2.dev1", "2a1")]
    fixes = [checks.holes([Package("lib", old)], {("lib", old): [hole("GHSA-1", "HIGH", new)]})[0].fixed_in
             for old, new in pairs]
    assert fixes == [new for old, new in pairs]


def test_r09_specifiers_distinguish_different_releases():
    mismatches = [("==2.0", "2.0rc1"), (">=1.0.post1", "1.0"), ("==1!2", "1!3")]
    assert [admits(*pair) for pair in mismatches] == [False] * 3


def test_r10_a_timeout_during_retest_is_inconclusive(small_project):
    try:
        report, _ = run(small_project, FakeMachine(tests=(OK, Step(False, 420, "", timed_out=True))))
    except TrialError:
        return
    assert report.verdict == ASK_PERSON and "time" in report.headline.lower()


def test_r11_a_missing_pin_is_not_evidence_of_a_source_only_project(small_project):
    machine = FakeMachine(versions=[])
    machine.resolve = lambda *_: ([], Step(False, 0, "No matching distribution found for lib==99 (from versions: 1, 2)"))
    report, _ = run(small_project, machine, FakeServices(status=200), "lib==99")
    assert "setup script" not in report.headline and not report.dead_end


def test_r12_a_missing_push_date_does_not_cancel_other_checks(small_project):
    report, _ = run(small_project, services=FakeServices(repo={"pushed_at": None}))
    assert report.verdict == ASK_PERSON and any(f.source == "GitHub" for f in report.findings)


def test_r13_recovery_of_the_only_failing_test_is_fine(small_project):
    report, _ = run(small_project, FakeMachine(tests=(failing("offline", passed=1), OK)))
    assert report.verdict == ADD


def test_r14_no_tests_is_distinct_from_failed_tests(small_project):
    empty = Step(False, 0, "no tests ran in 0.01s")
    report, _ = run(small_project, FakeMachine(tests=(empty,)))
    assert report.verdict == ASK_PERSON and "no tests" in report.headline.lower()


def test_r15_moving_to_lib_is_not_moving_away_from_it():
    hits = [page("Replace foo with lib for performance", owner) for owner in ("a/app", "b/app")]
    ranked, _ = instead.rank(instead.read("lib", hits), [record("a/app"), record("b/app")])
    assert not ranked


def test_r16_a_title_can_start_with_from():
    moves = instead.read("old-lib", [page("From old_lib to newlib", "o/r")])
    assert [m.new for m in moves] == ["newlib"]


def test_r17_a_reason_for_removal_is_not_a_destination():
    assert not instead.read("lib", [page("Remove lib to simplify builds", "o/r")])


def test_r18_two_packages_share_a_replacement():
    hit = page("Replace lib and foo with newlib", "o/r")
    assert [[m.new for m in instead.read(old, [hit])] for old in ("lib", "foo")] == [["newlib"], ["newlib"]]


# Service adapters. Run the bundled JavaScript against a constant in-memory
# response where the bug occurs before the reply gets back to Python.
def node_script(program, data):
    node = shutil.which("node")
    if not node:
        pytest.skip("This check needs an existing Node runtime")
    done = subprocess.run([node, "-e", program], input=json.dumps(data), text=True,
                          capture_output=True, timeout=8, check=True)
    return json.loads(done.stdout)


class ScriptRouter(FakeRouter):
    def execute(self, code):
        program = (
            'const reply = JSON.parse(require("fs").readFileSync(0, "utf8"));\n'
            'const produck = {call: async () => reply};\n'
            f'({code})().then(result => console.log(JSON.stringify({{result}})));'
        )
        return node_script(program, self.answers[0])


def test_r19_empty_body_is_not_a_completed_lookup():
    router = ScriptRouter({"status": 200, "body": None})
    with pytest.raises(ServiceError):
        ProduckServices(router, wait=lambda _: None).holes([("lib", "1")])


def test_r20_retry_packages_missing_from_the_answer():
    first = {"name": "a", "version": "1", "status": 200, "vulns": []}
    second = {"name": "b", "version": "2", "status": 200, "vulns": []}
    api, router, _ = services([first], [second])
    assert api.holes([("a", "1"), ("b", "2")]) == {("a", "1"): [], ("b", "2"): []}
    assert '[["b", "2"]]' in router.sent[-1]


def test_r21_missing_hits_leave_the_original_decision_intact(small_project):
    fake = FakeServices({("lib", "1.0"): [hole("GHSA-1", "HIGH")]})
    fake.moves = services({"status": 404})[0].moves
    report, _ = run(small_project, services=fake)
    assert report.verdict == REFUSE and "couldn't" in report.instead_note


def test_r22_missing_repository_list_is_an_unanswered_question():
    with pytest.raises(ServiceError):
        services({"status": 200})[0].repositories(["o/r"])


def test_r23_large_wrapped_readme_keeps_decodable_prefix(monkeypatch):
    data = base64.b64encode(b"Documentation\n" * 6000).decode()
    wrapped = "\n".join(data[i:i + 60] for i in range(0, len(data), 60))
    router = ScriptRouter({"status": 200, "body": {"content": wrapped}})
    api = ProduckServices(router, wait=lambda _: None)
    monkeypatch.setattr(api, "_raw", lambda *args: "Documentation\n")
    assert api.readme("o", "r").startswith("Documentation")


def test_r24_null_route_result_is_a_service_error():
    fake = FakeRouter()
    fake.search = lambda code: {"result": None}
    produck = ProduckServices(fake)
    produck.connect()  # no Python error, and the run goes on: OSV and GitHub have a second way
    with pytest.raises(ServiceError):
        produck.page("https://pypi.org/project/lib/")


def test_r25_empty_tool_result_is_a_service_error(monkeypatch):
    router = Router("fixture")
    monkeypatch.setattr(router, "_post", lambda *_: {"result": None})
    with pytest.raises(ServiceError):
        router.execute("")


def test_r26_plain_reply_matches_the_request_id(monkeypatch):
    router = Router("fixture", wait=lambda _: None)
    response = MagicMock(headers={}, read=lambda *_: b'{"id": 4, "result": {}}')
    response.__enter__.return_value = response
    monkeypatch.setattr(router, "_open", lambda *args, **kwargs: response)
    with pytest.raises(ServiceError):
        router._ask("tools/list", {})


def test_r27_interrupted_read_is_retried(monkeypatch):
    router = Router("fixture", wait=lambda _: None)
    response = MagicMock(headers={})
    response.__enter__.return_value = response
    response.read.side_effect = http.client.IncompleteRead(b"partial")
    broken = Mock(return_value=response)
    monkeypatch.setattr(router, "_open", broken)
    with pytest.raises(ServiceError):
        router._ask("tools/list", {})
    assert broken.call_count == 3


def test_r28_respect_the_requested_retry_delay(monkeypatch):
    from urllib.error import HTTPError

    waits = []
    router = Router("fixture", wait=waits.append)
    busy = HTTPError("https://example.invalid", 429, "busy", {"Retry-After": "60"}, None)
    monkeypatch.setattr(router, "_open", Mock(side_effect=busy))
    with pytest.raises(ServiceError):
        router._ask("tools/list", {})
    assert all(delay >= 60 for delay in waits)


def test_r29_do_not_keep_a_temporary_page_error_for_a_day(tmp_path):
    router = FakeRouter({"status": 200, "page": 503, "text": "Busy"},
                        {"status": 200, "page": 200, "text": "Documentation"})
    api = ProduckServices(router, keep=tmp_path, wait=lambda _: None)
    try:
        api.page("page")
    except ServiceError:
        pass
    assert api.page("page") == (200, "Documentation")


# Project discovery, local edits and reuse of the installed project.
PROJECT = '[project]\nname = "shop"\nversion = "1"\n'


def test_r30_changing_dev_dependencies_invalidates_the_install(tmp_path):
    (tmp_path / "requirements.txt").write_text("lib\n")
    dev = tmp_path / "requirements-dev.txt"
    dev.write_text("pytest==7\n")
    before = Project.load(tmp_path)
    old = before.install, before.shape()
    dev.write_text("pytest==8\n")
    after = Project.load(tmp_path)
    assert old != (after.install, after.shape())


def test_r31_first_dependency_in_a_project(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(PROJECT)
    app = Project.load(tmp_path)
    app.add_dependency("lib>=1")
    assert 'lib>=1' in path.read_text()


def test_r32_development_requirements_beside_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text(PROJECT + "dependencies = []\n")
    (tmp_path / "requirements-dev.txt").write_text("pytest\npytest-asyncio\n")
    command = shlex.split(Project.load(tmp_path).install)
    assert "requirements-dev.txt" in command or "pytest-asyncio" in command


def test_r33_explain_legacy_poetry_projects(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.poetry]\nname = "shop"\nversion = "1.0"\n'
        '[tool.poetry.dependencies]\npython = "^3.11"\nrequests = "^2.31"\n')
    try:
        app = Project.load(tmp_path)
    except ProjectError as error:
        assert "poetry" in str(error).lower()
    else:
        assert "requests" in app.install or "poetry" in app.install or "-e ." in app.install


def test_r34_dependency_group_names_are_normalized(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        PROJECT + 'dependencies = []\n[dependency-groups]\n'
        'test = [{include-group = "common-tools"}]\nCommon_Tools = ["pytest-cov"]\n')
    assert "pytest-cov" in Project.load(tmp_path).install


def test_r35_pytest_marker_excludes_the_container_python(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        '# Older project runner\npytest==7 ; python_version < "3.10"  # legacy only\n')
    assert "pytest" in shlex.split(Project.load(tmp_path).install)


def test_r36_indented_dependencies_are_editable(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(PROJECT + '  dependencies = ["foo"]\n')
    Project.load(tmp_path).add_dependency("lib")
    assert '"lib"' in path.read_text()


def test_r37_first_dependency_preserves_a_list_comment(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(PROJECT + 'dependencies = [\n  # Keep this list alphabetized\n]\n')
    Project.load(tmp_path).add_dependency("lib")
    assert "# Keep this list alphabetized" in path.read_text()


def test_r38_size_limit_is_checked_before_reading_an_oversized_file(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("lib\n")
    large = tmp_path / "large.dat"
    large.write_bytes(b"x" * 1025)
    monkeypatch.setattr(project, "MAX_PROJECT_BYTES", 1024)
    original = Path.read_bytes
    reads = []

    def read(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    with pytest.raises(ProjectError):
        Project.load(tmp_path).tar()
    assert large not in reads


def test_r39_committed_snapshot_uses_its_own_install_command(repo):
    before = Project.load(repo)
    path = repo / "pyproject.toml"
    path.write_text(path.read_text() + '\n[dependency-groups]\ndev = ["extra-tool"]\n')
    snapshot = Project.load(repo).as_committed()
    assert "extra-tool" not in snapshot.manifest_text()
    assert snapshot.install == before.install


# Parse command strings only. No installer is invoked.
def test_r40_a_cached_answer_for_the_base_package_does_not_cover_extras(small_project, tmp_path):
    cache = guard.Memory(tmp_path / "answers.json")
    app = Project.load(small_project)
    cache.put(app, "lib", (ADD, "base only", ""), "1.0")
    assert cache.get(app, "lib[docs]") is None


def test_r41_an_untried_pin_cannot_answer_for_a_different_pin(small_project, tmp_path):
    cache = guard.Memory(tmp_path / "answers.json")
    app = Project.load(small_project)
    machine = FakeMachine()
    machine.resolve = lambda *_: ([], OK)  # Already satisfied by a dependency of the project.
    guard._judge(app, "lib==1", lambda project, want: run(project.root, machine, want=want)[0], cache)
    assert cache.get(app, "lib==2") is None


def test_r42_dry_runs_do_not_add_packages():
    commands = ["pip install --dry-run rich", "poetry add --dry-run rich"]
    assert [guard.libraries(cmd) for cmd in commands] == [[], []]


def test_r43_pip_report_is_a_filename():
    assert guard.libraries("pip install --report plan.json rich") == ["rich"]


def test_r44_pdm_test_is_a_group_name():
    assert guard.libraries("pdm add -dG test pytest") == ["pytest"]


def test_r45_poetry_extras_belong_to_the_package():
    assert guard.libraries("poetry add requests --extras socks") == ["requests[socks]"]


def test_r46_uv_with_preserves_extras():
    assert guard.libraries("uv run --with 'httpx[http2,socks]' app.py") == ["httpx[http2,socks]"]


def test_r47_uv_short_with_has_the_same_meaning():
    assert guard.libraries("uv run -w rich app.py") == ["rich"]


def test_r48_recognize_isolated_tool_installs():
    commands = ["pipx install black", "uv tool install ruff"]
    assert [guard.libraries(cmd) for cmd in commands] == [["black"], ["ruff"]]


def test_r49_global_options_before_install():
    assert guard.libraries("pip --python .venv install rich") == ["rich"]


def test_r50_dependency_group_edits_are_visible():
    text = PROJECT + 'dependencies = []\n[dependency-groups]\ntest = ["pytest-cov"]\n'
    assert guard.declared("pyproject.toml", text) == {"pytest-cov": "pytest-cov"}


def test_r51_editing_a_dev_file_only_checks_the_new_line(tmp_path):
    (tmp_path / "requirements.txt").write_text("app-lib\n")
    dev = tmp_path / "requirements-dev.txt"
    dev.write_text("pytest\n")
    event = {"tool_name": "Write", "tool_input": {"file_path": str(dev), "content": "pytest\nruff\n"}}
    asked = []

    def consider(app, want):
        asked.append(want)
        return Report(want, "shop", ADD)

    guard.answer(event, consider)
    assert asked == ["ruff"]


# CLI and documentation contracts.
def test_r52_usage_error_is_not_a_personal_verdict():
    try:
        status = cli.main(["add"])
    except SystemExit as stop:
        status = stop.code
    assert status == cli.FAILED


def test_r53_reject_bad_input_before_connecting(monkeypatch, small_project, capsys):
    connect = Mock(side_effect=ServiceError("Produck", "offline"))
    monkeypatch.setattr(cli, "_services", connect)
    assert cli.main(["add", "two words", "--project", str(small_project)]) == cli.FAILED
    assert "library name" in capsys.readouterr().err
    connect.assert_not_called()


def test_r54_empty_pr_response_has_a_useful_error(monkeypatch, small_project):
    monkeypatch.setattr(pull, "_call", lambda *args: "")
    report = Report("lib", "shop", ADD, "ok", "lib>=1")
    with pytest.raises(pull.PullError):
        pull.open_pull_request(Project.load(small_project), report, "taster/add-lib")


def test_r55_test_command_without_counts_does_not_print_none(small_project):
    passed = Step(True, 0, "OK")
    report, _ = run(small_project, FakeMachine(tests=(passed, passed)))
    assert "None" not in pull.body(report)


def test_r56_document_file_selection_outside_git(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("lib\n")
    (tmp_path / "notes.txt").write_text("local notes\n")
    monkeypatch.setattr(project.subprocess, "run", Mock(side_effect=FileNotFoundError("git")))
    if "notes.txt" in Project.load(tmp_path).files():
        assert "Only the files git tracks" not in (ROOT / "README.md").read_text()


def test_r57_document_direct_lookups(monkeypatch):
    api = services({"status": 403})[0]
    fallback = Mock(return_value="Docs")
    monkeypatch.setattr(api, "_raw", fallback)
    assert api.readme("o", "r") == "Docs"
    if fallback.called:
        assert "Every outside question goes through" not in (ROOT / "README.md").read_text()


# The site's PyPI responses, deadlines and streamed UI.
def serve_metadata(monkeypatch, releases, version="2.0", **info):
    connection = Mock()
    response = Mock(status=200)

    def read(*args):
        path = connection.request.call_args.args[1]
        if path == "/pypi/lib/1.0/json":
            return json.dumps({"info": {"version": "1.0", "description": "Old docs"},
                               "urls": releases["1.0"]}).encode()
        return json.dumps({"info": {"version": version, **info}, "releases": releases}).encode()

    response.read.side_effect = read
    connection.getresponse.return_value = MagicMock()
    connection.getresponse.return_value.__enter__.return_value = response
    monkeypatch.setattr(http.client, "HTTPSConnection", lambda *args, **kwargs: connection)


def test_r58_no_published_releases_means_no_default_release(monkeypatch):
    serve_metadata(monkeypatch, {})
    assert site.metadata("lib", "") is None


def test_r59_site_warns_when_every_file_of_a_release_is_yanked(monkeypatch):
    serve_metadata(monkeypatch, {"2.0": [{"yanked": True, "yanked_reason": "packaging mistake"}]},
                   project_urls={"Source": LIB.links[0]})
    monkeypatch.setattr(site, "connect", lambda deadline: FakeServices())
    with ThreadPoolExecutor(4) as pool:
        events = list(site.lookup("lib", "2.0", pool))
    assert events[-1]["verdict"] != "no known problem" and "yank" in str(events).lower()


def test_r60_old_pin_does_not_inherit_the_latest_description(monkeypatch):
    serve_metadata(monkeypatch, {"1.0": [{"yanked": False}], "2.0": [{"yanked": False}]},
                   description="Only applies to 2.0")
    old = site.metadata("lib", "1.0")
    assert old is not None and "Only applies to 2.0" not in old.description


def test_r61_site_does_not_label_an_older_release_as_the_fix(monkeypatch):
    # The latest stable release predates the affected preview series.
    bad = hole("GHSA-1", "HIGH", "3.0")
    bad["affected"][0]["ranges"][0]["events"][0]["introduced"] = "2.5b1"
    fake = FakeServices({("lib", "2.5b1"): [bad]})
    monkeypatch.setattr(site, "connect", lambda deadline: fake)
    monkeypatch.setattr(site, "metadata", lambda name, version: Package(name, version or "2.0", links=LIB.links))
    with ThreadPoolExecutor(4) as pool:
        result = list(site.lookup("lib", "2.5b1", pool))[-1]
    assert result["verdict"] == REFUSE
    other = result["instead"]
    assert not other or other["version"] == "3.0" or "fixed" not in other["why"].lower()


def test_r62_daily_limit_is_disclosed_when_falling_back(monkeypatch):
    monkeypatch.setattr(site, "PAID_A_DAY", {"moves": 0, "page": 0})
    api = site.CarefulServices(FakeRouter())
    package = Package("lib", "1", description="Documentation")
    event = site.check("Firecrawl", package, api, "page", time.monotonic() + 5, "")
    assert "limit" in json.dumps(event).lower()


def test_r63_subscriber_waits_for_the_replacement_deadline(monkeypatch):
    run = site.Run()
    run.publish({"type": "verdict", "verdict": "refuse"})
    subscriber = iter(run)
    assert next(subscriber)["type"] == "verdict"

    def wait_for(predicate, timeout):
        # No real sleep. Simulate the next event 25 seconds after a fast refusal.
        if timeout < 25:
            return False
        run.publish({"type": "answer", "verdict": "refuse"})
        return predicate()

    monkeypatch.setattr(run.changed, "wait_for", wait_for)
    assert list(subscriber) == [{"type": "answer", "verdict": "refuse"}]


def test_r64_partial_stream_keeps_a_verdict_already_shown():
    # A minimal document for the real run() function. The response ends just
    # after the first verdict while the server looks for a replacement.
    setup = """
    const nodes = {};
    function makeNode() {
      return {dataset:{}, addEventListener(){}, setAttribute(){}, prepend(){},
              replaceChildren(){}, scrollIntoView(){}, querySelector(){return makeNode()},
              querySelectorAll(){return []}};
    }
    const document = {getElementById: id => nodes[id] ??= makeNode(),
                      createElement: makeNode, querySelectorAll: () => []};
    const data = require("fs").readFileSync(0, "utf8");
    const fetch = async () => new Response("data: " + data + "\\n\\n");
    """
    observe = """
    run("lib").then(() => console.log(JSON.stringify([nodes.verdict.textContent, nodes.instead.hidden])));
    """
    program = setup + (ROOT / "site/app.js").read_text() + observe
    verdict = {"type": "verdict", "library": "lib", "version": "1",
               "verdict": "refuse", "headline": "Already decided", "instead": None}
    assert node_script(program, verdict) == ["Don't add it", True]


def test_r65_maintenance_notice_survives_formatting():
    messages = ["This project is no longer\nmaintained.", "This project is **deprecated**."]
    assert [checks.page(LIB, "page", text)[0].level for text in messages] == [checks.ASK, checks.ASK]


def test_r66_an_old_version_notice_is_not_a_project_shutdown():
    text = "Versions before 2.0 are no longer supported. The project is actively maintained."
    assert checks.page(Package("lib", "3.0"), "page", text)[0].level == checks.NOTE


def test_r67_equivalent_pin_uses_published_spelling(monkeypatch):
    serve_metadata(monkeypatch, {"2.0": [{"yanked": False}]})
    name, version = site.parse("library=lib==v2.0")
    release = site.metadata(name, version)
    assert release is not None and release.version == "2.0"


def test_r68_an_installed_base_can_still_add_dependencies(tmp_path):
    (tmp_path / "requirements.txt").write_text("lib\n")
    machine = FakeMachine()
    machine.resolve = lambda *_: ([Package("support", "2")], OK)
    report, _ = run(tmp_path, machine, want="lib[docs]")
    assert report.packages and all("nothing to install" not in f.text for f in report.findings)


def test_r69_branch_and_pr_examples_need_separate_starting_points(repo, monkeypatch):
    docs = (ROOT / "README.md").read_text()
    example = docs.partition("Then, in your own project")[2].partition("It works for")[0]
    if "choose one" in example.lower() or "alternatives" in example.lower():
        return
    monkeypatch.setattr(cli, "_services", FakeServices)
    monkeypatch.setattr(cli.Taster, "consider", lambda self, want: Report(want, "shop", ADD, "ok", f"{want}>=1"))
    monkeypatch.setattr(pull, "open_pull_request", lambda *args: "https://example.invalid/pr/1")
    for line in example.splitlines():
        if line.startswith("taster add "):
            command = shlex.split(line.partition("#")[0])[1:]
            assert cli.main([*command, "--project", str(repo)]) == 0
