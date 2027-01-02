locals {
  lambda_env = {
    TALLYBOX_TABLE          = aws_dynamodb_table.receipts.name
    TALLYBOX_BUCKET         = aws_s3_bucket.receipts.id
    TALLYBOX_MODEL          = var.bedrock_model
    TALLYBOX_FALLBACK_MODEL = var.bedrock_fallback_model
  }
  lambda_hash = filebase64sha256(var.lambda_package)
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ---------- extraction: S3 upload -> Claude on Bedrock -> DynamoDB ----------

resource "aws_iam_role" "extract" {
  name               = "${var.name}-extract"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "extract" {
  statement {
    sid       = "ReadReceipts"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.receipts.arn}/receipts/*"]
  }
  statement {
    sid       = "WriteRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.receipts.arn, "${aws_dynamodb_table.receipts.arn}/index/GSI1"]
  }
  statement {
    sid       = "UseDataKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.data.arn]
  }
  statement {
    # Claude in Amazon Bedrock (bedrock-mantle endpoint). Narrow this to the two model ARNs
    # listed for your account in the Bedrock console once model access is granted.
    sid       = "CallClaude"
    actions   = ["bedrock-mantle:CreateInference"]
    resources = ["*"]
  }
  statement {
    sid       = "DeadLetter"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.extract_dlq.arn]
  }
}

resource "aws_iam_role_policy" "extract" {
  role   = aws_iam_role.extract.id
  policy = data.aws_iam_policy_document.extract.json
}

resource "aws_iam_role_policy_attachment" "extract_logs" {
  role       = aws_iam_role.extract.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_cloudwatch_log_group" "extract" {
  name              = "/aws/lambda/${var.name}-extract"
  retention_in_days = 30
}

resource "aws_lambda_function" "extract" {
  function_name    = "${var.name}-extract"
  role             = aws_iam_role.extract.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "tallybox.handlers.on_upload.handler"
  filename         = var.lambda_package
  source_code_hash = local.lambda_hash
  memory_size      = 1024 # room to scale down a large photo
  timeout          = 120  # keep under LEASE_SECONDS in store.py
  # Caps parallel model calls so a burst of uploads can't exhaust the Bedrock quota.
  reserved_concurrent_executions = var.extract_concurrency

  environment {
    variables = local.lambda_env
  }

  tracing_config {
    mode = "Active"
  }

  depends_on = [aws_cloudwatch_log_group.extract]
}

resource "aws_sqs_queue" "extract_dlq" {
  name                      = "${var.name}-extract-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

# Two automatic retries, then the event lands in the dead-letter queue (and an alarm fires).
resource "aws_lambda_function_event_invoke_config" "extract" {
  function_name                = aws_lambda_function.extract.function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 3600
  destination_config {
    on_failure {
      destination = aws_sqs_queue.extract_dlq.arn
    }
  }
}

resource "aws_lambda_permission" "s3_invoke" {
  statement_id   = "AllowS3"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.extract.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.receipts.arn
  source_account = local.account_id
}

resource "aws_s3_bucket_notification" "receipts" {
  bucket = aws_s3_bucket.receipts.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.extract.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "receipts/"
  }

  queue {
    queue_arn     = aws_sqs_queue.imports.arn
    events        = ["s3:ObjectCreated:*"]
    filter_prefix = "imports/"
    filter_suffix = ".zip"
  }

  depends_on = [aws_lambda_permission.s3_invoke, aws_sqs_queue_policy.imports]
}

# ---------- API ----------

resource "aws_iam_role" "api" {
  name               = "${var.name}-api"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "api" {
  statement {
    sid = "Records"
    actions = [
      "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query",
    ]
    resources = [aws_dynamodb_table.receipts.arn, "${aws_dynamodb_table.receipts.arn}/index/GSI1"]
  }
  statement {
    # The presigned POST and GET links are signed with this role, so it needs the same rights.
    sid     = "SignUploadAndViewLinks"
    actions = ["s3:PutObject", "s3:GetObject"]
    resources = [
      "${aws_s3_bucket.receipts.arn}/receipts/*",
      "${aws_s3_bucket.receipts.arn}/imports/*",
    ]
  }
  statement {
    sid       = "UseDataKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.data.arn]
  }
}

resource "aws_iam_role_policy" "api" {
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

resource "aws_iam_role_policy_attachment" "api_logs" {
  role       = aws_iam_role.api.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_cloudwatch_log_group" "api_fn" {
  name              = "/aws/lambda/${var.name}-api"
  retention_in_days = 30
}

resource "aws_lambda_function" "api" {
  function_name    = "${var.name}-api"
  role             = aws_iam_role.api.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "tallybox.handlers.api.handler"
  filename         = var.lambda_package
  source_code_hash = local.lambda_hash
  memory_size      = 256
  timeout          = 10

  environment {
    variables = local.lambda_env
  }

  tracing_config {
    mode = "Active"
  }

  depends_on = [aws_cloudwatch_log_group.api_fn]
}
