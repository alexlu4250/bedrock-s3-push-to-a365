# bedrock-s3-push-to-a365

AWS Lambda triggered by an S3 `ObjectCreated` event. Reads a Bedrock Agent
trace file from S3 and POSTs the bytes verbatim to the Azure Function
`/api/transform` endpoint, which converts it to OTLP and forwards to
Agent 365 Observability.

```
S3 PutObject  ──▶  S3 Event Notification  ──▶  Lambda (this project)
                                                  │
                                                  ▼
                              HTTPS POST  ──▶  Azure Function /api/transform
                                                  │
                                                  ▼
                                              Agent 365 /traces
```

## Expected S3 key layout

```
s3://<bucket>/agent_id=<id>/version=<ver>/year=YYYY/month=MM/day=DD/<file>.json[l]
```

`agent_id` and `version` are extracted from the key and forwarded as
`agentName` / (optional) `agentName` suffix. The mapping from
`agent_id` → A365 `a365AgentId` (GUID) comes from the
`AGENT_ID_MAP_JSON` env var.

## Required environment variables

| Variable | Example | Purpose |
|---|---|---|
| `AZ_FUNCTION_BASE_URL` | `https://func-bedrock-a365-15031.azurewebsites.net/api` | Azure Function host + `/api`. |
| `AZ_FUNCTION_KEY` | `xxxxxxx...` | Function-level key (`?code=...`). Store in Secrets Manager for prod. |
| `A365_TENANT_ID` | `badf1f56-284d-4dc5-ac59-0dd53900e743` | A365 tenant GUID. |
| `AGENT_ID_MAP_JSON` | `{"support-bot":"a2ea8f0d-588d-41f1-889e-3c0042f73ddb"}` | bedrock `agent_id` → A365 `a365AgentId` GUID. |
| `DEFAULT_A365_AGENT_ID` *(optional)* | `a2ea8f0d-…` | Fallback when `agent_id` not in the map. If unset, those objects are skipped. |
| `HTTP_TIMEOUT_SECONDS` *(optional)* | `60` | POST timeout. Default 60. |

## IAM

Execution role needs:

```jsonc
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Action": ["s3:GetObject"],   "Resource": "arn:aws:s3:::<bucket>/*" },
    { "Effect": "Allow", "Action": ["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"], "Resource": "*" }
  ]
}
```

If you put `AZ_FUNCTION_KEY` in Secrets Manager, also grant
`secretsmanager:GetSecretValue` on that secret.

## Deploy with SAM

```powershell
cd C:\src\Bedrock\bedrock-s3-push-to-a365
sam build
sam deploy --guided `
  --parameter-overrides `
    BucketName=your-bedrock-agent-traces-bucket `
    AzFunctionBaseUrl=https://func-bedrock-a365-15031.azurewebsites.net/api `
    AzFunctionKey=<host-key> `
    A365TenantId=badf1f56-284d-4dc5-ac59-0dd53900e743 `
    AgentIdMapJson='{"support-bot":"a2ea8f0d-588d-41f1-889e-3c0042f73ddb"}'
```

The template wires the S3 `ObjectCreated:*` notification to the function
for the prefix `agent_id=` (so non-trace objects in the same bucket are
ignored).

## Local test

Run the handler against a synthetic S3 event (no AWS calls needed if you
mock `boto3.client("s3").get_object`):

```powershell
cd C:\src\Bedrock\bedrock-s3-push-to-a365
python -m pip install -r requirements.txt
python -m src.lambda_function samples\s3-put-event.json
```

## Retries & DLQ

Lambda retries S3 invocations twice automatically. Attach an SQS DLQ
when wiring up production so anything still failing after retries is
captured for replay.
