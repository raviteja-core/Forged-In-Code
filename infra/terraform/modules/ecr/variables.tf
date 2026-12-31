variable "repositories" {
  description = "List of immutable ECR repository names."
  type        = list(string)
  default = [
    "forgerun/api",
    "forgerun/scheduler",
    "forgerun/execution-controller",
    "forgerun/result-collector",
    "forgerun/outbox-publisher",
    "forgerun/web",
    "forgerun/runner-python",
    "forgerun/runner-cpp",
    "forgerun/runner-java",
    "forgerun/runner-rust",
  ]
}

variable "use_kms" {
  description = "Encrypt ECR images with a dedicated customer-managed KMS key (false uses AES256)."
  type        = bool
  default     = true
}

variable "kms_alias_prefix" {
  description = "Prefix for KMS key alias (e.g. forgerun-prod)."
  type        = string
  default     = "forgerun"
}

variable "untagged_expiration_days" {
  description = "Days to retain untagged images before lifecycle expiration."
  type        = number
  default     = 7
}

variable "retain_tagged_count" {
  description = "Maximum number of tagged immutable images retained per repository."
  type        = number
  default     = 30
}

variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}
