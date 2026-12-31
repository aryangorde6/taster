import pytest

from taster.versions import admits, order


def test_versions_sort_as_pip_sorts_them():
    right = ["1.0.dev1", "1.0a1", "1.0b2", "1.0rc1", "1.0", "1.0+local", "1.0.post1", "1.0.1", "1.26.4", "2.0", "1!0.1"]
    assert sorted(reversed(right), key=order) == right
    assert order("1.0") == order("v1") == order("1.0.0") and order("1.0-1") == order("1.0.post1") and order("not a version") < order("0")


@pytest.mark.parametrize("spec, version, fits", [
    (">1.0", "1.0.post1", False), (">1.0", "1.0.1", True), ("<2.0", "2.0rc1", False), ("<2.0rc2", "2.0rc1", True), ("==2.0", "2.0+cu121", True),
    ("==2.0+cu121", "2.0", False), ("~=0.1.dev0", "0.2", True), ("==1!2.*", "1!2.5", True), ("==2.*", "1!2.5", False), ("!=1.*", "1.4", False),
])
def test_requirements_with_unusual_versions(spec, version, fits):
    assert admits(spec, version) is fits
