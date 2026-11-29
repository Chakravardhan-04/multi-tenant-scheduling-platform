import * as path from "path";
import * as cdk from "aws-cdk-lib";
import { Construct } from "constructs";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ecrAssets from "aws-cdk-lib/aws-ecr-assets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as ses from "aws-cdk-lib/aws-ses";
import * as cr from "aws-cdk-lib/custom-resources";
import * as apigw from "aws-cdk-lib/aws-apigatewayv2";
import { HttpLambdaIntegration } from "aws-cdk-lib/aws-apigatewayv2-integrations";
import seed from "../../seed/tenants.json";

const MODEL_ID = "us.anthropic.claude-sonnet-4-6";

/** Convert a plain JS value to DynamoDB attribute-value JSON (needed by the seed custom resource). */
function marshal(v: unknown): any {
  if (typeof v === "string") return { S: v };
  if (typeof v === "number") return { N: String(v) };
  if (typeof v === "boolean") return { BOOL: v };
  if (Array.isArray(v)) return { L: v.map(marshal) };
  if (v && typeof v === "object") {
    return { M: Object.fromEntries(Object.entries(v).map(([k, x]) => [k, marshal(x)])) };
  }
  throw new Error(`cannot marshal ${v}`);
}

export class SchedulerStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // Optional: pass `-c sesSender=you@example.com` to create + use an SES identity for confirmations.
    const sesSender: string = this.node.tryGetContext("sesSender") ?? "";

    const mkTable = (name: string, sk?: string) =>
      new dynamodb.Table(this, name, {
        partitionKey: { name: "tenant_id", type: dynamodb.AttributeType.STRING },
        sortKey: sk ? { name: sk, type: dynamodb.AttributeType.STRING } : undefined,
        billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
        removalPolicy: cdk.RemovalPolicy.DESTROY, // demo stack: easy clean-up
      });
    const tenants = mkTable("Tenants");
    const calendar = mkTable("Calendar", "sk");
    const prefs = mkTable("Preferences", "pref_id");
    const audit = mkTable("Audit", "sk");

    // Seed tenants (+ their conflict rules) and starter preferences from seed/tenants.json.
    const seedPolicy = cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: [tenants.tableArn, prefs.tableArn] });
    const put = (idSuffix: string, table: dynamodb.Table, item: object) =>
      new cr.AwsCustomResource(this, `Seed${idSuffix}`, {
        policy: seedPolicy,
        installLatestAwsSdk: false,
        onUpdate: {
          service: "DynamoDB",
          action: "putItem",
          parameters: { TableName: table.tableName, Item: (marshal(item) as any).M },
          physicalResourceId: cr.PhysicalResourceId.of(`seed-${idSuffix}`),
        },
      });
    seed.tenants.forEach((t) => put(`Tenant-${t.tenant_id}`, tenants, t));
    seed.preferences.forEach((p) => put(`Pref-${p.tenant_id}-${p.pref_id}`, prefs, p));

    const fn = new lambda.DockerImageFunction(this, "Agent", {
      code: lambda.DockerImageCode.fromImageAsset(path.join(__dirname, "../../lambda"), {
        platform: ecrAssets.Platform.LINUX_AMD64,
      }),
      architecture: lambda.Architecture.X86_64,
      memorySize: 2048,
      timeout: cdk.Duration.seconds(28), // HTTP API integration limit is 30s
      environment: {
        MODEL_ID,
        MAX_ITERATIONS: "6",
        TENANTS_TABLE: tenants.tableName,
        CALENDAR_TABLE: calendar.tableName,
        PREFS_TABLE: prefs.tableName,
        AUDIT_TABLE: audit.tableName,
        SES_SENDER: sesSender,
      },
    });
    tenants.grantReadData(fn);
    calendar.grantReadWriteData(fn);
    prefs.grantReadWriteData(fn);
    audit.grantReadWriteData(fn);

    fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
      resources: [
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6*",
        `arn:aws:bedrock:${this.region}:${this.account}:inference-profile/${MODEL_ID}`,
      ],
    }));
    fn.addToRolePolicy(new iam.PolicyStatement({ actions: ["ses:SendEmail"], resources: ["*"] }));

    // Only create the SES identity when asked; reusing an already-verified identity must not let
    // `cdk destroy` delete it from a shared account.
    if (sesSender && this.node.tryGetContext("createSesIdentity") === "true") {
      new ses.EmailIdentity(this, "Sender", { identity: ses.Identity.email(sesSender) });
    }

    const api = new apigw.HttpApi(this, "Api", { apiName: "multi-tenant-scheduler" });
    const integration = new HttpLambdaIntegration("Lambda", fn);
    api.addRoutes({ path: "/", methods: [apigw.HttpMethod.GET], integration });
    api.addRoutes({ path: "/book", methods: [apigw.HttpMethod.POST], integration });
    api.addRoutes({ path: "/audit", methods: [apigw.HttpMethod.GET], integration });

    new cdk.CfnOutput(this, "ApiUrl", { value: api.apiEndpoint });
    new cdk.CfnOutput(this, "AuditTableName", { value: audit.tableName });
  }
}
