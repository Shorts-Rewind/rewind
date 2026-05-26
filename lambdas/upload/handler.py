"""
UploadLambda

1. Download video + metadata from S3
2. Authenticate YouTube Data API v3 with stored OAuth2 credentials
3. Upload as YouTube Short
4. Delete the S3 video object
5. Mark DynamoDB record as 'uploaded'
"""

import json
import os
import time
from functools import lru_cache
from pathlib import Path

import boto3
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

ssm_client = boto3.client("ssm")
s3 = boto3.client("s3")
dynamodb = boto3.resource("dynamodb")

OUTPUTS_BUCKET = os.environ["OUTPUTS_BUCKET"]
DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE"]
SSM_YT_CLIENT_ID = os.environ["SSM_YT_CLIENT_ID"]
SSM_YT_CLIENT_SECRET = os.environ["SSM_YT_CLIENT_SECRET"]
SSM_YT_REFRESH_TOKEN = os.environ["SSM_YT_REFRESH_TOKEN"]

YOUTUBE_CATEGORY_ENTERTAINMENT = "24"
SHORTS_TAG = "Shorts"

table = dynamodb.Table(DYNAMODB_TABLE)


def handler(event, context):
    post_id = event["post_id"]
    s3_video_key = event["s3_video_key"]
    s3_meta_key = event["s3_metadata_key"]
    yt_title = event["yt_title"]
    description = event["description"]
    tags = event["tags"]

    video_path = Path("/tmp/video.mp4")

    # Download video
    print(f"upload: downloading s3://{OUTPUTS_BUCKET}/{s3_video_key}")
    s3.download_file(OUTPUTS_BUCKET, s3_video_key, str(video_path))

    # Build YouTube client
    youtube = _build_youtube_client()

    # Deduplicate tags; trim to 500 total characters (YouTube limit)
    deduped = list(dict.fromkeys([SHORTS_TAG, "AITA", "Reddit"] + tags))
    all_tags: list[str] = []
    char_count = 0
    for tag in deduped:
        if char_count + len(tag) > 500:
            break
        all_tags.append(tag)
        char_count += len(tag)

    shorts_description = f"{description}\n\n#{SHORTS_TAG}"

    body = {
        "snippet": {
            "title": yt_title[:100],  # YouTube title limit
            "description": shorts_description[:5000],
            "tags": all_tags,
            "categoryId": YOUTUBE_CATEGORY_ENTERTAINMENT,
            "defaultLanguage": "en",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
            "madeForKids": False,
        },
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=5 * 1024 * 1024,  # 5 MB chunks
        resumable=True,
    )

    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    print(f"upload: uploading to YouTube for post_id={post_id}")
    response = None
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            while response is None:
                _, response = request.next_chunk()
        except HttpError as exc:
            if attempt == max_retries:
                raise
            wait = 2 ** attempt
            print(f"upload: YouTube chunk error (attempt {attempt}/{max_retries}), retrying in {wait}s: {exc}")
            time.sleep(wait)
            response = None

    youtube_id = response["id"]
    print(f"upload: YouTube upload complete, youtube_id={youtube_id}")

    # Mark DynamoDB before deleting S3 — a leftover S3 file is harmless (lifecycle expires it);
    # a stuck 'processing' record would block future runs for this post.
    _mark_uploaded(post_id, youtube_id)

    # Cleanup S3 video (metadata kept for audit trail until lifecycle expiry)
    s3.delete_object(Bucket=OUTPUTS_BUCKET, Key=s3_video_key)

    return {
        "post_id": post_id,
        "youtube_id": youtube_id,
        "youtube_url": f"https://www.youtube.com/shorts/{youtube_id}",
        "status": "uploaded",
    }


def _build_youtube_client():
    client_id = get_ssm_parameter(SSM_YT_CLIENT_ID)
    client_secret = get_ssm_parameter(SSM_YT_CLIENT_SECRET)
    refresh_token = get_ssm_parameter(SSM_YT_REFRESH_TOKEN)

    credentials = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )

    return build("youtube", "v3", credentials=credentials, cache_discovery=False)


def _mark_uploaded(post_id: str, youtube_id: str) -> None:
    table.update_item(
        Key={"post_id": post_id},
        UpdateExpression="SET #s = :s, youtube_id = :yt, uploaded_at = :t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":s": "uploaded",
            ":yt": youtube_id,
            ":t": int(time.time()),
        },
    )


@lru_cache(maxsize=None)
def get_ssm_parameter(name: str) -> str:
    resp = ssm_client.get_parameter(Name=name, WithDecryption=True)
    return resp["Parameter"]["Value"]
