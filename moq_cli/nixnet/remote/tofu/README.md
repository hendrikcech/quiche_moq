# AWS ephemeral nodes

This shared OpenTofu root creates one dedicated public dual-stack VPC and subnet per
configured region. Topologies live in `../topologies/*.tfvars.json`; pass
`--topology` to the runner's subcommands to select one. The `stl2_fra_sto` topology uses a `c7i.large`
Frankfurt relay and a `c7i.xlarge` Stockholm publisher; `stl2_fra_sto_us`
adds a Stockholm relay and places the publisher in `us-east-1`.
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

For the full workflow use [`remote/run`](../run) from `nix develop
./moq_cli/nixnet`. `remote/run create --topology stl2_fra_sto` runs OpenTofu,
waits for cloud-init, and configures persistent direct-mode UDP forwarding
over SSH. It needs passwordless `sudo` on each relay. The OpenTofu stack
disables each relay's EC2 source/destination check; raw OpenTofu commands alone do not
install its forwarding rules. Those commands, from the repository root, are:

```sh
mkdir -p moq_cli/nixnet/remote/tofu/.state
tofu -chdir=moq_cli/nixnet/remote/tofu init
tofu -chdir=moq_cli/nixnet/remote/tofu apply -var-file=../topologies/stl2_fra_sto.tfvars.json -state=.state/stl2_fra_sto.tfstate
tofu -chdir=moq_cli/nixnet/remote/tofu output -state=.state/stl2_fra_sto.tfstate -json inventory
tofu -chdir=moq_cli/nixnet/remote/tofu destroy -var-file=../topologies/stl2_fra_sto.tfvars.json -state=.state/stl2_fra_sto.tfstate
```

The `inventory` output contains `nodes` (including the client SSH
configuration) and `relay_chain` ordered from publisher towards client. Each
EC2 node contains `role`, `region`, public IPv4 `host`, public `ipv6`, SSH
`user` (`ubuntu`), `instance_id`, and `port` (8080 by default). The runner
uses IPv4. For measurements on another machine, save this output to a JSON
file and pass it with `--inventory` and the matching `--topology`.

### Local state and migration

State files live in `remote/tofu/.state/<topology>.tfstate` and are ignored by
Git. Keep them on the provisioning machine. If upgrading a checkout with the
original Frankfurt–Stockholm stack, migrate its state from `cloud/aws/`
before the first local operation:

```sh
mkdir -p moq_cli/nixnet/remote/tofu/.state
mv -n moq_cli/nixnet/cloud/aws/terraform.tfstate \
  moq_cli/nixnet/remote/tofu/.state/stl2_fra_sto.tfstate
```

Keep the old backup and copy any local `terraform.tfvars` overrides for the
SSH key or ingress rules into `remote/tofu/`. The runner refuses to use local
state if the old state file is still in `cloud/aws/` or at the root of
`remote/tofu/`. If the old stack used custom nodes, make a matching topology
and migrate its state under that topology's name instead.

Cloud-init configures chrony to prefer the AWS local time source
`169.254.169.123` with `iburst minpoll 4 maxpoll 4`, disables
`systemd-timesyncd`, and replaces chrony's default source list.
