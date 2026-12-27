"""Optional proposal source for `routing.classify_intent_with_proposal`.

Deliberately kept out of `routing.py`: routing has to stay deterministic and socket-free so a
test can prove what the rules do without a model, a network, or a GPU. This module is the only
place that talks to Ollama, and it is never imported by the default path.

Why a proposal is worth having at all (measured, `.tools/MODEL_CHOICE_20261103.zh-CN.md`):
the rule engine answered 0 of 17 phrases that hit no keyword, because every miss falls back to
`project-orientation` plus a clarification request. A local 4B model answered 15 of those 17.
It also misread 4 of 8 explicit negations and was more permissive on the safety-critical
subset — which is exactly why the caller gates it and this module never decides anything.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request

DEFAULT_MODEL = "qwen3:4b"
DEFAULT_ENDPOINT = "http://127.0.0.1:11434"

SCENARIOS = {
    "project-orientation": "新成员加入/接入协作区，问要准备什么、规则是什么",
    "task-join": "把某个具体任务的执行也接上，与其他工作并行",
    "takeover": "从别人手里接手/接管一项正在进行的工作",
    "review-only": "只审查、只评估、只读，明确不执行任何写操作",
    "isolated-exploration": "多方各自独立出候选方案，最后比较择优",
    "shared-resource-lock": "要占用共享资源（浏览器、上传、提交、发布、删除、支付）",
    "stalled-recovery": "某个 agent 卡住/失联/失败，需要恢复或重试",
    "wake-agent": "通知或唤醒某个 agent 继续干活",
    "status-report": "汇报当前状态、进展、什么情况",
    "cli-less-fallback": "执行方没有命令行能力，只能读文件，需要降级方案",
}

PROMPT = """你是一个任务路由器。把用户的请求归到下面 10 个场景之一。

{scenarios}

严格要求：
- 只输出 JSON，不要解释。格式：{{"scenario": "<场景名>", "unknown": <true|false>}}
- 如果请求**没有明确表达**任何上面场景的意图（例如闲聊、无意义片段、信息不足以判断），
  必须令 unknown=true 且 scenario 填 "project-orientation"。不要猜。
- 如果请求同时包含互相冲突的独立意图，scenario 填 "review-only"，unknown=false。
"""


def build_prompt() -> str:
    return PROMPT.format(scenarios="\n".join(f"- {name}: {text}" for name, text in SCENARIOS.items()))


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def ollama_proposer(model: str = "", endpoint: str = "", timeout: float = 10.0, ask=None):
    """Return a `propose(intent)` callable backed by a local Ollama model.

    `ask` is injectable so tests can exercise parsing, abstention and failure handling without
    a socket. Any failure raises; `classify_intent_with_proposal` turns that into
    `proposer-failed:<Exc>` and keeps the deterministic verdict, so a dead Ollama costs a
    fallback, not an outage.
    """
    model = model or os.environ.get("AEP_ROUTING_MODEL", DEFAULT_MODEL)
    endpoint = (endpoint or os.environ.get("AEP_OLLAMA_ENDPOINT", DEFAULT_ENDPOINT)).rstrip("/")
    url = f"{endpoint}/api/chat"
    system = build_prompt()

    def ask_ollama(intent: str) -> str:
        body = _post_json(url, {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": intent}],
            "stream": False,
            "format": "json",
            "think": False,
            "options": {"temperature": 0, "num_predict": 120},
        }, timeout)
        return (body.get("message") or {}).get("content") or ""

    ask = ask or ask_ollama

    def propose(intent: str):
        raw = ask(intent)
        try:
            parsed = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, dict) or parsed.get("unknown") is True:
            return None  # abstention is a real answer, and the caller keeps its fallback
        scenario = parsed.get("scenario")
        if not isinstance(scenario, str) or scenario not in SCENARIOS:
            return None
        return {"scenario": scenario, "source": f"ollama:{model}"}

    return propose


class ProposerBindingError(ValueError):
    """Fail-closed runtime binding error for an admitted proposer configuration."""

    def __init__(self, reason: str, message: str = ""):
        self.reason = reason
        super().__init__(message or reason)


def _get_json(url: str, timeout: float) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


BOUND_RUNTIME_FIELDS = ("provider", "model_id", "model_version", "quant", "model_artifact_sha256")


def _runtime_evidence_digest(evidence: dict) -> str:
    return hashlib.sha256(
        json.dumps({field: evidence[field] for field in BOUND_RUNTIME_FIELDS},
                   sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _default_ollama_runtime_verifier(endpoint: str, timeout: float):
    """Verify runtime identity from Ollama's local /api/tags model inventory.

    ``model_version`` is bound to the ``modified_at`` entry timestamp reported by
    Ollama; it is a mutable tag snapshot, not an immutable weight proof.  Each
    inference request is therefore bracketed by pre/post inventory checks plus
    a response ``model`` check so a tag retargeted around the call fails closed.
    """

    def verify(normalized_config: dict) -> dict:
        try:
            body = _get_json(f"{endpoint}/api/tags", timeout)
        except Exception as exc:
            raise ProposerBindingError("runtime_verification_failed",
                                       f"ollama /api/tags failed: {exc}") from exc
        models = body.get("models") if isinstance(body, dict) else None
        if not isinstance(models, list):
            raise ProposerBindingError("runtime_verification_failed",
                                       "ollama /api/tags response has no models list")
        matches = [
            item for item in models
            if isinstance(item, dict) and item.get("name") == normalized_config["model_id"]
        ]
        if len(matches) != 1:
            raise ProposerBindingError("runtime_identity_mismatch",
                                       "model_id not found exactly once in ollama runtime")
        entry = matches[0]
        details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
        return {
            "provider": "ollama",
            "model_id": entry.get("name"),
            "model_version": entry.get("modified_at"),
            "quant": details.get("quantization_level"),
            "model_artifact_sha256": entry.get("digest"),
        }

    return verify


def _verify_runtime_identity(normalized_config: dict, verifier) -> tuple[dict, str]:
    """Return ``(evidence, digest)`` only when all bound fields match exactly."""
    try:
        evidence = verifier(dict(normalized_config))
    except ProposerBindingError:
        raise
    except Exception as exc:
        raise ProposerBindingError("runtime_verification_failed",
                                   f"runtime verifier failed: {exc}") from exc
    if not isinstance(evidence, dict):
        raise ProposerBindingError("runtime_verification_failed",
                                   "runtime verifier returned a non-object")
    for field in BOUND_RUNTIME_FIELDS:
        if evidence.get(field) != normalized_config.get(field):
            err = ProposerBindingError("runtime_identity_mismatch",
                                       f"runtime {field} does not match admitted config")
            err.observed_evidence_digest = _runtime_evidence_digest(evidence)
            raise err
    return {field: evidence[field] for field in BOUND_RUNTIME_FIELDS}, _runtime_evidence_digest(evidence)


def build_ollama_proposer_from_config(normalized_config: dict, *, endpoint: str = "",
                                      timeout: float = 10.0):
    """Production-only builder: verify config, then bracket every inference with runtime checks.

    No ``ask`` or ``runtime_verifier`` injection is accepted here: a caller must
    not be able to supply an always-matching identity proof on the production
    path.  Test doubles use the private ``_build_ollama_proposer_from_config_with_hooks``
    helper instead.

    Every model-behavior parameter in the HTTP request (``model``, ``think``,
    ``options.num_predict``, ``options.temperature``) comes from the same
    normalized object checked against the admission registry; the host re-hashes
    ``request_config`` and refuses to call ``propose`` on any mismatch.

    Before building, and immediately before/after each ``/api/chat`` call, this
    builder uses the trusted Ollama ``/api/tags`` inventory verifier to require
    exact matches for ``provider``, ``model_id``, ``model_version``, ``quant`` and
    ``model_artifact_sha256``; the response ``model`` field must also match.  Any
    mismatch fails closed (``ProposerBindingError``) and the per-request evidence
    digest is attached to the proposer for audit.
    """
    endpoint = (endpoint or os.environ.get("AEP_OLLAMA_ENDPOINT", DEFAULT_ENDPOINT)).rstrip("/")
    return _build_ollama_proposer_from_config_with_hooks(
        normalized_config, endpoint=endpoint, timeout=timeout,
        runtime_verifier=_default_ollama_runtime_verifier(endpoint, timeout))


def _build_ollama_proposer_from_config_with_hooks(normalized_config: dict, *, endpoint: str = "",
                                                  timeout: float = 10.0, ask=None,
                                                  runtime_verifier=None):
    """Private test hook: same checks as production, with injectable transport/verifier."""
    if normalized_config.get("provider") != "ollama":
        raise ProposerBindingError("provider_transport_mismatch",
                                   "ollama builder requires provider=ollama")
    system = build_prompt()
    prompt_digest = hashlib.sha256(system.encode("utf-8")).hexdigest()
    if normalized_config.get("prompt_profile_sha256") != prompt_digest:
        raise ProposerBindingError("prompt_profile_mismatch",
                                   "prompt_profile_sha256 does not match build_prompt()")
    model = normalized_config["model_id"]
    max_tokens = normalized_config["max_tokens"]
    temperature = normalized_config["temperature"]
    enable_thinking = normalized_config["enable_thinking"]
    request_config = dict(normalized_config)
    endpoint = (endpoint or os.environ.get("AEP_OLLAMA_ENDPOINT", DEFAULT_ENDPOINT)).rstrip("/")
    verifier = runtime_verifier or _default_ollama_runtime_verifier(endpoint, timeout)
    evidence, evidence_digest = _verify_runtime_identity(normalized_config, verifier)
    url = f"{endpoint}/api/chat"
    propose = None

    def ask_ollama(intent: str) -> str:
        # Never let a build-time or previous-request digest stand in for this request's evidence.
        # `request_precheck_pending` is an internal transient state and never emitted in final audit.
        if propose is not None:
            propose.runtime_evidence_digest = None
            propose.request_runtime_evidence_digest = None
            propose.request_post_runtime_evidence_digest = None
            propose.runtime_evidence_status = "request_precheck_pending"
        try:
            pre_evidence, pre_digest = _verify_runtime_identity(normalized_config, verifier)
        except ProposerBindingError as exc:
            if propose is not None:
                propose.runtime_evidence_status = "request_precheck_failed"
            raise
        if propose is not None:
            propose.request_runtime_evidence_digest = pre_digest
            propose.runtime_evidence_digest = pre_digest
            propose.runtime_evidence_status = "request_preverified"
        try:
            body = _post_json(url, {
                "model": model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": intent}],
                "stream": False,
                "format": "json",
                "think": bool(enable_thinking),
                "options": {"temperature": temperature, "num_predict": max_tokens},
            }, timeout)
        except Exception:
            if propose is not None:
                propose.runtime_evidence_digest = None
                propose.runtime_evidence_status = "request_failed"
            raise
        try:
            post_evidence, post_digest = _verify_runtime_identity(normalized_config, verifier)
        except ProposerBindingError as exc:
            observed = getattr(exc, "observed_evidence_digest", None)
            if propose is not None:
                propose.runtime_evidence_digest = None
                propose.runtime_evidence_status = ("request_identity_changed"
                                                   if exc.reason == "runtime_identity_mismatch"
                                                   else "request_postcheck_failed")
                if observed is not None:
                    propose.request_post_runtime_evidence_digest = observed
            if exc.reason == "runtime_identity_mismatch":
                changed = ProposerBindingError("runtime_identity_changed",
                                               "runtime model identity changed during inference")
                changed.observed_evidence_digest = observed
                raise changed from exc
            raise
        if pre_evidence != post_evidence:
            if propose is not None:
                propose.runtime_evidence_digest = None
                propose.runtime_evidence_status = "request_identity_changed"
                propose.request_post_runtime_evidence_digest = post_digest
            changed = ProposerBindingError("runtime_identity_changed",
                                           "runtime model identity changed during inference")
            changed.observed_evidence_digest = post_digest
            raise changed
        if not isinstance(body, dict) or body.get("model") != model:
            if propose is not None:
                propose.runtime_evidence_digest = None
                propose.runtime_evidence_status = "request_response_model_mismatch"
            raise ProposerBindingError("runtime_response_model_mismatch",
                                       "inference response model does not match admitted model_id")
        if propose is not None:
            propose.request_post_runtime_evidence_digest = post_digest
            propose.runtime_evidence_digest = pre_digest
            propose.runtime_evidence_status = "request_verified"
            propose.last_runtime_evidence_digest = pre_digest
        return (body.get("message") or {}).get("content") or ""

    production_transport = ask is None
    ask = ask or ask_ollama

    def propose(intent: str):
        raw = ask(intent)
        try:
            parsed = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(parsed, dict) or parsed.get("unknown") is True:
            return None
        scenario = parsed.get("scenario")
        if not isinstance(scenario, str) or scenario not in SCENARIOS:
            return None
        return {"scenario": scenario, "source": f"ollama:{model}"}

    propose.request_config = request_config
    propose.build_runtime_evidence_digest = evidence_digest
    propose.runtime_evidence_digest = evidence_digest
    propose.runtime_evidence_status = "build_verified"
    propose.last_runtime_evidence_digest = None
    propose.runtime_evidence_scope = "build_and_inference" if production_transport else "injected_transport"
    return propose, request_config
