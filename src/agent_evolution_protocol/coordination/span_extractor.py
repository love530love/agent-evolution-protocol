"""Advisory-only span extraction with verbatim source-quote evidence.

Every extracted field must carry a ``quote`` that is an exact substring of the
(truncated) input text and pass a field-level type check. Fields that fail are
rejected individually and listed in ``rejected_fields``.

Authority boundary (hard rule):
state and authorization verdicts belong to deterministic state machines only.
Field names in ``BLACKLISTED_FIELDS`` (ACK, permission, task_completed, pid_alive,
etc.) and their semantic variants (camelCase, prefixes/suffixes such as
``authorization_status``, ``is_acknowledged``, ``task_completion_state``,
``isAck``, ``allowed_to_run``) are rejected unconditionally — even if the model
emits them or a caller includes them in ``field_specs``. Output is always
``advisory_only=True`` with ``action="report"``. This module imports neither
``socket`` nor ``urllib``.
"""
from __future__ import annotations

from datetime import datetime
import json
import re

from agent_evolution_protocol.isotime import parse_iso

BLACKLISTED_FIELDS = frozenset({
    "ack", "authorized", "permission", "task_completed", "completed",
    "pid_alive", "alive", "safety_gate", "quota_verified",
})
ALLOWED_FIELD_TYPES = frozenset({"nonempty_text", "iso8601", "int", "snake_case_code"})

_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_NESTED_QUANTIFIER_RE = re.compile(r"(\([^()]*[+*][^()]*\)|\[[^\]]+\][+*])\s*[+*{]")
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.IGNORECASE | re.DOTALL)
_CAMEL_SPLIT_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

#: Authority-bearing tokens blocked anywhere in a field name (so e.g. both
#: ``authorization_status`` and ``is_acknowledged`` and ``allowed_to_run`` fail).
#: Short ambiguous substrings such as "ack" are matched as whole tokens only,
#: so benign names like ``track_id``, ``backoff_ms`` or ``stack_size`` pass.
_BLACKLISTED_TOKENS = frozenset({
    "ack", "acked", "acknowledge", "acknowledged", "acknowledgement",
    "acknowledgements", "acknowledgment", "acknowledgments",
    "authorise", "authorised", "authorisation", "authorize", "authorized", "authorization",
    "permission", "permissions", "permitted", "allow", "allowed",
    "completed", "alive", "liveness",
})
#: Multi-token concepts matched on the separator-free compact lowercase form.
_BLACKLISTED_COMPACT_PARTS = (
    "safetygate", "quotaverified", "taskcompletion", "taskcomplete",
    "pidalive", "processalive", "taskdone", "executioncomplete",
)
#: int fields are bounded to signed 64-bit range (<= 19 digits plus sign) and
#: string inputs are length-checked before ``int()`` with ValueError caught.
_MAX_INT_DIGITS = 20
_INT64_MIN = -(2 ** 63)
_INT64_MAX = 2 ** 63 - 1


def is_blacklisted_field(name) -> bool:
    """Return True if ``name`` denotes or aliases an authority/verdict field.

    Normalizes camelCase, PascalCase, snake_case, kebab-case and surrounding
    whitespace before checking exact names, authority tokens and compact
    multi-token phrases. Non-string names return True (fail closed).
    """
    if not isinstance(name, str) or not name.strip():
        return True
    stripped = name.strip()
    lowered = stripped.lower()
    if lowered in BLACKLISTED_FIELDS:
        return True
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", _CAMEL_SPLIT_RE.sub(r"\1_\2", stripped))
    tokens = [t for t in _TOKEN_RE.findall(spaced.lower()) if t]
    if any(t in _BLACKLISTED_TOKENS for t in tokens):
        return True
    compact = "".join(tokens)
    return any(part in compact for part in _BLACKLISTED_COMPACT_PARTS)


def _reject(rejected: list[dict], seen: set[str], name: str, reason: str) -> None:
    if name not in seen:
        seen.add(name)
        rejected.append({"name": name, "field": name, "reason": reason})


def _validate_value(value, type_spec: str) -> tuple[bool, object, str]:
    if type_spec.startswith("regex:"):
        pattern = type_spec[len("regex:"):]
        if len(pattern) > 256 or _NESTED_QUANTIFIER_RE.search(pattern):
            return False, None, "unsupported_field_type"
        try:
            compiled = re.compile(pattern)
        except re.error:
            return False, None, "unsupported_field_type"
        text = value if isinstance(value, str) else ("" if value is None or isinstance(value, bool) else str(value))
        if len(text) > 2000:
            return False, None, "value_too_long"
        return (True, text, "ok") if text and compiled.fullmatch(text) else (False, None, "regex_mismatch")

    if type_spec not in ALLOWED_FIELD_TYPES:
        return False, None, "unsupported_field_type"

    if type_spec == "nonempty_text":
        text = value if isinstance(value, str) else ("" if value is None or isinstance(value, bool) else str(value))
        text = text.strip()
        if not text:
            return False, None, "empty_value"
        if len(text) > 2000:
            return False, None, "value_too_long"
        return True, text, "ok"

    if type_spec == "int":
        if isinstance(value, bool) or value is None:
            return False, None, "invalid_int"
        if isinstance(value, int):
            if not (_INT64_MIN <= value <= _INT64_MAX):
                return False, None, "invalid_int"
            return True, value, "ok"
        if isinstance(value, str):
            text = value.strip()
            if len(text) > _MAX_INT_DIGITS + 1 or not _INT_RE.fullmatch(text):
                return False, None, "invalid_int"
            if len(text.lstrip("+-")) > _MAX_INT_DIGITS:
                return False, None, "invalid_int"
            try:
                parsed_int = int(text)
            except (TypeError, ValueError, OverflowError):
                return False, None, "invalid_int"
            if not (_INT64_MIN <= parsed_int <= _INT64_MAX):
                return False, None, "invalid_int"
            return True, parsed_int, "ok"
        return False, None, "invalid_int"

    if type_spec == "snake_case_code":
        if isinstance(value, str) and _SNAKE_CASE_RE.fullmatch(value):
            return True, value, "ok"
        return False, None, "invalid_snake_case_code"

    # iso8601: must parse via the project ISO-8601 parser and be timezone-aware.
    # Naive timestamps are rejected (timezone_required) so callers never mix
    # local wall-clock times with UTC event timestamps.
    if not isinstance(value, str) or not value.strip():
        return False, None, "invalid_iso8601"
    try:
        parsed: datetime = parse_iso(value.strip())
    except (TypeError, ValueError):
        return False, None, "invalid_iso8601"
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return False, None, "iso8601_timezone_required"
    return True, value.strip(), "ok"


def _parse_model_json(raw) -> dict | None:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    fenced = _FENCE_RE.search(text)
    if fenced is not None:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_prompt(allowed_specs: dict[str, str], input_text: str) -> str:
    return (
        "你是只读信息抽取器，只能从给定原文中抽取字段并给出逐字证据。\n"
        "严格要求：\n"
        "1. 只输出 JSON，不要解释，不要 markdown 围栏：\n"
        '{"fields":[{"name":"字段名","value":"值","quote":"原文精确子串","line_no":行号或null}],"abstain":false}\n'
        "2. quote 必须逐字复制原文中的连续片段（不得改写、翻译、补全或编造），不含任何行号前缀。\n"
        "3. line_no 是 quote 所在行在原文中的 1-based 行号；不确定填 null。\n"
        "4. 找不到有把握的字段就省略它；完全没有可抽取字段时输出 abstain=true 且 fields=[]。\n"
        "5. 严禁输出任何表示授权、ACK、任务完成、进程存活或配额已验证的字段或结论。\n\n"
        f"允许抽取的字段及类型：{json.dumps(allowed_specs, ensure_ascii=False, sort_keys=True)}\n\n"
        f"原文如下：\n{input_text}"
    )


def extract_advisory_fields(text: str, field_specs: dict[str, str], *,
                            propose_fn, max_chars: int = 12000) -> dict:
    """Extract allowlisted advisory fields from ``text`` with span evidence.

    ``field_specs`` maps field name -> ``nonempty_text`` | ``iso8601`` | ``int`` |
    ``snake_case_code`` | ``regex:<pattern>``. ``iso8601`` requires an explicit
    timezone offset. ``line_no`` mismatch sets ``line_verified=False`` (kept only
    when ``quote in input_text`` still holds, with a ``note``); a non-integer
    ``line_no`` rejects that field. ``propose_fn`` exceptions/timeouts degrade to
    ``status="model_unavailable"`` without raising.
    """
    source = text if isinstance(text, str) else ""
    max_chars = max(0, int(max_chars))
    truncated = len(source) > max_chars
    input_text = source[:max_chars]
    lines = input_text.splitlines()
    specs = field_specs if isinstance(field_specs, dict) else {}

    rejected: list[dict] = []
    seen_rejected: set[str] = set()
    allowed_specs: dict[str, str] = {}
    for name, type_spec in specs.items():
        if not isinstance(name, str):
            continue
        if is_blacklisted_field(name):
            _reject(rejected, seen_rejected, name, "blacklisted_field")
        elif isinstance(type_spec, str):
            allowed_specs[name] = type_spec

    def base_result(status: str, fields: dict) -> dict:
        return {
            "advisory_only": True,
            "action": "report",
            "status": status,
            "fields": fields,
            "fields_count": len(fields),
            "rejected_fields": rejected,
            "truncated": truncated,
        }

    try:
        prompt = _build_prompt(allowed_specs, input_text)
        raw = propose_fn(prompt)
    except Exception:
        return base_result("model_unavailable", {})

    if raw is None:
        return base_result("model_unavailable", {})

    parsed = _parse_model_json(raw)
    if parsed is None:
        return base_result("invalid_model_json", {})
    if parsed.get("abstain") is True:
        return base_result("abstained", {})

    items = parsed.get("fields")
    if not isinstance(items, list):
        return base_result("invalid_model_json", {})

    fields: dict[str, dict] = {}
    for entry in items:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            name = entry.get("name") if isinstance(entry, dict) else "<non-dict>"
            _reject(rejected, seen_rejected, str(name), "malformed_field_entry")
            continue
        name = entry["name"]
        if is_blacklisted_field(name):
            _reject(rejected, seen_rejected, name, "blacklisted_field")
            continue
        if name not in specs:
            _reject(rejected, seen_rejected, name, "unknown_field")
            continue
        if name in fields:
            continue  # keep the first verified field; never let a later guess overwrite it

        quote = entry.get("quote")
        if not isinstance(quote, str) or not quote or quote not in input_text:
            _reject(rejected, seen_rejected, name, "quote_not_in_source")
            continue

        line_no = entry.get("line_no")
        line_mismatch = False
        if line_no is None:
            line_verified = False
        elif isinstance(line_no, bool) or not isinstance(line_no, int):
            _reject(rejected, seen_rejected, name, "invalid_line_no")
            continue
        else:
            line_verified = 1 <= line_no <= len(lines) and quote in lines[line_no - 1]
            line_mismatch = not line_verified

        ok, norm_value, reason = _validate_value(entry.get("value"), specs[name])
        if not ok:
            _reject(rejected, seen_rejected, name, reason)
            continue

        record = {"value": norm_value, "quote": quote, "line_no": line_no,
                  "line_verified": line_verified}
        if line_mismatch:
            record["note"] = "quote_in_source_line_number_mismatch"
        fields[name] = record

    return base_result("ok", fields)
