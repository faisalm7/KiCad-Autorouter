"""Exercise the confirmation form with fake fields, a fake clock and an in-memory child pipe."""
import io
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from . import private_entry as entry


class HaikuPrivateEntryTests(TestCase):
    key = 'sk-' + 'ant-' + 'unit_fixture_only'
    python = Path('/owned/WorkerPython/bin/python3.11')

    def test_one_provider_envelope_in_stdin_only(self):
        child = MagicMock()
        stream = io.BytesIO()
        child.return_value.stdin.write.side_effect = stream.write
        keys = {'Anthropic': self.key}
        entry.launch(keys, self.python, child=child, haiku_confirmation=True)
        self.assertEqual(json.loads(stream.getvalue()), {'Anthropic': self.key})
        self.assertEqual(keys, {})
        command, = child.call_args.args
        options = child.call_args.kwargs
        self.assertEqual(command, [str(self.python), '-I', '-S', '-B', str(entry.HERE/'haiku_confirmation.py'), 'run'])
        self.assertNotIn(self.key, str(command) + str(options))
        self.assertEqual((options['stdin'], options['stdout'], options['stderr']),
                         (subprocess.PIPE, subprocess.DEVNULL, subprocess.DEVNULL))
        self.assertTrue(options['close_fds'])
        self.assertFalse(options['shell'])
        for bad in ({'Anthropic': self.key, 'OpenAI': 'synthetic_extra'}, {'Anthropic': 'wrong_provider'}):
            with self.assertRaises(ValueError):
                entry.launch(bad, self.python, child=child, haiku_confirmation=True)
            self.assertEqual(bad, {})
        child.assert_called_once()

    def test_key_entry_opens_only_on_click_with_its_own_deadline(self):
        for click, after, allowed in ((600, 0, False), (599, 90, False), (599, 89, True)):
            with self.subTest(click=click, after=after):
                wx = MagicMock()
                start, cancel = MagicMock(), MagicMock()
                wx.Button.side_effect = [start, cancel]
                clock = [0]
                field = wx.TextCtrl.return_value
                field.GetValue.return_value = self.key
                field.IsEmpty.return_value = False

                def simulate():
                    wx.TextCtrl.assert_not_called()
                    self.assertEqual(wx.Button.call_args_list[0].kwargs['label'], 'Enter Anthropic key…')
                    submit = start.Bind.call_args.args[1]
                    clock[0] = click
                    submit(None)
                    if click >= 600:
                        wx.TextCtrl.assert_not_called()
                        wx.Frame.return_value.Destroy.assert_called_once()
                        return
                    wx.TextCtrl.assert_called_once_with(wx.Panel.return_value, style=wx.TE_PASSWORD)
                    field.GetValue.assert_not_called()
                    start.SetLabel.assert_called_once_with('Start approved confirmation')
                    clock[0] += after
                    submit(None)
                    if allowed:
                        field.ChangeValue.assert_called_once_with('')
                        submit(None)
                    else:
                        field.GetValue.assert_not_called()
                        field.ChangeValue.assert_called_once_with('')
                        wx.Frame.return_value.Destroy.assert_called_once()

                wx.App.return_value.MainLoop.side_effect = simulate
                with patch.dict(sys.modules, wx=wx), patch.object(entry, 'foreground'), \
                        patch.object(entry.time, 'monotonic', side_effect=lambda: clock[0]), \
                        patch.object(entry, 'launch') as launch:
                    entry.show(self.python, haiku_confirmation=True)
                self.assertEqual(launch.call_count, int(allowed))

    def test_centering_uses_the_pointer_display_even_with_negative_coordinates(self):
        frame, wx = MagicMock(), MagicMock()
        wx.Platform = 'unit'
        wx.Display.GetFromPoint.return_value = 2
        wx.Display.return_value.GetClientArea.return_value = SimpleNamespace(x=-1680, y=30, width=1680, height=1000)
        frame.GetSize.return_value = (520, 365)
        entry.foreground(wx, frame)
        wx.Display.assert_called_once_with(2)
        frame.SetPosition.assert_called_once_with((-1100, 347))
        frame.Show.assert_called_once()
        frame.Raise.assert_called_once()
