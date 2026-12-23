"""Bounded human-style desktop relay for an explicitly profiled agent session.

The relay does not infer a model's answer from window text alone. It uses a
challenge/response token that is absent from the outgoing prompt, so the
outgoing message cannot acknowledge itself. Uncertain writes are never retried.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath

from agent_evolution_protocol.coordination import a11y
from agent_evolution_protocol.coordination import input_routing
from agent_evolution_protocol.coordination import powershell7
from agent_evolution_protocol.coordination import process_info
from agent_evolution_protocol.coordination import session_attestation
from agent_evolution_protocol.coordination import session_fingerprint
from agent_evolution_protocol.coordination import uia_argv
from agent_evolution_protocol.coordination import vision_grounding
from agent_evolution_protocol.coordination import session_lease
from agent_evolution_protocol.coordination.foundation import (
    iso_now,
    write_json_atomic,
)
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import sys
from typing import Mapping, Protocol
from uuid import uuid4


AGENT = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
EVENT = re.compile(r"^[A-Za-z0-9_-]{4,96}$")
BASE = Path(__file__).resolve().parent
UIA = BASE / "wake_adapters" / "uia_session.ps1"
SELECT_SESSION = BASE / "wake_adapters" / "uia_select_session.ps1"


def _absolute_profile_path(value: str) -> bool:
    """Accept native absolute paths plus Windows paths while CI runs elsewhere."""
    return Path(value).is_absolute() or PureWindowsPath(value).is_absolute()


_SESSION_PROOF_REGIONS = (
    "session_region", "model_region", "selector_region", "composer_region",
)


def _normalise_unit_region(value, *, name: str) -> dict[str, float]:
    """Validate one calibrated, normalized rectangle used for strict proof.

    A strict original-session proof must name exactly where an active header
    (and, separately, the session selector) may be found.  A whole-window
    fallback would reintroduce the sidebar collision that this gate exists to
    prevent, so the geometry is deliberately explicit and bounded.
    """
    if not isinstance(value, dict):
        raise ValueError(f"session_proof.{name} must be an object")
    result: dict[str, float] = {}
    for field in ("left", "top", "right", "bottom"):
        raw = value.get(field)
        if isinstance(raw, bool):
            raise ValueError(f"session_proof.{name}.{field} must be a number")
        try:
            number = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"session_proof.{name}.{field} must be a number") from exc
        if not 0 <= number <= 1:
            raise ValueError(f"session_proof.{name}.{field} must be between 0 and 1")
        result[field] = round(number, 6)
    if result["left"] >= result["right"] or result["top"] >= result["bottom"]:
        raise ValueError(f"session_proof.{name} must have positive area")
    return result


def normalise_session_proof(value, *, required: bool) -> dict[str, dict[str, float]]:
    if value in (None, ""):
        if required:
            raise ValueError("strict session attestation requires session_proof regions")
        return {}
    if not isinstance(value, dict):
        raise ValueError("session_proof must be an object")
    result: dict[str, dict[str, float]] = {}
    for name in _SESSION_PROOF_REGIONS:
        if name not in value:
            if required:
                raise ValueError(f"strict session attestation requires session_proof.{name}")
            continue
        result[name] = _normalise_unit_region(value[name], name=name)
    if required and len(result) != len(_SESSION_PROOF_REGIONS):
        raise ValueError("strict session attestation requires calibrated session_proof regions")
    if required:
        # The selector is allowed to name a row in the sidebar only.  If it
        # overlaps one of the active-session/model/composer regions, a bad
        # calibration can turn the same arbitrary control into both the thing
        # we click and the thing we treat as proof.  Header and model areas may
        # legitimately overlap on compact clients, so only the selector is
        # required to be disjoint from the write-bearing areas.
        selector = result["selector_region"]

        def _overlap(left: dict[str, float], right: dict[str, float]) -> bool:
            return (max(left["left"], right["left"]) < min(left["right"], right["right"]) and
                    max(left["top"], right["top"]) < min(left["bottom"], right["bottom"]))

        for name in ("session_region", "model_region", "composer_region"):
            if _overlap(selector, result[name]):
                raise ValueError(
                    f"session_proof.selector_region must not overlap session_proof.{name}")
    return result


# Kept as a compatibility alias for existing internal callers. New modules use
# the public name because a calibrated proof is a cross-route protocol value,
# not an implementation detail of this relay.
_normalise_session_proof = normalise_session_proof


def _normalise_route_calibration(value, *, proof: dict[str, dict[str, float]]) -> dict:
    """Validate the optional link from a strict profile to its calibration.

    The record itself stays under ``coordination/route_calibrations``. The
    profile only carries a compact, immutable reference, which is enough to
    invalidate any old session attestation when an operator changes calibrated
    geometry or adopts a newer client surface.
    """
    # ``normalise_profile`` represents an absent optional reference as {}, so
    # accept that canonical empty form on a second normalization pass.  A
    # supplied reference is still fully validated; proving that a strict UIA3
    # route has a persisted calibration belongs to the relay's prefer_uia3
    # gate, not to profile normalization.
    if value in (None, "") or value == {}:
        return {}
    if not isinstance(value, dict):
        raise ValueError("route_calibration must be an object")
    required = {"schema", "id", "digest", "session_proof_digest", "surface_digest", "calibrated_at"}
    if set(value) != required or value.get("schema") != "aep-client-route-calibration-v1":
        raise ValueError("route_calibration has invalid fields")
    identifier = str(value.get("id", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identifier):
        raise ValueError("route_calibration.id is invalid")

    def digest(field: str) -> str:
        text = str(value.get(field, "")).strip().casefold()
        if text.startswith("sha256:"):
            text = text[len("sha256:"):]
        if not re.fullmatch(r"[0-9a-f]{64}", text):
            raise ValueError(f"route_calibration.{field} must be a sha256 digest")
        return "sha256:" + text

    expected_proof = "sha256:" + sha256(json.dumps(
        proof, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    if digest("session_proof_digest") != expected_proof:
        raise ValueError("route_calibration.session_proof_digest does not match session_proof")
    timestamp = str(value.get("calibrated_at", "")).strip()
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("route_calibration.calibrated_at must be ISO-8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("route_calibration.calibrated_at must include a timezone")
    return {
        "schema": "aep-client-route-calibration-v1",
        "id": identifier,
        "digest": digest("digest"),
        "session_proof_digest": expected_proof,
        "surface_digest": digest("surface_digest"),
        "calibrated_at": parsed.astimezone(timezone.utc).isoformat(),
    }

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


class RelayError(RuntimeError):
    pass


# Aliases keep call sites identical to the pre-convergence code.
_atomic = write_json_atomic
_utc = iso_now


def normalise_profile(value: Mapping[str, object]) -> dict:
    """Validate and canonicalize a profile already held in memory.

    Calibration fingerprints must describe the same policy whether the caller
    received it from ``load_profile`` or already has a mapping in memory.  Keep
    that normalization in one place so omitted optional lists do not turn into
    a spurious profile-drift refusal at ``--apply`` time.
    """
    if not isinstance(value, Mapping):
        raise ValueError("profile must be an object")
    profile = dict(value)
    required = ("agent", "process", "title", "exe", "session_marker", "model_marker", "transport")
    if not isinstance(profile, dict) or any(not str(profile.get(key, "")).strip() for key in required):
        raise ValueError("profile requires agent, process, title, exe, session_marker, model_marker and transport")
    if not AGENT.fullmatch(profile["agent"]):
        raise ValueError("invalid agent")
    if profile["transport"] not in {"uia", "ocr"}:
        raise ValueError("transport must be uia or ocr")
    if profile["transport"] == "ocr" and not str(profile.get("composer_hint", "")).strip():
        raise ValueError("OCR transport requires an exact composer_hint")
    if not _absolute_profile_path(profile["exe"]):
        raise ValueError("exe must be an absolute path")
    profile["allowed_exe_roots"] = process_info.normalise_allowed_exe_roots(
        profile.get("allowed_exe_roots", []))
    profile["reply_timeout_seconds"] = int(profile.get("reply_timeout_seconds", 120))
    if not 5 <= profile["reply_timeout_seconds"] <= 300:
        raise ValueError("reply timeout must be 5..300 seconds")
    hints = profile.get("composer_hints", [])
    if hints is None:
        hints = []
    if not isinstance(hints, list) or any(not isinstance(item, str) or not item.strip() for item in hints):
        raise ValueError("composer_hints must be a list of non-empty strings")
    profile["composer_hints"] = [item.strip() for item in hints]
    busy_markers = profile.get("busy_markers", [])
    if busy_markers is None:
        busy_markers = []
    if not isinstance(busy_markers, list) or any(not isinstance(item, str) or not item.strip() for item in busy_markers):
        raise ValueError("busy_markers must be a list of non-empty strings")
    profile["busy_markers"] = [item.strip() for item in busy_markers]
    profile["require_activity_ready"] = bool(profile.get("require_activity_ready", False))
    send_mode = str(profile.get("send_mode", "enter")).strip().lower()
    if send_mode not in {"enter", "button", "auto"}:
        raise ValueError("send_mode must be enter, button or auto")
    profile["send_mode"] = send_mode
    interject_hints = profile.get("interject_hints", [])
    if interject_hints is None:
        interject_hints = []
    if not isinstance(interject_hints, list) or any(
        not isinstance(item, str) or not item.strip() for item in interject_hints
    ):
        raise ValueError("interject_hints must be a list of non-empty strings")
    profile["interject_hints"] = [item.strip() for item in interject_hints]
    profile["allow_busy_interject"] = bool(profile.get("allow_busy_interject", False))
    # A claim about the client, not a setting: "the interject control exists
    # but only after a message has been queued".  Measured on Qoder CN 0.5.3
    # (2026-11-05).  Kept separate from interject_hints because a hint list is
    # allowed to be a guess while this is not.
    profile["interject_after_send"] = bool(profile.get("interject_after_send", False))
    for key in ("session_evidence_markers", "model_evidence_markers"):
        markers = profile.get(key, [])
        if markers is None:
            markers = []
        if not isinstance(markers, list) or any(not isinstance(item, str) or not item.strip()
                                                for item in markers):
            raise ValueError(f"{key} must be a list of non-empty strings")
        profile[key] = [item.strip() for item in markers]
    ocr_language = str(profile.get("ocr_language", "") or "").strip()
    if ocr_language and not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}", ocr_language):
        raise ValueError("ocr_language must be a BCP-47 language tag")
    profile["ocr_language"] = ocr_language
    workspace_id = profile.get("workspace_id", "")
    if workspace_id is None:
        workspace_id = ""
    if not isinstance(workspace_id, str) or "\0" in workspace_id:
        raise ValueError("workspace_id must be a string when provided")
    profile["workspace_id"] = workspace_id.strip()
    session_provider = profile.get("session_provider", "")
    if session_provider is None:
        session_provider = ""
    if not isinstance(session_provider, str) or "\0" in session_provider:
        raise ValueError("session_provider must be a string when provided")
    profile["session_provider"] = session_provider.strip()
    session_binding_evidence = profile.get("session_binding_evidence", "")
    if session_binding_evidence is None:
        session_binding_evidence = ""
    if not isinstance(session_binding_evidence, str) or "\0" in session_binding_evidence:
        raise ValueError("session_binding_evidence must be a string when provided")
    profile["session_binding_evidence"] = session_binding_evidence.strip()
    strict_attestation = profile.get("require_strict_session_attestation", False)
    if type(strict_attestation) is not bool:
        raise ValueError("require_strict_session_attestation must be a boolean")
    profile["require_strict_session_attestation"] = strict_attestation
    profile["session_proof"] = normalise_session_proof(
        profile.get("session_proof"), required=strict_attestation)
    profile["route_calibration"] = _normalise_route_calibration(
        profile.get("route_calibration"), proof=profile["session_proof"])
    return profile


def load_profile(path: Path) -> dict:
    return normalise_profile(json.loads(Path(path).read_text(encoding="utf-8")))


def _evidence_present(text: str, exact: str, markers: list[str]) -> bool:
    """Verify a session/model even when OCR mangles the primary label.

    Electron clients often render the active chat title outside the OCR region
    or with CJK glyph loss.  A profiled client may provide stable, unique
    content markers from the same conversation; all markers must be present so
    the fallback never degrades into a workspace-only guess.
    """
    if exact and exact in text:
        return True
    if not markers:
        return False
    folded = (text or "").casefold()
    return all(marker.casefold() in folded for marker in markers)


class Driver(Protocol):
    def observe(self, profile: dict) -> dict: ...
    def capture(self, profile: dict) -> str: ...
    def select_session(self, profile: dict) -> dict: ...
    def attest_original_session(self, profile: dict) -> dict: ...
    def launch(self, profile: dict) -> None: ...
    def deliver(self, profile: dict, message: str, event_id: str, *, urgent: bool = False,
                composer_ratios: tuple[float, float] | None = None,
                expected_surface: dict | None = None,
                send_recipe: dict | None = None) -> dict: ...


def annotate_elevation(report: dict) -> dict:
    """Say up front when Windows will refuse to drive this window.

    Running the clients elevated is a legitimate choice -- an unelevated agent
    process that needs admin rights gets stuck on UAC.  The consequence is that
    the executor must be elevated too: a medium-integrity process cannot
    enumerate, move or type into a higher-integrity window, and every one of
    those refusals is silent.  Without this annotation the caller sees
    ``input_found: false`` and no reason for it.
    """
    if not report or not a11y.available():
        return report
    pid = report.get("pid")
    if not pid:
        return report
    target = a11y.elevation(int(pid))
    executor = a11y.self_elevation()
    report["target_elevation"] = target
    report["executor_elevation"] = executor
    ok, reason = a11y.drivability(target, executor)
    report["drivable"] = ok
    if reason == "TARGET_NEEDS_ELEVATION":
        report["blocked_by"] = reason
        report["hint"] = (f"target runs {target}, executor runs {executor}; UIPI is one-way, "
                          "so the executor must be elevated at least as high as the client")
    elif reason:
        report["blocked_by"] = reason
        report["hint"] = "the executor's own integrity level could not be read"
    return report


def drivability_block(observation: dict) -> dict:
    """Return the deferral fields when this executor provably cannot drive.

    ``annotate_elevation`` already puts the verdict on the observation, but
    nothing acted on it: an unelevated executor pointed at an elevated client
    spent the full 75-second UI attempt, then recorded ``CEASED`` with
    ``SUBMISSION_UNCONFIRMED: possible send``.  That note is the worst of both
    worlds -- it costs a minute, and it claims a send *may* have happened when
    UIPI guarantees that nothing was typed at all.

    An empty dict means "no objection", including on hosts where the check is
    unavailable, so this can never become a new way to block delivery.
    """
    if not observation or observation.get("drivable") is not False:
        return {}
    blocked = {"drivable": False,
               "target_elevation": observation.get("target_elevation"),
               "executor_elevation": observation.get("executor_elevation")}
    if observation.get("blocked_by"):
        blocked["blocked_by"] = observation["blocked_by"]
    return blocked


def profile_args(profile: dict) -> list[str]:
    """Adapter flags implied by a UI profile.

    One copy, two callers.  ``PowerShellUiaDriver`` builds them for the
    scheduled path and ``coord-uia`` builds them for the operator's command;
    when the two had their own lists, the command kept naming a Qoder version
    that had been replaced and passed no ``-AllowUnknownPath``, so it could not
    find a window the scheduler could.
    """
    args: list[str] = []
    hints = [str(hint) for hint in profile.get("interject_hints", []) if str(hint).strip()]
    if hints:
        args += ["-InterjectHints", ",".join(hints)]
    # Without this the recognizer silently falls back to the user profile
    # (en-US here), which turns a Chinese UI into Latin look-alikes.
    if profile.get("ocr_language"):
        args += ["-OcrLanguage", str(profile["ocr_language"])]
    # Which conversation, not just which process.  The adapter refuses to type
    # when the marker is missing from a transcript it can read.
    if profile.get("session_marker"):
        args += ["-SessionMarker", str(profile["session_marker"])]
    # The profile knows whether Enter sends or a button does.  The scheduled
    # path never passed this, so it always used the adapter default.
    if profile.get("send_mode"):
        args += ["-SendMode", str(profile["send_mode"])]
    if profile.get("allow_unknown_path"):
        args.append("-AllowUnknownPath")
    args += executable_root_args(profile)
    strict_ocr = profile.get("transport") == "ocr" and profile.get("strict_composer_hint", False)
    if profile.get("composer_hint") and not strict_ocr:
        args += ["-ComposerHint", str(profile["composer_hint"])]
    # PowerShell binds a string[] parameter from one comma-separated argument.
    # Repeating the parameter name causes a terminating
    # ParameterBindingException before the UI script can focus the composer,
    # which is a provably pre-input failure.
    composer_hints = [str(hint) for hint in profile.get("composer_hints", []) if str(hint).strip()]
    if composer_hints and not strict_ocr:
        args += ["-ComposerHints", ",".join(composer_hints)]
    if strict_ocr:
        args += ["-RequireComposerHint", "-ComposerHint", str(profile["composer_hint"])]
        if profile.get("allow_composer_geometry_fallback"):
            args.append("-AllowComposerGeometryFallback")
    if profile.get("send_button_x_ratio") and profile.get("send_button_y_ratio"):
        args += ["-SendButtonXRatio", str(profile["send_button_x_ratio"]),
                 "-SendButtonYRatio", str(profile["send_button_y_ratio"])]
    if profile.get("composer_x_ratio") and profile.get("composer_y_ratio"):
        args += ["-ComposerXRatio", str(profile["composer_x_ratio"]),
                 "-ComposerYRatio", str(profile["composer_y_ratio"])]
    # The adapter refuses to paste into a client it could not read unless this
    # is passed, and Python never passed it -- so an opaque client reached
    # NO_INPUT_CONTROL with no way out.  Kept per-profile and opt-in because
    # the paste lands wherever activation put focus, which is why the
    # adapter's own message says "only with human supervision".
    if profile.get("allow_clipboard_paste"):
        args.append("-AllowClipboardPaste")
    # How long to wait for the page to stop reflowing before looking for the
    # composer.  Bounded per profile because a client whose placeholder never
    # appears pays the whole budget on every dispatch.
    if profile.get("settle_timeout_seconds"):
        args += ["-SettleTimeoutSeconds", str(int(profile["settle_timeout_seconds"]))]
    return args


def executable_root_args(profile: dict) -> list[str]:
    """Target-only arguments shared by send, focus, and session selection."""
    allowed_exe_roots = [str(root) for root in profile.get("allowed_exe_roots", [])
                         if str(root).strip()]
    return ["-AllowedExeRoots", ",".join(allowed_exe_roots)] if allowed_exe_roots else []


def merge_profile_args(argv: list[str], profile: dict) -> list[str]:
    """Append what the profile implies, never naming a parameter twice.

    Two callers already pass some of these by hand -- ``-AllowUnknownPath``
    travels with a pinned pid, ``-ExpectedPath`` with a verified exe -- and
    PowerShell treats a repeated parameter as a terminating binding error.
    That error arrives *before* the adapter focuses anything, so it is safe,
    but it is also silent: the caller sees a failed dispatch with no hint that
    the cause was a duplicate flag.  Merging in one place removes the class.

    The returned list is a new list; ``argv`` is not modified.
    """
    merged = list(argv)
    present = {token.lstrip("-").lower() for token in merged if token.startswith("-")}
    extra = profile_args(profile)
    index = 0
    while index < len(extra):
        token = extra[index]
        takes_value = index + 1 < len(extra) and not extra[index + 1].startswith("-")
        name = token.lstrip("-").lower()
        if name in present:
            index += 2 if takes_value else 1
            continue
        merged.append(token)
        if takes_value:
            merged.append(extra[index + 1])
        present.add(name)
        index += 2 if takes_value else 1
    return merged


class PowerShellUiaDriver:
    """Native UIA first; exact OCR composer hint only for opaque clients."""

    def __init__(self):
        try:
            self.pwsh = powershell7.resolve_pwsh7()
        except powershell7.PowerShell7Missing as exc:
            raise RelayError(str(exc)) from exc

    @staticmethod
    def _ui_env(profile: dict) -> dict[str, str]:
        """Pass opt-in visual recovery flags without changing the host shell."""
        env = os.environ.copy()
        # Keep coordinates in the physical desktop space used by screenshots
        # unless a profile was explicitly calibrated in a DPI-aware process.
        if profile.get("dpi_aware"):
            env["AEP_DPI_AWARE"] = "1"
        else:
            env.pop("AEP_DPI_AWARE", None)
        if profile.get("scroll_composer"):
            env["AEP_SCROLL_COMPOSER"] = "1"
        if profile.get("maximize_window"):
            env["AEP_MAXIMIZE_WINDOW"] = "1"
        if profile.get("allow_minor_clipping"):
            env["AEP_ALLOW_MINOR_CLIPPING"] = "1"
        if profile.get("send_button_color"):
            color = str(profile["send_button_color"])
            # Keep the historical purple sentinel for existing profiles while
            # allowing additional client-specific color probes.
            env["AEP_SEND_BUTTON_COLOR"] = "1" if color == "purple" else color
        return env

    def _run(self, script: Path, args: list[str], timeout: int = 45,
             env: dict[str, str] | None = None) -> dict:
        completed = uia_argv.run([self.pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass",
                                  "-File", str(script), *args],
                                 timeout=timeout, env=env)
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout)[-1200:]
            raise RelayError(f"UI_SCRIPT_FAILED:{detail}")
        for line in reversed((completed.stdout or "").splitlines()):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
        raise RelayError("UI_SCRIPT_NO_JSON_RECEIPT")

    @staticmethod
    def _target(profile: dict) -> list[str]:
        return ["-Agent", profile["agent"], "-ProcessName", profile["process"],
                "-ExpectedTitle", profile["title"], "-ExpectedPath", profile["exe"],
                *profile_args(profile)]

    def observe(self, profile: dict) -> dict:
        try:
            args = self._target(profile) + ["-Mode", "observe"]
            if profile.get("activity_ocr"):
                args.append("-OcrVerify")
            return annotate_elevation(self._run(UIA, args, env=self._ui_env(profile)))
        except RelayError as exc:
            if "LAUNCH_FORBIDDEN" in str(exc):
                return {"status": "NO_WINDOW"}
            raise

    def capture(self, profile: dict) -> str:
        # The capture may use OCR; focus the exact existing window first so an
        # occluding app cannot be mistaken for this client's conversation.
        focus = BASE / "wake_adapters" / "existing_window.ps1"
        args = ["-Agent", profile["agent"], "-ProcessName", profile["process"],
                "-ExpectedTitle", profile["title"], "-ExpectedPath", profile["exe"]]
        args += executable_root_args(profile)
        if profile.get("allow_unknown_path"):
            args.append("-AllowUnknownPath")
        self._run(focus, args)
        with tempfile.TemporaryDirectory(prefix="aep-ui-capture-") as folder:
            out = Path(folder) / "conversation.txt"
            self._run(UIA, self._target(profile) + ["-Mode", "capture", "-OcrVerify",
                                                    "-OutFile", str(out)], timeout=75,
                      env=self._ui_env(profile))
            return out.read_text(encoding="utf-8")

    def select_session(self, profile: dict) -> dict:
        if profile["transport"] == "ocr":
            return self._run(UIA, self._target(profile) + ["-Mode", "select-ocr",
                                                         "-SessionLabel", profile["session_marker"]], timeout=75,
                              env=self._ui_env(profile))
        args = ["-Agent", profile["agent"], "-ProcessName", profile["process"],
                "-ExpectedTitle", profile["title"], "-ExpectedPath", profile["exe"],
                *executable_root_args(profile), "-SessionLabel", profile["session_marker"]]
        if profile.get("allow_unknown_path"):
            args.append("-AllowUnknownPath")
        return self._run(SELECT_SESSION, args)

    def attest_original_session(self, profile: dict) -> dict:
        """Decline strict proof rather than treating whole-window OCR as one.

        The managed UIA/OCR adapter can show a session name from the sidebar,
        search results, or an old transcript.  It has no calibrated bounded
        active-conversation region yet, so manufacturing a strict attestation
        here would be less safe than an explicit deferral.
        """
        return {"valid": False, "reason": "ATTESTATION_UNSUPPORTED_BY_DRIVER",
                "client": "powershell-uia-ocr"}

    def launch(self, profile: dict) -> None:
        executable = Path(profile["exe"])
        if not executable.is_file():
            raise RelayError("EXECUTABLE_MISSING")
        subprocess.Popen([str(executable)], cwd=str(executable.parent), close_fds=True)

    def deliver(self, profile: dict, message: str, event_id: str, *, urgent: bool = False,
                composer_ratios: tuple[float, float] | None = None,
                expected_surface: dict | None = None) -> dict:
        if expected_surface is not None:
            # A strict proof is bound to one UIA3 handle/runtime surface.  The
            # PowerShell transport cannot preserve that binding across its own
            # focus/re-discovery calls, so it must not be a silent fallback.
            return {"status": "attestation-surface-unsupported", "task_delivered": False}
        args = self._target(profile) + [
            "-Mode", "compose" if profile["transport"] == "ocr" else "deliver",
            "-Text", message, "-EventId", event_id, "-ReadBackTimeoutSeconds", "5"]
        if composer_ratios is not None:
            # Authorised by the router, not by the profile: the bounded geometry
            # fallback only runs because something outside the adapter produced
            # a box, and the adapter's own paste verification still has to pass
            # before any send control is clicked.
            ratio_x, ratio_y = composer_ratios
            args += ["-AllowComposerGeometryFallback",
                     "-ComposerXRatio", f"{ratio_x}", "-ComposerYRatio", f"{ratio_y}"]
        if urgent:
            args.append("-UrgentInterject")
        return annotate_elevation(self._run(UIA, args, timeout=75, env=self._ui_env(profile)))


@contextmanager
def _desktop_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RelayError("DESKTOP_INPUT_BUSY") from exc
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RelayError("DESKTOP_INPUT_BUSY") from exc
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _challenge(ocr_safe: bool = False) -> tuple[str, str]:
    """Return the challenge nonce and the exact string the target must echo.

    ``ocr_safe`` switches the nonce to digits.  The challenge is read off a
    screenshot by a client that is then asked to reverse it, and a fourteen
    character hex string is never reproduced correctly by the recogniser -- so
    the target could answer perfectly and the reply would still be
    unverifiable, which is why an OCR-only client could never reach
    ``AGENT_REPLY_VERIFIED``.  Ten digits survive OCR intact; thirty-three bits
    is far more than a delivery-attribution token needs.
    """
    if ocr_safe:
        alphabet = "0123456789"
        length = 10
    else:
        alphabet = "0123456789ABCDEF"
        length = 14
    nonce = "".join(secrets.choice(alphabet) for _ in range(length))
    while nonce == nonce[::-1]:
        nonce = "".join(secrets.choice(alphabet) for _ in range(length))
    return nonce, "AEP-ACK:" + nonce[::-1]


def _ack_seen(text: str, expected_ack: str, reversed_nonce: str, before: str) -> str:
    """Return how the reply proved itself, or an empty string.

    ``exact`` is the original rule and stays first.  ``reversed-nonce`` exists
    because an OCR transport cannot read the ``AEP-ACK:`` prefix reliably while
    it does read the reversed digits; requiring those digits to be absent from
    the pre-send capture is what keeps "the target echoed the challenge" from
    being confused with "those digits happened to be on screen already".
    """
    if expected_ack and expected_ack in (text or ""):
        return "exact"
    if (reversed_nonce and reversed_nonce in (text or "")
            and reversed_nonce not in (before or "")):
        return "reversed-nonce"
    return ""


def _preinput_receipt_retryable(existing: dict) -> bool:
    """Recognize only receipts that prove the UI was never touched."""
    if not isinstance(existing, dict) or existing.get("task_delivered", False):
        return False
    if existing.get("state") in {
        "NO_WINDOW", "AGENT_BUSY", "ACTIVITY_UNCONFIRMED",
        "URGENT_INTERJECT_UNAVAILABLE",
        "WINDOW_OR_INPUT_AMBIGUOUS", "NO_SAFE_COMPOSER",
        "SESSION_NOT_VERIFIED", "MODEL_NOT_VERIFIED",
        "SESSION_ATTESTATION_REQUIRED",
        "EXECUTOR_TOO_LOW", "ROUTE_REGION_UNUSABLE", "ROUTE_UNSUPPORTED_BY_DRIVER",
        "COMPOSER_NOT_CONFIRMED", "SEND_RECIPE_UNSUPPORTED",
        "SEND_RECIPE_HOLD",
    }:
        return True
    if existing.get("state") != "SEND_UNCERTAIN":
        return False
    report = existing.get("send_report") or {}
    if (report.get("status") == "composer-not-confirmed" and
            not report.get("task_delivered", False)):
        return True
    error = str(existing.get("error", ""))
    return ("COMPOSER_HINT_" in error or
            ("ComposerHints" in error and
             ("绑定参数" in error or "指定了参数" in error or
              "ParameterBindingException" in error)))


def _delivery_parameters(driver: Driver) -> dict:
    """Return named delivery parameters; ``**kwargs`` is not an attestation.

    A recipe is a safety contract, so a driver must explicitly declare it.
    Treating a generic ``**kwargs`` as support would allow a legacy adapter to
    silently discard the recipe and still type into a native conversation.
    """
    import inspect

    try:
        return dict(inspect.signature(driver.deliver).parameters)
    except (TypeError, ValueError):
        return {}


def _deliver(driver: Driver, profile: dict, message: str, event_id: str, *, urgent: bool,
             composer_ratios: tuple[float, float] | None = None,
             expected_surface: dict | None = None,
             send_recipe: dict | None = None) -> dict:
    """Call both new and legacy drivers without turning a legacy driver into a
    false urgent success.  Normal dispatch remains compatible with older
    adapters; urgent interjection requires an adapter that explicitly accepts
    the urgent keyword.

    The same rule covers a located composer: an adapter that cannot take a
    region must say so rather than drop it, because a route that is computed and
    then ignored looks exactly like a route that was never needed.
    """
    parameters = _delivery_parameters(driver)
    supports_urgent = "urgent" in parameters
    supports_region = "composer_ratios" in parameters
    supports_surface = "expected_surface" in parameters
    supports_recipe = "send_recipe" in parameters
    if urgent and not supports_urgent:
        return {"status": "urgent-interject-unsupported", "interruption": False}
    if composer_ratios is not None and not supports_region:
        return {"status": "composer-region-unsupported", "interruption": False}
    if expected_surface is not None and not supports_surface:
        return {"status": "attestation-surface-unsupported", "interruption": False}
    if send_recipe is not None and not supports_recipe:
        return {"status": "send-recipe-unsupported", "interruption": False}
    kwargs: dict = {}
    if supports_urgent:
        kwargs["urgent"] = urgent
    if supports_region and composer_ratios is not None:
        kwargs["composer_ratios"] = composer_ratios
    if supports_surface and expected_surface is not None:
        kwargs["expected_surface"] = expected_surface
    if supports_recipe and send_recipe is not None:
        kwargs["send_recipe"] = send_recipe
    return driver.deliver(profile, message, event_id, **kwargs)


def _evidence_digest(value: dict) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return "sha256:" + sha256(encoded).hexdigest()


def _attest_original_session(
        coordination_root: Path, profile: dict, driver: Driver, *, event_id: str) -> dict:
    """Create and immediately validate a strict, pre-input session proof.

    This is deliberately called *inside* the session lease and desktop lock in
    :func:`_run_impl`.  The returned object is only a permission to enter the
    existing send path; it never sets ``task_delivered`` or ``agent_accepted``.
    """
    attestor = getattr(driver, "attest_original_session", None)
    if not callable(attestor):
        return {"valid": False, "reason": "ATTESTATION_UNSUPPORTED_BY_DRIVER"}
    try:
        probe = attestor(profile)
    except Exception as exc:  # noqa: BLE001 - a failed proof is a pre-input deferral
        return {"valid": False, "reason": "ATTESTATION_PROBE_FAILED",
                "error": str(exc)[:800]}
    if not isinstance(probe, dict) or probe.get("valid") is not True:
        unsafe_probe = probe if isinstance(probe, dict) else {}
        return {"valid": False,
                "reason": str(unsafe_probe.get("reason") or "ATTESTATION_INVALID"),
                "probe": unsafe_probe}

    surface = probe.get("surface")
    evidence = probe.get("evidence")
    if not isinstance(surface, dict) or not isinstance(evidence, dict):
        return {"valid": False, "reason": "ATTESTATION_PROBE_MALFORMED"}

    # Keep a bounded metadata record for later audit, not a full private chat
    # transcript.  Its digest proves precisely the UIA region/markers that the
    # strict proof relied on, while the original conversation stays in its
    # native client and transcript store.
    # A strict proof needs a separately recorded client/session fingerprint.
    # ``None`` means nobody has bound this logical original conversation yet;
    # treating that as a positive match would let a direct ``ui_fallback.run``
    # bypass the same guard used by the commander.  Check before writing any
    # proof artifact so an unregistered direct caller leaves no quasi-valid
    # send record behind.
    try:
        expected_fingerprint = session_fingerprint.observe(
            agent=profile["agent"],
            window={"pid": surface.get("pid"), "title": surface.get("title"),
                    "exe": surface.get("actual_exe")},
            profile=profile,
        )
        identity = session_fingerprint.compare(
            session_fingerprint.read(coordination_root, profile["agent"]),
            expected_fingerprint,
        )
    except (OSError, ValueError, TypeError) as exc:
        return {"valid": False, "reason": "SESSION_FINGERPRINT_REQUIRED",
                "error": str(exc)[:800]}
    if identity.get("match") is not True:
        return {
            "valid": False,
            "reason": ("SESSION_FINGERPRINT_MISMATCH" if identity.get("match") is False
                       else "SESSION_FINGERPRINT_REQUIRED"),
            "identity": identity,
        }

    artifact = {
        "schema": "aep-original-session-attestation-evidence-v1",
        "agent": profile.get("agent", ""),
        "event_id": event_id,
        "surface": surface,
        "probe": probe.get("capture", {}),
        "evidence": {
            key: evidence.get(key)
            for key in ("transcript_source", "marker_scope", "session_marker_seen",
                        "model_marker_seen", "session_switch", "focus_changed",
                        "input_attempted", "input_submitted")
        },
    }
    artifact_path = (Path(coordination_root) / "session_attestation_evidence" /
                     f"{profile['agent']}-{event_id}.json")
    try:
        _atomic(artifact_path, artifact)
        strict_evidence = dict(evidence)
        strict_evidence["capture_sha256"] = _evidence_digest(artifact)
        strict_evidence["evidence_path"] = str(artifact_path)
        payload = session_attestation.build(
            agent=profile["agent"], profile=profile,
            observed_fingerprint=expected_fingerprint, surface=surface,
            evidence=strict_evidence, strict=True,
        )
        session_attestation.write(coordination_root, profile["agent"], payload)
        verdict = session_attestation.validate_stored(
            coordination_root, agent=profile["agent"], profile=profile,
            observed_fingerprint=expected_fingerprint, surface=surface,
            strict=True,
        )
    except (OSError, ValueError, TypeError) as exc:
        return {"valid": False, "reason": "ATTESTATION_PERSISTENCE_FAILED",
                "error": str(exc)[:800], "evidence_path": str(artifact_path)}
    return {
        **verdict,
        "attestation_path": str(session_attestation.path(coordination_root, profile["agent"])),
        "evidence_path": str(artifact_path),
        "surface": surface,
        "identity": identity,
    }


def _window_from(observation: dict) -> vision_grounding.Region | None:
    """The window box the observation was taken against, if it reported one.

    A router cannot convert a 0-999 answer without a denominator, and a ratio
    cannot be computed without a size, so an observation from an older executor
    routes as "no geometry" instead of guessing a resolution.
    """
    size = observation.get("window_size") or {}
    try:
        width, height = int(size["width"]), int(size["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return vision_grounding.Region(x=0, y=0, width=width, height=height)


def _composer_ratios(region: dict | None,
                     window: vision_grounding.Region | None) -> tuple[float, float] | None:
    """Turn a window-relative box into the centre ratios the adapter accepts."""
    if not region or window is None:
        return None
    try:
        x, y = int(region["x"]), int(region["y"])
        width, height = int(region["width"]), int(region["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    ratio_x = (x + width / 2) / window.width
    ratio_y = (y + height / 2) / window.height
    if not (0 < ratio_x < 1 and 0 < ratio_y < 1):
        return None
    return round(ratio_x, 4), round(ratio_y, 4)


def _lease_request_sha256(profile: dict, message: str, event_id: str) -> str:
    """Bind an active UIA lease to exactly the text it is allowed to send."""
    value = {
        "agent": profile.get("agent", ""),
        "session_marker": profile.get("session_marker", ""),
        "event_id": event_id,
        "message": message,
    }
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def session_binding_provider(profile: dict, *, transport_provider: str = "uia",
                             explicit_provider: str = "",
                             explicit_evidence: str = "") -> tuple[str, str]:
    """Resolve a verified canonical session identity separate from transport.

    ``uia`` and a native CLI are transport names, not necessarily chat
    identities.  They may share a fence only after a profile/plan records the
    evidence that they address the same original conversation.
    """
    transport_provider = str(transport_provider).strip()
    provider = str(explicit_provider or profile.get("session_provider") or transport_provider).strip()
    evidence = str(explicit_evidence or profile.get("session_binding_evidence") or "").strip()
    if not provider or "\0" in provider:
        raise ValueError("session_provider must be a nonempty string")
    if provider != transport_provider and not evidence:
        raise ValueError("session_provider alias requires session_binding_evidence")
    return provider, evidence


def run(profile: dict, message: str, *, event_id: str, receipt_path: Path,
        lock_path: Path, driver: Driver, allow_launch: bool = False,
        poll_seconds: float = 1.5, urgent: bool = False,
        grounder=None, reference_region: dict | None = None,
        min_confidence: float = vision_grounding.DEFAULT_MIN_CONFIDENCE,
        session_root: Path | None = None, workspace_id: str | Path = "",
        provider: str = "uia", session_provider: str = "",
        session_binding_evidence: str = "", session_lock_seconds: float = 5.0,
        send_recipe: dict | None = None) -> dict:
    """Run a profiled desktop relay under a stable original-session lease.

    ``desktop-input.lock`` remains necessary because two different windows can
    fight over foreground focus.  It is not sufficient for a single original
    conversation, however: a CLI adapter or a second scheduler can reach that
    same conversation by a different route.  The lease therefore wraps the
    full preflight/send/readback sequence and is keyed by the verified session
    marker rather than the process PID.
    """
    if not EVENT.fullmatch(event_id) or not isinstance(message, str) or not message.strip():
        raise ValueError("event_id and message required")
    receipt_path = Path(receipt_path)
    if session_root is None:
        # A receipt directory is an artifact location, not proof that it is a
        # shared coordination namespace.  The desktop lock is the one required
        # coordination resource on every UIA call, so its parent is the only
        # defensible backward-compatible inference.  It avoids the old bug
        # where two receipt folders silently created two session namespaces.
        coordination_root = Path(lock_path).parent
    else:
        coordination_root = Path(session_root)
    lease_root = session_lease.canonical_root(coordination_root)
    legacy_roots = (coordination_root,) if lease_root != coordination_root else ()
    try:
        binding_provider, binding_evidence = session_binding_provider(
            profile, transport_provider=provider, explicit_provider=session_provider,
            explicit_evidence=session_binding_evidence)
    except ValueError as exc:
        state = {"agent": profile.get("agent", ""), "event_id": event_id,
                 "state": "SESSION_BINDING_REQUIRED", "task_delivered": False,
                 "agent_accepted": False, "error": str(exc)}
        _atomic(receipt_path, state)
        return state
    logical_workspace = workspace_id or profile.get("workspace_id") or str(coordination_root.resolve())
    try:
        binding = session_lease.binding(workspace_id=logical_workspace, provider=binding_provider,
                                        target_agent=str(profile.get("agent", "")),
                                        session_id=str(profile.get("session_marker", "")))
    except ValueError as exc:
        # No UI was touched.  Keep the refusal explicit instead of falling back
        # to a PID or a broad process-name match.
        state = {"agent": profile.get("agent", ""), "event_id": event_id,
                 "state": "SESSION_BINDING_REQUIRED", "task_delivered": False,
                 "agent_accepted": False, "error": str(exc)}
        _atomic(receipt_path, state)
        return state
    request_sha256 = _lease_request_sha256(profile, message, event_id)
    receipt_error = ""
    existing = None
    terminal_receipt: dict | None = None
    if receipt_path.exists():
        try:
            existing = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            receipt_error = "receipt unreadable; inspect original session before retry"
        if not receipt_error and not isinstance(existing, dict):
            receipt_error = "receipt was not a structured object; inspect original session before retry"
        if not receipt_error and not _preinput_receipt_retryable(existing):
            terminal_receipt = existing
    if terminal_receipt is not None:
        # Idempotent replay of the *same* prior uncertain event must return its
        # original receipt, not rewrite or resend it.  We still take the lease
        # to distinguish that case from a different event which owns the chat.
        try:
            with session_lease.acquire(lease_root, binding, timeout=session_lock_seconds,
                                       allow_active=True, legacy_roots=legacy_roots) as lease:
                previous = session_lease.read_state(lease_root, binding,
                                                    legacy_roots=legacy_roots)
                if session_lease.is_active(previous):
                    if previous.get("event_id") == event_id:
                        return terminal_receipt
                    return {"agent": profile.get("agent", ""), "event_id": event_id,
                            "state": "SESSION_UNCERTAIN", "task_delivered": False,
                            "agent_accepted": False,
                            "previous_event_id": previous.get("event_id", ""),
                            "reason": "another route left this original session unresolved"}
                # Older receipts predate the shared lease.  Preserve their
                # result verbatim for the caller, but mirror the only safe
                # state before allowing any later event on this session.
                if terminal_receipt.get("task_delivered") is True:
                    lease.write(event_id=event_id, request_sha256=request_sha256,
                                state="SETTLED", delivery_state="LEGACY_MESSAGE_VISIBLE",
                                receipt_file=str(receipt_path),
                                transport_provider=provider,
                                session_binding_evidence=binding_evidence)
                else:
                    lease.write(event_id=event_id, request_sha256=request_sha256,
                                state="UNCERTAIN", reason="legacy terminal receipt lacks delivery proof",
                                receipt_file=str(receipt_path),
                                transport_provider=provider,
                                session_binding_evidence=binding_evidence)
                return terminal_receipt
        except Exception as exc:
            from agent_evolution_protocol.federation.locking import LockTimeout
            if isinstance(exc, LockTimeout):
                return {"agent": profile.get("agent", ""), "event_id": event_id,
                        "state": "SESSION_BUSY", "task_delivered": False,
                        "agent_accepted": False,
                        "reason": "original session lease is currently held"}
            raise
    try:
        with session_lease.acquire(lease_root, binding, timeout=session_lock_seconds,
                                   legacy_roots=legacy_roots) as lease:
            if receipt_error:
                # Preserve the corrupt receipt for forensic inspection, but
                # make its uncertainty visible to every other compliant route.
                lease.write(event_id=event_id, request_sha256=request_sha256,
                            state="UNCERTAIN", reason=receipt_error,
                            receipt_file=str(receipt_path),
                            transport_provider=provider,
                            session_binding_evidence=binding_evidence)
                return {"agent": profile.get("agent", ""), "event_id": event_id,
                        "state": "SEND_UNCERTAIN", "task_delivered": False,
                        "agent_accepted": False, "error": receipt_error,
                        "session_lease": {"binding": binding,
                                          "lease_root": str(lease_root),
                                          "state_file": str(lease.state_file)}}
            try:
                return _run_impl(
                    profile, message, event_id=event_id, receipt_path=receipt_path,
                    lock_path=lock_path, driver=driver, allow_launch=allow_launch,
                    poll_seconds=poll_seconds, urgent=urgent, grounder=grounder,
                    reference_region=reference_region, min_confidence=min_confidence,
                    lease=lease, lease_request_sha256=request_sha256,
                    lease_root=lease_root, transport_provider=provider,
                    session_binding_evidence=binding_evidence,
                    coordination_root=coordination_root, send_recipe=send_recipe,
                )
            except BaseException:
                # If the relay had already crossed into an active write/readback
                # phase, a crash cannot be treated as a clean pre-input retry.
                if lease.last_state in session_lease.ACTIVE_STATES:
                    lease.write(event_id=event_id, request_sha256=request_sha256,
                                state="UNCERTAIN",
                                error="desktop relay interrupted; inspect original session",
                                transport_provider=provider,
                                session_binding_evidence=binding_evidence)
                raise
    except session_lease.SessionLeaseBlocked as exc:
        previous = exc.previous
        state = {"agent": profile.get("agent", ""), "event_id": event_id,
                 "state": "SESSION_UNCERTAIN", "task_delivered": False,
                 "agent_accepted": False,
                 "previous_event_id": previous.get("event_id", ""),
                 "reason": "another route left this original session unresolved"}
        _atomic(receipt_path, state)
        return state
    except Exception as exc:
        # Lock contention is proven pre-input.  The same event remains
        # retryable after the current owner settles, so do not manufacture an
        # uncertain-send receipt here.
        from agent_evolution_protocol.federation.locking import LockTimeout
        if isinstance(exc, LockTimeout):
            state = {"agent": profile.get("agent", ""), "event_id": event_id,
                     "state": "SESSION_BUSY", "task_delivered": False,
                     "agent_accepted": False,
                     "reason": "original session lease is currently held"}
            _atomic(receipt_path, state)
            return state
        raise


def _run_impl(profile: dict, message: str, *, event_id: str, receipt_path: Path,
        lock_path: Path, driver: Driver, allow_launch: bool = False,
        poll_seconds: float = 1.5, urgent: bool = False,
        grounder=None, reference_region: dict | None = None,
        min_confidence: float = vision_grounding.DEFAULT_MIN_CONFIDENCE,
        lease: session_lease.SessionLease | None = None,
        lease_request_sha256: str = "", lease_root: Path | None = None,
        transport_provider: str = "uia", session_binding_evidence: str = "",
        coordination_root: Path | None = None, send_recipe: dict | None = None) -> dict:
    if not EVENT.fullmatch(event_id) or not message.strip():
        raise ValueError("event_id and message required")
    if poll_seconds < 0.1:
        raise ValueError("poll interval too short")
    receipt_path = Path(receipt_path)
    if receipt_path.exists():
        existing = json.loads(receipt_path.read_text(encoding="utf-8"))
        # A pre-input readiness result is deliberately retryable after the
        # target becomes ready.  No composer write or send control was
        # attempted in these states, so reusing the same event ID cannot
        # duplicate a user-visible message.  All post-input/uncertain states
        # remain terminal and retain the original receipt for auditability.
        if not _preinput_receipt_retryable(existing):
            return existing
    with _desktop_lock(Path(lock_path)):
        if receipt_path.exists():
            existing = json.loads(receipt_path.read_text(encoding="utf-8"))
            if not _preinput_receipt_retryable(existing):
                return existing
        state = {"agent": profile["agent"], "event_id": event_id, "state": "PREFLIGHT",
                 "at": _utc(), "task_delivered": False, "agent_accepted": False}
        if lease is not None:
            state["session_lease"] = {"binding": lease.binding,
                                      "lease_root": str(lease_root or lease.root),
                                      "state_file": str(lease.state_file),
                                      "transport_provider": transport_provider,
                                      "session_binding_evidence": session_binding_evidence}
        if send_recipe is not None and "send_recipe" not in _delivery_parameters(driver):
            # This is intentionally before ``observe`` and the irreversible
            # lease boundary: the caller asked for a calibrated recipe, and a
            # driver that cannot carry it must not inspect, focus, type, or
            # click as if no recipe had been supplied.
            state.update(state="SEND_RECIPE_UNSUPPORTED",
                         reason="driver does not declare a named send_recipe parameter")
            _atomic(receipt_path, state)
            return state
        observation = driver.observe(profile)
        if observation.get("status") == "NO_WINDOW":
            if not allow_launch:
                state.update(state="NO_WINDOW", reason="launch not authorised")
                _atomic(receipt_path, state)
                return state
            driver.launch(profile)
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                time.sleep(0.5)
                observation = driver.observe(profile)
                if observation.get("status") != "NO_WINDOW":
                    break
            if observation.get("status") == "NO_WINDOW":
                state.update(state="LAUNCH_UNVERIFIED", reason="no unique window appeared")
                _atomic(receipt_path, state)
                return state
            state["launched"] = True
        # Refuse before spending the attempt, not after.  This runs before the
        # busy/readiness checks on purpose: when the executor cannot drive the
        # window at all, "busy, wait for ready" is an answer that can never
        # become true, and a supervisor polling on it would wait forever.
        blocked = drivability_block(observation)
        if blocked:
            state.update(state="EXECUTOR_TOO_LOW",
                         pid=observation.get("pid"),
                         reason="UIPI refuses input from a lower integrity level, so nothing was typed",
                         hint=observation.get("hint", ""), **blocked)
            _atomic(receipt_path, state)
            return state
        # Bind the original conversation *before* considering readiness.  The
        # old ordering asked whether whichever chat happened to be foreground
        # was ready, then attempted session selection much later.  That made a
        # stale/wrong foreground conversation able to defer an order forever
        # and, worse, made its busy indicator look like evidence about the
        # intended conversation.  For the non-strict legacy route, capture,
        # select only a unique profiled marker when necessary, then refresh the
        # observation from that selected surface.  Strict routes do their
        # bounded-tree attestation below and never use this broad fallback.
        preflight_capture = ""
        if not profile.get("require_strict_session_attestation"):
            preflight_capture = driver.capture(profile)
            if not _evidence_present(preflight_capture, profile["session_marker"],
                                     profile.get("session_evidence_markers", [])):
                selected = driver.select_session(profile)
                state["session_selection"] = selected
                preflight_capture = driver.capture(profile)
            if not _evidence_present(preflight_capture, profile["session_marker"],
                                     profile.get("session_evidence_markers", [])):
                state.update(state="SESSION_NOT_VERIFIED",
                             session_marker=profile["session_marker"],
                             session_evidence_markers=list(profile.get("session_evidence_markers", [])),
                             session_marker_present=bool(profile["session_marker"] in preflight_capture),
                             captured_chars=len(preflight_capture))
                _atomic(receipt_path, state)
                return state
            # Session selection can change both active chat and readiness.
            # Re-read it instead of applying the old chat's activity state.
            observation = driver.observe(profile)
            blocked = drivability_block(observation)
            if blocked:
                state.update(state="EXECUTOR_TOO_LOW", pid=observation.get("pid"),
                             reason="UIPI refuses input from a lower integrity level, so nothing was typed",
                             hint=observation.get("hint", ""), **blocked)
                _atomic(receipt_path, state)
                return state

        # A visible window is not necessarily ready for another task.  In
        # particular, Qoder/WorkBuddy can keep the composer visible while a
        # tool run is still active.  Never type over that run: defer and let
        # the supervisor resume only after a later readiness observation.
        activity = str(observation.get("activity_state", "")).lower()
        if activity == "busy":
            interject = (observation.get("interject_evidence") or
                         (observation.get("activity_evidence") or {}).get("interject_evidence") or {})
            if not urgent:
                state.update(state="AGENT_BUSY", reason="target reports an active generation/tool run",
                             activity=observation.get("activity_evidence", {}))
                _atomic(receipt_path, state)
                return state
            if not profile.get("allow_busy_interject"):
                state.update(state="URGENT_INTERJECT_UNAVAILABLE",
                             reason="profile has not enabled a non-interrupting interject action",
                             activity=observation.get("activity_evidence", {}),
                             interject=interject)
                _atomic(receipt_path, state)
                return state
            # "interrupt_only" is the hard refusal: the only affordance on
            # screen is Stop, so the sole way to get a word in is to kill the
            # run.  That is never what an urgent note means.
            if interject.get("interrupt_only"):
                state.update(state="URGENT_INTERJECT_UNAVAILABLE",
                             reason="the only affordance on screen is a stop control",
                             activity=observation.get("activity_evidence", {}),
                             interject=interject)
                _atomic(receipt_path, state)
                return state
            # "ready" means the interject control is visible right now.  On
            # Qoder CN 0.5.3 it cannot be: measured 2026-11-05, the 插话
            # Button (1990,1618 78x30) does not exist until a message has been
            # queued into the live run, and appears only after the send turns
            # 发送消息 into 停止生成.  So a client whose profile *claims* that
            # behaviour (interject_after_send) is allowed to proceed on "the
            # send will make it appear"; the adapter then promotes after the
            # send and reports whether that worked.  Requiring "ready" up front
            # was a gate that could never pass.
            #
            # Both halves are needed: the adapter's observation says the client
            # is busy and the profiled control is not on screen, and the
            # profile says this client shows it late.  A profile that merely
            # guesses a hint therefore still cannot get through.
            late_control = bool(profile.get("interject_after_send")
                                and interject.get("appears_after_send"))
            if not interject.get("ready") and not late_control:
                state.update(state="URGENT_INTERJECT_UNAVAILABLE",
                             reason="no interject control was observed and none is expected after the send",
                             activity=observation.get("activity_evidence", {}),
                             interject=interject)
                _atomic(receipt_path, state)
                return state
        if (profile.get("require_activity_ready") and
                activity not in {"ready"}):
            state.update(state="ACTIVITY_UNCONFIRMED",
                         reason="target readiness was not independently observed",
                         activity=observation.get("activity_evidence", {}))
            _atomic(receipt_path, state)
            return state
        pid = observation.get("pid")
        if not pid:
            state.update(state="WINDOW_OR_INPUT_AMBIGUOUS", route_reason="NO_PID")
            _atomic(receipt_path, state)
            return state
        # Which leg located the input, and what it would take to use it.  This
        # runs for every attempt, including the ones UIA settles, because a
        # receipt that only records the interesting cases cannot answer "did we
        # ask a model here?" after the fact.
        window = _window_from(observation)
        route = input_routing.resolve_target(
            observation, window=window, grounder=grounder,
            reference=vision_grounding.Region(**reference_region) if reference_region else None,
            min_confidence=min_confidence)
        state["route"] = route
        if (profile["transport"] == "uia" and route["locate_source"] != "uia"
                and not profile.get("require_strict_session_attestation")):
            # The uia transport types through a control UIA itself identified.
            # A region from a model or a profile cannot be handed to
            # ValuePattern, and the only alternative the adapter offers is a
            # blind paste into whatever has focus -- which is why the located
            # box is recorded here instead of acted on.  A strict profile is
            # the exception: its calibrated composer region is the bounded
            # identification, and the attestation re-probes that exact region
            # after focus.  A whole-tree second editable control (Chromium's
            # webview Document) therefore must not veto the bounded route.
            ambiguous = bool(observation.get("input_ambiguous")) or bool(observation.get("input_found"))
            state.update(state="WINDOW_OR_INPUT_AMBIGUOUS" if ambiguous else "NO_SAFE_COMPOSER",
                         located_by=route["locate_source"],
                         located_region=route["region"],
                         route_reason=route["reason"] or "TRANSPORT_CANNOT_USE_LOCATED_REGION")
            _atomic(receipt_path, state)
            return state
        if profile.get("require_strict_session_attestation"):
            state["route_gate"] = "strict-bounded-region"
        state["pid"] = pid
        strict_attestation = None
        if profile.get("require_strict_session_attestation"):
            # Do not first perform the legacy whole-window/sidebar lookup: its
            # "first matching text" selection is exactly what a strict proof
            # replaces.  The bound driver probe, persistence, validation and
            # subsequent send all remain inside this lease + desktop lock.
            proof_root = (Path(coordination_root) if coordination_root is not None
                          else (Path(lease_root).parent if lease_root is not None
                                else Path(lock_path).parent))
            if profile.get("prefer_uia3"):
                # A strictly bounded UIA3 route is not admitted solely because
                # its JSON says so.  Its exact calibration artifact must still
                # exist, validate, reference this profile and match the current
                # base policy.  Import lazily to avoid the calibration module's
                # profile-schema dependency becoming an import cycle.
                from agent_evolution_protocol.coordination import client_route_calibration
                route_calibration = client_route_calibration.validate_profile_reference(
                    proof_root, profile)
                state["route_calibration"] = {
                    key: route_calibration.get(key)
                    for key in ("valid", "required", "reason", "id", "digest", "path")
                    if route_calibration.get(key) not in (None, "")
                }
                if route_calibration.get("valid") is not True:
                    state.update(state="SESSION_ATTESTATION_REQUIRED",
                                 reason=str(route_calibration.get("reason") or
                                            "CALIBRATION_REFERENCE_INVALID"))
                    _atomic(receipt_path, state)
                    return state
            strict_attestation = _attest_original_session(
                proof_root, profile, driver, event_id=event_id)
            state["session_attestation"] = {
                key: strict_attestation.get(key)
                for key in ("valid", "reason", "delivery_proven", "attestation_path",
                            "evidence_path", "surface", "identity", "error")
                if strict_attestation.get(key) not in (None, "")
            }
            if strict_attestation.get("valid") is not True:
                state.update(state="SESSION_ATTESTATION_REQUIRED",
                             reason=str(strict_attestation.get("reason") or
                                        "ATTESTATION_INVALID"))
                _atomic(receipt_path, state)
                return state
            # This read is only a nonce/replay check.  It does not authorise
            # input; that authorization came from the bounded-region proof.
            before = driver.capture(profile)
        else:
            # The non-strict route selected and verified the target before the
            # readiness gate above.  Reuse that exact capture for replay/model
            # checks; it avoids consulting a different conversation later in
            # the same delivery attempt.
            before = preflight_capture
            # A client that stops rendering a model label cannot be required to
            # render one.  Forcing the profile to carry some other string that
            # happens to be on screen would be a fabricated proof, not a
            # verification, and an empty marker is not the answer either:
            # ``_evidence_present`` returns False when there is nothing to look
            # for, so "no label" and "wrong window" collapse into the same
            # permanent failure.  Measured 2026-12-14 on Qoder 0.6.9: its Qbot
            # panel shows no model name anywhere, and every delivery to it died
            # at MODEL_NOT_VERIFIED forever with no way to pass honestly.
            #
            # The waiver is therefore explicit, per-profile, and recorded on
            # every receipt: "not checked" must never be readable as "checked
            # and passed".  Strict attestation deliberately does not honour it --
            # a profile that needs a bounded proof still has to produce one.
            if str(profile.get("model_check") or "").strip().lower() == "not_applicable":
                state["model_check"] = "not_applicable"
                state["model_check_reason"] = str(profile.get("model_check_reason") or "").strip()
                state["model_marker"] = str(profile.get("model_marker") or "")
            elif not _evidence_present(before, profile["model_marker"],
                                       profile.get("model_evidence_markers", [])):
                # Record what was looked for, for the same reason the session branch
                # does: "the label is not on screen" and "the capture came back
                # empty because it read another window" are different faults, and
                # without the numbers the receipt cannot tell them apart.  Measured
                # 2026-11-02: a dispatch deferred here while the model selector was
                # plainly visible, and the receipt carried no evidence at all.
                state.update(state="MODEL_NOT_VERIFIED",
                             model_marker=profile["model_marker"],
                             model_evidence_markers=list(profile.get("model_evidence_markers", [])),
                             model_marker_present=bool(profile["model_marker"] in before),
                             evidence_present={marker: (marker in before)
                                               for marker in profile.get("model_evidence_markers", [])},
                             captured_chars=len(before))
                _atomic(receipt_path, state)
                return state
        nonce, expected_ack = _challenge(ocr_safe=profile.get("transport") == "ocr")
        if event_id in before or expected_ack in before:
            state.update(state="NONCE_OR_EVENT_ALREADY_VISIBLE")
            _atomic(receipt_path, state)
            return state
        outgoing = (f"{message.rstrip()}\n\n事件 ID：{event_id}。请在回复中单独写 AEP-ACK:"
                    f" 后紧跟校验串 {nonce} 的倒序字符，然后写你的结论和下一步。"
                    "不要在回复前切换会话或模型。")
        if urgent:
            outgoing = ("【紧急插话｜保持当前任务继续运行】\n" + outgoing +
                        "\n这是非中断插话；不要点击停止、取消或中止。")
        # A located region is only usable where the transport can act on one.
        # The OCR compose path accepts a bounded, profiled geometry fallback and
        # still verifies the paste before clicking send; the uia path has no
        # such mode, which is why it deferred above instead of pasting blind.
        composer_ratios = None
        if strict_attestation is None and route["locate_source"] in {"vision", "geometry"}:
            composer_ratios = _composer_ratios(route.get("region"), window)
            if composer_ratios is None:
                state.update(state="ROUTE_REGION_UNUSABLE",
                             located_by=route["locate_source"],
                             located_region=route.get("region"),
                             route_reason="NO_USABLE_RATIO")
                _atomic(receipt_path, state)
                return state
            state["composer_ratios"] = list(composer_ratios)
            state["located_by"] = route["locate_source"]
        if strict_attestation is not None:
            # Refuse before recording an irreversible send boundary when the
            # chosen driver cannot carry the native surface proof into its own
            # write operation.  This is a capability mismatch, not a send.
            import inspect
            try:
                supports_surface = "expected_surface" in inspect.signature(driver.deliver).parameters
            except (TypeError, ValueError):
                supports_surface = False
            if not supports_surface:
                state.update(state="SESSION_ATTESTATION_REQUIRED",
                             reason="ATTESTATION_SURFACE_BINDING_UNSUPPORTED")
                _atomic(receipt_path, state)
                return state
        state.update(state="SEND_ATTEMPTED", session_marker=profile["session_marker"],
                     model_marker=profile["model_marker"], challenge=nonce,
                     expected_ack=expected_ack, outgoing_chars=len(outgoing))
        if lease is not None:
            # This is the irreversible boundary.  If this process now dies,
            # later routes must inspect the native chat rather than retype a
            # superficially identical task.
            lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                        state="SENDING", receipt_file=str(receipt_path),
                        transport_provider=transport_provider,
                        session_binding_evidence=session_binding_evidence)
        # Persist before touching the UI: after a crash, a retry may not send again.
        _atomic(receipt_path, state)
        try:
            sent = _deliver(driver, profile, outgoing, event_id, urgent=urgent,
                            composer_ratios=composer_ratios,
                            expected_surface=(strict_attestation or {}).get("surface"),
                            send_recipe=send_recipe)
        except Exception as exc:  # noqa: BLE001
            state.update(state="SEND_UNCERTAIN", error=str(exc)[:800])
            if lease is not None:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="UNCERTAIN", reason="desktop adapter raised during send",
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            _atomic(receipt_path, state)
            return state
        state["send_report"] = sent
        if sent.get("status") == "send-recipe-unsupported":
            # Defensive duplicate of the preflight check in case a dynamic
            # driver changes its advertised signature between preflight and
            # the call.  No message has been submitted on this path.
            state.update(state="SEND_RECIPE_UNSUPPORTED",
                         reason="driver rejected the supplied send recipe")
            if lease is not None:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="PROVEN_NOT_SENT", receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            _atomic(receipt_path, state)
            return state
        if sent.get("status") == "send-recipe-hold":
            # The calibrated control could not be re-attested on the exact
            # live surface, or it was no longer actionable.  No send control
            # was invoked, so this stays a proven pre-input hold: the text may
            # sit in the composer, but nothing can have reached the target.
            state.update(state="SEND_RECIPE_HOLD",
                         reason=str(sent.get("reason") or "SEND_RECIPE_NOT_ATTESTED"),
                         send_report=sent)
            if lease is not None:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="PROVEN_NOT_SENT", receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            _atomic(receipt_path, state)
            return state
        if sent.get("status") == "composer-not-confirmed":
            # The adapter refuses to press Enter when it cannot see the message
            # in the window, so this is a *proven* pre-input failure: nothing
            # was submitted and the same event id can be retried.  It used to
            # fall through to SEND_UNCERTAIN, whose name says the opposite, and
            # the order then ceased and waited for a human who was not there.
            state.update(state="COMPOSER_NOT_CONFIRMED",
                         reason="the message never appeared in the window; nothing was submitted",
                         send_report=sent)
            if lease is not None:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="PROVEN_NOT_SENT", receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            _atomic(receipt_path, state)
            return state
        if sent.get("status") == "composer-region-unsupported":
            # The router located the composer and the driver cannot use it.
            # Nothing was typed, so this is a retryable deferral rather than an
            # uncertain send -- but it is not a success either.
            state.update(state="ROUTE_UNSUPPORTED_BY_DRIVER",
                         reason="the driver cannot type into a located region; nothing was sent",
                         located_by=route["locate_source"])
            if lease is not None:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="PROVEN_NOT_SENT", receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            _atomic(receipt_path, state)
            return state
        if sent.get("status") in {"attestation-surface-unsupported", "attestation-surface-changed"}:
            # The strict probe succeeded but this sender cannot bind its
            # eventual write to that exact native surface.  That is still a
            # proven pre-input refusal, never a partially sent message.
            state.update(state="SESSION_ATTESTATION_REQUIRED",
                         reason=("ATTESTATION_SURFACE_CHANGED" if sent.get("status") ==
                                 "attestation-surface-changed" else
                                 "ATTESTATION_SURFACE_BINDING_UNSUPPORTED"),
                         send_report=sent)
            if lease is not None:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="PROVEN_NOT_SENT", receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            _atomic(receipt_path, state)
            return state
        accepted_statuses = {"message-visible", "submitted-unconfirmed"}
        if urgent:
            accepted_statuses |= {"urgent-interject-visible", "urgent-interject-submitted"}
            # A promotion that was attempted and failed must not read as a
            # success.  These two codes are the adapter saying the message is
            # queued and the live turn has not been told about it, which is
            # exactly the case a duplicate-send decision must not mistake for
            # "delivered and read".
            failed_actions = {"interject-control-not-found", "send-not-confirmed"}
            action = str(sent.get("interject_action") or "")
            promoted = bool(sent.get("interject_promoted")) or (
                bool(action) and action not in failed_actions)
            if sent.get("interruption", False) or not promoted:
                state.update(state="URGENT_INTERJECT_UNCERTAIN",
                             reason="send receipt did not prove a non-interrupting interject action",
                             send_report=sent)
                if lease is not None:
                    lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                                state="UNCERTAIN", reason="urgent interject receipt unresolved",
                                transport_provider=transport_provider,
                                session_binding_evidence=session_binding_evidence)
                _atomic(receipt_path, state)
                return state
        if sent.get("status") not in accepted_statuses:
            state.update(state="SEND_UNCERTAIN")
            if lease is not None:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="UNCERTAIN", reason="adapter returned an unclassified send state",
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            _atomic(receipt_path, state)
            return state
        if send_recipe is not None and lease is not None:
            # The driver proves which primitive it executed on which surface;
            # the relay proves for which original message, event and lease.
            # Only a complete, matching execution receipt becomes the one
            # durable ``send_action`` record the acceptance envelope validates.
            evidence = sent.get("send_action_evidence")
            recipe_mechanism = str(send_recipe.get("mechanism") or "")
            recipe_sha = str(send_recipe.get("recipe_sha256") or "")
            if (recipe_mechanism in {"uia-button", "explicit-enter"} and recipe_sha
                    and isinstance(evidence, dict) and evidence.get("executed") is True
                    and not isinstance(evidence.get("action_count"), bool)
                    and evidence.get("action_count") == 1
                    and evidence.get("mechanism") == recipe_mechanism
                    and evidence.get("recipe_sha256") == recipe_sha
                    and str(evidence.get("pre_surface_sha256") or "")
                    and str(evidence.get("post_surface_sha256") or "")):
                state["send_action"] = {
                    "schema": "aep-send-action-execution-v1",
                    "executed": True,
                    "input_submitted": True,
                    "action_count": 1,
                    "mechanism": recipe_mechanism,
                    "message_sha256": "sha256:" + sha256(message.encode("utf-8")).hexdigest(),
                    "recipe_sha256": recipe_sha,
                    "pre_surface_sha256": evidence["pre_surface_sha256"],
                    "post_surface_sha256": evidence["post_surface_sha256"],
                    "event_id": event_id,
                    "workspace_id": str(lease.binding.get("workspace_id") or ""),
                    "lease_binding_sha256": "sha256:" + session_lease.digest(lease.binding),
                }
        # A visible message is delivered whether or not the reply arrives.
        # Leaving task_delivered at its initial False made a delivered message
        # read as undelivered, which is the same false negative that invites a
        # duplicate send.  Acceptance stays separate: only the target's own
        # token sets agent_accepted.
        state["task_delivered"] = sent.get("task_delivered") is True
        state["state"] = "WAITING_REPLY"
        if lease is not None:
            lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                        state="WAITING_REPLY", task_delivered=state["task_delivered"],
                        receipt_file=str(receipt_path),
                        transport_provider=transport_provider,
                        session_binding_evidence=session_binding_evidence)
        _atomic(receipt_path, state)
        deadline = time.monotonic() + profile["reply_timeout_seconds"]
        while time.monotonic() < deadline:
            time.sleep(poll_seconds)
            current = driver.observe(profile)
            if current.get("pid") != pid:
                state.update(state="SESSION_WINDOW_CHANGED")
                break
            text = driver.capture(profile)
            if not _evidence_present(text, profile["session_marker"],
                                     profile.get("session_evidence_markers", [])):
                state.update(state="SESSION_CHANGED")
                break
            if not _evidence_present(text, profile["model_marker"],
                                     profile.get("model_evidence_markers", [])):
                state.update(state="MODEL_CHANGED")
                break
            evidence = _ack_seen(text, expected_ack, nonce[::-1], before)
            if evidence:
                anchor = expected_ack if evidence == "exact" else nonce[::-1]
                state.update(state="AGENT_REPLY_VERIFIED", task_delivered=True,
                             agent_accepted=True, ack_evidence=evidence,
                             reply_excerpt=text[text.index(anchor):][-4000:],
                             replied_at=_utc())
                break
        else:
            # The old name was REPLY_TIMEOUT_UNCERTAIN, which mixed up two
            # claims: whether the message arrived and whether the target
            # answered.  The state now names only the certain fact -- no reply
            # arrived in time -- and leaves the delivery claim to
            # task_delivered, which the send receipt already proved.
            state.update(state="NO_REPLY_WITHIN_TIMEOUT")
        if lease is not None:
            if state["state"] == "AGENT_REPLY_VERIFIED":
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="SETTLED", delivery_state="AGENT_ACK",
                            receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            elif state["state"] == "NO_REPLY_WITHIN_TIMEOUT" and state.get("task_delivered") is True:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="SETTLED", delivery_state="MESSAGE_VISIBLE_NO_ACK",
                            receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
            else:
                lease.write(event_id=event_id, request_sha256=lease_request_sha256,
                            state="UNCERTAIN", reason=state["state"],
                            receipt_file=str(receipt_path),
                            transport_provider=transport_provider,
                            session_binding_evidence=session_binding_evidence)
        _atomic(receipt_path, state)
        return state


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--message-file", type=Path, required=True)
    parser.add_argument("--event-id", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--lock", type=Path, default=Path.cwd() / "coordination" / "desktop-input.lock")
    parser.add_argument("--session-root", type=Path,
                        help="shared coordination root for durable original-session leases")
    parser.add_argument("--workspace-id",
                        help="stable logical workspace identity shared by every route to this chat")
    parser.add_argument("--session-provider",
                        help="verified canonical provider for this original session; may differ from UIA")
    parser.add_argument("--session-binding-evidence",
                        help="evidence for --session-provider when it differs from UIA")
    parser.add_argument("--allow-launch", action="store_true")
    parser.add_argument("--urgent-interject", action="store_true",
                        help="use a profiled non-interrupting interject action while the agent is busy")
    parser.add_argument("--route-endpoint",
                        help="grounding service base URL; the router only consults it when UIA is not decisive")
    parser.add_argument("--route-provider", default="mage_vl_cowork")
    parser.add_argument("--route-reference",
                        help="x,y,width,height of a configured composer region, used only as the last resort")
    parser.add_argument("--route-min-confidence", type=float,
                        default=vision_grounding.DEFAULT_MIN_CONFIDENCE)
    args = parser.parse_args()
    try:
        profile = load_profile(args.profile)
        message = args.message_file.read_text(encoding="utf-8")
        grounder = None
        if args.route_endpoint:
            grounder = vision_grounding.HttpGrounder(args.route_endpoint,
                                                     provider_id=args.route_provider)
        reference = None
        if args.route_reference:
            parts = [int(part) for part in args.route_reference.split(",")]
            if len(parts) != 4:
                raise ValueError("--route-reference needs x,y,width,height")
            reference = dict(zip(("x", "y", "width", "height"), parts))
        from agent_evolution_protocol.coordination import uia3
        output = run(profile, message, event_id=args.event_id, receipt_path=args.receipt,
                     lock_path=args.lock, driver=uia3.driver_for(profile),
                     allow_launch=args.allow_launch,
                     urgent=args.urgent_interject, grounder=grounder,
                     reference_region=reference,
                     min_confidence=args.route_min_confidence,
                     session_root=args.session_root,
                     workspace_id=args.workspace_id or "",
                     session_provider=args.session_provider or "",
                     session_binding_evidence=args.session_binding_evidence or "")
        if output["state"] == "AGENT_REPLY_VERIFIED":
            from .presence import signal
            signal(args.lock.parent, agent=profile["agent"], state="online",
                   source="verified_ui_reply", session_id=profile["session_marker"])
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0 if output["state"] == "AGENT_REPLY_VERIFIED" else 2
    except (ValueError, OSError, RelayError) as exc:
        parser.error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
