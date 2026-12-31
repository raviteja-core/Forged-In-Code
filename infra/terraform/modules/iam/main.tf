# --- Shared EKS Pod Identity Trust Policy ---
# Note: NO IAM role or Pod Identity association is ever created for `forge-runner`.
# Untrusted sandbox workloads MUST have zero AWS permissions.

data "aws_iam_policy_document" "pod_identity_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession"]

    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

locals {
  secret_kms_arns = compact(distinct(concat(
    var.app_secrets_kms_key_arns,
    var.s3_kms_key_arn != null ? [var.s3_kms_key_arn] : []
  )))
}

# 1. API service: read DB & Redis secrets + read-only access to S3 artifacts/logs (plus KMS decrypt)
resource "aws_iam_role" "api" {
  name               = "${var.name_prefix}-pod-api-role"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "ReadRuntimeSecrets"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [var.db_secret_arn, var.redis_secret_arn]
  }

  statement {
    sid       = "ReadArtifactsAndLogs"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${var.artifacts_bucket_arn}/artifacts/*", "${var.artifacts_bucket_arn}/logs/*"]
  }

  dynamic "statement" {
    for_each = length(local.secret_kms_arns) > 0 ? [1] : []
    content {
      sid       = "DecryptSecretsAndArtifacts"
      effect    = "Allow"
      actions   = ["kms:Decrypt"]
      resources = local.secret_kms_arns
    }
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "${var.name_prefix}-pod-api-policy"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

resource "aws_eks_pod_identity_association" "api" {
  cluster_name    = var.cluster_name
  namespace       = var.control_namespace
  service_account = "forgerun-api"
  role_arn        = aws_iam_role.api.arn
  tags            = var.tags
}

# 2. Outbox Publisher: read DB secret ONLY (no S3, no ECR, no Redis)
resource "aws_iam_role" "outbox_publisher" {
  name               = "${var.name_prefix}-pod-outbox-role"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "outbox_publisher" {
  statement {
    sid       = "ReadDatabaseSecret"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [var.db_secret_arn]
  }

  dynamic "statement" {
    for_each = length(var.app_secrets_kms_key_arns) > 0 ? [1] : []
    content {
      sid       = "DecryptDatabaseSecret"
      effect    = "Allow"
      actions   = ["kms:Decrypt"]
      resources = var.app_secrets_kms_key_arns
    }
  }
}

resource "aws_iam_role_policy" "outbox_publisher" {
  name   = "${var.name_prefix}-pod-outbox-policy"
  role   = aws_iam_role.outbox_publisher.id
  policy = data.aws_iam_policy_document.outbox_publisher.json
}

resource "aws_eks_pod_identity_association" "outbox_publisher" {
  cluster_name    = var.cluster_name
  namespace       = var.control_namespace
  service_account = "forgerun-outbox-publisher"
  role_arn        = aws_iam_role.outbox_publisher.arn
  tags            = var.tags
}

# 3. Execution Controller: read DB secret + read-only ECR metadata describe (NO S3 write, NO wildcard)
resource "aws_iam_role" "execution_controller" {
  name               = "${var.name_prefix}-pod-controller-role"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "execution_controller" {
  statement {
    sid       = "ReadDatabaseSecret"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [var.db_secret_arn]
  }

  statement {
    sid       = "DescribePinnedRunnerImages"
    effect    = "Allow"
    actions   = ["ecr:DescribeImages", "ecr:DescribeRepositories"]
    resources = var.ecr_repository_arns
  }

  dynamic "statement" {
    for_each = length(var.app_secrets_kms_key_arns) > 0 ? [1] : []
    content {
      sid       = "DecryptDatabaseSecret"
      effect    = "Allow"
      actions   = ["kms:Decrypt"]
      resources = var.app_secrets_kms_key_arns
    }
  }
}

resource "aws_iam_role_policy" "execution_controller" {
  name   = "${var.name_prefix}-pod-controller-policy"
  role   = aws_iam_role.execution_controller.id
  policy = data.aws_iam_policy_document.execution_controller.json
}

resource "aws_eks_pod_identity_association" "execution_controller" {
  cluster_name    = var.cluster_name
  namespace       = var.control_namespace
  service_account = "forgerun-execution-controller"
  role_arn        = aws_iam_role.execution_controller.arn
  tags            = var.tags
}

# 4. Result Collector: read DB secret + write execution artifacts & large logs to S3
resource "aws_iam_role" "result_collector" {
  name               = "${var.name_prefix}-pod-collector-role"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "result_collector" {
  statement {
    sid       = "ReadDatabaseSecret"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [var.db_secret_arn]
  }

  statement {
    sid       = "WriteArtifactsAndLogs"
    effect    = "Allow"
    actions   = ["s3:PutObject", "s3:AbortMultipartUpload"]
    resources = ["${var.artifacts_bucket_arn}/artifacts/*", "${var.artifacts_bucket_arn}/logs/*"]
  }

  dynamic "statement" {
    for_each = length(local.secret_kms_arns) > 0 ? [1] : []
    content {
      sid       = "EncryptAndDecryptKms"
      effect    = "Allow"
      actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
      resources = local.secret_kms_arns
    }
  }
}

resource "aws_iam_role_policy" "result_collector" {
  name   = "${var.name_prefix}-pod-collector-policy"
  role   = aws_iam_role.result_collector.id
  policy = data.aws_iam_policy_document.result_collector.json
}

resource "aws_eks_pod_identity_association" "result_collector" {
  cluster_name    = var.cluster_name
  namespace       = var.control_namespace
  service_account = "forgerun-result-collector"
  role_arn        = aws_iam_role.result_collector.arn
  tags            = var.tags
}

# 5. Scheduler: read Redis secret ONLY (no DB, no S3, no ECR)
resource "aws_iam_role" "scheduler" {
  name               = "${var.name_prefix}-pod-scheduler-role"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "ReadRedisSecret"
    effect    = "Allow"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [var.redis_secret_arn]
  }

  dynamic "statement" {
    for_each = length(var.app_secrets_kms_key_arns) > 0 ? [1] : []
    content {
      sid       = "DecryptRedisSecret"
      effect    = "Allow"
      actions   = ["kms:Decrypt"]
      resources = var.app_secrets_kms_key_arns
    }
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "${var.name_prefix}-pod-scheduler-policy"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

resource "aws_eks_pod_identity_association" "scheduler" {
  cluster_name    = var.cluster_name
  namespace       = var.control_namespace
  service_account = "forgerun-scheduler"
  role_arn        = aws_iam_role.scheduler.arn
  tags            = var.tags
}

# --- GitHub Actions OIDC Provider & Least-Privilege Deploy Role (NO long-lived keys) ---

resource "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_oidc_provider ? 1 : 0

  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = ["6938fd4d98bab03faadb97b34396831e3780aea1"] # AWS/GitHub documented root CA thumbprint

  tags = var.tags
}

locals {
  github_oidc_provider_arn = var.create_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : var.existing_github_oidc_provider_arn
  github_oidc_subjects = [
    for env_name in var.github_environments : "repo:${var.github_repository}:environment:${env_name}"
  ]
}

data "aws_iam_policy_document" "github_deploy_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.github_oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = local.github_oidc_subjects
    }
  }
}

resource "aws_iam_role" "github_deploy" {
  name                 = "${var.name_prefix}-github-deploy-role"
  assume_role_policy   = data.aws_iam_policy_document.github_deploy_assume.json
  max_session_duration = 3600

  tags = var.tags
}

data "aws_iam_policy_document" "github_deploy" {
  statement {
    sid       = "EcrAuthToken"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"] # AWS requires '*' for GetAuthorizationToken
  }

  statement {
    sid    = "EcrPushImmutableImages"
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:CompleteLayerUpload",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
      "ecr:BatchGetImage",
      "ecr:DescribeImages",
    ]
    resources = var.ecr_repository_arns
  }

  statement {
    sid       = "EksDescribeCluster"
    effect    = "Allow"
    actions   = ["eks:DescribeCluster"]
    resources = [var.eks_cluster_arn]
  }
}

resource "aws_iam_role_policy" "github_deploy" {
  name   = "${var.name_prefix}-github-deploy-policy"
  role   = aws_iam_role.github_deploy.id
  policy = data.aws_iam_policy_document.github_deploy.json
}
