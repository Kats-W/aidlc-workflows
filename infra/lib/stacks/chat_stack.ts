import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as ssm from 'aws-cdk-lib/aws-ssm';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as connect from 'aws-cdk-lib/aws-connect';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as s3deploy from 'aws-cdk-lib/aws-s3-deployment';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as fs from 'fs';
import * as path from 'path';

/**
 * Props for {@link ChatStack}.
 */
export interface ChatStackProps extends cdk.StackProps {
  /** Deployment environment name: dev | staging | prod. */
  readonly envName: string;
}

/**
 * ChatStack (U-08) exposes the RAG pipeline to a web chat UI as a streaming
 * HTTP endpoint — the customer-facing counterpart to the Connect voice path.
 *
 *   - ChatApiLambda (Python 3.12 + FastAPI): the same mask -> personalize ->
 *     embed -> cosine search pipeline as RagHandler, but it streams the Claude
 *     answer token-by-token over Server-Sent Events. It runs behind the AWS
 *     Lambda Web Adapter (LWA) layer, which serves the ASGI app via uvicorn and
 *     proxies a Function URL request to it in RESPONSE_STREAM mode.
 *
 * Access is lightly protected for a public demo: a generated demo key (Secrets
 * Manager, injected as DEMO_API_KEY) plus a low reserved-concurrency cap to
 * bound Bedrock spend. IAM mirrors RagHandler's least-privilege grants.
 *
 *   - Hosted chat page: chat-ui's hosted build in a private S3 bucket behind
 *     CloudFront, so the chat opens on a phone. Signing in goes through a
 *     Cognito user pool with no self sign-up and TOTP MFA required, so only
 *     users an administrator creates can use it; the API accepts their access
 *     tokens besides the demo key. The page reads the API URL and sign-in
 *     settings from /config.json, written here at deploy time.
 */
export class ChatStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ChatStackProps) {
    super(scope, id, props);

    const env = props.envName;
    const prefix = `au-jibun-bank-${env}`;
    const account = cdk.Stack.of(this).account;
    const base = `/au-jibun-bank/${env}`;

    // -----------------------------------------------------------------------
    // 1. Resolve SharedInfraStack exports from SSM Parameter Store.
    // -----------------------------------------------------------------------
    const p = (name: string): string =>
      ssm.StringParameter.valueForStringParameter(this, name);

    const vectorStoreTableName = p(`${base}/dynamodb/vector-store-table-name`);
    const customerHistoryTableName = p(`${base}/dynamodb/customer-history-table-name`);
    const crawlBucketName = p(`${base}/s3/crawl-content-bucket-name`);
    const cmkArn = p(`${base}/kms/cmk-arn`);
    const permBoundaryArn = p(`${base}/iam/lambda-permission-boundary-arn`);
    const pythonDepsLayerArn = p(`${base}/lambda/python-deps-layer-arn`);
    const connectInstanceArn = p(`${base}/connect/instance-arn`);

    const cmk = kms.Key.fromKeyArn(this, 'SharedCmk', cmkArn);
    const permissionBoundary = iam.ManagedPolicy.fromManagedPolicyArn(
      this,
      'LambdaPermBoundary',
      permBoundaryArn,
    );
    const pythonDepsLayer = lambda.LayerVersion.fromLayerVersionArn(
      this,
      'PythonDepsLayer',
      pythonDepsLayerArn,
    );

    // AWS Lambda Web Adapter (x86_64) — published by account 753240598075.
    // Serves the ASGI app and enables Function URL response streaming.
    const lwaLayer = lambda.LayerVersion.fromLayerVersionArn(
      this,
      'LambdaWebAdapter',
      `arn:aws:lambda:${this.region}:753240598075:layer:LambdaAdapterLayerX86:28`,
    );

    const vectorStoreArn = `arn:aws:dynamodb:${this.region}:${account}:table/${vectorStoreTableName}`;
    const customerHistoryArn = `arn:aws:dynamodb:${this.region}:${account}:table/${customerHistoryTableName}`;
    const crawlBucketArn = `arn:aws:s3:::${crawlBucketName}`;

    // -----------------------------------------------------------------------
    // 2. Demo access key (generated; injected as DEMO_API_KEY via a dynamic
    //    reference so the plaintext never lands in the CloudFormation template).
    // -----------------------------------------------------------------------
    const demoKey = new secretsmanager.Secret(this, 'ChatDemoKey', {
      secretName: `${prefix}-chat-demo-key`,
      description: 'Shared demo key for the public chat API (x-demo-key header)',
      generateSecretString: { passwordLength: 32, excludePunctuation: true },
    });
    const demoKeyRef = `{{resolve:secretsmanager:${prefix}-chat-demo-key:SecretString:::}}`;

    // -----------------------------------------------------------------------
    // 2b. Chat escalation contact flow (Phase 4, Q9): greets the chat customer
    //     and transfers them to the human escalation queue. Started by the
    //     chat API via connect:StartChatContact when the customer asks for a
    //     human (e.g. cannot use net banking). Action types mirror the proven
    //     voice-flow escalation tail (MessageParticipant →
    //     UpdateContactTargetQueue → TransferContactToQueue → Disconnect);
    //     the queue ARN is injected with the same CfnParameter + Fn::Sub
    //     pattern as OmnichannelStack (SSM dynamic refs don't resolve inside
    //     JSON strings).
    // -----------------------------------------------------------------------
    const escalationQueueArnForFlow = new cdk.CfnParameter(this, 'EscalationQueueArnForFlow', {
      type: 'AWS::SSM::Parameter::Value<String>',
      default: `${base}/connect/escalation-queue-arn`,
      description: 'Escalation queue ARN resolved from SSM for the chat escalation flow',
    });

    // Agent whisper (type AGENT_WHISPER): shows the AI chat summary (contact
    // attribute handoffSummary, set by POST /escalate) to the agent when they
    // accept the chat. A whisper is one-sided, so the customer does not see the
    // agent-facing note, and it is not in the transcript. Same shape as the
    // instance's built-in "Default agent whisper" (MessageParticipant with an
    // attribute reference → EndFlowExecution).
    const agentWhisperFlow = new connect.CfnContactFlow(this, 'ChatHandoffAgentWhisperFlow', {
      instanceArn: connectInstanceArn,
      name: `${prefix}-chat-handoff-agent-whisper`,
      type: 'AGENT_WHISPER',
      description: 'Shows the AI chat hand-off summary to the agent only',
      content: JSON.stringify({
        Version: '2019-10-30',
        StartAction: 'ccb00002-0000-0000-0000-000000000001',
        Metadata: {
          entryPointPosition: { x: 14.4, y: 14.4 },
          Annotations: [],
          ActionMetadata: {
            'ccb00002-0000-0000-0000-000000000001': { position: { x: 75, y: 20 } },
            'ccb00002-0000-0000-0000-000000000002': { position: { x: 300, y: 20 } },
          },
        },
        Actions: [
          {
            Identifier: 'ccb00002-0000-0000-0000-000000000001',
            Type: 'MessageParticipant',
            Parameters: { Text: '$.Attributes.handoffSummary' },
            Transitions: {
              NextAction: 'ccb00002-0000-0000-0000-000000000002',
              Errors: [
                { NextAction: 'ccb00002-0000-0000-0000-000000000002', ErrorType: 'NoMatchingError' },
              ],
            },
          },
          {
            Identifier: 'ccb00002-0000-0000-0000-000000000002',
            Type: 'EndFlowExecution',
            Parameters: {},
            Transitions: {},
          },
        ],
      }),
    });

    // Flow: Welcome(001) → Set agent whisper(005) → SetQueue(002) → Transfer(003)
    //       → Disconnect(004)
    // 005 sets the hand-off agent whisper above (Set whisper flow block =
    // UpdateContactEventHooks/AgentWhisper). Chat has no default whisper, so
    // without this block nothing would be shown to the agent.
    const chatEscalationFlowTemplate = JSON.stringify({
      Version: '2019-10-30',
      StartAction: 'ccb00001-0000-0000-0000-000000000001',
      Metadata: {
        entryPointPosition: { x: 14.4, y: 14.4 },
        Annotations: [],
        ActionMetadata: {
          'ccb00001-0000-0000-0000-000000000001': { position: { x: 75, y: 20 } },
          'ccb00001-0000-0000-0000-000000000002': { position: { x: 300, y: 20 } },
          'ccb00001-0000-0000-0000-000000000003': { position: { x: 530, y: 20 } },
          'ccb00001-0000-0000-0000-000000000004': { position: { x: 760, y: 20 } },
          'ccb00001-0000-0000-0000-000000000005': { position: { x: 190, y: 160 } },
        },
      },
      Actions: [
        {
          // 001: Greet the customer while they wait for an agent.
          Identifier: 'ccb00001-0000-0000-0000-000000000001',
          Type: 'MessageParticipant',
          Parameters: {
            Text: 'オペレーターにおつなぎしています。そのままお待ちください。',
          },
          Transitions: {
            NextAction: 'ccb00001-0000-0000-0000-000000000005',
            Errors: [
              { NextAction: 'ccb00001-0000-0000-0000-000000000005', ErrorType: 'NoMatchingError' },
            ],
          },
        },
        {
          // 005: Show the hand-off summary to the agent only (agent whisper).
          Identifier: 'ccb00001-0000-0000-0000-000000000005',
          Type: 'UpdateContactEventHooks',
          Parameters: {
            EventHooks: { AgentWhisper: '${AgentWhisperFlowArn}' },
          },
          Transitions: {
            NextAction: 'ccb00001-0000-0000-0000-000000000002',
            Errors: [
              { NextAction: 'ccb00001-0000-0000-0000-000000000002', ErrorType: 'NoMatchingError' },
            ],
          },
        },
        {
          // 002: Route to the human escalation queue.
          Identifier: 'ccb00001-0000-0000-0000-000000000002',
          Type: 'UpdateContactTargetQueue',
          Parameters: {
            QueueId: '${EscalationQueueArn}',
          },
          Transitions: {
            NextAction: 'ccb00001-0000-0000-0000-000000000003',
            Errors: [
              { NextAction: 'ccb00001-0000-0000-0000-000000000004', ErrorType: 'NoMatchingError' },
            ],
          },
        },
        {
          Identifier: 'ccb00001-0000-0000-0000-000000000003',
          Type: 'TransferContactToQueue',
          Parameters: {},
          Transitions: {
            NextAction: 'ccb00001-0000-0000-0000-000000000004',
            Errors: [
              { NextAction: 'ccb00001-0000-0000-0000-000000000004', ErrorType: 'NoMatchingError' },
              { NextAction: 'ccb00001-0000-0000-0000-000000000004', ErrorType: 'QueueAtCapacity' },
            ],
          },
        },
        {
          Identifier: 'ccb00001-0000-0000-0000-000000000004',
          Type: 'DisconnectParticipant',
          Parameters: {},
          Transitions: {},
        },
      ],
    });

    const chatEscalationFlow = new connect.CfnContactFlow(this, 'ChatEscalationFlow', {
      instanceArn: connectInstanceArn,
      name: `${prefix}-chat-escalation`,
      type: 'CONTACT_FLOW',
      description: 'Chat escalation flow: transfer web-chat customers to the human queue',
      content: cdk.Fn.sub(chatEscalationFlowTemplate, {
        EscalationQueueArn: escalationQueueArnForFlow.valueAsString,
        AgentWhisperFlowArn: agentWhisperFlow.attrContactFlowArn,
      }),
    });

    // StartChatContact wants bare IDs (the last ARN path segment), not ARNs.
    // instance ARN:      arn:aws:connect:<r>:<a>:instance/<instanceId>
    // contact flow ARN:  arn:aws:connect:<r>:<a>:instance/<instanceId>/contact-flow/<flowId>
    const connectInstanceId = cdk.Fn.select(1, cdk.Fn.split('/', connectInstanceArn));
    const chatEscalationFlowId = cdk.Fn.select(
      3,
      cdk.Fn.split('/', chatEscalationFlow.attrContactFlowArn),
    );

    // -----------------------------------------------------------------------
    // 3. ChatApiLambda (FastAPI + Lambda Web Adapter, response streaming).
    //    Like RagHandler it loads the ~877 MB vector cache on cold start, so it
    //    gets the same generous memory/ephemeral sizing. The LWA serves uvicorn
    //    (handler = run.sh) and streams SSE back through the Function URL.
    // -----------------------------------------------------------------------
    const chatRole = this.makeLambdaRole('ChatRole', `${prefix}-chat-role`, permissionBoundary);
    const chatFn = new lambda.Function(this, 'ChatApiLambda', {
      functionName: `${prefix}-chat-api`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'run.sh',
      code: lambda.Code.fromAsset('..', {
        exclude: ['infra', 'tests', 'aidlc-docs', '.git', '.venv', 'frontend', 'chat-ui'],
      }),
      layers: [pythonDepsLayer, lwaLayer],
      timeout: cdk.Duration.seconds(60),
      memorySize: 4096,
      ephemeralStorageSize: cdk.Size.mebibytes(1536),
      reservedConcurrentExecutions: 3,
      role: chatRole,
      environment: {
        VECTOR_STORE_TABLE_NAME: vectorStoreTableName,
        CUSTOMER_HISTORY_TABLE_NAME: customerHistoryTableName,
        CRAWL_CONTENT_BUCKET: crawlBucketName,
        POWERTOOLS_SERVICE_NAME: 'u-08-chat-api',
        LOG_LEVEL: 'INFO',
        // Lambda Web Adapter configuration.
        AWS_LAMBDA_EXEC_WRAPPER: '/opt/bootstrap',
        AWS_LWA_INVOKE_MODE: 'response_stream',
        AWS_LWA_PORT: '8080',
        // App configuration.
        DEMO_API_KEY: demoKeyRef,
        CHAT_CORS_ORIGINS: '*',
        // Human escalation (POST /escalate → connect:StartChatContact,
        // POST /escalate/cancel → connect:StopContact).
        CONNECT_INSTANCE_ID: connectInstanceId,
        CHAT_ESCALATION_FLOW_ID: chatEscalationFlowId,
      },
      logRetention: logs.RetentionDays.THREE_MONTHS,
    });
    // {{resolve}} dynamic references do not create an implicit dependency.
    chatFn.node.addDependency(demoKey);

    // IAM (mirrors RagHandler): VectorStore read, vector-cache S3 read +
    // ListBucket, CustomerHistory read/write, Bedrock embed + answer, Comprehend.
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'VectorStoreRead',
        effect: iam.Effect.ALLOW,
        actions: ['dynamodb:GetItem', 'dynamodb:BatchGetItem', 'dynamodb:Query', 'dynamodb:Scan'],
        resources: [vectorStoreArn, `${vectorStoreArn}/index/*`],
      }),
    );
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'VectorCacheRead',
        effect: iam.Effect.ALLOW,
        actions: ['s3:GetObject'],
        resources: [`${crawlBucketArn}/vector-cache/*`],
      }),
    );
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'VectorCacheListPrefix',
        effect: iam.Effect.ALLOW,
        actions: ['s3:ListBucket'],
        resources: [crawlBucketArn],
        conditions: { StringLike: { 's3:prefix': ['vector-cache/*'] } },
      }),
    );
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'CustomerHistoryReadWrite',
        effect: iam.Effect.ALLOW,
        actions: ['dynamodb:GetItem', 'dynamodb:Query', 'dynamodb:PutItem'],
        resources: [customerHistoryArn, `${customerHistoryArn}/index/*`],
      }),
    );
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'BedrockEmbedAndAnswer',
        effect: iam.Effect.ALLOW,
        actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
        resources: [
          `arn:aws:bedrock:${this.region}::foundation-model/amazon.titan-embed-text-v2:0`,
          `arn:aws:bedrock:${this.region}::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0`,
          'arn:aws:bedrock:ap-northeast-3::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0',
          `arn:aws:bedrock:${this.region}:${account}:inference-profile/jp.anthropic.claude-haiku-4-5-20251001-v1:0`,
        ],
      }),
    );
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ComprehendDetectPii',
        effect: iam.Effect.ALLOW,
        actions: ['comprehend:DetectPiiEntities'],
        resources: ['*'],
      }),
    );
    // Human escalation: StartChatContact requires the instance, the flow, and
    // the contact/* pattern (AWS resource-level policy example for chat).
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ConnectStartChatEscalation',
        effect: iam.Effect.ALLOW,
        actions: ['connect:StartChatContact'],
        resources: [
          connectInstanceArn,
          chatEscalationFlow.attrContactFlowArn,
          `${connectInstanceArn}/contact/*`,
        ],
      }),
    );
    // POST /escalate/cancel stops a hand-off chat the browser could not join,
    // after reading its attributes to check the caller started it.
    // (These actions must also be allowed by the shared permission boundary.)
    chatRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ConnectStopChatEscalation',
        effect: iam.Effect.ALLOW,
        actions: ['connect:GetContactAttributes', 'connect:StopContact'],
        resources: [`${connectInstanceArn}/contact/*`],
      }),
    );
    cmk.grantEncryptDecrypt(chatRole);

    // -----------------------------------------------------------------------
    // 4. Function URL with response streaming (no IAM auth; demo-key gated).
    // -----------------------------------------------------------------------
    const fnUrl = chatFn.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.NONE,
      invokeMode: lambda.InvokeMode.RESPONSE_STREAM,
      cors: {
        allowedOrigins: ['*'],
        allowedMethods: [lambda.HttpMethod.POST, lambda.HttpMethod.GET],
        allowedHeaders: ['content-type', 'x-demo-key', 'authorization'],
      },
    });

    // -----------------------------------------------------------------------
    // 5. Hosted chat page: S3 + CloudFront, sign-in with Cognito.
    // -----------------------------------------------------------------------
    const webBucket = new s3.Bucket(this, 'ChatWebBucket', {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });
    const userPool = new cognito.UserPool(this, 'ChatUserPool', {
      userPoolName: `${prefix}-chat`,
      selfSignUpEnabled: false,
      signInAliases: { email: true },
      mfa: cognito.Mfa.REQUIRED,
      mfaSecondFactor: { sms: false, otp: true },
      passwordPolicy: {
        minLength: 12,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: true,
      },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    const userPoolDomain = userPool.addDomain('ChatUserPoolDomain', {
      cognitoDomain: { domainPrefix: `${prefix}-chat-${account}` },
    });
    const authHost = `${userPoolDomain.domainName}.auth.${this.region}.amazoncognito.com`;

    const distribution = new cloudfront.Distribution(this, 'ChatWebDistribution', {
      comment: `${prefix} chat page`,
      defaultRootObject: 'index.html',
      priceClass: cloudfront.PriceClass.PRICE_CLASS_200,
      defaultBehavior: {
        origin: origins.S3BucketOrigin.withOriginAccessControl(webBucket),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        responseHeadersPolicy: new cloudfront.ResponseHeadersPolicy(this, 'ChatWebHeaders', {
          securityHeadersBehavior: {
            // Scripts only from the page itself: an injected script cannot run
            // and read the tokens. Requests only to the chat API, Cognito and
            // the Connect operator chat (participant API + its websocket).
            contentSecurityPolicy: {
              contentSecurityPolicy: [
                "default-src 'self'",
                "script-src 'self'",
                "style-src 'self' 'unsafe-inline'",
                "img-src 'self' data:",
                [
                  "connect-src 'self'",
                  // Any Function URL in the region, not this one's own: the
                  // Lambda refers to the user pool client, which refers to
                  // this distribution, so naming the URL here would make a
                  // dependency cycle.
                  `https://*.lambda-url.${this.region}.on.aws`,
                  `https://${authHost}`,
                  `https://participant.connect.${this.region}.amazonaws.com`,
                  `wss://*.transport.connect.${this.region}.amazonaws.com`,
                ].join(' '),
                "object-src 'none'",
                "base-uri 'self'",
                "form-action 'self'",
                "frame-ancestors 'none'",
              ].join('; '),
              override: true,
            },
            contentTypeOptions: { override: true },
            frameOptions: { frameOption: cloudfront.HeadersFrameOption.DENY, override: true },
            referrerPolicy: {
              referrerPolicy: cloudfront.HeadersReferrerPolicy.STRICT_ORIGIN_WHEN_CROSS_ORIGIN,
              override: true,
            },
            strictTransportSecurity: {
              accessControlMaxAge: cdk.Duration.days(365),
              includeSubdomains: true,
              override: true,
            },
          },
        }),
      },
    });
    const webUrl = `https://${distribution.distributionDomainName}/`;

    const userPoolClient = userPool.addClient('ChatWebClient', {
      userPoolClientName: `${prefix}-chat-web`,
      generateSecret: false,
      authFlows: { userSrp: true },
      oAuth: {
        flows: { authorizationCodeGrant: true },
        // COGNITO_ADMIN (aws.cognito.signin.user.admin) lets the API check
        // the access token with GetUser.
        scopes: [
          cognito.OAuthScope.OPENID,
          cognito.OAuthScope.EMAIL,
          cognito.OAuthScope.COGNITO_ADMIN,
        ],
        callbackUrls: [webUrl],
        logoutUrls: [webUrl],
      },
      supportedIdentityProviders: [cognito.UserPoolClientIdentityProvider.COGNITO],
      accessTokenValidity: cdk.Duration.minutes(60),
      idTokenValidity: cdk.Duration.minutes(60),
      refreshTokenValidity: cdk.Duration.days(30),
      // The first sign-in changes the password and registers the
      // authenticator app in one session; the 3-minute default ran out
      // mid-way and silently dropped the new password. 15 is the maximum.
      authSessionValidity: cdk.Duration.minutes(15),
      preventUserExistenceErrors: true,
      enableTokenRevocation: true,
    });
    chatFn.addEnvironment('CHAT_USER_POOL_ID', userPool.userPoolId);
    chatFn.addEnvironment('CHAT_USER_POOL_CLIENT_ID', userPoolClient.userPoolClientId);

    // The page is built by CI (`npm run build:hosted` in chat-ui) before this
    // stack deploys; a plain synth (local) skips the upload. The deploy passes
    // --context requireChatPage=true, so a missing build fails it instead of
    // shipping an empty site.
    const hostedBuild = path.resolve('..', 'chat-ui', 'dist-hosted');
    const pageBuilt = fs.existsSync(path.join(hostedBuild, 'index.html'));
    if (!pageBuilt && this.node.tryGetContext('requireChatPage') === 'true') {
      throw new Error('chat-ui/dist-hosted is missing: run `npm run build:hosted` in chat-ui');
    }
    if (pageBuilt) {
      new s3deploy.BucketDeployment(this, 'ChatWebDeployment', {
        destinationBucket: webBucket,
        sources: [
          s3deploy.Source.asset(hostedBuild),
          s3deploy.Source.jsonData('config.json', {
            chatEndpoint: fnUrl.url,
            authDomain: authHost,
            clientId: userPoolClient.userPoolClientId,
          }),
        ],
        distribution,
        distributionPaths: ['/*'],
      });
    } else {
      cdk.Annotations.of(this).addWarningV2(
        'chat:hosted-page-not-built',
        'chat-ui/dist-hosted is missing (run `npm run build:hosted` in chat-ui): ' +
          'the hosted chat page is not uploaded.',
      );
    }

    // -----------------------------------------------------------------------
    // 6. Outputs.
    // -----------------------------------------------------------------------
    new cdk.CfnOutput(this, 'ChatApiUrl', { value: fnUrl.url });
    new cdk.CfnOutput(this, 'ChatDemoKeySecretArn', { value: demoKey.secretArn });
    new cdk.CfnOutput(this, 'ChatWebUrl', { value: webUrl });
    new cdk.CfnOutput(this, 'ChatUserPoolId', { value: userPool.userPoolId });
    new cdk.CfnOutput(this, 'ChatEscalationFlowArn', {
      value: chatEscalationFlow.attrContactFlowArn,
    });
    new ssm.StringParameter(this, 'PChatApiUrl', {
      parameterName: `${base}/chat/api-url`,
      stringValue: fnUrl.url,
    });
  }

  private makeLambdaRole(
    id: string,
    roleName: string,
    permissionBoundary: iam.IManagedPolicy,
  ): iam.Role {
    return new iam.Role(this, id, {
      roleName,
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
      permissionsBoundary: permissionBoundary,
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('service-role/AWSLambdaBasicExecutionRole'),
      ],
    });
  }
}
