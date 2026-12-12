"""Knowledge targets are slugs, not paths (third independent review): desktop_merge_knowledge
wrote any *.json, e.g. target="../../../../evil" or an absolute path."""
import pytest

from screenbox.knowledge import KnowledgeStore


@pytest.mark.parametrize("slug", ["../../../../evil", "/tmp/abs", "a/b", "..", "", "UPPER", "-x"])
def test_target_must_be_a_slug(tmp_path, slug):
    store = KnowledgeStore(tmp_path / "k")
    with pytest.raises(ValueError):
        store._path_for(slug, "app")


def test_kind_and_desktop_are_checked(tmp_path):
    store = KnowledgeStore(tmp_path / "k")
    with pytest.raises(ValueError):
        store._path_for("calc", "../x")
    with pytest.raises(ValueError):
        store._path_for("calc", "app", desktop_id="../other")
    assert store._path_for("libreoffice-calc", "site").name == "libreoffice-calc.json"
