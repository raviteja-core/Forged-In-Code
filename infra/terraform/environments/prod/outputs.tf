output "vpc_id" {
  value = module.network.vpc_id
}

output "eks_cluster_name" {
  value = module.eks.cluster_name
}

output "eks_cluster_endpoint" {
  value = module.eks.cluster_endpoint
}

output "rds_endpoint" {
  value = module.rds.endpoint
}

output "redis_primary_endpoint" {
  value = module.redis.primary_endpoint_address
}

output "artifacts_bucket_name" {
  value = module.s3.bucket_name
}

output "ecr_repository_urls" {
  value = module.ecr.repository_urls
}

output "pod_identity_role_arns" {
  value = module.iam.pod_identity_role_arns
}

output "github_deploy_role_arn" {
  value = module.iam.github_deploy_role_arn
}
