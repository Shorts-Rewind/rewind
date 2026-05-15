#!/usr/bin/env python3
"""
Bulk-upload vertical (9:16) template videos to the S3 One-Zone IA bucket.

Usage:
  python scripts/upload_templates.py --bucket rewind-templates-<account> /path/to/templates/

Options:
  --bucket   S3 bucket name (required)
  --prefix   S3 key prefix inside the bucket  [default: templates/]
  --region   AWS region                       [default: us-east-1]
  --dry-run  Print what would be uploaded without actually uploading

The script uploads each video with StorageClass=ONEZONE_IA and skips files
that are already present in S3 with the same size.
"""

import argparse
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

VALID_EXTENSIONS = {".mp4", ".mov", ".mkv"}
STORAGE_CLASS = "ONEZONE_IA"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upload template videos to S3 One-Zone IA"
    )
    parser.add_argument("directory", type=Path, help="Local directory containing video files")
    parser.add_argument("--bucket", required=True, help="S3 bucket name")
    parser.add_argument("--prefix", default="templates/", help="S3 key prefix (default: templates/)")
    parser.add_argument("--region", default="us-east-1", help="AWS region")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without uploading")
    return parser.parse_args()


def get_existing_objects(s3: "boto3.client", bucket: str, prefix: str) -> dict[str, int]:
    """Return {key: size} for all objects under prefix."""
    existing: dict[str, int] = {}
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            existing[obj["Key"]] = obj["Size"]
    return existing


def upload_file(
    s3: "boto3.client",
    local_path: Path,
    bucket: str,
    key: str,
    dry_run: bool,
) -> None:
    local_size = local_path.stat().st_size
    size_mb = local_size / 1_048_576

    if dry_run:
        print(f"  [dry-run] would upload {local_path.name} → s3://{bucket}/{key} ({size_mb:.1f} MB)")
        return

    print(f"  uploading {local_path.name} ({size_mb:.1f} MB) → s3://{bucket}/{key} ...", end=" ", flush=True)

    s3.upload_file(
        str(local_path),
        bucket,
        key,
        ExtraArgs={
            "StorageClass": STORAGE_CLASS,
            "ContentType": "video/mp4",
        },
        Config=boto3.s3.transfer.TransferConfig(multipart_threshold=8 * 1024 * 1024),
    )
    print("done")


def main() -> None:
    args = parse_args()

    directory: Path = args.directory.expanduser().resolve()
    if not directory.is_dir():
        print(f"ERROR: {directory} is not a directory", file=sys.stderr)
        sys.exit(1)

    prefix = args.prefix if args.prefix.endswith("/") else args.prefix + "/"

    s3 = boto3.client("s3", region_name=args.region)

    # Discover local files
    local_files = [
        f for f in sorted(directory.iterdir())
        if f.is_file() and f.suffix.lower() in VALID_EXTENSIONS
    ]

    if not local_files:
        print(f"No video files found in {directory}")
        sys.exit(0)

    print(f"Found {len(local_files)} video file(s) in {directory}")
    print(f"Target: s3://{args.bucket}/{prefix}  (StorageClass={STORAGE_CLASS})")
    print()

    # Check what's already in S3
    existing = get_existing_objects(s3, args.bucket, prefix)

    uploaded = 0
    skipped = 0

    for local_path in local_files:
        key = prefix + local_path.name
        local_size = local_path.stat().st_size

        if key in existing and existing[key] == local_size:
            print(f"  skipping {local_path.name} (already in S3, same size)")
            skipped += 1
            continue

        try:
            upload_file(s3, local_path, args.bucket, key, args.dry_run)
            uploaded += 1
        except ClientError as exc:
            print(f"\nERROR uploading {local_path.name}: {exc}", file=sys.stderr)

    print()
    action = "would upload" if args.dry_run else "uploaded"
    print(f"Summary: {action} {uploaded} file(s), skipped {skipped} (already present)")


if __name__ == "__main__":
    main()
