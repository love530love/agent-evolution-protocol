"""Fail-closed contracts for the irreversible desktop send action.

This module is intentionally an *attestation* layer, not another GUI driver.
It cannot focus a window, type, click, press Enter, launch a client, or send a
message.  A caller must first bind an original session through the existing
profile and route calibration, then present a recipe whose control signature
matches a freshly observed UI surface exactly once.

The eventual UIA driver must call :func:`attest` immediately before its one
irreversible action.  Until that driver integration exists, a valid recipe is
only a prerequisite -- never a delivery claim.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import re
from typing import Any

from . import session_attestation
from . import ui_fallback


SCHEMA = "aep-send-action-recipe-v1"
MECHANISMS = frozenset({"uia-button", "explicit-enter"})
_DIGEST = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$", re.IGNORECASE)
_BOUNDS = ("left", "top", "right", "bottom")


def _digest(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return "sha256:" + sha256(text.encode("utf-8")).hexdigest()


def _digest_text(value: object, *, label: str) -> str:
    match = _DIGEST.fullmatch(str(value or "").strip())
    if match is None:
        raise ValueError(f"{label} must be a SHA-256 digest")
    return "sha256:" + match.group(1).casefold()


def _text(value: object, *, label: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"{label} must be a {'string' if allow_empty else 'nonempty string'}")
    return value


def _bounds(value: object, *, label: str) -> dict[str, float]:
    if not isinstance(value, dict) or set(value) != set(_BOUNDS):
        raise ValueError(f"{label} must contain exactly {', '.join(_BOUNDS)}")
    output: dict[str, float] = {}
    for key in _BOUNDS:
        number = value[key]
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
            raise ValueError(f"{label}.{key} must be a finite number")
        number = float(number)
        if not 0.0 <= number <= 1.0:
            raise ValueError(f"{label}.{key} must be between zero and one")
        output[key] = number
    if output["left"] >= output["right"] or output["top"] >= output["bottom"]:
        raise ValueError(f"{label} must have positive width and height")
    return output


def _control(value: object, *, expected_type: str, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    required = {"automation_id", "control_type", "name", "class_name", "normalized_bounds"}
    if set(value) != required:
        raise ValueError(f"{label} must contain exactly {', '.join(sorted(required))}")
    control_type = _text(value["control_type"], label=f"{label}.control_type")
    if control_type != expected_type:
        raise ValueError(f"{label}.control_type must be {expected_type}")
    return {
        "automation_id": _text(value["automation_id"], label=f"{label}.automation_id", allow_empty=True),
        "control_type": control_type,
        "name": _text(value["name"], label=f"{label}.name", allow_empty=True),
        "class_name": _text(value["class_name"], label=f"{label}.class_name", allow_empty=True),
        "normalized_bounds": _bounds(value["normalized_bounds"], label=f"{label}.normalized_bounds"),
    }


def profile_binding(profile: dict[str, Any]) -> dict[str, str]:
    """Derive the identity that a recipe must bind without touching a client."""
    normalized = ui_fallback.normalise_profile(dict(profile))
    calibration = normalized.get("route_calibration")
    if not isinstance(calibration, dict):
        raise ValueError("a send-action recipe requires a route_calibration object")
    if not bool(normalized.get("require_strict_session_attestation")):
        raise ValueError("a send-action recipe requires strict original-session attestation")
    workspace_id = _text(normalized.get("workspace_id"), label="workspace_id")
    # This is intentionally the *complete normalized profile*, not a hand
    # selected subset.  A recipe calibrated for one logical workspace and
    # client surface must not survive a change to executable, window identity,
    # transport, workspace_id, model, or any other profile-level routing
    # guard.  ``route_calibration_sha256`` is retained as a separately visible
    # diagnostic binding, but it is also covered by the full-profile digest.
    #
    # ``normalise_profile`` returns the JSON-shaped, policy-bearing profile
    # used by the actual relay.  Hashing that representation keeps validation
    # deterministic and prevents a raw/un-normalized caller value from
    # becoming the thing the recipe attests.
    bound = normalized
    return {
        "agent": normalized["agent"],
        "workspace_id": workspace_id,
        "session_marker": normalized["session_marker"],
        "session_provider": str(normalized.get("session_provider") or "uia"),
        "profile_sha256": _digest(bound),
        "route_calibration_sha256": _digest(calibration),
    }


def _validated_recipe(recipe: object, profile: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(recipe, dict):
        raise ValueError("send-action recipe must be an object")
    value = dict(recipe)
    required = {
        "schema", "agent", "workspace_id", "session_marker", "session_provider", "profile_sha256",
        "route_calibration_sha256", "surface_sha256", "mechanism", "send_once",
        "calibrated_at", "recipe_sha256",
    }
    mechanism = value.get("mechanism")
    if mechanism == "uia-button":
        required.add("button")
    elif mechanism == "explicit-enter":
        required.update({"composer", "key"})
    else:
        raise ValueError("recipe mechanism must be uia-button or explicit-enter")
    if set(value) != required:
        missing = sorted(required - set(value))
        extra = sorted(set(value) - required)
        detail = []
        if missing:
            detail.append("missing=" + ",".join(missing))
        if extra:
            detail.append("extra=" + ",".join(extra))
        raise ValueError("recipe fields are not exact: " + " ".join(detail))
    if value["schema"] != SCHEMA:
        raise ValueError("send-action recipe schema is not supported")
    if value["send_once"] is not True:
        raise ValueError("send-action recipe must set send_once=true")
    _text(value["calibrated_at"], label="calibrated_at")
    binding = profile_binding(profile)
    for field in ("agent", "workspace_id", "session_marker", "session_provider"):
        if value[field] != binding[field]:
            raise ValueError(f"recipe {field} does not bind the supplied profile")
    for field in ("profile_sha256", "route_calibration_sha256", "surface_sha256"):
        value[field] = _digest_text(value[field], label=field)
    if value["profile_sha256"] != binding["profile_sha256"]:
        raise ValueError("recipe profile_sha256 does not match the supplied profile")
    if value["route_calibration_sha256"] != binding["route_calibration_sha256"]:
        raise ValueError("recipe route_calibration_sha256 does not match the supplied profile")
    if mechanism == "uia-button":
        value["button"] = _control(value["button"], expected_type="Button", label="button")
    else:
        if value["key"] != "ENTER":
            raise ValueError("explicit-enter recipe key must be ENTER")
        value["composer"] = _control(value["composer"], expected_type="Edit", label="composer")
    declared = _digest_text(value.pop("recipe_sha256"), label="recipe_sha256")
    expected = _digest(value)
    if declared != expected:
        raise ValueError("recipe_sha256 does not match the recipe contents")
    value["recipe_sha256"] = expected
    return value


def build(profile: dict[str, Any], *, mechanism: str, surface: object,
          control: object, calibrated_at: str = "") -> dict[str, Any]:
    """Seal one read-only observation into a recipe.

    The caller must have observed ``surface`` and ``control`` without typing,
    clicking, focusing, or sending.  This function only validates, hashes, and
    writes the JSON contract; it never touches a client.
    """
    normalized = ui_fallback.normalise_profile(dict(profile))
    binding = profile_binding(normalized)
    if mechanism not in MECHANISMS:
        raise ValueError("recipe mechanism must be uia-button or explicit-enter")
    record: dict[str, Any] = {
        "schema": SCHEMA,
        "agent": binding["agent"],
        "workspace_id": binding["workspace_id"],
        "session_marker": binding["session_marker"],
        "session_provider": binding["session_provider"],
        "profile_sha256": binding["profile_sha256"],
        "route_calibration_sha256": binding["route_calibration_sha256"],
        "surface_sha256": session_attestation.surface_digest(surface),
        "mechanism": mechanism,
        "send_once": True,
        "calibrated_at": calibrated_at or datetime.now(timezone.utc).isoformat(),
    }
    if mechanism == "uia-button":
        record["button"] = _control(control, expected_type="Button", label="button")
    else:
        record["key"] = "ENTER"
        record["composer"] = _control(control, expected_type="Edit", label="composer")
    record["recipe_sha256"] = _digest(record)
    _validated_recipe(record, normalized)
    return record


def validate(recipe: object, *, profile: dict[str, Any]) -> dict[str, Any]:
    """Validate recipe syntax and profile binding; never observes or acts."""
    base = {
        "schema": SCHEMA,
        "desktop_input_performed": False,
        "desktop_focus_changed": False,
        "message_visible": False,
        "agent_ack": False,
        "task_result_readback": False,
        "delivery_verified": False,
        "runtime_attestation_required": True,
    }
    try:
        record = _validated_recipe(recipe, profile)
    except (TypeError, ValueError) as exc:
        base.update(status="RECIPE_REJECTED", reason="RECIPE_INVALID", error=str(exc))
        return base
    base.update(
        status="RECIPE_VALID",
        reason="STRICT_PROFILE_AND_CALIBRATION_BOUND",
        recipe={
            "agent": record["agent"],
            "workspace_id": record["workspace_id"],
            "session_marker": record["session_marker"],
            "session_provider": record["session_provider"],
            "mechanism": record["mechanism"],
            "surface_sha256": record["surface_sha256"],
            "recipe_sha256": record["recipe_sha256"],
        },
    )
    return base


def _matches(expected: dict[str, Any], observed: object) -> bool:
    if not isinstance(observed, dict):
        return False
    try:
        actual = _control(observed, expected_type=expected["control_type"], label="observed_control")
    except ValueError:
        return False
    return actual == expected


def attest(recipe: object, *, profile: dict[str, Any], observed_surface_sha256: str,
           controls: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify that a fresh observation exposes exactly the calibrated control.

    The return value is deliberately evidence only.  It never grants a GUI
    driver permission by itself and never performs the action it describes.
    """
    validation = validate(recipe, profile=profile)
    validation["action_performed"] = False
    if validation["status"] != "RECIPE_VALID":
        return validation
    try:
        record = _validated_recipe(recipe, profile)
        observed = _digest_text(observed_surface_sha256, label="observed_surface_sha256")
    except ValueError as exc:
        validation.update(status="RECIPE_REJECTED", reason="ATTESTATION_INPUT_INVALID", error=str(exc))
        return validation
    if observed != record["surface_sha256"]:
        validation.update(status="RECIPE_HOLD", reason="SURFACE_DIGEST_CHANGED",
                          observed_surface_sha256=observed)
        return validation
    if not isinstance(controls, list):
        validation.update(status="RECIPE_REJECTED", reason="OBSERVED_CONTROLS_INVALID")
        return validation
    target = record.get("button") or record.get("composer")
    matches = [candidate for candidate in controls if _matches(target, candidate)]
    validation.update(
        match_count=len(matches),
        observed_surface_sha256=observed,
        action_descriptor={
            "mechanism": record["mechanism"],
            "key": record.get("key", ""),
            "control": target,
        },
    )
    if len(matches) != 1:
        validation.update(status="RECIPE_HOLD", reason="CONTROL_NOT_UNIQUE")
        return validation
    validation.update(
        status="RECIPE_ATTESTED",
        reason="SURFACE_AND_SINGLE_CONTROL_MATCH",
        next_required="EXECUTOR_SINGLE_ACTION_AND_MESSAGE_VISIBLE_READBACK",
    )
    return validation
