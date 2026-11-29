import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

with patch.dict(os.environ, {"COPPERPATH_PCB_HOST_PROBE_SOURCE": ""}):
    from experiments.native_editor_v1 import pcb_host_probe as host


class NativeHostStartupTests(unittest.TestCase):
    def setUp(self):
        clock_patch = patch.object(host, "time", wraps=host.time)
        self.clock = clock_patch.start().monotonic
        self.addCleanup(clock_patch.stop)
        self.clock.return_value = 0
        self.wx, self.aui, self.pcbnew = MagicMock(), MagicMock(), Mock()
        self.wx.Frame = MagicMock
        self.wx.App.IsMainLoopRunning.return_value = True
        self.wx.GetTopLevelWindows.return_value = []
        self.source = Path("/prepared/target.kicad_pcb")
        self.filename = self.pcbnew.GetBoard.return_value.GetFileName
        self.filename.return_value = str(self.source)
        self.receipt = io.StringIO()
        self.addCleanup(self.receipt.close)
        self.receipt.write = Mock(wraps=self.receipt.write)
        self.probe = host._HostProbe(self.wx, self.aui, self.pcbnew, self.source, self.receipt)

    def resume_at(self, seconds):
        self.wx.CallLater.assert_called_once()
        _, callback = self.wx.CallLater.call_args.args
        self.wx.CallLater.reset_mock()
        self.clock.return_value = seconds
        callback()

    def events(self):
        return [json.loads(call.args[0]) for call in self.receipt.write.call_args_list]

    def assert_stopped(self, reason):
        self.assertTrue(self.receipt.closed)
        self.assertEqual(self.events()[-1]["event"], "stopped")
        self.assertIn(reason, self.events()[-1]["reason"])
        self.wx.CallLater.assert_not_called()
        self.wx.Panel.assert_not_called()

    def test_waits_for_main_loop_then_exact_board_then_enabled_frame(self):
        frame, canvas = MagicMock(), Mock()
        panel = self.wx.Panel.return_value
        frame.GetId.return_value, canvas.GetId.return_value, panel.GetId.return_value = 1, 2, 3
        canvas.GetParent.return_value = panel.GetParent.return_value = frame
        manager = self.aui.AuiManager.GetManager.return_value
        manager.GetManagedWindow.return_value = frame
        pane = Mock(window=panel)
        pane.IsOk.side_effect = [False, True]  # Absent before AddPane, present after Update.
        draw = Mock(window=canvas, dock_direction=self.aui.AUI_DOCK_CENTER)
        manager.GetPane.side_effect = {"DrawFrame": draw, "LayersManager": Mock(), host._PANE: pane}.__getitem__
        self.pcbnew.GetCurrentSelection.return_value = []
        self.wx.GetTopLevelWindows.return_value = [object(), frame]

        self.wx.App.IsMainLoopRunning.return_value = False
        self.probe.attach()
        self.resume_at(host._ATTACH_SECONDS + 1)
        self.pcbnew.GetBoard.assert_not_called()
        self.wx.GetTopLevelWindows.assert_not_called()

        self.wx.App.IsMainLoopRunning.return_value = True
        self.filename.return_value = "/other/target.kicad_pcb"
        self.resume_at(host._ATTACH_SECONDS + 2)
        self.wx.GetTopLevelWindows.assert_not_called()
        self.assertEqual(self.events(), [])

        self.filename.return_value = str(self.source)
        ready_at = host._STARTUP_SECONDS - 1
        frame.IsEnabled.return_value = False
        self.resume_at(ready_at)
        self.aui.AuiManager.GetManager.assert_not_called()
        self.assertEqual([row["event"] for row in self.events()], ["board_ready"])

        frame.IsEnabled.return_value = True
        self.resume_at(ready_at + host._ATTACH_SECONDS - 1)
        self.assertEqual([row["event"] for row in self.events()], ["board_ready", "attached", "selection"])
        self.assertTrue(self.events()[1]["is_docked"])
        self.assertEqual(self.events()[2]["count"], 0)
        self.wx.CallLater.assert_not_called()
        self.assertFalse(self.receipt.closed)

    def test_wrong_board_reaches_startup_deadline_without_discovering_frames(self):
        self.filename.return_value = "/other/target.kicad_pcb"
        self.probe.attach()
        self.resume_at(host._STARTUP_SECONDS)
        self.assert_stopped("startup window")
        self.wx.GetTopLevelWindows.assert_not_called()

    def test_board_switch_before_attachment_stops_immediately(self):
        self.probe.attach()
        self.filename.return_value = "/other/target.kicad_pcb"
        self.resume_at(1)
        self.assert_stopped("active PCB changed")
        self.assertEqual([row["event"] for row in self.events()], ["board_ready", "stopped"])
        self.wx.GetTopLevelWindows.assert_called_once()

    def test_late_callback_cannot_attach_after_frame_deadline(self):
        self.probe.attach()
        self.probe.find_frame = Mock(return_value=(Mock(), Mock(), Mock()))
        self.probe.dock = Mock()
        self.resume_at(host._ATTACH_SECONDS + 1)
        self.assert_stopped("attach window")
        self.probe.dock.assert_not_called()

    def test_startup_scheduling_failure_leaves_a_terminal_receipt(self):
        self.pcbnew.GetBaseVersion.return_value = "10.0.8"
        self.wx.CallAfter.side_effect = RuntimeError("scheduler unavailable")
        modules = {"wx": self.wx, "wx.aui": self.wx.aui, "pcbnew": self.pcbnew}
        env = {"COPPERPATH_PCB_HOST_PROBE_SOURCE": str(self.source),
               "COPPERPATH_PCB_HOST_PROBE_RECEIPT": "/prepared/probe.jsonl"}
        with patch.dict(os.environ, env), patch.dict(sys.modules, modules), \
                patch.object(Path, "resolve", return_value=self.source), \
                patch.object(Path, "is_file", return_value=True), \
                patch.object(host, "_open_receipt", return_value=self.receipt):
            with self.assertRaises(RuntimeError):
                host._start()
        self.assertEqual([row["event"] for row in self.events()], ["stopped"])
        self.assert_stopped("RuntimeError")
