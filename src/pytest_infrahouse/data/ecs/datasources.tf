# The module outputs the cluster's name, not its ARN.
data "aws_ecs_cluster" "this" {
  cluster_name = module.ecs.cluster_name
}
