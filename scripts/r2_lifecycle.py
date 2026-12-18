"""Apply the R2 lifecycle rules once (CLAUDE.md §4.5).

    uv run python scripts/r2_lifecycle.py          # show what would be applied
    uv run python scripts/r2_lifecycle.py --apply  # apply it

Only the tmp/ expiry is applied. The "raw/ -> Infrequent Access after 30 days"
rule is deliberately skipped: R2's free tier covers Standard storage only (see
docs/DECISIONS.md, 2026-12-18). Needs an R2 token allowed to change bucket
settings; the bucket-scoped object read/write token used by agents may not be.
"""

from __future__ import annotations

import json
import os
import sys

RULES = {
    "Rules": [
        {
            "ID": "expire-tmp-after-7-days",
            "Status": "Enabled",
            "Filter": {"Prefix": "tmp/"},
            "Expiration": {"Days": 7},
        },
        {
            "ID": "abort-stale-multipart-uploads",
            "Status": "Enabled",
            "Filter": {"Prefix": ""},
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7},
        },
    ]
}


def main() -> int:
    print(json.dumps(RULES, indent=2))
    if "--apply" not in sys.argv:
        print("\n(dry run: pass --apply to apply)")
        return 0
    import boto3

    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["R2_ENDPOINT"],
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )
    s3.put_bucket_lifecycle_configuration(
        Bucket=os.environ["R2_BUCKET"], LifecycleConfiguration=RULES
    )
    print("applied to", os.environ["R2_BUCKET"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
