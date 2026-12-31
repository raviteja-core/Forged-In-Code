variable "name_prefix" {
  description = "Prefix applied to IAM role and policy names (e.g. forgerun-prod)."
  type        = string
}

variable "cluster_name" {
  description = "EKS cluster name for Pod Identity associations."
  type        = string
}

variable "control_namespace" {
  description = "Kubernetes namespace hosting control-plane workloads."
  type        = string
  default     = "forge-control"
}

variable "artifacts_bucket_arn" {
  description = "ARN of the S3 artifacts and large logs bucket."
  type        = string
}

variable "s3_kms_key_arn" {
  description = "Optional KMS key ARN encrypting the artifacts S3 bucket."
  type        = string
  default     = null
}

variable "db_secret_arn" {
  description = "ARN of the Secrets Manager secret for PostgreSQL credentials."
  type        = string
}

variable "redis_secret_arn" {
  description = "ARN of the Secrets Manager secret for Redis/Valkey AUTH token."
  type        = string
}

variable "app_secrets_kms_key_arns" {
  description = "List of KMS key ARNs used to decrypt DB/Redis/app secrets."
  type        = list(string)
  default     = []
}

variable "ecr_repository_arns" {
  description = "Map or list of ECR repository ARNs scoped to CI/CD push."
  type        = list(string)
}

variable "create_github_oidc_provider" {
  description = "Create the GitHub Actions OIDC identity provider (set false if one already exists in the AWS account)."
  type        = bool
  default     = true
}

variable "existing_github_oidc_provider_arn" {
  description = "ARN of an existing GitHub Actions OIDC provider when create_github_oidc_provider is false."
  type        = string
  default     = null

  validation {
    condition     = var.create_github_oidc_provider || (var.existing_github_oidc_provider_arn != null && trimspace(var.existing_github_oidc_provider_arn) != "")
    error_message = "existing_github_oidc_provider_arn must be provided when create_github_oidc_provider is false."
  }
}

variable "github_repository" {
  description = "GitHub repository in 'owner/repo' format allowed to assume the OIDC deploy role."
  type        = string
}

variable "github_environments" {
  description = "GitHub Actions environment names allowed to assume the deploy role (e.g. ['staging', 'prod'])."
  type        = list(string)
  default     = ["staging", "prod"]
}

variable "eks_cluster_arn" {
  description = "ARN of the EKS cluster for scoped CI/CD DescribeCluster permission."
  type        = string
}

variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}
