resource "random_id" "suffix" {
  byte_length = 4
}

locals {
  # The module names the cluster, its service, capacity provider and task family, and the service's
  # DNS record after the service.
  service_name = "${var.service_name_prefix}-${random_id.suffix.hex}"
  # busybox's httpd serves a page on the port the module's load balancer forwards to. The image comes
  # from public.ecr.aws: Docker Hub rate-limits image pulls from NAT addresses.
  container_port = 8080
}

module "ecs" {
  source  = "registry.infrahouse.com/infrahouse/ecs/aws"
  version = "8.5.2"
  providers = {
    aws     = aws
    aws.dns = aws
  }
  service_name          = local.service_name
  environment           = var.environment
  load_balancer_subnets = var.subnet_public_ids
  asg_subnets           = var.subnet_private_ids
  zone_id               = var.zone_id
  dns_names             = [local.service_name]
  asg_instance_type     = var.instance_type
  asg_min_size          = var.host_count
  asg_max_size          = var.host_count
  docker_image          = "public.ecr.aws/docker/library/busybox:1.37"
  container_port        = local.container_port
  container_command = [
    "sh", "-c",
    join(" && ", [
      "mkdir -p /www",
      "echo '<html><body>pytest-infrahouse</body></html>' > /www/index.html",
      "exec httpd -f -p ${local.container_port} -h /www",
    ])
  ]
  # The module's default health check runs curl, which busybox doesn't have.
  container_healthcheck_command = "wget -q -O /dev/null http://localhost:${local.container_port}/index.html || exit 1"
  # The module's alarms need an address; example.com receives no mail, like in the module's own tests.
  alarm_emails = ["test@example.com"]
  # terraform destroy must delete the access-log bucket with the logs in it.
  access_log_force_destroy = true
}
