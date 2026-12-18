resource "random_id" "cluster_suffix" {
  byte_length = 4
}

locals {
  cluster_name = "${var.cluster_name_prefix}-${random_id.cluster_suffix.hex}"
}

# No capacity provider: the hosts are a fixed group, and tests run tasks with the EC2 launch type.
resource "aws_ecs_cluster" "this" {
  name = local.cluster_name

  # Container Insights writes to CloudWatch log groups that outlive terraform destroy.
  setting {
    name  = "containerInsights"
    value = "disabled"
  }
}
