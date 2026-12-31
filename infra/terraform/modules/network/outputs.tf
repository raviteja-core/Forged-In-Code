output "vpc_id" {
  description = "ID of the VPC."
  value       = aws_vpc.this.id
}

output "vpc_cidr" {
  description = "IPv4 CIDR block of the VPC."
  value       = aws_vpc.this.cidr_block
}

output "availability_zones" {
  description = "Availability zones used by subnets."
  value       = local.azs
}

output "public_subnet_ids" {
  description = "IDs of the public subnets."
  value       = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  description = "IDs of the private application/EKS subnets."
  value       = aws_subnet.private[*].id
}

output "isolated_subnet_ids" {
  description = "IDs of the isolated database/cache subnets."
  value       = aws_subnet.isolated[*].id
}

output "alb_security_group_id" {
  description = "Security group ID for the public ALB."
  value       = aws_security_group.alb.id
}

output "eks_control_nodes_security_group_id" {
  description = "Security group ID for EKS control-plane worker nodes."
  value       = aws_security_group.eks_control_nodes.id
}

output "eks_runner_nodes_security_group_id" {
  description = "Security group ID for dedicated gVisor runner nodes."
  value       = aws_security_group.eks_runner_nodes.id
}

output "rds_security_group_id" {
  description = "Security group ID for PostgreSQL RDS."
  value       = aws_security_group.rds.id
}

output "redis_security_group_id" {
  description = "Security group ID for ElastiCache Valkey/Redis."
  value       = aws_security_group.redis.id
}
