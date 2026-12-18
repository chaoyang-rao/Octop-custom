"""Upload release artifacts to Aliyun OSS public mirror with resumable multipart upload."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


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
    bucket = oss2.Bucket(auth, f"https://{clean_endpoint}", bucket_name, connect_timeout=30)
    clean_prefix = prefix.strip("/")
    base = (
        public_base_url.rstrip("/")
        if public_base_url
        else f"https://{bucket_name}.{clean_endpoint}" + (f"/{clean_prefix}" if clean_prefix else "")
    )
    uploaded: list[str] = []
    files = sorted(path for path in directory.iterdir() if path.is_file())
    if not files:
        raise SystemExit(f"No release files found in {directory}")
    for path in files:
        key = f"{clean_prefix}/{tag}/{path.name}" if clean_prefix else f"{tag}/{path.name}"
        size = path.stat().st_size
        print(f"Uploading {path.name} ({size / (1024 * 1024):.1f} MB) -> oss://{bucket_name}/{key}")
        oss2.resumable_upload(
            bucket,
            key,
            str(path),
            multipart_threshold=16 * 1024 * 1024,
            part_size=8 * 1024 * 1024,
            num_threads=4,
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )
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
