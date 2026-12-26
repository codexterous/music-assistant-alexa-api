"""Check the pilot's one-time import before it opens any playback listener."""

import json
from pathlib import Path

import pytest

from pilot_migration import STATE_FILES, import_settings


def stage(directory: Path) -> None:
    """Stage the exact saved-state files and mark the transfer complete."""
    for name in STATE_FILES:
        (directory / name).write_text(json.dumps({"from": name}), encoding="utf-8")
    (directory / "ready").touch()


def test_resume_partial_import_then_leave_new_state_alone(tmp_path: Path) -> None:
    """
    A restart during import can leave one file already present. Finish the
    remaining files, then preserve settings that the running app changes later.
    """
    source: Path = tmp_path / "source"
    target: Path = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    stage(source)
    copied: Path = target / STATE_FILES[0]
    copied.write_bytes((source / copied.name).read_bytes())

    assert import_settings(source, target) is True
    assert all(
        (target / name).read_bytes() == (source / name).read_bytes()
        for name in STATE_FILES
    )
    assert (target / STATE_FILES[-1]).stat().st_size > 0

    copied.write_text('{"edited":true}', encoding="utf-8")
    assert import_settings(source, target) is False
    assert json.loads(copied.read_bytes()) == {"edited": True}


def test_import_conflict_preserves_existing_settings_and_pairings(
    tmp_path: Path,
) -> None:
    """
    If the destination already has a different saved skill, stop before copying
    any fixture files. Reusing existing settings must be an explicit decision.
    """
    source: Path = tmp_path / "source"
    target: Path = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    stage(source)
    conflicting: Path = target / STATE_FILES[-1]
    conflicting.write_text('{"existing":true}', encoding="utf-8")

    with pytest.raises(FileExistsError, match=conflicting.name):
        import_settings(source, target)

    assert json.loads(conflicting.read_bytes()) == {"existing": True}
    assert list(target.iterdir()) == [conflicting]


def test_incomplete_upload_is_inert(tmp_path: Path) -> None:
    """
    Uploads may be interrupted before the ready marker arrives. A missing marker
    leaves the app's data untouched even if one source file is already present.
    """
    source: Path = tmp_path / "source"
    target: Path = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / STATE_FILES[0]).write_text("{}", encoding="utf-8")

    assert import_settings(source, target) is False
    assert not list(target.iterdir())
