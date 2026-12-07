terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = { source = "hashicorp/aws", version = ">= 6.0" }
  }
}

provider "aws" {
  region  = "eu-central-1"
  profile = "es-daniel"
  default_tags {
    tags = { Application = "notes-site" }
  }
}

variable "domain" {
  type    = string
  default = "notes.daniel.equistamp.io"
}

variable "zone_id" {
  type    = string
  default = "Z0510954KEH625G2A0FQ"
}

# Shares the memory deployment's subnet; owns nothing of it.
variable "subnet_id" {
  type    = string
  default = "subnet-0756bd5edd0668ad6"
}

variable "ssh_public_key" {
  type = string
}

variable "ssh_cidr" {
  description = "Where rsync/ssh may come from, e.g. your current IP /32."
  type        = string
}

variable "basic_auth_hash" {
  description = "bcrypt hash of the shared reader password."
  type        = string
  sensitive   = true
}

data "aws_subnet" "this" {
  id = var.subnet_id
}

data "aws_ami" "al2023" {
  most_recent = true
  owners      = ["amazon"]
  filter {
    name   = "name"
    values = ["al2023-ami-2023*-arm64"]
  }
}

resource "aws_security_group" "site" {
  name   = "notes-site"
  vpc_id = data.aws_subnet.this.vpc_id

  ingress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.ssh_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_key_pair" "site" {
  key_name   = "notes-site"
  public_key = var.ssh_public_key
}

resource "aws_instance" "site" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t4g.nano"
  subnet_id              = var.subnet_id
  vpc_security_group_ids = [aws_security_group.site.id]
  key_name               = aws_key_pair.site.key_name

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_size = 8
    encrypted   = true
  }

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    domain          = var.domain
    basic_auth_hash = var.basic_auth_hash
  })

  # Setup was finished by hand after the first boot; don't rebuild the box for template edits or new AMIs.
  lifecycle {
    ignore_changes = [user_data, ami]
  }

  tags = { Name = "notes-site" }
}

resource "aws_eip" "site" {
  instance = aws_instance.site.id
  domain   = "vpc"
}

resource "aws_route53_record" "site" {
  zone_id = var.zone_id
  name    = var.domain
  type    = "A"
  ttl     = 300
  records = [aws_eip.site.public_ip]
}

output "public_ip" {
  value = aws_eip.site.public_ip
}

output "url" {
  value = "https://${var.domain}"
}
