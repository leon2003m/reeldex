"""Pruning of vault notes whose entry no longer exists."""

import uuid

import pytest

from reeldex.stages.render import Vault, prune_orphans

pytestmark = pytest.mark.portable


def note(path, eid, owner=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'---\nreeldex_id: "{eid}"\ntype: tool\n---\n\n# X\n\n## Meine Notizen\n\n{owner}'
    )


def test_orphan_deleted_others_kept(conn, settings):
    root = settings.vault_dir
    gone, gone_owner = uuid.uuid4(), uuid.uuid4()
    live = uuid.uuid4()
    from reeldex.db import get_or_create_user

    uid = get_or_create_user(conn, "u")
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload) "
        "VALUES (%s, %s, 'tool', 'k', '{}')", (live, uid))
    conn.commit()
    note(root / "tools" / "gone.md", gone)
    note(root / "tools" / "owner.md", gone_owner, "my own text")
    note(root / "tools" / "live.md", live)
    note(root / "sources" / "src.md", gone)
    (root / "tools" / "noid.md").write_text("# no frontmatter\n")
    target = root / "tools" / "real.md"
    note(target, gone)
    (root / "places").mkdir(exist_ok=True)
    (root / "places" / "link.md").symlink_to(target)

    removed = prune_orphans(conn, Vault(root))

    assert "tools/gone" in removed and "tools/real" in removed
    assert not (root / "tools" / "gone.md").exists()
    assert (root / "tools" / "owner.md").exists()
    assert (root / "tools" / "live.md").exists()
    assert (root / "sources" / "src.md").exists()
    assert (root / "tools" / "noid.md").exists()
    assert (root / "places" / "link.md").is_symlink()
