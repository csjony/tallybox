<div align="center">

# Tallybox

**Receipt photos to expense records on AWS: Lambda, S3, DynamoDB and Claude on Amazon Bedrock, all in Terraform.**

<p><a href="https://csjony.github.io/tallybox/"><img alt="Review the receipts" src="https://img.shields.io/badge/Review%20the%20receipts-see%20it%20run-1e293b?style=for-the-badge"></a></p>

<p><a href="https://github.com/csjony/tallybox/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/csjony/tallybox/actions/workflows/ci.yml/badge.svg"></a>
<a href="https://github.com/csjony/tallybox/actions/workflows/pages.yml"><img alt="Demo site build" src="https://github.com/csjony/tallybox/actions/workflows/pages.yml/badge.svg"></a><br>
<img alt="Python 3.13" src="https://img.shields.io/badge/Python%203.13-3776AB?style=flat-square&logo=python&logoColor=white">
<img alt="AWS Lambda" src="https://img.shields.io/badge/AWS%20Lambda-FF9900?style=flat-square">
<img alt="DynamoDB" src="https://img.shields.io/badge/DynamoDB-4053D6?style=flat-square">
<img alt="Amazon Bedrock" src="https://img.shields.io/badge/Amazon%20Bedrock-01A88D?style=flat-square">
<img alt="Terraform" src="https://img.shields.io/badge/Terraform-844FBA?style=flat-square&logo=terraform&logoColor=white">
<img alt="moto" src="https://img.shields.io/badge/moto-6E6E6E?style=flat-square">
<img alt="license MIT" src="https://img.shields.io/badge/license%20MIT-64748b?style=flat-square"></p>

</div>

> Portfolio project, built with AI-assisted engineering. It has not been deployed to a production account; the Terraform is validated and linted in CI.

![Tallybox walkthrough: a misread receipt, the printed total used to fix it, the approved stamp and the next receipt](docs/walkthrough.gif)

The demo is the review desk: CI runs the real pipeline on in-memory AWS (moto) with twelve made-up receipts, each S3 event delivered twice, and you check the four it wasn't sure of beside the paper they came from.

## For reviewers

**What it shows, in 30 seconds**

- Event-driven AWS done carefully: an event that comes twice, a Lambda that dies halfway and a Spot instance taken away mid-zip each leave one record per receipt, through leases and conditional writes in a single-table DynamoDB design.
- Using an LLM for extraction with checks around it: plain rules decide when a person must look.
- Batch work on EC2 Spot through SQS, with CloudTrail, CloudWatch alarms and KMS.
- All infrastructure in Terraform, and tests on moto.

**Code worth reading**

| File | Why |
| --- | --- |
| [`src/tallybox/process.py`](src/tallybox/process.py) | The pipeline step, safe to run twice for one upload |
| [`src/tallybox/worker.py`](src/tallybox/worker.py) | The Spot worker: an interrupted zip starts over and adds nothing twice |
| [`src/tallybox/extract.py`](src/tallybox/extract.py) | Reading a receipt with Claude on Bedrock and checking the result |
| [`src/tallybox/store.py`](src/tallybox/store.py) | Single-table DynamoDB with optimistic locking |
| [`infra/terraform/lambda.tf`](infra/terraform/lambda.tf) | Lambda, permissions and the S3 trigger |
| [`tests/test_process.py`](tests/test_process.py) | Tests on moto |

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

[extract.py](src/tallybox/extract.py) sends the image to Claude through `AnthropicBedrockMantle` (Claude in Amazon Bedrock, signed with the Lambda's IAM role, no keys) and asks for a JSON schema generated from the Pydantic model, so the reply always parses. Before that, [images.py](src/tallybox/images.py) turns phone photos upright and scales down the ones over the model's limits. The model is told to leave unreadable fields empty rather than guess. Then [models.py](src/tallybox/models.py) runs checks that don't trust the model:

- confidence under the threshold (0.8 by default)
- merchant, date, total or currency missing
- total not positive, or tax larger than the total
- date in the future
- line items that add up to neither the total nor the total less tax
- the same shop, day and total as another receipt (the same paper photographed twice)

Any reason sends the receipt to `NEEDS_REVIEW` with the reasons listed, so the reviewer sees why. A reviewer can override a doubt but not leave a gap: a receipt without a date or a currency can't be approved, because it can't be added up. If the model declines, the client retries on a fallback model (the SDK's refusal middleware); if that also declines, or the reply is cut off, the receipt goes to review instead of being guessed. Files that aren't JPEG, PNG, WebP or GIF are rejected by their magic bytes before any model call.

### Reliability

- **Duplicate events.** S3 can deliver an event twice. Processing first claims the object with a conditional write on its ETag, so the second delivery does nothing, while a real re-upload (new ETag) is read again. What a person has reviewed is never read over.
- **Retries.** If Bedrock throttles or fails, the claim is released and the event is retried twice, then lands in a dead-letter queue with an alarm. The claim is a lease, so when the Lambda itself dies or times out, and nobody is left to release it, the retry takes over once it has run out.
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

A zip of receipts can be gigabytes and take longer than Lambda's 15 minutes to unpack, so it goes to an SQS queue read by EC2 instances in an Auto Scaling group. The group stays at zero, a CloudWatch alarm on queue depth starts workers (Spot, Graviton) and only ever adds them, and it scales back to zero after 15 idle minutes. Each worker ([worker.py](src/tallybox/worker.py)):

- refuses zips with too many files or too much uncompressed data, and skips entries that are too big or compress suspiciously well (zip bombs)
- checks each file is really an image, then writes it to `receipts/`, where the normal Lambda reads it, so there is one extraction path
- keeps the SQS message invisible while it works; on SIGTERM (scale-in or Spot interruption) it stops between two files and puts the zip back in the queue at once
- gives each file an id made from the import and its place in the zip, so the worker that starts over adds nothing twice

Instances have no SSH key and no inbound ports (Session Manager only), require IMDSv2, use encrypted disks, and run the worker as a locked-down systemd service.

### Security and audit

- Receipts and records encrypted with a customer-managed KMS key; the bucket blocks public access and refuses non-TLS requests.
- Each Lambda and the workers have their own least-privilege IAM role.
- **CloudTrail** records management events in every region plus every read and write of a receipt image, with log file validation, archived to Glacier after 90 days. Metric filters alarm on root account use, repeated access-denied calls, bucket policy or public access changes, and KMS keys being disabled.
- API Gateway throttling and access logs; Cognito sign-in with e-mail, by invitation unless `open_sign_up = true`, since every upload costs a model call.
- Alarms go to an SNS topic under its own KMS key: with the AWS-managed one CloudWatch can't publish, and alarms fire unheard.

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
| GET | `/imports/{id}` | how it went: files added, and the ones left out with the reason |

## Run the tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock && pip install --no-deps -e .
make lint test      # ruff, mypy --strict, tests against moto (S3, DynamoDB, SQS) and a fake model that
                    # refuses the schemas the real API refuses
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
  images.py         photos turned upright, scaled down, damaged ones refused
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
