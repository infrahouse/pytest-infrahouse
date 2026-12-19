output "cluster_name" {
  description = "Name of the ECS cluster"
  value       = module.ecs.cluster_name
}

output "cluster_arn" {
  description = "ARN of the ECS cluster"
  value       = data.aws_ecs_cluster.this.arn
}

output "service_name" {
  description = "Name of the module's ECS service, which runs behind the load balancer"
  value       = module.ecs.service_name
}

output "autoscaling_group_name" {
  description = "Name of the Auto Scaling group of the cluster's hosts"
  value       = module.ecs.asg_name
}

output "host_count" {
  description = "Number of hosts: the minimum and maximum size of their Auto Scaling group"
  value       = var.host_count
}

output "instance_type" {
  description = "EC2 instance type of the hosts"
  value       = var.instance_type
}

output "subnet_ids" {
  description = "IDs of the hosts' subnets"
  value       = var.subnet_private_ids
}

output "load_balancer_dns_name" {
  description = "DNS name of the service's load balancer"
  value       = module.ecs.load_balancer_dns_name
}

output "dns_hostnames" {
  description = "Hostnames of the service, in the zone of zone_id"
  value       = module.ecs.dns_hostnames
}

output "target_group_arn" {
  description = "ARN of the load balancer's target group of the service"
  value       = module.ecs.target_group_arn
}

output "task_execution_role_arn" {
  description = "ARN of the service's task execution role"
  value       = module.ecs.task_execution_role_arn
}
