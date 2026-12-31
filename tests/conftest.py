import io
import zipfile

import pytest

from taster import direct
from taster.services import ServiceError


@pytest.fixture(autouse=True)
def no_internet(monkeypatch):
    """No test may ask the real OSV or GitHub. A test about the second way puts its own answers here."""

    def nobody(service, url, body=None):
        raise ServiceError(service, "gave no answer")

    monkeypatch.setattr(direct, "_ask", nobody)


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
