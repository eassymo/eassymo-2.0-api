"""
Create the 480px thumbnail (thumbs/<key>.jpg) for every photo in the bucket that doesn't have one.

Dry run (default) prints the count and the first 20 keys. `--apply` downloads, resizes and uploads.
  python -m scripts.backfill_thumbnails
  python -m scripts.backfill_thumbnails --apply
"""
import argparse
import sys
from typing import Iterable, List, Optional

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif")
THUMBS_PREFIX = "thumbs/"


def keys_needing_thumbs(all_keys: Iterable[str]) -> List[str]:
    """Image keys outside `thumbs/` whose thumbnail isn't in the listing yet."""
    keys = list(all_keys)
    existing = set(keys)
    from app.services.thumbnails import thumb_key
    return [
        key for key in keys
        if key.lower().endswith(IMAGE_EXTENSIONS)
        and not key.startswith(THUMBS_PREFIX)
        and thumb_key(key) not in existing
    ]


def list_keys(client, bucket: str) -> List[str]:
    keys: List[str] = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        keys.extend(item["Key"] for item in page.get("Contents", []))
    return keys


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create the thumbnails (default: dry run)")
    args = parser.parse_args(argv)

    import io
    import os
    from app.factories.AwsFactory import get_s3_client  # imported late so the helpers test without AWS config
    from app.services.thumbnails import make_thumbnail, thumb_key

    bucket = os.getenv("AWS_BUCKET_NAME")
    client = get_s3_client()
    pending = keys_needing_thumbs(list_keys(client, bucket))
    print(f"Photos without a thumbnail: {len(pending)}")
    for key in pending[:20]:
        print(f"  {key}")
    if not args.apply:
        print("Dry run: nothing written. Pass --apply to create them.")
        return 0

    created = skipped = 0
    for key in pending:
        try:
            data = client.get_object(Bucket=bucket, Key=key)["Body"].read()
            thumb = make_thumbnail(data)
            if thumb is None:
                skipped += 1
                print(f"  skipped (not decodable): {key}")
                continue
            client.upload_fileobj(io.BytesIO(thumb), bucket, thumb_key(key), ExtraArgs={"ContentType": "image/jpeg"})
            created += 1
        except Exception as error:
            skipped += 1
            print(f"  skipped ({error}): {key}")
    print(f"Created {created}, skipped {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
