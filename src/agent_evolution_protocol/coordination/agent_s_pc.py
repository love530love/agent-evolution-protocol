"""Conservative adapter for Agent S's bundled Windows PcTools helper.

The helper is useful because it exposes Windows UI Automation through a
PowerShell 7 script, but it is not an AEP-native transport: it has no
workspace binding, original-session proof, send receipt, ACK or result
readback. This module therefore begins with install inspection and a single
read-only apps probe. It deliberately does not call focus, tree, click, type,
key, open or screenshot.

The intended integration order is:

1. inspect the installed bundle;
2. explicitly run the read-only apps probe;
3. bind a target's session through AEP's existing calibration and lease gates;
4. only then add a separately reviewed, replay-safe action recipe.

An APPS_OBSERVED result is evidence that the helper listed windows. It is not
evidence that a particular conversation was located or that a message was sent.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any
from uuid import uuid4


SCHEMA = "aep-agent-s-pctools-v1"
BACKEND_PIN_SCHEMA = "aep-desktop-backend-pin-v1"
BACKEND_PIN_DIRECTORY = "desktop_backend_pins"
READ_ONLY_VERB = "apps"
MAX_WINDOW_LINES = 200
MAX_DIAGNOSTIC = 1000
_DIGEST = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$", re.IGNORECASE)
_PIN_ID = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")


def _short(value: object, *, limit: int = MAX_DIAGNOSTIC) -> str:
    return str(value or "").replace("\x00", "")[:limit]


def _file_record(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False}
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return {
        "present": True,
        "bytes": path.stat().st_size,
        "sha256": "sha256:" + digest.hexdigest(),
    }


def _normalise_digest(value: str) -> str:
    match = _DIGEST.fullmatch(str(value or "").strip())
    if match is None:
        raise ValueError("script_sha256 must be a SHA-256 digest")
    return "sha256:" + match.group(1).casefold()


def _digest_bytes(value: bytes) -> str:
    return "sha256:" + sha256(value).hexdigest()


def _canonical_digest(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return _digest_bytes(payload.encode("utf-8"))


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bundle_root(value: str | Path) -> Path:
    return Path(value).expanduser().resolve(strict=False)


def _normalise_pin_id(value: str) -> str:
    candidate = str(value or "").strip()
    if _PIN_ID.fullmatch(candidate) is None:
        raise ValueError("pin_id must start with a letter and contain only letters, digits, '.', '_' or '-'")
    return candidate


def _pin_path(coord_root: str | Path, pin_id: str) -> Path:
    return Path(coord_root).expanduser().resolve(strict=False) / BACKEND_PIN_DIRECTORY / (
        _normalise_pin_id(pin_id) + ".json")


def _pin_view(record: dict[str, Any]) -> dict[str, Any]:
    """Return the non-secret identity fields that a receipt may expose."""
    return {
        "pin_id": record["pin_id"],
        "backend": record["backend"],
        "bundle_root": record["bundle_root"],
        "executable_sha256": record["executable_sha256"],
        "script_sha256": record["script_sha256"],
        "allowed_verbs": list(record["allowed_verbs"]),
        "pin_sha256": record["pin_sha256"],
    }


def _validate_pin(value: object, *, pin_id: str | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("desktop backend pin must be an object")
    required = (
        "schema", "pin_id", "backend", "created_at", "bundle_root",
        "executable_sha256", "script_sha256", "allowed_verbs", "read_only",
        "pin_sha256",
    )
    missing = [key for key in required if key not in value]
    if missing:
        raise ValueError("desktop backend pin missing: " + ", ".join(missing))
    record = dict(value)
    if record["schema"] != BACKEND_PIN_SCHEMA:
        raise ValueError("desktop backend pin schema is not supported")
    if _normalise_pin_id(record["pin_id"]) != record["pin_id"]:
        raise ValueError("desktop backend pin id is not canonical")
    if pin_id is not None and record["pin_id"] != _normalise_pin_id(pin_id):
        raise ValueError("desktop backend pin id does not match the requested pin")
    if record["backend"] != "agent-s-pctools":
        raise ValueError("desktop backend pin backend is not agent-s-pctools")
    if not isinstance(record["bundle_root"], str) or not record["bundle_root"].strip():
        raise ValueError("desktop backend pin bundle_root is invalid")
    record["executable_sha256"] = _normalise_digest(record["executable_sha256"])
    record["script_sha256"] = _normalise_digest(record["script_sha256"])
    if record["allowed_verbs"] != [READ_ONLY_VERB] or record["read_only"] is not True:
        raise ValueError("desktop backend pin must allow exactly the read-only apps verb")
    actual = record.pop("pin_sha256")
    expected = _canonical_digest(record)
    if _normalise_digest(actual) != expected:
        raise ValueError("desktop backend pin digest mismatch")
    record["pin_sha256"] = expected
    return record


def _load_pin(coord_root: str | Path, pin_id: str) -> dict[str, Any]:
    path = _pin_path(coord_root, pin_id)
    try:
        raw = path.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"desktop backend pin is unreadable: {_short(exc)}") from exc
    return _validate_pin(value, pin_id=pin_id)


def _publish_new_pin(path: Path, record: dict[str, Any]) -> bool:
    """Atomically publish a new immutable pin without overwriting another pin."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial-" + uuid4().hex)
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    finally:
        temporary.unlink(missing_ok=True)


def pin_backend(coord_root: str | Path, *, pin_id: str, bundle_root: str | Path) -> dict[str, Any]:
    """Persist one immutable, audit-visible pin for the read-only Agent S helper.

    A pin records exact bundle and script digests.  It prevents a resident
    caller from accepting an arbitrary ``--agent-s-root`` plus caller-supplied
    digest at execution time.  It is local integrity evidence, not a digital
    signature or a permission grant for desktop input.
    """
    normalized_id = _normalise_pin_id(pin_id)
    inspection = inspect_install(bundle_root)
    base: dict[str, Any] = {
        "schema": BACKEND_PIN_SCHEMA,
        "pin_id": normalized_id,
        "probe_process_started": False,
        "desktop_input_performed": False,
        "desktop_focus_changed": False,
        "message_visible": False,
        "agent_ack": False,
        "task_result_readback": False,
        "delivery_verified": False,
    }
    if inspection["status"] != "READY_FOR_READONLY_PROBE":
        base.update(status="PIN_REJECTED", reason="BACKEND_STATIC_INSPECTION_REQUIRED",
                    inspection=inspection)
        return base
    files = inspection["files"]
    record: dict[str, Any] = {
        "schema": BACKEND_PIN_SCHEMA,
        "pin_id": normalized_id,
        "backend": "agent-s-pctools",
        "created_at": _utc(),
        "bundle_root": inspection["root"],
        "executable_sha256": files["AgentS.Windows.exe"]["sha256"],
        "script_sha256": inspection["script_sha256"],
        "allowed_verbs": [READ_ONLY_VERB],
        "read_only": True,
    }
    record["pin_sha256"] = _canonical_digest(record)
    path = _pin_path(coord_root, normalized_id)
    try:
        created = _publish_new_pin(path, record)
    except OSError as exc:
        base.update(status="PIN_WRITE_FAILED", reason="PIN_WRITE_FAILED", error=_short(exc))
        return base
    if not created:
        try:
            existing = _load_pin(coord_root, normalized_id)
        except ValueError as exc:
            base.update(status="PIN_CONFLICT", reason="PIN_EXISTS_UNREADABLE", error=_short(exc))
            return base
        comparable = ("backend", "bundle_root", "executable_sha256", "script_sha256", "allowed_verbs", "read_only")
        if all(existing[key] == record[key] for key in comparable):
            base.update(status="PIN_EXISTS", reason="PIN_ALREADY_MATCHES",
                        pin_path=str(path), backend_pin=_pin_view(existing))
            return base
        base.update(status="PIN_CONFLICT", reason="PIN_ID_ALREADY_BOUND",
                    pin_path=str(path), backend_pin=_pin_view(existing))
        return base
    base.update(status="PINNED", reason="READ_ONLY_BACKEND_PIN_CREATED",
                pin_path=str(path), backend_pin=_pin_view(record))
    return base


def inspect_pin(coord_root: str | Path, *, pin_id: str) -> dict[str, Any]:
    """Read and verify a stored pin without launching a process."""
    normalized_id = _normalise_pin_id(pin_id)
    base: dict[str, Any] = {
        "schema": BACKEND_PIN_SCHEMA,
        "pin_id": normalized_id,
        "probe_process_started": False,
        "desktop_input_performed": False,
        "desktop_focus_changed": False,
        "message_visible": False,
        "agent_ack": False,
        "task_result_readback": False,
        "delivery_verified": False,
    }
    try:
        record = _load_pin(coord_root, normalized_id)
    except ValueError as exc:
        base.update(status="PIN_UNAVAILABLE", reason="PIN_UNAVAILABLE", error=_short(exc))
        return base
    base.update(status="PIN_READY", reason="PIN_INTEGRITY_VERIFIED",
                pin_path=str(_pin_path(coord_root, normalized_id)), backend_pin=_pin_view(record))
    return base


def _pinned_inspection(coord_root: str | Path, pin_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    pin = inspect_pin(coord_root, pin_id=pin_id)
    if pin["status"] != "PIN_READY":
        return pin, None
    record = _load_pin(coord_root, pin_id)
    inspection = inspect_install(record["bundle_root"])
    pin["inspection"] = inspection
    if inspection["status"] != "READY_FOR_READONLY_PROBE":
        pin.update(status="BACKEND_PIN_MISMATCH", reason="PINNED_BACKEND_NOT_READY")
        return pin, None
    files = inspection["files"]
    matches = (
        files["AgentS.Windows.exe"]["sha256"] == record["executable_sha256"] and
        inspection["script_sha256"] == record["script_sha256"]
    )
    if not matches:
        pin.update(
            status="BACKEND_PIN_MISMATCH", reason="PINNED_BACKEND_DIGEST_CHANGED",
            observed={
                "executable_sha256": files["AgentS.Windows.exe"]["sha256"],
                "script_sha256": inspection["script_sha256"],
            },
        )
        return pin, None
    return pin, record


def _is_windows() -> bool:
    return os.name == "nt"


def inspect_install(root: str | Path) -> dict[str, Any]:
    """Describe a bundle without launching Agent S or reading the desktop."""
    bundle = _bundle_root(root)
    executable = bundle / "AgentS.Windows.exe"
    script = bundle / "PcTools" / "pc.ps1"
    patch = bundle / "DeepSeekRuntime" / "this-pc.patch.yml"
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "root": str(bundle),
        "desktop_input_performed": False,
        "desktop_focus_changed": False,
        "message_visible": False,
        "agent_ack": False,
        "task_result_readback": False,
        "delivery_verified": False,
        "probe_process_started": False,
        "read_only": True,
        "supported_read_only_verbs": [READ_ONLY_VERB],
        "restricted_verbs": [
            "open", "focus", "tree", "click", "type", "key", "screenshot",
        ],
        "mcp_endpoint_verified": False,
        "mcp_endpoint_note": (
            "The bundled runtime configuration is environment-driven; no fixed "
            "local MCP endpoint is accepted from static inspection."
        ),
        "files": {
            "AgentS.Windows.exe": _file_record(executable),
            "PcTools/pc.ps1": _file_record(script),
            "DeepSeekRuntime/this-pc.patch.yml": _file_record(patch),
        },
    }
    if not bundle.is_dir():
        result.update(status="INSTALL_INCOMPLETE", reason="AGENT_S_ROOT_MISSING")
        return result
    if not executable.is_file() or not script.is_file():
        result.update(status="INSTALL_INCOMPLETE", reason="AGENT_S_PCTOOLS_MISSING")
        return result
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        result.update(status="INSTALL_INCOMPLETE", reason="AGENT_S_PCTOOLS_UNREADABLE",
                      error=_short(exc))
        return result
    required_markers = (
        "SetProcessDPIAware",
        "'apps'",
        "'tree'",
        "'click'",
        "'type'",
        "'key'",
    )
    missing = [marker for marker in required_markers if marker not in text]
    if missing:
        result.update(status="INSTALL_INCOMPLETE", reason="AGENT_S_PCTOOLS_UNEXPECTED",
                      missing_markers=missing)
        return result
    runtime_reference = {"present": patch.is_file(), "environment_driven": False}
    if patch.is_file():
        try:
            patch_text = patch.read_text(encoding="utf-8", errors="replace")
        except OSError:
            patch_text = ""
        runtime_reference["environment_driven"] = (
            "AGENT_S_PC_URL" in patch_text and
            "AGENT_S_PC_AUTHORIZATION" in patch_text
        )
    result["runtime_mcp_reference"] = runtime_reference
    result["script_sha256"] = result["files"]["PcTools/pc.ps1"]["sha256"]
    result.update(status="READY_FOR_READONLY_PROBE", reason="PCTOOLS_STATIC_CONTRACT_VALID")
    return result


def _resolve_pwsh(value: str | Path | None) -> str:
    if value is not None and str(value).strip():
        candidate = Path(value)
        if candidate.is_file() and candidate.name.casefold() == "pwsh.exe":
            return str(candidate.resolve())
        raise ValueError("powershell executable must be an existing pwsh.exe")
    from . import powershell7

    try:
        discovered = powershell7.resolve_pwsh7()
    except powershell7.PowerShell7Missing as exc:
        raise ValueError("pwsh.exe is required for the Agent S PcTools probe") from exc
    return str(Path(discovered).resolve())


def _bounded_timeout(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 60:
        raise ValueError("timeout must be an integer between 1 and 60 seconds")
    return value


def plan_apps_probe(root: str | Path, *, powershell: str | Path | None = None,
                    timeout: int = 15, script_sha256: str | None = None) -> dict[str, Any]:
    """Create a no-side-effect plan for a read-only Agent S window listing."""
    report = inspect_install(root)
    report["timeout_seconds"] = _bounded_timeout(timeout)
    if report["status"] != "READY_FOR_READONLY_PROBE":
        report["apply_requested"] = False
        return report
    if not _is_windows():
        report.update(status="PLATFORM_UNSUPPORTED", reason="WINDOWS_REQUIRED",
                      apply_requested=False)
        return report
    actual = str(report["script_sha256"])
    if script_sha256 is None or not str(script_sha256).strip():
        report.update(status="SCRIPT_FINGERPRINT_REQUIRED",
                      reason="SCRIPT_FINGERPRINT_REQUIRED",
                      expected_script_sha256="",
                      apply_requested=False)
        return report
    try:
        expected = _normalise_digest(script_sha256)
    except ValueError as exc:
        report.update(status="SCRIPT_FINGERPRINT_INVALID",
                      reason="SCRIPT_FINGERPRINT_INVALID", error=str(exc),
                      apply_requested=False)
        return report
    if expected != actual:
        report.update(status="SCRIPT_FINGERPRINT_MISMATCH",
                      reason="SCRIPT_FINGERPRINT_MISMATCH",
                      expected_script_sha256=expected, apply_requested=False)
        return report
    try:
        pwsh = _resolve_pwsh(powershell)
    except ValueError as exc:
        report.update(status="PWSH_UNAVAILABLE", reason="PWSH_UNAVAILABLE",
                      error=str(exc), apply_requested=False)
        return report
    script = _bundle_root(root) / "PcTools" / "pc.ps1"
    report.update({
        "status": "PREVIEW",
        "reason": "READ_ONLY_APPS_PROBE_NOT_EXECUTED",
        "apply_requested": False,
        "expected_script_sha256": expected,
        "argv": [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                 str(script), READ_ONLY_VERB],
    })
    return report


def _script_snapshot(source: Path, *, expected: str) -> tuple[Path, str]:
    """Copy verified script bytes into an AEP-owned temporary snapshot.

    The source may be replaced after an earlier inspection. Reading its bytes,
    hashing exactly those bytes, then executing only the generated snapshot
    removes the source-path time-of-check/time-of-use window from the probe.
    """
    try:
        content = source.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read PcTools script: {_short(exc)}") from exc
    observed = _digest_bytes(content)
    if observed != expected:
        raise ValueError("SCRIPT_FINGERPRINT_MISMATCH")
    descriptor, name = tempfile.mkstemp(prefix="aep-agent-s-", suffix=".ps1")
    snapshot = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        snapshot.unlink(missing_ok=True)
        raise
    return snapshot, observed


def probe_apps(root: str | Path, *, powershell: str | Path | None = None,
               timeout: int = 15, apply: bool = False,
               script_sha256: str | None = None) -> dict[str, Any]:
    """Optionally run Agent S PcTools apps and return no delivery claim."""
    report = plan_apps_probe(
        root, powershell=powershell, timeout=timeout, script_sha256=script_sha256)
    report["apply_requested"] = bool(apply)
    if not apply or report["status"] != "PREVIEW":
        return report
    argv = list(report["argv"])
    snapshot: Path | None = None
    try:
        snapshot, snapshot_digest = _script_snapshot(
            _bundle_root(root) / "PcTools" / "pc.ps1",
            expected=str(report["expected_script_sha256"]),
        )
    except (OSError, ValueError) as exc:
        report.update(status="SCRIPT_FINGERPRINT_MISMATCH",
                      reason="SCRIPT_FINGERPRINT_MISMATCH", error=_short(exc),
                      probe_process_started=False)
        return report
    argv[-2] = str(snapshot)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=report["timeout_seconds"],
            check=False,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired:
        report.update(status="APPS_PROBE_TIMEOUT", reason="PCTOOLS_APPS_TIMEOUT",
                      probe_process_started=True)
    except OSError as exc:
        report.update(status="APPS_PROBE_FAILED", reason="PCTOOLS_APPS_PROCESS_ERROR",
                      error=_short(exc), probe_process_started=True)
    else:
        lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
        report.update({
            "probe_process_started": True,
            "returncode": int(completed.returncode),
            "windows": lines[:MAX_WINDOW_LINES],
            "windows_truncated": len(lines) > MAX_WINDOW_LINES,
        })
        if completed.returncode:
            report.update(status="APPS_PROBE_FAILED", reason="PCTOOLS_APPS_NONZERO",
                          error=_short(completed.stderr or completed.stdout))
        else:
            report.update(status="APPS_OBSERVED", reason="PCTOOLS_APPS_READ_ONLY")
    finally:
        if snapshot is not None:
            try:
                snapshot.unlink()
                report["script_snapshot_removed"] = True
            except OSError as exc:
                report["script_snapshot_removed"] = False
                report["snapshot_cleanup_error"] = _short(exc)
        report["executed_script_sha256"] = snapshot_digest
        report["executed_from_snapshot"] = bool(report.get("probe_process_started"))
    return report


def plan_pinned_apps_probe(coord_root: str | Path, *, pin_id: str,
                           powershell: str | Path | None = None,
                           timeout: int = 15) -> dict[str, Any]:
    """Plan one no-side-effect app enumeration through an immutable pin."""
    pin, record = _pinned_inspection(coord_root, pin_id)
    pin["timeout_seconds"] = _bounded_timeout(timeout)
    pin["apply_requested"] = False
    if record is None:
        return pin
    plan = plan_apps_probe(
        record["bundle_root"], powershell=powershell, timeout=timeout,
        script_sha256=record["script_sha256"],
    )
    plan["backend_pin"] = _pin_view(record)
    plan["pin_path"] = str(_pin_path(coord_root, pin_id))
    plan["backend_pin_verified"] = True
    return plan


def probe_pinned_apps(coord_root: str | Path, *, pin_id: str,
                      powershell: str | Path | None = None, timeout: int = 15,
                      apply: bool = False) -> dict[str, Any]:
    """Run only an AEP-pinned Agent S ``apps`` probe when explicitly applied.

    This function is deliberately not a desktop sender: it only converts an
    integrity-verified pin into the already narrow snapshot-backed ``apps``
    invocation.  Pin validation is repeated immediately before process launch
    so that a changed bundle holds rather than becoming a new execution source.
    """
    plan = plan_pinned_apps_probe(
        coord_root, pin_id=pin_id, powershell=powershell, timeout=timeout)
    plan["apply_requested"] = bool(apply)
    if not apply or plan["status"] != "PREVIEW":
        return plan
    pin, record = _pinned_inspection(coord_root, pin_id)
    if record is None:
        pin["apply_requested"] = True
        pin["probe_process_started"] = False
        return pin
    result = probe_apps(
        record["bundle_root"], powershell=powershell, timeout=timeout,
        apply=True, script_sha256=record["script_sha256"],
    )
    result["backend_pin"] = _pin_view(record)
    result["pin_path"] = str(_pin_path(coord_root, pin_id))
    result["backend_pin_verified"] = result["status"] == "APPS_OBSERVED"
    return result
