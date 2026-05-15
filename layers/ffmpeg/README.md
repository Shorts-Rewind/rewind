# FFmpeg Lambda Layer

Static FFmpeg binary packaged as an AWS Lambda layer.

## Build

```bash
# From the repo root:
bash layers/ffmpeg/build.sh
```

This downloads the latest stable static FFmpeg build for Linux x86_64 from
[johnvansickle.com/ffmpeg](https://johnvansickle.com/ffmpeg/) and packages it
as `ffmpeg-layer.zip`.

**Run this once before your first `cdk deploy`**, and again whenever you want to
upgrade FFmpeg.

## Layer structure

```
bin/
  ffmpeg          ← mounted at /opt/bin/ffmpeg in Lambda
```

## Size

The uncompressed binary is ~80 MB; the zip is ~30 MB, well within the 250 MB
Lambda layer limit.

## Architecture

x86_64 only. The CDK stack sets `compatibleArchitectures: [X86_64]` to match.
