import pytest

from taster import semver
from taster.kinds import JAVASCRIPT as JS, PYTHON


def test_precedence():
    releases = "1.0.0-1 1.0.0-alpha 1.0.0-alpha.1 1.0.0-alpha.beta 1.0.0-beta.2 1.0.0-beta.11 1.0.0-rc.1 1.0.0 1.0.1".split()
    assert sorted(reversed(releases), key=semver.order) == releases
    assert JS.order("1.0.0+xyz") == JS.order("1.0.0")


@pytest.mark.parametrize("spec,yes,no", [
    ("^1.2", "1.9.0", "2.0.0"), ("^0.2.3", "0.2.9", "0.3.0"), ("^0.0.2", "0.0.2", "0.0.3"),
    ("~1.2", "1.2.9", "1.3.0"), ("1.x", "1.2.3", "2.0.0"), (">=1 <2", "1.9.9", "2.0.0"),
    ("1 || 2", "2.9.9", "3.0.0"), ("1.2 - 2.3", "2.3.99", "2.4.0"), ("latest", "3.0.0", "3.0.0-1"),
    ("^1.2.3-beta.2", "1.2.3-beta.3", "1.2.4-beta.3"), (">1.2", "1.3.0", "1.2.5"),
    ("<= 1.2", "1.2.5", "1.3.0"), ("*", "1.1.2", "1.1.2-1"),
])
def test_ranges(spec, yes, no):
    assert JS.admits(spec, yes)
    assert not JS.admits(spec, no)
    assert JS.library("@org/lib@" + spec).groups() == ("@org/lib", "", spec)


@pytest.mark.parametrize("name", ["@scope", "lib@", "org/name", "lib@npm:other", "file:x", "-x", "x;id", "x@1 || ",
                                  "x@git+https://host", "x@1 -v", "x@1.02.3", "@../name", "lib@1.2.3-01"])
def test_only_registry_requests(name):
    with pytest.raises(ValueError):
        JS.library(name)


def test_names():
    assert JS.key("A-b") != JS.key("a_b")
    assert JS.key("@S/A") == "@s/a"
    assert PYTHON.key("A-b") == PYTHON.key("a_b")
