output "repository_urls" {
  description = "Map of ECR repository name to registry URL."
  value       = { for k, v in aws_ecr_repository.this : k => v.repository_url }
}

output "repository_arns" {
  description = "Map of ECR repository name to ARN."
  value       = { for k, v in aws_ecr_repository.this : k => v.arn }
}

output "kms_key_arn" {
  description = "KMS key ARN encrypting ECR repositories (null if AES256)."
  value       = var.use_kms ? aws_kms_key.ecr[0].arn : null
}
