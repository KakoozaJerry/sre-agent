output "instance_id" {
  description = "The lab instance."
  value       = aws_instance.lab.id
}

output "region" {
  description = "The lab's region."
  value       = var.region
}

output "connect" {
  description = "Open a shell on the instance (needs the AWS CLI and the Session Manager plugin)."
  value       = "aws ssm start-session --region ${var.region} --target ${aws_instance.lab.id}"
}

output "forward_agent" {
  description = "Reach the agent on http://localhost:8080 from your computer."
  value       = "aws ssm start-session --region ${var.region} --target ${aws_instance.lab.id} --document-name AWS-StartPortForwardingSession --parameters portNumber=8080,localPortNumber=8080"
}

output "forward_prometheus" {
  description = "Reach Prometheus on http://localhost:9090 from your computer."
  value       = "aws ssm start-session --region ${var.region} --target ${aws_instance.lab.id} --document-name AWS-StartPortForwardingSession --parameters portNumber=9090,localPortNumber=9090"
}
