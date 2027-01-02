# Bulk imports: S3 (imports/*.zip) -> SQS -> EC2 workers in an Auto Scaling group.
# The group sits at zero instances and starts one when a zip arrives.

resource "aws_sqs_queue" "imports_dlq" {
  name                      = "${var.name}-imports-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "imports" {
  name                       = "${var.name}-imports"
  visibility_timeout_seconds = 180
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.imports_dlq.arn
    maxReceiveCount     = 3
  })
}

data "aws_iam_policy_document" "imports_queue" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.imports.arn]
    principals {
      type        = "Service"
      identifiers = ["s3.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_s3_bucket.receipts.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_sqs_queue_policy" "imports" {
  queue_url = aws_sqs_queue.imports.id
  policy    = data.aws_iam_policy_document.imports_queue.json
}

# Artifacts bucket holds the worker's wheel; instances install it at boot.
resource "aws_s3_bucket" "artifacts" {
  bucket_prefix = "${var.name}-artifacts-"
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_object" "worker_wheel" {
  bucket      = aws_s3_bucket.artifacts.id
  key         = "worker/${basename(var.worker_wheel)}"
  source      = var.worker_wheel
  source_hash = filemd5(var.worker_wheel)
}

# The same exact package versions, with hashes, as the tests and the Lambda use.
resource "aws_s3_object" "worker_lock" {
  bucket      = aws_s3_bucket.artifacts.id
  key         = "worker/requirements.lock"
  source      = "${path.module}/../../requirements.lock"
  source_hash = filemd5("${path.module}/../../requirements.lock")
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "worker" {
  name               = "${var.name}-worker"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

data "aws_iam_policy_document" "worker" {
  statement {
    sid       = "Queue"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.imports.arn]
  }
  statement {
    sid       = "ReadAndRemoveZips"
    actions   = ["s3:GetObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.receipts.arn}/imports/*"]
  }
  statement {
    sid       = "WriteImages"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.receipts.arn}/receipts/*"]
  }
  statement {
    sid       = "Records"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.receipts.arn]
  }
  statement {
    sid       = "UseDataKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.data.arn]
  }
  statement {
    sid       = "Wheel"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/worker/*"]
  }
}

resource "aws_iam_role_policy" "worker" {
  role   = aws_iam_role.worker.id
  policy = data.aws_iam_policy_document.worker.json
}

# Shell access through Session Manager only: no SSH keys, no open ports.
resource "aws_iam_role_policy_attachment" "worker_ssm" {
  role       = aws_iam_role.worker.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy_attachment" "worker_cloudwatch" {
  role       = aws_iam_role.worker.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/CloudWatchAgentServerPolicy"
}

resource "aws_iam_instance_profile" "worker" {
  name = "${var.name}-worker"
  role = aws_iam_role.worker.name
}

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
}

resource "aws_security_group" "worker" {
  name        = "${var.name}-worker"
  description = "Import workers: outbound HTTPS only, nothing inbound"
  vpc_id      = data.aws_vpc.default.id

  egress {
    description = "AWS APIs"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

data "aws_ssm_parameter" "al2023_arm" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_launch_template" "worker" {
  name_prefix   = "${var.name}-worker-"
  image_id      = data.aws_ssm_parameter.al2023_arm.value
  instance_type = var.worker_instance_types[0]

  iam_instance_profile {
    arn = aws_iam_instance_profile.worker.arn
  }

  network_interfaces {
    associate_public_ip_address = true # default VPC has no NAT; nothing listens inbound
    security_groups             = [aws_security_group.worker.id]
  }

  metadata_options {
    http_tokens                 = "required" # IMDSv2 only
    http_put_response_hop_limit = 1
    http_endpoint               = "enabled"
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = 30
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  user_data = base64encode(templatefile("${path.module}/worker-user-data.sh", {
    region     = var.region
    table      = aws_dynamodb_table.receipts.name
    queue_url  = aws_sqs_queue.imports.id
    wheel_s3   = "s3://${aws_s3_bucket.artifacts.id}/${aws_s3_object.worker_wheel.key}"
    wheel_name = basename(var.worker_wheel)
    lock_s3    = "s3://${aws_s3_bucket.artifacts.id}/${aws_s3_object.worker_lock.key}"
  }))

  tag_specifications {
    resource_type = "instance"
    tags = {
      Name = "${var.name}-worker"
    }
  }
}

resource "aws_autoscaling_group" "worker" {
  name                = "${var.name}-workers"
  min_size            = 0
  max_size            = var.worker_max_instances
  desired_capacity    = 0
  vpc_zone_identifier = data.aws_subnets.default.ids
  health_check_type   = "EC2"

  mixed_instances_policy {
    instances_distribution {
      on_demand_base_capacity                  = 0
      on_demand_percentage_above_base_capacity = 0 # Spot: an interrupted job goes back to the queue
      spot_allocation_strategy                 = "price-capacity-optimized"
    }
    launch_template {
      launch_template_specification {
        launch_template_id = aws_launch_template.worker.id
        version            = "$Latest"
      }
      dynamic "override" {
        for_each = var.worker_instance_types
        content {
          instance_type = override.value
        }
      }
    }
  }

  instance_refresh {
    strategy = "Rolling"
  }

  lifecycle {
    ignore_changes = [desired_capacity]
  }
}

# Scale on queue depth while zips are waiting, back to zero when idle. Workers are only ever added
# here: setting an exact number would stop ones that are in the middle of a zip.
resource "aws_autoscaling_policy" "worker_backlog" {
  name                   = "${var.name}-backlog"
  autoscaling_group_name = aws_autoscaling_group.worker.name
  policy_type            = "StepScaling"
  adjustment_type        = "ChangeInCapacity"
  # An instance that is still starting counts, or every minute of waiting would add another.
  estimated_instance_warmup = 180

  step_adjustment {
    metric_interval_lower_bound = 0
    metric_interval_upper_bound = 2
    scaling_adjustment          = 1
  }
  step_adjustment {
    metric_interval_lower_bound = 2
    scaling_adjustment          = var.worker_max_instances
  }
}

resource "aws_autoscaling_policy" "worker_idle" {
  name                   = "${var.name}-idle"
  autoscaling_group_name = aws_autoscaling_group.worker.name
  policy_type            = "SimpleScaling"
  adjustment_type        = "ExactCapacity"
  scaling_adjustment     = 0
  cooldown               = 300
}

resource "aws_cloudwatch_metric_alarm" "imports_waiting" {
  alarm_name          = "${var.name}-imports-waiting"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.imports.name }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  alarm_actions       = [aws_autoscaling_policy.worker_backlog.arn]
}

resource "aws_cloudwatch_metric_alarm" "imports_idle" {
  alarm_name          = "${var.name}-imports-idle"
  comparison_operator = "LessThanOrEqualToThreshold"
  threshold           = 0
  evaluation_periods  = 15
  alarm_actions       = [aws_autoscaling_policy.worker_idle.arn]

  # Idle means nothing waiting and nothing in progress for 15 minutes.
  metric_query {
    id          = "busy"
    expression  = "visible + inflight"
    label       = "Imports waiting or running"
    return_data = true
  }
  metric_query {
    id = "visible"
    metric {
      namespace   = "AWS/SQS"
      metric_name = "ApproximateNumberOfMessagesVisible"
      dimensions  = { QueueName = aws_sqs_queue.imports.name }
      stat        = "Maximum"
      period      = 60
    }
  }
  metric_query {
    id = "inflight"
    metric {
      namespace   = "AWS/SQS"
      metric_name = "ApproximateNumberOfMessagesNotVisible"
      dimensions  = { QueueName = aws_sqs_queue.imports.name }
      stat        = "Maximum"
      period      = 60
    }
  }
}
