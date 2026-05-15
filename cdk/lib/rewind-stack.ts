import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as sfn from "aws-cdk-lib/aws-stepfunctions";
import * as tasks from "aws-cdk-lib/aws-stepfunctions-tasks";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";

export class RewindStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // -----------------------------------------------------------------------
    // S3 Buckets
    // -----------------------------------------------------------------------

    // Template videos — objects are uploaded with ONEZONE_IA storage class (see upload_templates.py)
    const templatesBucket = new s3.Bucket(this, "TemplatesBucket", {
      bucketName: `rewind-templates-${this.account}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      versioned: false,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      enforceSSL: true,
    });

    // Output videos — auto-delete after 1 day
    const outputsBucket = new s3.Bucket(this, "OutputsBucket", {
      bucketName: `rewind-outputs-${this.account}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      versioned: false,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      enforceSSL: true,
      lifecycleRules: [
        {
          id: "expire-outputs-after-1-day",
          enabled: true,
          expiration: cdk.Duration.days(1),
        },
      ],
    });

    // -----------------------------------------------------------------------
    // DynamoDB — On-Demand, TTL on 'ttl' attribute
    // -----------------------------------------------------------------------

    const postsTable = new dynamodb.Table(this, "PostsTable", {
      tableName: "rewind-posts",
      partitionKey: { name: "post_id", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      pointInTimeRecovery: false,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // -----------------------------------------------------------------------
    // SSM Parameters — placeholder values; update via CLI after deploy (see README)
    // -----------------------------------------------------------------------

    const ssmParams = {
      elevenLabsKey: new ssm.StringParameter(this, "SsmElevenLabsKey", {
        parameterName: "/rewind/elevenlabs/api_key",
        stringValue: "PLACEHOLDER",
        description: "ElevenLabs API key",
        tier: ssm.ParameterTier.STANDARD,
      }),
      groqKey: new ssm.StringParameter(this, "SsmGroqKey", {
        parameterName: "/rewind/groq/api_key",
        stringValue: "PLACEHOLDER",
        description: "Groq API key",
        tier: ssm.ParameterTier.STANDARD,
      }),
      geminiKey: new ssm.StringParameter(this, "SsmGeminiKey", {
        parameterName: "/rewind/gemini/api_key",
        stringValue: "PLACEHOLDER",
        description: "Google Gemini API key",
        tier: ssm.ParameterTier.STANDARD,
      }),
      ytClientId: new ssm.StringParameter(this, "SsmYtClientId", {
        parameterName: "/rewind/youtube/client_id",
        stringValue: "PLACEHOLDER",
        description: "YouTube OAuth2 client ID",
        tier: ssm.ParameterTier.STANDARD,
      }),
      ytClientSecret: new ssm.StringParameter(this, "SsmYtClientSecret", {
        parameterName: "/rewind/youtube/client_secret",
        stringValue: "PLACEHOLDER",
        description: "YouTube OAuth2 client secret",
        tier: ssm.ParameterTier.STANDARD,
      }),
      ytRefreshToken: new ssm.StringParameter(this, "SsmYtRefreshToken", {
        parameterName: "/rewind/youtube/refresh_token",
        stringValue: "PLACEHOLDER",
        description: "YouTube OAuth2 refresh token",
        tier: ssm.ParameterTier.STANDARD,
      }),
    };

    // -----------------------------------------------------------------------
    // FFmpeg Lambda Layer
    // Run layers/ffmpeg/build.sh once before deploying to create the zip.
    // -----------------------------------------------------------------------

    const ffmpegLayer = new lambda.LayerVersion(this, "FfmpegLayer", {
      code: lambda.Code.fromAsset(
        path.join(__dirname, "../../layers/ffmpeg/ffmpeg-layer.zip")
      ),
      compatibleRuntimes: [lambda.Runtime.PYTHON_3_12],
      compatibleArchitectures: [lambda.Architecture.X86_64],
      description: "Static FFmpeg binary for Linux x86_64 — see layers/ffmpeg/build.sh",
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // -----------------------------------------------------------------------
    // Shared helper: bundle Python deps at synth time via Docker
    // -----------------------------------------------------------------------

    const pyCode = (lambdaDir: string): lambda.AssetCode =>
      lambda.Code.fromAsset(lambdaDir, {
        bundling: {
          image: lambda.Runtime.PYTHON_3_12.bundlingImage,
          command: [
            "bash",
            "-c",
            [
              "pip install -r requirements.txt -t /asset-output --quiet",
              "cp -r . /asset-output",
            ].join(" && "),
          ],
        },
      });

    const lambdasDir = path.join(__dirname, "../../lambdas");

    // -----------------------------------------------------------------------
    // Lambda — Scraper
    // -----------------------------------------------------------------------

    const scraperFn = new lambda.Function(this, "ScraperLambda", {
      functionName: "rewind-scraper",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "handler.handler",
      code: pyCode(path.join(lambdasDir, "scraper")),
      timeout: cdk.Duration.seconds(300),
      memorySize: 256,
      environment: {
        DYNAMODB_TABLE: postsTable.tableName,
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    postsTable.grantWriteData(scraperFn);

    // -----------------------------------------------------------------------
    // Lambda — Text Processing
    // -----------------------------------------------------------------------

    const textProcessingFn = new lambda.Function(this, "TextProcessingLambda", {
      functionName: "rewind-text-processing",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "handler.handler",
      code: pyCode(path.join(lambdasDir, "text_processing")),
      timeout: cdk.Duration.seconds(120),
      memorySize: 256,
      environment: {
        SSM_GEMINI_KEY: ssmParams.geminiKey.parameterName,
        GEMINI_MODEL: "gemini-2.0-flash",
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    ssmParams.geminiKey.grantRead(textProcessingFn);

    // -----------------------------------------------------------------------
    // Lambda — Voiceover Assembly
    // -----------------------------------------------------------------------

    const voiceoverFn = new lambda.Function(this, "VoiceoverAssemblyLambda", {
      functionName: "rewind-voiceover-assembly",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "handler.handler",
      code: pyCode(path.join(lambdasDir, "voiceover_assembly")),
      // 14 min: ElevenLabs + Groq + FFmpeg + S3 upload. Stay under 15-min Express limit.
      timeout: cdk.Duration.seconds(840),
      memorySize: 3008,
      ephemeralStorageSize: cdk.Size.mebibytes(2048),
      layers: [ffmpegLayer],
      environment: {
        TEMPLATES_BUCKET: templatesBucket.bucketName,
        OUTPUTS_BUCKET: outputsBucket.bucketName,
        DYNAMODB_TABLE: postsTable.tableName,
        SSM_ELEVENLABS_KEY: ssmParams.elevenLabsKey.parameterName,
        SSM_GROQ_KEY: ssmParams.groqKey.parameterName,
        FFMPEG_BIN: "/opt/bin/ffmpeg",
        ELEVENLABS_VOICE_ID: "IKne3meq5aSn9XLyUdCD",  // Charlie
        ELEVENLABS_MODEL: "eleven_flash_v2_5",
        GROQ_MODEL: "whisper-large-v3-turbo",
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    templatesBucket.grantRead(voiceoverFn);
    outputsBucket.grantPut(voiceoverFn);
    postsTable.grantWriteData(voiceoverFn);
    ssmParams.elevenLabsKey.grantRead(voiceoverFn);
    ssmParams.groqKey.grantRead(voiceoverFn);

    // -----------------------------------------------------------------------
    // Lambda — Upload
    // -----------------------------------------------------------------------

    const uploadFn = new lambda.Function(this, "UploadLambda", {
      functionName: "rewind-upload",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "handler.handler",
      code: pyCode(path.join(lambdasDir, "upload")),
      timeout: cdk.Duration.seconds(600),
      memorySize: 512,
      environment: {
        OUTPUTS_BUCKET: outputsBucket.bucketName,
        DYNAMODB_TABLE: postsTable.tableName,
        SSM_YT_CLIENT_ID: ssmParams.ytClientId.parameterName,
        SSM_YT_CLIENT_SECRET: ssmParams.ytClientSecret.parameterName,
        SSM_YT_REFRESH_TOKEN: ssmParams.ytRefreshToken.parameterName,
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    outputsBucket.grantRead(uploadFn);
    outputsBucket.grantDelete(uploadFn);
    postsTable.grantWriteData(uploadFn);
    ssmParams.ytClientId.grantRead(uploadFn);
    ssmParams.ytClientSecret.grantRead(uploadFn);
    ssmParams.ytRefreshToken.grantRead(uploadFn);

    // -----------------------------------------------------------------------
    // Step Functions — Express Workflow
    // -----------------------------------------------------------------------

    const transientRetry: sfn.RetryProps = {
      errors: [
        "Lambda.ServiceException",
        "Lambda.AWSLambdaException",
        "Lambda.SdkClientException",
        "Lambda.TooManyRequestsException",
      ],
      interval: cdk.Duration.seconds(2),
      maxAttempts: 3,
      backoffRate: 2,
      jitterStrategy: sfn.JitterType.FULL,
    };

    // — Scraper
    const scraperTask = new tasks.LambdaInvoke(this, "ScraperTask", {
      lambdaFunction: scraperFn,
      comment: "Scrape r/AITA hot posts and claim one new post in DynamoDB",
      outputPath: "$.Payload",  // unwrap Lambda response envelope
    });
    scraperTask.addRetry(transientRetry);

    // — Text Processing
    const textProcessingTask = new tasks.LambdaInvoke(this, "TextProcessingTask", {
      lambdaFunction: textProcessingFn,
      comment: "Gemini: expand acronyms, censor profanity, trim, generate YouTube metadata",
      outputPath: "$.Payload",
    });
    textProcessingTask.addRetry(transientRetry);

    // — Voiceover Assembly
    const voiceoverTask = new tasks.LambdaInvoke(this, "VoiceoverAssemblyTask", {
      lambdaFunction: voiceoverFn,
      comment: "ElevenLabs TTS → Groq word timestamps → ASS subtitles → FFmpeg → S3",
      outputPath: "$.Payload",
    });
    voiceoverTask.addRetry({ ...transientRetry, maxAttempts: 2 });

    // Catch AudioTooLongError: DynamoDB is already flagged by the Lambda
    const audioTooLongState = new sfn.Pass(this, "AudioTooLong", {
      comment: "Post audio exceeded 57 s limit; DynamoDB record flagged too_long — skip upload",
    });
    voiceoverTask.addCatch(audioTooLongState, {
      errors: ["AudioTooLongError"],
      resultPath: sfn.JsonPath.DISCARD,
    });

    // — Upload
    const uploadTask = new tasks.LambdaInvoke(this, "UploadTask", {
      lambdaFunction: uploadFn,
      comment: "Upload MP4 to YouTube, delete S3 video, mark DynamoDB as uploaded",
      outputPath: "$.Payload",
    });
    uploadTask.addRetry(transientRetry);

    // Per-post pipeline: text → voiceover → upload (or audioTooLong on catch)
    const postPipeline = textProcessingTask
      .next(voiceoverTask)
      .next(uploadTask);

    // Map state: scraper returns posts[] with 0 or 1 items.
    // Empty array → no iterations → immediate success (no special handling needed).
    const processPostsMap = new sfn.Map(this, "ProcessPosts", {
      comment: "Process each new post (at most 1 per run) through the full pipeline",
      itemsPath: sfn.JsonPath.stringAt("$.posts"),
      maxConcurrency: 1,
      resultPath: sfn.JsonPath.DISCARD,  // we don't need map results in state output
    });
    processPostsMap.itemProcessor(postPipeline);

    const definition = scraperTask.next(processPostsMap);

    // Execution logs
    const smLogGroup = new logs.LogGroup(this, "StateMachineLogs", {
      logGroupName: "/aws/states/rewind",
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const stateMachine = new sfn.StateMachine(this, "RewindStateMachine", {
      stateMachineName: "rewind-pipeline",
      definitionBody: sfn.DefinitionBody.fromChainable(definition),
      // Standard Workflow: supports executions longer than 5 minutes, which is required
      // because VoiceoverAssembly (ElevenLabs + Groq + FFmpeg + S3) can take 10-14 minutes.
      stateMachineType: sfn.StateMachineType.STANDARD,
      timeout: cdk.Duration.minutes(30),
      logs: {
        destination: smLogGroup,
        level: sfn.LogLevel.ERROR,
        includeExecutionData: false,
      },
      tracingEnabled: false,
    });

    // -----------------------------------------------------------------------
    // EventBridge — daily cron
    // -----------------------------------------------------------------------

    const scheduleCron = (this.node.tryGetContext("scheduleCron") as string | undefined)
      ?? "cron(0 14 * * ? *)";  // default: 14:00 UTC

    new events.Rule(this, "DailyTriggerRule", {
      ruleName: "rewind-daily-trigger",
      description: "Trigger the Rewind pipeline daily",
      schedule: events.Schedule.expression(scheduleCron),
      targets: [
        new targets.SfnStateMachine(stateMachine, {
          input: events.RuleTargetInput.fromObject({}),
        }),
      ],
    });

    // -----------------------------------------------------------------------
    // Stack outputs
    // -----------------------------------------------------------------------

    new cdk.CfnOutput(this, "TemplatesBucketName", {
      value: templatesBucket.bucketName,
      description: "Upload 9:16 template videos here (use ONEZONE_IA storage class — see scripts/upload_templates.py)",
    });
    new cdk.CfnOutput(this, "OutputsBucketName", {
      value: outputsBucket.bucketName,
      description: "Assembled MP4s land here; auto-deleted after 1 day",
    });
    new cdk.CfnOutput(this, "PostsTableName", {
      value: postsTable.tableName,
      description: "DynamoDB post deduplication table",
    });
    new cdk.CfnOutput(this, "StateMachineArn", {
      value: stateMachine.stateMachineArn,
      description: "Invoke to trigger the pipeline manually",
    });
  }
}
