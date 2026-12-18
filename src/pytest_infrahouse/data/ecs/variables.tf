variable "region" {
  description = "AWS region where the ECS cluster will be created"
  type        = string
  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[0-9]+$", var.region))
    error_message = "Region must be a valid AWS region (e.g., us-east-1, eu-west-2)."
  }
}

variable "role_arn" {
  description = "Optional IAM role ARN to assume for resource creation. Used for cross-account testing."
  type        = string
  default     = null
  validation {
    condition     = var.role_arn == null ? true : can(regex("^arn:aws:iam::[0-9]{12}:role/", var.role_arn))
    error_message = "role_arn must be a valid IAM role ARN or null."
  }
}

variable "environment" {
  description = "Environment name for resource tagging"
  type        = string
  validation {
    condition     = can(regex("^[a-z0-9-]+$", var.environment))
    error_message = "Environment must contain only lowercase letters, numbers, and hyphens."
  }
}

variable "calling_test" {
  description = "Name of the calling test file for resource tagging and tracking"
  type        = string
}

variable "subnet_private_ids" {
  description = <<-EOT
    Private subnet IDs for the hosts. The hosts reach the ECS, SSM and image registry endpoints through
    the subnets' NAT gateway.
  EOT
  type        = list(string)
  validation {
    condition     = length(var.subnet_private_ids) >= 1
    error_message = "subnet_private_ids must name at least one subnet for the hosts. Got none."
  }
}

variable "cluster_name_prefix" {
  description = "Prefix of the cluster's name. A random suffix makes the name unique in the account and region."
  type        = string
  default     = "pytest-ecs"
  validation {
    condition     = can(regex("^[a-zA-Z][a-zA-Z0-9-]{0,80}$", var.cluster_name_prefix))
    error_message = "cluster_name_prefix must start with a letter and contain only letters, numbers, and hyphens."
  }
}

variable "instance_type" {
  description = <<-EOT
    EC2 instance type of the hosts: on-demand, from the standard families (A, C, D, H, I, M, R, T, Z), and
    x86_64, like the image. t3.small has 2 vCPUs and 2 GiB: room for the ECS agent, a small task and the
    agents an account's Inspector or GuardDuty installs through SSM. A t3.micro's 1 GiB, with no swap,
    thrashed and stopped answering while Inspector installed its scanner.
    host_count times its vCPUs must fit in the caller's quota of on-demand standard instances in the
    Region (L-1216C47A): the defaults, 1 host of t3.small, need 2 vCPUs.
  EOT
  type        = string
  default     = "t3.small"
}

variable "host_count" {
  description = <<-EOT
    Number of hosts: the desired, minimum and maximum size of their Auto Scaling group.
    host_count times the vCPUs of instance_type must fit in the caller's quota of on-demand standard
    instances in the Region (L-1216C47A).
  EOT
  type        = number
  default     = 1
  validation {
    condition     = var.host_count >= 1 && var.host_count <= 10
    error_message = "host_count must be between 1 and 10. Got: ${var.host_count}"
  }
}
