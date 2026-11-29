"""Local takeover brain for quota-constrained multi-agent fleets.

Problem this solves
-------------------
When every vendor agent hits a usage / credit / time ceiling, the project must
not stall. This module provides a *local*, vendor-free brain that can still
classify an incoming task, decompose it, and suggest which role should take it
over. It runs on the machine's own GPU (Qwen3-0.6B by default) and therefore
consumes no vendor quota at all.

Hard safety boundary (advisory-only, fail-closed)
-------------------------------------------------
This module NEVER executes anything. It never starts a process, touches the
desktop, sends a message, writes the collaboration area, or grants authority.
Its output is a *brief* that a caller (a human or an authorised agent) must
review. Every result carries ``advisory_only: true`` and
``execution_started: false``. If the model is unavailable, emits garbage, or
is not confident enough, the caller gets a rule-only fallback that is equally
advisory -- never a silent promotion to an actionable command.

The model inference function is injectable, so the pure logic is fully testable
without CUDA or any installed model.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

SCHEMA = "aep-local-takeover-brief-v1"
DEFAULT_MODEL_DIR = ".models/Qwen3-0.6B"

# Functional roles, never vendor names (mirrors federation/command_handoff roles
# by value only -- this module stays self-contained and imports no coordination
# code that other agents may be editing concurrently).
ROLES = ("commander", "scout", "github", "builder", "qa", "scribe")

# The only advisory operations the local brain may recommend. Deliberately
# excludes anything that would execute (type/click/send/etc).
OPERATIONS = ("classify", "decompose", "suggest_takeover", "summarise", "escalate")

REQUIRED_FIELDS = ("intent", "operation", "roles", "confidence", "reason")
OPTIONAL_FIELDS = ("steps", "evidence_needed", "notes")
MIN_CONFIDENCE = 0.5


def _fallback(reason: str, *, intent: str = "", status: str = "RULE_FALLBACK") -> dict[str, Any]:
    """The universal advisory, non-executing fallback."""
    return {
        "schema": SCHEMA,
        "status": status,
        "advisory_only": True,
        "execution_started": False,
        "intent": intent[:16000],
        "operation": "escalate",
        "roles": [],
        "confidence": 0.0,
        "reason": reason,
        "steps": [],
        "evidence_needed": ["a human or authorised agent must review before any action"],
        "model_used": None,
    }


def validate_brief(value: Any) -> dict[str, Any]:
    """Validate a model proposal into a strict advisory brief.

    Raises ValueError on anything that is not a well-formed brief. Only known
    fields survive, so a model cannot smuggle an executable instruction in.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("model output must be JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("brief must be an object")
    if not set(REQUIRED_FIELDS).issubset(value):
        raise ValueError("brief requires intent, operation, roles, confidence and reason")
    unknown = set(value) - set(REQUIRED_FIELDS) - set(OPTIONAL_FIELDS)
    if unknown:
        # Do not echo the rejected field names into any product: a model could
        # smuggle text there and have it surface downstream.
        raise ValueError("brief contains unknown fields")

    intent = value["intent"]
    if not isinstance(intent, str) or not 1 <= len(intent) <= 16000:
        raise ValueError("intent must be 1..16000 characters")

    operation = value["operation"]
    if operation not in OPERATIONS:
        raise ValueError("unknown advisory operation")

    roles = value["roles"]
    if not isinstance(roles, list) or len(roles) > len(ROLES) or any(r not in ROLES for r in roles):
        raise ValueError("roles must be a list of known functional roles")

    confidence = value["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise ValueError("confidence must be 0..1")

    reason = value["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be non-empty")

    brief: dict[str, Any] = {
        "schema": SCHEMA,
        "advisory_only": True,
        "execution_started": False,
        "intent": intent,
        "operation": operation,
        "roles": list(roles),
        "confidence": float(confidence),
        "reason": reason.strip(),
    }
    for field in ("steps", "evidence_needed", "notes"):
        if field in value:
            item = value[field]
            if field == "notes":
                if not isinstance(item, str):
                    raise ValueError("notes must be a string")
            elif not isinstance(item, list) or len(item) > 32 or any(not isinstance(x, str) for x in item):
                raise ValueError(f"{field} must be a list of at most 32 strings")
            brief[field] = item
    brief.setdefault("evidence_needed", [])
    return brief


# --------------------------------------------------------------------------- #
# Pure logic -- works with or without a model
# --------------------------------------------------------------------------- #
_RULE_KEYWORDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "classify": ("classify", ("分类", "判断", "意图", "classify", "intent", "which")),
    "decompose": ("decompose", ("拆解", "分工", "拆分", "decompose", "split", "break down")),
    "suggest_takeover": ("suggest_takeover", ("接手", "接管", "换人", "takeover", "handoff", "额度", "quota")),
    "summarise": ("summarise", ("总结", "汇总", "摘要", "summar", "digest")),
}


def rule_brief(situation: str) -> dict[str, Any]:
    """Deterministic, model-free advisory brief. Always available."""
    if not isinstance(situation, str) or not situation.strip():
        return _fallback("empty situation; nothing to classify")
    text = situation.strip()
    lowered = text.lower()
    operation = "escalate"
    roles: list[str] = []
    for op, (_op, keywords) in _RULE_KEYWORDS.items():
        if any(k in lowered for k in keywords):
            operation = op
            break
    if any(k in lowered for k in ("github", "repo", "仓库", "代码库")):
        roles.append("github")
    if any(k in lowered for k in ("编译", "算子", "build", "package", "打包", "赛事包")):
        roles.append("builder")
    if any(k in lowered for k in ("情报", "资料", "research", "scout", "检索")):
        roles.append("scout")
    if any(k in lowered for k in ("指挥", "调度", "coordina", "进度")):
        roles.append("commander")
    if not roles:
        roles = ["qa"]
    result = _fallback(
        "rule-only classification (no model used); review before acting",
        intent=text[:16000],
        status="RULE_ONLY",
    )
    result.update({
        "operation": operation,
        "roles": roles,
        "confidence": 0.4,
    })
    return result


_PROMPT = (
    "You are a local advisory brain for a multi-agent team whose vendor agents "
    "have hit usage limits. Return ONE JSON object only, with exactly these "
    "fields: intent (string), operation (one of {ops}), roles (array of zero or "
    "more of {roles}), confidence (0..1), reason (short string), steps (array "
    "of at most 8 short strings), evidence_needed (array of short strings). "
    "You only ADVISE. You never execute, send, or authorise anything.\n\n"
    "Situation: {situation}"
).format(ops=", ".join(OPERATIONS), roles=", ".join(ROLES), situation="{situation}")


def assess(
    situation: str,
    *,
    infer: Callable[[str], str] | None = None,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Produce an advisory takeover brief for ``situation``.

    ``infer`` is a callable(prompt)->raw-model-text. When omitted, the rule-only
    fallback is used, so this function is safe to call anywhere without a GPU.
    """
    if not isinstance(situation, str) or not situation.strip():
        return _fallback("empty situation; nothing to classify")
    if infer is None:
        return rule_brief(situation)

    prompt = _PROMPT.format(situation=situation.strip()[:16000])
    try:
        raw = infer(prompt)
    except Exception as exc:  # noqa: BLE001 - any model failure degrades safely
        result = rule_brief(situation)
        result["status"] = "MODEL_FAILED_RULE_FALLBACK"
        detail = str(exc)[:200]
        result["reason"] = (
            f"model inference failed ({type(exc).__name__}: {detail}); rule-only advice"
        )
        return result

    # Extract the first JSON object; tolerate surrounding prose/thinking.
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        result = rule_brief(situation)
        result["status"] = "MODEL_OUTPUT_INVALID_RULE_FALLBACK"
        result["reason"] = "no JSON object in model output; rule-only advice"
        return result
    try:
        brief = validate_brief(match.group(0))
    except ValueError as exc:
        result = rule_brief(situation)
        result["status"] = "MODEL_OUTPUT_REJECTED_RULE_FALLBACK"
        result["reason"] = f"model proposal rejected ({exc}); rule-only advice"
        return result

    brief["status"] = "MODEL_ADVISORY"
    brief["model_used"] = model_name
    if brief["confidence"] < MIN_CONFIDENCE:
        result = rule_brief(situation)
        result["status"] = "MODEL_LOW_CONFIDENCE_RULE_FALLBACK"
        result["reason"] = (
            f"model confidence {brief['confidence']:.2f} < {MIN_CONFIDENCE:.2f}; rule-only advice"
        )
        result["model_used"] = model_name
        return result
    return brief


# --------------------------------------------------------------------------- #
# Local CUDA inference adapter -- uses the project venv, never global python
# --------------------------------------------------------------------------- #
def local_infer_factory(model_dir: str | Path, *, max_new_tokens: int = 320) -> Callable[[str], str]:
    """Build an ``infer`` callable backed by a local transformers model.

    Imports torch/transformers lazily so the pure logic above works without
    them. Refuses CPU fallback by design (the project's established rule).
    """
    directory = Path(model_dir)
    if not directory.is_dir():
        raise FileNotFoundError(f"model directory missing: {directory}")

    try:
        import torch  # type: ignore
        from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "torch/transformers are not installed in this interpreter; "
            "install them in the project venv (.tools/qwen-venv)"
        ) from exc
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable; refusing CPU fallback")

    tokenizer = AutoTokenizer.from_pretrained(str(directory))
    network = AutoModelForCausalLM.from_pretrained(
        str(directory), torch_dtype="auto", device_map="cuda"
    )

    def infer(prompt: str) -> str:
        messages = [
            {"role": "system", "content": "Return exactly one JSON object. No prose."},
            {"role": "user", "content": prompt},
        ]
        try:
            rendered = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True,
                enable_thinking=False,
            )
        except TypeError:  # older tokenizers lack enable_thinking
            rendered = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
        inputs = tokenizer(rendered, return_tensors="pt").to("cuda")
        output = network.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False)
        return tokenizer.decode(output[0][inputs["input_ids"].shape[-1]:], skip_special_tokens=True)

    return infer


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="advisory-only local takeover brain")
    parser.add_argument("situation", help="task or situation to classify")
    parser.add_argument("--model-dir", default=None,
                        help="path to a local Qwen3 model; omit for rule-only mode")
    parser.add_argument("--model-name", default=None)
    args = parser.parse_args(argv)

    infer = None
    if args.model_dir:
        try:
            infer = local_infer_factory(args.model_dir)
        except Exception as exc:  # noqa: BLE001 - degrade to rules, never crash
            result = rule_brief(args.situation)
            result["status"] = "MODEL_UNAVAILABLE_RULE_FALLBACK"
            result["reason"] = f"local model unavailable ({type(exc).__name__}); rule-only advice"
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
    brief = assess(args.situation, infer=infer, model_name=args.model_name)
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
