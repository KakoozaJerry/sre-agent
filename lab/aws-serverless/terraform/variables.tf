variable "region" {
  description = "Home Region for the lab. Bedrock calls start here; a US cross-Region inference profile may serve them from another US Region."
  type        = string
  default     = "us-west-2"
}

variable "name" {
  description = "Name for the function, role, log group and budget."
  type        = string
  default     = "bedrock-test-lab"

  validation {
    condition     = can(regex("^[a-z0-9-]{3,40}$", var.name))
    error_message = "name must be 3 to 40 lowercase letters, digits or hyphens."
  }
}

variable "allowed_model_ids" {
  description = "Model or inference profile ids the harness may call. A \"us.\" id is a US cross-Region inference profile. Defaults: Amazon Nova Lite (cheap) and Amazon Nova 2 Lite (stronger comparison)."
  type        = list(string)
  default     = ["us.amazon.nova-lite-v1:0", "us.amazon.nova-2-lite-v1:0"]

  validation {
    condition     = length(var.allowed_model_ids) > 0 && alltrue([for m in var.allowed_model_ids : can(regex("^[a-z0-9.:-]+$", m))])
    error_message = "allowed_model_ids needs at least one id made of lowercase letters, digits, dots, colons and hyphens."
  }
}

variable "max_prompt_chars" {
  description = "Longest prompt the harness accepts, in characters. The agent's scoring prompts are about 1,800 characters."
  type        = number
  default     = 12000
}

variable "max_output_tokens" {
  description = "Most tokens a reply may use. Requests asking for more are cut down to this."
  type        = number
  default     = 700
}

variable "reserved_concurrency" {
  description = "Most copies of the function that may run at once. Set -1 to leave it unreserved (needed on new accounts whose Lambda concurrency limit is 10)."
  type        = number
  default     = 2
}

variable "log_retention_days" {
  description = "Days to keep the function's logs. The logs hold token counts only."
  type        = number
  default     = 14
}

variable "enable_results_bucket" {
  description = "Create a private, encrypted S3 bucket that keeps token counts and scores (never prompts or replies) for results_expiry_days."
  type        = bool
  default     = false
}

variable "results_expiry_days" {
  description = "Days before results in the bucket are deleted."
  type        = number
  default     = 90
}

variable "bedrock_budget_usd" {
  description = "Monthly AWS Budgets limit for Amazon Bedrock spend in this account, in US dollars."
  type        = number
  default     = 10
}

variable "budget_email" {
  description = "Email address that receives the budget alerts and the kill-switch notice."
  type        = string
}

variable "enable_kill_switch" {
  description = "At 100% of the Bedrock budget, AWS Budgets attaches a deny policy to the harness role, so it can no longer call Bedrock."
  type        = bool
  default     = true
}
