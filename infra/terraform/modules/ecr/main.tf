resource "aws_kms_key" "ecr" {
  count                   = var.use_kms ? 1 : 0
  description             = "KMS key for ForgeRun ECR immutable container repositories"
  deletion_window_in_days = 30
  enable_key_rotation     = true

  tags = merge(var.tags, {
    Name = "${var.kms_alias_prefix}-ecr-kms"
  })
}

resource "aws_kms_alias" "ecr" {
  count         = var.use_kms ? 1 : 0
  name          = "alias/${var.kms_alias_prefix}-ecr"
  target_key_id = aws_kms_key.ecr[0].key_id
}

resource "aws_ecr_repository" "this" {
  for_each = toset(var.repositories)

  name                 = each.value
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = var.use_kms ? "KMS" : "AES256"
    kms_key         = var.use_kms ? aws_kms_key.ecr[0].arn : null
  }

  tags = merge(var.tags, {
    Name = each.value
  })
}

locals {
  lifecycle_policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Expire untagged images older than ${var.untagged_expiration_days} days"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = var.untagged_expiration_days
        }
        action = {
          type = "expire"
        }
      },
      {
        rulePriority = 2
        description  = "Retain last ${var.retain_tagged_count} tagged images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = var.retain_tagged_count
        }
        action = {
          type = "expire"
        }
      }
    ]
  })
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy     = local.lifecycle_policy
}
