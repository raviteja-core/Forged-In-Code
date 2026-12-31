variable "aws_region" {
  description = "AWS region for the dev environment."
  type        = string
  default     = "us-east-1"
}

variable "vpc_cidr" {
  description = "IPv4 CIDR block for the dev VPC."
  type        = string
  default     = "10.20.0.0/16"
}

variable "artifacts_bucket_name" {
  description = "Globally unique S3 bucket name for dev artifacts/logs."
  type        = string
}

variable "github_repository" {
  description = "GitHub repository in 'owner/repo' format for OIDC deploy role trust."
  type        = string
}

variable "create_github_oidc_provider" {
  description = "Create the GitHub Actions OIDC provider (false if shared account already has one)."
  type        = bool
  default     = true
}

variable "existing_github_oidc_provider_arn" {
  description = "Existing GitHub Actions OIDC provider ARN if create_github_oidc_provider is false."
  type        = string
  default     = null
}

variable "endpoint_public_access" {
  description = "Allow public EKS API access restricted to endpoint_public_access_cidrs (dev convenience)."
  type        = bool
  default     = false
}

variable "endpoint_public_access_cidrs" {
  description = "Allowlisted CIDR blocks for dev EKS API when endpoint_public_access is true."
  type        = list(string)
  default     = []
}

variable "gvisor_release_tag" {
  description = "Pinned gVisor release tag baked into the runner node AMI."
  type        = string
  default     = "20241118.0"
}
