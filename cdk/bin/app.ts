#!/usr/bin/env node
import "source-map-support/register";
import * as cdk from "aws-cdk-lib";
import { RewindStack } from "../lib/rewind-stack";

const app = new cdk.App();

new RewindStack(app, "RewindStack", {
  env: {
    account: process.env.CDK_DEFAULT_ACCOUNT,
    region: process.env.CDK_DEFAULT_REGION ?? "us-east-1",
  },
  description: "Reddit-to-YouTube-Shorts automation pipeline",
});
