variable "region" {
  description = "AWS region for the lab. us-west-2 (Oregon) is the default and the region the cost estimate uses."
  type        = string
  default     = "us-west-2"
}

variable "name" {
  description = "Name prefix for every lab resource."
  type        = string
  default     = "sre-agent-lab"
}

variable "instance_type" {
  description = "EC2 size. t3.small (2 vCPU, 2 GiB) runs the whole lab; pick t3.medium if pods are evicted for memory."
  type        = string
  default     = "t3.small"
}

variable "root_volume_gb" {
  description = "Size of the instance's gp3 disk, in GiB."
  type        = number
  default     = 20
}

variable "git_repo" {
  description = "Repository the instance clones and runs the lab from."
  type        = string
  default     = "https://github.com/KakoozaJerry/sre-agent.git"
}

variable "git_ref" {
  description = "Branch or tag of git_repo to run."
  type        = string
  default     = "main"
}

variable "k3s_version" {
  description = "k3s version to install, for example v1.31.4+k3s1. Empty means the current stable release."
  type        = string
  default     = ""
}

variable "auto_stop_hours" {
  description = "Stop the instance this many hours after each boot, as a cost guard. 0 turns the guard off."
  type        = number
  default     = 4

  validation {
    condition     = var.auto_stop_hours >= 0 && var.auto_stop_hours <= 72
    error_message = "auto_stop_hours must be between 0 and 72."
  }
}

variable "budget_limit_usd" {
  description = "Monthly AWS Budgets limit for this account, in US dollars. Alerts go out at 50% and 80% of actual spend and at 100% of forecast spend."
  type        = number
  default     = 10
}

variable "budget_email" {
  description = "Email address that receives the budget alerts."
  type        = string
}

variable "create_budget" {
  description = "Create the monthly budget alarm. Turn off only if the account already has one."
  type        = bool
  default     = true
}

variable "enable_bedrock" {
  description = "Let the instance call Amazon Bedrock models (invoke only), to score a model with sre-agent check bedrock. Off by default."
  type        = bool
  default     = false
}
