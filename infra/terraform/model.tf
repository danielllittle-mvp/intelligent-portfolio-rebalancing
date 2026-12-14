# Self-hosted open-weights model (the "local" route): Ollama on a small EC2 instance in a
# private subnet.  Only the application security group can reach it, so holdings-bearing
# payloads never leave the VPC.  A CPU instance is enough for short intent-parsing prompts.

data "aws_ami" "al2023" {
  most_recent = true
  owners      = ["amazon"]
  filter {
    name   = "name"
    values = ["al2023-ami-*-x86_64"]
  }
}

resource "aws_security_group" "model" {
  name   = "${var.project}-model"
  vpc_id = module.vpc.vpc_id
  ingress {
    from_port       = 11434
    to_port         = 11434
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"] # model download at first boot
  }
}

resource "aws_instance" "model" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = var.model_instance_type
  subnet_id              = module.vpc.private_subnets[0]
  vpc_security_group_ids = [aws_security_group.model.id]
  root_block_device {
    volume_size = 40
    encrypted   = true
  }
  metadata_options {
    http_tokens = "required" # IMDSv2 only
  }
  user_data = <<-EOT
    #!/bin/bash
    curl -fsSL https://ollama.com/install.sh | sh
    mkdir -p /etc/systemd/system/ollama.service.d
    printf '[Service]\nEnvironment="OLLAMA_HOST=0.0.0.0"\n' > /etc/systemd/system/ollama.service.d/override.conf
    systemctl daemon-reload && systemctl restart ollama
    sudo -u ollama ollama pull ${var.local_model}
  EOT
  tags      = { Name = "${var.project}-model" }
}
