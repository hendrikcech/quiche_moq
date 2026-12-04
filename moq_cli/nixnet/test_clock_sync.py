import unittest

from clock_sync import clock_warnings, tracking_error_us


SAMPLE = (
    "CB00710F,ntp1.example.net,3,1700000000,-0.000000123,-0.000000001,"
    "0.000000002,1.0,0.1,0.2,0.000001,0.000002,64.0,Normal\n"
)


class ClockSyncTest(unittest.TestCase):
    def test_tracking_error_uses_ceil_and_absolute_system_time(self):
        self.assertEqual(tracking_error_us(SAMPLE), 3)

    def test_invalid_tracking_samples_are_unavailable(self):
        for sample in (
            SAMPLE.replace(",3,", ",0,"),
            SAMPLE.replace(",Normal", ",Not synchronised"),
            SAMPLE.replace(",-0.000000123,", ",NaN,"),
            SAMPLE.rstrip() + "\n" + SAMPLE,
            SAMPLE.replace(",Normal", ""),
            SAMPLE.replace(",0.000001,0.000002,", ",0.000001,-0.000002,"),
        ):
            with self.subTest(sample=sample):
                self.assertIsNone(tracking_error_us(sample))

    def test_clock_warnings_dedupe_pairs_and_check_server_client(self):
        topology = dict(shared_clock=False, connections=[
            dict(nodes=["server", "relay"]),
            dict(nodes=["relay", "server"]),
            dict(nodes=["relay", "client"]),
        ], clock_sync=dict(max_pair_error_us=1000,
                           node_error_us=dict(server=700, relay=400, client=450)))
        self.assertEqual(clock_warnings(topology), [
            "clock error for client--server is 1150 us, above 1000 us",
            "clock error for relay--server is 1100 us, above 1000 us",
        ])
        topology["clock_sync"]["node_error_us"].update(server=600, relay=0, client=400)
        self.assertEqual(clock_warnings(topology), [])

    def test_clock_warnings_report_missing_nodes_once_and_skip_shared_clock(self):
        topology = dict(shared_clock=False, connections=[
            dict(nodes=["relay", "server"]),
            dict(nodes=["server", "relay"]),
        ], clock_sync=dict(max_pair_error_us=1000,
                           node_error_us=dict(server=10, relay=None)))
        self.assertEqual(clock_warnings(topology), [
            "clock error unavailable for node client",
            "clock error unavailable for node relay",
        ])
        self.assertEqual(clock_warnings(dict(shared_clock=True)), [])


if __name__ == "__main__":
    unittest.main()
