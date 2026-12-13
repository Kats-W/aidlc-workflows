# Amazon Connect Setup Guide

Post-CDK steps required to complete the au Jibun Bank AI Agent contact flow setup.

## What CDK provisions automatically

| Resource | Stack | Name |
|---|---|---|
| Connect instance | SharedInfraStack | `au-jibun-bank-{env}` |
| Hours of operation (24/7 JST) | SharedInfraStack | `au-jibun-bank-{env}-24x7` |
| Escalation queue | SharedInfraStack | `au-jibun-bank-{env}-escalation` |
| AI contact flow | OmnichannelStack | `au-jibun-bank-{env}-ai-agent` |
| Lambda invoke permissions | ConversationStack | (resource policies on each function) |

All ARNs are published to SSM Parameter Store under `/au-jibun-bank/{env}/`.

---

## Manual steps (Connect admin console)

### 1. Claim a phone number

1. Open the Connect instance in the AWS console → **Phone numbers → Manage**.
2. Claim a DID (direct inward dial) or toll-free number in the `ap-northeast-1` region.
3. Assign the number to the **`au-jibun-bank-{env}-ai-agent`** contact flow.

### 2. Assign the escalation routing profile to agents

The `SharedInfra` stack creates the routing profile
**`au-jibun-bank-{env}-escalation-agents`**, which serves the
**`au-jibun-bank-{env}-escalation`** queue for both voice and chat (VOICE 1,
CHAT 2 concurrent). Connect users are not managed by CDK, so an agent must be
assigned to it; until then, escalated calls and web chats wait in the queue
with no one to take them.

1. In Connect → **Users → User management**, open each agent who handles escalations.
2. Set **Routing profile** to `au-jibun-bank-{env}-escalation-agents` and save.
   - CLI equivalent: `aws connect update-user-routing-profile --instance-id <id> --user-id <user-id> --routing-profile-id <profile-id>`
3. Check: **Routing → Routing profiles → `au-jibun-bank-{env}-escalation-agents`** lists the agent.
4. To take web chats, the agent sets their status to **Available** in the CCP.
   On accepting a hand-off chat the agent sees the AI chat summary
   (marked as AI-generated from the customer's input, identity not verified).
   It is an agent whisper (flow `au-jibun-bank-{env}-chat-handoff-agent-whisper`):
   the customer does not see it, and Connect does not keep whispers in the chat
   transcript.

#### Operator rule: hand-off chats with no customer

A web chat hand-off can reach an agent after the customer has already gone.
The browser stops the contact when it gives up or the tab closes, but it
cannot when it never received the contact id. Examples: the response to its
hand-off request was lost twice, or the tab closed while waiting for it.
Such a chat arrives looking normal, so the agent handles it as follows:

1. On accepting the chat, read the summary, then greet the customer
   (for example 「お待たせいたしました。担当の〇〇です。」).
2. Watch for a customer reply or typing. The chat window also shows a
   "customer left" event when the customer disconnects.
3. If the customer has left, or there is no reply **3 minutes** after the
   greeting, send a closing message (for example 「ご応答がないため、
   このチャットを終了いたします。改めてお問い合わせください。」) and
   **end the chat**.
4. Report it to the supervisor with your agent name and the time you
   accepted the chat. Do not act on the summary alone: it is unverified
   customer input.

Nothing in this setup records the outcome automatically: there is no contact
category or disposition code for it yet, so the agent's report is the record.
To look into a report, the supervisor finds the contact in the Connect
admin website under **Analytics and optimization → Contact search**
(needs a security profile with Contact search access). Filter by the agent
and channel **Chat**, with a time range starting at least an hour before the
reported time: the search goes by when the contact started, and a hand-off
can wait in the queue before an agent accepts it. An agent can hold two chats
at once, so pick the candidate whose contact attributes show
`channel = web-chat` and whose disconnect time matches the report, then read
its contact ID. Then search the chat API Lambda's CloudWatch
Logs (log group `/aws/lambda/au-jibun-bank-{env}-chat-api`) for that ID. The
`escalated to human chat` entry shows when the hand-off was started. The
browser's own time-outs are not logged on the server. A growing number of
such reports means hand-off responses are being lost on the way to browsers.

### 3. Associate Lambda functions

Connect must be granted access to each Lambda before the contact flow can invoke them.

In the Connect console → **Contact flows → AWS Lambda**, add each function:

- `au-jibun-bank-{env}-rag-handler`
- `au-jibun-bank-{env}-escalation`
- `au-jibun-bank-{env}-personalizer`
- `au-jibun-bank-{env}-csat-handler`
- `au-jibun-bank-{env}-channel-switch`

> The CDK already adds resource-based policies (`lambda:InvokeFunction` for
> `connect.amazonaws.com`). The console step registers the functions in the
> Connect instance's allowed list, which is a separate control.

### 4. Associate the Lex bot (future — when Lex ja-JP is available in ap-northeast-1)

The current contact flow does not include a Lex `GetCustomerInput` block because
Lex v2 Japanese locale (`ja-JP`) is not yet available in `ap-northeast-1`. When it
becomes available:

1. Update the Lex bot locale in SharedInfraStack from `en_US` to `ja-JP`.
2. Create a `CfnBotAlias` resource and export its ARN to SSM.
3. Insert a `GetCustomerInput` block (with the Lex bot alias ARN) into the
   OmnichannelStack contact flow, before each `InvokeRag` invocation.
4. Update the RAG Lambda to read the customer's utterance from
   `$.Lex.InputTranscript` in the Connect event.

### 5. CSAT post-contact survey

To collect CSAT scores after each call:

1. Create a separate **Post-call survey** contact flow that invokes
   `au-jibun-bank-{env}-csat-handler`.
2. In the main `au-jibun-bank-{env}-ai-agent` flow, add a
   **Set disconnect flow** block pointing to the survey flow.

---

## Verifying the deployment

```bash
# Get the contact flow ARN
aws ssm get-parameter \
  --name /au-jibun-bank/dev/connect/ai-contact-flow-arn \
  --query Parameter.Value --output text

# Confirm Lambda functions are accessible from Connect
aws connect list-lambda-functions \
  --instance-id $(aws ssm get-parameter \
    --name /au-jibun-bank/dev/connect/instance-id \
    --query Parameter.Value --output text) \
  --query 'LambdaFunctions'
```

## End-to-end test checklist

- [ ] Call the claimed phone number → hear welcome message in Japanese
- [ ] Speak a question → RAG Lambda invoked → answer spoken back
- [ ] Speak out-of-scope query → escalation Lambda invoked → transfer to queue
- [ ] Agent receives escalated call with session summary in contact attributes
- [ ] CSAT survey plays after disconnect
- [ ] CloudWatch alarms remain in OK state for 5 minutes of testing
