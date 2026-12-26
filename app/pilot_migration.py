"""Import a protected snapshot before a replacement pilot starts."""

import json
import os
import tempfile
from pathlib import Path

STATE_FILES = (
    "app-settings.json",
    "device_players.json",
    "skill-deployment.json",
    "skill-access.json",
)
IMPORTED = ".dashboard-pilot-imported"
MAX_STATE_BYTES = 1024 * 1024


def _import_file(source: bytes, destination: Path) -> None:
    """Publish a complete file without replacing any existing app data."""
    if destination.exists():
        if destination.read_bytes() != source:
            raise FileExistsError(
                f"Different settings already exist: {destination.name}"
            )
        return

    # Create the temporary file in the private app data directory so a hard
    # link can publish it atomically. A power loss cannot leave partial JSON
    # under the real filename, and a retry can reuse a matching completed file.
    output = tempfile.NamedTemporaryFile(dir=destination.parent, delete=False)
    temporary: Path = Path(output.name)
    try:
        with output:
            output.write(source)
            output.flush()
            os.fsync(output.fileno())
        try:
            destination.hardlink_to(temporary)
        except FileExistsError:
            if destination.read_bytes() != source:
                raise FileExistsError(
                    f"Different settings already exist: {destination.name}"
                ) from None
    finally:
        temporary.unlink()


def import_settings(snapshot: Path, data: Path) -> bool:
    """Seed a fresh pilot with four state files from a verified app backup."""
    imported: Path = data / IMPORTED
    if imported.exists() or not (snapshot / "ready").is_file():
        return False

    files: dict[str, bytes] = {}
    for name in STATE_FILES:
        source: Path = snapshot / name
        if (
            source.is_symlink()
            or not source.is_file()
            or source.stat().st_size > MAX_STATE_BYTES
        ):
            raise ValueError(f"Invalid migration file: {name}")
        contents: bytes = source.read_bytes()
        try:
            record: object = json.loads(contents)
        except (UnicodeError, ValueError):
            raise ValueError(f"Invalid migration JSON: {name}") from None
        if not isinstance(record, dict):
            raise ValueError(f"Expected a settings object: {name}")
        files[name] = contents

    # Validate the entire handover before importing any file. This lets an
    # interrupted import resume without overwriting changes on an existing app.
    for name, contents in files.items():
        target: Path = data / name
        if target.is_symlink() or (target.exists() and target.read_bytes() != contents):
            raise FileExistsError(f"Different settings already exist: {name}")

    for name, contents in files.items():
        _import_file(contents, data / name)

    # The app may edit these files after starting. An already imported backup
    # must never replace a new OAuth session or a later device pairing.
    imported.touch(mode=0o600)
    return True


def main() -> None:
    """Run the handover before the add-on listens for playback requests."""
    if import_settings(Path("/pilot-migration"), Path("/data")):
        print("Imported Alexa pilot settings and device pairings.")


if __name__ == "__main__":
    main()
