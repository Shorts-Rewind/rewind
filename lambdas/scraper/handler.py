import hashlib
import json
import os
import time

import boto3
import requests
from botocore.exceptions import ClientError
from bs4 import BeautifulSoup

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(os.environ["DYNAMODB_TABLE"])

REDDIT_HOT_URL = "https://old.reddit.com/r/AITA/hot/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; RewindBot/1.0; +https://github.com/shorts-rewind/rewind)",
    "Accept-Language": "en-US,en;q=0.9",
}
TTL_SECONDS = 30 * 24 * 3600  # 30 days
MAX_CANDIDATES = 15  # listings to check
MIN_BODY_CHARS = 200
MIN_SCORE = 500


def handler(event, context):
    candidates = scrape_listing()
    print(f"scraper: {len(candidates)} candidate(s) found")
    for post in candidates:
        post_id = hashlib.sha256(post["url"].encode()).hexdigest()[:20]
        if try_claim(post_id, post):
            post["post_id"] = post_id
            print(f"scraper: claimed post_id={post_id} score={post['score']} url={post['url']}")
            return {"posts": [post]}
        print(f"scraper: skipped post_id={post_id} (already claimed)")

    print("scraper: no unclaimed post found this run")
    return {"posts": []}


# ---------------------------------------------------------------------------
# Scraping
# ---------------------------------------------------------------------------

def scrape_listing() -> list[dict]:
    """Return candidate posts from the hot listing, best score first."""
    resp = requests.get(REDDIT_HOT_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    posts = []

    for thing in soup.select("div.thing.link"):
        classes = thing.get("class", [])
        if "stickied" in classes or "promoted" in classes:
            continue
        if thing.get("data-nsfw") == "true":
            continue

        title_tag = thing.select_one("a.title")
        if not title_tag:
            continue

        title = title_tag.get_text(strip=True)
        permalink = thing.get("data-permalink", "")
        if not permalink:
            continue

        score_tag = thing.select_one("div.score.unvoted")
        score = 0
        if score_tag and score_tag.get("title"):
            try:
                score = int(score_tag["title"])
            except ValueError:
                pass

        if score < MIN_SCORE:
            continue

        posts.append({"title": title, "url": f"https://old.reddit.com{permalink}", "score": score})

    posts.sort(key=lambda p: p["score"], reverse=True)

    result = []
    for post in posts[:MAX_CANDIDATES]:
        body = fetch_body(post["url"])
        if body and len(body) >= MIN_BODY_CHARS:
            post["body"] = body
            result.append(post)
        if len(result) >= 5:
            break

    return result


def fetch_body(url: str) -> str | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        container = soup.select_one("div.usertext-body div.md")
        if not container:
            return None
        paragraphs = container.find_all("p")
        text = "\n\n".join(p.get_text(strip=True) for p in paragraphs if p.get_text(strip=True))
        return text or None
    except Exception as exc:
        print(f"fetch_body error for {url}: {exc}")
        return None


# ---------------------------------------------------------------------------
# DynamoDB deduplication
# ---------------------------------------------------------------------------

def try_claim(post_id: str, post: dict) -> bool:
    """Atomically insert the post as 'processing'. Returns False if already exists."""
    try:
        table.put_item(
            Item={
                "post_id": post_id,
                "original_url": post["url"],
                "post_title": post["title"],
                "post_score": post["score"],
                "status": "processing",
                "ttl": int(time.time()) + TTL_SECONDS,
                "created_at": int(time.time()),
            },
            ConditionExpression="attribute_not_exists(post_id)",
        )
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
