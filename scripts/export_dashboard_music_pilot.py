"""Export a committed fork revision as the existing Home Assistant pilot app."""

import argparse
import io
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path


def export_pilot(ref: str, destination: Path) -> None:
    """Stage only tracked source so a build cannot carry workstation secrets."""
    if destination.exists():
        raise FileExistsError("Choose a new, empty export path.")

    fork: Path = Path(__file__).resolve().parents[1]
    archive: bytes = subprocess.check_output(
        ["git", "archive", "--format=zip", ref, "app", "pilot"], cwd=fork
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="alexa-pilot-export-", dir=destination.parent
    ) as work:
        staging: Path = Path(work)
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            files.extractall(staging)
        package: Path = staging / "package"
        app: Path = package / "music-assistant-alexa-api"
        package.mkdir()
        (staging / "pilot").rename(app)
        (staging / "app").rename(app / "app")
        (app / "repository.yaml").rename(package / "repository.yaml")

        shutil.move(package, destination)


def main() -> None:
    """Parse the release ref and target directory."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--ref", default="HEAD")
    args: argparse.Namespace = parser.parse_args()
    export_pilot(args.ref, args.destination.resolve())


if __name__ == "__main__":
    main()
