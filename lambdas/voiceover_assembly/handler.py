"""
VoiceoverAssemblyLambda

Steps:
  1. ElevenLabs TTS → /tmp/voiceover.mp3
  2. Groq Whisper word-level timestamps
  3. Duration check (abort + DynamoDB flag if > 57 s)
  4. ASS subtitle file with per-word pop-in animation
  5. Random template video from S3
  6. FFmpeg assembly (loop template, burn subs, intro overlay)
  7. Upload MP4 + metadata JSON to S3 outputs bucket
"""

import json
import os
import random
import re
import subprocess
import time
from functools import lru_cache
from pathlib import Path

import boto3
import requests

ssm_client = boto3.client("ssm")
s3 = boto3.client("s3")
dynamodb = boto3.resource("dynamodb")

TEMPLATES_BUCKET = os.environ["TEMPLATES_BUCKET"]
OUTPUTS_BUCKET = os.environ["OUTPUTS_BUCKET"]
DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE"]
SSM_ELEVENLABS_KEY = os.environ["SSM_ELEVENLABS_KEY"]
SSM_GROQ_KEY = os.environ["SSM_GROQ_KEY"]

table = dynamodb.Table(DYNAMODB_TABLE)

ELEVENLABS_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID", "IKne3meq5aSn9XLyUdCD")  # Charlie
ELEVENLABS_MODEL = os.environ.get("ELEVENLABS_MODEL", "eleven_flash_v2_5")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "whisper-large-v3-turbo")
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "/opt/bin/ffmpeg")

MAX_AUDIO_DURATION = 57.0   # seconds — hard limit
INTRO_DURATION = 3.0        # seconds for bestmaye logo overlay
CHUNK_SIZE = 4              # words per subtitle group

# 1080×1920 vertical (YouTube Shorts)
VIDEO_W = 1080
VIDEO_H = 1920


class AudioTooLongError(Exception):
    pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def handler(event, context):
    post_id = event["post_id"]
    cleaned_text = event["cleaned_text"]
    original_title = event.get("original_title", "")
    yt_title = event["yt_title"]
    description = event["description"]
    tags = event["tags"]

    audio_path = Path("/tmp/voiceover.mp3")
    subs_path = Path("/tmp/subtitles.ass")
    template_path = Path("/tmp/template.mp4")
    output_path = Path("/tmp/output.mp4")

    try:
        # Step 1 — TTS
        print(f"voiceover_assembly: generating TTS for post_id={post_id}")
        generate_tts(cleaned_text, audio_path)

        # Step 2 — Transcription with word timestamps
        words, duration = transcribe(audio_path)
        print(f"voiceover_assembly: transcribed {len(words)} words, duration={duration:.2f}s")

        # Step 3 — Duration gate
        if duration > MAX_AUDIO_DURATION:
            _mark_dynamodb(post_id, "too_long")
            raise AudioTooLongError(
                f"Audio duration {duration:.1f}s exceeds limit of {MAX_AUDIO_DURATION}s"
            )

        # Step 4 — ASS subtitles
        generate_ass(words, duration, subs_path)

        # Step 5 — Template video
        print("voiceover_assembly: downloading template")
        download_template(template_path)

        # Step 6 — FFmpeg
        print("voiceover_assembly: running FFmpeg")
        assemble_video(
            template_path=template_path,
            audio_path=audio_path,
            subs_path=subs_path,
            output_path=output_path,
            duration=duration,
            brand_text="bestmaye",
            title_text=yt_title,
        )

        # Step 7 — Upload to S3
        s3_video_key = f"outputs/{post_id}/video.mp4"
        s3_meta_key = f"outputs/{post_id}/metadata.json"

        try:
            print(f"voiceover_assembly: uploading video to s3://{OUTPUTS_BUCKET}/{s3_video_key}")
            s3.upload_file(str(output_path), OUTPUTS_BUCKET, s3_video_key)

            metadata = {
                "post_id": post_id,
                "yt_title": yt_title,
                "description": description,
                "tags": tags,
                "duration": duration,
                "created_at": int(time.time()),
            }
            s3.put_object(
                Bucket=OUTPUTS_BUCKET,
                Key=s3_meta_key,
                Body=json.dumps(metadata),
                ContentType="application/json",
            )
        except Exception as exc:
            _mark_dynamodb(post_id, "error")
            raise RuntimeError(f"S3 upload failed for post_id={post_id}: {exc}") from exc

        print(f"voiceover_assembly: done for post_id={post_id}")
        return {
            "post_id": post_id,
            "s3_video_key": s3_video_key,
            "s3_metadata_key": s3_meta_key,
            "yt_title": yt_title,
            "description": description,
            "tags": tags,
        }

    finally:
        for path in (audio_path, subs_path, template_path, output_path):
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# TTS — ElevenLabs Flash
# ---------------------------------------------------------------------------

def generate_tts(text: str, out: Path) -> None:
    api_key = get_ssm_parameter(SSM_ELEVENLABS_KEY)
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
    payload = {
        "text": text,
        "model_id": ELEVENLABS_MODEL,
        "voice_settings": {
            "stability": 0.45,
            "similarity_boost": 0.75,
            "style": 0.0,
            "use_speaker_boost": True,
        },
    }
    resp = requests.post(
        url,
        headers={"xi-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=120,
    )
    resp.raise_for_status()
    out.write_bytes(resp.content)


# ---------------------------------------------------------------------------
# Transcription — Groq Whisper
# ---------------------------------------------------------------------------

def transcribe(audio_path: Path) -> tuple[list[dict], float]:
    api_key = get_ssm_parameter(SSM_GROQ_KEY)
    with audio_path.open("rb") as fh:
        resp = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": ("voiceover.mp3", fh, "audio/mpeg")},
            data={
                "model": GROQ_MODEL,
                "response_format": "verbose_json",
                "timestamp_granularities[]": "word",
                "language": "en",
            },
            timeout=120,
        )
    resp.raise_for_status()
    data = resp.json()

    words = data.get("words", [])
    duration = float(data.get("duration", 0.0))

    # Normalise word entries
    clean_words = []
    for w in words:
        text = w.get("word", "").strip()
        if text:
            clean_words.append({
                "word": text,
                "start": float(w.get("start", 0.0)),
                "end": float(w.get("end", 0.0)),
            })

    return clean_words, duration


# ---------------------------------------------------------------------------
# ASS subtitle generation
# ---------------------------------------------------------------------------

ASS_HEADER = """\
[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 1
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,82,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,1,0,1,5,2,2,60,60,160,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
""".format(w=VIDEO_W, h=VIDEO_H)


def _fmt_time(secs: float) -> str:
    """Seconds → ASS timestamp  H:MM:SS.cc"""
    total_cs = int(round(secs * 100))
    h = total_cs // 360000
    total_cs %= 360000
    m = total_cs // 6000
    total_cs %= 6000
    s = total_cs // 100
    cs = total_cs % 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def generate_ass(words: list[dict], total_duration: float, out: Path) -> None:
    if not words:
        out.write_text(ASS_HEADER, encoding="utf-8")
        return

    events: list[str] = []

    # Group words into chunks of CHUNK_SIZE
    chunks: list[list[dict]] = []
    for i in range(0, len(words), CHUNK_SIZE):
        chunks.append(words[i : i + CHUNK_SIZE])

    for ci, chunk in enumerate(chunks):
        # End of this chunk = start of next chunk, or total duration
        chunk_end = (
            chunks[ci + 1][0]["start"] if ci + 1 < len(chunks) else total_duration
        )

        for wi, word_info in enumerate(chunk):
            event_start = word_info["start"]
            # Event ends when next word starts (within chunk) or at chunk end
            if wi + 1 < len(chunk):
                event_end = chunk[wi + 1]["start"]
            else:
                event_end = chunk_end

            # Clamp and guard zero-length events
            event_end = max(event_end, event_start + 0.05)

            # Build inline-styled text:
            # previous words in chunk → dimmed (\alpha&H80&)
            # current word            → pop-in animation
            parts: list[str] = []

            if wi > 0:
                prev = " ".join(c["word"] for c in chunk[:wi])
                parts.append(r"{\alpha&H80&}" + prev + " ")

            # Current word: start invisible+small → animate to full size+alpha
            parts.append(
                r"{\alpha&HFF&\fscx80\fscy80\t(0,140,\alpha&H00&\fscx100\fscy100)}"
                + word_info["word"]
            )

            text = r"{\an2}" + "".join(parts)
            events.append(
                f"Dialogue: 0,{_fmt_time(event_start)},{_fmt_time(event_end)},"
                f"Default,,0,0,0,,{text}"
            )

    out.write_text(ASS_HEADER + "\n".join(events) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Template video selection
# ---------------------------------------------------------------------------

def download_template(dest: Path) -> None:
    paginator = s3.get_paginator("list_objects_v2")
    keys = []
    for page in paginator.paginate(Bucket=TEMPLATES_BUCKET):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.lower().endswith((".mp4", ".mov")):
                keys.append(key)

    if not keys:
        raise RuntimeError("No template videos found in templates bucket")

    chosen = random.choice(keys)
    s3.download_file(TEMPLATES_BUCKET, chosen, str(dest))


# ---------------------------------------------------------------------------
# FFmpeg assembly
# ---------------------------------------------------------------------------

def _esc_drawtext(text: str) -> str:
    """Escape characters that break FFmpeg drawtext filter value."""
    text = text.replace("\\", "\\\\")
    text = text.replace("'", "\\'")
    text = text.replace(":", "\\:")
    text = text.replace(",", "\\,")
    return text


def assemble_video(
    template_path: Path,
    audio_path: Path,
    subs_path: Path,
    output_path: Path,
    duration: float,
    brand_text: str,
    title_text: str,
) -> None:
    # Fade maths for intro overlay: fade in 0.4 s, hold, fade out 0.4 s before INTRO_DURATION
    fade_dur = 0.4
    hold_end = INTRO_DURATION - fade_dur

    brand = _esc_drawtext(brand_text)
    title = _esc_drawtext(title_text[:60])  # cap to avoid overflow

    # Build the video filter graph
    # 1. Scale template to 1080×1920, preserving aspect with padding
    # 2. Burn ASS subtitles
    # 3. Overlay brand + title text for first INTRO_DURATION seconds
    alpha_expr = (
        f"if(lt(t\\,{fade_dur})\\,t/{fade_dur}\\,"
        f"if(gt(t\\,{hold_end})\\,({INTRO_DURATION}-t)/{fade_dur}\\,1))"
    )
    brand_filter = (
        f"drawtext=text='{brand}':"
        f"fontsize=110:fontcolor=white:"
        f"x=(w-text_w)/2:y=(h*0.38)-text_h/2:"
        f"box=1:boxcolor=black@0.35:boxborderw=12:"
        f"alpha='{alpha_expr}':"
        f"enable='lt(t\\,{INTRO_DURATION})'"
    )
    title_filter = (
        f"drawtext=text='{title}':"
        f"fontsize=54:fontcolor=white:"
        f"x=(w-text_w)/2:y=(h*0.38)+70:"
        f"box=1:boxcolor=black@0.3:boxborderw=8:"
        f"alpha='{alpha_expr}':"
        f"enable='lt(t\\,{INTRO_DURATION})'"
    )

    vf = (
        f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=decrease,"
        f"pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:(oh-ih)/2,"
        f"subtitles={subs_path},"
        f"{brand_filter},"
        f"{title_filter}"
    )

    cmd = [
        FFMPEG_BIN, "-y",
        "-stream_loop", "-1",
        "-i", str(template_path),
        "-i", str(audio_path),
        "-t", str(duration),
        "-vf", vf,
        "-c:v", "libx264", "-crf", "26", "-preset", "fast",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-map", "0:v:0",
        "-map", "1:a:0",
        str(output_path),
    ]

    result = subprocess.run(cmd, capture_output=True, text=True, timeout=480)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg failed (rc={result.returncode}):\n{result.stderr[-3000:]}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mark_dynamodb(post_id: str, status: str) -> None:
    table.update_item(
        Key={"post_id": post_id},
        UpdateExpression="SET #s = :s, updated_at = :t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": status, ":t": int(time.time())},
    )


@lru_cache(maxsize=None)
def get_ssm_parameter(name: str) -> str:
    resp = ssm_client.get_parameter(Name=name, WithDecryption=True)
    return resp["Parameter"]["Value"]
