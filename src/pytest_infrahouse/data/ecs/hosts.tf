resource "aws_security_group" "hosts" {
  name_prefix = "${local.cluster_name}-hosts-"
  description = "Hosts of ECS cluster ${local.cluster_name}: no inbound rule"
  vpc_id      = data.aws_subnet.selected.vpc_id

  tags = {
    Name = "${local.cluster_name}-hosts"
  }
}

resource "aws_vpc_security_group_egress_rule" "hosts" {
  security_group_id = aws_security_group.hosts.id
  description       = "ECS, SSM and image registries, through the NAT gateway"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

locals {
  host_tags = merge(
    data.aws_default_tags.provider.tags,
    {
      Name = "${local.cluster_name}-host"
    }
  )
}

resource "aws_launch_template" "hosts" {
  name_prefix   = "${local.cluster_name}-"
  image_id      = data.aws_ami.selected.id
  instance_type = var.instance_type

  # Naming the cluster makes the hosts depend on it, so Terraform destroys the hosts before the cluster.
  user_data = base64encode(
    <<-EOT
      #!/bin/bash
      echo "ECS_CLUSTER=${aws_ecs_cluster.this.name}" >> /etc/ecs/ecs.config
    EOT
  )

  iam_instance_profile {
    arn = module.instance_profile.instance_profile_arn
  }
  vpc_security_group_ids = [aws_security_group.hosts.id]

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required"
    # The ECS agent uses the host's network. A container in bridge mode is one hop further, so a limit
    # of 1 keeps tasks away from the host's credentials.
    http_put_response_hop_limit = 1
  }

  block_device_mappings {
    device_name = data.aws_ami.selected.root_device_name
    ebs {
      encrypted             = true
      volume_type           = "gp3"
      delete_on_termination = true
    }
  }

  tag_specifications {
    resource_type = "instance"
    tags          = local.host_tags
  }
  tag_specifications {
    resource_type = "volume"
    tags          = local.host_tags
  }
}

resource "aws_autoscaling_group" "hosts" {
  name_prefix         = "${local.cluster_name}-"
  min_size            = var.host_count
  max_size            = var.host_count
  desired_capacity    = var.host_count
  vpc_zone_identifier = var.subnet_private_ids

  launch_template {
    id      = aws_launch_template.hosts.id
    version = aws_launch_template.hosts.latest_version
  }

  # The launch template tags the hosts and their volumes; these tags are the group's own.
  dynamic "tag" {
    for_each = data.aws_default_tags.provider.tags
    content {
      key                 = tag.key
      value               = tag.value
      propagate_at_launch = false
    }
  }
}
