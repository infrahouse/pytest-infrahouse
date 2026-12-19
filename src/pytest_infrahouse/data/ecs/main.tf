resource "random_id" "suffix" {
  byte_length = 4
}

locals {
  # The module names the cluster, its service, capacity provider and task family after the service.
  service_name = "${var.service_name_prefix}-${random_id.suffix.hex}"
  # The service's hostname in the zone. It must be known at plan, unlike the random suffix: the module keys
  # its certificate's validation records by hostname. subzone is new for each session, so the name is unique.
  dns_name = "ecs"
  # The module's load-balancer access-log bucket must replicate to another Region, as in its own tests.
  replication_region = var.region == "us-east-1" ? "us-west-2" : "us-east-1"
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
  dns_names             = [local.dns_name]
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
  alarm_emails       = ["test@example.com"]
  replication_region = local.replication_region
  # terraform destroy must delete the access-log buckets with the logs in them.
  access_log_force_destroy = true
}
