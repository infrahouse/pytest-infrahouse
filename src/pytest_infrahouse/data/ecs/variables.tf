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

variable "subnet_public_ids" {
  description = "Public subnet IDs for the service's load balancer, in at least two Availability Zones."
  type        = list(string)
  validation {
    condition     = length(var.subnet_public_ids) >= 2
    error_message = "subnet_public_ids must name at least two subnets. Got: ${length(var.subnet_public_ids)}"
  }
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

variable "zone_id" {
  description = "Route53 zone ID for the service's DNS record and the validation of its certificate."
  type        = string
}

variable "service_name_prefix" {
  description = <<-EOT
    Prefix of the service's name, which the module also gives the cluster and the service's DNS record.
    A random suffix makes the name unique in the account and Region.
  EOT
  type        = string
  default     = "pytest-ecs"
  validation {
    condition = can(regex("^[a-z][a-z0-9-]{0,31}$", var.service_name_prefix))
    error_message = join(" ", [
      "service_name_prefix must start with a lowercase letter, followed by at most 31 lowercase letters,",
      "numbers or hyphens. Got: ${var.service_name_prefix}",
    ])
  }
}

variable "instance_type" {
  description = <<-EOT
    EC2 instance type of the hosts: on-demand, from the standard families (A, C, D, H, I, M, R, T, Z), and
    x86_64, like the module's image. t3.small has 2 vCPUs and 2 GiB: room for the ECS agent, the module's
    service and CloudWatch agent, a test's small task, and the agents an account's Inspector or GuardDuty
    installs through SSM. A t3.micro, the module's default, has 1 GiB with no swap: it thrashed and stopped
    answering while Inspector installed its scanner.
    host_count times its vCPUs must fit in the caller's quota of on-demand standard instances in the
    Region (L-1216C47A): the defaults, 1 host of t3.small, need 2 vCPUs.
  EOT
  type        = string
  default     = "t3.small"
}

variable "host_count" {
  description = <<-EOT
    Number of hosts: the minimum and maximum size of their Auto Scaling group.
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
