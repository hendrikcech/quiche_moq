variable "public_key_path" {
  description = "Path to the SSH public key imported into each region."
  type        = string
  default     = "~/.ssh/id_ed25519.pub"
}

variable "nodes" {
  description = "Named EC2 nodes to create. Each node gets port 8080 unless overridden."
  type = map(object({
    role          = string
    region        = string
    instance_type = string
    port          = optional(number, 8080)
  }))
  validation {
    condition = (
      length([for node in values(var.nodes) : node.role if node.role == "publisher"]) == 1 &&
      alltrue([
        for name, node in var.nodes :
        can(regex("^[A-Za-z0-9][A-Za-z0-9-]{0,62}$", name)) &&
        name != "client" &&
        !(node.role == "relay" && contains(["server", "origin"], name)) &&
        contains(["relay", "publisher"], node.role) &&
        can(regex("^[a-z]{2}(-[a-z0-9]+)+-[0-9]+$", node.region)) &&
        trimspace(node.instance_type) != "" &&
        node.port >= 1024 && node.port <= 65535 &&
        node.port == floor(node.port)
      ])
    )
    error_message = "Configure one publisher and any relays with unique, non-reserved names, AWS regions, instance types, and ports 1024-65535."
  }
}

variable "relay_chain" {
  description = "Relay node keys ordered from publisher towards client."
  type        = list(string)
}

variable "client" {
  description = "Runtime client SSH configuration."
  type = object({
    role      = string
    ssh       = string
    clock_ssh = string
  })
  validation {
    condition     = var.client.role == "client" && trimspace(var.client.ssh) != ""
    error_message = "client must specify role client and a non-empty SSH target."
  }
}

variable "ingress_rules" {
  description = "Additional IPv4 or IPv6 ingress rules shared by the nodes."
  type = list(object({
    protocol    = string
    from_port   = number
    to_port     = number
    cidr        = string
    description = optional(string, "Configured ingress")
  }))
  default = [{
    protocol    = "udp"
    from_port   = 1024
    to_port     = 65535
    cidr        = "0.0.0.0/0"
    description = "NixNet UDP traffic"
    }, {
    protocol    = "udp"
    from_port   = 1024
    to_port     = 65535
    cidr        = "::/0"
    description = "NixNet UDP traffic"
  }]

  validation {
    condition = alltrue([
      for rule in var.ingress_rules :
      contains(["tcp", "udp", "-1"], rule.protocol) &&
      can(cidrhost(rule.cidr, 0)) &&
      (
        rule.protocol == "-1"
        ? rule.from_port == -1 && rule.to_port == -1
        : rule.from_port >= 0 && rule.to_port <= 65535 &&
        rule.from_port <= rule.to_port &&
        rule.from_port == floor(rule.from_port) &&
        rule.to_port == floor(rule.to_port)
      )
    ])
    error_message = "Ingress rules need an IPv4 or IPv6 CIDR and TCP/UDP ports 0-65535, or protocol -1 with both ports set to -1."
  }
}
