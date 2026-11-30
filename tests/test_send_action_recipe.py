from __future__ import annotations

from hashlib import sha256
import json

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import send_action_recipe as recipe
from agent_evolution_protocol.coordination import session_attestation


SESSION_PROOF = {
    "session_region": {"left": 0.2, "top": 0.1, "right": 0.8, "bottom": 0.2},
    "selector_region": {"left": 0.0, "top": 0.1, "right": 0.15, "bottom": 0.9},
    "model_region": {"left": 0.7, "top": 0.8, "right": 0.99, "bottom": 0.99},
    "composer_region": {"left": 0.2, "top": 0.8, "right": 0.65, "bottom": 0.99},
}
SESSION_PROOF_DIGEST = "sha256:" + sha256(json.dumps(
    SESSION_PROOF, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
).encode("utf-8")).hexdigest()

PROFILE = {
    "agent": "qoder_cn",
    "workspace_id": "agent-evolution-protocol",
    "process": "QoderCN",
    "title": "Qoder CN",
    "exe": "D:\\Programs\\QoderCN\\QoderCN.exe",
    "session_marker": "请加入项目协作区",
    "model_marker": "Model",
    "transport": "uia",
    "reply_timeout_seconds": 5,
    "require_strict_session_attestation": True,
    "session_proof": SESSION_PROOF,
    "route_calibration": {
        "schema": "aep-client-route-calibration-v1",
        "id": "AEP-CAL-TEST-01",
        "digest": "sha256:" + "0" * 64,
        "session_proof_digest": SESSION_PROOF_DIGEST,
        "surface_digest": "sha256:" + "1" * 64,
        "calibrated_at": "2026-11-28T00:00:00+00:00",
    },
}
SURFACE = "sha256:" + "2" * 64
BUTTON = {
    "automation_id": "send-message",
    "control_type": "Button",
    "name": "发送",
    "class_name": "Button",
    "normalized_bounds": {"left": 0.90, "top": 0.88, "right": 0.96, "bottom": 0.97},
}


SURFACE_REF = {
    "kind": "desktop-uia3",
    "pid": 4321,
    "title": "Qoder CN",
    "actual_exe": "D:\\Programs\\QoderCN\\QoderCN.exe",
    "path_match_mode": "exact",
    "path_policy_digest": "",
    "target_id": "hwnd:77|runtime:42.77",
}


def _seal(value: dict) -> dict:
    output = dict(value)
    output["recipe_sha256"] = recipe._digest(output)
    return output


def _button_recipe() -> dict:
    binding = recipe.profile_binding(PROFILE)
    return _seal({
        "schema": recipe.SCHEMA,
        "agent": binding["agent"],
        "workspace_id": binding["workspace_id"],
        "session_marker": binding["session_marker"],
        "session_provider": binding["session_provider"],
        "profile_sha256": binding["profile_sha256"],
        "route_calibration_sha256": binding["route_calibration_sha256"],
        "surface_sha256": SURFACE,
        "mechanism": "uia-button",
        "send_once": True,
        "calibrated_at": "2026-11-29T00:00:00+00:00",
        "button": BUTTON,
    })


def test_recipe_validates_only_when_bound_to_strict_profile_and_calibration():
    result = recipe.validate(_button_recipe(), profile=PROFILE)
    assert result["status"] == "RECIPE_VALID"
    assert result["desktop_input_performed"] is False
    assert result["delivery_verified"] is False
    assert result["runtime_attestation_required"] is True


def test_recipe_rejects_profile_drift_before_any_desktop_action():
    changed = {**PROFILE, "model_marker": "Changed model"}
    result = recipe.validate(_button_recipe(), profile=changed)
    assert result["status"] == "RECIPE_REJECTED"
    assert "profile_sha256" in result["error"]
    assert result["desktop_input_performed"] is False


def test_recipe_binds_the_complete_normalized_profile_not_just_chat_markers():
    # A matching title, session marker, model marker, and route calibration do
    # not make a recipe portable to a different logical workspace or client
    # identity.  These are all routing guards used by the actual relay and
    # must invalidate the calibration before any UI action is considered.
    for field, value in (
        ("workspace_id", "other-workspace"),
        ("process", "AnotherQoder"),
        ("title", "Another Qoder CN"),
        ("exe", "D:\\\\Programs\\\\OtherQoder\\\\OtherQoder.exe"),
        ("transport", "ocr"),
    ):
        result = recipe.validate(_button_recipe(), profile={**PROFILE, field: value})
        assert result["status"] == "RECIPE_REJECTED", field
        # Some profile changes (for example a bare switch to OCR) fail even
        # earlier in profile normalization.  That is still the required
        # fail-closed outcome: no recipe can survive the drift.
        assert result["error"], field
        assert result["desktop_input_performed"] is False, field


def test_recipe_refuses_a_profile_without_a_logical_workspace_binding():
    profile_without_workspace = dict(PROFILE)
    profile_without_workspace.pop("workspace_id")
    result = recipe.validate(_button_recipe(), profile=profile_without_workspace)
    assert result["status"] == "RECIPE_REJECTED"
    assert "workspace_id" in result["error"]
    assert result["desktop_input_performed"] is False


def test_attestation_requires_same_surface_and_exactly_one_control():
    valid = recipe.attest(_button_recipe(), profile=PROFILE, observed_surface_sha256=SURFACE,
                          controls=[BUTTON])
    assert valid["status"] == "RECIPE_ATTESTED"
    assert valid["match_count"] == 1
    assert valid["action_performed"] is False
    assert valid["next_required"] == "EXECUTOR_SINGLE_ACTION_AND_MESSAGE_VISIBLE_READBACK"

    ambiguous = recipe.attest(_button_recipe(), profile=PROFILE, observed_surface_sha256=SURFACE,
                              controls=[BUTTON, BUTTON])
    assert ambiguous["status"] == "RECIPE_HOLD"
    assert ambiguous["reason"] == "CONTROL_NOT_UNIQUE"

    moved = recipe.attest(_button_recipe(), profile=PROFILE,
                          observed_surface_sha256="sha256:" + "3" * 64, controls=[BUTTON])
    assert moved["status"] == "RECIPE_HOLD"
    assert moved["reason"] == "SURFACE_DIGEST_CHANGED"


def test_enter_is_never_an_implicit_fallback_and_requires_its_own_recipe():
    binding = recipe.profile_binding(PROFILE)
    enter = _seal({
        "schema": recipe.SCHEMA,
        "agent": binding["agent"],
        "workspace_id": binding["workspace_id"],
        "session_marker": binding["session_marker"],
        "session_provider": binding["session_provider"],
        "profile_sha256": binding["profile_sha256"],
        "route_calibration_sha256": binding["route_calibration_sha256"],
        "surface_sha256": SURFACE,
        "mechanism": "explicit-enter",
        "send_once": True,
        "calibrated_at": "2026-11-29T00:00:00+00:00",
        "key": "ENTER",
        "composer": {
            "automation_id": "composer",
            "control_type": "Edit",
            "name": "",
            "class_name": "TextArea",
            "normalized_bounds": {"left": 0.20, "top": 0.80, "right": 0.85, "bottom": 0.97},
        },
    })
    result = recipe.attest(enter, profile=PROFILE, observed_surface_sha256=SURFACE,
                           controls=[enter["composer"]])
    assert result["status"] == "RECIPE_ATTESTED"
    assert result["action_descriptor"]["key"] == "ENTER"
    assert result["action_performed"] is False


def test_non_strict_profile_cannot_create_a_recipe_contract():
    non_strict = {**PROFILE, "require_strict_session_attestation": False}
    try:
        recipe.profile_binding(non_strict)
    except ValueError as exc:
        assert "strict original-session" in str(exc)
    else:
        raise AssertionError("unexpected non-strict binding")


def test_build_seals_a_recipe_from_a_read_only_observation():
    built = recipe.build(PROFILE, mechanism="uia-button", surface=SURFACE_REF, control=BUTTON)
    result = recipe.validate(built, profile=PROFILE)
    assert result["status"] == "RECIPE_VALID"
    assert built["surface_sha256"] == session_attestation.surface_digest(SURFACE_REF)
    assert built["button"]["name"] == "发送"
    attested = recipe.attest(built, profile=PROFILE,
                             observed_surface_sha256=built["surface_sha256"],
                             controls=[BUTTON])
    assert attested["status"] == "RECIPE_ATTESTED"
    assert attested["action_performed"] is False


def test_cli_create_writes_the_sealed_recipe_without_touching_a_client(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "qoder_cn.json"
    out_path = tmp_path / "send-recipe.json"
    profile_path.write_text(json.dumps(PROFILE), encoding="utf-8")
    sealed = _button_recipe()
    calls = []

    def fake_capture(profile, *, mechanism):
        calls.append((profile["agent"], mechanism))
        return {"status": "RECIPE_CREATED", "recipe": sealed,
                "desktop_input_performed": False}

    monkeypatch.setattr(cli.uia3, "capture_send_recipe", fake_capture)
    args = cli.build_parser().parse_args([
        "--coord-root", str(tmp_path / "coordination"), "coord-desktop", "send-recipe-create",
        "--profile-file", str(profile_path), "--mechanism", "uia-button",
        "--out", str(out_path),
    ])
    assert args.func(args) is None
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "RECIPE_CREATED"
    assert result["recipe_file"] == str(out_path)
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["recipe_sha256"] == sealed["recipe_sha256"]
    assert calls == [("qoder_cn", "uia-button")]
    assert not (tmp_path / "coordination").exists()


def test_cli_create_exits_nonzero_and_writes_nothing_without_a_recipe(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "qoder_cn.json"
    out_path = tmp_path / "send-recipe.json"
    profile_path.write_text(json.dumps(PROFILE), encoding="utf-8")
    monkeypatch.setattr(cli.uia3, "capture_send_recipe",
                        lambda profile, *, mechanism: {"status": "RECIPE_NOT_CREATED",
                                                       "reason": "BUTTON_NOT_FOUND",
                                                       "desktop_input_performed": False})
    args = cli.build_parser().parse_args([
        "--coord-root", str(tmp_path / "coordination"), "coord-desktop", "send-recipe-create",
        "--profile-file", str(profile_path), "--mechanism", "uia-button",
        "--out", str(out_path),
    ])
    try:
        args.func(args)
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("unexpected recipe-create success")
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "RECIPE_NOT_CREATED"
    assert not out_path.exists()


def test_cli_validates_recipe_without_constructing_or_touching_a_desktop_driver(tmp_path, capsys):
    profile_path = tmp_path / "qoder_cn.json"
    recipe_path = tmp_path / "send-recipe.json"
    profile_path.write_text(json.dumps(PROFILE), encoding="utf-8")
    recipe_path.write_text(json.dumps(_button_recipe()), encoding="utf-8")
    args = cli.build_parser().parse_args([
        "--coord-root", str(tmp_path / "coordination"), "coord-desktop", "send-recipe-validate",
        "--profile-file", str(profile_path), "--recipe-file", str(recipe_path),
    ])
    assert args.func(args) is None
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "RECIPE_VALID"
    assert result["desktop_input_performed"] is False
    assert not (tmp_path / "coordination").exists()
