variable "bucket_name" {
  description = "Globally unique S3 bucket name for ForgeRun execution artifacts and large logs."
  type        = string
}

variable "use_kms" {
  description = "Use a dedicated customer-managed KMS key (true) instead of SSE-S3 AES256 (false)."
  type        = bool
  default     = true
}

variable "logs_expiration_days" {
  description = "Days before objects under logs/ expire."
  type        = number
  default     = 30
}

variable "artifacts_transition_ia_days" {
  description = "Days before objects under artifacts/ transition to STANDARD_IA."
  type        = number
  default     = 30
}

variable "artifacts_expiration_days" {
  description = "Days before objects under artifacts/ expire."
  type        = number
  default     = 180
}

variable "noncurrent_version_expiration_days" {
  description = "Days before noncurrent object versions expire."
  type        = number
  default     = 30
}

variable "force_destroy" {
  description = "Allow destroying non-empty bucket (use true only in ephemeral dev environments)."
  type        = bool
  default     = false
}

variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}
