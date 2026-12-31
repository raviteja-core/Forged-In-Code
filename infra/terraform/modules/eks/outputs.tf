output "cluster_name" {
  description = "EKS cluster name."
  value       = aws_eks_cluster.this.name
}

output "cluster_arn" {
  description = "EKS cluster ARN."
  value       = aws_eks_cluster.this.arn
}

output "cluster_endpoint" {
  description = "EKS Kubernetes API endpoint."
  value       = aws_eks_cluster.this.endpoint
}

output "cluster_ca_certificate" {
  description = "Base64-encoded cluster CA certificate."
  value       = aws_eks_cluster.this.certificate_authority[0].data
}

output "cluster_security_group_id" {
  description = "EKS-managed cluster security group ID."
  value       = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
}

output "kms_key_arn" {
  description = "KMS key ARN for EKS secrets encryption."
  value       = aws_kms_key.eks.arn
}

output "control_node_group_name" {
  description = "Name of the control-plane Managed Node Group."
  value       = aws_eks_node_group.control.node_group_name
}

output "runner_node_group_name" {
  description = "Name of the dedicated gVisor runner Managed Node Group."
  value       = aws_eks_node_group.runner.node_group_name
}
