"""Export a committed fork revision as the existing Home Assistant pilot app."""

import argparse
import io
import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import SplitResult, urlsplit


def export_pilot(ref: str, destination: Path, fixture_base: str) -> None:
    """Stage only tracked source so a build cannot carry workstation secrets."""
    url: SplitResult = urlsplit(fixture_base)
    if fixture_base and (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("The fixture base must be an HTTPS URL without credentials.")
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

        # The URL belongs to this installation. Keep it out of the fork while
        # making the new endpoint live in the same build as the existing pilot.
        build: Path = app / "build.yaml"
        metadata: str = build.read_text(encoding="utf-8")
        marker: str = '  DASHBOARD_MUSIC_FIXTURE_BASE: ""'
        if metadata.count(marker) != 1:
            raise ValueError("Could not find the pilot fixture setting in build.yaml.")
        build.write_text(
            metadata.replace(
                marker, f"  DASHBOARD_MUSIC_FIXTURE_BASE: {json.dumps(fixture_base)}"
            ),
            encoding="utf-8",
            newline="\n",
        )

        shutil.move(package, destination)


def main() -> None:
    """Parse the release ref, target directory, and optional fixture location."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--fixture-base", default="")
    args: argparse.Namespace = parser.parse_args()
    export_pilot(args.ref, args.destination.resolve(), args.fixture_base)


if __name__ == "__main__":
    main()
