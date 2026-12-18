"""The UIA3 driver, exercised against a fake accessibility tree.

These tests do not touch a real client: the point is the decision logic --
which control counts as a composer, what counts as proof of a write, and when
the driver must stand down and let the OCR adapter run.  A live test would
answer "does this build cooperate", which is a different question and one that
has to be re-asked on every launch (renderer accessibility is decided at
startup, and the same client answered 1090 elements on one launch and 9 on the
next).
"""

import unittest
import sys
from types import SimpleNamespace
from unittest.mock import patch

from agent_evolution_protocol.coordination import uia3


class FakeRect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    def width(self):
        return self.right - self.left

    def height(self):
        return self.bottom - self.top


class FakeInfo:
    def __init__(self, control_type="Pane", name="", enabled=True, process_id=4321,
                 handle=77, automation_id="", class_name="", runtime_id=(42, 77)):
        self.control_type = control_type
        self.name = name
        self.enabled = enabled
        self.process_id = process_id
        self.handle = handle
        self.automation_id = automation_id
        self.class_name = class_name
        self.runtime_id = runtime_id


class FakeValue:
    def __init__(self, owner):
        self._owner = owner

    @property
    def CurrentValue(self):
        return self._owner.value

    def SetValue(self, text):
        if not self._owner.writable:
            raise RuntimeError("ValuePattern is read-only")
        self._owner.value = text


class FakeElement:
    def __init__(self, control_type="Pane", name="", enabled=True, focusable=True,
                 rect=None, value="", writable=True, visible=True):
        self.element_info = FakeInfo(control_type=control_type, name=name, enabled=enabled)
        self._focusable = focusable
        self._rect = rect or FakeRect(0, 0, 100, 40)
        self._visible = visible
        self.value = value
        self.writable = writable
        self.focused = 0
        self.keys = []
        self.clicks = 0
        self.iface_value = FakeValue(self)

    def is_visible(self):
        return self._visible

    def rectangle(self):
        return self._rect

    def is_keyboard_focusable(self):
        return self._focusable

    def set_focus(self):
        self.focused += 1

    def type_keys(self, keys):
        self.set_focus()
        self.keys.append(keys)
        if keys == "^a^v":
            self.value = self._clipboard_text
        elif keys == "{ENTER}":
            # A real client clears the editor when the message is submitted.
            self.value = ""

    def click_input(self):
        self.clicks += 1


class FakeWindow:
    def __init__(self, elements, title="Client"):
        self._elements = elements
        self._title = title
        self.element_info = FakeInfo(control_type="Window", name=title)
        self.focused = 0

    def descendants(self):
        return list(self._elements)

    def set_focus(self):
        self.focused += 1

    def window_text(self):
        return self._title

    def rectangle(self):
        return FakeRect(0, 0, 1200, 900)


def _profile(**extra):
    profile = {"agent": "client", "process": "Client", "title": "Client",
               "exe": "C:/nonexistent/Client.exe", "transport": "ocr",
               "session_marker": "Task chat", "model_marker": "Model",
               "reply_timeout_seconds": 5, "readback_timeout_seconds": 1,
               "send_mode": "enter"}
    profile.update(extra)
    return profile


class ComposerSelectionTests(unittest.TestCase):
    def test_the_lowest_focusable_edit_is_the_composer(self):
        # A chat composer sits under the transcript; a URL bar or a search box
        # sits above it.  Picking the first editable control in the tree is how
        # an earlier adapter typed a dispatch into the address bar.
        search = FakeElement(control_type="Edit", name="search",
                             rect=FakeRect(0, 10, 400, 50))
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1200, 880))
        driver = uia3.Uia3Driver()
        chosen = driver.composer_candidates(FakeWindow([search, composer]))
        self.assertEqual([element.element_info.name for element in chosen],
                         ["search", "composer"])

    def test_disabled_and_unfocusable_controls_are_not_candidates(self):
        disabled = FakeElement(control_type="Edit", name="disabled", enabled=False,
                               rect=FakeRect(0, 800, 1200, 880))
        unfocusable = FakeElement(control_type="Edit", name="unfocusable", focusable=False,
                                  rect=FakeRect(0, 800, 1200, 880))
        pane = FakeElement(control_type="Pane", name="pane",
                           rect=FakeRect(0, 900, 1200, 950))
        driver = uia3.Uia3Driver()
        self.assertEqual(driver.composer_candidates(FakeWindow([disabled, unfocusable, pane])), [])


class ProcessIdentityTests(unittest.TestCase):
    @staticmethod
    def _pids(profile, rows):
        fake_psutil = SimpleNamespace(
            process_iter=lambda _fields: [SimpleNamespace(info=row) for row in rows])
        with patch.dict(sys.modules, {"psutil": fake_psutil}):
            return uia3._pids_for(profile)

    def test_version_root_accepts_the_right_qoder_updater_binary_only(self):
        profile = _profile(
            exe=r"D:\Programs\Qoder\.qoder-versions\0.5.3\Qoder.exe",
            allowed_exe_roots=[r"D:\Programs\Qoder\.qoder-versions"],
        )
        pids = self._pids(profile, [
            {"pid": 1, "name": "Qoder.exe",
             "exe": r"D:\Programs\Qoder\.qoder-versions\0.5.7\Qoder.exe"},
            {"pid": 2, "name": "Qoder.exe",
             "exe": r"D:\Programs\QoderCN\.qoder-versions\0.5.7\Qoder.exe"},
        ])
        self.assertEqual(pids, [1])


class ObserveTests(unittest.TestCase):
    def test_observe_reports_structure_and_busy_state(self):
        elements = [FakeElement(control_type="Text", name="Transcript"),
                    FakeElement(control_type="Button", name="停止生成"),
                    FakeElement(control_type="Edit", name="composer",
                                rect=FakeRect(0, 800, 1200, 880))]
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow(elements), {"handle": 1})):
            report = driver.observe(_profile())
        self.assertEqual(report["client"], "uia3")
        self.assertEqual(report["element_count"], 3)
        self.assertEqual(report["input_candidate_count"], 1)
        self.assertTrue(report["input_found"])
        self.assertEqual(report["activity_state"], "busy")
        self.assertIn("停止生成", report["activity_evidence"]["hits"])

    def test_transcript_text_and_hidden_stop_do_not_pin_the_client_busy(self):
        # Measured 2026-11-15: a scrolled-away reply containing 执行中 and a
        # stop button outside the visible tree kept a strict dispatch deferred
        # while the composer was idle.
        elements = [
            FakeElement(control_type="Text",
                        name="这与“发送后/执行中”状态一致。",
                        rect=FakeRect(1332, -3045, 2455, -2981), visible=False),
            FakeElement(control_type="Button", name="停止生成", visible=False),
            FakeElement(control_type="Edit", name="发送任务消息",
                        rect=FakeRect(1321, 1842, 2471, 1920)),
        ]
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow(elements), {"handle": 1})):
            report = driver.observe(_profile())
        self.assertEqual(report["activity_state"], "ready")
        self.assertIn("发送", report["activity_evidence"]["hits"])

    def test_a_visible_stop_control_still_means_busy(self):
        elements = [
            FakeElement(control_type="Text", name="执行中"),
            FakeElement(control_type="Button", name="停止生成"),
            FakeElement(control_type="Edit", name="发送任务消息",
                        rect=FakeRect(1321, 1842, 2471, 1920)),
        ]
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow(elements), {"handle": 1})):
            report = driver.observe(_profile())
        self.assertEqual(report["activity_state"], "busy")

    def test_capture_reads_names_and_editor_values(self):
        elements = [FakeElement(control_type="Text", name="hello"),
                    FakeElement(control_type="Edit", name="composer", value="draft")]
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow(elements), {})):
            text = driver.capture(_profile())
        self.assertIn("hello", text)
        self.assertIn("draft", text)


class StrictSessionProofTests(unittest.TestCase):
    @staticmethod
    def profile():
        return _profile(
            transport="uia",
            session_proof={
                "session_region": {"left": 0.25, "top": 0.0, "right": 0.70, "bottom": 0.25},
                "model_region": {"left": 0.70, "top": 0.0, "right": 1.0, "bottom": 0.25},
                "selector_region": {"left": 0.0, "top": 0.0, "right": 0.25, "bottom": 1.0},
                "composer_region": {"left": 0.25, "top": 0.75, "right": 1.0, "bottom": 1.0},
            },
        )

    def test_sidebar_marker_does_not_count_as_the_active_conversation(self):
        # The name exists in the left selector, but the currently open pane has
        # no matching header.  It may be clicked once for a deliberate session
        # switch, yet it can never authorize input without a post-switch active
        # region proof.
        sidebar = FakeElement(control_type="Text", name="Task chat",
                              rect=FakeRect(10, 120, 220, 160))
        model = FakeElement(control_type="Button", name="Model",
                            rect=FakeRect(950, 45, 1100, 80))
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window", return_value=(FakeWindow([sidebar, model]), {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=self.profile()["exe"]), \
                patch.object(uia3.time, "sleep"):
            result = driver.attest_original_session(self.profile())
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "ATTESTATION_ACTIVE_SESSION_NOT_VISIBLE")
        self.assertEqual(sidebar.clicks, 1)

    def test_duplicate_sidebar_candidates_are_refused_without_a_click(self):
        first = FakeElement(control_type="Text", name="Task chat", rect=FakeRect(10, 120, 220, 160))
        second = FakeElement(control_type="Text", name="Task chat", rect=FakeRect(10, 180, 220, 220))
        model = FakeElement(control_type="Button", name="Model", rect=FakeRect(950, 45, 1100, 80))
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window", return_value=(FakeWindow([first, second, model]), {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=self.profile()["exe"]):
            result = driver.attest_original_session(self.profile())
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "ATTESTATION_SELECTOR_AMBIGUOUS")
        self.assertEqual(first.clicks + second.clicks, 0)

    def test_bounded_header_and_model_markers_create_a_strict_preinput_proof(self):
        header = FakeElement(control_type="Text", name="Task chat", rect=FakeRect(420, 45, 700, 80))
        model = FakeElement(control_type="Button", name="Model", rect=FakeRect(950, 45, 1100, 80))
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window", return_value=(FakeWindow([header, model]), {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=self.profile()["exe"]):
            result = driver.attest_original_session(self.profile())
        self.assertTrue(result["valid"])
        self.assertEqual(result["evidence"]["marker_scope"], "active-transcript")
        self.assertEqual(result["evidence"]["session_switch"]["result"], "already-active")
        self.assertEqual(result["surface"]["target_id"], "hwnd:77|runtime:42.77")

    def test_calibration_proves_the_route_without_focusing_or_writing(self):
        profile = self.profile()
        header = FakeElement(control_type="Text", name="Task chat", rect=FakeRect(420, 45, 700, 80))
        model = FakeElement(control_type="Button", name="Model", rect=FakeRect(950, 45, 1100, 80))
        composer = FakeElement(control_type="Edit", name="composer", rect=FakeRect(420, 800, 1100, 870))
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window", return_value=(FakeWindow([header, model, composer]), {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]):
            result = driver.calibrate_route(profile, profile["session_proof"])
        self.assertTrue(result["valid"])
        self.assertEqual(result["status"], "CALIBRATED")
        self.assertEqual(result["composer_candidate_count"], 1)
        self.assertEqual(composer.focused, 0)
        self.assertEqual(composer.keys, [])
        self.assertEqual(composer.clicks, 0)
        self.assertFalse(result["desktop_input_performed"])
        self.assertFalse(result["message_visible"])
        self.assertFalse(result["agent_ack"])

    def test_calibration_refuses_missing_or_ambiguous_composer(self):
        profile = self.profile()
        header = FakeElement(control_type="Text", name="Task chat", rect=FakeRect(420, 45, 700, 80))
        model = FakeElement(control_type="Button", name="Model", rect=FakeRect(950, 45, 1100, 80))
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window", return_value=(FakeWindow([header, model]), {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]):
            missing = driver.calibrate_route(profile, profile["session_proof"])
        self.assertFalse(missing["valid"])
        self.assertEqual(missing["status"], "CALIBRATION_COMPOSER_NOT_FOUND")

        first = FakeElement(control_type="Edit", name="composer", rect=FakeRect(420, 800, 760, 870))
        second = FakeElement(control_type="Document", name="composer 2", rect=FakeRect(780, 800, 1100, 870))
        with patch.object(driver, "find_window", return_value=(FakeWindow([header, model, first, second]), {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]):
            ambiguous = driver.calibrate_route(profile, profile["session_proof"])
        self.assertFalse(ambiguous["valid"])
        self.assertEqual(ambiguous["status"], "CALIBRATION_COMPOSER_AMBIGUOUS")
        self.assertEqual(first.focused + second.focused, 0)

    def test_calibration_reselects_only_the_exact_bounded_selector_then_reproofs(self):
        profile = self.profile()
        # A renderer can expose a container and a leaf with the same title and
        # top-left point.  The container was deliberately excluded from marker
        # matches; selector re-location must not accidentally click it anyway.
        overlay = FakeElement(control_type="Pane", name="Task chat",
                              rect=FakeRect(10, 120, 300, 200))
        selector = FakeElement(control_type="Text", name="Task chat",
                               rect=FakeRect(10, 120, 220, 160))
        model = FakeElement(control_type="Button", name="Model", rect=FakeRect(950, 45, 1100, 80))
        header = FakeElement(control_type="Text", name="Task chat", rect=FakeRect(420, 45, 700, 80))
        composer = FakeElement(control_type="Edit", name="composer", rect=FakeRect(420, 800, 1100, 870))
        initial = FakeWindow([overlay, selector, model])
        selected = FakeWindow([header, model, composer])
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window", side_effect=[
                (initial, {"handle": 77}), (selected, {"handle": 77}),
                (selected, {"handle": 77}),
        ]), patch.object(uia3.process_info, "image_path", return_value=profile["exe"]), \
                patch.object(uia3.time, "sleep"):
            result = driver.calibrate_route(profile, profile["session_proof"], select_original=True)
        self.assertTrue(result["valid"])
        self.assertTrue(result["selected_original"])
        self.assertEqual(overlay.clicks, 0)
        self.assertEqual(selector.clicks, 1)
        self.assertEqual(composer.focused, 0)
        self.assertEqual(composer.keys, [])


class DeliverTests(unittest.TestCase):
    def test_valuepattern_write_is_proven_by_reading_the_event_id_back(self):
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1200, 880))
        window = FakeWindow([composer])
        driver = uia3.Uia3Driver()

        def _capture(_profile):
            # After the send, the message is in the transcript and the editor
            # is empty again.
            return "conversation EVT-ABCDEFG" if composer.keys else ""

        with patch.object(driver, "find_window", return_value=(window, {})), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", return_value=77), \
                patch.object(driver, "capture", side_effect=_capture), \
                patch.object(uia3.time, "sleep"):
            result = driver.deliver(_profile(), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        self.assertEqual(result["status"], "message-visible")
        self.assertTrue(result["task_delivered"])
        self.assertEqual(result["write_method"], "uia3-valuepattern")
        self.assertEqual(result["send_action_evidence"]["foreground"]["actual_hwnd"], 77)
        self.assertTrue(result["send_action_evidence"]["executed"])
        self.assertEqual(composer.keys, ["{ENTER}"])

    def test_a_read_only_editor_falls_back_to_the_clipboard(self):
        composer = FakeElement(control_type="Edit", name="composer", writable=False,
                               rect=FakeRect(0, 800, 1200, 880))
        window = FakeWindow([composer])
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(window, {})), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", return_value=77), \
                patch.object(driver, "_set_clipboard") as clipboard, \
                patch.object(driver, "capture", return_value="body EVT-ABCDEFG"), \
                patch.object(uia3.time, "sleep"):
            composer._clipboard_text = "body EVT-ABCDEFG"
            result = driver.deliver(_profile(), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        clipboard.assert_called_once()
        self.assertEqual(result["write_method"], "uia3-clipboard-paste")
        self.assertEqual(result["write_evidence"]["foreground"]["actual_hwnd"], 77)
        self.assertEqual(result["status"], "message-visible")

    def test_clipboard_paste_refuses_a_non_foreground_target_before_any_input(self):
        composer = FakeElement(control_type="Edit", name="composer", writable=False,
                               rect=FakeRect(0, 800, 1200, 880))
        window = FakeWindow([composer])
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(window, {})), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", return_value=999), \
                patch.object(driver, "_set_clipboard") as clipboard:
            result = driver.deliver(_profile(), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        self.assertEqual(result["status"], "input-not-confirmed")
        self.assertEqual(result["write_method"], "uia3-foreground-not-proven")
        self.assertEqual(result["write_evidence"]["foreground"]["reason"],
                         "FOREGROUND_WINDOW_MISMATCH")
        self.assertEqual(result["write_evidence"]["foreground"]["expected_hwnd"], 77)
        self.assertEqual(result["write_evidence"]["foreground"]["actual_hwnd"], 999)
        clipboard.assert_not_called()
        self.assertEqual(composer.keys, [])

    def test_plain_enter_refuses_a_non_foreground_target_and_returns_evidence(self):
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1200, 880))
        window = FakeWindow([composer])
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(window, {})), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", return_value=999):
            result = driver.deliver(_profile(), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        self.assertEqual(result["status"], "send-control-not-found")
        self.assertEqual(result["send_reason"], "FOREGROUND_WINDOW_NOT_PROVEN")
        evidence = result["send_action_evidence"]
        self.assertFalse(evidence["executed"])
        self.assertEqual(evidence["foreground"]["expected_hwnd"], 77)
        self.assertEqual(evidence["foreground"]["actual_hwnd"], 999)
        self.assertEqual(composer.keys, [])

    def test_no_editable_control_is_reported_instead_of_clicked(self):
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow([]), {})):
            result = driver.deliver(_profile(), "body", "EVT-ABCDEFG")
        self.assertEqual(result["status"], "NO_INPUT_CONTROL")
        self.assertFalse(result["task_delivered"])

    def test_surface_change_is_refused_before_the_composer_is_typed(self):
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1200, 880))
        window = FakeWindow([composer])
        driver = uia3.Uia3Driver()
        expected = {
            "kind": "desktop-uia3", "pid": 4321, "title": "Client",
            "actual_exe": "C:/expected/Client.exe", "path_match_mode": "exact",
            "path_policy_digest": "", "target_id": "hwnd:77|runtime:42.77",
        }
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value="C:/other/Client.exe"):
            result = driver.deliver(_profile(exe="C:/expected/Client.exe"), "body EVT-ABCDEFG",
                                    "EVT-ABCDEFG", expected_surface=expected)
        self.assertEqual(result["status"], "attestation-surface-changed")
        self.assertEqual(composer.keys, [])

    def test_same_window_session_change_is_refused_after_composer_focus(self):
        profile = StrictSessionProofTests.profile()
        header = FakeElement(control_type="Text", name="Task chat",
                             rect=FakeRect(420, 45, 700, 80))
        model = FakeElement(control_type="Button", name="Model",
                            rect=FakeRect(950, 45, 1100, 80))
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(420, 800, 1100, 870))
        window = FakeWindow([header, model, composer])
        original_focus = composer.set_focus

        def switch_chat_before_write():
            original_focus()
            header.element_info.name = "Other chat"

        composer.set_focus = switch_chat_before_write
        expected = {
            "kind": "desktop-uia3", "pid": 4321, "title": "Client",
            "actual_exe": profile["exe"], "path_match_mode": "exact",
            "path_policy_digest": "", "target_id": "hwnd:77|runtime:42.77",
        }
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=expected)
        self.assertEqual(result["status"], "attestation-surface-changed")
        self.assertEqual(result["reason"], "ATTESTATION_ACTIVE_SESSION_NOT_VISIBLE")
        self.assertEqual(composer.keys, [])

    def test_button_send_uses_the_already_attested_window(self):
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1200, 880))
        button = FakeElement(control_type="Button", name="Send",
                             rect=FakeRect(1120, 800, 1200, 880))
        window = FakeWindow([composer, button])
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})) as locate, \
                patch.object(driver, "capture", return_value="body EVT-ABCDEFG"), \
                patch.object(uia3.time, "sleep"):
            result = driver.deliver(_profile(send_mode="button"), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        self.assertEqual(result["send_method"], "uia3-send-button")
        self.assertEqual(button.clicks, 1)
        self.assertEqual(locate.call_count, 1)

    def test_button_mode_without_a_button_never_falls_back_to_enter(self):
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1200, 880))
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow([composer]), {})):
            result = driver.deliver(_profile(send_mode="button"), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        self.assertEqual(result["status"], "send-control-not-found")
        self.assertEqual(result["send_reason"], "BUTTON_NOT_FOUND")
        self.assertEqual(composer.keys, [])

    def test_failed_button_click_never_falls_back_to_enter(self):
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1120, 880))
        button = FakeElement(control_type="Button", name="Send",
                             rect=FakeRect(1120, 800, 1200, 880))

        def _fail_click():
            raise RuntimeError("button vanished")

        button.click_input = _fail_click
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow([composer, button]), {})):
            result = driver.deliver(_profile(send_mode="button"), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        self.assertEqual(result["status"], "send-control-not-found")
        self.assertEqual(result["send_reason"], "BUTTON_CLICK_FAILED")
        self.assertEqual(composer.keys, [])

    def test_ambiguous_send_buttons_fail_closed(self):
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1050, 880))
        first = FakeElement(control_type="Button", name="Send",
                            rect=FakeRect(1050, 800, 1120, 880))
        second = FakeElement(control_type="Button", name="发送",
                             rect=FakeRect(1120, 800, 1200, 880))
        driver = uia3.Uia3Driver()
        with patch.object(driver, "find_window", return_value=(FakeWindow([composer, first, second]), {})):
            result = driver.deliver(_profile(send_mode="button"), "body EVT-ABCDEFG", "EVT-ABCDEFG")
        self.assertEqual(result["status"], "send-control-not-found")
        self.assertEqual(result["send_reason"], "BUTTON_AMBIGUOUS")
        self.assertEqual(first.clicks + second.clicks, 0)
        self.assertEqual(composer.keys, [])

    def test_missing_or_auto_mode_never_authorizes_enter(self):
        for mode in (None, "auto", "unexpected"):
            composer = FakeElement(control_type="Edit", name="composer",
                                   rect=FakeRect(0, 800, 1200, 880))
            profile = _profile()
            if mode is None:
                profile.pop("send_mode")
            else:
                profile["send_mode"] = mode
            driver = uia3.Uia3Driver()
            with patch.object(driver, "find_window", return_value=(FakeWindow([composer]), {})):
                result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG")
            self.assertEqual(result["status"], "send-control-not-found")
            self.assertEqual(result["send_reason"], "SEND_MODE_NOT_EXPLICIT")
            self.assertEqual(composer.keys, [])


class RecipeDeliverTests(unittest.TestCase):
    """The calibrated chain: capture, attest, one action, execution evidence."""

    @staticmethod
    def profile():
        return _profile(
            transport="uia",
            workspace_id="ws-tests",
            session_provider="uia",
            require_strict_session_attestation=True,
            send_mode="button",
            session_proof=StrictSessionProofTests.profile()["session_proof"],
        )

    @staticmethod
    def elements(button_name="Send"):
        header = FakeElement(control_type="Text", name="Task chat",
                             rect=FakeRect(420, 45, 700, 80))
        model = FakeElement(control_type="Button", name="Model",
                            rect=FakeRect(950, 45, 1100, 80))
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(420, 800, 1100, 870))
        button = FakeElement(control_type="Button", name=button_name,
                             rect=FakeRect(1120, 800, 1200, 880))
        return FakeWindow([header, model, composer, button]), composer, button

    @staticmethod
    def capture(driver, profile, window, mechanism):
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]):
            return driver.recipe_capture(profile, mechanism=mechanism)

    def test_capture_is_read_only_and_seals_a_verifiable_recipe(self):
        profile = self.profile()
        window, composer, button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        result = self.capture(driver, profile, window, "uia-button")
        self.assertEqual(result["status"], "RECIPE_CREATED")
        self.assertFalse(result["desktop_input_performed"])
        self.assertFalse(result["message_visible"])
        self.assertEqual(composer.keys, [])
        self.assertEqual(composer.focused, 0)
        self.assertEqual(button.clicks, 0)
        recipe = result["recipe"]
        self.assertEqual(recipe["mechanism"], "uia-button")
        self.assertEqual(recipe["button"]["name"], "Send")
        self.assertTrue(recipe["surface_sha256"].startswith("sha256:"))

    def test_recipe_button_delivery_runs_exactly_one_click_and_records_evidence(self):
        profile = self.profile()
        window, composer, button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        captured = self.capture(driver, profile, window, "uia-button")
        self.assertEqual(captured["status"], "RECIPE_CREATED")

        def submit():
            button.clicks += 1
            composer.value = ""

        button.click_input = submit
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]), \
                patch.object(driver, "capture", return_value="conversation EVT-ABCDEFG"), \
                patch.object(uia3.time, "sleep"):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=captured["surface"],
                                    send_recipe=captured["recipe"])
        self.assertEqual(result["status"], "message-visible")
        self.assertTrue(result["task_delivered"])
        self.assertEqual(button.clicks, 1)
        self.assertEqual(composer.keys, [])
        evidence = result["send_action_evidence"]
        self.assertEqual(evidence["mechanism"], "uia-button")
        self.assertEqual(evidence["action_count"], 1)
        self.assertEqual(evidence["recipe_sha256"], captured["recipe"]["recipe_sha256"])
        self.assertEqual(evidence["pre_surface_sha256"], captured["recipe"]["surface_sha256"])
        self.assertTrue(evidence["post_surface_sha256"].startswith("sha256:"))

    def test_explicit_enter_recipe_sends_the_calibrated_composer_only(self):
        profile = self.profile()
        window, composer, button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        captured = self.capture(driver, profile, window, "explicit-enter")
        self.assertEqual(captured["status"], "RECIPE_CREATED")
        self.assertEqual(captured["recipe"]["mechanism"], "explicit-enter")
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", return_value=77), \
                patch.object(driver, "capture", return_value="conversation EVT-ABCDEFG"), \
                patch.object(uia3.time, "sleep"):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=captured["surface"],
                                    send_recipe=captured["recipe"])
        self.assertEqual(result["status"], "message-visible")
        self.assertEqual(composer.keys, ["{ENTER}"])
        self.assertEqual(result["send_action_evidence"]["foreground"]["actual_hwnd"], 77)
        self.assertEqual(button.clicks, 0)
        self.assertEqual(result["send_action_evidence"]["mechanism"], "explicit-enter")

    def test_enter_action_evidence_survives_post_surface_read_failure(self):
        profile = self.profile()
        window, composer, _button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        captured = self.capture(driver, profile, window, "explicit-enter")
        original_surface = driver._surface

        def surface(*args, **kwargs):
            if composer.keys:
                return None, "POST_SURFACE_UNREADABLE"
            return original_surface(*args, **kwargs)

        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]), \
                patch.object(driver, "_surface", side_effect=surface), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", return_value=77), \
                patch.object(driver, "capture", return_value="conversation EVT-ABCDEFG"), \
                patch.object(uia3.time, "sleep"):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=captured["surface"],
                                    send_recipe=captured["recipe"])
        self.assertEqual(result["status"], "message-visible")
        self.assertEqual(result["send_action_evidence"]["post_surface_sha256"], "")
        self.assertEqual(result["send_action_evidence"]["foreground"]["actual_hwnd"], 77)
        self.assertTrue(result["send_action_evidence"]["executed"])

    def test_recipe_enter_exception_retains_foreground_and_stays_uncertain(self):
        profile = self.profile()
        window, composer, button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        captured = self.capture(driver, profile, window, "explicit-enter")

        def enter_failed(_keys):
            raise RuntimeError("Enter outcome unavailable")

        composer.type_keys = enter_failed
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", return_value=77):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=captured["surface"],
                                    send_recipe=captured["recipe"])
        self.assertEqual(result["status"], "send-action-uncertain")
        self.assertEqual(result["reason"], "ENTER_SEND_FAILED")
        evidence = result["send_action_evidence"]
        self.assertEqual(evidence["state"], "UNCERTAIN")
        self.assertNotIn("executed", evidence)
        self.assertEqual(evidence["foreground"]["actual_hwnd"], 77)
        self.assertEqual(button.clicks, 0)

    def test_explicit_enter_refuses_a_non_foreground_target_without_pressing_enter(self):
        profile = self.profile()
        window, composer, button = self.elements()
        composer.writable = False
        composer._clipboard_text = "body EVT-ABCDEFG"
        driver = uia3.Uia3Driver(min_elements=1)
        captured = self.capture(driver, profile, window, "explicit-enter")
        with patch.object(driver, "find_window", return_value=(window, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]), \
                patch.object(driver, "_set_foreground_window"), \
                patch.object(driver, "_foreground_handle", side_effect=[77, 999]), \
                patch.object(driver, "_set_clipboard") as clipboard, \
                patch.object(uia3.time, "sleep"):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=captured["surface"],
                                    send_recipe=captured["recipe"])
        self.assertEqual(result["status"], "send-recipe-hold")
        self.assertEqual(result["reason"], "FOREGROUND_WINDOW_NOT_PROVEN")
        self.assertEqual(result["write_evidence"]["foreground"]["actual_hwnd"], 77)
        self.assertEqual(result["send_action_evidence"]["foreground"]["actual_hwnd"], 999)
        self.assertFalse(result["send_action_evidence"]["executed"])
        self.assertIn("EVT-ABCDEFG", composer.value)
        self.assertEqual(composer.keys, ["^a^v"])
        clipboard.assert_called_once()
        self.assertEqual(button.clicks, 0)

    def test_a_button_recipe_without_its_button_holds_before_any_typing(self):
        profile = self.profile()
        window, composer, button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        captured = self.capture(driver, profile, window, "uia-button")
        renamed, renamed_composer, _renamed_button = self.elements(button_name="Send it")
        with patch.object(driver, "find_window", return_value=(renamed, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=captured["surface"],
                                    send_recipe=captured["recipe"])
        self.assertEqual(result["status"], "send-recipe-hold")
        self.assertEqual(result["reason"], "CONTROL_NOT_UNIQUE")
        # The hold happened before composer focus and before any write, and it
        # never degrades into the profile's Enter mode.
        self.assertEqual(renamed_composer.focused, 0)
        self.assertEqual(renamed_composer.keys, [])
        self.assertEqual(renamed_composer.value, "")
        self.assertNotIn("send_action_evidence", result)

    def test_a_drifted_surface_holds_even_when_the_control_still_matches(self):
        profile = self.profile()
        window, _composer, _button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        captured = self.capture(driver, profile, window, "uia-button")
        moved = FakeWindow([FakeElement(control_type="Text", name="Task chat",
                                        rect=FakeRect(420, 45, 700, 80)),
                            FakeElement(control_type="Button", name="Model",
                                        rect=FakeRect(950, 45, 1100, 80)),
                            FakeElement(control_type="Edit", name="composer",
                                        rect=FakeRect(420, 800, 1100, 870)),
                            FakeElement(control_type="Button", name="Send",
                                        rect=FakeRect(1120, 800, 1200, 880))],
                           title="Another client")
        with patch.object(driver, "find_window", return_value=(moved, {"handle": 77})), \
                patch.object(uia3.process_info, "image_path", return_value=profile["exe"]):
            result = driver.deliver(profile, "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    expected_surface=captured["surface"],
                                    send_recipe=captured["recipe"])
        self.assertEqual(result["status"], "attestation-surface-changed")

    def test_capture_refuses_an_ambiguous_send_button(self):
        profile = self.profile()
        window, _composer, _button = self.elements()
        window._elements.append(FakeElement(control_type="Button", name="发送",
                                            rect=FakeRect(1120, 700, 1200, 780)))
        driver = uia3.Uia3Driver(min_elements=1)
        result = self.capture(driver, profile, window, "uia-button")
        self.assertEqual(result["status"], "RECIPE_NOT_CREATED")
        self.assertEqual(result["reason"], "BUTTON_AMBIGUOUS")

    def test_capture_without_strict_proof_regions_is_refused(self):
        profile = _profile(transport="uia", workspace_id="ws-tests",
                           require_strict_session_attestation=True)
        profile["session_proof"] = {}
        window, _composer, _button = self.elements()
        driver = uia3.Uia3Driver(min_elements=1)
        result = self.capture(driver, profile, window, "uia-button")
        self.assertEqual(result["status"], "RECIPE_NOT_CREATED")

    def test_recipe_without_an_attested_surface_holds_before_locating_a_window(self):
        driver = uia3.Uia3Driver(min_elements=1)
        with patch.object(driver, "find_window") as locate:
            result = driver.deliver(_profile(), "body EVT-ABCDEFG", "EVT-ABCDEFG",
                                    send_recipe={"schema": "placeholder"})
        self.assertEqual(result["status"], "send-recipe-hold")
        self.assertEqual(result["reason"], "RECIPE_REQUIRES_ATTESTED_SURFACE")
        locate.assert_not_called()


class FallbackDriver:
    """Minimal stand-in for the OCR adapter."""

    def __init__(self):
        self.calls = []

    def observe(self, profile):
        self.calls.append("observe")
        return {"status": "window-observed", "activity_state": "ready", "client": "powershell"}

    def capture(self, profile):
        self.calls.append("capture")
        return "ocr transcript"

    def select_session(self, profile):
        self.calls.append("select_session")
        return {"status": "session-selection-attempted"}

    def launch(self, profile):
        self.calls.append("launch")

    def deliver(self, profile, message, event_id, *, urgent=False, composer_ratios=None):
        self.calls.append("deliver")
        return {"status": "message-visible", "task_delivered": True, "client": "powershell"}


class AutoDriverTests(unittest.TestCase):
    def test_no_tree_means_the_ocr_adapter_does_everything(self):
        # WorkBuddy exposes eight panes and a title bar through both UIA
        # clients, so this is the live shape for that client, not a hypothetical.
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        with patch.object(driver.uia3, "has_tree", return_value=False):
            profile = _profile(prefer_uia3=True)
            self.assertEqual(driver.capture(profile), "ocr transcript")
            self.assertEqual(driver.deliver(profile, "m", "EVT-1")["client"], "powershell")
        self.assertEqual(fallback.calls, ["capture", "deliver"])

    def test_rich_tree_uses_the_full_tree_client(self):
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        composer = FakeElement(control_type="Edit", name="composer",
                               rect=FakeRect(0, 800, 1200, 880))
        window = FakeWindow([composer])
        with patch.object(driver.uia3, "has_tree", return_value=True), \
                patch.object(driver.uia3, "find_window", return_value=(window, {})), \
                patch.object(driver.uia3, "capture", return_value="tree transcript"):
            self.assertEqual(driver.capture(_profile(prefer_uia3=True)), "tree transcript")
        self.assertNotIn("capture", fallback.calls)

    def test_uia3_is_opt_in_per_profile(self):
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        with patch.object(driver.uia3, "has_tree", return_value=True) as has_tree:
            driver.capture(_profile())
        has_tree.assert_not_called()
        self.assertEqual(fallback.calls, ["capture"])

    def test_urgent_interject_stays_on_the_adapter_that_can_name_the_control(self):
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        with patch.object(driver.uia3, "has_tree", return_value=True):
            result = driver.deliver(_profile(prefer_uia3=True), "m", "EVT-1", urgent=True)
        self.assertEqual(result["client"], "powershell")

    def test_strict_uia_failure_never_falls_back_to_ocr_typing(self):
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        expected = {
            "kind": "desktop-uia3", "pid": 4321, "title": "Client",
            "actual_exe": "C:/nonexistent/Client.exe", "path_match_mode": "exact",
            "path_policy_digest": "", "target_id": "hwnd:77|runtime:42.77",
        }
        with patch.object(driver.uia3, "has_tree", return_value=True), \
                patch.object(driver.uia3, "deliver",
                             return_value={"status": "NO_INPUT_CONTROL", "task_delivered": False}):
            result = driver.deliver(_profile(prefer_uia3=True), "m", "EVT-1",
                                    expected_surface=expected)
        self.assertEqual(result["status"], "attestation-surface-changed")
        self.assertEqual(result["reason"], "ATTESTATION_UIA3_DELIVERY_UNAVAILABLE")
        self.assertNotIn("deliver", fallback.calls)

    def test_recipe_without_a_tree_holds_instead_of_ocr_fallback(self):
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        recipe = {"schema": "aep-send-action-recipe-v1", "mechanism": "uia-button",
                  "recipe_sha256": "sha256:" + "2" * 64, "send_once": True}
        with patch.object(driver.uia3, "has_tree", return_value=False):
            result = driver.deliver(_profile(prefer_uia3=True), "m", "EVT-1",
                                    expected_surface={"kind": "desktop-uia3"},
                                    send_recipe=recipe)
        self.assertEqual(result["status"], "send-recipe-hold")
        self.assertEqual(result["reason"], "SEND_RECIPE_REQUIRES_UIA3_TREE")
        self.assertEqual(fallback.calls, [])

    def test_recipe_never_authorizes_an_urgent_interject(self):
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        result = driver.deliver(_profile(prefer_uia3=True), "m", "EVT-1", urgent=True,
                                send_recipe={"schema": "aep-send-action-recipe-v1"})
        self.assertEqual(result["status"], "send-recipe-hold")
        self.assertEqual(result["reason"], "SEND_RECIPE_URGENT_UNSUPPORTED")
        self.assertEqual(fallback.calls, [])

    def test_busy_detection_is_overlaid_from_pixels(self):
        # The busy indicator is an animation with no accessible name; if the
        # tree decided readiness on its own, a dispatch would type over a live
        # generation run.
        fallback = FallbackDriver()
        driver = uia3.AutoDriver(fallback=fallback)
        with patch.object(driver.uia3, "has_tree", return_value=True), \
                patch.object(driver.uia3, "observe",
                             return_value={"status": "window-observed", "activity_state": "unknown",
                                           "activity_evidence": {"source": "uia3-names"}}):
            report = driver.observe(_profile(prefer_uia3=True, activity_ocr=True))
        self.assertEqual(report["activity_state"], "ready")
        self.assertEqual(fallback.calls, ["observe"])


if __name__ == "__main__":
    unittest.main()
