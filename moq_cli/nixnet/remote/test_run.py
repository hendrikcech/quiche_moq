import contextlib
import importlib.machinery
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


loader = importlib.machinery.SourceFileLoader("remote_run", str(Path(__file__).with_name("run")))
spec = importlib.util.spec_from_loader(loader.name, loader)
run = importlib.util.module_from_spec(spec)
sys.modules[loader.name] = run
loader.exec_module(run)
endpoint_url = run.endpoint_url
normalize_inventory = run.normalize_inventory
role_args = run.role_args
valid_ssh_target = run.valid_ssh_target
wait_roles = run.wait_roles
clock_metadata = run.clock_metadata
clock_sources = run.clock_sources
pinned_flake = run.pinned_flake


class RemoteRunTest(unittest.TestCase):
    def test_tofu_state_flag_follows_subcommand_only_for_stateful_calls(self):
        with patch.object(run, "command") as command:
            run.tofu("init", "-input=false")
            run.tofu("output", "-json", "inventory", topology="stl2_fra_sto")
            run.tofu("destroy", topology="stl2_fra_sto_us")
        self.assertEqual(command.call_args_list[0].args,
                         ("tofu", f"-chdir={run.STACK}", "init", "-input=false"))
        self.assertEqual(command.call_args_list[1].args,
                         ("tofu", f"-chdir={run.STACK}", "output",
                          f"-state={run.STATE / 'stl2_fra_sto.tfstate'}", "-json", "inventory"))
        self.assertEqual(command.call_args_list[2].args,
                         ("tofu", f"-chdir={run.STACK}", "destroy",
                          f"-state={run.STATE / 'stl2_fra_sto_us.tfstate'}"))

    def test_named_inventory_adds_legacy_chain_and_checks_topology(self):
        config = run.topology_config("stl2_fra_sto_us")
        raw_nodes = {
            name: {"role": node["role"], "host": "203.0.113.1", "user": "ubuntu",
                   "region": node["region"], "port": 8080}
            for name, node in config["nodes"].items()
        }
        config["client"] = {"role": "client", "ssh": "player", "clock_ssh": "player-host"}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(run, "topology_config", return_value=config)):
            path = Path(tmp) / "inventory.json"
            path.write_text(json.dumps(raw_nodes))
            nodes, chain = run.inventory("stl2_fra_sto_us", path)
            wrong_nodes = {**raw_nodes, "relay-frankfurt": {
                **raw_nodes["relay-frankfurt"], "region": "us-east-1"}}
            path.write_text(json.dumps(wrong_nodes))
            with self.assertRaisesRegex(ValueError, "nodes or regions do not match topology"):
                run.inventory("stl2_fra_sto_us", path)
            path.write_text(json.dumps({
                "nodes": {**raw_nodes, "client": {"role": "client", "ssh": "other-player"}},
                "relay_chain": chain,
            }))
            with self.assertRaisesRegex(ValueError, "client does not match topology"):
                run.inventory("stl2_fra_sto_us", path)
        self.assertEqual(chain, ["relay-stockholm", "relay-frankfurt"])
        self.assertEqual(nodes["client"]["ssh"], "player")
        self.assertEqual(nodes["client"]["clock_ssh"], "player-host")

    def test_topology_files_are_discovered(self):
        self.assertEqual(run.topology_names(), ["stl2_fra_sto", "stl2_fra_sto_us"])

    def test_measure_requires_topology_even_with_inventory(self):
        with (patch.object(sys, "argv", ["run", "measure", "--inventory", "inventory.json"]),
              contextlib.redirect_stderr(io.StringIO()) as stderr,
              self.assertRaises(SystemExit) as error):
            run.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--topology", stderr.getvalue())

    def test_measure_passes_named_topology_and_inventory(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(run, "STATE", Path(tmp)),
              patch.object(sys, "argv", ["run", "measure", "--topology", "stl2_fra_sto",
                                         "--inventory", "inventory.json"]),
              patch.object(run, "inventory", return_value=({}, [])) as inventory,
              patch.object(run, "measure") as measure):
            run.main()
        inventory.assert_called_once_with("stl2_fra_sto", Path("inventory.json"))
        measure.assert_called_once_with({}, [], 10, None, "split", "stl2_fra_sto", "gaming")

    def test_measure_rejects_old_workload_name(self):
        with (patch.object(sys, "argv", ["run", "measure", "--topology", "stl2_fra_sto",
                                         "--workload", "duplex"]),
              contextlib.redirect_stderr(io.StringIO()),
              self.assertRaises(SystemExit) as error):
            run.main()
        self.assertEqual(error.exception.code, 2)

    def test_call_direct_targets_sfu_and_starts_only_call_roles(self):
        nodes = {
            "server": {"endpoint": "peer-b", "role": "call-peer"},
            "client": {"role": "call-peer"},
            "sfu": {"endpoint": "sfu", "port": 8080, "direct_port": 18080, "role": "call-relay"},
            "near-sfu": {"endpoint": "near-sfu", "port": 18082, "direct_port": 18080, "role": "call-relay"},
            "near-a": {"endpoint": "near-a", "port": 8080, "direct_port": 18082, "role": "call-relay"},
        }
        chain = ["sfu", "near-sfu", "near-a"]
        hops = run.direct_hops(nodes, chain[1:], origin="sfu", workload="call")
        self.assertEqual([(h["relay"], h["port"], h["upstream"], h["upstream_port"]) for h in hops],
                         [("near-sfu", 18083, "sfu", 8080), ("near-a", 18083, "near-sfu", 18083)])
        direct = run.topology_for(nodes, chain, "direct", "call")
        self.assertEqual(direct["sfu"], "sfu")
        self.assertEqual(direct["relay_chain"], ["near-a", "near-sfu"])
        self.assertEqual(direct["connections"], [
            {"nodes": ["server", "sfu"], "physical_links": ["server--sfu"]},
            {"nodes": ["sfu", "client"], "physical_links": ["sfu--near-sfu", "near-sfu--near-a", "near-a--client"]},
        ])
        self.assertEqual(len(run.topology_for(nodes, chain, "split", "call")["connections"]), 4)
        self.assertEqual(len(run.topology_for(nodes, ["sfu"], "direct", "call")["connections"]), 2)
        with self.assertRaisesRegex(ValueError, "needs an SFU"):
            run.topology_for(nodes, [], "split", "call")

        works = {name: Path("/logs") / name for name in nodes}
        for route, active, a_url in ((hops, ("sfu", "server", "client"), "https://near-a:18083"),
                                     ([], (*chain, "server", "client"), "https://near-a:8080"),
                                     ([], ("sfu", "server", "client"), "https://sfu:8080")):
            relays = chain[1:] if a_url != "https://sfu:8080" else []
            with (patch.object(run, "start_role") as start_role,
                  patch.object(run, "wait_for"), contextlib.redirect_stdout(io.StringIO())):
                run.start_call({name: nodes[name] for name in active}, nodes, "flake", 10, "sfu",
                               relays, route, Path("/logs"), works, [])
            argv = {c.args[0]: c.args[3][2:] for c in start_role.call_args_list}
            self.assertEqual(list(argv), list(active))
            self.assertEqual(argv["client"], [a_url, "a", "-"])
            self.assertEqual(argv["server"], ["https://sfu:8080", "b", "-"])
            self.assertEqual(argv["sfu"], ["8080", "-", "-"])
            if "near-sfu" in argv:
                self.assertEqual(argv["near-sfu"], ["18082", "https://sfu:8080", "-"])

    def test_call_waits_for_both_players_before_draining(self):
        roles = [dict(name=name, node=name, process=Mock()) for name in ("sfu", "server", "client")]
        for item in roles:
            item["process"].poll.return_value = None
            item["process"].wait.return_value = 0
        sfu, server, client = (item["process"] for item in roles)
        works = {item["name"]: Path(item["name"]) for item in roles}
        checks = iter((0, 1, 0))

        def marker(*args, **kwargs):
            server.stdin.close.assert_not_called()
            client.stdin.close.assert_not_called()
            return SimpleNamespace(returncode=next(checks))

        with patch.object(run, "ssh", side_effect=marker), patch.object(run.time, "sleep"):
            run.wait_call(roles, works, run.time.monotonic() + 10, lambda _: None)
        server.stdin.close.assert_called_once()
        client.stdin.close.assert_called_once()
        sfu.stdin.close.assert_not_called()
        server.poll.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "server nrr exited.*call playback"):
            run.wait_call(roles, works, run.time.monotonic() + 10, lambda _: None)

    def test_controller_ssh_adds_new_host_keys_in_batch_mode(self):
        with patch.object(run, "command") as command:
            run.ssh_target("ubuntu@host:2222", "printenv", "HOME")

        command.assert_called_once_with(
            "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "ssh://ubuntu@host:2222", "printenv HOME", timeout=30)

    def test_nrr_staging_and_launch_use_short_socket_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "server").mkdir()
            node = {"ssh": "ubuntu@host"}
            with (patch.dict(run.os.environ, {"TMPDIR": f"{tmp}/" + "nested/" * 16}),
                  patch.object(run, "command", return_value=SimpleNamespace(
                      stdout="", returncode=0)) as command,
                  patch.object(run.subprocess, "Popen") as popen):
                run.stage_one("server", node, "publisher", "/home/ubuntu/link",
                              directory / "server" / "stage.log")
                item = run.start_role("server", node, "publisher", [], directory)
                item["log"].close()

            self.assertEqual(command.call_args.kwargs["env"]["TMPDIR"], "/tmp")
            self.assertEqual(popen.call_args.kwargs["env"]["TMPDIR"], "/tmp")
            self.assertIs(popen.call_args.kwargs["stdin"], run.subprocess.PIPE)

    def test_staging_failure_keeps_named_results_without_clock_warnings(self):
        nodes = {"server": {"ssh": "server"}, "client": {"ssh": "client"}}
        stderr = io.StringIO()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(run, "NIXNET", Path(tmp)),
              patch.object(run, "datetime") as clock,
              patch.object(run, "pinned_flake", return_value="flake"),
              patch.object(run, "remote_home", return_value=Path("/home/user")),
              patch.object(run, "stage_all", side_effect=RuntimeError("staging failed")) as stage,
              patch.object(run, "clock_samples") as clock_samples,
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr)):
            clock.now.return_value = datetime(2026, 12, 4, 11, 11, 11, tzinfo=timezone.utc)
            with self.assertRaisesRegex(RuntimeError, "staging failed"):
                run.measure(nodes, [], 20, None, "split", "stl2_fra_sto_us")
            with self.assertRaises(FileExistsError):
                run.measure(nodes, [], 20, None, "split", "stl2_fra_sto_us")

            run_id = "stl2_fra_sto_us-split-20261204T111111Z"
            topology_path = Path(tmp) / "results" / f"moq-remote-{run_id}" / "topology.json"
            topology = json.loads(topology_path.read_text())
            self.assertNotIn("clock_sync", topology)
            self.assertEqual(topology["topology"], "stl2_fra_sto_us")
            self.assertEqual(stage.call_args.args[3], run_id)
            stage.assert_called_once()
        clock_samples.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")

    def test_checkout_relative_flake_uses_metadata_directory_and_realized_archive_path(self):
        resolved_url = "git+file:///checkout?dir=moq_cli/nixnet"
        responses = iter((
            SimpleNamespace(stdout=json.dumps({
                "path": "/nix/store/not-yet-realized-source",
                "resolved": {"dir": "moq_cli/nixnet"},
                "resolvedUrl": resolved_url,
            })),
            SimpleNamespace(stdout=json.dumps({"path": "/nix/store/realized-source"})),
        ))
        calls = []
        original_command = run.command
        run.command = lambda *args, **kwargs: (calls.append(args), next(responses))[1]
        try:
            result = pinned_flake("./moq_cli/nixnet")
        finally:
            run.command = original_command

        self.assertEqual(result, "path:/nix/store/realized-source?dir=moq_cli/nixnet")
        self.assertEqual(calls[0][-1], "./moq_cli/nixnet")
        self.assertEqual(calls[1][-1], resolved_url)

    def test_raw_opentofu_inventory_uses_default_client_and_separates_endpoint(self):
        nodes, relays = normalize_inventory({
            "publisher-stockholm": {
                "role": "publisher", "host": "203.0.113.1", "user": "ubuntu",
                "instance_id": "i-publisher", "port": 8080,
            },
            "relay-frankfurt": {
                "role": "relay", "host": "203.0.113.2", "user": "ubuntu",
                "instance_id": "i-relay", "port": 8081,
            },
        })

        self.assertEqual(relays, ["relay-frankfurt"])
        self.assertEqual(nodes["server"]["ssh"], "ubuntu@203.0.113.1")
        self.assertEqual(nodes["server"]["endpoint"], "203.0.113.1")
        self.assertEqual(nodes["client"]["ssh"], "testbed-02-stl2")
        self.assertEqual(nodes["client"]["clock_ssh"], "testbed-02")

    def test_full_inventory_keeps_explicit_relay_order_and_runtime_addresses(self):
        nodes, relays = normalize_inventory({
            "nodes": {
                "relay-near-client": {
                    "role": "relay", "ssh": "relay-b", "endpoint": "198.51.100.3", "port": 443,
                },
                "server": {
                    "role": "publisher", "ssh": "publisher", "endpoint": "198.51.100.1",
                    "port": 8080,
                },
                "relay-near-server": {
                    "role": "relay", "ssh": "relay-a", "endpoint": "198.51.100.2", "port": 443,
                },
                "client": {"role": "client", "ssh": "testbed-02-stl2",
                           "clock_ssh": "testbed-02:2222"},
            },
            "relay_chain": ["relay-near-server", "relay-near-client"],
        })

        self.assertEqual(relays, ["relay-near-server", "relay-near-client"])
        self.assertEqual(nodes["relay-near-server"]["ssh"], "relay-a")
        self.assertEqual(endpoint_url(nodes["relay-near-server"]), "https://198.51.100.2:443")
        self.assertEqual(nodes["client"]["clock_ssh"], "testbed-02:2222")

    def test_direct_full_inventory_rejects_ipv6_moq_endpoint(self):
        with self.assertRaisesRegex(ValueError, "valid MoQ endpoint"):
            normalize_inventory({
                "nodes": {
                    "server": {"role": "publisher", "ssh": "server", "endpoint": "2001:db8::1",
                               "port": 8080},
                    "client": {"role": "client", "ssh": "client"},
                },
                "relay_chain": [],
            })

    def test_direct_full_inventory(self):
        nodes, relays = normalize_inventory({
            "nodes": {
                "server": {"role": "publisher", "ssh": "server", "endpoint": "server.example",
                           "port": 8080},
                "client": {"role": "client", "ssh": "client"},
            },
            "relay_chain": [],
        })

        self.assertEqual(relays, [])
        self.assertEqual(endpoint_url(nodes["server"]), "https://server.example:8080")

    def test_role_arguments_follow_explicit_chain(self):
        nodes, relays = normalize_inventory({
            "nodes": {
                "server": {"role": "publisher", "ssh": "server", "endpoint": "198.51.100.1",
                           "port": 8080},
                "relay-a": {"role": "relay", "ssh": "relay-a", "endpoint": "198.51.100.2",
                            "port": 443},
                "relay-b": {"role": "relay", "ssh": "relay-b", "endpoint": "198.51.100.3",
                            "port": 8443, "direct_port": 18081},
                "client": {"role": "client", "ssh": "client"},
            },
            "relay_chain": ["relay-a", "relay-b"],
        })

        self.assertEqual(role_args("server", nodes["server"], "/run/server", 10, relays, nodes),
                         ["/run/server", "10", "8080"])
        self.assertEqual(role_args("relay-a", nodes["relay-a"], "/run/relay-a", 10, relays, nodes),
                         ["/run/relay-a", "10", "443", "https://198.51.100.1:8080"])
        self.assertEqual(role_args("relay-b", nodes["relay-b"], "/run/relay-b", 10, relays, nodes),
                         ["/run/relay-b", "10", "8443", "https://198.51.100.2:443"])
        self.assertEqual(role_args("client", nodes["client"], "/run/client", 10, relays, nodes),
                         ["/run/client", "10", "https://198.51.100.3:8443"])
        self.assertEqual(role_args("client", nodes["client"], "/run/client", 10, relays, nodes,
                                   "direct"),
                         ["/run/client", "10", "https://198.51.100.3:18081"])
        for chain in (relays, []):
            self.assertEqual(role_args("client", nodes["client"], "/run/client", 10, chain, nodes,
                                       "e2e"),
                             ["/run/client", "10", "https://198.51.100.1:8080"])
            topology = run.topology_for(nodes, chain, "e2e")
            self.assertEqual(topology["mode"], "e2e")
            self.assertEqual(topology["relay_chain"], chain)
            self.assertEqual(topology["connections"], [{
                "nodes": ["server", "client"], "physical_links": ["server--client"],
            }])
        self.assertEqual(
            [(hop["relay"], hop["port"], hop["upstream_endpoint"], hop["upstream_port"])
             for hop in run.direct_hops(nodes, relays)],
            [("relay-a", 18080, "198.51.100.1", 8080),
             ("relay-b", 18081, "198.51.100.2", 18080)])
        self.assertEqual(run.topology_for(nodes, relays, "direct")["connections"], [{
            "nodes": ["server", "client"],
            "physical_links": ["server--relay-a", "relay-a--relay-b", "relay-b--client"],
        }])
        self.assertEqual(len(run.topology_for(nodes, relays, "split")["connections"]), 3)

    def test_direct_starts_only_endpoints_even_with_relays(self):
        nodes = {
            "server": {"role": "publisher", "endpoint": "server", "port": 8080},
            "relay-a": {"role": "relay", "endpoint": "relay-a", "port": 8080,
                        "direct_port": 18080},
            "client": {"role": "client"},
        }
        with (patch.object(run, "start_role") as start_role,
              patch.object(run, "wait_for"), patch.object(run, "ssh"),
              contextlib.redirect_stdout(io.StringIO())):
            run.start_and_ready(nodes, "flake", 10, ["relay-a"], Path("/logs"),
                                {"server": Path("/server"), "client": Path("/client")},
                                [], "direct")

        self.assertEqual([call.args[0] for call in start_role.call_args_list], ["server", "client"])
        self.assertEqual(start_role.call_args.args[3][-1], "https://relay-a:18080")

    def test_e2e_starts_only_endpoints_and_targets_server(self):
        nodes = {
            "server": {"role": "publisher", "endpoint": "server", "port": 8080},
            "relay-a": {"role": "relay", "endpoint": "relay-a", "port": 8080},
            "client": {"role": "client"},
        }
        with (patch.object(run, "start_role") as start_role,
              patch.object(run, "wait_for"), patch.object(run, "ssh"),
              contextlib.redirect_stdout(io.StringIO())):
            run.start_and_ready(nodes, "flake", 10, ["relay-a"], Path("/logs"),
                                {"server": Path("/server"), "client": Path("/client")},
                                [], "e2e")
        self.assertEqual([call.args[0] for call in start_role.call_args_list], ["server", "client"])
        self.assertEqual(start_role.call_args.args[3][-1], "https://server:8080")

    def test_e2e_does_not_contact_relays(self):
        nodes = {"server": {"ssh": "server"}, "relay": {"ssh": "relay", "instance_id": "i-relay",
                 "clock_ssh": "relay"}, "client": {"ssh": "client"}}
        endpoints = {name: nodes[name] for name in ("server", "client")}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(run, "NIXNET", Path(tmp)),
              patch.object(run, "pinned_flake", return_value="flake"),
              patch.object(run, "clock_sources", return_value=set()) as clocks,
              patch.object(run, "wait_cloud_init") as cloud_init,
              patch.object(run, "direct_forwarding") as forwarding,
              patch.object(run, "remote_home", return_value=Path("/home/user")) as home,
              patch.object(run, "stage_all", side_effect=RuntimeError("staging failed")) as stage,
              contextlib.redirect_stdout(io.StringIO())):
            with self.assertRaisesRegex(RuntimeError, "staging failed"):
                run.measure(nodes, ["relay"], 10, None, "e2e", "stl2_fra_sto")
            topology_path, = Path(tmp).glob("results/*/topology.json")
            self.assertNotIn("forwarding", json.loads(topology_path.read_text()))
        clocks.assert_called_once_with(endpoints)
        cloud_init.assert_called_once_with(endpoints)
        forwarding.assert_not_called()
        self.assertEqual([call.args[0] for call in home.call_args_list], list(endpoints.values()))
        self.assertEqual(stage.call_args.args[0], endpoints)

    def test_direct_rejects_reusing_the_moq_port(self):
        with self.assertRaisesRegex(ValueError, "direct_port must differ from the MoQ port"):
            run.direct_hops({"relay": {"port": 18080, "direct_port": 18080}}, ["relay"])

    def test_default_direct_port_avoids_the_moq_port(self):
        node = run.normalize_node("relay", {"ssh": "relay", "endpoint": "relay", "port": 18080},
                                  "relay")
        self.assertEqual(node["direct_port"], 18081)

    def test_multiple_raw_relays_require_explicit_order(self):
        nodes = {
            "server": {"role": "publisher", "host": "203.0.113.1", "port": 8080},
            "relay-a": {"role": "relay", "host": "203.0.113.2", "port": 8080},
            "relay-b": {"role": "relay", "host": "203.0.113.3", "port": 8080},
        }

        with self.assertRaisesRegex(ValueError, "explicit relay_chain"):
            normalize_inventory(nodes)

    def test_reserved_names_and_invalid_ssh_ports_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "must not be server, client, or origin"):
            normalize_inventory({
                "nodes": {
                    "publisher": {"role": "publisher", "ssh": "server", "endpoint": "server",
                                  "port": 8080},
                    "client": {"role": "client", "ssh": "client"},
                    "server": {"role": "relay", "ssh": "relay", "endpoint": "relay",
                               "port": 8080},
                },
                "relay_chain": ["server"],
            })
        with self.assertRaisesRegex(ValueError, "must not be server, client, or origin"):
            normalize_inventory({
                "nodes": {
                    "publisher": {"role": "publisher", "ssh": "server", "endpoint": "server",
                                  "port": 8080},
                    "client": {"role": "client", "ssh": "client"},
                    "origin": {"role": "relay", "ssh": "relay", "endpoint": "relay",
                               "port": 8080},
                },
                "relay_chain": ["origin"],
            })
        self.assertTrue(valid_ssh_target("ubuntu@host.example:2222"))
        self.assertFalse(valid_ssh_target("ubuntu@host.example:65536"))

    def test_full_inventory_rejects_missing_or_duplicate_relays(self):
        node = {"role": "relay", "ssh": "relay", "endpoint": "relay.example", "port": 443}
        base = {
            "nodes": {
                "server": {"role": "publisher", "ssh": "server", "endpoint": "server.example",
                           "port": 8080},
                "relay": node,
                "client": {"role": "client", "ssh": "client"},
            },
            "relay_chain": [],
        }

        with self.assertRaisesRegex(ValueError, "every relay exactly once"):
            normalize_inventory(base)
        base["relay_chain"] = ["relay", "relay"]
        with self.assertRaisesRegex(ValueError, "every relay exactly once"):
            normalize_inventory(base)

    def test_wait_roles_returns_when_client_finishes_and_rejects_early_infra_exit(self):
        class Process:
            def __init__(self, status):
                self.status = status

            def poll(self):
                return self.status

        deadline = 1e20
        infra = {"name": "server", "process": Process(None)}
        client = {"name": "client", "process": Process(0)}
        updates = []
        self.assertIsNone(wait_roles([infra, client], deadline, 10, updates.append))
        self.assertIn(" / 10s; timeout in ", updates[0])

        infra["process"] = Process(0)
        client["process"] = Process(None)
        with self.assertRaisesRegex(RuntimeError, "before the client completed"):
            wait_roles([infra, client], deadline, 10, updates.append)

    def test_progress_replaces_terminal_line_and_reports_failure(self):
        output = io.StringIO()
        with (contextlib.redirect_stdout(output),
              patch.object(output, "isatty", return_value=True),
              patch.object(run.time, "monotonic", side_effect=[10, 12])):
            with self.assertRaisesRegex(ValueError, "oops"):
                with run.progress("Staging", "server, client") as update:
                    update("client")
                    raise ValueError("oops")
        self.assertIn("\rStaging: client", output.getvalue())
        self.assertIn("\rStaging: failed in 2.0s", output.getvalue())

    def test_clock_node_bound_is_missing_if_either_sample_is_missing(self):
        metadata = clock_metadata({"server": 20, "client": None},
                                  {"server": 30, "client": 40})

        self.assertEqual(metadata["node_error_us"], {"server": 30, "client": None})
        self.assertEqual(metadata["worst_node_error_us"], 40)
        self.assertEqual(metadata["before_node_error_us"], {"server": 20, "client": None})

    def test_clock_sources_uses_local_chronyc_only_for_matching_boot_id(self):
        node = {"ssh": "testbed-02-stl2", "clock_ssh": "testbed-02"}
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        original_ssh = run.ssh
        run.ssh = lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=boot_id + "\n")
        try:
            self.assertEqual(clock_sources({"client": node}), {"client"})
            run.ssh = lambda *_args, **_kwargs: SimpleNamespace(
                returncode=0, stdout="different-boot-id\n")
            self.assertEqual(clock_sources({"client": node}), set())
        finally:
            run.ssh = original_ssh


if __name__ == "__main__":
    unittest.main()
