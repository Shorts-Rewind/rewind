import json
import os
import re
from functools import lru_cache

import boto3
import google.generativeai as genai

ssm = boto3.client("ssm")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")

_gemini_model = None


def _get_model():
    global _gemini_model
    if _gemini_model is None:
        api_key = get_ssm_parameter(os.environ["SSM_GEMINI_KEY"])
        genai.configure(api_key=api_key)
        _gemini_model = genai.GenerativeModel(
            model_name=GEMINI_MODEL,
            generation_config={"response_mime_type": "application/json"},
        )
    return _gemini_model
TARGET_WORDS = 120  # ~48 seconds at 150 wpm; hard limit in voiceover lambda is 57s

AITA_ACRONYMS = {
    "AITA": "Am I The Asshole",
    "NTA": "Not The Asshole",
    "YTA": "You're The Asshole",
    "ESH": "Everyone Sucks Here",
    "NAH": "No Assholes Here",
    "INFO": "I need more information",
    "OOP": "original poster",
    "OP": "original poster",
    "SO": "significant other",
    "BF": "boyfriend",
    "GF": "girlfriend",
    "MIL": "mother-in-law",
    "FIL": "father-in-law",
    "SIL": "sister-in-law",
    "BIL": "brother-in-law",
    "DIL": "daughter-in-law",
    "DH": "dear husband",
    "DW": "dear wife",
    "DS": "dear son",
    "DD": "dear daughter",
    "LO": "little one",
    "NC": "no contact",
    "LC": "low contact",
    "JNMIL": "just-no mother-in-law",
    "TBH": "to be honest",
    "IMHO": "in my honest opinion",
    "IMO": "in my opinion",
    "AFAIK": "as far as I know",
    "TLDR": "too long, didn't read",
    "ETA": "edited to add",
    "IRL": "in real life",
    "FWIW": "for what it's worth",
}

PROMPT_TEMPLATE = """You are editing a Reddit AITA post for a YouTube Shorts voiceover.

Transform the following post according to these rules EXACTLY:
1. Expand every Reddit/internet acronym using this mapping: {acronym_list}
   Also expand any other common internet slang you recognise.
2. Replace ALL profanity with clean alternatives that preserve the emotion
   (e.g. "fucking" → "absolutely", "shit" → "stuff", "bitch" → "jerk").
   Exception: keep "asshole" since that is the show's name.
3. Edit the combined title + body down to approximately {target_words} words or fewer.
   Preserve the core story arc and the moral dilemma — cut filler sentences.
   Start with the title rewritten as an opening sentence (e.g. "So, am I the asshole for...").
4. Generate YouTube metadata:
   - title: punchy, honest, under 80 characters, no emojis, no ALL-CAPS
   - description: 2-3 sentences summarising the video
   - tags: array of 12-15 strings (no # prefix)

Return ONLY valid JSON — no markdown, no code fences — in this exact shape:
{{
  "cleaned_text": "...",
  "yt_title": "...",
  "description": "...",
  "tags": ["tag1", "tag2"]
}}

Post title: {title}

Post body:
{body}"""


def handler(event, context):
    post_id = event["post_id"]
    title = event["title"]
    body = event["body"]

    model = _get_model()

    acronym_list = "; ".join(f"{k} → {v}" for k, v in AITA_ACRONYMS.items())
    prompt = PROMPT_TEMPLATE.format(
        acronym_list=acronym_list,
        target_words=TARGET_WORDS,
        title=title,
        body=body,
    )

    print(f"text_processing: calling Gemini for post_id={post_id}")
    response = model.generate_content(prompt)

    try:
        result = json.loads(response.text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Gemini returned invalid JSON: {exc}\nRaw response: {response.text[:500]}"
        ) from exc

    _validate(result)
    print(f"text_processing: Gemini response validated for post_id={post_id}")

    return {
        "post_id": post_id,
        "original_title": title,
        "cleaned_text": result["cleaned_text"],
        "yt_title": result["yt_title"],
        "description": result["description"],
        "tags": result["tags"],
    }


def _validate(result: dict) -> None:
    required = {"cleaned_text", "yt_title", "description", "tags"}
    missing = required - result.keys()
    if missing:
        raise ValueError(f"Gemini response missing fields: {missing}")
    for field in ("cleaned_text", "yt_title", "description"):
        if not isinstance(result[field], str) or not result[field].strip():
            raise ValueError(f"Gemini response field '{field}' must be a non-empty string")
    if not isinstance(result["tags"], list) or not result["tags"]:
        raise ValueError("tags must be a non-empty list")


@lru_cache(maxsize=None)
def get_ssm_parameter(name: str) -> str:
    resp = ssm.get_parameter(Name=name, WithDecryption=True)
    return resp["Parameter"]["Value"]
