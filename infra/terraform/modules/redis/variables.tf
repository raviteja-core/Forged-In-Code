variable "name_prefix" {
  description = "Prefix for ElastiCache resource names (e.g. forgerun-prod)."
  type        = string
}

variable "subnet_ids" {
  description = "Isolated subnet IDs for the ElastiCache subnet group."
  type        = list(string)
}

variable "security_group_id" {
  description = "Security group ID permitting port 6379 strictly from EKS control nodes."
  type        = string
}

variable "engine" {
  description = "ElastiCache engine (valkey or redis)."
  type        = string
  default     = "valkey"

  validation {
    condition     = contains(["valkey", "redis"], var.engine)
    error_message = "engine must be 'valkey' or 'redis'."
  }
}

variable "engine_version" {
  description = "Pinned ElastiCache engine version."
  type        = string
  default     = "7.2"
}

variable "parameter_group_family" {
  description = "ElastiCache parameter group family matching engine/version."
  type        = string
  default     = "valkey7"
}

variable "node_type" {
  description = "ElastiCache node type."
  type        = string
  default     = "cache.t4g.small"
}

variable "num_cache_clusters" {
  description = "Number of cache nodes (1 for single-node dev, 2+ for HA multi-AZ)."
  type        = number
  default     = 2
}

variable "multi_az_enabled" {
  description = "Enable Multi-AZ with automatic failover (requires num_cache_clusters >= 2)."
  type        = bool
  default     = true
}

variable "snapshot_retention_limit" {
  description = "Number of daily snapshots to retain."
  type        = number
  default     = 7
}

variable "log_retention_days" {
  description = "CloudWatch retention days for slow/engine logs."
  type        = number
  default     = 14
}

variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}
