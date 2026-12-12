output "function_name" {
  description = "The harness to name in sre-agent check bedrock --lambda."
  value       = aws_lambda_function.harness.function_name
}

output "region" {
  description = "The Region the harness runs in."
  value       = var.region
}

output "invoker_policy_arn" {
  description = "Attach this policy to the IAM user or role your laptop uses."
  value       = aws_iam_policy.invoker.arn
}

output "results_bucket" {
  description = "Where token counts and scores are kept, if the bucket is on."
  value       = var.enable_results_bucket ? aws_s3_bucket.results[0].bucket : "(off)"
}

output "score_nova_lite" {
  description = "Score Amazon Nova Lite through the harness, from the repository root."
  value       = "sre-agent check bedrock --lambda ${aws_lambda_function.harness.function_name} --region ${var.region} --model-id us.amazon.nova-lite-v1:0 --input-price 0.06 --output-price 0.24"
}

output "kill_switch_reset" {
  description = "After the budget's kill switch fires, this lets the harness call Bedrock again (next month, or after you raise the budget)."
  value       = var.enable_kill_switch ? "aws budgets describe-budget-actions-for-budget --account-id ${local.account} --budget-name ${aws_budgets_budget.bedrock.name}, then aws budgets execute-budget-action --execution-type REVERSE_BUDGET_ACTION with that action id" : "(kill switch off)"
}
