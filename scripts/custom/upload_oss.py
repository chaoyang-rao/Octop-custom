"""Upload release artifacts to Aliyun OSS public mirror with resumable multipart upload."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


def _upload_priority(path: Path) -> tuple[int, str]:
    name = path.name
    if name == "SHA256SUMS.txt":
        return (0, name)
    if name.startswith(("OctopCustom-update-", "Dora-update-")):
        return (1, name)
    if name.startswith(("OctopCustom-desktop-", "Dora-macos-", "Dora-Windows-")):
        return (2, name)
    return (3, name)


def upload_directory(
    directory: Path,
    *,
    tag: str,
    prefix: str,
    bucket_name: str,
    endpoint: str,
    access_key_id: str,
    access_key_secret: str,
    public_base_url: str | None = None,
) -> list[str]:
    import oss2

    clean_endpoint = endpoint.removeprefix("https://").removeprefix("http://").rstrip("/")
    auth = oss2.Auth(access_key_id, access_key_secret)
    bucket = oss2.Bucket(auth, f"https://{clean_endpoint}", bucket_name, connect_timeout=120)
    clean_prefix = prefix.strip("/")
    base = (
        public_base_url.rstrip("/")
        if public_base_url
        else f"https://{bucket_name}.{clean_endpoint}" + (f"/{clean_prefix}" if clean_prefix else "")
    )
    uploaded: list[str] = []
    files = sorted((path for path in directory.iterdir() if path.is_file()), key=_upload_priority)
    if not files:
        raise SystemExit(f"No release files found in {directory}")
    store_root = Path(tempfile.mkdtemp(prefix="oss-resumable-"))
    store = oss2.ResumableStore(root=str(store_root))
    for path in files:
        key = f"{clean_prefix}/{tag}/{path.name}" if clean_prefix else f"{tag}/{path.name}"
        size = path.stat().st_size
        try:
            existing = bucket.head_object(key)
            if int(existing.content_length) == size:
                print(
                    f"Skipping {path.name} ({size / (1024 * 1024):.1f} MB): already present on OSS",
                    flush=True,
                )
                uploaded.append(f"{base}/{tag}/{path.name}")
                continue
        except oss2.exceptions.NoSuchKey:
            pass
        except oss2.exceptions.OssError as exc:
            if getattr(exc, "status", None) != 404:
                print(f"head_object check warning for {key}: {exc}", flush=True)

        print(
            f"Uploading {path.name} ({size / (1024 * 1024):.1f} MB) -> oss://{bucket_name}/{key}",
            flush=True,
        )
        last_error: Exception | None = None
        for attempt in range(1, 5):
            try:
                oss2.resumable_upload(
                    bucket,
                    key,
                    str(path),
                    store=store,
                    multipart_threshold=8 * 1024 * 1024,
                    part_size=4 * 1024 * 1024,
                    num_threads=2,
                    headers={"Cache-Control": "public, max-age=31536000, immutable"},
                )
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                print(
                    f"Upload attempt {attempt}/4 failed for {path.name}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                if attempt < 4:
                    time.sleep(min(30, attempt * 5))
        if last_error is not None:
            raise last_error
        head = bucket.head_object(key)
        if int(head.content_length) != size:
            raise SystemExit(
                f"Uploaded size mismatch for {key}: expected {size}, got {head.content_length}"
            )
        uploaded.append(f"{base}/{tag}/{path.name}")
    return uploaded


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, required=True, help="Directory of release artifacts.")
    parser.add_argument("--tag", required=True, help="Release tag name.")
    parser.add_argument("--prefix", default="octop-custom", help="OSS object key prefix.")
    args = parser.parse_args()
    urls = upload_directory(
        args.dir,
        tag=args.tag,
        prefix=args.prefix,
        bucket_name=_require_env("ALIYUN_OSS_BUCKET"),
        endpoint=_require_env("ALIYUN_OSS_ENDPOINT"),
        access_key_id=_require_env("ALIYUN_OSS_ACCESS_KEY_ID"),
        access_key_secret=_require_env("ALIYUN_OSS_ACCESS_KEY_SECRET"),
        public_base_url=os.environ.get("ALIYUN_OSS_PUBLIC_BASE_URL", "").strip() or None,
    )
    print("\nOSS download URLs:")
    for url in urls:
        print(" ", url)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write(f"\n### Aliyun OSS Domestic Download Mirrors (`{args.tag}`)\n")
            for url in urls:
                fh.write(f"- {url}\n")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
