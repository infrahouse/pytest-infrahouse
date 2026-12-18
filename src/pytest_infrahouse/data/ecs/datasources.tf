data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

# The provider's default_tags don't reach an Auto Scaling group or the instances it launches.
data "aws_default_tags" "provider" {}

data "aws_subnet" "selected" {
  id = var.subnet_private_ids[0]
}

# AWS's recommended ECS-optimized Amazon Linux 2023 image, from its public SSM parameter: this finds
# the image without naming its owner's account.
data "aws_ssm_parameter" "image_id" {
  name = "/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id"
}

data "aws_ami" "selected" {
  filter {
    name   = "image-id"
    values = [data.aws_ssm_parameter.image_id.insecure_value]
  }
}
