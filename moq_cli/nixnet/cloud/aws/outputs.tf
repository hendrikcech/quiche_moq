output "inventory" {
  description = "Runtime inventory keyed by stable node name."
  value = {
    for name, instance in aws_instance.nodes : name => {
      role        = var.nodes[name].role
      region      = var.nodes[name].region
      host        = instance.public_ip
      ipv6        = one(instance.ipv6_addresses)
      user        = "ubuntu"
      instance_id = instance.id
      port        = var.nodes[name].port
    }
  }
}
