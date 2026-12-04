# AWS ephemeral nodes

This OpenTofu stack creates one dedicated public dual-stack VPC and subnet per
configured region. The defaults are a `c7i.large` relay in Frankfurt
(`eu-central-1`) and a `c7i.xlarge` publisher in Stockholm (`eu-north-1`).
Both use Canonical's public Ubuntu 26.04 amd64 AMI. Cloud-init installs chrony
and allows the embedded Nix used by `nrr` to create its private store namespace
under AppArmor. The workload derivations supply FFmpeg and the other runtime
dependencies. The stack replaces existing instances on the next apply if their
cloud-init configuration changed.

The default SSH key path is `~/.ssh/id_ed25519.pub`. Copy
`terraform.tfvars.example` to `terraform.tfvars` to customize the settings.
The default security group permits SSH and UDP 1024-65535 from any IPv4 or IPv6
address, ICMP echo requests over IPv4, all ICMPv6, and unrestricted outbound traffic.
Change `ingress_rules` to add or replace the shared configurable ingress rules.
No instance profile is attached; runtime access is SSH, not SSM Run Command.

For the full workflow use [`cloud/run`](../run) from `nix develop
./moq_cli/nixnet`. `cloud/run create` runs OpenTofu, waits for cloud-init, and
configures the relay's persistent direct-mode UDP forwarding over SSH. It
needs passwordless `sudo` on the relay. The OpenTofu stack disables the
relay's EC2 source/destination check; raw OpenTofu commands alone do not
install its forwarding rules. Those commands, from the repository root, are:

```sh
tofu -chdir=moq_cli/nixnet/cloud/aws init
tofu -chdir=moq_cli/nixnet/cloud/aws apply
tofu -chdir=moq_cli/nixnet/cloud/aws output -json inventory
tofu -chdir=moq_cli/nixnet/cloud/aws destroy
```

The `inventory` output is an object keyed by node name; each value contains
`role`, `region`, public IPv4 `host`, public `ipv6`, SSH `user` (`ubuntu`),
`instance_id`, and `port` (8080 by default). The runner still uses IPv4.
OpenTofu state is local and ignored by Git.
To provision from one machine and run from another, give the runner the output
of `tofu -chdir=moq_cli/nixnet/cloud/aws output -json inventory` as a JSON
file. Keep the OpenTofu state on the provisioning machine.

Cloud-init configures chrony to prefer the AWS local time source
`169.254.169.123` with `iburst minpoll 4 maxpoll 4`, disables
`systemd-timesyncd`, and replaces chrony's default source list.
