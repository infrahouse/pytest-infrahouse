output "cluster_name" {
  description = "Name of the ECS cluster"
  value       = aws_ecs_cluster.this.name
}

output "cluster_arn" {
  description = "ARN of the ECS cluster"
  value       = aws_ecs_cluster.this.arn
}

output "autoscaling_group_name" {
  description = "Name of the Auto Scaling group of the cluster's hosts"
  value       = aws_autoscaling_group.hosts.name
}

output "host_count" {
  description = "Number of hosts in the Auto Scaling group"
  value       = var.host_count
}

output "instance_type" {
  description = "EC2 instance type of the hosts"
  value       = var.instance_type
}

output "image_id" {
  description = "ID of the hosts' image: AWS's recommended ECS-optimized Amazon Linux 2023 at apply"
  value       = data.aws_ami.selected.id
}

output "instance_role_arn" {
  description = "ARN of the hosts' IAM role"
  value       = module.instance_profile.instance_role_arn
}

output "security_group_id" {
  description = "ID of the hosts' security group, which has no inbound rule. For tasks in awsvpc network mode."
  value       = aws_security_group.hosts.id
}

output "subnet_ids" {
  description = "IDs of the hosts' subnets. For tasks in awsvpc network mode."
  value       = var.subnet_private_ids
}
