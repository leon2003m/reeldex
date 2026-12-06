import pytest

from reeldex.storage import MediaStore

pytestmark = pytest.mark.portable


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    return MediaStore(root)


def test_relative_path_resolves_under_root(store):
    assert store.abs("sources/a/b.txt") == store.root.resolve() / "sources" / "a" / "b.txt"


def test_parent_escape_is_refused(store):
    with pytest.raises(ValueError):
        store.abs("../outside.txt")


def test_absolute_path_outside_root_is_refused(store, tmp_path):
    with pytest.raises(ValueError):
        store.abs(str(tmp_path / "outside.txt"))


def test_symlink_pointing_outside_is_refused(store, tmp_path):
    (tmp_path / "secret.txt").write_text("x")
    (store.root / "link.txt").symlink_to(tmp_path / "secret.txt")
    with pytest.raises(ValueError):
        store.abs("link.txt")
