import unittest
from unittest import mock

from mrcplus.app import Core


class CalibrationStartTests(unittest.TestCase):
    def _core(self, quest=None):
        core = Core.__new__(Core)
        core.settings = object()
        core.headset = mock.Mock()
        core.headset.target_serial.return_value = "headset"
        core.camera_frame = mock.Mock(return_value=object())
        core.quest = quest
        core.connect_quest = mock.Mock()
        core.calib = mock.Mock()
        return core

    def test_calibration_start_connects_the_mod_receiver_first(self):
        core = self._core()
        order = []
        core.connect_quest.side_effect = lambda: order.append("connect")

        with mock.patch("mrcplus.app.threading.Thread") as thread:
            thread.return_value.start.side_effect = lambda: order.append("calibrate")
            core.action("calib_start", {})

        core.connect_quest.assert_called_once_with()
        self.assertEqual(order, ["connect", "calibrate"])

    def test_calibration_start_reuses_a_live_receiver(self):
        quest = mock.Mock()
        quest.is_alive.return_value = True
        core = self._core(quest)

        with mock.patch("mrcplus.app.threading.Thread") as thread:
            core.action("calib_start", {})

        core.connect_quest.assert_not_called()
        thread.assert_called_once_with(target=core.calib.start, args=("manual",), daemon=True)

    def test_calibration_start_reconnects_a_stopped_receiver(self):
        quest = mock.Mock()
        quest.is_alive.return_value = False
        core = self._core(quest)

        with mock.patch("mrcplus.app.threading.Thread"):
            core.action("calib_start", {})

        core.connect_quest.assert_called_once_with()

    def test_calibration_can_start_from_saved_ip_without_adb(self):
        core = self._core()
        core.headset.target_serial.return_value = None
        core.headset.ip = "192.0.2.10"

        with mock.patch("mrcplus.app.threading.Thread"):
            core.action("calib_start", {})

        core.connect_quest.assert_called_once_with()
