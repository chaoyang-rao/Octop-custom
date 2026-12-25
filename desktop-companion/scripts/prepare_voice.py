"""Build the optional offline voice assets from pinned Vosk releases."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL = "vosk-model-small-cn-0.22"
WHEELS = {
    "macos": (
        "44/19/5e8299237bc2005c3d155d3b48adba6fd6484465ad5c970302fc1d37947d/vosk-0.3.44-py3-none-macosx_10_6_universal2.whl",
        "029d0b3d6a5cff874c575b8a5814a4cccfb37608cff52e846c02a8c67a882801",
    ),
    "windows": (
        "73/11/4c967c41f482bb081d1b8c1e578ed5f28ae17939422de313ceb42d2523a4/vosk-0.3.44-py3-none-win_amd64.whl",
        "45b1b1136a5cba6066c51da9f852dca7a855744db4ab72b23750c681d36f3202",
    ),
}


def verified(cache: Path, url: str, digest: str) -> Path:
    path = cache / url.rsplit("/", 1)[1]
    if not path.exists():
        with urllib.request.urlopen(url, timeout=120) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Voice resource checksum mismatch")
        path.write_bytes(data)
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Unverified file in voice cache: {path.name}")
    return path


def prepare(platform: str, cache: Path) -> None:
    target = ROOT / "build" / f"voice-{platform}"
    target.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    wheel, checksum = WHEELS[platform]
    library = verified(cache, "https://files.pythonhosted.org/packages/" + wheel, checksum)
    model = verified(cache, f"https://alphacephei.com/vosk/models/{MODEL}.zip",
                     "3af8b0e7e0f835ae9d414ce5df580237a3cfb08d586c9fbbb0f7ff29ad5b14ba")
    with zipfile.ZipFile(library) as z:
        for name in z.namelist():
            if name.startswith("vosk/") and name.endswith((".dll", ".dyld")):
                (target / Path(name).name).write_bytes(z.read(name))
    with zipfile.ZipFile(model) as z:
        for info in z.infolist():
            path = Path(info.filename).relative_to(MODEL)
            if not info.is_dir() and ".." not in path.parts:
                dst = target / "model" / path
                dst.parent.mkdir(exist_ok=True, parents=True)
                dst.write_bytes(z.read(info))
    shutil.copytree(ROOT / "third_party/vosk", target, dirs_exist_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=WHEELS)
    parser.add_argument("--cache", type=Path, default=ROOT / "build/voice-downloads")
    options = parser.parse_args()
    prepare(options.platform, options.cache)
