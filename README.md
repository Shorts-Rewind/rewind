# Rewind — Reddit-to-YouTube-Shorts Pipeline

Automated pipeline that scrapes top posts from r/AITA, generates a voiced-over
short video with animated subtitles, and uploads it as a YouTube Short. Runs
daily on AWS, fully serverless.

## Architecture

```
EventBridge (daily cron)
  └─► Step Functions Express Workflow
        ├─► ScraperLambda          — scrape r/AITA, claim 1 new post in DynamoDB
        ├─► TextProcessingLambda   — Gemini: expand slang, censor, trim, gen metadata
        ├─► VoiceoverAssemblyLambda — ElevenLabs TTS → Groq Whisper → ASS subs → FFmpeg
        └─► UploadLambda           — YouTube Data API v3, cleanup S3, mark DynamoDB
```

**Storage:**
| Resource | Purpose | Storage class |
|---|---|---|
| `rewind-templates-<account>` | Pre-uploaded 9:16 background videos | S3 One-Zone IA |
| `rewind-outputs-<account>` | Assembled MP4s (auto-deleted after 1 day) | S3 Standard |
| `rewind-posts` DynamoDB | Deduplication + status tracking | On-Demand, 30-day TTL |

---

## Prerequisites

- AWS CLI configured with sufficient permissions (`AdministratorAccess` for first deploy)
- Node.js 18+ and npm
- Python 3.12+
- Docker (used by CDK to bundle Python dependencies)
- `curl`, `tar`, `zip` (for FFmpeg layer build)

---

## Setup

### 1. Build the FFmpeg layer

```bash
bash layers/ffmpeg/build.sh
```

This downloads the latest static FFmpeg binary and creates
`layers/ffmpeg/ffmpeg-layer.zip`. Run once before the first deploy and
whenever you want to upgrade FFmpeg.

### 2. Install CDK dependencies

```bash
cd cdk
npm install
cd ..
```

### 3. Bootstrap CDK (once per account/region)

```bash
cd cdk
npx cdk bootstrap
```

### 4. Deploy

```bash
cd cdk
npx cdk deploy
```

CDK will build and bundle each Lambda's Python dependencies via Docker, then
deploy the full stack. Note the stack outputs — you'll need the bucket name
in step 6.

### 5. Set API keys in SSM Parameter Store

The deploy creates placeholder parameters. Replace them with real values:

```bash
# ElevenLabs — https://elevenlabs.io/app/settings/api-keys
aws ssm put-parameter --name /rewind/elevenlabs/api_key \
  --value "YOUR_KEY" --type SecureString --overwrite

# Groq — https://console.groq.com/keys
aws ssm put-parameter --name /rewind/groq/api_key \
  --value "YOUR_KEY" --type SecureString --overwrite

# Google Gemini — https://aistudio.google.com/app/apikey
aws ssm put-parameter --name /rewind/gemini/api_key \
  --value "YOUR_KEY" --type SecureString --overwrite

# YouTube OAuth2 — see section below
aws ssm put-parameter --name /rewind/youtube/client_id \
  --value "YOUR_CLIENT_ID" --type SecureString --overwrite

aws ssm put-parameter --name /rewind/youtube/client_secret \
  --value "YOUR_CLIENT_SECRET" --type SecureString --overwrite

aws ssm put-parameter --name /rewind/youtube/refresh_token \
  --value "YOUR_REFRESH_TOKEN" --type SecureString --overwrite
```

### 6. Upload template videos

Template videos must be vertical (9:16, 1080×1920) MP4 files. Upload them to
the templates bucket:

```bash
python scripts/upload_templates.py \
  --bucket rewind-templates-$(aws sts get-caller-identity --query Account --output text) \
  /path/to/your/template/videos/
```

Files are stored with `ONEZONE_IA` storage class. The pipeline selects one at
random per run and loops it to match the audio duration.

---

## YouTube OAuth2 Setup

The pipeline needs an OAuth2 **refresh token** with the
`youtube.upload` scope. Get one with these steps:

1. Go to [Google Cloud Console](https://console.cloud.google.com/) → APIs &
   Services → Credentials → Create OAuth 2.0 Client ID (Desktop app).

2. Enable the **YouTube Data API v3** for your project.

3. Run the helper below locally (needs `google-auth-oauthlib`):

```python
from google_auth_oauthlib.flow import InstalledAppFlow
import json

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

flow = InstalledAppFlow.from_client_secrets_file("client_secrets.json", SCOPES)
creds = flow.run_local_server(port=0)

print("client_id    :", creds.client_id)
print("client_secret:", creds.client_secret)
print("refresh_token:", creds.refresh_token)
```

4. Store the three values in SSM (see step 5 above).

---

## Changing the schedule

The default cron runs at **14:00 UTC daily**. Override via CDK context:

```bash
cd cdk
npx cdk deploy --context scheduleCron="cron(0 18 * * ? *)"
```

---

## Running manually

Trigger the pipeline immediately:

```bash
STATE_MACHINE_ARN=$(aws cloudformation describe-stacks \
  --stack-name RewindStack \
  --query "Stacks[0].Outputs[?OutputKey=='StateMachineArn'].OutputValue" \
  --output text)

aws stepfunctions start-execution \
  --state-machine-arn "$STATE_MACHINE_ARN" \
  --input '{}'
```

---

## Monitoring

| What | Where |
|---|---|
| Execution history | Step Functions console → rewind-pipeline |
| Lambda logs | CloudWatch → /aws/lambda/rewind-* |
| State machine errors | CloudWatch → /aws/states/rewind |
| DynamoDB status | Table `rewind-posts`, filter on `status` attribute |

DynamoDB `status` values:
- `processing` — claimed by scraper, pipeline in progress
- `too_long` — audio exceeded 57 s limit, skipped
- `uploaded` — successfully posted to YouTube

---

## Project structure

```
cdk/                        CDK stack (TypeScript)
  bin/app.ts
  lib/rewind-stack.ts
lambdas/
  scraper/                  BeautifulSoup HTML scraper
  text_processing/          Gemini text cleanup + metadata
  voiceover_assembly/       ElevenLabs + Groq + FFmpeg
  upload/                   YouTube Data API v3
layers/
  ffmpeg/
    build.sh                Downloads + packages static FFmpeg
scripts/
  upload_templates.py       Bulk-upload template videos to S3
```

---

## Notes

- **Standard Workflows** are used (not Express) because the VoiceoverAssembly
  Lambda can run up to 14 minutes (ElevenLabs + Groq + FFmpeg), which exceeds
  Express Workflow's 5-minute cap. Standard Workflows have a 30-minute timeout
  set in the stack, which is more than sufficient.

- **Secrets** are stored in SSM Parameter Store. CDK creates them as
  `StringParameter` with placeholder values; update them as `SecureString`
  via the CLI commands above.

- **Template videos** are never modified by the pipeline — the pipeline only
  reads from the templates bucket.

- **Fonts**: FFmpeg's `drawtext` filter uses system fonts. The static FFmpeg
  binary bundles basic fonts. If the intro overlay text looks wrong, add a
  font file (e.g. `DejaVuSans-Bold.ttf`) to `lambdas/voiceover_assembly/` and
  set `FONT_PATH` in the Lambda environment to `/var/task/DejaVuSans-Bold.ttf`.
