locals {
  environment  = "dev"
  name_prefix  = "forgerun-${local.environment}"
  cluster_name = "${local.name_prefix}-eks"

  common_tags = {
    Project     = "forgerun"
    Environment = local.environment
    ManagedBy   = "terraform"
  }
}

module "network" {
  source = "../../modules/network"

  name_prefix              = local.name_prefix
  cluster_name             = local.cluster_name
  vpc_cidr                 = var.vpc_cidr
  az_count                 = 3
  single_nat_gateway       = true # Cost control for dev
  enable_vpc_endpoints     = true
  flow_logs_retention_days = 14
  tags                     = local.common_tags
}

module "s3" {
  source = "../../modules/s3"

  bucket_name               = var.artifacts_bucket_name
  use_kms                   = true
  logs_expiration_days      = 14
  artifacts_expiration_days = 60
  force_destroy             = true # Allowed only in dev
  tags                      = local.common_tags
}

module "ecr" {
  source = "../../modules/ecr"

  use_kms                  = true
  kms_alias_prefix         = local.name_prefix
  untagged_expiration_days = 3
  retain_tagged_count      = 15
  tags                     = local.common_tags
}

module "eks" {
  source = "../../modules/eks"

  cluster_name                   = local.cluster_name
  kubernetes_version             = "1.31"
  subnet_ids                     = module.network.private_subnet_ids
  control_node_security_group_id = module.network.eks_control_nodes_security_group_id
  runner_node_security_group_id  = module.network.eks_runner_nodes_security_group_id
  endpoint_private_access        = true
  endpoint_public_access         = var.endpoint_public_access
  endpoint_public_access_cidrs   = var.endpoint_public_access_cidrs
  log_retention_days             = 14

  control_node_instance_types = ["t3.large"]
  control_node_scaling = {
    desired_size = 2
    min_size     = 1
    max_size     = 4
  }

  runner_node_instance_types = ["c6i.large"]
  runner_node_scaling = {
    desired_size = 1
    min_size     = 0
    max_size     = 3
  }

  gvisor_release_tag = var.gvisor_release_tag
  tags               = local.common_tags
}

module "rds" {
  source = "../../modules/rds"

  name_prefix             = local.name_prefix
  subnet_ids              = module.network.isolated_subnet_ids
  security_group_id       = module.network.rds_security_group_id
  engine_version          = "16.4"
  instance_class          = "db.t4g.small"
  allocated_storage       = 20
  max_allocated_storage   = 50
  multi_az                = false
  backup_retention_period = 3
  deletion_protection     = false
  skip_final_snapshot     = true
  tags                    = local.common_tags
}

module "redis" {
  source = "../../modules/redis"

  name_prefix              = local.name_prefix
  subnet_ids               = module.network.isolated_subnet_ids
  security_group_id        = module.network.redis_security_group_id
  engine                   = "valkey"
  engine_version           = "7.2"
  parameter_group_family   = "valkey7"
  node_type                = "cache.t4g.micro"
  num_cache_clusters       = 1
  multi_az_enabled         = false
  snapshot_retention_limit = 1
  log_retention_days       = 7
  tags                     = local.common_tags
}

module "iam" {
  source = "../../modules/iam"

  name_prefix                        = local.name_prefix
  cluster_name                       = module.eks.cluster_name
  artifacts_bucket_arn               = module.s3.bucket_arn
  s3_kms_key_arn                     = module.s3.kms_key_arn
  db_secret_arn                      = module.rds.master_user_secret_arn
  redis_secret_arn                   = module.redis.auth_token_secret_arn
  app_secrets_kms_key_arns           = [module.rds.kms_key_arn, module.redis.kms_key_arn]
  ecr_repository_arns                = values(module.ecr.repository_arns)
  create_github_oidc_provider        = var.create_github_oidc_provider
  existing_github_oidc_provider_arn  = var.existing_github_oidc_provider_arn
  github_repository                  = var.github_repository
  github_environments                = ["dev"]
  eks_cluster_arn                    = module.eks.cluster_arn
  tags                               = local.common_tags
}
