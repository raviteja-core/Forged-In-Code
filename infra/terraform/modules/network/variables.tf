variable "name_prefix" {
  description = "Prefix applied to network resource names (e.g. forgerun-prod)."
  type        = string
}

variable "cluster_name" {
  description = "EKS cluster name used for subnet discovery tags."
  type        = string
}

variable "vpc_cidr" {
  description = "Primary IPv4 CIDR block for the VPC."
  type        = string
  default     = "10.20.0.0/16"

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0))
    error_message = "vpc_cidr must be a valid IPv4 CIDR block."
  }
}

variable "az_count" {
  description = "Number of Availability Zones to span (2 or 3)."
  type        = number
  default     = 3

  validation {
    condition     = var.az_count >= 2 && var.az_count <= 3
    error_message = "az_count must be 2 or 3."
  }
}

variable "single_nat_gateway" {
  description = "When true, provision a single NAT gateway (cost control for dev). False creates one per AZ."
  type        = bool
  default     = false
}

variable "enable_vpc_endpoints" {
  description = "Provision S3 gateway endpoint and ECR/STS/Logs interface endpoints."
  type        = bool
  default     = true
}

variable "flow_logs_retention_days" {
  description = "Retention period in days for VPC Flow Logs in CloudWatch."
  type        = number
  default     = 30
}

variable "kms_key_arn" {
  description = "Optional KMS key ARN to encrypt VPC Flow Logs CloudWatch Log Group."
  type        = string
  default     = null
}

variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}
