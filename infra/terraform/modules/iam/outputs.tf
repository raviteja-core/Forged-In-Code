output "pod_identity_role_arns" {
  description = "Map of control-plane service name to EKS Pod Identity IAM role ARN. (forge-runner intentionally excluded.)"
  value = {
    api                  = aws_iam_role.api.arn
    outbox_publisher     = aws_iam_role.outbox_publisher.arn
    execution_controller = aws_iam_role.execution_controller.arn
    result_collector     = aws_iam_role.result_collector.arn
    scheduler            = aws_iam_role.scheduler.arn
  }
}

output "github_oidc_provider_arn" {
  description = "ARN of the GitHub Actions OIDC identity provider."
  value       = local.github_oidc_provider_arn
}

output "github_deploy_role_arn" {
  description = "Least-privilege GitHub Actions OIDC deploy role ARN."
  value       = aws_iam_role.github_deploy.arn
}
