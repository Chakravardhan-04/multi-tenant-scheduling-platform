#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { SchedulerStack } from "../lib/scheduler-stack";

const app = new cdk.App();
new SchedulerStack(app, "MultiTenantScheduler", {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: "us-east-1" },
});
