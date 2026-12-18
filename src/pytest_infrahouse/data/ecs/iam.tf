locals {
  account_arn_suffix = "${var.region}:${data.aws_caller_identity.current.account_id}"
  arn_prefix         = "arn:${data.aws_partition.current.partition}"
}

# What the ECS agent on the hosts needs: AmazonEC2ContainerServiceforEC2Role, scoped to the cluster
# where an action allows it. CreateCluster and TagResource are left out: ECS_CLUSTER names an existing
# cluster, and the agent tags nothing.
data "aws_iam_policy_document" "hosts" {
  statement {
    sid = "DiscoverPollEndpoint"
    # DiscoverPollEndpoint has no resource type.
    actions   = ["ecs:DiscoverPollEndpoint"]
    resources = ["*"]
  }
  statement {
    sid = "ClusterMembership"
    actions = [
      "ecs:DeregisterContainerInstance",
      "ecs:RegisterContainerInstance",
      "ecs:SubmitAttachmentStateChanges",
      "ecs:SubmitContainerStateChange",
      "ecs:SubmitTaskStateChange",
    ]
    resources = [aws_ecs_cluster.this.arn]
  }
  statement {
    sid = "ContainerInstance"
    actions = [
      "ecs:Poll",
      "ecs:StartTelemetrySession",
    ]
    resources = [
      "${local.arn_prefix}:ecs:${local.account_arn_suffix}:container-instance/${aws_ecs_cluster.this.name}/*"
    ]
  }
  # A task definition without an execution role pulls private ECR images and writes awslogs streams
  # with the hosts' credentials. Neither can be scoped to the cluster, so they are scoped to the
  # account and the Region.
  statement {
    sid = "EcrAuthorizationToken"
    # GetAuthorizationToken has no resource type.
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "EcrPull"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]
    resources = ["${local.arn_prefix}:ecr:${local.account_arn_suffix}:repository/*"]
  }
  statement {
    sid = "TaskLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = [
      "${local.arn_prefix}:logs:${local.account_arn_suffix}:log-group:*",
      "${local.arn_prefix}:logs:${local.account_arn_suffix}:log-group:*:log-stream:*",
    ]
  }
}

module "instance_profile" {
  source       = "registry.infrahouse.com/infrahouse/instance-profile/aws"
  version      = "2.0.0"
  profile_name = "${local.cluster_name}-hosts"
  permissions  = data.aws_iam_policy_document.hosts.json
  # AmazonSSMManagedInstanceCore: Session Manager and GuardDuty's automated runtime agent reach the
  # hosts through SSM.
  enable_ssm = true
}
