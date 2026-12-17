import threading
import unittest
from unittest import mock

from mrcplus.quest import MRCPlusStreamReceiver


class _ActivationSocket:
    def __init__(self):
        self.closed = threading.Event()

    def settimeout(self, _timeout):
        pass

    def recv(self, _size):
        self.closed.wait(0.05)
        return b"" if self.closed.is_set() else b"active"

    def close(self):
        self.closed.set()


class MRCPlusActivationTests(unittest.TestCase):
    def test_activation_worker_is_single_and_stops_with_receiver(self):
        sock = _ActivationSocket()
        with mock.patch("mrcplus.quest.socket.create_connection", return_value=sock) as connect:
            receiver = MRCPlusStreamReceiver("127.0.0.1", activation_ip="192.0.2.1")
            receiver._activate_meta_mrc()
            self.assertTrue(receiver._activation_ready.wait(timeout=2))
            worker = receiver._activation_thread

            for _ in range(10):
                receiver._activate_meta_mrc()

            self.assertIs(receiver._activation_thread, worker)
            self.assertEqual(connect.call_count, 1)

            receiver.stop()
            self.assertFalse(worker.is_alive())

    def test_calibration_save_requires_a_mod_acknowledgement(self):
        receiver = MRCPlusStreamReceiver("127.0.0.1")

        def send(payload):
            if payload[4:8] == b"\x03\x00\x00\x00":
                receiver._calibration_responses.put({"ok": True})

        with mock.patch.object(receiver, "_send", side_effect=send) as send_mock:
            receiver.save_calibration((1, 2, 3), (0, 0, 0, 1), 70)

        self.assertEqual(send_mock.call_count, 2)

    def test_calibration_save_reports_missing_acknowledgement(self):
        receiver = MRCPlusStreamReceiver("127.0.0.1")

        with mock.patch.object(receiver, "_send"):
            with self.assertRaises(TimeoutError):
                receiver.save_calibration((1, 2, 3), (0, 0, 0, 1), 70, timeout=0.01)


if __name__ == "__main__":
    unittest.main()
