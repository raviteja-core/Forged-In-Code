variable "cluster_name" {
  description = "Name of the EKS cluster."
  type        = string
}

variable "kubernetes_version" {
  description = "Explicit EKS Kubernetes minor version (never float)."
  type        = string
  default     = "1.31"
}

variable "subnet_ids" {
  description = "Private subnet IDs for the EKS control plane ENIs and node groups."
  type        = list(string)
}

variable "control_node_security_group_id" {
  description = "Additional security group ID attached to control-plane worker nodes."
  type        = string
}

variable "runner_node_security_group_id" {
  description = "Additional security group ID attached to dedicated gVisor runner nodes."
  type        = string
}

variable "endpoint_private_access" {
  description = "Enable private Kubernetes API endpoint access."
  type        = bool
  default     = true
}

variable "endpoint_public_access" {
  description = "Enable public Kubernetes API endpoint access (set false for private-only prod clusters)."
  type        = bool
  default     = false
}

variable "endpoint_public_access_cidrs" {
  description = "CIDR blocks allowed to reach the public API endpoint when enabled."
  type        = list(string)
  default     = []
}

variable "log_retention_days" {
  description = "CloudWatch retention days for EKS control-plane logs."
  type        = number
  default     = 30
}

variable "control_node_instance_types" {
  description = "EC2 instance types for the control-plane Managed Node Group."
  type        = list(string)
  default     = ["m6i.large"]
}

variable "control_node_scaling" {
  description = "Scaling config for the control-plane Managed Node Group."
  type = object({
    desired_size = number
    min_size     = number
    max_size     = number
  })
}

variable "runner_node_instance_types" {
  description = "EC2 instance types for the dedicated gVisor runner Managed Node Group."
  type        = list(string)
  default     = ["c6i.xlarge"]
}

variable "runner_node_scaling" {
  description = "Scaling config for the dedicated gVisor runner Managed Node Group."
  type = object({
    desired_size = number
    min_size     = number
    max_size     = number
  })
}

variable "runner_ami_id" {
  description = "Optional custom AL2023 AMI ID pre-baked with pinned runsc and containerd-shim-runsc-v1. When set, node group uses ami_type = CUSTOM and bootstraps via nodeadm NodeConfig."
  type        = string
  default     = null
}

variable "gvisor_release_tag" {
  description = "Pinned gVisor release tag (e.g. 20241118.0) used in runner node bootstrap notes/script. Never 'latest'."
  type        = string
  default     = "20241118.0"

  validation {
    condition     = var.gvisor_release_tag != "latest" && length(var.gvisor_release_tag) > 0
    error_message = "gvisor_release_tag must be an explicit pinned release tag, never 'latest'."
  }
}

variable "addon_versions" {
  description = "Pinned EKS add-on versions for Kubernetes 1.31. Set exact patch versions before apply."
  type = object({
    vpc_cni                = optional(string)
    coredns                = optional(string)
    kube_proxy             = optional(string)
    eks_pod_identity_agent = optional(string)
  })
  default = {}
}

variable "tags" {
  description = "Common tags applied to all resources."
  type        = map(string)
  default     = {}
}
