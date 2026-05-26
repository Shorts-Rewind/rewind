# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project does

Rewind is a fully serverless AWS pipeline that runs daily: it scrapes the top unprocessed post from `old.reddit.com/r/AITA`, cleans the text with Gemini, generates a voiceover with ElevenLabs, burns in animated subtitles via FFmpeg, and uploads the result as a YouTube Short.

## AWS resources (already provisioned)

| Resource | Name |
|---|---|
| S3 templates bucket | `projectjames-templates` |
| S3 outputs bucket | `projectjames-outputs` (1-day lifecycle) |
| DynamoDB table | `rewind-posts` |
| Lambda functions | `rewind-scraper`, `rewind-text-processing`, `rewind-voiceover-assembly`, `rewind-upload` |
| SSM parameters | `/rewind/elevenlabs/api_key`, `/rewind/groq/api_key`, `/rewind/gemini/api_key`, `/rewind/youtube/client_id`, `/rewind/youtube/client_secret`, `/rewind/youtube/refresh_token` |
| Step Functions | `rewind-pipeline` (Standard Workflow, 30-min timeout) |
| EventBridge rule | `rewind-daily-trigger` (14:00 UTC daily) |
| AWS account | `387642999813`, region `us-east-1` |

SSM parameters were created with `SecureString` type using `alias/aws/ssm` KMS key. All currently hold `PLACEHOLDER` — replace with real values before running the pipeline.

## Deploying Lambda code changes

The Lambda functions were deployed manually (not via CDK) due to permission constraints. To push updated code:

```bash
# Package a single Lambda (boto3/botocore excluded — Lambda runtime provides them)
cd lambdas/<name>
pip install -r requirements.txt -t ./package
cp handler.py ./package/
cd package && zip -r ../<name>.zip . && cd ..
rm -rf package

# Deploy
aws lambda update-function-code \
  --function-name rewind-<name> \
  --zip-file fileb://<name>.zip
```

Keep zips under 50 MB for direct upload. The `text_processing` zip (~34 MB with `google-generativeai`) and `upload` zip (~16 MB) are the largest. If a zip exceeds 50 MB, upload via S3 first.

The `claudecode` IAM user has `lambda:UpdateFunctionCode`, `lambda:CreateFunction`, `lambda:GetFunction`, `lambda:PublishLayerVersion`, and related Lambda permissions, plus `iam:PassRole` on `rewind-*` roles. It does **not** have permissions to modify IAM roles, S3, DynamoDB, SSM, or Step Functions.

## CDK (infrastructure changes only)

The CDK stack in `cdk/lib/rewind-stack.ts` defines all infrastructure. It is **not** the current source of truth for the Lambda functions (those were deployed manually), but should be kept in sync for future full deployments.

```bash
cd cdk && npm install
bash ../layers/ffmpeg/build.sh  # required before first cdk deploy
npx cdk deploy
# Override schedule:
npx cdk deploy --context scheduleCron="cron(0 18 * * ? *)"
```

CDK bundles Python deps via Docker at synth time (`pyCode()` helper in `rewind-stack.ts`).

## Pipeline data flow

Each Step Functions execution processes at most 1 post:

```
Scraper → { posts: [post] } or { posts: [] }
  ↓ Map state (0 or 1 iterations)
TextProcessing → { post_id, cleaned_text, yt_title, description, tags }
  ↓
VoiceoverAssembly → { post_id, s3_video_key, s3_metadata_key, yt_title, ... }
  ↓ (raises AudioTooLongError if > 57 s — caught by SFN, DynamoDB already flagged)
Upload → { post_id, youtube_id, status: "uploaded" }
```

All Lambda tasks use `outputPath: "$.Payload"` to unwrap the SFN response envelope, so each Lambda receives the previous Lambda's return value directly.

## Key implementation details

**Scraper** (`lambdas/scraper/handler.py`): Scrapes `old.reddit.com/r/AITA` (not the API — HTML only). Uses `attribute_not_exists(post_id)` conditional write to atomically claim a post; returns early on first successful claim. Posts are hashed by URL (SHA-256, first 20 chars) as the DynamoDB PK.

**Text Processing** (`lambdas/text_processing/handler.py`): Calls Gemini with `response_mime_type: application/json` for guaranteed structured output. Target is ~120 words (~48 s of speech). The full acronym map and prompt template are defined at module level.

**Voiceover Assembly** (`lambdas/voiceover_assembly/handler.py`): The most complex Lambda. Key details:
- SSM parameters are fetched once per container lifetime via `@lru_cache` on `get_ssm_parameter()`
- ASS subtitles use `CHUNK_SIZE = 4` words per group; each word animates from `\alpha&HFF&\fscx80\fscy80` to `\alpha&H00&\fscx100\fscy100` over 140 ms; previous words in the chunk show at `\alpha&H80&`
- FFmpeg filter chain: `scale+pad → subtitles (ASS) → drawtext (brand) → drawtext (title)`; brand/title visible for first 3 s with 0.4 s fade in/out
- FFmpeg binary lives at `/opt/bin/ffmpeg` (Lambda layer); video is 1080×1920
- `_esc_drawtext()` escapes `\`, `'`, `:`, `,` for FFmpeg filter strings

**Upload** (`lambdas/upload/handler.py`): YouTube upload uses `MediaFileUpload` with 5 MB chunks and `resumable=True`. Credentials reconstructed from three SSM values (client_id, client_secret, refresh_token) on every cold start.

**DynamoDB status values**: `processing` → `too_long` or `uploaded`. Records expire after 30 days via TTL on the `ttl` attribute.

## Trigger the pipeline manually

```bash
aws stepfunctions start-execution \
  --state-machine-arn arn:aws:states:us-east-1:387642999813:stateMachine:rewind-pipeline \
  --input '{}'
```

## Monitoring

- Lambda logs: CloudWatch `/aws/lambda/rewind-*`
- State machine errors: CloudWatch `/aws/states/rewind`
- Post status: DynamoDB `rewind-posts`, scan with `FilterExpression` on `status`
