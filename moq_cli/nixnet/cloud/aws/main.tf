locals {
  regions        = toset([for node in values(var.nodes) : node.region])
  ssh_public_key = trimspace(file(pathexpand(var.public_key_path)))
}

data "aws_ami" "ubuntu" {
  for_each    = local.regions
  region      = each.key
  most_recent = true
  owners      = ["099720109477"]

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-amd64-server-*"]
  }
}

resource "aws_key_pair" "ssh" {
  for_each        = local.regions
  region          = each.key
  key_name_prefix = "nixnet-"
  public_key      = local.ssh_public_key
}

resource "aws_vpc" "region" {
  for_each                         = local.regions
  region                           = each.key
  cidr_block                       = "10.64.0.0/16"
  assign_generated_ipv6_cidr_block = true
  enable_dns_support               = true
  enable_dns_hostnames             = true

  tags = {
    Name = "nixnet-${each.key}"
  }
}

resource "aws_subnet" "public" {
  for_each                = local.regions
  region                  = each.key
  vpc_id                  = aws_vpc.region[each.key].id
  cidr_block              = "10.64.1.0/24"
  ipv6_cidr_block         = cidrsubnet(aws_vpc.region[each.key].ipv6_cidr_block, 8, 0)
  map_public_ip_on_launch = true

  tags = {
    Name = "nixnet-public-${each.key}"
  }
}

resource "aws_internet_gateway" "region" {
  for_each = local.regions
  region   = each.key
  vpc_id   = aws_vpc.region[each.key].id

  tags = {
    Name = "nixnet-${each.key}"
  }
}

resource "aws_route_table" "public" {
  for_each = local.regions
  region   = each.key
  vpc_id   = aws_vpc.region[each.key].id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.region[each.key].id
  }

  route {
    ipv6_cidr_block = "::/0"
    gateway_id      = aws_internet_gateway.region[each.key].id
  }

  tags = {
    Name = "nixnet-public-${each.key}"
  }
}

resource "aws_route_table_association" "public" {
  for_each       = local.regions
  region         = each.key
  subnet_id      = aws_subnet.public[each.key].id
  route_table_id = aws_route_table.public[each.key].id
}

resource "aws_security_group" "nodes" {
  for_each    = local.regions
  region      = each.key
  name        = "nixnet-nodes"
  description = "SSH and configured NixNet ingress"
  vpc_id      = aws_vpc.region[each.key].id

  ingress {
    description      = "SSH from anywhere"
    from_port        = 22
    to_port          = 22
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  ingress {
    description = "ICMP echo requests from anywhere"
    from_port   = 8
    to_port     = 0
    protocol    = "icmp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description      = "ICMPv6 from anywhere"
    from_port        = -1
    to_port          = -1
    protocol         = "icmpv6"
    ipv6_cidr_blocks = ["::/0"]
  }

  dynamic "ingress" {
    for_each = var.ingress_rules
    content {
      description      = ingress.value.description
      from_port        = ingress.value.from_port
      to_port          = ingress.value.to_port
      protocol         = ingress.value.protocol
      cidr_blocks      = can(cidrnetmask(ingress.value.cidr)) ? [ingress.value.cidr] : []
      ipv6_cidr_blocks = can(cidrnetmask(ingress.value.cidr)) ? [] : [ingress.value.cidr]
    }
  }

  egress {
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = {
    Name = "nixnet-nodes-${each.key}"
  }
}

resource "aws_instance" "nodes" {
  for_each                    = var.nodes
  region                      = each.value.region
  ami                         = data.aws_ami.ubuntu[each.value.region].id
  instance_type               = each.value.instance_type
  key_name                    = aws_key_pair.ssh[each.value.region].key_name
  subnet_id                   = aws_subnet.public[each.value.region].id
  vpc_security_group_ids      = [aws_security_group.nodes[each.value.region].id]
  associate_public_ip_address = true
  source_dest_check           = each.value.role != "relay"
  ipv6_address_count          = 1
  user_data                   = file("${path.module}/cloud-init.yaml")
  user_data_replace_on_change = true

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = 20
    encrypted             = true
    delete_on_termination = true
  }

  lifecycle {
    ignore_changes = [ami]
  }

  tags = {
    Name = each.key
    Role = each.value.role
  }

  # First-boot package installation needs the subnet's Internet route.
  depends_on = [aws_route_table_association.public]
}
