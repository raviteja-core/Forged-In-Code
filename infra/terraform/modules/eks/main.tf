data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

data "aws_iam_policy_document" "eks_kms" {
  statement {
    sid       = "EnableAccountRootManagement"
    effect    = "Allow"
    actions   = ["kms:*"]
    resources = ["*"]

    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }

  statement {
    sid    = "AllowCloudWatchLogsEncryption"
    effect = "Allow"
    actions = [
      "kms:Encrypt*",
      "kms:Decrypt*",
      "kms:ReEncrypt*",
      "kms:GenerateDataKey*",
      "kms:Describe*",
    ]
    resources = ["*"]

    principals {
      type        = "Service"
      identifiers = ["logs.${data.aws_region.current.name}.amazonaws.com"]
    }

    condition {
      test     = "ArnEquals"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values = [
        "arn:aws:logs:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:log-group:/aws/eks/${var.cluster_name}/cluster",
      ]
    }
  }
}

resource "aws_kms_key" "eks" {
  description             = "KMS key for EKS ${var.cluster_name} Kubernetes secrets and control-plane logs encryption"
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy                  = data.aws_iam_policy_document.eks_kms.json

  tags = merge(var.tags, {
    Name = "${var.cluster_name}-secrets-kms"
  })
}

resource "aws_kms_alias" "eks" {
  name          = "alias/${var.cluster_name}-eks-secrets"
  target_key_id = aws_kms_key.eks.key_id
}

resource "aws_cloudwatch_log_group" "cluster" {
  name              = "/aws/eks/${var.cluster_name}/cluster"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.eks.arn

  tags = var.tags
}

# --- Cluster IAM Role ---

data "aws_iam_policy_document" "cluster_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "cluster" {
  name               = "${var.cluster_name}-cluster-role"
  assume_role_policy = data.aws_iam_policy_document.cluster_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "cluster_policy" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_iam_role_policy_attachment" "cluster_vpc_resource_controller" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSVPCResourceController"
}

# --- EKS Cluster ---

resource "aws_eks_cluster" "this" {
  name     = var.cluster_name
  version  = var.kubernetes_version
  role_arn = aws_iam_role.cluster.arn

  vpc_config {
    subnet_ids              = var.subnet_ids
    endpoint_private_access = var.endpoint_private_access
    endpoint_public_access  = var.endpoint_public_access
    public_access_cidrs     = var.endpoint_public_access ? var.endpoint_public_access_cidrs : null
  }

  access_config {
    authentication_mode                         = "API_AND_CONFIG_MAP"
    bootstrap_cluster_creator_admin_permissions = false
  }

  encryption_config {
    resources = ["secrets"]
    provider {
      key_arn = aws_kms_key.eks.arn
    }
  }

  enabled_cluster_log_types = [
    "api",
    "audit",
    "authenticator",
    "controllerManager",
    "scheduler",
  ]

  tags = var.tags

  depends_on = [
    aws_iam_role_policy_attachment.cluster_policy,
    aws_iam_role_policy_attachment.cluster_vpc_resource_controller,
    aws_cloudwatch_log_group.cluster,
  ]
}

# --- EKS Managed Add-ons ---

resource "aws_eks_addon" "vpc_cni" {
  cluster_name  = aws_eks_cluster.this.name
  addon_name    = "vpc-cni"
  addon_version = var.addon_versions.vpc_cni
  # Enable Kubernetes NetworkPolicy enforcement in Amazon VPC CNI.
  configuration_values = jsonencode({
    enableNetworkPolicy = "true"
  })
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "PRESERVE"
  tags                        = var.tags
}

resource "aws_eks_addon" "coredns" {
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = "coredns"
  addon_version               = var.addon_versions.coredns
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "PRESERVE"
  tags                        = var.tags

  depends_on = [aws_eks_node_group.control]
}

resource "aws_eks_addon" "kube_proxy" {
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = "kube-proxy"
  addon_version               = var.addon_versions.kube_proxy
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "PRESERVE"
  tags                        = var.tags
}

resource "aws_eks_addon" "pod_identity_agent" {
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = "eks-pod-identity-agent"
  addon_version               = var.addon_versions.eks_pod_identity_agent
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "PRESERVE"
  tags                        = var.tags
}

# --- Separate Node Group IAM Roles ---

data "aws_iam_policy_document" "node_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "control_nodes" {
  name               = "${var.cluster_name}-control-node-role"
  assume_role_policy = data.aws_iam_policy_document.node_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "control_worker" {
  role       = aws_iam_role.control_nodes.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"
}

resource "aws_iam_role_policy_attachment" "control_cni" {
  role       = aws_iam_role.control_nodes.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
}

resource "aws_iam_role_policy_attachment" "control_ecr_ro" {
  role       = aws_iam_role.control_nodes.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

# Runner nodes receive ONLY minimal EKS/CNI/ECR-pull node policies.
# No RDS, Redis, S3, or Secrets Manager permissions exist on this role.
resource "aws_iam_role" "runner_nodes" {
  name               = "${var.cluster_name}-runner-node-role"
  assume_role_policy = data.aws_iam_policy_document.node_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "runner_worker" {
  role       = aws_iam_role.runner_nodes.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"
}

resource "aws_iam_role_policy_attachment" "runner_cni" {
  role       = aws_iam_role.runner_nodes.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
}

resource "aws_iam_role_policy_attachment" "runner_ecr_ro" {
  role       = aws_iam_role.runner_nodes.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

# --- Launch Templates (IMDSv2 hop_limit=1 enforced on both; gVisor config on runner) ---

resource "aws_launch_template" "control" {
  name_prefix = "${var.cluster_name}-control-"
  description = "Launch template for ForgeRun EKS control-plane worker nodes"

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # Enforce IMDSv2
    http_put_response_hop_limit = 1          # Block pods from reaching EC2 metadata; use EKS Pod Identity instead
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = 50
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  vpc_security_group_ids = [
    aws_eks_cluster.this.vpc_config[0].cluster_security_group_id,
    var.control_node_security_group_id,
  ]

  tag_specifications {
    resource_type = "instance"
    tags = merge(var.tags, {
      Name                    = "${var.cluster_name}-control-node"
      "forgerun.io/node-pool" = "control"
    })
  }

  tags = var.tags
}

locals {
  # Production recommendation: bake runsc + containerd-shim-runsc-v1 directly into a custom
  # AL2023 AMI with Packer and pass its ID via var.runner_ami_id (ami_type = "CUSTOM").
  # EKS AL2023 custom AMIs require an application/node.eks.aws NodeConfig MIME part so
  # nodeadm joins the cluster with the expected kubelet labels and taints.
  runner_user_data = base64encode(<<-EOF
    MIME-Version: 1.0
    Content-Type: multipart/mixed; boundary="//"

    --//
    Content-Type: application/node.eks.aws

    ---
    apiVersion: node.eks.aws/v1alpha1
    kind: NodeConfig
    spec:
      cluster:
        name: ${aws_eks_cluster.this.name}
        apiServerEndpoint: ${aws_eks_cluster.this.endpoint}
        certificateAuthority: ${aws_eks_cluster.this.certificate_authority[0].data}
        cidr: ${aws_eks_cluster.this.kubernetes_network_config[0].service_ipv4_cidr}
      kubelet:
        flags:
          - --node-labels=dedicated=runner,sandbox.forgerun.io/gvisor-enabled=true,forgerun.io/node-pool=runner
          - --register-with-taints=dedicated=runner:NoSchedule

    --//
    Content-Type: text/x-shellscript; charset="us-ascii"

    #!/usr/bin/env bash
    set -euo pipefail

    # Pinned gVisor release tag (never 'latest').
    # Production deployments MUST install verified runsc & containerd-shim-runsc-v1
    # from a custom Packer-baked AMI or internal signed S3 mirror with SHA-256 verification.
    GVISOR_RELEASE="${var.gvisor_release_tag}"
    CONTAINERD_CFG="/etc/containerd/config.toml"

    echo "[forgerun-runner] Configuring containerd runsc runtime handler (expected release: $${GVISOR_RELEASE})"

    if ! command -v runsc >/dev/null 2>&1 || ! command -v containerd-shim-runsc-v1 >/dev/null 2>&1; then
      echo "[forgerun-runner] ERROR: runsc / containerd-shim-runsc-v1 not pre-baked in AMI." >&2
      echo "[forgerun-runner] Bake pinned gVisor $${GVISOR_RELEASE} with SHA-256 verification into your runner AMI." >&2
      exit 1
    fi

    if ! grep -q 'runtimes.runsc' "$${CONTAINERD_CFG}"; then
      cat <<'TOML' >> "$${CONTAINERD_CFG}"

    [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc]
      runtime_type = "io.containerd.runsc.v1"
      [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc.options]
        TypeUrl = "io.containerd.runsc.v1.options"
        ConfigPath = "/etc/containerd/runsc.toml"
    TOML

      cat <<'RUNSC' > /etc/containerd/runsc.toml
    [runsc_config]
      network = "sandbox"
      platform = "systrap"
      file-access = "exclusive"
      overlay2 = "all:memory"
    RUNSC

      systemctl restart containerd
    fi

    echo "[forgerun-runner] Verified runsc: $(runsc --version | head -n 1)"
    --//--
  EOF
  )
}

resource "aws_launch_template" "runner" {
  name_prefix = "${var.cluster_name}-runner-"
  description = "Launch template for dedicated, tainted gVisor sandbox runner nodes"
  image_id    = var.runner_ami_id

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # Enforce IMDSv2
    http_put_response_hop_limit = 1          # Prevent sandbox pods from reaching node IAM metadata even if NetworkPolicy were bypassed
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = 100
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  vpc_security_group_ids = [
    aws_eks_cluster.this.vpc_config[0].cluster_security_group_id,
    var.runner_node_security_group_id,
  ]

  user_data = local.runner_user_data

  tag_specifications {
    resource_type = "instance"
    tags = merge(var.tags, {
      Name                    = "${var.cluster_name}-runner-node"
      "forgerun.io/node-pool" = "runner"
    })
  }

  tags = var.tags
}

# --- Separate Managed Node Groups ---

resource "aws_eks_node_group" "control" {
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "${var.cluster_name}-control"
  node_role_arn   = aws_iam_role.control_nodes.arn
  subnet_ids      = var.subnet_ids
  instance_types  = var.control_node_instance_types
  capacity_type   = "ON_DEMAND"

  launch_template {
    id      = aws_launch_template.control.id
    version = aws_launch_template.control.latest_version
  }

  scaling_config {
    desired_size = var.control_node_scaling.desired_size
    min_size     = var.control_node_scaling.min_size
    max_size     = var.control_node_scaling.max_size
  }

  update_config {
    max_unavailable = 1
  }

  labels = {
    "forgerun.io/node-pool" = "control"
  }

  tags = merge(var.tags, {
    "forgerun.io/node-pool" = "control"
  })

  depends_on = [
    aws_iam_role_policy_attachment.control_worker,
    aws_iam_role_policy_attachment.control_cni,
    aws_iam_role_policy_attachment.control_ecr_ro,
  ]
}

resource "aws_eks_node_group" "runner" {
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "${var.cluster_name}-runner"
  node_role_arn   = aws_iam_role.runner_nodes.arn
  subnet_ids      = var.subnet_ids
  instance_types  = var.runner_node_instance_types
  capacity_type   = "ON_DEMAND"
  # When a custom pre-baked gVisor runner AMI is passed via runner_ami_id, EKS requires CUSTOM.
  ami_type        = var.runner_ami_id != null ? "CUSTOM" : "AL2023_x86_64_STANDARD"

  launch_template {
    id      = aws_launch_template.runner.id
    version = aws_launch_template.runner.latest_version
  }

  scaling_config {
    desired_size = var.runner_node_scaling.desired_size
    min_size     = var.runner_node_scaling.min_size
    max_size     = var.runner_node_scaling.max_size
  }

  update_config {
    max_unavailable = 1
  }

  # Matches deploy/runtimeclasses/gvisor.yaml and deploy/policies/runner-job-template.yaml
  labels = {
    "dedicated"                          = "runner"
    "sandbox.forgerun.io/gvisor-enabled" = "true"
    "forgerun.io/node-pool"              = "runner"
  }

  taint {
    key    = "dedicated"
    value  = "runner"
    effect = "NO_SCHEDULE"
  }

  tags = merge(var.tags, {
    "forgerun.io/node-pool" = "runner"
  })

  depends_on = [
    aws_iam_role_policy_attachment.runner_worker,
    aws_iam_role_policy_attachment.runner_cni,
    aws_iam_role_policy_attachment.runner_ecr_ro,
  ]
}
