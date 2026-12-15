import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_evolution_protocol.coordination import ui_fallback as ui
from agent_evolution_protocol.coordination import session_fingerprint
from agent_evolution_protocol.coordination import session_lease
from agent_evolution_protocol.coordination import vision_grounding
from agent_evolution_protocol.coordination import wake_daemon


PROFILE = {"agent": "fake_agent", "process": "FakeAgent", "title": "Fake Agent",
           "exe": str((Path.cwd() / "FakeAgent.exe").resolve()), "session_marker": "Original task chat",
           "model_marker": "Model X", "transport": "uia", "reply_timeout_seconds": 5,
           "send_mode": "enter", "allow_busy_interject": False,
           "interject_hints": ["Interject"]}


class FakeDriver:
    def __init__(self, *, model=True, session=True, input_found=True, no_window=False,
                 send_status="submitted-unconfirmed", activity_state="ready",
                 interject_ready=False, interruption=False, drivable=None,
                 blocked_by=None, answers=True, delivered=None,
                 input_candidate_count=None, input_ambiguous=False,
                 window_size=None, input_region=None,
                 interject_evidence=None, interject_action=None,
                 attestation=None):
        self.model = model
        self.session = session
        self.input_found = input_found
        self.no_window = no_window
        self.send_status = send_status
        self.activity_state = activity_state
        self.interject_ready = interject_ready
        self.interject_evidence = interject_evidence
        self.interject_action = interject_action
        self.interruption = interruption
        self.drivable = drivable
        self.blocked_by = blocked_by
        self.answers = answers
        self.delivered = delivered
        self.input_candidate_count = input_candidate_count
        self.input_ambiguous = input_ambiguous
        self.window_size = window_size
        self.input_region = input_region
        self.sent = 0
        self.launched = 0
        self.selected = 0
        self.captured = 0
        self.expected_ack = ""
        self.ratios = []
        self.expected_surfaces = []
        self.attestation = attestation
        self.call_trace = []

    def observe(self, profile):
        self.call_trace.append("observe")
        if self.no_window:
            return {"status": "NO_WINDOW"}
        report = {"status": "window-observed", "pid": 1234, "input_found": self.input_found,
                  "input_ambiguous": self.input_ambiguous,
                  "activity_state": self.activity_state,
                  "interject_evidence": self.interject_evidence or {
                      "ready": self.interject_ready, "interrupt_only": False}}
        if self.input_candidate_count is not None:
            report["input_candidate_count"] = self.input_candidate_count
        if self.window_size is not None:
            report["window_size"] = self.window_size
        if self.input_region is not None:
            report["input_region"] = self.input_region
        if self.drivable is not None:
            report["drivable"] = self.drivable
            report["target_elevation"] = "unknown" if not self.drivable else "standard"
            report["executor_elevation"] = "standard"
            if self.blocked_by:
                report["blocked_by"] = self.blocked_by
        return report

    def capture(self, profile):
        self.call_trace.append("capture")
        self.captured += 1
        text = ("Original task chat " if self.session else "Other chat ")
        text += "Model X" if self.model else "Different model"
        if self.expected_ack:
            text += "\n" + self.expected_ack + "\nI found a new approach."
        return text

    def select_session(self, profile):
        self.call_trace.append("select")
        self.selected += 1
        self.session = True
        return {"status": "session-selection-attempted"}

    def attest_original_session(self, profile):
        if self.attestation is not None:
            return self.attestation(profile) if callable(self.attestation) else self.attestation
        return {"valid": False, "reason": "ATTESTATION_UNSUPPORTED_BY_DRIVER"}

    def launch(self, profile):
        self.launched += 1
        self.no_window = False

    def deliver(self, profile, message, event_id, *, urgent=False, composer_ratios=None,
                expected_surface=None):
        self.sent += 1
        self.ratios.append(composer_ratios)
        self.expected_surfaces.append(expected_surface)
        if not self.answers:
            return {"status": self.send_status,
                    "task_delivered": self.delivered is True,
                    "interruption": self.interruption,
                    "interject_action": self.interject_action or ("Interject" if urgent else "")}
        import re
        match = re.search(r"校验串 ([0-9A-F]+) 的倒序", message)
        assert match
        self.expected_ack = "AEP-ACK:" + match.group(1)[::-1]
        assert self.expected_ack not in message
        return {"status": self.send_status,
                "interruption": self.interruption,
                "interject_action": self.interject_action or ("Interject" if urgent else "")}


class RecipeDriver(FakeDriver):
    """A test double that explicitly declares recipe support."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.recipes = []

    def deliver(self, profile, message, event_id, *, urgent=False, composer_ratios=None,
                expected_surface=None, send_recipe=None):
        self.recipes.append(send_recipe)
        return super().deliver(profile, message, event_id, urgent=urgent,
                               composer_ratios=composer_ratios,
                               expected_surface=expected_surface)


class RecipeEvidenceDriver(RecipeDriver):
    """Recipe-aware double that also reports one executed send action."""

    def __init__(self, *, recipe, **kwargs):
        super().__init__(**kwargs)
        self.recipe = recipe

    def deliver(self, profile, message, event_id, *, urgent=False, composer_ratios=None,
                expected_surface=None, send_recipe=None):
        result = super().deliver(profile, message, event_id, urgent=urgent,
                                 composer_ratios=composer_ratios,
                                 expected_surface=expected_surface,
                                 send_recipe=send_recipe)
        result["send_action_evidence"] = {
            "mechanism": self.recipe["mechanism"],
            "recipe_sha256": self.recipe["recipe_sha256"],
            "executed": True,
            "action_count": 1,
            "pre_surface_sha256": "sha256:" + "a" * 64,
            "post_surface_sha256": "sha256:" + "b" * 64,
        }
        return result


class UiFallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.receipt = self.folder / "receipt.json"
        self.lock = self.folder / "desktop.lock"

    def tearDown(self):
        self.temp.cleanup()

    def run_relay(self, driver, **kwargs):
        return ui.run(PROFILE, "Analyze the error", event_id="EVT-12345",
                      receipt_path=self.receipt, lock_path=self.lock,
                      driver=driver, poll_seconds=0.1, **kwargs)

    @staticmethod
    def strict_profile():
        return {
            **PROFILE,
            "require_strict_session_attestation": True,
            "session_proof": {
                "session_region": {"left": 0.25, "top": 0.0, "right": 0.95, "bottom": 0.25},
                "model_region": {"left": 0.70, "top": 0.0, "right": 1.0, "bottom": 0.25},
                "selector_region": {"left": 0.0, "top": 0.0, "right": 0.25, "bottom": 1.0},
                "composer_region": {"left": 0.25, "top": 0.75, "right": 1.0, "bottom": 1.0},
            },
        }

    def record_strict_fingerprint(self, profile):
        observed = session_fingerprint.observe(
            agent=profile["agent"],
            window={"pid": 1234, "title": "Fake Agent", "exe": profile["exe"]},
            profile=profile,
        )
        session_fingerprint.record(self.folder, profile["agent"], observed)

    @staticmethod
    def strict_attestation(profile):
        return {
            "valid": True,
            "surface": {
                "kind": "desktop-uia3", "pid": 1234, "title": "Fake Agent",
                "actual_exe": profile["exe"], "path_match_mode": "exact",
                "path_policy_digest": "", "target_id": "hwnd:77|runtime:42.77",
            },
            "capture": {"session_matches": [{"name": profile["session_marker"]}],
                        "model_matches": [{"name": profile["model_marker"]}]},
            "evidence": {
                "transcript_source": "uia3-bounded-tree",
                "marker_scope": "active-transcript",
                "session_marker_seen": True, "model_marker_seen": True,
                "session_switch": {"attempted": False, "unique": True,
                                   "result": "already-active"},
                "focus_changed": False, "input_attempted": False,
                "input_submitted": False,
            },
        }

    def test_wrong_model_never_sends(self):
        driver = FakeDriver(model=False)
        result = self.run_relay(driver)
        self.assertEqual(result["state"], "MODEL_NOT_VERIFIED")
        self.assertEqual(driver.sent, 0)

    #: A client that renders no model label at all.  Qoder 0.6.9's Qbot panel is
    #: exactly this: the window shows a conversation and a composer, and nothing
    #: anywhere names the model.
    NO_MODEL_PROFILE = {**PROFILE, "model_marker": "", "model_evidence_markers": []}

    def test_a_client_without_a_model_label_still_fails_closed_by_default(self):
        # The waiver has to be declared.  Inferring it from an empty marker would
        # turn "this profile forgot its model" into a silent pass.
        driver = FakeDriver()
        result = ui.run(self.NO_MODEL_PROFILE, "Analyze the error", event_id="EVT-NOMODEL",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "MODEL_NOT_VERIFIED")
        self.assertEqual(driver.sent, 0)

    def test_an_explicit_waiver_delivers_and_records_itself_on_the_receipt(self):
        profile = {**self.NO_MODEL_PROFILE,
                   "model_check": "not_applicable",
                   "model_check_reason": "Qbot panel renders no model label (measured 2026-12-14)"}
        driver = FakeDriver()
        result = ui.run(profile, "Analyze the error", event_id="EVT-WAIVED",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertNotEqual(result["state"], "MODEL_NOT_VERIFIED")
        self.assertEqual(driver.sent, 1)
        # "not checked" must never be readable as "checked and passed".
        self.assertEqual(result["model_check"], "not_applicable")
        self.assertIn("no model label", result["model_check_reason"])
        self.assertEqual(result["model_marker"], "")
        on_disk = json.loads(self.receipt.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["model_check"], "not_applicable")
        self.assertNotIn("model_marker_present", on_disk)

    def test_the_waiver_is_not_honoured_by_strict_attestation(self):
        # A bounded proof is a stronger claim than a marker scan, so a profile
        # that asks for one cannot waive its way past it.
        profile = {**self.strict_profile(), "model_check": "not_applicable",
                   "model_marker": "", "model_evidence_markers": []}
        driver = FakeDriver(attestation={"valid": False, "reason": "ATTESTATION_INVALID"})
        result = ui.run(profile, "Analyze the error", event_id="EVT-WAIVED-STRICT",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "SESSION_ATTESTATION_REQUIRED")
        self.assertEqual(driver.sent, 0)

    def test_strict_attestation_refusal_happens_before_any_send(self):
        profile = self.strict_profile()
        driver = FakeDriver(attestation={"valid": False,
                                         "reason": "ATTESTATION_ACTIVE_SESSION_NOT_VISIBLE"})
        result = ui.run(profile, "Analyze the error", event_id="EVT-STRICT-BLOCK",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "SESSION_ATTESTATION_REQUIRED")
        self.assertEqual(result["reason"], "ATTESTATION_ACTIVE_SESSION_NOT_VISIBLE")
        self.assertEqual(driver.sent, 0)

    def test_strict_uia3_route_requires_a_persisted_calibration_before_attestation(self):
        profile = {**self.strict_profile(), "prefer_uia3": True}
        driver = FakeDriver(attestation=self.strict_attestation(profile))
        result = ui.run(profile, "Analyze the error", event_id="EVT-STRICT-NOCAL",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "SESSION_ATTESTATION_REQUIRED")
        self.assertEqual(result["reason"], "CALIBRATION_REFERENCE_MISSING")
        self.assertEqual(driver.sent, 0)

    def test_strict_attestation_binds_the_existing_send_without_claiming_delivery(self):
        profile = self.strict_profile()
        self.record_strict_fingerprint(profile)
        driver = FakeDriver(attestation=self.strict_attestation)
        result = ui.run(profile, "Analyze the error", event_id="EVT-STRICT-OK",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        self.assertEqual(driver.sent, 1)
        self.assertEqual(driver.expected_surfaces[0]["target_id"], "hwnd:77|runtime:42.77")
        proof = result["session_attestation"]
        self.assertTrue(proof["valid"])
        self.assertFalse(proof["delivery_proven"])
        self.assertTrue(Path(proof["attestation_path"]).is_file())
        self.assertTrue(Path(proof["evidence_path"]).is_file())

    def test_a_calibrated_send_becomes_one_lease_bound_send_action_record(self):
        profile = self.strict_profile()
        self.record_strict_fingerprint(profile)
        recipe = {"schema": "aep-send-action-recipe-v1", "mechanism": "uia-button",
                  "recipe_sha256": "sha256:" + "2" * 64, "send_once": True}
        driver = RecipeEvidenceDriver(recipe=recipe, attestation=self.strict_attestation)
        result = ui.run(profile, "Analyze the error", event_id="EVT-STRICT-RECIPE",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, send_recipe=recipe)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        record = result["send_action"]
        self.assertEqual(record["schema"], "aep-send-action-execution-v1")
        self.assertTrue(record["executed"])
        self.assertTrue(record["input_submitted"])
        self.assertEqual(record["action_count"], 1)
        self.assertEqual(record["mechanism"], "uia-button")
        self.assertEqual(record["message_sha256"],
                         "sha256:" + sha256(b"Analyze the error").hexdigest())
        self.assertEqual(record["event_id"], "EVT-STRICT-RECIPE")
        self.assertEqual(record["recipe_sha256"], recipe["recipe_sha256"])
        self.assertEqual(record["pre_surface_sha256"], "sha256:" + "a" * 64)
        self.assertEqual(record["post_surface_sha256"], "sha256:" + "b" * 64)
        binding = session_lease.binding(
            workspace_id=str(self.folder.resolve()), provider="uia",
            target_agent=profile["agent"], session_id=profile["session_marker"])
        self.assertEqual(record["workspace_id"], binding["workspace_id"])
        self.assertEqual(record["lease_binding_sha256"],
                         "sha256:" + session_lease.digest(binding))

    def test_a_recipe_hold_never_becomes_a_send_action_or_delivery_claim(self):
        recipe = {"schema": "aep-send-action-recipe-v1", "mechanism": "uia-button",
                  "recipe_sha256": "sha256:" + "2" * 64, "send_once": True}
        driver = RecipeEvidenceDriver(recipe=recipe, send_status="send-recipe-hold")
        result = self.run_relay(driver, send_recipe=recipe)
        self.assertEqual(result["state"], "SEND_RECIPE_HOLD")
        self.assertEqual(result["reason"], "SEND_RECIPE_NOT_ATTESTED")
        self.assertFalse(result["task_delivered"])
        self.assertTrue(ui._preinput_receipt_retryable(result))
        self.assertEqual(result["send_report"]["status"], "send-recipe-hold")
        self.assertNotIn("send_action", result)

    def test_strict_attestation_bounds_the_composer_when_the_full_tree_is_ambiguous(self):
        profile = self.strict_profile()
        self.record_strict_fingerprint(profile)
        driver = FakeDriver(attestation=self.strict_attestation,
                            input_candidate_count=2, input_ambiguous=True,
                            window_size={"width": 1920, "height": 1080})
        result = ui.run(profile, "Analyze the error", event_id="EVT-STRICT-AMBIG",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        self.assertEqual(result["route_gate"], "strict-bounded-region")
        self.assertEqual(driver.sent, 1)
        self.assertEqual(driver.ratios, [None])

    def test_strict_direct_relay_requires_a_recorded_matching_fingerprint(self):
        profile = self.strict_profile()
        driver = FakeDriver(attestation=self.strict_attestation)
        result = ui.run(profile, "Analyze the error", event_id="EVT-STRICT-NOFINGERPRINT",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "SESSION_ATTESTATION_REQUIRED")
        self.assertEqual(result["reason"], "SESSION_FINGERPRINT_REQUIRED")
        self.assertEqual(driver.sent, 0)
        self.assertFalse((self.folder / "session_attestation_evidence").exists())

    def test_strict_profile_requires_calibrated_bounded_regions(self):
        profile_path = self.folder / "strict-missing-regions.json"
        profile_path.write_text(json.dumps({**PROFILE, "require_strict_session_attestation": True}),
                                encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "session_proof"):
            ui.load_profile(profile_path)

    def test_strict_profile_rejects_selector_overlap_with_the_composer(self):
        profile_path = self.folder / "strict-overlap.json"
        profile = self.strict_profile()
        profile["session_proof"]["selector_region"] = {
            "left": 0.0, "top": 0.70, "right": 0.35, "bottom": 1.0,
        }
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "selector_region"):
            ui.load_profile(profile_path)

    def test_unverified_session_names_the_marker_it_looked_for(self):
        # "session not verified" and "the profile marker is a typo" look
        # identical from outside unless the receipt says which string was
        # required.  Measured live: a profile said 赛事守冠执行 while the window
        # showed 赛事夺冠执行, and every scheduled delivery deferred forever.
        profile = {**PROFILE, "session_marker": "Original task chatX"}
        driver = FakeDriver(session=False)
        result = ui.run(profile, "Analyze the error", event_id="EVT-MARKER-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "SESSION_NOT_VERIFIED")
        self.assertEqual(result["session_marker"], "Original task chatX")
        self.assertFalse(result["session_marker_present"])
        self.assertGreater(result["captured_chars"], 0)
        self.assertEqual(driver.sent, 0)

    def test_selects_original_session_then_confirms_distinct_reply(self):
        driver = FakeDriver(session=False)
        result = self.run_relay(driver)
        self.assertEqual(driver.selected, 1)
        self.assertEqual(driver.sent, 1)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        self.assertTrue(result["agent_accepted"])
        self.assertIn("I found a new approach", result["reply_excerpt"])

    def test_selects_original_session_before_readiness_is_evaluated(self):
        # Readiness belongs to the target conversation, not whatever chat was
        # foreground when the task runner woke up.
        profile = {**PROFILE, "require_activity_ready": True}
        driver = FakeDriver(session=False, activity_state="ready")
        result = ui.run(profile, "Analyze the error", event_id="EVT-SELECT-READY",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        self.assertLess(driver.call_trace.index("select"), len(driver.call_trace) - 1)
        self.assertEqual(driver.call_trace[driver.call_trace.index("select") + 2], "observe")

    def test_uncertain_send_is_never_automatically_retried(self):
        driver = FakeDriver(send_status="input-not-confirmed")
        first = self.run_relay(driver)
        second = self.run_relay(driver)
        self.assertEqual(first["state"], "SEND_UNCERTAIN")
        self.assertEqual(second, first)
        self.assertEqual(driver.sent, 1)

    def test_existing_window_required_unless_launch_is_explicit(self):
        driver = FakeDriver(no_window=True)
        result = self.run_relay(driver)
        self.assertEqual(result["state"], "NO_WINDOW")
        self.assertEqual(driver.launched, 0)
        self.receipt.unlink()
        result = self.run_relay(driver, allow_launch=True)
        self.assertEqual(driver.launched, 1)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")

    def test_opaque_client_requires_exact_ocr_hint(self):
        profile_path = self.folder / "profile.json"
        profile_path.write_text(json.dumps({**PROFILE, "transport": "ocr"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            ui.load_profile(profile_path)

    def test_profile_enables_generic_wake_adapter(self):
        root = self.folder / "repo"
        fake_module_root = root / "src" / "agent_evolution_protocol" / "coordination"
        profile = root / "coordination" / "ui_profiles" / "fake_agent.json"
        profile.parent.mkdir(parents=True)
        profile.write_text(json.dumps(PROFILE), encoding="utf-8")
        with patch.object(wake_daemon, "ROOT", fake_module_root):
            selected = wake_daemon.adapter_for("fake_agent")
        self.assertEqual(selected.name, "ui_fallback.ps1")

    def test_ocr_profile_loads_only_with_exact_hint(self):
        profile_path = self.folder / "ocr.json"
        profile_path.write_text(json.dumps({**PROFILE, "transport": "ocr",
                                            "composer_hint": "Ask anything"}), encoding="utf-8")
        self.assertEqual(ui.load_profile(profile_path)["composer_hint"], "Ask anything")

    def test_profile_accepts_explicit_version_roots_and_forwards_them(self):
        profile_path = self.folder / "version-roots.json"
        roots = [str((self.folder / "versions").resolve())]
        profile_path.write_text(json.dumps({**PROFILE, "allowed_exe_roots": roots}),
                                encoding="utf-8")
        profile = ui.load_profile(profile_path)
        self.assertEqual(profile["allowed_exe_roots"], roots)
        args = ui.profile_args(profile)
        self.assertEqual(args[args.index("-AllowedExeRoots") + 1], roots[0])

    def test_profile_accepts_windows_version_roots_under_non_windows_ci(self):
        profile_path = self.folder / "windows-version-roots.json"
        roots = [r"D:\Programs\Qoder\.qoder-versions"]
        profile_path.write_text(json.dumps({**PROFILE,
                                            "exe": r"D:\Programs\Qoder\.qoder-versions\0.5.3\Qoder.exe",
                                            "allowed_exe_roots": roots}), encoding="utf-8")
        self.assertEqual(ui.load_profile(profile_path)["allowed_exe_roots"], roots)

    def test_profile_rejects_a_relative_duplicate_or_filesystem_root(self):
        profile_path = self.folder / "bad-version-roots.json"
        profile_path.write_text(json.dumps({**PROFILE, "allowed_exe_roots": ["versions"]}),
                                encoding="utf-8")
        with self.assertRaises(ValueError):
            ui.load_profile(profile_path)
        absolute = str((self.folder / "versions").resolve())
        profile_path.write_text(json.dumps({**PROFILE, "allowed_exe_roots": [absolute, absolute]}),
                                encoding="utf-8")
        with self.assertRaises(ValueError):
            ui.load_profile(profile_path)
        for root in ("D:\\", "\\\\server\\share\\"):
            with self.subTest(root=root):
                profile_path.write_text(json.dumps({**PROFILE, "allowed_exe_roots": [root]}),
                                        encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "filesystem root"):
                    ui.load_profile(profile_path)

    def test_version_roots_reach_capture_focus_and_native_session_select(self):
        profile = {**PROFILE, "allowed_exe_roots": [r"D:\Programs\Qoder\.qoder-versions"]}
        driver = object.__new__(ui.PowerShellUiaDriver)
        calls = []

        def fake_run(script, args, **_kwargs):
            calls.append((script, args))
            if script == ui.UIA and "-OutFile" in args:
                Path(args[args.index("-OutFile") + 1]).write_text("transcript", encoding="utf-8")
            return {"status": "ok"}

        driver._run = fake_run
        self.assertEqual(driver.capture(profile), "transcript")
        driver.select_session(profile)
        self.assertEqual(len(calls), 3)
        for _script, args in calls:
            self.assertIn("-AllowedExeRoots", args)
            self.assertEqual(args[args.index("-AllowedExeRoots") + 1],
                             r"D:\Programs\Qoder\.qoder-versions")
        selector_args = calls[-1][1]
        self.assertNotIn("-SendMode", selector_args)

    def test_native_delivery_declares_send_mode_once(self):
        driver = object.__new__(ui.PowerShellUiaDriver)
        calls = []

        def fake_run(script, args, **_kwargs):
            calls.append((script, args))
            return {"status": "submitted-unconfirmed", "task_delivered": False}

        driver._run = fake_run
        driver.deliver(PROFILE, "message", "EVT-SEND-MODE")
        args = calls[-1][1]
        self.assertEqual(args.count("-SendMode"), 1)
        self.assertEqual(args[args.index("-SendMode") + 1], "enter")

    def test_busy_agent_is_deferred_before_any_input(self):
        profile = {**PROFILE, "require_activity_ready": True}
        driver = FakeDriver(activity_state="busy")
        result = ui.run(profile, "Analyze the error", event_id="EVT-BUSY-1",
                         receipt_path=self.receipt, lock_path=self.lock,
                         driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "AGENT_BUSY")
        self.assertEqual(driver.sent, 0)

    def test_activity_uncertainty_is_deferred_for_strict_profile(self):
        profile = {**PROFILE, "require_activity_ready": True}
        driver = FakeDriver(activity_state="unknown")
        result = ui.run(profile, "Analyze the error", event_id="EVT-ACTIVITY-1",
                         receipt_path=self.receipt, lock_path=self.lock,
                         driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "ACTIVITY_UNCONFIRMED")
        self.assertEqual(driver.sent, 0)

    def test_preinput_activity_receipt_can_retry_after_ready(self):
        profile = {**PROFILE, "require_activity_ready": True}
        driver = FakeDriver(activity_state="unknown")
        first = ui.run(profile, "Analyze the error", event_id="EVT-ACTIVITY-RETRY-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(first["state"], "ACTIVITY_UNCONFIRMED")
        driver.activity_state = "ready"
        second = ui.run(profile, "Analyze the error", event_id="EVT-ACTIVITY-RETRY-1",
                         receipt_path=self.receipt, lock_path=self.lock,
                         driver=driver, poll_seconds=0.1)
        self.assertEqual(second["state"], "AGENT_REPLY_VERIFIED")
        self.assertEqual(driver.sent, 1)

    def test_enter_is_the_profile_default(self):
        self.assertEqual(PROFILE["send_mode"], "enter")

    def test_a_visible_message_counts_as_delivered_even_without_a_reply(self):
        # Measured on the scheduler engine: send_status message-visible, then
        # the reply never came, and the receipt still said task_delivered false.
        # Delivered and accepted are separate claims and must not collapse.
        profile = {**PROFILE, "reply_timeout_seconds": 0.2}
        driver = FakeDriver(send_status="message-visible", answers=False, delivered=True)
        result = ui.run(profile, "Analyze the error", event_id="EVT-NOREPLY-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "NO_REPLY_WITHIN_TIMEOUT")
        self.assertTrue(result["task_delivered"])
        self.assertFalse(result["agent_accepted"])

    def test_an_unconfirmed_send_is_not_promoted_to_delivered(self):
        profile = {**PROFILE, "reply_timeout_seconds": 0.2}
        driver = FakeDriver(send_status="submitted-unconfirmed", answers=False, delivered=False)
        result = ui.run(profile, "Analyze the error", event_id="EVT-UNCONF-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "NO_REPLY_WITHIN_TIMEOUT")
        self.assertFalse(result["task_delivered"])
        self.assertFalse(result["agent_accepted"])

    def test_undrivable_window_is_refused_before_any_ui_work(self):
        # An unelevated executor pointed at an elevated client used to spend the
        # full 75-second attempt and then record "possible send".  UIPI is not a
        # race: nothing can have been typed, so refuse before capturing.
        driver = FakeDriver(drivable=False, blocked_by="TARGET_NEEDS_ELEVATION")
        result = ui.run(PROFILE, "Analyze the error", event_id="EVT-ELEV-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(result["state"], "EXECUTOR_TOO_LOW")
        self.assertEqual(result["blocked_by"], "TARGET_NEEDS_ELEVATION")
        self.assertEqual((result["target_elevation"], result["executor_elevation"]),
                         ("unknown", "standard"))
        self.assertEqual(result["pid"], 1234)  # say which window was refused
        self.assertEqual((driver.captured, driver.sent), (0, 0))

    def test_a_drivability_refusal_is_retryable_after_the_executor_is_elevated(self):
        driver = FakeDriver(drivable=False, blocked_by="TARGET_NEEDS_ELEVATION")
        first = ui.run(PROFILE, "Analyze the error", event_id="EVT-ELEV-RETRY-1",
                       receipt_path=self.receipt, lock_path=self.lock,
                       driver=driver, poll_seconds=0.1)
        self.assertEqual(first["state"], "EXECUTOR_TOO_LOW")
        # Same event id: nothing was typed, so a retry cannot duplicate a message.
        driver.drivable = True
        second = ui.run(PROFILE, "Analyze the error", event_id="EVT-ELEV-RETRY-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1)
        self.assertEqual(second["state"], "AGENT_REPLY_VERIFIED")
        self.assertEqual(driver.sent, 1)

    def test_a_missing_verdict_is_not_a_refusal(self):
        # The check is Windows-only and needs a pid.  Absent evidence must never
        # become a new way to block delivery.
        self.assertEqual(ui.drivability_block({}), {})
        self.assertEqual(ui.drivability_block({"drivable": True}), {})
        self.assertEqual(ui.drivability_block({"status": "NO_WINDOW"}), {})
        self.assertEqual(ui.drivability_block(None), {})

    def test_the_refusal_carries_the_verdict_without_inventing_one(self):
        blocked = ui.drivability_block({"drivable": False,
                                        "target_elevation": "elevated",
                                        "executor_elevation": "standard",
                                        "blocked_by": "TARGET_NEEDS_ELEVATION"})
        self.assertEqual(blocked, {"drivable": False, "target_elevation": "elevated",
                                   "executor_elevation": "standard",
                                   "blocked_by": "TARGET_NEEDS_ELEVATION"})
        self.assertNotIn("blocked_by", ui.drivability_block(
            {"drivable": False, "target_elevation": "unknown", "executor_elevation": "standard"}))

    def test_busy_urgent_interject_requires_explicit_non_interrupting_action(self):
        profile = {**PROFILE, "allow_busy_interject": True}
        driver = FakeDriver(activity_state="busy", interject_ready=True)
        result = ui.run(profile, "Urgent note", event_id="EVT-URGENT-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, urgent=True)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        self.assertEqual(driver.sent, 1)

    def test_busy_urgent_with_stop_only_never_types(self):
        profile = {**PROFILE, "allow_busy_interject": True}
        driver = FakeDriver(activity_state="busy", interject_ready=False)
        result = ui.run(profile, "Urgent note", event_id="EVT-URGENT-STOP-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, urgent=True)
        self.assertEqual(result["state"], "URGENT_INTERJECT_UNAVAILABLE")
        self.assertEqual(driver.sent, 0)

    def test_urgent_receipt_rejects_interruption(self):
        profile = {**PROFILE, "allow_busy_interject": True}
        driver = FakeDriver(activity_state="busy", interject_ready=True, interruption=True)
        result = ui.run(profile, "Urgent note", event_id="EVT-URGENT-INT-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, urgent=True)
        self.assertEqual(result["state"], "URGENT_INTERJECT_UNCERTAIN")

    def test_a_late_control_is_allowed_when_the_profile_claims_it(self):
        # Qoder CN 0.5.3 shows 插话 only after a message is queued, so an
        # at-rest observation can never say "ready".  A profile that claims
        # that behaviour may proceed, and the adapter promotes after the send.
        profile = {**PROFILE, "allow_busy_interject": True, "interject_after_send": True}
        driver = FakeDriver(activity_state="busy", interject_evidence={
            "ready": False, "appears_after_send": True, "interrupt_only": False})
        result = ui.run(profile, "Urgent note", event_id="EVT-URGENT-LATE-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, urgent=True)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        self.assertEqual(driver.sent, 1)

    def test_a_late_control_needs_both_halves(self):
        # The adapter's observation alone is not a claim about the client: a
        # profile that merely guesses a hint must not get through.
        profile = {**PROFILE, "allow_busy_interject": True}
        driver = FakeDriver(activity_state="busy", interject_evidence={
            "ready": False, "appears_after_send": True, "interrupt_only": False})
        result = ui.run(profile, "Urgent note", event_id="EVT-URGENT-LATE-2",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, urgent=True)
        self.assertEqual(result["state"], "URGENT_INTERJECT_UNAVAILABLE")
        self.assertEqual(driver.sent, 0)

    def test_a_stop_only_client_refuses_even_when_the_profile_claims_a_late_control(self):
        # "interrupt_only" is the hard refusal: killing the run is never what an
        # urgent note means, so no profile claim can override it.
        profile = {**PROFILE, "allow_busy_interject": True, "interject_after_send": True}
        driver = FakeDriver(activity_state="busy", interject_evidence={
            "ready": False, "appears_after_send": True, "interrupt_only": True})
        result = ui.run(profile, "Urgent note", event_id="EVT-URGENT-STOP-2",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, urgent=True)
        self.assertEqual(result["state"], "URGENT_INTERJECT_UNAVAILABLE")
        self.assertEqual(driver.sent, 0)

    def test_a_failed_promotion_is_not_a_delivered_urgent_note(self):
        # The message is queued and the live turn has not been told about it.
        # Reading that as success is what invites a duplicate send later.
        profile = {**PROFILE, "allow_busy_interject": True, "interject_after_send": True}
        driver = FakeDriver(activity_state="busy", interject_evidence={
            "ready": False, "appears_after_send": True, "interrupt_only": False},
            interject_action="interject-control-not-found")
        result = ui.run(profile, "Urgent note", event_id="EVT-URGENT-FAIL-1",
                        receipt_path=self.receipt, lock_path=self.lock,
                        driver=driver, poll_seconds=0.1, urgent=True)
        self.assertEqual(result["state"], "URGENT_INTERJECT_UNCERTAIN")

    def test_powershell_driver_passes_enter_and_urgent_flags(self):
        driver = ui.PowerShellUiaDriver.__new__(ui.PowerShellUiaDriver)
        driver.pwsh = "pwsh.exe"
        captured = {}

        def fake_run(script, args, **kwargs):
            captured["args"] = args
            return {"status": "message-visible", "interject_action": "Interject",
                    "interruption": False}

        driver._run = fake_run
        profile = {**PROFILE, "send_mode": "enter", "transport": "uia",
                   "interject_hints": ["Interject"]}
        result = driver.deliver(profile, "EVT-PS-1", "EVT-PS-1", urgent=True)
        self.assertEqual(result["status"], "message-visible")
        self.assertIn("-SendMode", captured["args"])
        self.assertIn("enter", captured["args"])
        self.assertIn("-UrgentInterject", captured["args"])


class RouteWiringTests(unittest.TestCase):
    """The router is consulted on every attempt, including the ones UIA settles.

    A receipt that only records the interesting cases cannot answer "did we ask
    a model here?" afterwards, so the route is written even when the answer is
    the boring one.
    """

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.receipt = self.folder / "receipt.json"
        self.lock = self.folder / "desktop.lock"
        self.composer = vision_grounding.Region(x=700, y=960, width=500, height=60)

    def tearDown(self):
        self.temp.cleanup()

    def run_relay(self, driver, profile=None, **kwargs):
        return ui.run(profile or PROFILE, "Analyze the error", event_id="EVT-ROUTE-1",
                      receipt_path=self.receipt, lock_path=self.lock,
                      driver=driver, poll_seconds=0.1, **kwargs)

    def _grounder(self, confidence=0.9):
        return vision_grounding.StaticGrounder({"composer": vision_grounding.Proposal(
            target="composer", region=self.composer, confidence=confidence, source="static")})

    def test_a_settled_uia_hit_is_recorded_and_no_model_is_asked(self):
        grounder = self._grounder()
        driver = FakeDriver(window_size={"width": 1920, "height": 1080},
                            input_region={"x": 700, "y": 960, "width": 500, "height": 60})
        result = self.run_relay(driver, grounder=grounder)
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")
        self.assertEqual(result["route"]["locate_source"], "uia")
        self.assertFalse(result["route"]["needs_verification"])
        self.assertEqual(grounder.calls, 0)
        self.assertEqual(driver.ratios, [None])

    def test_an_ambiguous_hit_keeps_the_old_state_and_names_the_reason(self):
        driver = FakeDriver(input_candidate_count=3, input_ambiguous=True,
                            window_size={"width": 1920, "height": 1080})
        result = self.run_relay(driver)
        self.assertEqual(result["state"], "WINDOW_OR_INPUT_AMBIGUOUS")
        self.assertEqual(result["route_reason"], "NO_TARGET")
        self.assertIsNone(result["located_by"])
        self.assertEqual(driver.sent, 0)

    def test_a_located_region_is_recorded_but_not_typed_into_over_uia(self):
        # ValuePattern needs a control UIA identified; the only alternative the
        # adapter offers is a blind paste, so the box is recorded and the
        # attempt defers.
        driver = FakeDriver(input_candidate_count=3, input_ambiguous=True,
                            window_size={"width": 1920, "height": 1080})
        result = self.run_relay(driver, grounder=self._grounder())
        self.assertEqual(result["state"], "WINDOW_OR_INPUT_AMBIGUOUS")
        self.assertEqual(result["located_by"], "vision")
        self.assertEqual(result["located_region"]["width"], 500)
        self.assertEqual(driver.sent, 0)

    def test_the_ocr_transport_hands_the_located_region_to_the_adapter(self):
        profile = {**PROFILE, "transport": "ocr"}
        driver = FakeDriver(input_candidate_count=3, input_ambiguous=True,
                            window_size={"width": 1920, "height": 1080})
        result = self.run_relay(driver, profile=profile, grounder=self._grounder())
        self.assertEqual(driver.sent, 1)
        self.assertEqual(result["located_by"], "vision")
        ratio_x, ratio_y = result["composer_ratios"]
        self.assertAlmostEqual(ratio_x, 950 / 1920, places=3)
        self.assertAlmostEqual(ratio_y, 990 / 1080, places=3)
        self.assertEqual(driver.ratios[0], (ratio_x, ratio_y))

    def test_a_low_confidence_proposal_falls_back_to_a_configured_region(self):
        profile = {**PROFILE, "transport": "ocr"}
        driver = FakeDriver(input_candidate_count=3, input_ambiguous=True,
                            window_size={"width": 1920, "height": 1080})
        reference = {"x": 700, "y": 960, "width": 500, "height": 60}
        result = self.run_relay(driver, profile=profile, grounder=self._grounder(0.1),
                                reference_region=reference)
        self.assertEqual(result["located_by"], "geometry")
        self.assertEqual(driver.sent, 1)

    def test_a_region_without_a_window_size_is_refused_not_approximated(self):
        # A ratio needs a denominator.  Guessing 1920x1080 would silently
        # misplace the click on any other window.
        profile = {**PROFILE, "transport": "ocr"}
        driver = FakeDriver(input_candidate_count=3, input_ambiguous=True)
        reference = {"x": 700, "y": 960, "width": 500, "height": 60}
        result = self.run_relay(driver, profile=profile, grounder=self._grounder(),
                                reference_region=reference)
        self.assertEqual(result["state"], "ROUTE_REGION_UNUSABLE")
        self.assertEqual(driver.sent, 0)
        reasons = [row.get("reason") for row in result["route"]["considered"]
                   if row["source"] == "vision"]
        self.assertEqual(reasons, ["NO_WINDOW_GEOMETRY"])

    def test_a_driver_that_cannot_take_a_region_defers_instead_of_dropping_it(self):
        class OldDriver(FakeDriver):
            def deliver(self, profile, message, event_id, *, urgent=False):
                self.sent += 1
                return {"status": "message-visible", "task_delivered": True}

        profile = {**PROFILE, "transport": "ocr"}
        driver = OldDriver(input_candidate_count=3, input_ambiguous=True,
                           window_size={"width": 1920, "height": 1080})
        result = self.run_relay(driver, profile=profile, grounder=self._grounder())
        self.assertEqual(result["state"], "ROUTE_UNSUPPORTED_BY_DRIVER")
        self.assertEqual(driver.sent, 0)
        # Nothing was typed, so a retry must not be blocked by the receipt.
        self.assertTrue(ui._preinput_receipt_retryable(result))

    def test_recipe_requires_a_driver_that_explicitly_declares_recipe_support(self):
        driver = FakeDriver()
        recipe = {"schema": "test-send-recipe", "send_once": True}
        result = self.run_relay(driver, send_recipe=recipe)
        self.assertEqual(result["state"], "SEND_RECIPE_UNSUPPORTED")
        self.assertEqual(driver.sent, 0)
        self.assertEqual(driver.call_trace, [])
        self.assertTrue(ui._preinput_receipt_retryable(result))

    def test_recipe_is_forwarded_only_to_an_explicitly_recipe_aware_driver(self):
        driver = RecipeDriver(send_status="submitted-unconfirmed")
        recipe = {"schema": "test-send-recipe", "send_once": True}
        result = self.run_relay(driver, send_recipe=recipe)
        self.assertEqual(driver.sent, 1)
        self.assertEqual(driver.recipes, [recipe])
        self.assertEqual(result["state"], "AGENT_REPLY_VERIFIED")

    def test_the_powershell_driver_forwards_the_ratios_and_the_authorisation(self):
        driver = ui.PowerShellUiaDriver.__new__(ui.PowerShellUiaDriver)
        driver.pwsh = "pwsh.exe"
        captured = {}

        def fake_run(script, args, **kwargs):
            captured["args"] = args
            return {"status": "submitted-unconfirmed", "task_delivered": False}

        driver._run = fake_run
        profile = {**PROFILE, "transport": "ocr"}
        driver.deliver(profile, "EVT-PS-2", "EVT-PS-2", composer_ratios=(0.49, 0.92))
        self.assertIn("-AllowComposerGeometryFallback", captured["args"])
        self.assertIn("-ComposerXRatio", captured["args"])
        self.assertIn("0.49", captured["args"])
        self.assertIn("0.92", captured["args"])

    def test_without_a_region_the_adapter_gets_no_geometry_authorisation(self):
        driver = ui.PowerShellUiaDriver.__new__(ui.PowerShellUiaDriver)
        driver.pwsh = "pwsh.exe"
        captured = {}

        def fake_run(script, args, **kwargs):
            captured["args"] = args
            return {"status": "message-visible", "task_delivered": True}

        driver._run = fake_run
        driver.deliver({**PROFILE, "transport": "ocr"}, "EVT-PS-3", "EVT-PS-3")
        self.assertNotIn("-AllowComposerGeometryFallback", captured["args"])


if __name__ == "__main__":
    unittest.main()
