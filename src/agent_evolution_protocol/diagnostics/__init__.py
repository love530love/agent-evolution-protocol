"""Read-only diagnostics and evidence integrity for the AEP governance kernel.

Every helper in this package is pure Python stdlib and never mutates business
state, coordination state, or git repositories. Model output is never used as
proof of ACK, quota, task success, or gate clearance.
"""

from __future__ import annotations

__all__ = ["error_codes", "doctor", "evidence", "review_bundle", "verdict_lint", "release_check"]
