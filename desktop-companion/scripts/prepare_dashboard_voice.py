"""Bundle the same verified Chinese model for the dashboard's local Vosk worker."""

from __future__ import annotations

import gzip
import shutil
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build(source: Path, destination: Path) -> None:
    if not (source / "model/am/final.mdl").is_file():
        raise SystemExit("Run prepare_voice.py macos first")
    destination.mkdir(exist_ok=True, parents=True)
    archive = destination / "vosk-cn-0.22.tar.gz"
    with gzip.GzipFile(str(archive), "wb", mtime=0) as raw:
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for file in [source / "model", *sorted((source / "model").rglob("*"))]:
                if file.is_symlink():
                    raise ValueError("Refusing a linked speech model")
                if file.is_dir():
                    entry = tar.gettarinfo(str(file), arcname=file.relative_to(source).as_posix())
                    entry.uid = entry.gid = entry.mtime = 0
                    entry.uname = entry.gname = ""
                    entry.mode = 0o755
                    tar.addfile(entry)
                elif file.is_file():
                    entry = tar.gettarinfo(str(file), arcname=file.relative_to(source).as_posix())
                    entry.uid = entry.gid = entry.mtime = 0
                    entry.uname = entry.gname = ""
                    entry.mode = 0o644
                    with file.open("rb") as data:
                        tar.addfile(entry, data)
    shutil.copy2(source / "LICENSE", destination / "LICENSE.txt")
    (destination / "NOTICE.txt").write_text(
        (source / "NOTICE.txt").read_text()
        + "\nvosk-browser 0.0.8, https://github.com/ccoreilly/vosk-browser (Apache License 2.0)\n"
    )


if __name__ == "__main__":
    build(ROOT / "build/voice-macos", ROOT.parent / "dashboard/public/offline-voice")
