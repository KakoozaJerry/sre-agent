# The sre-agent Bedrock scoring lab: one Lambda function that the
# laptop invokes with IAM, which calls the Amazon Bedrock Converse
# API for the allowed models only. Nothing runs when it is idle: no
# VPC, no NAT gateway, no endpoint open to the internet, no instance.
# See ../README.md.

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

locals {
  account   = data.aws_caller_identity.current.account_id
  partition = data.aws_partition.current.partition

  # A "us." id is a US cross-Region inference profile. Calling it needs
  # invoke rights on the profile here and on the model it routes to in
  # each US Region it may use; the model rights are tied to the
  # profile, so the model cannot be called around the profile.
  profile_ids = [for m in var.allowed_model_ids : m if startswith(m, "us.")]
  direct_ids  = [for m in var.allowed_model_ids : m if !startswith(m, "us.")]
}

# ---------------------------------------------------------------
# The harness role: invoke the allowed models, write its own logs,
# put results in its own bucket. Nothing else.
# ---------------------------------------------------------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "harness" {
  name               = "${var.name}-harness"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "harness" {
  dynamic "statement" {
    for_each = local.profile_ids
    content {
      sid       = "InvokeProfile${replace(title(replace(statement.value, "/[^a-z0-9]+/", " ")), " ", "")}"
      actions   = ["bedrock:InvokeModel"]
      resources = ["arn:${local.partition}:bedrock:${var.region}:${local.account}:inference-profile/${statement.value}"]
    }
  }

  dynamic "statement" {
    for_each = local.profile_ids
    content {
      sid       = "ProfileModel${replace(title(replace(statement.value, "/[^a-z0-9]+/", " ")), " ", "")}"
      actions   = ["bedrock:InvokeModel"]
      resources = ["arn:${local.partition}:bedrock:us-*::foundation-model/${trimprefix(statement.value, "us.")}"]
      condition {
        test     = "StringEquals"
        variable = "bedrock:InferenceProfileArn"
        values   = ["arn:${local.partition}:bedrock:${var.region}:${local.account}:inference-profile/${statement.value}"]
      }
    }
  }

  dynamic "statement" {
    for_each = length(local.direct_ids) > 0 ? [1] : []
    content {
      sid       = "InvokeInRegionModels"
      actions   = ["bedrock:InvokeModel"]
      resources = [for m in local.direct_ids : "arn:${local.partition}:bedrock:${var.region}::foundation-model/${m}"]
    }
  }

  statement {
    sid       = "OwnLogsOnly"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.harness.arn}:*"]
  }

  dynamic "statement" {
    for_each = var.enable_results_bucket ? [1] : []
    content {
      sid       = "PutResultsOnly"
      actions   = ["s3:PutObject"]
      resources = ["${aws_s3_bucket.results[0].arn}/runs/*"]
    }
  }
}

resource "aws_iam_role_policy" "harness" {
  name   = "${var.name}-harness"
  role   = aws_iam_role.harness.id
  policy = data.aws_iam_policy_document.harness.json
}

# ---------------------------------------------------------------
# Logs: token counts only, kept for log_retention_days.
# ---------------------------------------------------------------

resource "aws_cloudwatch_log_group" "harness" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = var.log_retention_days
}

# ---------------------------------------------------------------
# The function. The handler uses only the standard library and the
# boto3 that ships with the Lambda Python runtime.
# ---------------------------------------------------------------

data "archive_file" "harness" {
  type        = "zip"
  source_file = "${path.module}/../lambda/handler.py"
  output_path = "${path.module}/build/handler.zip"
}

resource "aws_lambda_function" "harness" {
  function_name    = var.name
  description      = "sre-agent Bedrock scoring harness: allowed models only, no prompts stored"
  role             = aws_iam_role.harness.arn
  runtime          = "python3.13"
  handler          = "handler.handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.harness.output_path
  source_code_hash = data.archive_file.harness.output_base64sha256
  memory_size      = 256
  timeout          = 60

  reserved_concurrent_executions = var.reserved_concurrency

  environment {
    variables = {
      ALLOWED_MODEL_IDS = join(",", var.allowed_model_ids)
      MAX_PROMPT_CHARS  = tostring(var.max_prompt_chars)
      MAX_OUTPUT_TOKENS = tostring(var.max_output_tokens)
      RESULTS_BUCKET    = var.enable_results_bucket ? aws_s3_bucket.results[0].bucket : ""
    }
  }

  depends_on = [aws_cloudwatch_log_group.harness, aws_iam_role_policy.harness]
}

# The laptop calls the function and waits for the answer. An
# asynchronous call is never retried, so a mistake is never repeated.
resource "aws_lambda_function_event_invoke_config" "harness" {
  function_name          = aws_lambda_function.harness.function_name
  maximum_retry_attempts = 0
}

# What the laptop's IAM user or role needs, and nothing more. Attach
# it yourself (see the README); Terraform does not touch your user.
data "aws_iam_policy_document" "invoker" {
  statement {
    sid       = "InvokeTheHarness"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.harness.arn]
  }

  dynamic "statement" {
    for_each = var.enable_results_bucket ? [1] : []
    content {
      sid       = "ReadResults"
      actions   = ["s3:GetObject", "s3:ListBucket"]
      resources = [aws_s3_bucket.results[0].arn, "${aws_s3_bucket.results[0].arn}/runs/*"]
    }
  }
}

resource "aws_iam_policy" "invoker" {
  name        = "${var.name}-invoker"
  description = "Invoke the sre-agent Bedrock scoring harness (and read its results, if kept)"
  policy      = data.aws_iam_policy_document.invoker.json
}

# ---------------------------------------------------------------
# Results (off by default): private, encrypted, expiring. Token
# counts and scores only; the harness never writes prompts or replies.
# ---------------------------------------------------------------

resource "aws_s3_bucket" "results" {
  count         = var.enable_results_bucket ? 1 : 0
  bucket_prefix = "${var.name}-results-"
  # Holds only counts and scores, so destroy may empty it.
  force_destroy = true
}

resource "aws_s3_bucket_ownership_controls" "results" {
  count  = var.enable_results_bucket ? 1 : 0
  bucket = aws_s3_bucket.results[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "results" {
  count                   = var.enable_results_bucket ? 1 : 0
  bucket                  = aws_s3_bucket.results[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "results" {
  count  = var.enable_results_bucket ? 1 : 0
  bucket = aws_s3_bucket.results[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "results" {
  count  = var.enable_results_bucket ? 1 : 0
  bucket = aws_s3_bucket.results[0].id
  rule {
    id     = "expire-results"
    status = "Enabled"
    filter {}
    expiration {
      days = var.results_expiry_days
    }
  }
}

data "aws_iam_policy_document" "results_bucket" {
  count = var.enable_results_bucket ? 1 : 0
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.results[0].arn, "${aws_s3_bucket.results[0].arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "results" {
  count      = var.enable_results_bucket ? 1 : 0
  bucket     = aws_s3_bucket.results[0].id
  policy     = data.aws_iam_policy_document.results_bucket[0].json
  depends_on = [aws_s3_bucket_public_access_block.results]
}

# ---------------------------------------------------------------
# Cost guard: a monthly budget on Amazon Bedrock spend, with alerts at
# 50%, 80% and 100%, and a kill switch at 100% that attaches a deny
# policy to the harness role. Budgets data arrives hours late, so the
# caps on the function are the first guard and this is the backstop.
# ---------------------------------------------------------------

resource "aws_budgets_budget" "bedrock" {
  name         = "${var.name}-bedrock-monthly"
  budget_type  = "COST"
  limit_amount = format("%.2f", var.bedrock_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "Service"
    values = ["Amazon Bedrock"]
  }

  dynamic "notification" {
    for_each = [50, 80, 100]
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.budget_email]
    }
  }
}

data "aws_iam_policy_document" "deny_bedrock" {
  statement {
    sid       = "BudgetKillSwitch"
    effect    = "Deny"
    actions   = ["bedrock:*"]
    resources = ["*"]
  }
}

resource "aws_iam_policy" "deny_bedrock" {
  count       = var.enable_kill_switch ? 1 : 0
  name        = "${var.name}-deny-bedrock"
  description = "Attached by AWS Budgets when the Bedrock budget is spent: the harness can no longer call Bedrock"
  policy      = data.aws_iam_policy_document.deny_bedrock.json
}

data "aws_iam_policy_document" "budgets_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["budgets.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
  }
}

resource "aws_iam_role" "budget_action" {
  count              = var.enable_kill_switch ? 1 : 0
  name               = "${var.name}-budget-action"
  assume_role_policy = data.aws_iam_policy_document.budgets_assume.json
}

# Budgets may attach and detach this one deny policy on the harness
# role, and nothing else.
data "aws_iam_policy_document" "budget_action" {
  count = var.enable_kill_switch ? 1 : 0
  statement {
    actions   = ["iam:AttachRolePolicy", "iam:DetachRolePolicy"]
    resources = [aws_iam_role.harness.arn]
    condition {
      test     = "ArnEquals"
      variable = "iam:PolicyARN"
      values   = [aws_iam_policy.deny_bedrock[0].arn]
    }
  }
}

resource "aws_iam_role_policy" "budget_action" {
  count  = var.enable_kill_switch ? 1 : 0
  name   = "${var.name}-budget-action"
  role   = aws_iam_role.budget_action[0].id
  policy = data.aws_iam_policy_document.budget_action[0].json
}

resource "aws_budgets_budget_action" "kill_switch" {
  count              = var.enable_kill_switch ? 1 : 0
  budget_name        = aws_budgets_budget.bedrock.name
  action_type        = "APPLY_IAM_POLICY"
  approval_model     = "AUTOMATIC"
  notification_type  = "ACTUAL"
  execution_role_arn = aws_iam_role.budget_action[0].arn

  action_threshold {
    action_threshold_type  = "PERCENTAGE"
    action_threshold_value = 100
  }

  definition {
    iam_action_definition {
      policy_arn = aws_iam_policy.deny_bedrock[0].arn
      roles      = [aws_iam_role.harness.name]
    }
  }

  subscriber {
    address           = var.budget_email
    subscription_type = "EMAIL"
  }

  depends_on = [aws_iam_role_policy.budget_action]
}
