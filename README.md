# Tallybox

Tallybox turns photos of receipts into expense records. Someone snaps a receipt, the app uploads it straight to S3, Claude on Amazon Bedrock reads the merchant, date, amounts, tax and line items, plain checks decide whether a person needs to look, and the record lands in DynamoDB ready for a monthly report. A zip of hundreds of receipts goes through EC2 workers instead, because unpacking it can outlast a Lambda.

- **AWS:** Lambda (Python 3.13, arm64), API Gateway HTTP API with a Cognito JWT authorizer, S3, DynamoDB (single-table), Claude in Amazon Bedrock, SQS, EC2 Auto Scaling (Spot), CloudTrail, CloudWatch, KMS, SNS
- **Infrastructure as code:** Terraform, all of it
- **Code:** Python, Pydantic, the Anthropic SDK's Bedrock client, tested with moto

> Portfolio project, built with AI-assisted engineering. It has not been deployed to a production account; the Terraform is validated and linted in CI.

**[Review the receipts yourself](https://csjony.github.io/tallybox/)**: CI runs the real pipeline (upload, the S3 event delivered twice, extraction, checks, DynamoDB records, a correction with optimistic locking, the monthly report) on in-memory AWS (moto) with twelve made-up receipts, and publishes them as a review queue. Open a receipt to see the photo next to what Claude read, the checks that flagged it and everything that happened to it; fix a misread total and watch the checks pass and the report update; save again from a "second tab" to get the 412 the API would send. The page proves on load that its copy of the checks gives the same answers as the Python code on every reading CI ran.

| A receipt waiting for a person | The monthly report |
|---|---|
| [![The review queue with a misread receipt](https://csjony.github.io/tallybox/shots/review.png)](https://csjony.github.io/tallybox/) | [![Totals per category from checked receipts](https://csjony.github.io/tallybox/shots/report.png)](https://csjony.github.io/tallybox/#report) |

## How it works

```
 app ──POST /receipts──► API Lambda ──► presigned POST (size and type enforced by S3)
  │                                       │
  └──────────── image ───────────────────►S3 receipts/<user>/<id>.jpg
                                          │ ObjectCreated
                                          ▼
                              extract Lambda ──► Claude on Bedrock (structured output)
                                          │        │ refusal → retries on a fallback model
                                          ▼        ▼
                                   checks: confidence, missing fields, tax > total,
                                   date in the future, line items vs total
                                          │
                                          ▼
                         DynamoDB  EXTRACTED / NEEDS_REVIEW / FAILED
                                          ▲
 app ──PATCH /receipts/{id} (If-Match)────┘  a person confirms or corrects → REVIEWED

 app ──POST /imports──► zip to S3 imports/ ──► SQS ──► EC2 workers (0 to 3, Spot)
                                                        unzip, check, write each image to receipts/
```

### Reading receipts

[extract.py](src/tallybox/extract.py) sends the image to Claude through `AnthropicBedrockMantle` (Claude in Amazon Bedrock, signed with the Lambda's IAM role, no keys) and asks for a JSON schema generated from the Pydantic model, so the reply always parses. The model is told to leave unreadable fields empty rather than guess. Then [models.py](src/tallybox/models.py) runs checks that don't trust the model:

- confidence under the threshold (0.8 by default)
- merchant, date, total or currency missing
- total not positive, or tax larger than the total
- date in the future
- line items that add up to neither the total nor the total less tax

Any reason sends the receipt to `NEEDS_REVIEW` with the reasons listed, so the reviewer sees why. If the model declines, the client retries on a fallback model (the SDK's refusal middleware); if that also declines, or the reply is cut off, the receipt goes to review instead of being guessed. Files that aren't JPEG, PNG, WebP or GIF are rejected by their magic bytes before any model call.

### Reliability

- **Duplicate events.** S3 can deliver an event twice. Processing first claims the object with a conditional write on its ETag, so the second delivery does nothing, while a real re-upload (new ETag) is read again.
- **Retries.** If Bedrock throttles or fails, the claim is released and the event is retried twice, then lands in a dead-letter queue with an alarm.
- **Bedrock quota.** Reserved concurrency on the extract Lambda caps parallel model calls, and a throttling alarm shows when uploads are waiting.
- **Lost updates.** Corrections need `If-Match` with the record's version; DynamoDB rejects a stale version with a conditional check, and the API returns `409`.
- **Abandoned uploads.** A receipt slot created for an upload that never arrives expires through DynamoDB TTL.

### DynamoDB design

One table, two access patterns:

| Item | PK | SK | GSI1PK | GSI1SK |
|---|---|---|---|---|
| Receipt | `USER#<sub>` | `RECEIPT#<id>` | `USER#<sub>#MONTH#2027-01` | `2027-01-04#<id>` |
| Import job | `USER#<sub>` | `IMPORT#<id>` | | |

Receipt ids start with a UTC timestamp, so a user's receipts sort by time on the primary key; GSI1 lists a month by purchase date and feeds the report. Every update escapes attribute names, since words like `total` and `status` are reserved.

### Bulk imports on EC2

A zip of receipts can be gigabytes and take longer than Lambda's 15 minutes to unpack, so it goes to an SQS queue read by EC2 instances in an Auto Scaling group. The group stays at zero, a CloudWatch alarm on queue depth starts workers (Spot, Graviton), and it scales back to zero after 15 idle minutes. Each worker ([worker.py](src/tallybox/worker.py)):

- refuses zips with too many files or too much uncompressed data, and skips entries that are too big or compress suspiciously well (zip bombs)
- checks each file is really an image, then writes it to `receipts/`, where the normal Lambda reads it, so there is one extraction path
- keeps the SQS message invisible while it works, and stops cleanly on SIGTERM (scale-in or Spot interruption), so an interrupted zip goes back to the queue

Instances have no SSH key and no inbound ports (Session Manager only), require IMDSv2, use encrypted disks, and run the worker as a locked-down systemd service.

### Security and audit

- Receipts and records encrypted with a customer-managed KMS key; the bucket blocks public access and refuses non-TLS requests.
- Each Lambda and the workers have their own least-privilege IAM role.
- **CloudTrail** records management events in every region plus every read and write of a receipt image, with log file validation, archived to Glacier after 90 days. Metric filters alarm on root account use, repeated access-denied calls, bucket policy or public access changes, and KMS keys being disabled.
- API Gateway throttling and access logs; Cognito sign-in with e-mail.

## API

All routes need a Cognito ID token (`Authorization: Bearer …`).

| Method | Path | |
|---|---|---|
| POST | `/receipts` | `{"content_type": "image/jpeg"}` → receipt id and a presigned POST |
| GET | `/receipts?month=2027-01` | the month's receipts |
| GET | `/receipts/{id}` | one receipt, with a 60-second link to the image and an `ETag` |
| PATCH | `/receipts/{id}` | corrections, with `If-Match: "<version>"` |
| GET | `/reports/2027-01` | totals per currency and category, and counts by status |
| POST | `/imports` | presigned POST for a zip of receipts |

## Run the tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
make lint test      # ruff, mypy --strict, 31 tests against moto (S3, DynamoDB, SQS) and a fake model
```

## Deploy

Needs Terraform 1.9+, AWS credentials, and access to Claude in Amazon Bedrock in your region.

```bash
make package                       # dist/lambda.zip and the worker wheel
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # region, alert e-mail, web origin
terraform init && terraform apply
```

The model is a variable (`bedrock_model`, default `anthropic.claude-opus-5-5`, with `anthropic.claude-opus-4-8` as the fallback). Outputs give the API URL and the Cognito pool and client ids for the app.

## Layout

```
src/tallybox/
  models.py         extraction schema, corrections, review checks
  extract.py        Claude on Bedrock call and outcome
  store.py          DynamoDB access
  process.py        one upload to one record (idempotent)
  handlers/api.py   HTTP API
  handlers/on_upload.py  S3 → extraction
  worker.py         EC2 bulk import worker
infra/terraform/    storage, Lambdas, API and Cognito, workers, CloudTrail, alarms
scripts/package.sh  builds the Lambda zip and worker wheel
tests/
```

## License

MIT
