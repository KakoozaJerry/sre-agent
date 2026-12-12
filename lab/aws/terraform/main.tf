# The sre-agent AWS test lab: one small EC2 instance in its own VPC,
# reachable only through AWS Systems Manager Session Manager (no SSH,
# no open inbound port), running k3s, the checkout workload,
# Prometheus, Alertmanager and the agent. See ../README.md.

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_ec2_instance_type" "lab" {
  instance_type = var.instance_type
}

locals {
  arch = contains(data.aws_ec2_instance_type.lab.supported_architectures, "arm64") ? "arm64" : "amd64"
}

# Ubuntu 24.04 LTS, the current image published by Canonical.
data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/${local.arch}/hvm/ebs-gp3/ami-id"
}

# ---------------------------------------------------------------
# Network: a VPC with one public subnet. No NAT gateway (that alone
# would cost about $1 a day); the instance reaches the internet
# through its public address, and the security group lets nothing in.
# The CIDR avoids 10.42.0.0/16 and 10.43.0.0/16, which k3s uses.
# ---------------------------------------------------------------

resource "aws_vpc" "lab" {
  cidr_block           = "10.80.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = var.name }
}

resource "aws_internet_gateway" "lab" {
  vpc_id = aws_vpc.lab.id

  tags = { Name = var.name }
}

resource "aws_subnet" "lab" {
  vpc_id            = aws_vpc.lab.id
  cidr_block        = "10.80.1.0/24"
  availability_zone = data.aws_availability_zones.available.names[0]

  tags = { Name = "${var.name}-public" }
}

resource "aws_route_table" "lab" {
  vpc_id = aws_vpc.lab.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.lab.id
  }

  tags = { Name = var.name }
}

resource "aws_route_table_association" "lab" {
  subnet_id      = aws_subnet.lab.id
  route_table_id = aws_route_table.lab.id
}

resource "aws_security_group" "lab" {
  name        = "${var.name}-instance"
  description = "sre-agent lab: no inbound traffic; outbound for packages, images and SSM"
  vpc_id      = aws_vpc.lab.id

  egress {
    description = "All outbound"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Name = "${var.name}-instance" }
}

# ---------------------------------------------------------------
# IAM: the instance role. The agent itself calls no AWS API, so the
# role carries only what Session Manager needs, plus Bedrock invoke
# rights when enable_bedrock is true.
# ---------------------------------------------------------------

data "aws_iam_policy_document" "assume_ec2" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lab" {
  name               = "${var.name}-instance"
  assume_role_policy = data.aws_iam_policy_document.assume_ec2.json
}

resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.lab.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_iam_policy_document" "bedrock_invoke" {
  statement {
    sid = "InvokeModelsOnly"

    actions = [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:bedrock:*::foundation-model/*",
      "arn:${data.aws_partition.current.partition}:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/*",
    ]
  }
}

resource "aws_iam_role_policy" "bedrock_invoke" {
  count  = var.enable_bedrock ? 1 : 0
  name   = "bedrock-invoke-only"
  role   = aws_iam_role.lab.id
  policy = data.aws_iam_policy_document.bedrock_invoke.json
}

resource "aws_iam_instance_profile" "lab" {
  name = "${var.name}-instance"
  role = aws_iam_role.lab.name
}

# ---------------------------------------------------------------
# The instance.
# ---------------------------------------------------------------

resource "aws_instance" "lab" {
  ami                         = nonsensitive(data.aws_ssm_parameter.ubuntu.value)
  instance_type               = var.instance_type
  subnet_id                   = aws_subnet.lab.id
  vpc_security_group_ids      = [aws_security_group.lab.id]
  iam_instance_profile        = aws_iam_instance_profile.lab.name
  associate_public_ip_address = true
  user_data_replace_on_change = true

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    git_repo        = var.git_repo
    git_ref         = var.git_ref
    k3s_version     = var.k3s_version
    auto_stop_hours = var.auto_stop_hours
  })

  # Burstable sizes run in standard credit mode, so a CPU fault can
  # never add "unlimited" surplus-credit charges.
  dynamic "credit_specification" {
    for_each = startswith(var.instance_type, "t") ? [1] : []
    content {
      cpu_credits = "standard"
    }
  }

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = true
  }

  tags = { Name = var.name }

  depends_on = [aws_route_table_association.lab]
}

# ---------------------------------------------------------------
# Cost guard: a monthly budget for the account, with email alerts.
# ---------------------------------------------------------------

resource "aws_budgets_budget" "lab" {
  count        = var.create_budget ? 1 : 0
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  limit_amount = format("%.2f", var.budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}
