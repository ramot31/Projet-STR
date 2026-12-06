import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai"))

import node_b
import predict


class ModelInputContractTests(unittest.TestCase):
    def setUp(self):
        node_b.CONTEXT.clear()
        node_b.SEEN.clear()
        node_b.FLIGHT_INPUTS.clear()
        node_b.COMPLETED.clear()
        node_b.CONTEXT_VERSION = 0
        self.addCleanup(node_b.CONTEXT.clear)
        self.addCleanup(node_b.SEEN.clear)
        self.addCleanup(node_b.FLIGHT_INPUTS.clear)
        self.addCleanup(node_b.COMPLETED.clear)

    def test_new_delay_replaces_previous_and_finished_flight_stays_finished(self):
        with patch.object(node_b, "predict", return_value={"risk": 0.7}) as inference, \
             patch.object(node_b, "send", return_value=True) as sent:
            base = "flight=TU701,delay=20,scheduled_buffer_min=55,src_ts=123"
            node_b.handle_line(f"1;1;NODE_A;1;{base},revision=2\n")
            node_b.handle_line(f"2;1;NODE_A;2;{base.replace('delay=20', 'delay=30')},drev=1,revision=2\n")
            node_b.handle_line(f"3;1;NODE_A;3;{base},revision=2\n")
            self.assertEqual(inference.call_count, 2)
            self.assertEqual(inference.call_args.args[0]["delay_min"], "30")
            self.assertIn("revision=2,drev=1", sent.call_args.args[2])
            node_b.handle_line("4;13;NODE_P;4;flight=TU701,src_ts=123\n")
            node_b.handle_line(f"5;1;NODE_A;5;{base},drev=2,revision=2\n")
            self.assertEqual(inference.call_count, 2)

    def test_ground_context_recalculates_active_flight_and_ignores_stale_context(self):
        def predicted(features):
            return {"risk": float(features.get("security_wait_min", 0)) / 100}
        with patch.object(node_b, "predict", side_effect=predicted) as inference, \
             patch.object(node_b, "send", return_value=True) as send:
            node_b.handle_line("1;1;NODE_A;10;flight=TU701,delay=20,scheduled_buffer_min=55,src_ts=10\n")
            node_b.handle_line("2;3;NODE_P;20;queue=150,security_wait_min=15,buses_available=4\n")
            node_b.handle_line("3;3;NODE_P;19;queue=50,security_wait_min=5,buses_available=5\n")
            self.assertEqual(inference.call_count, 2)
            self.assertEqual(inference.call_args.args[0]["security_wait_min"], "15")
            self.assertIn("risk=0.15,update=ctx,ctx=20,buses_available=4", send.call_args.args[2])
            node_b.handle_line("4;13;NODE_P;30;flight=TU701,src_ts=10\n")
            node_b.handle_line("5;3;NODE_P;40;queue=200,security_wait_min=20,buses_available=3\n")
            self.assertEqual(inference.call_count, 2)

    def test_existing_protocol_delay_reaches_model(self):
        with patch.object(node_b, "predict", return_value={"risk": 0.5}) as inference, \
             patch.object(node_b, "send", return_value=True) as send:
            node_b.on_flight_delay({
                "flight": "TU701", "delay": "10", "connecting_pax": "12",
                "scheduled_buffer_min": "55", "gate_distance_m": "450", "src_ts": "123"
            })
        features = inference.call_args.args[0]
        self.assertEqual(features["delay_min"], "10")
        self.assertEqual(features["connecting_pax"], "12")
        self.assertEqual(features["scheduled_buffer_min"], "55")
        self.assertEqual(features["gate_distance_m"], "450")
        self.assertNotIn("delay", features)
        self.assertEqual(send.call_args.args[2], "flight=TU701,risk=0.50,src_ts=123")

    def test_no_implicit_flight_specific_demo_data(self):
        with patch.object(node_b, "predict", return_value={"risk": 0.5}) as inference, \
             patch.object(node_b, "send", return_value=True):
            node_b.on_flight_delay({"flight": "TU701", "delay": "10"})
        features = inference.call_args.args[0]
        self.assertNotIn("connecting_pax", features)
        self.assertNotIn("scheduled_buffer_min", features)
        self.assertNotIn("gate_distance_m", features)

    def test_updated_gate_distance_returns_revision(self):
        with patch.object(node_b, "predict", return_value={"risk": 0.9}) as inference, \
             patch.object(node_b, "send", return_value=True) as sent:
            node_b.on_flight_delay({"flight": "TU701", "delay": "20", "scheduled_buffer_min": "55",
                                    "connecting_pax": "35", "gate_distance_m": "650",
                                    "revision": "3", "src_ts": "123"})
        self.assertEqual(inference.call_args.args[0]["gate_distance_m"], "650")
        self.assertNotIn("revision", inference.call_args.args[0])
        self.assertEqual(sent.call_args.args[2], "flight=TU701,risk=0.90,revision=3,src_ts=123")

    def test_predict_rejects_non_model_names(self):
        for name in ("nb_connecting", "rush_hour", "time_left_min", "delay", "typo"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                predict.predict({"delay_min": 10, "scheduled_buffer_min": 55, name: 1})

    def test_duplicate_delay_and_unknown_context_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "delay"):
            node_b.on_flight_delay({"flight": "TU701", "delay": "10", "delay_min": "11"})
        with self.assertRaisesRegex(ValueError, "rush_hour"):
            node_b.update_context({"rush_hour": "1"})

    def test_queue_protocol_and_model_context_remain_supported(self):
        node_b.update_context({"queue": "100", "factor": "2", "peak_hour": "1"})
        self.assertEqual(node_b.CONTEXT["security_wait_min"], 20.0)
        self.assertEqual(node_b.CONTEXT["peak_hour"], "1")

    def test_inference_timing_is_reported_separately_from_network(self):
        with patch.object(node_b, "predict", return_value={"risk": 0.5}), \
             patch.object(node_b, "send", return_value=True), \
             patch.object(node_b.time, "perf_counter_ns", side_effect=[0, 201_000_000]), \
             patch.object(node_b.time, "thread_time_ns", side_effect=[0, 5_000_000]), \
             self.assertLogs("airport.nodeB", level="INFO") as logs:
            node_b.on_flight_delay({"flight": "TU701", "delay": "10"})
        self.assertTrue(any("inference=201.000 ms cpu=5.000 ms" in line
                            and "CALCUL DEPASSE" in line and "hors reception et envoi reseau" in line
                            for line in logs.output))

    def test_t3_fifo_permission_error_falls_back(self):
        with patch.object(node_b, "_T3_FIFO_REQUESTED", True), \
             patch.object(node_b.os, "sched_getscheduler", return_value=0, create=True), \
             patch.object(node_b.os, "sched_getparam", return_value=None, create=True), \
             patch.object(node_b.os, "sched_param", return_value=None, create=True), \
             patch.object(node_b.os, "SCHED_FIFO", 1, create=True), \
             patch.object(node_b.os, "sched_setscheduler", side_effect=PermissionError("non autorise"), create=True), \
             self.assertLogs("airport.nodeB", level="WARNING") as logs:
            with node_b.t3_scheduling():
                pass
        self.assertTrue(any("politique courante conservee" in line for line in logs.output))

    def test_t3_fifo_restores_previous_policy(self):
        with patch.object(node_b, "_T3_FIFO_REQUESTED", True), \
             patch.object(node_b.os, "sched_getscheduler", return_value=0, create=True), \
             patch.object(node_b.os, "sched_getparam", return_value="previous", create=True), \
             patch.object(node_b.os, "sched_param", return_value="t3", create=True), \
             patch.object(node_b.os, "SCHED_FIFO", 1, create=True), \
             patch.object(node_b.os, "sched_setscheduler", create=True) as set_scheduler:
            with node_b.t3_scheduling():
                self.assertEqual(set_scheduler.call_args_list[0].args, (0, 1, "t3"))
            self.assertEqual(set_scheduler.call_args_list[1].args, (0, 0, "previous"))

    def test_duplicate_and_conflicting_messages_do_not_repeat_prediction(self):
        line = "42;1;NODE_A;123;flight=TU701,delay=10,src_ts=123\n"
        with patch.object(node_b, "predict", return_value={"risk": 0.5}) as inference, \
             patch.object(node_b, "send", return_value=True) as send:
            node_b.handle_line(line)
            node_b.handle_line(line)
            node_b.handle_line(line.replace("delay=10", "delay=20"))
        self.assertEqual(inference.call_count, 1)
        self.assertEqual(send.call_count, 1)

    def test_failed_send_allows_duplicate_retry(self):
        line = "42;1;NODE_A;123;flight=TU701,delay=10,src_ts=123\n"
        with patch.object(node_b, "predict", return_value={"risk": 0.5}) as inference, \
             patch.object(node_b, "send", side_effect=[False, True]):
            node_b.handle_line(line)
            node_b.handle_line(line)
        self.assertEqual(inference.call_count, 2)

    @unittest.skipUnless(sys.platform.startswith("linux") and
                         (Path(__file__).resolve().parents[1] / "bin/libairport_t3.so").is_file(),
                         "bibliotheque POSIX T3 non compilee")
    def test_c_t3_executes_actual_callback_on_another_thread(self):
        caller = threading.get_native_id()
        called_on = []
        def fake_predict(features):
            called_on.append(threading.get_native_id())
            return {"risk": 0.75}
        with patch.object(node_b, "_T3_C_LIBRARY", node_b.load_c_t3()), \
             patch.object(node_b, "_T3_FIFO_REQUESTED", False), \
             patch.object(node_b, "predict", side_effect=fake_predict):
            risk, wall, cpu = node_b.predict_c_t3({})
        self.assertEqual(risk, 0.75)
        self.assertNotEqual(caller, called_on[0])
        self.assertGreaterEqual(wall, 0)
        self.assertGreaterEqual(cpu, 0)


if __name__ == "__main__":
    unittest.main()
