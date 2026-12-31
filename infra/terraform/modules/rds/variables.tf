variable "name_prefix" {
  description = "Prefix for RDS resource names (e.g. forgerun-prod)."
  type        = string
}

variable "subnet_ids" {
  description = "Isolated subnet IDs for the RDS DB subnet group."
  type        = list(string)
}

variable "security_group_id" {
  description = "Security group ID permitting PostgreSQL 5432 strictly from EKS control nodes."
  type        = string
}

variable "engine_version" {
  description = "Pinned PostgreSQL 16 minor version."
  type        = string
  default     = "16.4"

  validation {
    condition     = startswith(var.engine_version, "16.")
    error_message = "engine_version must be a pinned PostgreSQL 16.x release."
  }
}

variable "instance_class" {
  description = "RDS instance class."
  type        = string
  default     = "db.t4g.medium"
}

variable "allocated_storage" {
  description = "Initial allocated gp3 storage in GiB."
  type        = number
  default     = 50
}

variable "max_allocated_storage" {
  description = "Maximum storage autoscaling limit in GiB."
  type        = number
  default     = 200
}

variable "database_name" {
  description = "Initial PostgreSQL database name."
  type        = string
  default     = "forgerun"
}

variable "master_username" {
  description = "Master DB username (password is natively managed in AWS Secrets Manager)."
  type        = string
  default     = "forgerun_admin"
}

variable "multi_az" {
  description = "Enable Multi-AZ standby for high availability."
  type        = bool
  default     = false
}

variable "backup_retention_period" {
  description = "Automated backup retention period in days."
  type        = number
  default     = 7
}

variable "deletion_protection" {
  description = "Prevent accidental RDS deletion (must be true in prod)."
  type        = bool
  default     = true
}

variable "skip_final_snapshot" {
  description = "Skip final snapshot on destroy (false for staging/prod)."
  type        = bool
  default     = false
}

variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}
