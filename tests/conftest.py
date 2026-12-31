import io
import zipfile

import pytest

from taster import direct
from taster.services import ServiceError

# This suite runs inside the sample project after its own dependencies are prepared.
collect_ignore = ["fixtures/python-shop/test_shop.py"]


@pytest.fixture(autouse=True)
def no_internet(monkeypatch):
    """No test may ask the real OSV or GitHub. A test about the second way puts its own answers here."""

    def nobody(service, url, body=None):
        raise ServiceError(service, "gave no answer")

    monkeypatch.setattr(direct, "_ask", nobody)


@pytest.fixture(autouse=True)
def git_name(monkeypatch):
    """Tests that commit work on a computer where git doesn't know anybody yet, such as GitHub's."""
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.com")


def make_wheel(name: str, version: str, files: dict[str, str]) -> bytes:
    """A wheel built by hand, so tests can use a badly behaved package that exists nowhere else."""
    info = f"{name}-{version}.dist-info"
    everything = dict(files)
    everything[f"{info}/METADATA"] = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    everything[f"{info}/WHEEL"] = "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    record = "".join(f"{path},,\n" for path in [*everything, f"{info}/RECORD"])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as wheel:
        for path, text in {**everything, f"{info}/RECORD": record}.items():
            wheel.writestr(path, text)
    return buffer.getvalue()


@pytest.fixture
def small_project(tmp_path):
    root = tmp_path / "shop"
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=77"]\nbuild-backend = "setuptools.build_meta"\n\n'
        '[project]\nname = "shop"\nversion = "1.0"\ndependencies = [\n    "idna>=3",  # names\n]\n\n'
        '[project.optional-dependencies]\ntest = ["pytest>=8"]\n\n[tool.setuptools]\npy-modules = ["shop"]\n'
    )
    (root / "shop.py").write_text("def total(prices):\n    return sum(prices)\n")
    (root / "tests" / "test_shop.py").write_text(
        "import idna\nfrom shop import total\n\n\ndef test_total():\n    assert total([2, 3]) == 5\n\n\n"
        "def test_idna():\n    assert idna.encode('x') == b'x'\n"
    )
    (root / ".env").write_text("REAL_SECRET=must-never-be-copied\n")
    return root


@pytest.fixture(scope="session", autouse=True)
def isolated_docker_cache(request):
    """Docker tests share only their own stores. Never expire a developer's cached project."""
    if not any(item.get_closest_marker("docker") for item in request.session.items):
        yield
        return
    import shutil
    import subprocess
    import uuid

    from taster import trial

    label = "taster-test-" + uuid.uuid4().hex
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(trial, "STORE", label)
        yield
        if not shutil.which("docker"):
            return
        volumes = subprocess.run(["docker", "volume", "ls", "-q", "--filter", "label=taster=1", "--filter", f"label={label}=1"],
                                 capture_output=True, text=True, timeout=60)
        for name in volumes.stdout.splitlines():
            if name.startswith(label + "-"):
                subprocess.run(["docker", "volume", "rm", name], check=True, capture_output=True, timeout=60)
