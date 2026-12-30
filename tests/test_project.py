import pytest

from taster.project import Project

START = '[project]\nname = "x"\nversion = "1"\ndependencies = ["idna>=3"]\n'
BUILD = '[build-system]\nrequires = ["setuptools"]\n'


@pytest.mark.parametrize("text, command", [
    (START + BUILD, "pip install -e . pytest"),
    (START + BUILD + '[project.optional-dependencies]\ntest = ["pytest>=8"]\n', "pip install -e '.[test]'"),
    (START + BUILD + '[dependency-groups]\ndev = ["pytest>=8", "ruff"]\n', "pip install -e . 'pytest>=8' ruff"),
    (START + BUILD + '[dependency-groups]\ndev = [{include-group = "t"}, "ruff"]\nt = ["pytest"]\n', "pip install -e . pytest ruff"),
    (START + BUILD + '[dependency-groups]\ndev = ["pytest-cov"]\n', "pip install -e . pytest-cov pytest"),
    (START + '[dependency-groups]\ndev = ["pytest>=8"]\n', "pip install 'idna>=3' 'pytest>=8'"),
    (START + BUILD + '[dependency-groups]\ndev = [{include-group = "dev"}]\n', "pip install -e . pytest"),
])
def test_how_a_project_is_installed_with_its_test_tools(tmp_path, text, command):
    (tmp_path / "pyproject.toml").write_text(text)
    assert Project.load(tmp_path).install == command


def test_a_requirements_project_gets_its_test_tools(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask\n")
    assert Project.load(tmp_path).install == "pip install -r requirements.txt pytest"
    (tmp_path / "requirements-dev.txt").write_text("pytest>=8\n")
    assert Project.load(tmp_path).install == "pip install -r requirements.txt -r requirements-dev.txt"


def test_a_command_given_by_hand_wins(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask\n")
    assert Project.load(tmp_path, install="make setup", test="make test").install == "make setup"
