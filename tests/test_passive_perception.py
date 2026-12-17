"""Perception must be invisible: no console window, no stolen focus.

Reported symptom (2026-12-14): AEP kept spawning PowerShell windows, kept
taking the foreground away from whatever the user was typing into, kept
shuffling the client windows -- and produced nothing the user had asked for.

Two independent causes, and both are pinned here:

1. ``uia_argv.run`` was the only PowerShell launcher in the package without
   ``CREATE_NO_WINDOW``, and it is the one on the perception hot path.  Every
   pass therefore opened a real console window.

2. ``capture`` raised its target before screenshotting, because
   ``CopyFromScreen`` samples the foreground desktop.  That reasoning is right
   about ``CopyFromScreen`` and the fix was wrong: reading a background window
   became "bring it to the front", so a 60-second loop over seven clients
   moved the user's focus seven times a minute.

The repair is ``PrintWindow(PW_RENDERFULLCONTENT)``, which renders the target
into a device context without raising it, and a hard rule that ``capture`` only
raises a window when an operator has explicitly asked for it.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from unittest import mock

from agent_evolution_protocol.coordination import uia_argv

ROOT = Path(__file__).resolve().parents[1]
ADAPTERS = ROOT / "src/agent_evolution_protocol/coordination/wake_adapters"
SESSION = (ADAPTERS / "uia_session.ps1").read_text(encoding="utf-8")


def _capture_branch() -> str:
    start = SESSION.index("if ($Mode -eq 'capture')")
    end = SESSION.index("if ($Mode -eq 'compose')", start)
    return SESSION[start:end]


class NoConsoleWindowTests(unittest.TestCase):
    """The launcher must not flash a console at the user."""

    def _record(self, argv):
        recorded = {}

        def fake(cmd, **kwargs):
            recorded.update(kwargs)
            recorded["argv"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(uia_argv.subprocess, "run", fake):
            uia_argv.run(argv, timeout=5)
        return recorded

    def test_the_plain_argv_path_hides_the_console(self):
        recorded = self._record(["pwsh.exe", "-File", "ui.ps1", "-Mode", "observe"])
        self.assertEqual(recorded["creationflags"], uia_argv.CREATE_NO_WINDOW)

    def test_the_override_file_path_hides_the_console(self):
        # Non-ASCII arguments take the other branch.  Both must be silent: the
        # window that flashes is the same window either way.
        recorded = self._record(["pwsh.exe", "-File", "ui.ps1", "-Text", "请复核"])
        self.assertEqual(recorded["creationflags"], uia_argv.CREATE_NO_WINDOW)
        self.assertIn(uia_argv.PARAM_FILE_FLAG, recorded["argv"])

    def test_the_flag_is_zero_off_windows_so_the_call_sites_stay_neutral(self):
        # Not ``skipUnless(nt)``: the constant has to exist on every platform,
        # otherwise a POSIX run raises TypeError on a keyword it never needed.
        self.assertIsInstance(uia_argv.CREATE_NO_WINDOW, int)


class CaptureDoesNotStealFocusTests(unittest.TestCase):
    def test_capture_only_raises_a_window_when_explicitly_forced(self):
        branch = _capture_branch()
        gate = branch.index("if ($activateFirst) {")
        raise_call = branch.index("ShowWindowAsync($window.Hwnd, $captureShowMode)")
        self.assertLess(gate, raise_call)
        # A brace at two-space indent would close the guard, leaving the raise
        # call unconditional again -- which is exactly the reported symptom.
        self.assertNotIn("\n  }\n", branch[gate:raise_call],
                         "the raise call escaped the AEP_CAPTURE_ACTIVATE guard")

    def test_the_escape_hatch_is_an_explicit_environment_switch(self):
        self.assertIn("$activateFirst = ($env:AEP_CAPTURE_ACTIVATE -eq '1')",
                      _capture_branch())

    def test_capture_asks_for_off_screen_pixels_when_it_did_not_activate(self):
        branch = _capture_branch()
        self.assertIn("Get-WindowOcrText -Hwnd $window.Hwnd -PixelSource", branch)
        self.assertIn("'print'", branch)
        self.assertIn("'screen'", branch)

    def test_other_modes_keep_screen_pixels_by_default(self):
        # ``observe``, ``compose`` and ``select-ocr`` already establish that
        # their target is foreground.  Changing their default would be a
        # different, unmeasured change.
        self.assertIn("param([IntPtr]$Hwnd, [string]$Language = '', "
                      "[string]$PixelSource = 'screen')", SESSION)

    def test_the_off_screen_render_uses_render_full_content(self):
        # Flag 2 (PW_RENDERFULLCONTENT) is what makes a Chromium surface render
        # at all; flag 0 returns a blank frame for most Electron clients.
        self.assertIn("[AepUiWindow]::PrintWindow($Hwnd, $hdc, 2)", SESSION)
        self.assertIn("public static extern bool PrintWindow(IntPtr hWnd, IntPtr hdcBlt, uint nFlags)",
                      SESSION)

    def test_a_failed_off_screen_render_is_reported_not_silently_escalated(self):
        branch = _capture_branch()
        self.assertIn("PRINT_WINDOW_UNAVAILABLE", SESSION)
        # The refusal has to surface under the name the rest of the system
        # already understands, so delivery_preflight can diagnose it.
        self.assertIn("BACKGROUND_CAPTURE_UNVERIFIED", branch)

    def test_the_receipt_stops_claiming_the_foreground_always_changed(self):
        branch = _capture_branch()
        self.assertIn("foreground_changed  = $foregroundChanged", branch)
        self.assertNotIn("foreground_changed  = $true", branch)
        self.assertIn("'offscreen-whole-window'", branch)

    def test_a_forced_activation_puts_the_previous_window_back(self):
        branch = _capture_branch()
        self.assertIn("$previousForeground = [AepUiWindow]::GetForegroundWindow()", branch)
        self.assertIn("Set-AepForegroundWindow -Hwnd $previousForeground", branch)
        # SW_SHOW rather than SW_RESTORE: putting a window back must not also
        # un-maximise it.
        self.assertIn("-Hwnd $previousForeground -ShowMode 5", branch)


def _activity_function() -> str:
    start = SESSION.index("function Get-ActivityEvidence {")
    end = SESSION.index("\nfunction ", start + 10)
    return SESSION[start:end]


class ActivityEvidenceUsesTheTargetsOwnPixelsTests(unittest.TestCase):
    """The activity verdict is published; its pixels must be the target's.

    Measured 2026-12-17: a passive ``capture --ocr`` of the backgrounded Qoder
    window produced two screenshots -- the target rendered off-screen, and the
    WorkBuddy window that was in front, taken by the activity probe's
    ``CopyFromScreen``.  The verdict from the second one would have been
    published as the target's ``activity_state``.
    """

    def test_the_activity_ocr_forwards_the_pixel_source_it_was_given(self):
        body = _activity_function()
        self.assertIn("[string]$PixelSource = 'screen'", body)
        self.assertIn("Get-WindowOcrText -Hwnd $Hwnd -PixelSource $PixelSource", body)

    def test_the_verdict_says_which_pixels_it_came_from(self):
        body = _activity_function()
        self.assertIn("ocr_pixel_source = $ocrPixelSource", body)
        self.assertIn("ocr_error = $ocrError", body)

    def test_a_background_target_is_read_off_screen_not_from_the_desktop(self):
        start = SESSION.index("$activityPixelSource =")
        call = SESSION[start:SESSION.index("-PixelSource $activityPixelSource", start)]
        self.assertIn("[AepUiWindow]::GetForegroundWindow() -eq $window.Hwnd", call)
        self.assertIn("'print'", call)
        # The old call site passed no pixel source at all, which silently meant
        # "screen" -- the whole defect.
        self.assertIn("-PixelSource $activityPixelSource", SESSION)


if __name__ == "__main__":
    unittest.main()
