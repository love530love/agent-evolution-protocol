"""No-redirect, proxy-free JSON POST transport for advisory model endpoints.

Kept separate from ``endpoint_policy.py``, ``advisory_shadow.py`` and
``span_extractor.py`` so those three policy/extraction modules stay network-import
free (guarded by ``tests/test_endpoint_policy.py`` AST tests).

Hard rules for advisory model transport:
  * HTTP redirects (301, 302, 303, 307, 308, and any handler delegating to
    ``redirect_request``) are NEVER followed. A 3xx response raises
    ``RedirectRefusedError`` without issuing a second request, so prompts and
    headers can never be forwarded to an unvalidated redirect target (public IP,
    non-loopback RFC1918 address, or forbidden port such as 52741).
  * Environment proxies are disabled (``ProxyHandler({})``) so loopback
    requests always connect directly to the validated endpoint host/port.
  * Response size is bounded (4 MiB) and non-2xx status codes fail closed.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class RedirectRefusedError(urllib.error.URLError):
    """Raised when an advisory HTTP endpoint attempts to redirect the client."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect rather than delegating to ``urlopen`` defaults."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise RedirectRefusedError(f"advisory HTTP redirect refused (HTTP {code})")


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def post_json_no_redirect(url: str, payload: dict, timeout: float) -> dict:
    """POST ``payload`` as JSON to ``url`` without following redirects or proxies.

    Raises ``RedirectRefusedError`` on any 3xx redirect attempt, ``OSError`` /
    ``urllib.error.URLError`` on transport or non-2xx HTTP failures, and
    ``ValueError`` on oversized or non-dict JSON responses. Callers convert
    failures into abstention (``None``).
    """
    timeout_val = float(timeout)
    if timeout_val <= 0:
        raise ValueError("timeout must be positive")
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OPENER.open(request, timeout=timeout_val) as response:
        status = getattr(response, "status", None) or response.getcode()
        if not (200 <= int(status) < 300):
            raise urllib.error.HTTPError(url, int(status), "unexpected HTTP status", response.headers, None)
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("advisory HTTP response exceeds 4 MiB limit")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("advisory HTTP response must be a JSON object")
    return parsed
