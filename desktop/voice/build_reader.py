"""Build the optional local Mandarin reader for arm64 macOS staging bundles."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import tarfile
import urllib.request
from pathlib import Path

SHERPA = "sherpa-onnx-v2.0.4-osx-arm64-shared-lib"
MODEL = "vits-melo-tts-zh_en"
RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
KOKORO = "kokoro-int8-multi-lang-v1_0"
ASR = "sherpa-onnx-x-asr-160ms-streaming-zipformer-transducer-zh-en-int8-2026-06-05"
SPEAKER_MODEL = (
    "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
    "speaker-recongition-models",
    "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
)
VAD_MODEL = (
    "silero_vad.onnx",
    "asr-models",
    "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
)
SOURCES = {
    KOKORO: ("tts-models", "72c347230107ef8a31098ec4d468a605244beef5f1ed00db97efa13518800653"),
    ASR: ("asr-models", "bdf2c0f2474d34bf479871b0f298c74a6f6bf15f24a492dc5401aa3041811915"),
    SHERPA: ("v2.0.4", "9a4eed2cc5315d1de1edd5bba8c826605f1c2e319410c50c900f1b5df172751c"),
    MODEL: ("tts-models", "826530766943389dad1512371db97997f51676922039268178105d79b5db8217"),
}


AUX = {
    "c-api.h": (
        "k2-fsa/sherpa-onnx/v2.0.4/sherpa-onnx/c-api/c-api.h",
        "584fab7e0a2e5efc2655fcf181f5949bf2fb506fbec0994c042cdf57b3ed277b",
    ),
    "SHERPA-LICENSE": (
        "k2-fsa/sherpa-onnx/v2.0.4/LICENSE",
        "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
    ),
    "ORT-LICENSE": (
        "microsoft/onnxruntime/main/LICENSE",
        "2f07c72751aed99790b8a4869cf2311df85a860b22ded05fa22803587a48922c",
    ),
}


def download(target: Path, url: str, checksum: str) -> None:
    if not target.exists():
        with urllib.request.urlopen(url, timeout=180) as r, target.open("xb") as out:
            shutil.copyfileobj(r, out)
    with target.open("rb") as data:
        if hashlib.file_digest(data, "sha256").hexdigest() != checksum:
            raise ValueError(f"Unexpected checksum for {target.name}")


def build(cache: Path, folder: Path) -> None:
    cache.mkdir(exist_ok=True, parents=True)
    folder.mkdir(parents=True)
    for name, (tag, digest) in SOURCES.items():
        archive = cache / (name + ".tar.bz2")
        download(archive, RELEASES + tag + "/" + archive.name, digest)
        with tarfile.open(archive) as packed:
            packed.extractall(folder, filter="data")
    resources = folder / "Resources" / "Mandarin"
    resources.parent.mkdir()
    (folder / MODEL).rename(resources)
    kokoro = resources.parent / "Kokoro"
    (folder / KOKORO).rename(kokoro)
    # v2 uses the local Mandarin/US dictionaries directly.
    shutil.rmtree(kokoro / "espeak-ng-data")
    (kokoro / "lexicon-gb-en.txt").unlink()
    asr = resources.parent / "BusinessASR"
    asr.mkdir()
    for file in [
        "README.md",
        "tokens.txt",
        "encoder.int8.onnx",
        "decoder.onnx",
        "joiner.int8.onnx",
    ]:
        shutil.copy2(folder / ASR / file, asr / file)
    (asr / "NOTICE.txt").write_text(
        "X-ASR-zh-en, 160 ms streaming INT8, Apache-2.0. Source: https://huggingface.co/GilgameshWind/X-ASR-zh-en\nONNX conversion by k2-fsa: https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models\n"
    )
    (kokoro / "NOTICE.txt").write_text(
        "Kokoro-82M v1.0, Apache-2.0. Source: https://huggingface.co/hexgrad/Kokoro-82M\nONNX conversion by k2-fsa: https://github.com/k2-fsa/sherpa-onnx/releases/tag/tts-models\n"
    )
    shutil.rmtree(folder / ASR)
    speaker_dir = resources.parent / "SpeakerID"
    speaker_dir.mkdir()
    for (fname, tag, digest), out_name in [(SPEAKER_MODEL, "speaker.onnx"), (VAD_MODEL, "silero_vad.onnx")]:
        cached = cache / fname
        download(cached, RELEASES + tag + "/" + fname, digest)
        shutil.copy2(cached, speaker_dir / out_name)
    (speaker_dir / "NOTICE.txt").write_text(
        "3D-Speaker CAM++ (zh/en 16kHz common advanced), Apache-2.0. Source: https://github.com/modelscope/3D-Speaker\n"
        "Silero VAD (v4, 16kHz), MIT License. Source: https://github.com/snakers4/silero-vad\n"
        "ONNX releases by k2-fsa: https://github.com/k2-fsa/sherpa-onnx\n"
    )
    for name, (source, digest) in AUX.items():
        download(cache / name, "https://raw.githubusercontent.com/" + source, digest)
        if name.endswith("LICENSE"):
            shutil.copy2(cache / name, resources / name)
    libs = folder / "Frameworks"
    libs.mkdir()
    helpers = folder / "Helpers"
    helpers.mkdir()
    for lib in ["libonnxruntime.dylib", "libsherpa-onnx-c-api.dylib"]:
        shutil.copy2(folder / SHERPA / "lib" / lib, libs / lib)
        subprocess.run(["codesign", "--force", "--sign", "-", str(libs / lib)], check=True)
    shutil.copy2(cache / "SHERPA-LICENSE", asr / "LICENSE")
    shutil.copy2(cache / "SHERPA-LICENSE", speaker_dir / "SHERPA-LICENSE")
    lib = libs / "libOctopASR.dylib"
    subprocess.run(
        [
            "xcrun",
            "clang",
            "-dynamiclib",
            "-O2",
            "-mmacosx-version-min=12.0",
            "-arch",
            "arm64",
            "-fobjc-arc",
            "-I" + str(cache),
            "-L" + str(libs),
            "-Wl,-rpath,@loader_path",
            "-Wl,-install_name,@rpath/libOctopASR.dylib",
            "-lsherpa-onnx-c-api",
            "-framework",
            "WebKit",
            "-framework",
            "Foundation",
            "-framework",
            "AppKit",
            "-framework",
            "AVFoundation",
            "-framework",
            "Security",
            str(Path(__file__).with_name("Transcriber.m")),
            str(Path(__file__).with_name("QwenRealtime.m")),
            str(Path(__file__).with_name("SpeakerGate.m")),
            "-o",
            str(lib),
        ],
        check=True,
    )
    subprocess.run(["codesign", "--force", "--sign", "-", str(lib)], check=True)
    reader = helpers / "OctopReader"
    subprocess.run(
        [
            "xcrun",
            "clang",
            "-O2",
            "-mmacosx-version-min=12.0",
            "-arch",
            "arm64",
            "-fobjc-arc",
            "-fblocks",
            "-I" + str(cache),
            "-L" + str(libs),
            "-Wl,-rpath,@executable_path/../Frameworks",
            "-lsherpa-onnx-c-api",
            "-framework",
            "Foundation",
            "-framework",
            "AVFoundation",
            str(Path(__file__).with_name("Reader.m")),
            "-o",
            str(reader),
        ],
        check=True,
    )
    subprocess.run(["codesign", "--force", "--sign", "-", str(reader)], check=True)
    subprocess.run([str(reader), "--inspect"], check=True)
    for sid in range(45, 53):
        subprocess.run([str(reader), "--inspect", "--voice", str(sid)], check=True)
    shutil.rmtree(folder / SHERPA)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.cache.resolve(), args.output.resolve())
