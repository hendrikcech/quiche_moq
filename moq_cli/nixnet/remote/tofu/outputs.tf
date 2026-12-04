output "inventory" {
  description = "Full runtime inventory including ordered relay chain and client."
  value = {
    nodes = merge({
      for name, instance in aws_instance.nodes : name => {
        role        = var.nodes[name].role
        region      = var.nodes[name].region
        host        = instance.public_ip
        ipv6        = one(instance.ipv6_addresses)
        user        = "ubuntu"
        instance_id = instance.id
        port        = var.nodes[name].port
      }
    }, { client = var.client })
    relay_chain = var.relay_chain
  }

  precondition {
    condition     = sort(var.relay_chain) == sort([for name, node in var.nodes : name if node.role == "relay"])
    error_message = "relay_chain must list every relay exactly once."
  }
}
