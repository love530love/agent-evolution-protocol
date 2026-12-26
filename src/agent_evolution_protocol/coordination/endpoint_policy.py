"""Read-only endpoint policy for local advisory model backends.

Pure and deterministic: no sockets, no network imports (``socket``/``urllib`` are
deliberately absent and guarded by AST tests), no port scanning or enumeration of
local listeners. Only explicit ``base_url`` strings are validated.

Model output from any allowed endpoint is advisory only — it never proves ACK,
quota, task completion, process liveness, or safety-gate passage. In particular
port 52741 (WorkBuddyAI external-owned service) is hard-denied by both port and
exact normalized URL.
"""
from __future__ import annotations

import ipaddress
import re

EXTERNAL_OWNED_ENDPOINTS = {
    "http://127.0.0.1:52741": "EXTERNAL_OWNED_DO_NOT_TOUCH",
    "http://localhost:52741": "EXTERNAL_OWNED_DO_NOT_TOUCH",
}
DEFAULT_DENIED_PORTS = frozenset({52741})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_LOOPBACK_HOSTS = LOOPBACK_HOSTS

_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.+)$", re.DOTALL)
_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _result(ok: bool, base_url, reason: str, policy_tag: str) -> dict:
    return {"ok": ok, "base_url": base_url, "reason": reason, "policy_tag": policy_tag}


def _split_authority(rest: str) -> tuple[str, str]:
    end = len(rest)
    for sep in ("/", "?", "#"):
        pos = rest.find(sep)
        if pos != -1 and pos < end:
            end = pos
    return rest[:end], rest[end:]


def validate_model_endpoint(base_url: str, *, allow_non_loopback: bool = False) -> dict:
    """Validate an explicit model ``base_url`` against the advisory policy.

    Returns ``{"ok": bool, "base_url": normalized_or_input, "reason": str,
    "policy_tag": str}``. Never raises on malformed input strings.

    Rules:
      * scheme must be ``http`` or ``https``;
      * userinfo (``@`` in authority, including passwords) is rejected;
      * host is required; bracketed IPv6 must parse via ``ipaddress.ip_address``
        (pure stdlib parser, no DNS/socket), RFC 6874 Zone IDs (``%``) are
        rejected, and unbracketed multi-colon hosts are rejected as malformed;
      * missing port defaults to 80 (http) / 443 (https), explicit port must be an
        ASCII decimal integer in 1..65535;
      * port in ``DEFAULT_DENIED_PORTS`` or normalized URL in
        ``EXTERNAL_OWNED_ENDPOINTS`` -> ``ok=False`` with
        ``reason="EXTERNAL_OWNED_DO_NOT_TOUCH"``;
      * non-loopback host (exact match against ``{"127.0.0.1", "localhost", "::1"}``
        plus IPv6 loopback / IPv4-mapped loopback, which also blocks decimal/hex
        IP encodings) requires ``allow_non_loopback=True``.
    """
    if not isinstance(base_url, str) or not base_url or any(ch.isspace() for ch in base_url):
        return _result(False, base_url, "INVALID_URL", "DENIED")

    match = _SCHEME_RE.match(base_url)
    if not match:
        return _result(False, base_url, "INVALID_URL", "DENIED")
    scheme = match.group(1).lower()
    if scheme not in ("http", "https"):
        return _result(False, base_url, "UNSUPPORTED_SCHEME", "DENIED")

    authority, tail = _split_authority(match.group(2))
    if not authority or "@" in authority:
        return _result(False, base_url, "USERINFO_FORBIDDEN" if "@" in authority else "INVALID_URL", "DENIED")

    port_str = None
    ipv6_mapped_loopback = False
    ipv6_loopback = False
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            return _result(False, base_url, "INVALID_URL", "DENIED")
        raw_host = authority[1:close]
        remainder = authority[close + 1:]
        if remainder:
            if not remainder.startswith(":"):
                return _result(False, base_url, "INVALID_URL", "DENIED")
            port_str = remainder[1:]
        if not raw_host or ":" not in raw_host or "%" in raw_host:
            return _result(False, base_url, "INVALID_URL", "DENIED")
        try:
            ip_obj = ipaddress.ip_address(raw_host)
        except ValueError:
            return _result(False, base_url, "INVALID_URL", "DENIED")
        if not isinstance(ip_obj, ipaddress.IPv6Address):
            return _result(False, base_url, "INVALID_URL", "DENIED")
        host = str(ip_obj)
        ipv6_loopback = bool(ip_obj.is_loopback)
        mapped = ip_obj.ipv4_mapped
        ipv6_mapped_loopback = mapped is not None and bool(mapped.is_loopback)
    else:
        if authority.count(":") > 1:
            return _result(False, base_url, "INVALID_URL", "DENIED")
        host_part, sep, port_part = authority.partition(":")
        host = host_part.lower()
        if not host or not _HOST_RE.match(host):
            return _result(False, base_url, "INVALID_URL", "DENIED")
        if sep:
            port_str = port_part

    if port_str is None:
        port = 80 if scheme == "http" else 443
    else:
        if not port_str or not (port_str.isascii() and port_str.isdigit()):
            return _result(False, base_url, "INVALID_PORT", "DENIED")
        port = int(port_str)
        if not 1 <= port <= 65535:
            return _result(False, base_url, "INVALID_PORT", "DENIED")

    host_fmt = f"[{host}]" if ":" in host else host
    path = tail.split("?", 1)[0].split("#", 1)[0].rstrip("/") if tail.startswith("/") else ""
    normalized = f"{scheme}://{host_fmt}:{port}{path}"

    origin = f"{scheme}://{host_fmt}:{port}"
    if port in DEFAULT_DENIED_PORTS or origin in EXTERNAL_OWNED_ENDPOINTS or normalized in EXTERNAL_OWNED_ENDPOINTS:
        tag = EXTERNAL_OWNED_ENDPOINTS.get(origin, EXTERNAL_OWNED_ENDPOINTS.get(normalized, "EXTERNAL_OWNED_DO_NOT_TOUCH"))
        return _result(False, normalized, "EXTERNAL_OWNED_DO_NOT_TOUCH", tag)

    is_loopback = host in LOOPBACK_HOSTS or ipv6_loopback or ipv6_mapped_loopback
    if not is_loopback and not allow_non_loopback:
        return _result(False, normalized, "NON_LOOPBACK_HOST_NOT_ALLOWED", "DENIED")

    tag = "LOOPBACK_ALLOWED" if is_loopback else "NON_LOOPBACK_EXPLICITLY_ALLOWED"
    return _result(True, normalized, "ok", tag)
