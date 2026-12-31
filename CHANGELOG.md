# Changelog

## 0.8.2 — Multi-Vendor Circuit Breaking & Cross-Session Handoff (R22)

Additive, offline, stdlib-only governance primitives; no existing routing,
admission, anchor-pack, review-transport or red-line behavior is modified and
no automatic dispatch, retry, merge or release capability is added.

- **Provider health ledger (`coordination/provider_health.py`, H1)**: schema
  `aep-provider-health-v1` / `aep-provider-health-event-v1`. Persisted states
  `HEALTHY`, `RATE_LIMITED`, `QUOTA_EXHAUSTED`, `DEGRADED`, `IDENTITY_LOCKED`;
  derived read-only `HALF_OPEN` after cooldown. Host-observed structured events
  only (no model self-reported quota), strict HTTP/outcome consistency, bounded
  exponential cooldown, `timeout` recorded as `INDETERMINATE` with lifetime
  `indeterminate_count`, explicit `reset_identity_lock`, per-tuple state file
  with `expected_revision` CAS and bounded OS lock. A `HALF_OPEN` probe requires
  an atomic per-tuple probe lease bound to `config_digest`; lease expiry never
  counts as a provider failure. Threat model: `owner_id`/`lease_id` are logical
  correlation identifiers, not cryptographic capabilities; OS file permissions
  plus the per-state lock are the trust boundary.
- **Deterministic failover selection (`coordination/provider_failover.py`, H3)**:
  schema `aep-provider-failover-v1`. Read-only selection over the G1 admission
  registry and H1 snapshots; only admitted, healthy/half-open configs with an
  existing ledger record are eligible; ordering is `HEALTHY` before `HALF_OPEN`,
  sticky primary within the same tier, then explicit priority index, then
  `config_digest`; full per-candidate ineligible reasons and `AEP-H1-004` when
  none is eligible. Never acquires a lease or executes a request.
- **Cross-session handoff pack (`coordination/session_handoff.py`, H2)**: schema
  `aep-session-handoff-v1`. Canonical JSON truth source binding exact `HEAD`,
  repository root commit, clean worktree, controlled file SHA-256/bytes,
  optional G2 Anchor Pack pointer digests, optional G3 review state and a
  bounded structured delta; two-phase snapshot rejects observable concurrent
  changes; no-clobber atomic publish (never overwrites an existing target);
  `verify` is strictly read-only and returns structured per-error reports;
  `render` is a deterministic plain-text projection produced only after verify
  and never part of `handoff_sha256`.
- **Shared path safety (`coordination/_safe_paths.py`)**: POSIX dir_fd/openat
  traversal with `O_DIRECTORY|O_NOFOLLOW`; Windows symlink/reparse checks plus
  `GetFinalPathNameByHandleW` final-path verification and `fstat`/`lstat`
  identity comparison; unverifiable identity fails closed. Stable bounded reads
  reject changes during read; atomic writes fsync files (and POSIX parent dirs).
- **CLI**: new `coord-provider-health` (init/record/reset, mutating),
  `coord-provider-health-status`, `coord-provider-select`,
  `coord-handoff-pack` (mutating), `coord-handoff-verify`, `coord-handoff-render`
  (the last four declared read-only). JSON output is canonical/sorted; errors
  carry `ok/code/detail` with exit code 2.
- **Error catalog**: `aep-error-catalog-v1` extended from 19 to 27 codes with
  `AEP-H1-001..004` and `AEP-H2-001..004`.
- **Schemas**: four new schema files under `schemas/`; the existing seven JSON
  Schemas and `aep-handoff-packet-v1` are unchanged.
- **Review hardening (R24)**: failover output now carries explicit
  `execution_authorized: false` and `probe_lease_acquired: false` plus a strict
  `validate_plan`; schemas gained cross-field `allOf` constraints and are
  checked against deterministic generators built from Python constants;
  handoff build performs a third pre-publish snapshot and `render` verifies and
  renders a single loaded pack (no second-read window); POSIX base symlinks map
  to `symlink_or_reparse_rejected`; Windows hard-link policy is documented and
  tested; new multiprocess lease-fencing, snapshot-injection and schema
  bidirectional contract tests cover the independent-review evidence gaps.
- **Review hardening (R25)**: POSIX base directories are now opened by walking
  every component from `/` with `dir_fd` + `O_DIRECTORY|O_NOFOLLOW` (rejecting
  symlinked ancestors, not just the final component; `Path.resolve()` is never
  used to claim ancestor safety); Windows base ancestors are verified component
  by component; `verify_directory` is applied to H1 state roots, H2 repo roots
  and output directories. Multiprocess lease-race tests use a cross-process
  ready/go barrier and add a real OS-lock contention test; Windows 8.3/symlink
  tests now report SKIPPED with a reason instead of silently passing when a
  capability is unavailable.
- **Review hardening (R26)**: POSIX directory verification now binds opened
  handles to listed identities — every component opened during the dir_fd walk
  is `fstat`-ed and its `(st_dev, st_ino)` must match the previously listed
  component stat (including intermediate components of `_posix_open_parent`),
  so a stat/open replacement race fails closed with
  `directory_identity_mismatch` instead of silently following a swapped
  directory; `_verified_root` re-verifies the resolved path and compares the
  directory identity of the resolved path against the originally verified
  identity (`verified_root_identity_mismatch`), so `Path.resolve()` can no
  longer silently escape the verified root between verification and use;
  deterministic TOCTOU tests simulate both divergences across
  `verify_directory`/`file_lock`/`safe_read_bytes`/`build_handoff_pack`.
- **Review hardening (R27/R28)**: verified root identity now stays bound to
  actual use — `_verified_root` returns the verified `(st_dev, st_ino)`
  identity and every downstream consumer receives it: `safe_read_bytes` gained
  `expected_root_identity` (POSIX compares the `fstat` of the actually opened
  base directory fd; Windows compares `lstat` of the base before opening), so
  a root replacement between verification and use fails closed with
  `verified_root_identity_mismatch` instead of silently reading the new
  directory; `_git_state` re-checks the identity immediately before and after
  the git subprocess and rejects replaced roots (a same-privilege `A->B->A`
  oscillation completed entirely inside one git invocation window is
  explicitly documented as a residual limitation and is not claimed to be
  eliminated); `directory_identity` on Windows now rejects `st_ino == 0` with
  `identity_unverifiable`, matching `_verify_fd_identity` policy.  New
  injection tests cover   replacement after verification across build/verify/
  render, git pre/post identity bounding (git not invoked on mismatch), and
  read anchoring on both platforms.
- **Review hardening (R29/R30)**: Windows read identity semantics are
  explicitly contracted in two tiers — POSIX reads are fully anchored to the
  opened base fd identity, while Windows (no stdlib ``openat`` equivalent)
  provides verification-time identity anchoring only: pre-open identity
  check, final-path/file-identity verification, and a new post-read identity
  re-check mirroring the ``_git_state`` pre/post pattern, so a root
  replacement observable at either check rejects the read result and
  replaced-directory content never reaches the caller; the residual
  same-privilege windows that a stdlib-only implementation cannot close on
  Windows (between the final check and the actual open, and a fully
  intra-read ``A->B->A`` oscillation) are explicitly documented as known
  limitations and no POSIX equivalence is claimed.  A docstring contract test
  guards the guarantee-tier wording, and a Windows deterministic injection
  test proves a mid-read root replacement is rejected by the post-read
  re-check (with a normal-path control).
- **Review hardening (R30/R31)**: the handoff module docstring now states the
  per-platform read semantics from the first sentence (POSIX reads compare the
  actually opened base fd identity = continuous handle anchoring; Windows
  reads use pre-open/post-read path identity checks = verification-time
  anchoring only, not equivalent to POSIX), removing the unconditional
  fd-binding wording; a docstring contract test asserts the per-platform
  qualification and the absence of the old unconditional claim.  A Windows
  end-to-end test performs a REAL A->B directory replacement at the file-open
  injection point (real rename, real os.open/os.lstat preserved): the read
  then opens B's file (all file-level checks pass because the path now IS B)
  and only the post-read root identity re-check rejects the result, proving
  replaced-directory content never reaches the caller; the lstat-simulation
  test is kept as a unit-level reject-branch test.
- **Review hardening (R31/R32)**: the ``_verified_root()`` function docstring
  is also graded per platform (the last remaining unconditional
  "every subsequent git/file operation ... must observe the same identity"
  wording is removed): POSIX reads anchored to the actually opened base fd,
  Windows reads verification-time pre-open/post-read path identity checks
  only, git pre/post re-checks, and an explicit no-cross-platform-continuous-
  binding disclaimer; the docstring contract test now also guards
  ``_verified_root.__doc__`` against regression.

## 0.8.1 — Read-Only Diagnostics & Evidence Integrity (R21)

Pure-stdlib, read-only additions only; zero production behavior changes and zero
modifications to protected red-line files. No auto-dispatch, auto-merge or
auto-release capability is added.

- **Governance doctor (`aep doctor --governance`)**: schema
  `aep-governance-doctor-v1`. Reports red-line SHA-256 against the v0.8.0
  baseline, `safety_gate.SCHEMA` via AST parsing, seven canonical JSON Schema
  digests, model-admission config validity, lock residue, content-addressed
  Anchor Pack pointer integrity and G3 state sanity. Read-only with `mutations: []`;
  exits 2 only on FAIL.
- **Canonical error catalog (`diagnostics/error_codes.py`)**: schema
  `aep-error-catalog-v1`; structured `format_error` includes code, stage,
  decision, expected/observed, reason, suggested action, known external side
  effect and credential redaction.
- **Evidence coverage (`diagnostics/evidence.py`)**: schema
  `aep-evidence-coverage-v1`. Deterministic `classify_gate_log` marks
  `KNOWN_RACE_PASS_WITH_NOTE` only when the sole failure is
  `tests/test_coord_live.py:168`; any other or unparsable failure blocks.
- **Independent review helpers (`aep review bundle`, `aep review lint`)**:
  byte-bounded exact-commit review chunks with red-line hashes and `收到 k/N`
  protocol headers; offline structural verdict validator.
- **Read-only release preflight (`aep release check`)**: schema
  `aep-release-check-v1`. Checks red-line diff, SCHEMA constant and evidence
  coverage; never pushes, tags, merges or publishes; human authorization stays
  mandatory.

## 0.8.0 — Multi-Vendor Readiness Hardening (R19)

Adds three optional, offline, stdlib-only governance tools (approved by two
independent plan reviews, P0/P1/P2 = 0/0/0). No production auto-dispatch,
auto-merge or auto-release capability is added; model admission is advisory-only
and never grants execution permission.

- **Exact-tuple model admission (`coordination/model_admission.py`)**:
  registry schema `aep-model-admission-v1`, verdict schema
  `aep-model-admission-verdict-v1`. The admission key is the exact tuple
  `(provider, model_id, model_version, quant, enable_thinking, max_tokens,
  temperature, prompt_profile_sha256, model_artifact_sha256)`; `bool` is never
  accepted as `int`, temperatures normalize to finite floats, SHA-256 values
  require lowercase 64 hex, unknown/missing fields, duplicate ids, ambiguous or
  conflicting matches all fail closed; JSON registry/config parsing rejects
  duplicate object keys. `routing.classify_intent_with_proposal`
  now fails closed when a proposer is supplied without registry/config (missing
  registry/config never calls the proposer). There is no public unadmitted
  bypass flag: offline evaluation uses the separate private
  `routing._classify_intent_with_unadmitted_proposal` helper only. New
  `routing.classify_intent_with_admitted_proposal` binds the actual request:
  `propose_factory(normalized_config)` returns `(propose, request_config)` and
  the host re-normalizes and hashes `request_config`, refusing any mismatch
  (`proposer-config-mismatch`) with zero proposer calls.
  `routing_proposer.build_ollama_proposer_from_config` is the production-only
  builder and accepts no injected `ask`/`runtime_verifier`; it requires
  `provider=ollama`, verifies `prompt_profile_sha256` against the actual
  `build_prompt()` bytes, and brackets every `/api/chat` inference with pre/post
  checks of runtime `provider/model_id/model_version/quant/model_artifact_sha256`
  against Ollama's local `/api/tags` inventory plus a response `model` check.
  Any mismatch fails closed with `proposer-runtime-binding-failed:<reason>`
  (including inference-time `runtime_identity_changed` and
  `runtime_response_model_mismatch`). Audit fields distinguish
  `build_runtime_evidence_digest`, `request_runtime_evidence_digest`,
  `request_post_runtime_evidence_digest`, `runtime_evidence_status` and
  `observed_runtime_evidence_digest`; failed inference paths never reuse the
  build-time digest as a per-request digest, while actually observed pre/post
  evidence still reaches the final audit record. `request_precheck_pending` is
  an internal transient state never emitted in the audit.
  Test doubles use the private
  `_build_ollama_proposer_from_config_with_hooks`. `resolve_registry_path` documents that
  only the default fallback is CWD-independent. `aep route --propose` now requires
  `--admission-registry` and `--model-config` (`--propose-model` is only a
  consistency check). Baseline registry `config/model_admission.json` admits
  only Qwen3-4B `thinking=True, max_tokens=512, temperature=0.0` from the
  2026-12-27 evaluation and explicitly revokes the failing configs (4B
  thinking=120 / thinking=False and all 0.6B configs). New CLI:
  `coord-model-admission check|validate`.
- **Deterministic review transport state machine (`coordination/review_transport.py`)**:
  schema `aep-review-transport-v1`. Chunk states `PENDING -> SENT -> ACKED |
  SUPERSEDED_BY_FINAL`; `mark_sent` is idempotent for the same digest and
  rejects a different digest (`conflicting_chunk_digest`); `mark_acked` requires
  exact equality with `收到 k/N` within 64 chars (negated or decorated text such
  as `未收到 1/2` is rejected `invalid_ack`) and rejects conflicting ACKs;
  `finalize_with_verdict` is an explicit host action requiring every chunk sent,
  `min_chars` plus ordered required markers, marks still-unacked SENT chunks
  `SUPERSEDED_BY_FINAL` with the verdict digest, is idempotent for the same
  verdict and rejects a conflicting verdict. State-file mutations require
  `expected_revision` and serialize the whole read-check-write-replace critical
  section under a dedicated OS lock with bounded non-blocking polling on both
  Windows (`msvcrt.locking LK_NBLCK`) and POSIX (`fcntl.flock LOCK_NB`), with a
  finite non-negative timeout (`lock_timeout`), retrying only lock contention
  errors (other OS errors fail immediately as `lock_failed`); stale revisions
  return `revision_conflict` without lost updates, and corrupt state files fail
  closed. New CLI:
  `coord-review-state init|sent|ack|finalize`.
- **Immutable Anchor Pack publication (`coordination/anchor_pack.py`)**:
  schemas `aep-anchor-pack-v1`, `aep-anchor-pack-manifest-v1`,
  `aep-anchor-pack-pointer-v1`. Builds deterministic self-contained lane packs
  from same-lane previous verdict + shared/target-lane delta + artifacts, with
  bounded input reads (`max_input_bytes+1`, strict UTF-8, LF normalization),
  NFKC/zero-width/whitespace-normalized lexical scanning (strict for header and
  previous verdict, attribution/code-safe for delta and artifacts, session
  fingerprints and other-lane URLs), honest manifest fields
  (`forbidden_terms_scan_passed`, `cross_lane_isolation_proven: false`,
  `source_attestation: "caller-declared"`), canonical text bytes/SHA-256 plus
  source bytes/SHA-256 integrity checks for every material (memory materials
  cannot forge hashes) and hard size caps (no truncation).
  Publishes content-addressed immutable files
  `<prefix>.<pack_sha256>.txt` / `.manifest.json` and atomically swaps
  `<prefix>.latest.json` last under a per-prefix OS publish lock; old versions are
  never overwritten or deleted. Revision ordering fails closed: numeric
  revisions compare as integers, mixed numeric/non-numeric revisions are
  refused (`incomparable_revision`), non-numeric revisions require valid
  canonical UTC `generated_at` on both sides, older revisions raise
  `stale_publication`, and equal ordering keys with a different digest raise
  `version_conflict`; ordering is evaluated before any identical-digest shortcut,
  so an identical republish is `exists_identical` only when both pack and
  manifest digests match, and pointer/manifest fields are validated before use.
  The publish lock uses bounded finite polling on Windows and POSIX
  (`publish_lock_timeout`), retrying only lock contention errors (other OS
  errors fail immediately as `publish_lock_failed`). New CLI:
  `coord-anchor-pack build`.
- **Unchanged boundaries**: `tests/test_coord_live.py`, `safety_gate`, ledger
  30s lock/fsync, `native/` packaging, `SCHEMA` of `aep-winprobe-v1` and all
  existing offline behavior remain untouched; `--propose` now fails closed
  without an admission registry/config, and existing offline evaluation harness
  calls use the private unadmitted helper.

## 0.7.33 — Cross-platform LF-only SHA256SUMS Checksum Format Hotfix

Supersedes `0.7.32` with a one-line interoperability fix in `scripts/verify_winprobe_release.py`
(discovered by running real GNU `sha256sum -c` on the CI-published `winprobe-v0.2.0` assets):

- On Windows CI, `Path.write_text(..., encoding="ascii")` defaulted to `newline=None`, emitting
  CRLF (`\r\n`) line endings in `SHA256SUMS`. GNU `sha256sum -c` on Git Bash / Linux / macOS then
  failed (`No such file or directory`) because `\r` was treated as part of the filename.
  Python's universal-newline `read_text` masked the issue during the in-workflow self-check.
- Fix: write raw ASCII bytes `f"{digest}  {exe.name}\n".encode("ascii")` and verify raw bytes
  (`read_bytes()`, asserting no `b"\r"` and exact byte equality with the binary's SHA-256).
- Added regression assertions for exact LF bytes and explicit rejection of CRLF `SHA256SUMS`.
- The Rust sidecar binary itself is unchanged (`tool_version` stays `0.2.0`, schema stays
  `aep-winprobe-v1`); `winprobe-v0.2.0` CI-built & SLSA-attested binary remains valid and
  authoritative (`SHA-256 e9d7d6833bd929a083d8d9767065c4201b1e3ef30f6cca9c6fd86ffa926a4782`).

## 0.7.32 — aep-winprobe v0.2.0 Hardening and SLSA Build Provenance (R16)

Implements the dual-AI approved R16 scope on top of `0.7.31` (branch review and full
CI required before fast-forward to `main`; Rust sidecar `tool_version` bumped to
`0.2.0` while wire `schema` stays `aep-winprobe-v1`):

- **Class-60 `ReturnLength` bound (`main.rs`)**: `effective_return_len` rejects
  non-zero `ret_len > buf.len()` outright (no `min()` masking) and `effective_len < 16`,
  falls back to `buf.len()` only when `ret_len == 0`, and passes `effective_len` into
  `cmd_string_offset` (new Rust unit tests; `cargo test` 6/6 green on Rust `1.101.0`).
- **Handle-locked TOCTOU-safe hashing (`winprobe.py::_locked_hash`)**: on Windows opens
  the binary via `CreateFileW(GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING)` (no write or
  delete share, never invalid `0x8` flag), hashes through that handle and holds it open
  across spawn. Verified on real Windows: spawn succeeds under lock, rename/delete fail
  with sharing violation while locked, and succeed after release (no handle leak).
- **Bounded stdout/stderr and wall deadline (`winprobe.py::_execute_sidecar`)**: replaces
  unbounded `subprocess.run` buffering with streaming reader threads (`stdout` cap
  16 MiB, `stderr` cap 64 KiB) and a wall-clock deadline. Timeout/overflow reaps ONLY the
  exact owned child `Popen` handle (`_kill_own_sidecar` -> `proc.kill()`, never by name,
  PID lookup, tree or shell utility). `output_too_large` (detail `stdout`/`stderr`) takes
  precedence over `nonzero_exit`; bounded reader `join` after child exit fails closed with
  `reader_timeout` rather than deadlocking on inherited pipe handles or reporting success.
  All pre-existing fault-injection/fallback assertions preserved; `test_coord_live.py`
  untouched. `SafetyGuardTests` AST guard narrowed explicitly to the single audited
  `_kill_own_sidecar` helper (argument must be local `proc`; all other kill/terminate APIs,
  network imports, and `subprocess.run` remain banned).
- **S1 supply-chain provenance**: new isolated workflow
  `.github/workflows/winprobe-sidecar-release.yml` (top-level `contents: read`; job-scoped
  `attestations: write` + `id-token: write`) builds `aep-winprobe.exe` on `windows-latest`
  from the exact `GITHUB_SHA` with Rust `1.101.0` (`--locked --offline`, zero crate deps),
  verifies version/toolchain tri-sync and `SHA256SUMS` (`scripts/verify_winprobe_release.py`),
  attests via pinned `actions/attest` (`actions/checkout`, `actions/attest`,
  `actions/upload-artifact` all pinned to full 40-char commit SHAs), verifies the attestation
  with `gh attestation verify --signer-workflow ... --source-digest ...`, and on `winprobe-v*`
  tag pushes uploads + re-downloads + hash-verifies Release assets. No cosign, no system
  trust-store changes, no Defender exclusions, no runtime network provenance lookup,
  `native/` still excluded from core wheel.

## 0.7.31 — Cross-platform CI Hotfix for winprobe Sidecar (supersedes 0.7.30)

Cross-platform GitHub Actions (`ubuntu-latest` + `windows-latest` on Python `3.10` and
`3.12`, which runs `unittest discover` before `pytest`) caught platform assumptions
in `test_winprobe_sidecar.py` / `winprobe.py` that Windows-only local gates could not
see. **Use `0.7.31` rather than `0.7.30`** (`v0.7.30` tag kept immutable for audit):

- `winprobe.py`: module-level `WIN32_PLATFORM` guard (never monkeypatching `os.name`);
  `_ctypes_apis()` now raises domain `WinprobeError("unsupported_platform")` instead
  of bare `AttributeError: module 'ctypes' has no attribute 'WinDLL'` on non-Windows.
- `test_winprobe_sidecar.py`:
  - `tomllib` guarded with `try/except ModuleNotFoundError` for Python 3.10 (Cargo.toml
    zero-dependency check falls back to regex section parse without new dependencies);
  - sidecar fault-injection / fallback / Restart Manager unit tests patch
    `WIN32_PLATFORM=True` and mock `_snapshot_via_ctypes` with a valid envelope so all
    35 tests exercise identical assertions cross-platform (real hardware golden tests
    remain gated by `HAS_BINARY` and skip cleanly when Rust binary is absent);
  - added `CrossPlatformGuardTests` asserting typed `unsupported_platform` domain error.
- Verified on real Linux (WSL Ubuntu Python 3.12.3): `test_winprobe_sidecar.py` OK,
  endpoint/span/advisory suites (49 tests) OK; simulated `tomllib`-absent import OK.
- All v0.7.30 features and production red lines unchanged (no feature additions, no
  relaxation of existing safety tests; Rust binary source unchanged from v0.7.30).

## 0.7.30 — Supervisor Resilience, Process Governance, Advisory Shadow & Read-only Rust Sidecar

Six branches integrated on `origin/main` (`25758da`). Every branch received dual-AI
independent review (ChatGPT + Google AI Mode, fresh background sessions, no cross-AI
stance sharing). P0-A (`1c3fb88`) and P0-B (`4ad748b`) closed all Round 13 P0/P1 findings
and reached **unanimous dual-AI APPROVE (P0=0, P1=0, MERGE_TO_MAIN: APPROVED)** in Round 14
closure review (evidence archived in `longrun_issues` outside release tag).

Unchanged production red lines: model output is never ACK, quota proof, task success or
`safety_gate` passage; production auto-dispatch stays OFF; Stage D, TimesFM production
use and IRAC calibration remain NO-GO; port `52741` is `EXTERNAL_OWNED_DO_NOT_TOUCH`.

- **Supervisor shutdown decoupling & WP1 lock diagnostics (WP0/WP1, `3bf5dce`, DEFECT-AEP-7303/7304)**:
  decouple shutdown from L3 state writes; injective execution-scoped stop paths; explicit
  verified `TerminateJobObject` (kill-on-close flag removed); cross-process `stop.lock`
  for legacy markers; hardened Job lifecycle/release and tristate identity verification.
- **WP2 exit-3 singleton lock & console isolation (`ec2efe4`)**: singleton lock semantics,
  interpreter PID evidence, and console isolation flags for supervisor black-window avoidance.
- **DEFECT-AEP-7302 heartbeat timestamp contract (`e1c9930`)**: fix upstream timestamp
  contract on core-host heartbeats and fail closed on present-but-blank primary key.
- **Argus read-only process governance fusion (R12, `b8fb8f6`)**: read-only Argus MCP
  bridge and agent process graph; bound argv lease evidence to advisory scope with
  mandatory identity fields (`b8fb8f6` R12 trust boundary). Skill manifest regenerated.
- **P0-A read-only Rust `aep-winprobe` sidecar + Python adapter (`1c3fb88`)**:
  - Zero third-party crates, static MSVC build (`native/aep-winprobe`, excluded from core
    wheel); short-lived read-only child process (`PROCESS_QUERY_LIMITED_INFORMATION`),
    zero residency, automatic ctypes fallback on failure. Never packaged in core wheel.
  - Mandatory SHA-256 verification before execution (`sha256_required` / `sha256_mismatch`),
    no `PATH` search, explicit empty/missing `binary` never falls back to another binary.
  - Rust & Python `UNICODE_STRING` bounds helper (rejects offset `<16`, odd length,
    unaligned, `length > max_length`, `>65536`, `checked_add` overflow/out-of-bounds).
  - `verify_process_tree` O(n) iterative three-color cycle-safe verification.
  - Note on release asset: `aep-winprobe.exe` attached to GitHub Release is built locally
    with MSVC/rustup (`--locked`) and is **not Authenticode code-signed** (host has no code
    signing certificate); `SHA256SUMS` and mandatory runtime `AEP_WINPROBE_SHA256` check
    provide the integrity anchor. Operators must explicitly supply path + SHA-256.
- **P0-B advisory shadow replay, span extraction & endpoint policy (`4ad748b`)**:
  - `endpoint_policy.py`: loopback-only default, port `52741` hard-denied (override-proof),
    userinfo rejected, pure stdlib `ipaddress` IPv6 validation (Zone IDs `%` rejected,
    IPv4-mapped loopback recognized, canonical compressed form). Zero network imports
    (AST guard test unchanged).
  - `no_redirect_http.py`: dedicated LM Studio transport refusing all HTTP 3xx redirects
    (`RedirectRefusedError` on first 3xx, zero second-hop connection verified against
    real loopback redirector+sink servers for 301/302/303/307/308 to public, private and
    `127.0.0.1:52741` targets), environment proxies disabled, response <=4 MiB JSON object.
  - `advisory_shadow.py`: offline-first replay (`--live-lms` explicit opt-in); shared CLI
    `--timeout-seconds` / `--ttl-seconds` aligned with HTTP transport timeout and post-hoc
    batch latency budget (`timeout_semantics="post_hoc_latency_budget_not_hard_cancellation"`);
    `EphemeralModelSession` `--gpu off --ttl` with exact `--identifier` unload (never `--all`).
  - `span_extractor.py`: verbatim quote evidence; semantic token/compact blacklist for
    ACK/authorization/completion/alive/quota/safety-gate fields in both `field_specs` and
    model output; int64 bounds and digit-length limits; regex pattern length (<=256) +
    nested-quantifier guard and matched-text length (<=2000) limits. Output remains
    `advisory_only=True`, `action="report"`.
- **Non-blocking P2 follow-ups (explicitly deferred by dual-AI reviewers, not merged here)**:
  valid-return-length refinement for `NtQueryInformationProcess` ReturnLength; hash-to-exec
  TOCTOU hardening; bounded stdout read on sidecar; heuristic semantic blacklist regression
  expansion; regex overlapping-alternation subset tightening.

## 0.7.29 — Read-only Telemetry Sampling & TimesFM 2.5 Advisory

Conditional GO from Google AI Mode and ChatGPT (2026-12-24): first accumulate real,
equidistant telemetry before any foundation-model inference; IRAC confidence
calibration is explicitly NO-GO. No production auto-dispatch, no ledger/state-machine
edit, no new lock, no TimesFM dependency in core.

- **v0.7.29-A — `coordination/telemetry_sampler.py` + `forecast_baseline.py`** — pure
  stdlib read-only aggregation on 60s buckets by `(agent_id, metric)` across
  `heartbeat_gap_seconds`, `presence_age_seconds`, `delivery_latency_p50/p90_ms`,
  `wake_success_ratio`, `delivery_audit_gap_seconds`, `quota_exhausted_count` and
  `remaining_budget_units`. Missing is never zero (`value=None`, `is_observed=False`,
  explicit `quality_flags`); late events are never backfilled; `inactive_gap` masks
  idle windows; collector health is recorded independently from agent health.
  Series stages: `<32 INSUFFICIENT_HISTORY`, `32..127 SMOKE_ONLY`, `128..255
  SHADOW_ELIGIBLE`, `256..499 COMPARISON_ELIGIBLE`, `>=500 + >=3 active windows
  GO_ELIGIBLE`. Deterministic `last_value` / `rolling_median` / `ewma` /
  `seasonal_naive` baselines with rolling-origin backtest, no future leakage,
  MAE / MASE / Pinball / P10~P90 coverage / interval width / false-positive rate /
  lead time.
- **v0.7.29-B — `coordination/timesfm_advisory.py` + `timesfm_worker.py`** —
  advisory-only `aep-timesfm-advisory-v1` with `ADVISORY_ONLY=true`,
  `execution_started=false`, `EVIDENCE_CLASS=MODEL_PREDICTION` (or
  `STATISTICAL_BASELINE` on fallback), `NOT_OBSERVED_FACT=true`,
  `NOT_EXECUTION_AUTHORITY=true`. Isolated `.tools/timesfm-venv`, short-lived
  two-phase child process, separate 180s startup / 10s inference budgets, timeout
  kills child and degrades to baseline. TimesFM 2.5 `google/timesfm-2.5-200m-pytorch`
  (`Apache-2.0`) only; TimesFM 3.0 non-commercial weights hard-rejected
  (`LICENSE_VIOLATION_BLOCKED`). Fail-closed on irregular/gapped series, stale
  telemetry, distribution shift, NaN / quantile crossing / snapshot mismatch;
  command-shaped advisories stripped by safety gate.
- **CLI `coord-telemetry-forecast`** — `status`, `audit`, `sample`, `export`,
  `baseline evaluate`, `timesfm forecast`, `report latest`; `--auto-dispatch`,
  `--auto-checkpoint`, `--auto-failover` and `--apply-risk` are deliberately not
  implemented. Skill manifest ratchet: 148 commands / 112 documented /
  36 undocumented; `coord-skill-manifest check` `in_sync=true`.
- **v0.7.29-C — `coordination/forecast_artifact.py` + missing-bucket semantics** —
  `ForecastArtifactEnvelope` binds source snapshot, model weights hash, model
  revision, inference config and payload hash; consumer reads the exact bytes
  once and returns a typed `ValidatedAdvisory` (AT14~AT18, no hash-then-reopen
  TOCTOU); optional consumer-side HMAC key provides an independent trust root
  against forged envelopes (ChatGPT AT25) and `ValidatedAdvisory` is a frozen
  token-gated dataclass that cannot be constructed outside the consumer.
  Missing buckets are split by semantics (`OBSERVATION_MISSING`,
  `INACTIVE_GAP`, `NO_EVENT_IN_WINDOW`) with `segment_series` and no imputation;
  `regime_key = provider|delivery_mode` prevents mixed regime prediction.
  Windows child non-zero exit / CUDA crash maps to `WORKER_CRASHED` with
  `STATISTICAL_BASELINE` fallback, and timeout cleanup uses `taskkill /T /F`
  with exception swallowing.
- **Verification** — 55 deterministic adversarial tests across
  `tests/test_telemetry_sampler.py`, `tests/test_timesfm_advisory.py`,
  `tests/test_forecast_artifact.py` (ChatGPT AT14~AT24) and
  `tests/test_windows_worker_boundaries.py` (Google 3 boundary tests), including
  a real two-phase subprocess protocol test with injected fake worker,
  license/timeout/crash/NaN/quantile/snapshot/safety-gate fault injection;
  full regression `3900 passed / 17 skipped / 1279 subtests passed`,
  `PYTEST_EXIT=0`, zero fatal exceptions, zero safe-delete blocks;
  `coord-skill-manifest check` `in_sync=true`.
- **Release & final verdicts** — `2da61bf` / Tag `v0.7.29` / Release
  `https://github.com/love530love/agent-evolution-protocol/releases/tag/v0.7.29`;
  CI 5/5 on main (`51510821890`), tag (`51510846081`) and feature
  (`51510811453`). Google AI Mode: `PASS (Zero Blockers)` with 4 additional
  stage-D admission gates; ChatGPT: formal release `PASS / GO`, production
  TimesFM `NO-GO`, prediction-to-execution `NO-GO`, IRAC confidence calibration
  permanent `NO-GO`. Stage D gates and independent technical debts recorded in
  `docs/v0.7.29/TELEMETRY_FORECAST_CONTRACT.zh-CN.md` §6.

## 0.7.28 — Independent Review & Adversarial Consensus (IRAC)

Optional read-only review layer synthesising Google AI Mode (GO, TASK-011..013) and ChatGPT (GO with conditions, TASK-028A..028F) reviews of the "process roles, not job titles" proposal. Contract and traceability: `docs/v0.7.28/IRAC_CONTRACT.zh-CN.md`, `docs/v0.7.28/traceability-matrix.md`.

- **TASK-011 / 028A — Single-writer role guard** — `coordination/role_write_guard.py` plus `roles_scaffold.read_flow_policy`, `safety_gate.evaluate_role_write` and optional `PolicyExecutor(actor_role=..., single_writer_mode=..., coord_root=..., fence=...)`. `researcher` / `advisor_a` / `advisor_b` / `reviewer` writes are denied with `ROLE_READ_ONLY_VIOLATION`; `leader` cannot bypass the `ExecutionFenceContext`-bound executor path (`LEADER_WRITE_REQUIRES_FENCE`). Inert unless `single_writer_mode` is explicitly enabled.
- **TASK-012 / 028B/C — `coordination/blind_council.py` + `coord-blind-council`** — `ReviewEnvelope` bound to `fence_token` / `source_hash` / `artifact_hash`, L2 back-to-back advisor envelopes with identical source snapshot and no peer output, blind reviewer input whitelist, researcher fact/opinion separation, structured submissions, deterministic divergence matrix, `artifact_hash` TOCTOU check, evidence-independence degradation, conservative four-state verdict (`PASS` / `PASS_WITH_FINDINGS` / `BLOCKED` / `INCOMPLETE`); `INCOMPLETE` never interpreted as `PASS`. Optional record-only persistence uses the existing `state_store.state_lock`; no new state machine, second lock, ledger edit or auto-dispatch.
- **Skill manifest ratchet** — 147 commands / 111 documented / 36 undocumented; `coord-skill-manifest check` `in_sync=true`.
- **Post-review hardening (Google CONDITIONAL PASS / ChatGPT CONDITIONAL)** — fail-closed on undeclared or legacy roles in `single_writer_mode` (`FENCE_REQUIRED_FOR_WRITE`), recursive `REVIEWER_INPUT_LEAK` scanning, explicit `build_reviewer_input` whitelist projection, `assert_allowed_read_path` governance-directory/path-traversal rejection, and `finalize_verdict` recomputing `artifact_hash` plus atomic record write inside one `state_store.state_lock` critical section. OS-level process bypass (AT02/AT03/AT10) remains an explicitly disclosed L2 boundary.
- **Verification** — 48 deterministic tests covering T01..T12, F01..F10, Google's 4 boundary checks and ChatGPT's AT01/02/04/06/07; full regression `3845 passed / 17 skipped / 1279 subtests passed`, `PYTEST_EXIT=0`, zero fatal exceptions, zero safe-delete blocks; `coord-skill-manifest check` `in_sync=true`.

## 0.7.27 — Windows Reliability & Autonomous Handoff

Requested: harden Windows unattended reliability, add a project-bundled advisory-only local brain, and enable quota/liveness-driven bounded handoff without opening production auto-dispatch. Two external AI reviewers (ChatGPT + Google AI Mode) cross-aligned the contracts and release gate; see `docs/v0.7.27/` and `docs/v0.7.27/fault-injection-traceability-matrix.md`.

- **TASK-007 — Strict PowerShell 7 resolver (FI-01)** — `coordination/powershell7.py` unifies PATH → standard install roots → `PWSH7_MISSING` fail-closed; no silent fallback to Windows PowerShell 5.1. Replaced all adapter launch sites (`cli`, `commander_uia`, `ui_fallback`, `wake_daemon`, `transcript_patrol`, `relay/duty`, `agent_s_pc`, `deploy_check`, `windows_probe_doctor`). Added `audit_call_sites()` static coverage audit and `verify_pwsh7()` real version check. One documented legacy 5.1 isolation island remains: `wake_adapters/uia_session.ps1 → windows_ocr_compat.ps1` (UTF-8 OCR compat, file handoff).
- **TASK-008A — `coord-command-relay` on main CLI** — parser cloned from `relay/cli.py:build_parser()` to prevent drift; `coord_root(args)` honoured; skill manifest ratchet synced.
- **TASK-008B — Quota signal normalisation & idempotent failover (FI-02..FI-05)** — `coordination/quota_failover.py` reuses `relay/resources.py`, `liveness_sentinel.failover`, `command_handoff` and `state_store` L3 lock / `ExecutionFenceContext`; no second state machine or lock, `runtime/ledger.py` untouched. Six classifications, low-confidence OCR / UNKNOWN / RATE_LIMITED / AUTH_FAILED / TRANSIENT_ERROR audit-only, distinct `quota_exhausted` vs `no_heartbeat` yield reasons, `event_id` idempotency, `DISPATCH_RESERVED → CALLBACK_ATTEMPTED → ACKNOWLEDGED / OUTCOME_UNKNOWN` at-most-once dispatch, `STALE_FENCING_TOKEN` enforcement.
- **TASK-009 — Local advisory brain (FI-06)** — `coordination/local_brain_advisory.py` + `local_brain_worker.py` + `coord-local-brain analyze` on CLI. Cold-start budget (180s) separated from inference budget (15s); child killed and rule-fallback on either timeout. Four-section advisory output (`verified_facts` / `inferences` / `unknowns` / `recommended_actions`) with `advisory_only: true`, `execution_started: false`, `fallback_used`, `UNKNOWN_OPERATION` tagging, timing/fallback evidence, safety-gate + command-shape + `FI06_EXECUTION_SENTINEL` filtering. Real Qwen3-0.6B CUDA advisory verified on RTX 3090 via the project venv; strictly no execution, claim, wake, dispatch or schedule authority.
- **TASK-010 / 010B — Bounded dispatch & optional tray notice (FI-07..FI-09)** — `coordination/bounded_dispatch.py` enforces checkpoint requirement, per-event (1), candidate (2) and rolling-window (5/3600s) caps, capability filtering (`skipped_capability`), fire-stopped `NEEDS_HUMAN_ATTENTION` on wake failure or exhausted candidates, and inert `record_only` default sink. `coordination/tray_notification.py` writes redacted single-file requests; optional balloon uses pwsh7 with 2s timeout and degrades without affecting core state. Explicit B-stage `wake_daemon_sink(root, allowed_agents=...)` exists for isolated test environments only; production auto-dispatch remains closed.
- **Windows hands/feet reliability** — `physical_delivery.windows_probe()` now declares pointer-sized `restype`/`argtypes` for `GetForegroundWindow` / `GetWindowTextLengthW` / `GetWindowTextW` / `OpenClipboard` / `CloseClipboard` / `GetClipboardData` / `GlobalLock` / `GlobalUnlock` and guards `GlobalLock` pointers before `ctypes.wstring_at`, eliminating the 64-bit `Windows fatal exception: access violation` observed during full regression.
- **Skill manifest ratchet** — 146 commands / 110 documented / 36 undocumented; `coord-skill-manifest check` `in_sync=true`.
- **Verification** — isolated worktree with dedicated venv: full regression `3797 passed / 17 skipped / 1279 subtests passed`, `PYTEST_EXIT=0`, zero fatal exceptions, 45 collected cases (36 test functions) across 4 new test files; manifest ratchet in sync. Evidence status: locally verified and committed on the isolated feature branch; not yet merged to `origin/main` or tagged.
- **Known boundary (FI-10)** — C2/C7 asset governance contract is documented (`docs/v0.7.27/C2-C7-asset-governance-contract.md`) but the asset-governance entry point requires independent verifier review before activation; hashes alone are not treated as approval. D-01..D-05 risk IDs remain open pending independent verifier sign-off.

## 0.7.26 — Evidence & Reliability Release (multi-agent evidence, claim/convergence gates, timeout recovery and unified state writes)

Requested: close the unattended multi-vendor protocol gaps in one versioned, auditable release. Design frozen in `docs/coordination/V0_7_26_SPEC.zh-CN.md` (v4.1, independently reviewed by QoderCLI); per-task frozen designs in `docs/coordination/V0_7_26_TASK_004_DESIGN.zh-CN.md` and `V0_7_26_TASK_005_DESIGN.zh-CN.md`. Baseline measured on a clean `67dd117` (v0.7.25) tree with portable Python 3.13.12 (`-I -B -m pytest -q`): 3453 passed / 16 skipped / 1123 subtests passed / 2 failed (1 pre-existing environment failure + 1 export-tree-without-`.git` artifact); not adjusted to match any historical number. Final release tree: **3752 passed / 16 skipped / 1279 subtests passed / 1 failed** — the single remaining failure is the pre-existing, environment-related `tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway` (untouched module, reproduced independently; honestly disclosed, never hidden or disguised as passing).

- **TASK-001A — Shared state & execution fence foundation (`state_store.py`, `foundation/io.py`)** — a single registered L0–L3 lock hierarchy (`claims` / `evolution` / `liveness` / `state`) with thread-local order assertions, re-entrant acquisition, `ExecutionFenceContext` advisory pre-check against the read-only ledger (`compat` / `enforced`, `FENCE_UNVERIFIABLE`), `write_json_atomic` / `write_text_atomic` (unique temp + fsync + os.replace) and bounded Windows lock-jitter retry for WinError 5/32/33. Caller migration covered `cli.atomic_write` / `atomic_write_json`, `cli.coord_task_state`, `wake_daemon.save_state`, `coord_supervisor._save_state` and the conversation-journal cursor write. Fencing is advisory at the TASK-001A boundary; TASK-004 uses enforced mode on its own recovery-write path. This is not a claim that every AEP write path has strong fencing.
- **TASK-002 — Sub-Agent Evidence Protocol (`subagent_evidence.py`)** — independent schema `aep-subagent-run-v1`, `evidence/<TASK>/<RUN>/` layout, `evidence_sha256`, Windows path-containment checks, and three-role independence rules (`implementer` / `verifier` / `self_critic`; `UNKNOWN` never upgrades to `VALID`; chained derivation and same-run/same-output-hash violations → `INDEPENDENCE_VIOLATION`; same-parent siblings allowed). `validate_subagent_evidence`, `verify_task_evidence`, write-once manifest.
- **TASK-003 — Claim / Evidence / Convergence Gate (`convergence_gate.py`, `evolution_loop.py`, `cli.py`)** — Evidence Gate (`VALID` only, non-legacy; unique authoritative entry inside the `evolution/.lock` transaction plus `record_agent_result` fail-fast and `_event_verified` manifest recomputation), Claim Gate (objective test exit/failure records override verbal claims; `CLAIM_CONSISTENT` / `CONTRADICTED` / `INCOMPLETE` / `UNKNOWN`), and Convergence Gate (`CONVERGED_DONE` sticky stop, no new `CATFISH_CHALLENGE` after convergence; `--force-round` opens a human-authorized new round with `inherits_verified=False`; `coord-convergence-override` audit never rewrites status/evidence or reopens `CONVERGED_DONE`). Round state (`rounds` / `challenge_results` / `challenge_rounds` / `round_audit` / `stale_round_events`) commits in the same `save_state` transaction with rollback; old-round late events are intercepted before any gate/supervisor/task write.
- **TASK-004 — Timeout Artifact Recovery & fencing (`timeout_recovery.py`, `wake_daemon.py`, `coord_supervisor.py`, `cli.py`)** — strict state machine `RUNNING → TIMEOUT_DETECTED → RECONCILING → {TIMEOUT_WITH_ARTIFACTS | TIMEOUT_NO_ARTIFACTS | WAITING_FOR_TERMINATION} → FENCING_REQUIRED` with full `history` transition-chain replay; three timeout kinds by ownership (`DELIVERY_TIMEOUT` 60s / `AGENT_EXECUTION_TIMEOUT` 600s clamped 30..86400 / `ARTIFACT_RECONCILIATION_TIMEOUT` 120s), none of which proves the subtask or old executor stopped; termination whitelist (this execution's own child + held process handle / process group / job object + PID-and-creation-time identity + grace period; name-similarity / foreign / desktop / bridged clients refused, lease release + handover only; identity-unverifiable fallback uses the held `Popen` handle, never PID-based `taskkill`, audited with `authorized=False` + `fallback` + measured `wait_seconds`); harvest record (`aep-timeout-harvest-v1`) with SHA-256 manifest, independent re-verification, `files_changing`, residual processes, workspace diff, logs/exit status and association checks (pure-policy `validate_harvest` recomputes `complete`, disk verification lives in `collect_harvest` + enforced fencing + Evidence/Claim Gate); fenced persistence (always `enforced`, no `compat` bypass) and monotonic replacement fence; `evaluate_recovered_result` composes TASK-002 Evidence Gate + TASK-003 Claim Gate so `TIMEOUT_WITH_ARTIFACTS` is never success and late/cross-round results cannot reopen `CONVERGED_DONE`; external side effects are `NOT_EXACTLY_ONCE` with deterministic `idempotency_key`. `wake_daemon` adapter `TimeoutExpired` → `DELIVERY_TIMEOUT` receipt (`UNCERTAIN`, no replay) and shared claim clamp; read-only `coord-timeout-recovery` CLI.
- **TASK-005 — Remaining coordination state convergence (`state_store.py`, `approvals.py`, `evolution_loop.py`, `policy_executor.py`, `bridge.py`)** — added `task_state_path` + `update_task_state` (L3 `state` lock + atomic RMW + optional enforced fencing + reserved-name rejection) and converged all five `task_states/<TASK>.json` write sites (`cli.coord_task_state`, `approvals._update_task_state`, `evolution_loop._update_task_state_for_destruction`, `policy_executor.suspend_confirmation`, `bridge` `task-state`). `approvals` re-checks file existence under the L3 lock and aborts via sentinel on a vanished task state; 4-process direct L3 contention test verifies no lost updates. `runtime/ledger.py` untouched; no second lock system; no reimplementation of TASK-002/003/004 gates.
- **Skill manifest ratchet** — `coord-timeout-recovery` registered read-only; `docs/coordination/{SKILL.md,skill-manifest.json}` regenerated in sync (143 commands / 107 documented / 36 undocumented; undocumented ceiling unchanged at 36).
- **Release traceability & test-honesty boundary** — version pinned in three places (`__init__.py`, `pyproject.toml`, `tests/test_version_consistency.py`); unit/Mock contract tests are distinct from Provider Adapter integration and real Arena execution — Mock pass is not reported as live-machine pass, and uncovered providers are marked untested. The single pre-existing `test_windows_job` failure is carried forward unchanged. CI matrix: Ubuntu/Windows × Python 3.10/3.12 + offline Windows 3.13 desktop-SDK job (5/5).

## 0.7.25 — Tray/supervisor linkage, log rotation, standard delivery bridge and zero-damage smoke demo

Requested: finish the last three Windows long-run experience gaps from v0.7.24 without adding new protocol concepts — tie the system tray to `coord-supervisor` (start/stop/open cockpit from the tray, read `status --json`), rotate supervisor child logs by size, ship a standard structured physical-delivery bridge (`coord-bridge-deliver` + adapter template), and add a zero-damage end-to-end smoke demo (`coord-smoke-demo`). Design and operations: `docs/coordination/TRAY_BRIDGE_SMOKE_20261225.zh-CN.md`; deployment guide upgraded to v0.7.25: `docs/coordination/WINDOWS_UNATTENDED_GUIDE_20261223.zh-CN.md`.

- **Tray ↔ `coord-supervisor` linkage (`scripts/aep-tray.ps1` + `scripts/aep-tray.strings.json`)** — the ASCII-only tray script now resolves the portable runtime from `runtime/python-runtime.json` and calls the CLI hidden with an 8s hard timeout (`Get-AepPythonPath`, `Invoke-AepCli`). `Get-SupervisorStatus` parses `coord-supervisor status --json` (validating `schema: aep-coord-supervisor-v1`), `Get-SupervisorSummary` merges `running` and per-component `alive` into the menu/tooltip (`SUPERVISOR_RUNNING` / `SUPERVISOR_STOPPED` / `SUPERVISOR_UNKNOWN`). New context-menu items: start the supervisor in the background (`coord-supervisor run --workspace <repo>` hidden), gracefully stop it (`coord-supervisor stop --reason tray-stop`), and open the local Cockpit page (`cockpit.url` from the status report, falling back to `http://127.0.0.1:8765/`; the page embeds the random token so no manual lookup is needed; `cockpit.enabled == false` shows a hint). Double-click shows the three-component summary, cockpit URL and `token_hint`. Existing Core-host contracts (STA check, startup receipt, `schtasks.exe /Query`, heartbeat freshness, `CORE_HEALTHY`/`CORE_STALE`, no `Get-ScheduledTask`, no `[System.Drawing.Icon]::FromFile`) are preserved; `aep.ps1` keeps forwarding every argument to the package so the new subcommands work through it unchanged.
- **Supervisor child-log size rotation (`coord_supervisor.py`)** — new pure-stdlib `rotate_log(path, *, max_bytes=LOG_MAX_BYTES, backups=LOG_BACKUPS) -> bool` with `LOG_MAX_BYTES = 5 * 1024 * 1024` and `LOG_BACKUPS = 3`: when a log reaches 5MB it is renamed to `<stem>.1.log`, older backups shift up, anything beyond 3 backups is deleted; missing/unreadable paths and directories return `False` without raising. `_start_component` calls it before opening the append handle, so a 7×24 supervisor never fills the disk (at most ~20MB per component). Both constants and `rotate_log` are exported in `__all__`.
- **New `coordination/desktop_bridge_runner.py` + `aep coord-bridge-deliver`** (`schema: aep-desktop-bridge-v1`) — the reference structured physical-delivery bridge. Default is a safe `--dry-run` (observer before_probe + safety gate only: no clipboard write, no focus, no keys, no sleep, no approval consumed); `--apply` performs controlled clipboard write → window focus → Ctrl+V → Enter → settle sleep (default 0.6s) → observer after_probe → `physical_delivery.build_receipt` grading. The payload is always forced through `safety_gate.evaluate_plan_step("type", ...)` in managed mode (`smart` or `always`; `turbo` is refused): `deny` never dispatches (`SAFETY_DENY:<reason>`), `confirm` builds an `aep-confirmation-block-v1` and requires `--approval-id` consumed once via `approvals.consume_token` with matching task/step/operation/rule (missing, wrong-scope or replayed tokens stop with `NEEDS_CONFIRMATION`). Driver failures fail closed (`CLIPBOARD_FAILED` / `FOCUS_FAILED` / `PASTE_FAILED`; Enter failure keeps `dispatched: true` with `SEND_KEY_FAILED`). Output is ONE JSON line carrying `before_probe`, `after_probe`, `marker`, `action`, `dispatched`, `error`, `expected_hwnd`, `safety`, `confirmation`, `approval_consumed` and the `physical_delivery` receipt, so `wake_daemon.structured_wake_evidence` parses it and grades `DELIVERY_VERIFIED` / `DISPATCHED` / `FAILED`. All side-effecting primitives (`observer`, `clipboard`, `focus`, `paste`, `send_key`, `sleep`) are injectable; defaults are Windows ctypes implementations and fail closed off Windows.
- **New `templates/wake_bridge_adapter.ps1`** — copy to `<COORD>/wake_adapters/<agent>.ps1` for Qoder / Claude Desktop / Cursor / Codex: reads `-WakeFile`, takes `deliver_text`, defaults marker to `AEP-WAKE-<id>`, runs `coord-bridge-deliver --apply` through the portable runtime (`-DryRun` for preview, `ProcessStartInfo.ArgumentList`, 55s timeout), prints the last stdout JSON line verbatim, exits 0 only when `dispatched` is true, and emits a structured `dispatched: false` failure receipt with exit 1 on any error.
- **New `coordination/smoke_demo.py` + `aep coord-smoke-demo`** (`schema: aep-smoke-demo-v1`) — zero-damage end-to-end demo in a fresh temp directory (cleaned by default, `--keep` retains; an explicit `--coord-root` must not exist or be empty, otherwise it is refused and left untouched). Five stages: roles scaffold (commander pool `qoder` → `codex`), publish a user instruction to the shared feed, safety-gate confirm floor → suspend → approve → `resume_hint` → one-time token consumed and replay rejected, commander quota exhaustion → failover brief to `codex` with checkpoint + hash-chained audit (liveness then reports `QUOTA_EXHAUSTED`), verified result → catfish challenge plus three consecutive failures → creative destruction with `handoff.subagent_fanout.required == true`. Finishes in well under five seconds with no desktop input, subprocess or sleep; text checklist (`[OK]/[FAIL]`, `RESULT: PASS`) or `--json`.
- **CLI and documentation ratchet** — new `coord-bridge-deliver` (`--agent/--text/--marker/--window/--expected-hwnd/--policy/--settle-seconds/--apply/--dry-run/--approval-id/--task`) and `coord-smoke-demo` (`--keep/--json`, plus global `--coord-root`), both with full descriptions and classified `mutating`; definition-level descriptions added to `coord-reasoning`, `coord-capability-plan`, `coord-mechanism-audit`, `coord-evolution`, `coord-volley-plan`, `coord-battle-order`, `coord-onboarding` and `coord-guided-retry`. Skill manifest regenerated: **141 commands, 105 documented, 36 undocumented**; `tests/test_skill_manifest.py::UNDOCUMENTED_CEILING` lowered **44 → 36** and the absorption doc counts updated.
- **Tests** — new `tests/test_coord_supervisor_log_rotation.py` (10), `tests/test_desktop_bridge_runner.py` (23 + 1 skipped on Windows), `tests/test_smoke_demo.py` (13), `tests/test_aep_tray_supervisor_link.py` (7). Full suite: 3,476 passed, 12 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`).
- **Known boundaries** — the tray spawns the portable CLI for each 15s status poll (hidden, 8s timeout) and cannot start the supervisor elevated (it runs at the user's integrity level, same as `aep.ps1`); log rotation runs only when a component is (re)started, so a single endlessly-running child that writes >5MB without exiting is not rotated mid-flight; the bridge focuses by exact HWND or visible-window title substring and refuses to paste when the foreground check fails (Windows foreground-lock may require the target to be unlocked); the bridge safety gate judges the payload text and treats Ctrl+V/Enter as fixed transport keys; the smoke demo is a local, deterministic simulation of the loop (no real clients, no network, no desktop input).

## 0.7.24 — One-process supervisor, Sub-Agent fan-out contract and read-only cross-machine federation

Requested: make long-running Windows unattended operation one-process instead of three terminals, codify the in-session Sub-Agent fan-out contract as a default handoff field, and add a pull-only read-only federation of remote cockpit snapshots into the local control tower. Design and boundaries: `docs/coordination/SUPERVISOR_FANOUT_FEDERATION_20261224.zh-CN.md`; deployment guide upgraded to the supervisor flow: `docs/coordination/WINDOWS_UNATTENDED_GUIDE_20261223.zh-CN.md`.

- **New `coordination/coord_supervisor.py` + `aep coord-supervisor [run|status|stop]`** (`schema: aep-coord-supervisor-v1`) — one-process watchdog for the three coordination components (`wake` = `coord-watch`, `evolution` = `coord-evolution-loop --watch`, `cockpit` = `coord-cockpit`). Named `coord_supervisor` because `coordination/supervisor.py` is the older commander-tick supervisor (`runtime/aep-supervisor.heartbeat.json`), whose contract is untouched. State lives under `<COORD>/supervisor/` (`state.json` atomic, `audit.jsonl` append+fsync, `stop.json`, `supervisor.lock`, `logs/<component>.log`). Single instance via `wake_daemon.SingleInstanceLock`: a second run prints `{"status": "ALREADY_RUNNING"}` and exits 3 without spawning anything. Children run as `[python, -m agent_evolution_protocol, --coord-root <root>, <subcommand>, ...]` in their own process group (Windows `CREATE_NEW_PROCESS_GROUP`, POSIX `start_new_session`), with `_child_env` adding the package parent to `PYTHONPATH` for src layouts; `--no-cockpit` / `--no-evolution` omit a component and mark it `disabled`; `--evolution-apply` adds `--apply`; `--token` pins the cockpit token (default random per run). Crash self-healing: every unexpected exit (including spawn failure) appends `component_exited` (`exit_code`, `uptime_seconds`, `failures`, `backoff_seconds`, `next_restart_at`, `error`) and restarts after `min(backoff_max, backoff_base * 2**(failures-1))` (defaults 1s base, 30s cap); a child that ran at least `healthy_seconds` (default 60s) resets `failures` to 1. Cascade shutdown on `SIGINT`/`SIGTERM`, a `stop.json` marker (`coord-supervisor stop`), or injected `stop_event`/`max_cycles`/`max_seconds`: each child gets `terminate()` then `wait(grace_seconds)` (default 5s) then a whole-tree kill (Windows `taskkill /PID <pid> /T /F`, POSIX `killpg(SIGKILL)`, fallback `proc.kill()`); audit records `component_stopping` / `component_stopped(forced)` / `supervisor_stopped`, `stop.json` is cleared, lock released and signal handlers restored. `status_report(root)` is a read-only projection merging `state.json` with `process_identity.alive(pid)` (`running`, per-component `alive`, `cockpit.url`, `cockpit.token`, `token_hint`, `audit_tail`); `render_status()` prints the human-readable form for the tray; `status --json` is the tray contract.
- **Sub-Agent Fan-Out contract (`subagent_fanout`)** — `role_contract.subagent_fanout_spec(required=False, roles=None, min_proof=None)` produces `schema: aep-subagent-fanout-v1` with the recommended role split `implementer` / `verifier` / `self_critic` and a per-role minimum proof package (`per_role: 1`, `kinds: [command_output, test_result, file_diff]`); every string is checked with `_neutral` and role ids / proof kinds are token-validated, so a brief can never smuggle a path or shell command through the new field. `role_contract.handoff_brief(..., subagent_fanout=None)` omits the key when `None` (existing briefs stay byte-identical) and normalises a bool or object into `brief["subagent_fanout"]` (roles de-duplicated, string `min_proof` becomes the note). `evolution_loop._trigger_destruction` always attaches `subagent_fanout={"required": True}` to the successor brief after `CREATIVE_DESTRUCTION`, and `_issue_challenge` puts `subagent_fanout` (`required: true`) into the `CATFISH_CHALLENGE` feed event `raw_hook` for high-difficulty dispatches. `cli.natural_join_text()` (`AEP_JOIN.md`), the `workspace_init --agents-md` join block and the repository `AGENTS.md` now state the contract; root `AEP_JOIN.md` was regenerated with the same generator. `python -m agent_evolution_protocol.federation.handoff_cli brief` gains `--fanout` (`required: false`) and `--require-fanout` (`required: true`).
- **New `coordination/federation_sync.py` + `aep coord-federate pull|list`** (`schema: aep-federation-sync-v1`, peer record `aep-federation-peer-v1`) — pull-only read-only federation. `pull --peer-name <name> --source <file|directory|http(s) URL> [--timeout S]` fetches a remote `coord-cockpit --state-only` snapshot (HTTP GET via `urllib.request`, default timeout 10s, 2 MiB cap; a directory is searched in the order `cockpit-state.json`, `state.json`, `snapshot.json`, `<peer_name>.json`, then a single unambiguous `*.json`), gates it on `schema == aep-cockpit-state-v1` plus object `liveness`/`feed`/`summary` and a non-empty `at`, hashes the exact bytes (SHA-256), and atomically writes `<COORD>/federation/peers/<peer_name>.json` carrying `source`, `source_kind`, `source_resolved`, `source_sha256`, `fetched_at`, `snapshot_at`, slimmed `remote` (liveness summary + agents, feed counts + last 20 events, `summary`, task/claim/approval counts, `hold`), `verify_receipts` extracted from remote `agent_result` feed events and a `receipt` also appended to `federation/pull_receipts.jsonl`. `peer_name` is lowercased and must match `^[a-z0-9][a-z0-9_.-]{0,63}$` (rejects separators and `..`). Invalid sources/schemas/oversized payloads raise `FederationError` and write nothing; local ledgers (`messages/`, `task_states/`, `claims/`, `approvals/`, event logs) are never touched. `list` is read-only and flags `stale` (snapshot older than 6h) with `age_seconds`. `cockpit_server.collect_state()` gains a top-level `peers` list from `federation_sync.peer_summaries()` without changing the `summary` keys, and the embedded page gains a collapsible 「联邦节点（Remote Peers）」 panel (`<details id="peersPanel">`, `renderPeers()`) showing FRESH/STALE, HOLD, sha256 prefix, liveness/task/claim/approval counts and verification receipts.
- **CLI and documentation ratchet** — new `coord-supervisor` (`run|status|stop`, `--json`, `--workspace`, `--interval`, `--port`, `--token`, `--threshold`, `--evolution-apply`, `--no-cockpit`, `--no-evolution`, `--reason`) and `coord-federate` (`pull --peer-name --source [--timeout]`, `list [--json]`); `status`, `workspace-init`, `inspect`, `join`, `route`, `coord-bootstrap`, `coord-ack-message`, `coord-process-probe`, `coord-capabilities`, `coord-session-set` and `coord-wake-status` gained definition-level descriptions. Skill manifest regenerated: **139 commands, 95 documented, 44 undocumented**; `tests/test_skill_manifest.py::UNDOCUMENTED_CEILING` lowered **55 → 44** and `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` counts updated. `coord-federate` and `coord-supervisor` are declared `mutating` (not read-only).
- **Tests** — 80 new: `tests/test_coord_supervisor.py` (18), `tests/test_subagent_fanout.py` (27), `tests/test_federation_sync.py` (35). Full suite: 3,422 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed.
- **Known boundaries** — the supervisor hosts the three coordination processes only (not desktop clients, not the tray UI); child logs are append-only and not rotated; `stop.json` is cooperative and polled (default 0.5s) and a stale marker left by a hard-killed supervisor is consumed on the next start; federation is a snapshot pull, not a live stream, and does not forward approvals or wake remote nodes; `subagent_fanout` is a declared contract and proof threshold, not an enforced sandbox, and subagent output is still reviewed by the main session.

## 0.7.23 — Approval auto-resume, red-queen/catfish evolution loop and a local Windows cockpit

Requested: tie the v0.7.22 pieces into a closed unattended loop on Windows 11 — an approval should resume the suspended task automatically with its one-time token, verified/failed results should drive catfish falsification and creative destruction, and a human should be able to watch the fleet and approve steps from a zero-dependency local page. Design and operations: `docs/coordination/EVOLUTION_LOOP_COCKPIT_20261223.zh-CN.md`; deployment guide: `docs/coordination/WINDOWS_UNATTENDED_GUIDE_20261223.zh-CN.md`.

- **Approval auto-resume context** — `approvals.decide` now attaches `resume_hint = {approval_id, task_id, target_agent}` to the `APPROVED` feed announcement's `raw_hook` (and returns it in the result dict); a `REJECTED` decision carries `resume_hint: null` and no feed item gets a `resume_hint` key. `shared_feed._journal_item` passes `raw_hook` through and lifts a dict `resume_hint` onto the feed item; `wake_daemon.high_priority_events` carries it onto the wake event.
- **Token injection into the executor brief** — `role_contract.handoff_brief(..., approval_id="", negative_constraints=None)` validates the token against `[A-Za-z0-9][A-Za-z0-9_.-]{3,127}`, attaches `approval_id` + `resume = {approval_id, one_time: true, note}` and sanitises up to 50 `negative_constraints` through `_neutral`. `wake_daemon.resume_hint_for(root, agent, event)` only accepts a hint whose approval exists, is `APPROVED`, is not consumed and targets this agent (or has no target); `handoff_for_resume` builds the `successor` brief with the token and task id; `wake_text(..., resume=)` appends `[resume approval_id=... task=...]`; `watch_pass` reports `resume_hint` in `woken`/`dry-run` rows and attaches `handoff` on success. `PolicyExecutor(approval_root=..., approval_id=brief["approval_id"])` consumes the token once; a spent token is never injected again and a replay is refused with `APPROVAL_ALREADY_CONSUMED`.
- **New `coordination/evolution_loop.py`** (`schema: aep-evolution-loop-v1`, read-only by default) — `record_agent_result(root, task_id=, agent=, verified=, outcome=, evidence=, summary=, reason=, constraints=)` appends a `kind="result"` journal event (`raw_hook.kind="agent_result"`). `evaluate` and `process(apply=False)` are pure read-only projections (`actions` show `DRY_RUN` / `NO_CATFISH_CANDIDATE` / `NO_CANDIDATE`); `process(apply=True)` runs under `evolution/.lock` and updates `evolution/state.json` (`processed_events`, capped at 500, idempotent). A verified result clears the task's failure streak and issues a `CATFISH_CHALLENGE` (`legion_ledger.challenge` + `[CATFISH_CHALLENGE]` feed announcement) to a `pools.catfish` candidate that is not the source agent. Consecutive failed/refuted results reaching the threshold (default 3) trigger `CREATIVE_DESTRUCTION`: write-once archive `evolution/archive/<task>/<id>.json` (task state, claim, failures, constraints), owner-checked `liveness_sentinel.release_claim`, `task_states/<task>.json` reset to `ready` / `owner=""` / `blocked_reason="CREATIVE_DESTRUCTION:<id>"` with `negative_constraints` and `destruction_id`, write-once destruction record `evolution/destructions/<id>.json` carrying the successor handoff brief and `coord-claim` command, and a `[CREATIVE_DESTRUCTION]` feed announcement targeting the new candidate (executor pool minus the failed agent, preferring `ONLINE_IDLE`). Distilled constraints strip path/shell punctuation; constraints that still trip `role_contract._neutral` are omitted from the brief (full list stays in the record). `run_loop` prints one `EVOLUTION_PASS` JSON line per pass (`--once` or `--watch`).
- **New `coordination/cockpit_server.py` + `aep coord-cockpit`** (`schema: aep-cockpit-v1`) — standard-library `ThreadingHTTPServer` serving one inline HTML/CSS/JS page (no build step, no CDN): four-state liveness matrix, feed with category filters, tasks and claims, pending approvals with Approve/Reject, and a HOLD/Resume switch. `collect_state` is strictly read-only (liveness, feed, tasks, claims, approvals, roles, commander pool, hold, summary). The server refuses any bind address other than `127.0.0.1`; every POST requires `X-Cockpit-Token` compared with `hmac.compare_digest` (missing/wrong → 403 `FORBIDDEN`). Approve/Reject call `approvals.approve/reject` (never bypassing the lock or audit): `ALREADY_DECIDED` → 409, other `ApprovalError` → 400. `set_hold(root, held, actor=, reason=)` writes `cockpit/hold.json` under `cockpit/.lock` and appends `cockpit/hold_audit.jsonl`; `wake_daemon.watch_pass` checks `is_held` first and returns `held: true` with every `ONLINE_IDLE` agent skipped as `global-hold` without writing wake state. `--state-only` prints one read-only snapshot.
- **New `coordination/windows_probe_doctor.py` + `aep doctor --windows-probe`** (`schema: aep-doctor-windows-probe-v1`) — read-only checks for `platform`, optional `uia` (`uiautomation`), optional `ocr` (`rapidocr_onnxruntime`), optional `screenshot` (Pillow `ImageGrab`), required `clipboard` (`OpenClipboard`), required `powershell_policy` (`Get-ExecutionPolicy` not `Restricted`/`AllSigned`) and required `roles_json` (exists, readable, schema, non-empty commander/executor/catfish pools, commander declared). `ok = all required pass`; `ready = ok and (uia or ocr)`. Every check carries `detail` and a concrete `fix`; top-level `guidance` aggregates fixes; probe callbacks are injectable and exceptions become failed checks instead of raising.
- **CLI and documentation ratchet** — new `coord-evolution-loop` (`--once/--watch/--interval/--apply/--threshold/--workspace`) and `coord-cockpit` (`--host/--port/--token/--workspace/--state-only`); `doctor` gains `--windows-probe`; `coord-status`, `coord-digest` and `coord-send` gained definition-level help/description. Skill manifest regenerated: **137 commands, 82 documented, 55 undocumented**; `tests/test_skill_manifest.py::UNDOCUMENTED_CEILING` lowered **59 → 55** and `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` counts updated.
- **Tests** — 66 new: `tests/test_evolution_loop.py` (22), `tests/test_wake_resume.py` (12), `tests/test_cockpit.py` (14), `tests/test_windows_probe_doctor.py` (18). Full suite: 3,342 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed.
- **Known boundaries** — `coord-evolution-loop --watch` is polling based and does not replace OS-level service hosting; the cockpit token is random per process (fixed `--token` is for local scripts/tests); the global HOLD stops `coord-watch` wakes only and does not cancel already-running client sessions; auto-resume only works if the executor reads `approval_id` from the handoff brief; `doctor --windows-probe` never installs packages or changes the execution policy; creative destruction falls back to the first executor-pool candidate when no `ONLINE_IDLE` probe is available and still relies on `coord-watch` to wake that candidate.

## 0.7.22 — Approval consumption loop, layered Windows UIA/OCR observation and structured wake evidence

Requested: close the v0.7.21 known gaps so an unattended Windows run can finish the last mile: a suspended `NEEDS_CONFIRMATION` task had no audited way to be approved or rejected, `windows_probe()` could not supply `composer_text`/`conversation_text` without an external driver, `coord-watch` treated structured physical-delivery evidence as "no evidence" and tripped the 3-failure breaker, and `shared/roles.json` had a reader but no writer. Design and operations: `docs/coordination/APPROVALS_WINDOWS_OBSERVER_20261220.zh-CN.md`.

- **New `coordination/approvals.py`** (`schema: aep-approvals-v1`) — completes the managed confirmation loop with three invariants. (1) **Request records are immutable**: `approvals/<id>.json` (written by `policy_executor.suspend_confirmation`) is never rewritten; a decision is a separate `approvals/decided/<id>.json` (`aep-approval-decision-v1`) created with `open("x")` + `fsync`, so a second decision raises `ALREADY_DECIDED:<id>` instead of overwriting history; token use is a separate `approvals/consumed/<id>.json` (`aep-approval-consumption-v1`), also write-once. (2) **Hash-chained audit**: `approvals/audit.jsonl` is append-only (`open("a")` + `fsync`) with `prev_sha256` / `event_sha256` over `APPROVED` / `REJECTED` / `CONSUMED`. (3) **All writes under `approvals/.lock`** (`workspace_lock`, cross-process/cross-thread). `approve` unblocks `task_states/<T>.json` (`phase` → `in_progress` when an owner/claim exists, else `ready`; `human_required=false`; `blocked_reason` removed; `approval_id`/`approval_status`/`approved_at`/`approved_by` recorded) and appends a `shared_feed` announcement (`actor=system`, `raw_hook.origin=approvals`, `approval_id`/`task`/`owner`) that `coord-watch` sees as an unread `announcement`; `reject` keeps the task `blocked` with `blocked_reason=APPROVAL_REJECTED[:note]`, sets `human_required=false`, announces the rejection, and the rejected token can never be consumed (`NOT_APPROVED`). `consume_token(...)` checks the request exists, the decision is `APPROVED`, it is unconsumed, and task/step/operation/rule all match (else `APPROVAL_SCOPE_MISMATCH:*`), writes the consumption marker under the lock, and appends a `CONSUMED` audit line — a replay (even concurrent) raises `APPROVAL_ALREADY_CONSUMED:<id>`.
- **New `aep coord-approvals list|approve|reject`** — `list [--json] [--all]` is read-only (pending only by default; rows carry `id`, `task_id`, `rule`, `reason`, `question`, `allow_label`, `created_at`, `step_index`, `operation`); `approve --id <ID> --actor <human|commander> [--note]` and `reject ...` record the write-once decision. `coord-approvals` is declared `mutating` (default), not read-only.
- **One-time token in `policy_executor`** — `PolicyExecutor(..., approval_root=<coord_root>, approval_id=<ID>)`: on a safety-gate `confirm`, the executor calls `approvals.consume_token(...)` for the same task, step index, operation and rule; success allows that one step (`step.note` says `approved once`, result carries `approval_consumed`), while a spent/rejected/mismatched token falls back to the normal `NEEDS_CONFIRMATION` stop with `confirmation.approval_error` explaining why. Approval never waives the rule again.
- **New `coordination/windows_observer.py`** (`schema: aep-windows-observer-v1`) — layered read-only observation compatible with `physical_delivery` snapshots: Layer 3 is always the standard-library `windows_probe()` (foreground title + read-only clipboard); Layer 1 is optional `uiautomation` (injected as `uia=` in tests) reading the focused composer `ValuePattern`/`Name` as `composer_text` and recent message nodes as `conversation_text`, skipping OCR when both are present; Layer 2 is optional `rapidocr_onnxruntime` + screenshot (injected as `ocr=`/`capture=`) sampling the bottom composer and conversation regions when the UIA tree is empty — an empty OCR composer result is recorded as `composer_text=""` (usable for `composer_changed`), and `Rate limit` / `Usage limit` / `额度` / `配额` phrases set `quota_detected`/`quota_phrase`. Missing packages or any failure yields `None`, never a guess, and off-Windows it degrades to the stdlib snapshot without raising. `make_probe(**kwargs)` returns a zero-argument probe for `physical_delivery.deliver` / `PolicyExecutor(probe=...)`; `apply_quota_signal(root, agent, observation)` writes `liveness/quota/<agent>.json` via the new `liveness_sentinel.record_quota(...)` (`reason=usage_limit`, `source=ocr`) only when a quota banner was seen, so `coord-liveness`/`coord-watch` then report `QUOTA_EXHAUSTED`; no banner writes nothing.
- **Structured wake evidence bridge in `wake_daemon`** — `structured_wake_evidence(stdout)` extracts an adapter/executor JSON line carrying `before_probe`, `after_probe` and `marker` (optional `action`, `dispatched`, `error`, `expected_hwnd`). `_adapter_transport.send` grades it with `physical_delivery.build_receipt`: `DELIVERY_VERIFIED` → `status=DELIVERED` with `event_id_visible=True` and the resolved `visible_event_id`/`visible_session_id` (the router records `DELIVERED`, `watch_pass` counts a success and starts the cooldown, so verified evidence no longer trips the 3-failure breaker); `DISPATCHED` → `INPUT_SUBMITTED` (still a failure, only evidence counts); `FAILED` → `FAILED`. Without structured evidence the previous `adapter_report` behavior is unchanged.
- **New `coordination/roles_scaffold.py`** (`schema: aep-roles-v1`) — `build_scaffold(agents=, commander=)` writes `roles`, `pools.commander|executor|catfish` and `agents`; `ensure_scaffold(...)` creates `shared/roles.json` only when absent (returns `created: false` and never overwrites a hand-edited table). `aep workspace-init --roles-scaffold [--commander ID]` writes it and records `roles_file`/`roles_created` in the workspace config; `aep coord-migrate --apply --roles-scaffold [--commander ID]` adds it as a third write (`writes_performed` 2 → 3 only when the file was actually created; default commander is `--source`). `liveness_sentinel.commander_pool(root)` reads `pools.commander` then `roles`/`agents` commander declarations, `is_commander` is based on it, and `failover` for a commander now prefers the next candidate in the commander pool before `(active claims, agent)` ordering, with brief role `commander` — `coord-failover` no longer needs `--role` when the file exists.
- **Tests**: 36 new test functions across `tests/test_approvals.py` (13: list fields/read-only, approve unblocks + shared-feed notice + watch capture, owner→in_progress, second decision refused without overwrite, audit hash chain, reject blocks + token refused, one-time scoped token, executor allows once then replay/mismatch blocks, CLI list/approve/reject), `tests/test_windows_observer.py` (11: quota phrase detection, stdlib fallback, UIA layer skips OCR, OCR layer fills composer/conversation and detects quota, OCR observation reaches `DELIVERY_VERIFIED`, OCR quota feeds `QUOTA_EXHAUSTED`, `make_probe`), `tests/test_wake_evidence.py` (6: evidence parsing, verified→DELIVERED through the router, composer-only→`INPUT_SUBMITTED`, failed→`FAILED`, verified evidence prevents the 3-failure breaker) and `tests/test_roles_scaffold.py` (6: scaffold contents, write-once, pool order, commander succession preference, workspace-init CLI, coord-migrate third write). Full suite: 3,276 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`, same as the v0.7.20/v0.7.21 baseline), 1,126 subtests passed. Skill manifest regenerated: **135 commands, 76 documented, 59 undocumented** (`UNDOCUMENTED_CEILING` 62 → 59; `coord-approvals` documented and `coord-claim` / `coord-release` / `coord-task-state` descriptions added); `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` counts updated to match.
- **Known gaps, stated plainly**: the approver is declared with `--actor` and is not authenticated — any writer of the coordination zone can call `coord-approvals`; `approve` unblocks the task and announces it, but execution must still pass `approval_root`/`approval_id` to `PolicyExecutor` to spend the token (older callers do not read approvals automatically). OCR only runs when `rapidocr_onnxruntime` and a capture path exist; `composer_text=""` means OCR saw no text in the composer region, not an absolute proof of an empty input. UIA needs an exposed accessibility tree — Electron/WebView2 without accessibility still need OCR or an external driver merging `composer_text`/`conversation_text`. Structured `DELIVERED` still requires a marker of at least 4 characters, marker visible in conversation text, and window/foreground checks not `False`; missing any stays `DISPATCHED`/`INPUT_SUBMITTED`. `roles.json` pools are static declarations, not liveness.

## 0.7.21 — Real liveness probing, quota failover, managed safety gate and an event-driven wake watcher

Requested: build a Windows unattended physical-delivery loop and quota-exhaustion failover on top of v0.7.20, and assess `trotsky1997/OpenFugu` for absorbable capabilities. The gap was concrete: `shared_feed.discover_agents` / `roster` is a trace inventory (a fresh heartbeat file next to a dead PID looks identical to a live agent), `policy_executor` had a safety gate (v0.7.19) but no managed default or physical delivery receipt, and `wake_daemon` only consumed a static queue. Design and evidence: `docs/coordination/OPENFUGU_LIVENESS_FAILOVER_20261220.zh-CN.md`.

- **OpenFugu assessment — not absorbed, with reasons**: OpenFugu is a Sakana "Fugu" reproduction (a 0.6B `TRINITY` router, a 7B `Conductor` workflow-DAG planner, OpenAI-compatible `serve.py`, training/eval pipelines). It solves "which worker inside one model family / which execution graph", not "which heterogeneous vendor CLI or desktop client is alive, who can take the task, who replaces a quota-dead one, and whether the input actually arrived". It conflicts with AEP's stdlib-only offline-reproducible coordination layer (needs model weights and an inference stack), duplicates existing routing (`capability_roster`, `role_contract.plan_battle_order`, route exhaustion v0.7.0, quota/cost routing v0.7.1) and adds a second scheduling entry point. What was absorbed is the *idea*: decide who to dispatch to from **observed executor state**, which is exactly `liveness_sentinel` + `wake_daemon`'s 3-failure failover; Fugu's worker router maps to `wake_router` (evidence-grade routing) + `liveness_sentinel.candidates()`.
- **New `coordination/liveness_sentinel.py`** (`schema: aep-liveness-v1`, stdlib zero-dependency) — four states with signal priority: `QUOTA_EXHAUSTED` (unexpired, not superseded quota signal from `liveness/quota/<agent>.json` or ledger `quota.signal`) → `BUSY_GENERATING` (fresh `working` heartbeat or open ledger attempt) → `ONLINE_IDLE` (fresh `serving` heartbeat, process alive or undecidable) → `OFFLINE_STALE` (no heartbeat / expired / `offline` / fresh heartbeat with a dead PID). Process liveness reuses `process_identity.alive(pid)` (Windows `OpenProcess` + `GetExitCodeProcess == STILL_ACTIVE`; permission denied returns `None`, never guessed `True`); window-title probe is read-only `EnumWindows` + `GetWindowTextW` (non-Windows → `None`); quota expiry is cleared by `reset_at` passing, >24h staleness, a later *alive* heartbeat, or a later non-exhausted ledger `quota.signal`. **Read-only guarantee**: `probe` / `probe_agent` only read JSON/`stat`/process status and never construct `runtime.Ledger` (which would create `ledger.lock` / `index.sqlite`) — ledger signals come from line-by-line parsing of the append-only `events.jsonl`. Tests compare a full file listing of the coordination root before/after `coord-liveness` and assert no `ledger.lock`/`index.sqlite` appeared.
- **New read-only `aep coord-liveness [--agent ID] [--workspace W] [--json]`** — prints the probe result; never wakes, claims or writes. Added to `skill_manifest.READ_ONLY_COMMANDS`.
- **Failover (`aep coord-failover --agent <ID> --reason {quota_exhausted,credit_exhausted,usage_limit,time_limit,heartbeat_timeout,wake_failed_3x} [--workspace W] [--role commander] [--reset-at ISO] [--note TEXT]`)** — the only write path, under `liveness/.lock` (cross-process/cross-thread `workspace_lock`), re-reading claims inside the lock and releasing only claims still owned by the agent (same owner check as `coord-release`). Writes, in order: a quota record only for quota reasons (`wake_failed_3x`/`heartbeat_timeout` are *not* recorded as quota exhaustion); a write-once checkpoint `liveness/checkpoints/<failover_id>.json` (`open("x")`, existing file → `FileExistsError`, never overwritten); a successor brief `liveness/briefs/<failover_id>.json` built with `role_contract.handoff_brief()` (`commander` role when declared via `shared/roles.json` or `--role commander`, else the neutral `successor` role; `next_commands` are `coord-claim` text suggestions, never executed); and an append-only tamper-evident audit `liveness/audit.jsonl` (`open("a")` + `fsync`, each line carries `prev_sha256` + `event_sha256`). Candidate order: `ONLINE_IDLE`, unblocked, non-failing, sorted by `(active claims, agent)`. Result status: `FAILED_OVER` / `BRIEFED` / `NO_CANDIDATE` / `NO_LEASE`. The brief only suggests — it never claims, wakes or approves.
- **`policy_executor` managed mode** — `RECOMMENDED_SAFETY_POLICY = "smart"`; `PolicyExecutor(..., managed=True)` selects `smart` when no explicit policy is given (old `safety_policy=None` behavior unchanged). Every `type`/`keys` step goes through `safety_gate.evaluate_plan_step()` before `execute`: `deny` → `SAFETY_DENY:<reason>`; `confirm` → `NEEDS_CONFIRMATION:<reason>`, no execution, and a `aep-confirmation-block-v1` is built **without echoing the input text** and passed to `on_confirmation`. `suspend_confirmation(coord_root, block, task=...)` writes `approvals/<id>.json` (`aep-approval-request-v1`, `AWAITING_HUMAN`, never auto-approved), merges `task_states/<TASK>.json` (`phase=blocked`, `human_required=true`, `blocked_reason`, `next_action`, preserving `goal/evidence/owner`), and appends a `shared_feed`-visible announcement (`actor=system`, `source=system`, `raw_hook.origin=policy-executor`) stating the task is suspended and no input was sent. A callback error is recorded as `suspension_error` and never turns into a pass. `coord-policy validate` gains `--managed` and `--suspend-root <coord_root>`; because of that write side effect `coord-policy` was removed from `skill_manifest.READ_ONLY_COMMANDS`.
- **New `coordination/physical_delivery.py`** (`schema: aep-physical-delivery-v1`) — separates `DISPATCHED` (a simulated input call was issued) from `DELIVERY_VERIFIED` (the unique marker ≥4 chars is visible in the target conversation *and* the target window is still present/foreground) and `FAILED` (driver raised or nothing was dispatched). Tri-state checks (`True`/`False`/`None` = unobservable, never treated as `True`): `after_observed`, `target_window_present`, `foreground_on_target`, `composer_changed`, `marker_in_composer`, `marker_in_conversation`. Marker only in composer → `DISPATCHED / content_in_composer_not_sent`; marker in conversation but foreground moved/HWND changed → `DISPATCHED / window_or_foreground_mismatch`; no after observation → `DISPATCHED / no_after_observation`; marker <4 chars → `DISPATCHED / marker_unverifiable`. `windows_probe()` reads the foreground window title and clipboard read-only (`GetForegroundWindow`/`GetWindowTextW`/`OpenClipboard`+`GetClipboardData`, never modifies the clipboard); other platforms return `None`. `PolicyExecutor(..., probe=...)` observes before/after each step and attaches a `delivery` receipt for `type` (marker = the typed text) and `keys` (marker = `delivery_marker`); a driver that returns no error but produces no observable change stays `DISPATCHED` and is **never** treated as an ACK (`step.verified` still comes only from external `verify` evidence).
- **`coordination/wake_daemon.py` event-driven watcher** (existing queue consumption kept intact for `tests/test_wake_daemon_defer.py`) — `SingleInstanceLock` (`wake_daemon.lock`, Windows `msvcrt.locking` / POSIX `flock`, in-process registry); a second instance prints `{"status": "ALREADY_RUNNING"}` and exits `3`; lock is released and signal handlers restored on exit (`SIGINT`/`SIGTERM`/`KeyboardInterrupt`). `feed_fingerprint(root)` hashes directories + per-file `(name, size, mtime_ns)` over `private_conversations/events/`, `live/rooms/` and `legion/challenges/`; `_wait_for_change` polls at low cost (`poll_interval=0.25s`, `stop_event` interruptible) with optional `watchdog` acceleration (`_FeedObserver`) and automatic fallback. High-priority events for an `ONLINE_IDLE`, unblocked agent: unread `user_instruction`/`announcement` rows from `shared_feed.read_feed(...)` plus `legion/challenges/*.json` with `kind=catfish_challenge` targeting that agent, earliest by `(at, id)`. Wakes go through `wake_router.route(..., execute=True)`; the default transport writes `wake_watch_outbox/<event>.json` and runs `wake_adapters/<agent>.ps1 -WakeFile`; only `DELIVERED` / `ACKNOWLEDGED` count as success (`INPUT_SUBMITTED` / `UNCERTAIN` / `FAILED` / `NO_SESSION` count as failures). Cooldown (default 30s) + exponential backoff (`min(600, 30 × 2^(failures-1))`) in `wake_watch_state.json`; the 3rd consecutive failure marks the node blocked (`liveness/blocked/<agent>.json`, `wake_log.jsonl` `agent-blocked`) and calls `liveness_sentinel.failover(reason="wake_failed_3x")` to release claims and hand over. Handled event ids are kept per agent (last 200) so the same event is not woken twice. New CLI `aep coord-watch [--once] [--interval S] [--dry-run] [--cooldown S] [--max-failures N] [--workspace W]`; `--dry-run` routes nothing and writes no state.
- **Tests**: 61 new test functions across `tests/test_liveness_sentinel.py` (25), `tests/test_physical_delivery.py` (20) and `tests/test_wake_daemon_watch.py` (16); all external processes, GUI and window probes are injected mocks, so Ubuntu and Windows both run without touching a desktop. Full suite: 3,240 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`, same as the v0.7.20 baseline), 1,126 subtests passed. Skill manifest regenerated: **134 commands, 72 documented, 62 undocumented**; `tests/test_skill_manifest.py` `UNDOCUMENTED_CEILING` lowered 64 → 62 and `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` counts updated to match.
- **Known gaps, stated plainly**: liveness trusts the heartbeat writer to report PID/state truthfully; `process_identity.alive` returning `None` (insufficient rights) does not kill on process state, but an expired heartbeat still yields `OFFLINE_STALE`. `windows_probe()` observes only foreground window and clipboard — real drivers must merge `composer_text`/`conversation_text` into the observation before `DELIVERY_VERIFIED` is reachable. `coord-watch`'s default transport still calls existing `wake_adapters/*.ps1`; if an adapter only focuses a window and returns no event-level visibility evidence the router honestly returns `INPUT_SUBMITTED`/`UNCERTAIN` and the failure counts toward backoff (intentional conservatism). `shared/roles.json` is a new convention with no file in this coordination zone yet, so commander status can be declared explicitly with `coord-failover --role commander`. Confirmation suspension only writes the request and the block notice; there is no auto-approval and resumption after human approval still uses the existing flow.

## 0.7.20 — Fix a Windows ledger-lock race between concurrent first writers

Observed in the v0.7.19 tag CI (`windows-latest`, Python 3.10): `tests/test_runtime_ledger.py::test_concurrent_processes_append_once_and_serialise` failed in one spawned worker with `PermissionError: [Errno 13]` at `runtime/ledger.py` `handle.flush()` while writing the initial lock byte. The same commit had passed the main-branch matrix, so it is a race, not a regression from the safety gate.

- **Root cause**: the lock byte was written to the freshly created `ledger.lock` *before* the byte-range lock was acquired. Two processes opening the file at size 0 both saw `tell() == 0`; process A wrote `0` and locked offset 0, then process B wrote at offset 0 — a locked range on Windows — and the buffered `flush()` raised `PermissionError` (and would have raised again on close).
- **Fix** in `runtime/ledger.py` `_locked()`: open the lock file unbuffered (`buffering=0`) so a failed write raises immediately and leaves nothing buffered for close, and tolerate `PermissionError` on the initial byte write — another process already wrote and locked the byte we need, so the code falls through to the existing `LK_NBLCK` wait instead of failing the append. The retry loop for transient `EACCES` on open is unchanged.
- **Tests**: `tests/test_runtime_ledger.py` 30 passed; full suite 3,179 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed.

## 0.7.19 — Desktop safety gate: allow / confirm / deny over proposed input, with an unwaivable floor

Requested: assess four "Skydive alternative / client" projects — `walidboulanouar/freefall`, `ThinkFlowLab/openSkydive`, `Valen-Team/open-skydive`, `colonelpanic8/freefall` — for absorbable capabilities. All four had grown the same safety floor; AEP's desktop path had none of it: `policy_executor` refused shell *action names* (`bash`) but never looked at the *content* of a `type` or a `keypress`, so typing `rm -rf /` or pressing `Win+R` was an ordinary step. Design and evidence: `docs/coordination/SKYDIVE_CLONES_ABSORPTION_20261219.zh-CN.md`.

- **New `coordination/safety_gate.py`** (`schema: aep-safety-gate-v1`) — `evaluate(kind, value, *, policy="smart", platform=None, window=None, label=None)` with `kind ∈ {shell, text, keys, action}` returns `{action, reason, rule, floor, downgraded, kind, policy, platform, prompt, note}`; actions are `allow` / `confirm` / `deny`. The decision never echoes the input text (a receipt may be stored; the input may be a password).
- **Content-level hard deny, fails closed** (absorbed from `walidboulanouar/freefall`'s gate crate) — POSIX dangerous shell text (`rm -rf`, `sudo`, `mkfs`, `dd if=`, fork bomb, `curl|sh`, pipe to interpreter, command substitution fetch, `diskutil erase`, `csrutil disable`), Windows destructive commands behind `cmd`/`powershell`/`start` wrappers (`del`, `rd`, `diskpart`, `shutdown`, `taskkill`, `bcdedit`, `Remove-Item`, …), `format c:`, `sc delete`, `reg delete|import|restore`, `vssadmin delete`, `wmic shadowcopy delete`, `cipher /w`, PowerShell encoded commands (`-e`/`-enc`/`-EncodedCommand`), `iex`, Defender tampering; ANSI-C escapes decoded before matching (`\x72\x6d -rf /` → `ansi_c_escape`), invisible marks and fullwidth lookalikes folded before matching. Python's `re` has no backtrack budget, so the equivalent of freefall's backtrack-limit deny is: a 2000-character input cap (same as freefall's `type` cap), `pattern_issues()` rejecting nested quantifiers at registration, and any internal error returning `deny / gate_error`.
- **Unwaivable confirmation floors + ask policy** (absorbed from `Valen-Team/open-skydive`'s `safety-floor.mjs`) — `ASK_POLICIES = always/smart/turbo`; `migrate_ask_policy` **never restores turbo** from storage (downgrades to `smart`, `source="turbo-cleared"`, `migrated=True`; legacy `autoOrdinary`/`groupKeyboardApproval` mapped once); `resolve_ask_policy` degrades when the host cannot run a policy and refuses an unknown name. Floors always ask, even under `turbo`: terminal-window input (`terminal_input`), multiline typing (`multiline_type`), secret-looking text (`secret_text`), sensitive labels (`sensitive_field`), high-risk verbs in EN/ZH (`high_risk_action`), close/delete/send/system key chords, and Defender configuration. Only `soft` rules (`shell_command`, `focus_key`, `unclassified`) are downgraded by `turbo` (`downgraded: true`); `deny` and floors never are. `always` asks for everything that is not denied.
- **Platform key tables** — macOS `cmd+q`/`cmd+w`, `cmd+delete`, `cmd+return`; Windows/Linux `Alt+F4`/`Ctrl+F4`/`Ctrl+W`/`Ctrl+Q`, `Shift+Delete`, `Ctrl+Enter`/`Alt+S`, Windows-only `Win+R`/`Win+L`; safe navigation/clipboard chords allowed; a chord containing a close combo asks (`ctrl+shift+w`).
- **Generated confirmation wording** (absorbed from `ThinkFlowLab/openSkydive`'s `confirmation.py`) — `question_for`, `allow_label`, `take_over_question`; every `confirm` decision carries `prompt: {question, allow_label}` (`"Send the reply?"` / `"Send"`, `"Run this command?"` / `"Run"`, …).
- **New read-only `aep coord-safety-gate --kind {shell,text,keys,action} (--text|--text-file) [--policy always|smart|turbo] [--platform …] [--window W] [--label L]`** — evaluates one proposed input and prints the decision; never types, clicks or executes. `coord-policy validate` gains optional `--safety-policy`, `--platform`, `--focus-window`, and `PolicyExecutor(..., safety_policy=…)` stops a run with `SAFETY_DENY:<reason>` or `NEEDS_CONFIRMATION:<reason>` before executing that step (default `None` leaves existing behavior unchanged).
- **Explicitly not absorbed, with reasons** (full table in the doc): ThinkFlowLab `region_guard` (needs an image/OCR stack this environment lacks; AEP has `overlay_detector` + `not_checked`), overlay pill + openJiuwen DeepAgent, Valen-Team MCP four-capability split (already `desktop_providers.CAPABILITY_STATES`/`plan()` + `DESKTOP_MCP_PROVIDERS.md`), Electron ASR/OCR approval UI, freefall input modes / `readiness.json` / `--ping` (AEP has `session_readiness`, `coord-deploy-check`, `host_capabilities`), model routing / Whisper STT / benchmarks, `colonelpanic8` `@ff` named local action registry (AEP has `action_catalog` + `send_action_recipe`) and its WebRTC protocol.
- **Tests**: 86 new (`tests/test_safety_gate.py`), including policy migration, every deny category, fail-closed paths, floors, key tables, policy layers, confirmation wording, no-echo, executor integration and CLI. Full suite: 3,179 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed. Skill manifest regenerated: **131 commands, 69 documented, 62 undocumented** (ceiling 64 unchanged; the new command carries a description). `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` counts updated to match.
- **Known gaps, stated plainly**: the gate is a rule table, not a proof of safety — `allow` only means no rule matched; an unclassified shell command still confirms in `smart` but `turbo` allows it (floors and denies still apply); the Windows command segmenter is a simplified port of freefall's wrapper parsing, so exotic PowerShell obfuscation beyond encoded commands / invisible marks / ANSI-C escapes is not claimed to be caught; the gate does not replace `policy_executor`'s vocabulary/coordinate checks and is opt-in there (`safety_policy=None` by default for backward compatibility), with `coord-policy --safety-policy` as the dry-run way to exercise it.

## 0.7.18 — Shared feed: user instructions, model replies, announcements and rooms in one transparent stream, plus coordination-wide migration

Requested: migrate every agent already in the coordination zone onto the new mechanism (see progress, take over anytime) and make **user instructions, model replies and announcements** visible to all of them — information sharing and transparency. The facts existed, but on two disconnected surfaces: the conversation journal (`private_conversations/events/`, 245 events here: 73 assistant replies, 62 announcements/messages, 90 presence status, 20 acks) and live rooms (`live/rooms/`, v0.7.17), each with its own per-agent cursor, and `coord-situation` showed rooms but not the journal. Design and evidence: `docs/coordination/SHARED_FEED_AND_MIGRATION_20261219.zh-CN.md`; external capability assessment: `docs/coordination/ANTHROPIC_DIVEMAKEUP_ABSORPTION_20261219.zh-CN.md`.

- **New `coordination/shared_feed.py`** — `read_feed` merges the journal and live rooms into one chronological stream (`schema: aep-shared-feed-v1`) with uniform rows (`stream`, `id`, `at`, `room`, `category`, `role`, `actor`, `source`, `kind`, `text`, `seq`/`mentions`, `unread`). Categories are total: `actor=user` → `user_instruction`, `actor=assistant` → `assistant_reply`, `kind=message` → `announcement`, `result`/`status`/`ack` → `agent_result`/`status`/`ack`, room rows → `room_message`. `counts` and `unread` cover the whole merged set (filtering never distorts totals); without a viewer `unread` is `null`, never invented as 0.
- **`ack_feed` / `ack_from_feed`** — one acknowledgement advances the journal cursor (`conversation_journal.acknowledge`) and every room cursor (`live_channel.room_ack`), never backwards; a cursor already at/ahead reports `advanced: false`.
- **New `aep coord-feed [--agent YOU] [--limit N] [--category C]... [--room R] [--no-rooms] [--ack]`** — read-only by default; `--ack` (requires `--agent`) is the only write path and returns an `ack_note` stating that cursors are positional.
- **New `aep coord-migrate [--workspace W] [--source A] [--text/--text-file] [--apply] [--refresh-join]`** — discovers every agent that left a trace (sessions, mailboxes, task states, claims, presence, journal, rooms; roles `user`/`assistant`/`presence`/`presence-roster`, the broadcast mailbox `all` and `proxy-*` relay identities excluded) and reports `sources`, unread mail/feed and ready commands. Dry run by default (`verdict: DRY_RUN`, zero writes); `--apply` performs exactly two writes: one announcement in the shared `agent-legion` timeline and `coordination/shared/enrollment.json` (`schema: aep-enrollment-v1`). It never sends mail, wakes an agent or fabricates read receipts. `--refresh-join` regenerates the workspace `AEP_JOIN.md`.
- **`coord-situation` integration** — top-level `feed` (clipped events, counts, unread, cursors), top-level `roster` (all known agents with sources, unread mail/feed, presence, ready commands), viewer unread breakdown (`unread_feed`, `unread_user_instructions`, `unread_assistant_replies`, `unread_announcements`, `unread_room_messages`), and summary `agents`/`feed_events`/`unread_feed`; still strictly read-only (building the board on an empty workspace creates nothing).
- **Rules & templates** — `AGENTS.md` gains "共享信息流与全员迁移（硬规则）"; the generated `AEP_JOIN.md` and `coord-onboarding` gain the `coord-feed` / `coord-situation` commands and the shared-visibility rule.
- **Absorbed from anthropics & divemakeup v0.5.2** (full assessment in the doc above): (1) Agent Skills `SKILL.md` frontmatter (`name: aep-coordination` + `description`) in the generated `docs/coordination/SKILL.md`, so a skill-aware runtime can load it by metadata first; (2) divemakeup's **M1 Read-Only by Default** applied to the new commands (`coord-feed` read-only unless `--ack`; `coord-migrate` `DRY_RUN` unless `--apply`, with `writes_performed` reported). Explicitly not absorbed, with reasons: `sandbox-runtime`, `honeytokens`, plugin marketplace, `multi-agent-political-economy`, `ActionJournal` LIFO undo, isolated approval window, Replay Timeline, privacy/budget guardrails, session/politeness primitives.
- **🔴 Real migration on this repository's coordination zone** — `aep coord-migrate --source workbuddyai --apply --refresh-join`: `ENROLLED`, `writes_performed=2`, **26 agents** discovered (12 with sessions, 22 with mailboxes; 250 unread letters across real mailboxes, excluding the `all` broadcast mailbox), announcement event `20261219T064325289053Z-0b4e8f56b7cc` in `agent-legion`, `coordination/shared/enrollment.json` written, `AEP_JOIN.md` regenerated. The user's request was then recorded as a `user_instruction` event (`20261219T064332062663Z-08916e6b7049`, `actor=user`); `aep coord-feed --agent workbuddyai --category user_instruction` returns it, and `aep coord-situation --agent workbuddyai` reports `summary.agents=26, feed_events=5, unread_feed=3` with `viewer.unread_user_instructions=1, unread_assistant_replies=1, unread_announcements=1` (the migration notice).
- **Tests**: 8 new (`tests/test_shared_feed.py`), plus the empty-workspace viewer assertion updated in `tests/test_situation.py`. Full suite: 3,093 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed (one flaky pwsh watcher-terminate timeout in `tests/test_campaign_watcher_integration.py` passed on re-run). Skill manifest regenerated: **130 commands, 68 documented, 62 undocumented** (ceiling 64 unchanged; both new commands carry descriptions). `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` counts updated to match.
- **Known gaps, stated plainly**: migration is not delivery (it enrolls a roster and publishes one announcement; it does not mail, wake, or advance cursors for offline agents); cursors are positional, so `--ack` through the newest returned event marks earlier filtered-out categories/rooms read (stated in `ack_note`); `coord-feed` reads local files only (no federation aggregation); `roster` is a trace inventory, not presence, membership or identity proof; journal and rooms remain two stores (unified read + cursor only, no duplication); `coord-chat-publish` still defaults to `room=workspace` (the feed reads all rooms, so nothing is hidden from `coord-feed`; `--room agent-legion` remains the all-agent timeline).

## 0.7.17 — Shared rooms: group chat as the communication surface, not the takeover authority

Prompted by LobeHub's model (agents in one group chat, point-to-point DMs when needed): a shared room closes "information is siloed", which is the *precondition* for takeover, but it is not the takeover criterion. LobeHub itself keeps state in an Orchestrator + Linear-style Tasks; group chat is the discussion surface. AEP absorbs the room as a communication surface while the ledger, task state, `working` heartbeat and fencing remain the authority for "who owns this and what was verified". Design and evidence: `docs/coordination/GROUP_ROOM_20261219.zh-CN.md`.

- **`aep coord-live room`** — shared group chat beside the mailbox: `--room <name> --from <you> --text '...'` posts; `--room <name> --agent <you> [--ack] [--after N] [--limit N]` reads from your own cursor (advances only with `--ack`, never backwards, truncates to the last N and reports `total`/`truncated`); omitting `--room` lists rooms with message count, last sender/text/mentions and your unread. Room names share the agent-name shape (`[a-z0-9][a-z0-9_-]{0,63}`); `@agent` mentions are parsed (lowercased, de-duplicated, e-mail-like `a@b.com` ignored).
- **Durable and separate** — `live/rooms/<room>.jsonl` (append-only, room-local `seq`, `id`/`at`/`sender`/`text`/`mentions`/`reply_to`) plus `live/rooms/<room>.reads.json` (per-agent read cursor); both under the existing cross-process `live/live.lock`; corrupt lines are counted, never hidden. A room post writes **no mailbox letter**, publishes **no live-bus event** and does **not wake `coord-live wait`** — group chatter cannot drown point-to-point asks.
- **`coord-situation` integration** — new top-level `rooms[]` (messages, last_seq/at/sender/text/mentions, corrupt_lines, read_seq, unread) and `viewer.unread_room_messages` / `summary.rooms` / `summary.unread_room_messages` (no viewer → `unread` stays `null`, never invented as 0), so a takeover driver sees task state, unread mail and room discussion in one board.
- **Rules**: `AGENTS.md` and the generated `AEP_JOIN.md` gain "公开讨论用共享房间（硬规则）" — multi-agent discussion goes to `coord-live room`; an answer-now question still uses `coord-live ask`; a room post is not an ACK or acceptance, conclusions go back to the ledger/task/mailbox.
- **🔴 Real drill** (`.local/room_drill.py`, temp workspace): qoder posted `@workbuddyai ...` (`seq=1, mentions=["workbuddyai"]`), copilot replied (`seq=2, mentions=["qoder"]`); `mailbox_files=0`, `live_bus_seq=0`; `coord-situation --agent workbuddyai` showed `unread=2` before and `unread=0` after `room_ack(read_seq=2)`.
- **Tests**: 8 new (`tests/test_live_room.py`). Full suite: 3,085 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed. Skill manifest regenerated: 128 commands, 66 documented, 62 undocumented (unchanged; `room` is an action of `coord-live`).
- **Known gaps, stated plainly**: rooms do not participate in takeover decisions (saying "I'll take it" in a room creates no lock); there is no member list or privacy (any valid agent can read/write any room); `@mention` is not a push notification (no wake; poll `room --agent` or `coord-situation`); no thread view yet (`reply_to` is stored but not exposed); no auto-summary for long rooms.

## 0.7.16 — Fix a race in `coord-live ask`: sample target liveness before publishing

The v0.7.15 `main` CI run failed on `windows-latest / 3.12` in `test_ask_waits_for_reply_and_returns_it_with_latency`: `out["target"]["live"] is False` even though the reply arrived (`code == 0`, text `OK-42`, matching `in_reply_to`). The reply path was fine; the report was wrong. `coord-live ask` sampled the target's presence **after** publishing the letter, so a fast `serve` (instant adapter, `max_messages=1`) could answer, exit and clear its presence before that read. Liveness is now sampled **before** the letter is published — the question being answered is "was the target live when we asked".

- `coord-live ask`: read `presence_of(root, receiver)` and compute `target_live` before writing/publishing the message; `timeout` still derives from it, and `target.live` no longer depends on how fast the server replies.
- Tests: full suite 3,077 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed.

## 0.7.15 — Situation board: any agent can see the whole fight and take over

A second agent arriving mid-flight could not answer "what is running, who is on it, is it stuck or dead, and what do I run to take over". `runtime-status` projected the ledger but only with an explicit `--workspace` and with no clock or liveness; `coord-live who` showed listeners, not what they were working on; `coord-triage` read `task_states/` not the runtime ledger; and `aep do` had no heartbeat, so an in-flight attempt was indistinguishable from a dead driver's orphan, and resuming silently fenced it. Design and evidence: `docs/coordination/SITUATION_AND_TAKEOVER_20261218.zh-CN.md`.

- **New `aep coord-situation [--workspace W] [--agent YOU] [--limit N]`** — one read-only board (`schema: aep-situation-v1`, classified `read-only` in the skill manifest): runtime tasks with state, goal/acceptance/criteria, timestamps, active attempt, working heartbeat (`live`), `alive`, `attempted_agents`/`runnable_agents`, `action` (`done`/`wait`/`takeover`/`run`/`resume`/`human`/`inspect`), `requires_force`, `resumable`, and `takeover_argv`; legacy `task_states/*.json` open rows with age/stale/human_required; live presence (`serving`/`working`/`alive`/`age_s`/`pid`/`task`/`attempt_id`), waiting mailboxes, recent live events and metrics; per-mailbox unread/unreadable counts and the viewer's unread count; a `summary`; and `next[]` with **executable** `aep do --task-id ...` commands rebuilt from the ledger (original goal/acceptance/agents/criteria, plus `--mailbox-agent`/`--mailbox-root` when recorded and `--actor` when a viewer is given). Building the board on a workspace with no runtime ledger creates nothing.
- **`aep do` working heartbeat** — each attempt writes `live/presence/<agent>.json` (`state="working"`, `ttl_s=15`, 3 s cadence, `adapter`/`task`/`attempt_id`/`pid`) from a daemon thread while `adapter.resume` blocks, and clears only its own attempt row (`clear_presence(..., attempt_id=...)`) when it ends — a fenced old driver cannot erase the new driver's heartbeat. `working` is distinct from `serving`: `fresh` still means "listening for asks", `alive = serving or working`.
- **Live-worker protection (`--force-takeover`)** — resuming a task whose open attempt still has a fresh working heartbeat is refused (exit 2, no ledger write, no credits spent) with `attempt ... is still alive (working heartbeat age ...s, pid ...); wait for it to finish or pass --force-takeover to fence it`. With `--force-takeover` the attempt is closed and fenced as before, the `recover` decision records `forced takeover of live attempt(s): ...`, and the result carries `forced_takeover: [...]`. An expired heartbeat (killed driver) is treated as dead and needs no force.
- **Mailbox identity recorded and reused** — `task.created` gains the optional `mailbox_agent` field (v1 optional, closed schema preserved); resuming without `--mailbox-agent` reuses the recorded identity, so the inbox gate (inline unread, per-letter `ACK`) keeps applying to the takeover driver, and `--mailbox-root` may be passed alone on resume.
- **`aep runtime-status` enriched** — tasks gain `created_ts`/`updated_ts`/`last_attempt_id`/`mailbox_agent`/`agents`, attempts gain `started_ts`/`ended_ts`/`detail`, and a top-level `live[]` presence summary is included (additive under `aep-runtime-status-v1`).
- **Rules**: `AGENTS.md` gains the "接手先看战况（硬规则）" rule and `workspace-init`'s generated `AEP_JOIN.md` gains the matching operating rule.
- **🔴 Real evidence**: on this repository's own workspace the board reported `tasks=1, blocked=1, waiting_mailboxes=23, unread_total=252, legacy_open=16, legacy_stale=14, viewer workbuddyai unread=34`; the one runtime task was honestly classified `action=human` (every declared agent already attempted) rather than emitting a resume that would immediately block again. A live drill with a 2 s blocking adapter showed during the call `state=dispatched, action=wait, alive=true, live.state=working, age_s=0.588, pid=33220, argv has --force-takeover, alive_workers=1` and after it `state=verified, action=done, alive=false, live=null`.
- **Tests**: 10 new (`tests/test_situation.py`). Full suite: 3,077 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed. Skill manifest regenerated: 128 commands, 66 documented, 62 undocumented (ceiling 64 unchanged).
- **Known gaps, stated plainly**: a heartbeat proves the driver process is alive, not that the model is making progress (a stuck adapter still looks `working`); `working` does not mean listening on the live bus (`coord-live ask` still fails fast for a working target); a takeover cannot change the `--agents` list; `blocked` with every declared agent attempted needs a human; the board is local-filesystem only (no federation aggregation); runtime attempt agents (`qodercli`) and mailbox identities (`qoder`) are matched by `attempt_id`/`task`, never by name.

## 0.7.14 — Live channel: ask now, get an answer now, or fail fast

The mailbox is store-and-forward with no clock. Measured on 2026-12-18: **274 letters, only 12 acknowledged, median acknowledgement latency 13.7 days (min 5.4 h, max 15 days), 262 unread (median age 26 days)**. The existing "realtime" pieces were not running: `realtime_hub` logs stop on 2026-10-29 with 401s, `wake_log.jsonl` stops on 2026-10-13 with `window-focused-no-delivery`, and nothing was listening. A question asked while someone is working waits for the next task — which may never come. Design and evidence: `docs/coordination/REALTIME_COMMUNICATION_20261218.zh-CN.md`.

- **`aep coord-live` (serve / ask / wait / who / log)** — a file-based live channel beside the mailbox; the mailbox stays the durable record (every live message is still a real letter with an `acks/` receipt, so `inbox_gate` and `delivery_audit` keep working). `coordination/live_channel.py` adds an append-only `live/events.jsonl` with a monotonic `seq` cursor (cross-process lock), a seconds-scale presence heartbeat (`live/presence/`), and one metrics row per answered message (`live/metrics.jsonl`). `coord-send` now publishes every letter to the bus too, so existing tooling feeds the channel.
- **`serve`** (`runtime/agent_server.py`) keeps one agent online: heartbeat thread (survives long model calls), long-poll for `message` events, adapter `resume` (fresh or sticky session), then writes the reply as a mailbox letter to the sender, publishes a `reply` event matched by `in_reply_to` (never by topic), records the read receipt (`via: "coord-live serve"`), and appends transport / agent / total latency. A `FAILED`/`UNKNOWN` adapter call is reported with its receipt and error and **no fabricated reply text**, still ACKed as read; it never answers itself or `reply` events.
- **`ask`** sends a question and blocks for the reply with an explicit deadline: 60 s when the target has fresh presence, **immediate exit 4** when nobody is listening, with `target.live`, `presence_age_s`, `wake_route` and a hint to start `serve` or pass `--dispatch`. Exit codes: 0 replied (`VISIBLE`), 4 timeout/offline, 5 reply with a failed receipt, 2 invalid arguments. `--dispatch` reuses the desktop-dispatch path (inbox injection + `dispatch_gate` one-event-id contract). `wait` long-polls (`--ack` writes receipts), `who` shows live agents and mailboxes nobody is listening to, `log` tails events.
- **🔴 Live round trip with a real CLI (qodercli)**: `serve --agent qoder --adapter qodercli --max-messages 1` answered `ask --text "请只回复六个字符：LIVE-OK"` with **`LIVE-OK`, receipt `VISIBLE`, exit 0**; metrics split **transport 0.0 s** vs **agent 68.16 s** (model startup/generation), total 68.537 s; ACK written with `via: "coord-live serve"`, reply letter stored in the asker's mailbox, presence `offline` after exit. Old path: median 13.7 days.
- **Rules**: `AGENTS.md` gains the "即时沟通优先" hard rule; `workspace-init`'s generated `AEP_JOIN.md` gains the same operating rule.
- **Tests**: 18 new (`tests/test_live_channel.py` 9, `tests/test_coord_live.py` 9). Full suite: 3,067 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed. Skill manifest regenerated: 127 commands, 65 documented (`coord-live` mutating).
- **Known gaps, stated plainly**: a non-interactive CLI process (`-p`) cannot be interrupted mid-generation, so a message arriving during an `aep do` attempt still waits for that attempt to end; the channel is local-filesystem only (same host or shared filesystem); an agent that does not run `serve` is still mailbox-only and `ask` fails fast rather than waiting days; an ACK still does not prove execution (`execution_proven` stays false).

## 0.7.13 — Mail now arrives with the task, and an unread letter fails the task

Closing a loop the protocol had been assuming instead of enforcing. Inventory of `coordination/messages/` on 2026-12-18: **23 mailboxes, 274 letters, 252 unread, only 12 acknowledged (4.4%)** — codex 28/0, workbuddy3 13/0, copilot-github 13/0, qoder 39/7. The sender deposited a letter and assumed the receiver would read it before starting; the receiver never opened the mailbox because the task arrived in a prompt, not in the mailbox. A convention ("read coord-digest first") cannot close that loop: the agent that does not look never sees the convention either. Design and evidence: `docs/coordination/MAILBOX_CLOSED_LOOP_20261218.zh-CN.md`.

- **Rule 1 — unread mail rides with the task.** Every prompt AEP sends to an agent now carries that agent's unread letters ahead of the task text: `aep do` (new `--mailbox-agent` / `--mailbox-root`), `coord-send --dispatch` (injected into the commander order text only; the stored message keeps its original `text`, injected ids recorded under `desktop_delivery.inbox_injected`), and `wake_ingress.dispatch_wake` (`result.inbox_injected`). No unread mail leaves the prompt byte-identical. Two renderings: `inline` (CLI) keeps full message ids and asks for `ACK <id> | <disposition>` lines in the reply; `desktop` omits raw ids and points at `coord-inbox --ack`, and neutralises stamp ids / `AEP-ACK` / `[AEP:...]` in letter bodies so `dispatch_gate` still counts exactly one event id. The block is capped (oldest 6 letters / 3000 chars) and names the remainder instead of silently truncating; corrupt letters are counted, never hidden.
- **Rule 2 — the receipt comes from the reply, not from file presence.** `coordination/inbox_gate.py` parses `ACK <id> | <disposition>` from the final reply (tolerant of markdown, case, full-width colon, pipe/dash separators, inline "ACK ... <id>"), considers only ids actually injected, and only then writes `acks/<agent>/<id>.json` with provenance (`via`, `task_id`, `attempt_id`, `reply_sha256`, `disposition`, `topic`; `execution_proven: false` — an ack is not proof of work). Existing receipts are never overwritten.
- **Rule 3 — no silent pass.** A dispatched task that carried unread mail and whose reply did not ACK every letter is not allowed to verify: `aep do` records `evidence.recorded{kind: "mail.ack", verdict: "UNVERIFIED"}` and `decision.recorded{kind: "mailbox", outcome: "unacked"}`, fails acceptance with `mailbox: unread mail not acknowledged: ...`, exits 1, and leaves the letters unread for the next attempt. All letters ACKed → `AGENT_ACK` / `acked`.
- **New `aep coord-inbox --agent X [--root R]... [--id ID] [--ack] [--disposition TEXT] [--check]`** — the command a dispatched agent is told to run: prints every unread letter in full across roots (merged, de-duplicated), writes nothing unless `--ack`, and with `--check` exits 3 while unread or corrupt mail remains (a ready-made start-of-work gate). Classified `mutating` in the manifest because `--ack` writes. `AGENTS.md` gains the hard rule ("开工先读信箱"); `workspace-init`'s generated `AEP_JOIN.md` gains the same operating rule.
- **Tests**: 35 new across `tests/test_inbox_gate.py` (14), `tests/test_runtime_mailbox_gate.py` (6), `tests/test_dispatch_inbox_injection.py` (9), `tests/test_coord_inbox.py` (6). Full suite on the working tree (which also carried another agent's in-progress gemini/uia3 tests, +23): 3,049 passed, 11 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`), 1,126 subtests passed. Skill manifest regenerated: 126 commands, 64 with a generatable description (`coord-inbox` mutating).
- **What this does not prove, stated plainly**: an ack is self-reported (`execution_proven` stays false), a desktop-dispatch ack is written by the agent running `coord-inbox --ack` itself, and there is no hard gate refusing to dispatch while unread mail exists — the enforcement is injection plus failed acceptance.

## 0.7.12 — A task goes in, a ledger explains what happened (runtime slice 0)

Slice 0 of the unattended multi-vendor line (`docs/coordination/RUNTIME_SLICE0_20261218.zh-CN.md`): a new `runtime/` kernel plus two CLI adapters, wired end to end by `aep do`. The whole slice is recorded in `docs/coordination/RUNTIME_SLICE0_AAR_20261218.zh-CN.md` (facts / deviations / improvements).

- **Append-only ledger, disposable index.** `runtime/events.jsonl` holds the twelve slice-0 event types in a strict envelope (unknown fields rejected, v1 stays v1); `runtime/index.sqlite` is derived and may be deleted at any time — replay from the log reproduces an identical projection (`test_index_loss_replays_to_identical_state`). The same `idem_key` with the same payload takes effect once (`duplicate=True`), a different payload raises `IdempotencyConflict`, and a torn tail line is reported as a `TRUNCATED_LINE`/`INVALID_JSON` diagnostic instead of blocking the next task.
- **Two CLI adapters with the five verbs** (`list_sessions` / `resume` / `send` / `read` / `observe`) behind an adapter facade (`adapters/__init__.py`, `AgentAdapter` protocol). Verified live against qodercli and copilot 1.0.124-3: the marker round-trip (`QINGJIAO-7319`) comes back intact from both. Copilot carries three traps, all handled in the adapter and written into `VENDOR_CLI_SESSION_PRIMITIVES_20261218.zh-CN.md` §1.5: the `result` event's `sessionId` is redacted by the CLI (`******`, not a valid path component → `--resume` fails with `os error 123`), stdout redacts secret-looking spans while the on-disk `events.jsonl` keeps them (streamed text is restored from the store only when the two match chunk by chunk), and **`-p` denies every tool without an allow rule** — a README question was answered about an unrelated project from priors. `resume` now passes a least-privilege `--allow-tool=read` by default; `AEP_COPILOT_ALLOW_TOOLS` widens it (`read,write,shell(git status)`), `none` restores deny-all.
- **`aep do` vertical slice.** `aep do --goal ... --acceptance ... --agents qodercli copilot --budget 20m --workspace <dir>` writes `task.created` → probes each candidate → `attempt.started` (fencing token) → `message.queued` → `resume` → `message.delivered` (receipt) → `evidence.recorded` (reply + independent acceptance check) → `attempt.ended` → terminal state. Exit codes: 0 verified, 1 failed, 2 invalid arguments, 3 blocked. Acceptance is decided by declared criteria (`contains:`, `not_contains:`, `regex:`, `min_chars:`, `min_lines:`, `nonempty`, `not_refusal`), never by the agent's own claim; the criteria are stored on `task.created` so re-running the same `--task-id` rebuilds the policy from the ledger alone. `aep runtime-status --workspace <dir>` prints the projection read-only.
- **Takeover rules are encoded, not improvised.** `UNKNOWN` never retries the same agent or session; a different agent may take over because the cause changed, and every attempt opens a fresh session so a committed message is never replayed. Only a definite `FAILED` receipt is retried. Resuming a `--task-id` whose driver died closes the abandoned attempt as `unknown` first, then skips the agents already attempted. `quota.signal{state: exhausted}` skips that agent with a `quota_skip` decision. The ledger's `attempt.ended` now checks fencing **before** "already ended", so a stale executor's late write is always diagnosed as `FencedError` / `FENCED_WRITE` rather than `TransitionError` (a non-fenced double end still raises `TransitionError`).
- **Command name conflict, disclosed.** `cli.py` already had another agent's `coord_do` envelope registered under `"do"`; the frozen design keeps `aep do`, so that envelope was renamed `coord-do` (both remain). The rename shipped in `a62c892`.
- **🔴 Live evidence, not just unit tests.** ① `T-LIVE-1` (qodercli): 78.753 s, `VISIBLE`, all three declared criteria met, `verified`, exit 0, 14 events, `diagnostics=[]`, reply 253 chars read back from the vendor session store. ② `T-KILL-1`: the whole driver tree (`aep.exe` → `python.exe` → `node.exe` + `conhost.exe`) was killed at 22:38:25.527; the recovery driver started `T-KILL-1-a2` at 22:38:28.430 — **2.903 s** to takeover, ≤ 60 s. a1 is kept as `unknown` + `fenced`, a2 (copilot, fresh session) verified the task, 21 events, `diagnostics=[]`. ③ Bounded soak (`soak_drill.py`, 5 m 17 s, three real tasks): normal qodercli task verified (97.5 s); kill copilot mid-attempt → qodercli takeover in 13.561 s → verified; `quota.signal` exhausted for qodercli → `quota_skip` decision, copilot verified (51.6 s). Final check: all three tasks `verified`, `diagnostics=[]`, delete-index replay equals snapshot, `index_matches_log=true`.
- **Fault injection matrix** (`tests/test_runtime_fault_injection.py`, 6 rows): killed executor, quota exhausted without replay, late write from a fenced executor refused with state unchanged, index loss replay, duplicate `idem_key`, torn tail line.
- **Test suite**: 2,999 passed, 10 skipped, 1 pre-existing environment failure (`tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`, unrelated to this slice), 1,126 subtests passed. The slice adds 38 adapter contract tests (2 live) and 21 `aep do` tests, 6 fault-injection tests, plus the generated skill manifest / command-surface docs regenerated for the two new commands (`aep do` mutating, `aep runtime-status` read-only): 125 commands, 63 with a generatable description.
- **Known gaps, deliberately not hidden**: the host concurrency cap (≤ 2 CLI children) from design §6 is not implemented yet (`aep do` is one driver, serial); the "overnight run" in this slice is a bounded 5-minute soak, not a literal 8-hour night; `quota_exhausted` detection is real for injected `quota.signal` and unit-tested from receipt text, but no live 429 has fired yet; a watchdog that auto-resumes abandoned tasks is next.

## 0.7.11 — The activity verdict read the foreground app's pixels

Found while re-running a passive `capture --ocr` of the backgrounded Qoder window on 2026-12-17: the run produced **two** screenshots. One was the target rendered off-screen by `PrintWindow`; the other was the WorkBuddy window that happened to be in front. The second came from `Get-ActivityEvidence`, whose OCR call `Get-WindowOcrText -Hwnd $Hwnd` never passed `-PixelSource` and therefore took the default `'screen'` — `CopyFromScreen`, i.e. the foreground desktop.

- **The verdict built from those pixels is published.** `activity_state` / `activity_evidence` go out on the `observe` receipt and on the delivery receipt, so a background window's busy/ready state could be read off a different application's text. This is the class v0.7.7 named — "publishing another app's pixels under this target's name" — one level down: v0.7.7 fixed the transcript screenshot and left the activity probe on the old default.
- **The fix passes the source through instead of assuming it.** `Get-ActivityEvidence` gains `-PixelSource` (default `'screen'`, so every caller that has already raised its target is unchanged); the single call site chooses `'screen'` only when the target *is* the foreground window and `'print'` otherwise, which is the same off-screen render `capture` uses. The evidence dict now also records `ocr_pixel_source` and `ocr_error`, so a reader can tell "read the wrong pixels" from "no pixels" from "nothing to read".
- **🔴 Counter-proof, same command, before and after.** Before: `capture --ocr` on the backgrounded Qoder window wrote two PNGs — the 3862x2110 Qoder window and the foreground WorkBuddy window. After: one PNG (3862x2110, the target only), and `observe --ocr` reports `activity_evidence.ocr_pixel_source: "print"`, `ocr_error: ""`, `activity_source: "uia-controls"`, `activity_state: "busy"`. Cost: `capture --ocr` 6.4 s against the 20 s budget the perception loop allows (`commander_uia._capture_uia`).
- **3 new tests** (`tests/test_passive_perception.py`, now 14): the function forwards the pixel source it was given and keeps `'screen'` as its default; the verdict records which pixels it came from and any OCR error; the call site picks `'print'` whenever the target is not the foreground window. Full suite: 2,887 passed, 1 failed (the known environmental `test_contained_test_cannot_request_breakaway`), 8 skipped.
- **CI's Windows legs were red for v0.7.8–v0.7.10, and this release turns them green.** `test_triage_marks_a_root_whose_real_tree_is_nested_instead_of_reporting_an_empty_queue` compared `str(nested)` against the defect path, but `coord_triage` resolves the roots it is given — on a Windows runner whose TEMP is an 8.3 short name (`RUNNER~1`) the two strings differ (`C:\Users\RUNNER~1\...` vs `C:\Users\runneradmin\...`). The test now compares `str(nested.resolve())`, the same normalisation the production code applies. That was the only failing test on both Windows legs (3.10 and 3.12); the Ubuntu legs and the offline-desktop-sdk leg were green.

## 0.7.10 — A root that looked valid reported an empty queue, and the summary agreed

Found by re-running v0.7.9's own counter-proof with the root paths it had quoted. `coord-triage --agent qoder --root "D:/ShortDramas"` answered `unread_mail: 0`, `stale_tasks: []`, `human_required_now: []`, `unreadable_tasks: 0` — a confident "your queue is empty" that hid **22 letters and 15 task files**, including the one task waiting on the user.

- **`D:\ShortDramas` passes the layout check and then reads nothing.** `has_coordination_layout` (`cli.py:739-740`) only asks whether `messages/` or `sessions/` exists; `D:\ShortDramas\messages\` does exist, holding `workbuddy/` and `workbuddy_ai/` but no `qoder/`. So the root is accepted, `unread_messages` finds no directory for this agent and returns `[]`, and `coord_file(root, "task_states")` resolves to `D:\ShortDramas\task_states`, which does not exist — `if task_dir.exists():` then skips the whole task scan. Measured, not inferred: `layout=True task_states=D:\ShortDramas\task_states exists=False`.
- **`unreadable_tasks: 0` meant "nothing was scanned", and the output could not tell the difference.** Both readings render as zero, so a root that was never read looked identical to a root that was read and found clean. This is the v0.7.8 defect class one level down: that release fixed "reading one root cannot see half the queue", this one is "reading a root that looks valid cannot see the queue at all". Same folding of "not found" into "zero" as F143.
- **The headline was the worst part.** `summary.unread_mail` stayed at **30** against a true **52**, and `next` read `13 stale task(s) a teammate can unblock, 1 need the user` against a true **2**. An agent that reads only the summary sees a healthy queue and never opens the rows.
- **The fix reports instead of substituting.** Each root row gains `root_defects`, with two kinds: `no_task_states` (names the path that was not found, so "not scanned" stops being indistinguishable from "clean") and `nested_coordination_root` (names `<root>/coordination`, its unread count for this agent and its task-file count). `unread_mail` keeps its true value for the root as given — the zero is no longer allowed to pass for a conclusion. `summary` gains `defective_roots` and `next` gains a clause naming how many roots could not be read. Substituting the nested root instead was rejected: passing both roots would then double-count, and that trade belongs to a reviewer, not to the author.
- **No shared path resolution changed.** `coord_file`, `has_coordination_layout` and `unread_messages` keep their semantics and their other callers; the detection lives entirely inside `coord_triage`, so every root that was read correctly before still reads identically.
- **🔴 Counter-proof, before and after, same command.** Before: `summary {roots 2, unread_mail 30, stale_tasks 14, human_required 1, teammate_actionable 13}`, `next "…1 need the user"`, and `D:\ShortDramas` carrying no marker at all. After: the same numbers plus `defective_roots: 1`, `next "…1 need the user; 1 root(s) could not be read for qoder, see root_defects"`, and `D:\ShortDramas` carrying `{"kind": "nested_coordination_root", "path": "D:\\ShortDramas\\coordination", "unread_mail": 22, "task_files": 15}`. Regression on the true roots is unchanged: `unread_mail 52, stale_tasks 16, human_required 2, teammate_actionable 15, defective_roots 0`, with `EP05-DEMO-CUT-20261213` still in `human_required_now`.
- **2 new tests** (`tests/test_coord_triage.py`, now 7). RED was `KeyError: 'root_defects'` then `KeyError: 'defective_roots'`. The first test's fixture was initially wrong — it built the nested tree at `<tmp>/coordination` while the root under test was `<tmp>/outer`, so the marker never fired; the fixture was corrected to model the real shape rather than the assertion being relaxed.
- **Governance: this round also broke two register entries, and that is disclosed rather than cleaned up.** Adding tests to `tests/test_coord_triage.py` changed its sha256 again, and that file is pinned as evidence in `138ac74eb07db6ac8888a500` (v0.7.8, VALIDATED, awaiting independent review) and `5a3bc52291b3b858a648c71e` (v0.7.9, PROPOSED). `improvement.py:145-149` re-hashes every prior event's evidence on each `advance` and exempts only `ROLLED_BACK`, so neither can move — `REJECTED` is blocked by the same loop and `ROLLED_BACK` is unreachable from `PROPOSED` (`TRANSITIONS`, `improvement.py:12`). The structural conflict between evidence freezing and TDD, the two fix directions that do not weaken the guard, and the evidence-discipline rule it implies ("never list a file you are about to modify as evidence") are recorded in `coordination/improvements/evidence/improvement-evidence-freeze-vs-tdd-20261215.md` and registered as candidate `1dab12af1c898004266b9e4b`. The nested-root defect above is registered as `b5d375247365bd46fedfdb11`, whose only evidence is a file that will not be edited again.

## 0.7.9 — The age gate hid the one task that was waiting on a person

Found by re-running v0.7.8's own `coord-triage` against the live roots and comparing it with the reading recorded when the command was proposed: `stale_tasks` had fallen from **17** to **16** and `teammate_actionable` from **16** to **15**, while `unread_mail` stayed at 52. Mail does not evaporate — one task had left the report.

- **The cause was the fix applied to that task.** `EP05-DEMO-CUT-20261213` was moved to `blocked` with `human_required=true` at 2026-12-15T13:54:18Z to record why it stopped (11 of 24 shots unrendered, four decisions needing the user). Writing the reason refreshed its `at`, so its age fell from **47.68 h** to **0.26 h**, below its own `stale_after_hours=24` — and the age gate was the only channel that produced a task row at all. Live proof before the fix: `EP05 in stale_tasks of: []`.
- **A tool that claims to report "everything waiting on me" cannot let one gate be the only door.** `coord_triage`'s docstring says everything waiting; its implementation emitted only tasks past an age threshold, and `summary.human_required` counted only inside that list. A task freshly marked as needing a person was therefore indistinguishable from one that did not exist — the same folding as F143 and as `unread_messages`' silent `continue`, with the trigger being "recently updated" rather than "failed to parse".
- **`human_required_now` is a second door, not a redefinition of stale.** Each root row gains `human_required_now`: `human_required=true` with a phase in `blocked` / `needs-review` / `waiting`, **regardless of age**, carrying `age_hours` and `next_action`. `summary.human_required` is now the deduplicated union of stale-and-needs-a-person and needs-a-person. `stale_tasks` keeps its age gate, its ordering and its meaning, and `teammate_actionable` remains its subset — so the readings registered in v0.7.8 stay comparable.
- **No interface change, so no doc regeneration.** Command name, flags and the repeatable `--root` convention are untouched, and `skill_manifest` records the parser surface rather than the output shape: the manifest digest stayed `sha256:89c11909…`, `check()` stayed `in_sync: true`, and the absorption doc's 123/61 counts were unaffected.
- **🔴 Counter-proof on the live roots, which is the only evidence that the ruler sees the change.** After the fix, against `D:\ShortDramas\coordination` and `K:\PythonProjects5\agent-evolution-protocol\coordination`: `EP05-DEMO-CUT-20261213` present in `human_required_now` with `phase=blocked`, `age_h=0.26`; `summary.human_required` **1 → 2**; `stale_tasks` still 16, `teammate_actionable` still 15. The same command returned `[]` for EP05 before it. Re-run on 2026-12-15T14:2xZ the reading is unchanged except age: `unread_mail` 52, `stale_tasks` 16, `human_required` 2, `teammate_actionable` 15, EP05 at `age_h=0.49`.
- **The root paths in that bullet were wrong when first written, and are corrected here.** This entry originally said "against `D:\ShortDramas` and this repository's root". Neither is a coordination root for this command: `K:\PythonProjects5\agent-evolution-protocol` has no top-level `messages/` or `sessions/` and `coord-triage` rejects it outright (`is not a coordination root`), while `D:\ShortDramas` *is* accepted by `has_coordination_layout` but resolves `task_states` to `D:\ShortDramas\task_states`, which does not exist. The readings above came from the `coordination/` subdirectories. That mistake is itself a defect, registered separately below.
- **1 new test** (`tests/test_coord_triage.py`, now 5): a task touched seconds ago, `blocked`, `human_required=true` must appear in `human_required_now`, must **not** appear in `stale_tasks`, and must count once in the summary. RED was `KeyError: 'human_required_now'` — predicted in the evidence file before the code was written. Full suite: **2,027 ran, 5 skipped, 0 failures** (139 s).
- **Governance note.** `/coordination/` remains gitignored (`.gitignore:40`), so this release's evidence file and register records have no git recovery path, and the evidence sha256 `9919b20e…` is pinned in the register and must not be edited afterwards. `check_claim` fences on the register's event chain (`improvement_work.py:86`), not on evidence file contents, so adding tests after proposing does not fence the claim — but `--ttl` is seconds, bounded `1..3600` (`improvement_work.py:92-93`), which is what cost a fenced `advance` earlier the same day.
- **🔴 This release broke v0.7.8's review path, and the break is disclosed rather than cleaned up.** Adding the 5th test to `tests/test_coord_triage.py` changed its sha256 from `1009ec5f…` to `9c45f947…`. That file is pinned as evidence in candidate `138ac74eb07db6ac8888a500` (v0.7.8, already **VALIDATED**, waiting on an independent reviewer), and `improvement.py:145-149` re-hashes every prior event's evidence on *each* `advance`, exempting only `ROLLED_BACK` — so no one can now move it to `REVIEWED`. The v0.7.9 candidate `5a3bc52291b3b858a648c71e` is stuck the same way at `PROPOSED`, where `REJECTED` is also blocked and `ROLLED_BACK` is unreachable (`TRANSITIONS`, `improvement.py:12`). Neither candidate was edited, reverted or deleted; both stay in the register with the conflict documented in `coordination/improvements/evidence/improvement-evidence-freeze-vs-tdd-20261215.md`.
- **The underlying conflict is structural, not an operator error.** Evidence freezing assumes evidence files are immutable for a candidate's lifetime, but a code change's evidence necessarily includes the test file TDD edits *after* proposing. Freezing it pre-change makes the candidate unadvanceable past the stage where the change lands; proposing after the test exists keeps the machine moving but drops the "watched it go red" evidence. A proposed direction that does **not** weaken the guard — declared mutable evidence whose change is *recorded* as an event instead of blocked — is registered as a candidate for review; relaxing an anti-collapse guard is exactly the kind of change that must not be granted by its own author.

## 0.7.8 — Half a queue: a digest that reads one root cannot see a two-month-old letter

Reported by the agent that missed it: four capability-correction claims from `workbuddyai`, dated 2026-12-14T09:16:02Z (`coordination/messages/qoder/20261214T091602374267Z-125ed419.json`), sat unread until the directory was listed by hand. The cause was not a missing command but running the existing one once.

- **`coord_root()` is a single value and `coord_digest` reads exactly that one root** (`cli.py:328`, `:688`, `:702`; `coord-status` likewise at `:1809`). Measured across the two roots this agent belongs to on 2026-12-15: `D:\ShortDramas` **22** unread, oldest `2026-11-25T07:28:49Z`; `K:\PythonProjects5\agent-evolution-protocol` **30** unread, oldest `2026-10-13T13:30:09Z` — about two months. **52 letters, half of them invisible**, and no command in the repository answered "how much waits on me in total".
- **`unread_messages()` drops a corrupt letter without a trace.** Its `except ProtocolError: continue` (`cli.py:384-397`) neither counts nor names the file, so a broken notice is indistinguishable from an empty mailbox. Same shape as F143: folding "nothing parsed" into "zero" keeps the ruler green forever. Probed on live code rather than read off the source — `read_json` is `load` (`:202`), which raises `cannot read JSON ...\bad.json: Expecting value: line 1 column 21 (char 20)`.
- **The fix adds a reader instead of changing one.** `unreadable_messages(root, who)` lists the files that cannot be parsed, and `coord-digest` gains an `unreadable` field beside an untouched `unread_count`. `unread_messages`' signature and return stay as they are because it has six call sites in `cli.py` (`:668`, `:688`, `:702`, `:746`, `:1809`, `:2012`) and two in tests; reshaping a shared interface for one new field is the expensive direction.
- **`coord-triage` answers the question nobody asked.** `--agent X [--root R]... [--limit N]` merges unread mail across every root, carries the oldest timestamp per topic, reports unreadable mail *and* unreadable task files, and splits stale tasks into `human_required` versus `teammate_actionable` rather than one flat list. Repeatable `--root` follows the convention `coord-join-audit` already established (`:5097-5100`); no root registry is introduced. Read-only, zero write path, zero migration.
- **Live reading on both roots**: 52 unread, 17 stale tasks, 1 `human_required`, 16 teammate-actionable. `coord-status` already listed stale tasks (`:1837-1851`) but mixed the two kinds together, so a reader could not tell which waits a teammate can clear and which waits on the user.
- **The near-duplicate, caught before it was built.** This round's first gap list included "fetch one letter's full text by id". That was false: `coord-digest --limit 1 --preview-chars 4000` returned doubao's complete body to the last character. The 240-character default (`cli.py:4615`) was the truncation, not a missing capability. Registered in `coordination/improvements/evidence/coord-triage-gap-20261215.md` §四 so the next agent does not rebuild it. The real failure was not running `--help`, and not running digest against the second root.
- **EP05's wait was a step no machine can take.** `D:\ShortDramas\coordination\task_states\EP05-DEMO-CUT-20261213.json` sat at `phase=needs-review`, `human_required=false`, `at=2026-12-13T14:11:02Z` — **47.68 h** stale against a 24 h threshold — with `next_action` "Wait for teammate critique on the s015->s016 exterior-to-interior cut". `workbuddyai` had already stated it would not edit another agent's task state. It is now `blocked` with `human_required=true` and the four decisions that genuinely need the user, written through `coord-task-state` and read back from disk.
- **4 new tests** (`tests/test_coord_triage.py`), each naming the production change that would break it: dropping a root from the scan, keeping the silent `continue`, flattening stale tasks without `human_required`, and letting `unread_count` hide a corrupt file. RED was three `AttributeError: module 'agent_evolution_protocol.cli' has no attribute 'coord_triage'` and one `KeyError: 'unreadable'`. Full suite after the docs were regenerated: **2,026 ran, 5 skipped, 0 failures** (`python -m unittest discover -s tests`, 165 s).
- **The generated docs caught this change, which is the point of them.** Adding a command without syncing `docs/coordination/` turned four tests red: `test_skill_manifest.py` pins the committed manifest against the live parser and pins the two counts quoted in `THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md`. Regenerated with `skill_manifest.write()` (manifest digest `sha256:89c11909a482431c4f4913768a3337b144055f255616bed8385647f7412dfb95`, `in_sync: true`, `missing: []`) and the prose corrected from 122/60 to **123 commands, 61 with a generatable description**. Prose cannot fail; that is why the surface is generated.
- **Two findings recorded, deliberately not fixed.** ① `/coordination/` is gitignored (`.gitignore:40`), so the improvement register and every evidence file live outside version control — a delivery with no recovery path. What gets tracked is the operator's call, so this release does not change it. ② The generated manifest labels `coord-triage` as `mutating`, because `READ_ONLY_COMMANDS` is a declaration list and omitting a command is the documented safe direction (`skill_manifest.py:45-48`); the same row's description already says "Read-only". Widening that declaration is left for review rather than folded silently into this release.

## 0.7.7 — Perception stops touching the desktop, and a healthy tick stops being killed

Reported as a behaviour, not a bug: *"AEP keeps opening PowerShell windows, keeps taking my focus away from what I am typing, keeps switching the agent windows, and does nothing."* Three separate defects produced that one experience, and the third is why it never stopped.

- **The launcher was the only one in the package without `CREATE_NO_WINDOW`.** `uia_argv.run` — the one on the perception hot path — called `subprocess.run` bare, while `acp_probe`, `agentd_guard`, `agent_s_pc`, `desktop_providers`, `host_capabilities`, `orca_adapter` and `resident_guardian` all suppress the console. `host_capabilities.py:81` even carries a comment about "a probe that flashes a console window". Measured on `D:\ShortDramas`: 8 spawns in 140 s, every one of them a visible console.
- **`capture` raised its target before every screenshot, and that was the wrong fix for a real problem.** `CopyFromScreen` samples the foreground desktop, so a background Electron window would have yielded whichever app was in front. The repair made reading a background client mean *bringing it to the front*: `ShowWindowAsync(SW_RESTORE)` → `SetForegroundWindow` (throwing `WINDOW_FOCUS_DENIED` on failure) → 600 ms wait. On a 60 s loop over seven clients that is seven focus changes a minute, forever.
- **`PrintWindow(PW_RENDERFULLCONTENT)` renders the target into a device context, so the pixels are the target's own regardless of z-order.** `capture` now reads that way and never raises a window. Verified against five live clients with the foreground window recorded before and after: `chatgpt` 8912 chars, `doubao` 22664, `qoder` 76668, `github_copilot` 7660, `workbuddy_ai` 675 — `foreground_unchanged: true` and `new_visible_windows: 0` on all five, `pixel_source: "print"` throughout.
- **A failed off-screen render is reported, not escalated.** A minimised Chromium surface returns a uniform frame; `Test-AepBitmapBlank` samples a grid to tell that from a real screenshot, and the mode then reports `BACKGROUND_CAPTURE_UNVERIFIED` instead of quietly falling back to foreground pixels under the target's name. Same stance `observe` already took. `AEP_CAPTURE_ACTIVATE=1` restores the old raise-then-copy path for a client an operator has measured as unable to render off-screen, and **puts the previous foreground window back** with `SW_SHOW` (not `SW_RESTORE`, which would also un-maximise it).
- **The receipt stops asserting `foreground_changed = true` unconditionally.** It now reports what happened: `activation: passive|forced`, `pixel_source`, `ocr_skipped_reason`, and `capture_scope: offscreen-whole-window|foreground-whole-window`.
- **Third defect, and the reason the other two kept happening: a healthy tick was being killed as a hang.** The loop stamped its heartbeat only when a tick *finished*. A perceiving tick costs about as much as the interval itself, so the gap between heartbeats was `interval + duration` — measured at **120 s on a 60 s loop** — against a guardian staleness window of **90 s**. `D:\ShortDramas` was restarting its supervisor every ~4 minutes: `HEARTBEAT_STALE:TERMINATED`, one `TICK_COMPLETED` per child, `dispatched: []`, and a fresh burst of window reads on every restart.
- **The fix is a heartbeat at tick start, and it makes the watchdog stricter rather than looser.** The gap becomes `max(interval, duration)`; a tick that genuinely hangs still trips staleness 90 s after it began. The status is the pre-existing `STARTED`, **not** a new `TICK_STARTED`: a guardian running older code treats any status outside its whitelist as `HEARTBEAT_FAILED` and terminates the child, so a clearer name would be a landmine on every host that upgrades the supervisor before the guardian — which is every host, since the guardian spawns it. `tick` disambiguates: `tick 0` is the process start, `tick N` is the beginning of tick N.
- **16 new tests.** 11 pin the invisible-perception contract (both launcher paths hide the console; the raise call cannot escape the `AEP_CAPTURE_ACTIVATE` guard, checked structurally rather than by substring; other modes keep screen pixels; `PW_RENDERFULLCONTENT` is what is called; a failed render surfaces as `BACKGROUND_CAPTURE_UNVERIFIED`; the receipt stops claiming a change that did not happen; a forced activation restores the previous window). 5 pin the liveness contract (the heartbeat on disk is fresh *while* the tick body runs; the stamp carries the fields `resident_status` needs or the control plane flaps to `HOLD` mid-tick; a running guardian accepts it; a 120 s-old stamp is still `HEARTBEAT_STALE`; the log shows one stamp per tick).
- **Still the caller's decision, not this code's**: `D:\ShortDramas` runs `perceive` on every tick, which is ~35 s of work per 60 s interval. Perception is now invisible, but it is still not free, and `--no-perceive` remains the knob for a loop whose job is dispatch rather than reading.

## 0.7.6 — "unknown" is not "busy", and a memo a local variable can eat

`READY_AFTER_BUSY` existed as a branch and never did what its name promised in the one case that matters. A `wait_for_ready` order was resumed **only** when the readiness probe answered `ready`; every other answer left it at `DEFERRED` with no retry at all. So an order waiting on a busy client was *less* likely to move than an ordinary deferral, which has a bounded backoff — the fast path had become a veto.

- **Three answers, three responses.** `ready` resumes immediately (the point of polling: move when the agent is free, not when a timer says so). `busy` waits — a retry now would interject into the run we are waiting for, and that judgement was already correct. **`unknown` falls back to the ordinary backoff**, because an unreadable signal is not evidence of busyness: the probe failed, the profile has no visible ready control, or the client exposes no such affordance. Those three cases had been silently parked until `expires_at`.
- **The fallback is safe, and not because it is optimistic.** `_auto_resume_due` independently requires `_preinput_retryable` — durable proof that nothing was typed — plus a deferral budget and a backoff. Readiness decides *when*, never *whether* it is allowed to replay.
- **The readiness probe is now read once per target per tick.** `_profiled_readiness` enumerates a window's whole UIA tree, which the capability matrix measures at ~1.4 s. Two orders waiting on the same agent paid it twice in one tick; twenty paid it twenty times. Same rule as `fleet` (61 s → 12 s) and the capability matrix: **read the expensive thing once, decide on what you read.**
- **The tick now reports what it believed.** The result carries `readiness: {agent: {status, activity_state}}` and `watch` prints it per tick, so a resident scheduler's own log answers "why is this order still DEFERRED" without anyone re-running the probe by hand.
- **Found while writing the test: a local variable ate the memo.** The branch assigned `readiness = readiness_for(...)`, rebinding the name of the memo dict and replacing every other target's answer with this one. The probe-per-target test caught it on the first run; the fix is the rename to `probe`, and the comment says why the name is not free.
- **4 new tests**: a ready target resumes before the backoff would allow, an unreadable readiness falls back to the backoff, the probe runs once per target per tick (two orders, one call), and the tick result carries the readiness it acted on. The existing "busy is polled, not retried" test passes unchanged — the distinction is between evidence and the absence of it, not between two kinds of waiting.
- **What is still missing, stated rather than implied**: this is the *poll* half of "tell me when you are free". The hub still asks. A push version needs a resident listener, and the orphan problem that comes with one was only just closed in v0.6.94. `docs/HUB_POSITIONING_AND_CHARTER_20261211.zh-CN.md` §5 gap ② now says which half exists.

## 0.7.5 — A tick that rewrites a closed order is not waiting, it is lying to the cooldown

Measured while deciding whether to turn dispatch on for the `D:\ShortDramas` guardian: 91 orders, 56 of them long past `expires_at`, and every 60-second pass appended a fresh identical `FAILED/EXPIRED` row to each one. `_record_attempt` writes two files per row, so that is 112 rewrites a minute, ~161,000 a day, ~26 MB a day, with no ceiling on `attempts` — the worst order already carried 1,026 rows / 167 KB.

- **The expiry branch leaves a closed order closed.** `FAILED` is deliberately not in the skip set, because a person can re-drive an expired order; the branch therefore re-ran every tick on orders that had already expired. A tail row that is already `FAILED`/`EXPIRED` with no transport is the same fact, so the tick moves on without writing. The first pass through the branch still records the expiry exactly once, so nothing that was true about an order stops being true.
- **`_record_attempt` caps consecutive identical terminal rows at three.** The tick guard covers the one caller that runs on a clock; every other caller needs the append itself to converge. Three mirrors `CEASE_AFTER_FAILURES`: the repeats that say "it was written again" stay, the rest are not re-written forever.
- **Only terminal states are capped, and that is load-bearing.** `attempts` is not just a log — `_deferred_count` reads the `DEFERRED` rows to bound `AUTO_RESUME_LIMIT`. The first version of this guard capped those too and `test_unattended_resume.test_the_budget_is_bounded` went red: suppressing a deferral row silently enlarges the automatic-retry budget, which is the exact quantity 0.7.2–0.7.4 spent three releases making honest. `TERMINAL_ATTEMPT_STATES` is the boundary.
- **The wasted writes were not harmless, which is why the guard is not a no-op.** On a copy of the live root, the fabricated rows drove `target_cooldown` for one target from 1 real failure to 15, and that held the target's genuinely resumable order at `COOLDOWN` for the whole simulation. With the guard it resumes on the first tick. Across all 91 orders the final verdict differs on exactly that one order, and it differs in the direction the evidence supports.
- **5 new tests** (`tests/test_expiry_repeat_guard.py`): a tick does not rewrite an order already marked expired (byte- and mtime-level, both files), the first pass still records the expiry once, identical terminal notes stop appending at the cap, a real state change still records, and repeated `DEFERRED` rows keep counting past the cap. Full suite: 2,856 passed, 8 skipped.

## 0.7.4 — The counter fills itself, and only from reasons retrying cannot fix

0.7.0 built the gate and stated its own limit plainly: adapter receipts carry no `why_not`, so the automatic path does not record fingerprints and the only writer was a human calling `record-route` once per round. A gate nobody feeds is a rule in a document. This release adds the writer.

- **`route_ledger.observe` records what a tick's dispatch proved.** `commander.tick` calls it on every order it dispatched, after the loop. The result gains a `recorded` list, and `watch` prints it per tick, so a resident scheduler's own log says whether the counter is filling.
- **An allowlist, not "any failure".** Only `EXECUTOR_TOO_LOW`, `SESSION_MARKER_MISSING`, `DISPATCH_ERROR`, `NO_WINDOW` and `WINDOW_NOT_FOUND` count, and only from `receipt.status`. Most failures are about the **order**, not the **route**: `EXPIRED` is a deadline passing, `INSTRUCTION_REVISION_SUPERSEDED` is the task text changing, `STALE_IMPROVEMENT_STAGE` is the proposal moving on. Recording those as route blockers would take an agent off the whole fleet because one order ran out of time — the same collapsing error that made `0 of 20 reachable` unreadable. `AGENT_BUSY` is excluded for the mirror reason: it is the cooldown's question and its remedy is waiting.
- **One attempt is one entry, however many ticks look at it.** A tick observes every order it touched, so without an identity an order parked at a blocker would write the same entry every tick and reach the threshold in three ticks — reporting a route as exhausted because the clock moved, which is the exact confusion this module exists to remove. The identity is the order id plus the attempt's own timestamp; re-observing the same attempt returns `None` rather than a second entry.
- **Recording happens after the loop, not inside it.** A tick decides from the state it read at the start — the rule the cooldown and the gate already follow. Writing mid-loop would make the outcome depend on the order the orders happened to be iterated in, which is not a fact about any of them.
- **A success clears the run**, as it did before: an attempt at `AGENT_ACK` writes `cleared`, which breaks the streak. Reaching the agent is proof the route works.
- **A nameless attempt is ignored, not refused.** `record` raises on a blocker with no fingerprint — correctly, since three empty reasons look like a repetition. `observe` is the caller that must not let that exception stop delivery, so it checks first and returns `None`. A scheduler that stops because a receipt was vague is worse than one that learns nothing from it.
- **Behaviour change worth naming: `EXECUTOR_TOO_LOW` orders now stop sooner.** That status is deliberately excluded from the auto-resume budget because it proves nothing was typed, so such an order used to retry until `expires_at`. After three identical attempts the gate takes over: the order parks at `ROUTE_EXHAUSTED`, naming the blocker, instead of burning attempts against a wall that will not move.
- **Still two writers, and the doc says so.** Automatic coverage is the dispatch stage only; `presence` and `channel` blockers produce no receipt status, so `record-route` remains the writer for those. `docs/ROUTE_EXHAUSTION_20261212.zh-CN.md` §5 no longer says "the automatic path does not record", because that sentence is now false — it says which half it covers.
- **9 new tests** (`ObserveTests`): a structural failure is recorded, the same attempt seen twice is recorded once, three distinct attempts exhaust the route, `EXPIRED` is not a route blocker, `AGENT_BUSY` is not, a nameless attempt is ignored rather than refused, reaching the agent clears the streak, **a real `tick` records what its dispatch proved**, and an ACK that arrives by read-back clears the streak.

## 0.7.3 — The document said "no data" where the truth was "locked data"

A correction to `docs/HUB_POSITIONING_AND_CHARTER_20261211.zh-CN.md`, which is where the wrong claim was written down. 0.7.1 fixed the probe; this fixes the sentence that made the probe necessary.

- **§2.5 said "各家 GUI 客户端不暴露额度".** That is not what was measured. What was measured is that one tier — protocol replies — carried no quota, and the conclusion was written as though all four tiers had been tried. The client state database does expose it. The sentence now carries a dated correction block rather than being silently edited, because a document that quietly changes its mind cannot be cited.
- **The direction of the conclusion did not change; the reason did.** Cost routing is still not built. But "the number cannot be measured" is a dead end that can only be waited out, while "the number is there and reading it needs a decision" is a cost someone can accept or refuse. Those two states call for different next actions, and only one of them is true.
- **The gap table in §5 now reflects both releases**: gap ④ is marked done (v0.7.0) rather than proposed, and gap ③ moves from "cannot be verified" to "verifiable at a price", naming `QUOTA_RECORD_ENCRYPTED` as the evidence.
- **No code change.** Version bumped so the corrected document is a citable point rather than an unversioned edit.

## 0.7.2 — A branch that could only be tested on one platform was not needed

0.7.1 went red on both Ubuntu legs: six errors, all `NotImplementedError: cannot instantiate 'WindowsPath' on your system`. The cause was in the tests, not the probe — `mock.patch.object(hc.os, "name", "nt")` patches the *shared* `os` module, and `pathlib` picks its `Path` flavour from that same attribute, so simulating Windows on Linux made `Path(...)` itself raise. The Windows legs were green the whole time.

- **The fix is to delete the branch, not to work around it.** `_quota_databases` had `if os.name != "nt": return []` in front of a lookup that already depends on `%APPDATA%`. A host without that variable has no client state to read whatever it calls itself, so the platform test was a second fact to keep true and nothing more. It is gone; the layout decides.
- **The consequence is the honest one**: on Linux the probe now reports `NO_CLIENT_STATE` for the same reason it does on Windows with no client installed — there is no state database at that path — instead of claiming a platform verdict it never verified.
- **The path is injectable, so the test needs no global patching.** `probe_usage_quota(appdata=..., apps=...)` takes the folder and the app list as arguments. Reaching them through `os.environ` and `QUOTA_APPS` would have worked on one platform and been untestable on the other, which is the shape of a test that proves nothing: green where the branch runs, red where it cannot.
- **This is the 2026-12-12 lesson applied to itself.** The rule recorded after the last time this happened was "a platform branch has to be runnable on any platform — make the branch injectable, do not rely on CI to land on the right OS". 0.7.1 wrote the branch anyway. Removing it is cheaper than making it injectable.
- **No probe behaviour changed on Windows**: same four reasons, same `0.03 s`, same `QUOTA_RECORD_ENCRYPTED` verdict on this host. 64 tests in the two affected modules, full suite unchanged.

## 0.7.1 — "There is no record" and "the record is locked" are different answers

0.7.0 shipped with a sentence in the positioning document saying credit routing **cannot be measured**, on the evidence that ACP replies carry `stopReason` but no token count and GUI clients expose no quota. That sentence was wrong, and the correction came from the user, who pointed at the obvious place: **the count is in the agent's sidebar or settings**. A number a person can read is stored somewhere. The mistake was not the failed search, it was writing "unmeasurable" when the search had only covered one tier.

- **The sidebar's storage is `%APPDATA%\<App>\User\globalStorage\state.vscdb`** — a SQLite database, and the same layout across Qoder, WorkBuddy, CodeBuddy, Trae and Lingma. It can be read without disturbing the running client (`mode=ro&immutable=1`), so the probe costs 0.03 s and takes no lock.
- **The record exists and is encrypted.** Qoder holds `secret://aicoding.auth.creditUsage` and `secret://aicoding.auth.userPlan`. Both are `v10` Chromium envelopes; `CryptUnprotectData` refuses them because the AES key lives in `Local State` behind DPAPI. So the finding is **`QUOTA_RECORD_ENCRYPTED`**, which says: there is a record, it is real, and it is locked. That is a different sentence from `NO_QUOTA_RECORD` and it has a different remedy.
- **Four reasons, never merged.** `NO_CLIENT_STATE` (no client installed here), `NO_QUOTA_RECORD` (the database was read and nothing in it looks like a count), `QUOTA_RECORD_NOT_A_COUNT` (a plaintext record exists but holds no numbers), `QUOTA_RECORD_ENCRYPTED` (a secret envelope). Collapsing them would repeat the `0 of 20 reachable` mistake in a new place: one number hiding four situations that need four different responses.
- **Two false positives are named in the code, because both cost real time.** `CodeBuddy-auth-...-usages` reads exactly like a counter and is 113 bytes of `{extensionId, extensionName, scopes, lastUsed}` — which extension was used, not how much. And searching these directories for `prompt_tokens` matches `ai_tracker/*.jsonl` and `graph.db` **because Qoder indexes this repository's source code**, which contains the word. A grep that finds the word "usage" is not a usage record.
- **The probe uses an allowlist of key shapes plus a decoy list, not a keyword scan.** The first version scanned for `usage` and immediately picked up `icube.dollarUsageBillingNotice.hasSeen` (a "have you seen this notice" flag) and `previousAgentData_...`. A record only counts as readable if its plaintext actually contains numbers.
- **The other two tiers are ruled out with reasons, not skipped.** UIA: Qoder exposes 14 elements, 5 named, all window chrome — the sidebar is not in the tree. OCR: the number appears only after navigating to the panel, and an OCR'd `10.0` and `100` are the same readback with no cross-check. Both are recorded in the probe's docstring so the next person does not re-run them.
- **`method: "sqlite"` is a new value in the capability matrix**, and it means *another kind of evidence*, not weaker evidence. The matrix is ordered by source of truth — `protocol > file > uia > ocr` — and parsing another application's state database is `file`, stated plainly rather than dressed up as a protocol.
- **`aep do capabilities` no longer says "install something" for a record it could not read.** The `next` line now splits `*_NOT_FOUND` (a tool this host does not have) from everything else (a record that exists and could not be turned into state), because telling someone to install software they already have is worse than saying nothing.
- **What this still does not do.** Decrypting the envelope means building a Chromium secret-store decryptor for a cached number of unknown age — that is not a metrics read and it does not belong in a diagnostic. So the honest state of cost routing after this release is: **the number is known to exist, its location is known, and reading it is a deliberate decision nobody has made yet.** That is a smaller claim than 0.7.0's, and it is the one the evidence supports.
- **6 tests** (`UsageQuotaTests`): no client state, no quota record, a plaintext record without numbers, an encrypted record, a decoy key that must not count, and an unreadable database that must not crash the probe.

## 0.7.0 — The same blocker three times is one route, not three attempts

`target_cooldown` asks "has this target been failing lately" and its remedy is *wait*. That is the wrong remedy for the case that actually wastes a fleet: a stale heartbeat does not become fresh because an hour passed, and an unreadable transcript does not become readable because we tried again. The remedy is to **change the route**. This release makes a repeated blocker visible, and stops the scheduler from walking it again.

- **The unit is a fingerprint**: `(blocking_check, why_not)`, both structured tokens from `diagnose-delivery` (`presence` / `PRESENCE_STALE`). "The same blocker" is therefore a string comparison, not a judgement call. The two halves are separated by `\0` rather than concatenated, so `("ab","c")` and `("a","bc")` cannot collide.
- **Three rules that do not bend.** A blocker with no name is refused, because three empty reasons compare equal and look exactly like a repetition. A success breaks the run, because reaching the agent is proof the route works and a counter that survives one is a counter that lies. An entry without a fingerprint breaks the run, because an unlabelled observation cannot be evidence of repetition.
- **`aep do record-route --to X`** diagnoses and remembers; **`aep do route-status --to X`** answers whether the route is still worth walking (`FAILED / ROUTE_EXHAUSTED` when spent); **`fleet`** gains `route_strikes` and `route_exhausted` per row.
- **`record-route` is a separate verb on purpose.** `diagnose-delivery` is read-only and stays read-only; a flag on it that sometimes writes would make its declared `reads_only` a lie, and the manifest rule against that is why the flag is not there. A test asserts the catalogue still declares which verbs write.
- **The write is verified by reading it back**, fingerprint and timestamp, rather than by trusting the return value. A recorder that trusts itself reports success after a failed fsync.
- **The gate is symmetric with the cooldown**: `commander.tick` now holds an order with `held_by: ROUTE_EXHAUSTED`, naming the check, the reason, the count and the moment the run started. It gates the automatic tick and **not** an explicit dispatch — a person who reads the finding and sends anyway is exercising judgement the scheduler does not have.
- **It is a counter, not evidence.** Capped at 50 entries per agent, because a supervisor loop may write it every tick and an uncapped append-only file in that position fills a disk. Deleting `route_ledger/` disables the gate and destroys nothing else, which is exactly why the cap is safe.
- **Stated rather than implied: the automatic path does not record fingerprints yet.** Measured on real orders, adapter receipts carry `input_found`, `status` and `method` but no `why_not`/`blocking_check`, so there is nothing structured to fingerprint. The only writer today is `record-route` — that is, the hub or a supervisor loop calling it once per agent per round.
- **25 tests** in `test_route_ledger.py`: six on the arithmetic, three on fingerprints, seven on storage (including an agent name that cannot escape its folder and a corrupt file that reads as no-history rather than crashing), four on the scheduler gate, four on the verbs.

## 0.6.99 — A different name is not a second opinion

The `REVIEWED` guard compared actor strings. A script passes `--actor fixture-reviewer` and satisfies it. Meanwhile `scripted_roles` lived only in the acceptance report and never entered the proposal, so a scripted review and a real one were **indistinguishable in `coord-improvement status`** apart from free-text `note` — and free text is something anyone can write. The pipeline has therefore never been able to say whether any review it recorded was real, and `independent_agent_review: false` was a hardcoded literal rather than a finding.

- **`REVIEWED` now requires `--reviewer-kind`**: `agent-session`, `independent-process`, `human`, or `scripted`. Required rather than optional, because an optional field that defaults to "fine" is never filled in.
- **`scripted` may advance.** Refusing it would make the acceptance drill impossible. What it may not do is look like a real review afterwards: the kind is written onto the event, and `status` reports `reviewer_kind` plus `scripted_review`.
- **The flag is refused outside `REVIEWED`.** A flag sprinkled over every transition creates a false impression of coverage; passing `--reviewer-kind` to `TRIAL` raises.
- **Old journals stay readable and are not guessed at.** A `REVIEWED` event written before this field existed yields `scripted_review: None` — neither provably scripted nor provably real. Returning `False` there would be a guess dressed as a fact, in the one field that exists to stop exactly that. Same rule as "an absence is not a refutation".
- **`independent_agent_review` in the acceptance report is now derived** from `reviewer_kind` instead of hardcoded to `False`. The drill uses `scripted`, so the value is unchanged — but it is now a finding, not an assertion. A 15th check, `scripted_review_recorded`, asserts the flag actually reached the journal rather than assuming it would.
- **What this does not fix.** `reviewer_kind` is a declaration, not authentication. Someone can still report `scripted` as `agent-session`; a same-machine file writer has always had that power. What changed is that an honest record is now **distinguishable**, where before it was not.
- **Charter amended**: `docs/EVOLUTION_EXECUTION_PACT.zh-CN.md` records the new clause, the drill's changed derivation, and the boundary above.
- **7 tests** (`ReviewerKindTests`) plus the lifecycle guard updated: a review with no kind is refused, an unknown kind is refused, a kind on a non-review stage is refused, `scripted` reports itself, an independent kind does not, and a legacy row reads as unknown rather than as `False`.

## 0.6.98 — Can this machine work at all, and a red CI caused by a hardcoded version

0.6.97 shipped and its CI went red on every leg, for one reason: `tests/test_version_consistency.py` asserts the version literal a third time. Bumping two sources of truth and not the third copy is not a bug in the system, it is the test duplicating a fact it already checks twice. The literal is kept (a release gate someone else may be relying on) and updated; the friction is recorded rather than quietly removed.

- **`aep do self-check`** answers "can this machine do the work at all" in three checks: is the interpreter self-sufficient (a host interpreter reproduces here and nowhere else), can state be read at all (the capability probes), and is this directory a coordination root rather than a directory that merely exists. Measured on this host: **0.05 s**, `DONE`, `available: 8`, `verdict: READY`.
- **It deliberately does not sweep the fleet.** "Can this machine work" costs 0.05 s and "who is online right now" costs 12 s, and merging them makes the diagnostic slowest on exactly the busy machines where someone is most likely to run it. `fleet` is named in `next` and in `not_checked` instead, and a test asserts the sweep does not happen.
- **A directory is not a coordination root.** The third check calls `join_target.resolve` and branches on `usable`, the one boolean that module says to branch on — not on the verdict string, which is evidence rather than a second source of truth. This is the 2026-12-09 lesson in check form: a computed default printed next to `confidence: high` is trusted as a discovered fact.
- **A broken instrument is not a missing capability.** A capability probe that raises yields `FAILED / PROBE_ERROR`, not a pass and not "install something you already have"; `available` is reported as a count so zero available rows is visible without inventing a verdict for it.
- **Found while wiring it: `runtime_portability` returns `checks` as a name-to-row mapping, not a list.** The first run raised `AttributeError: 'str' object has no attribute 'get'` because the code assumed a list of rows. Both shapes are legitimate in this codebase, so the reader now accepts either instead of assuming one.
- **Named `self-check` rather than `doctor`** because `aep doctor` already exists and covers the layout directories. Two commands called doctor, one shallow and one in the envelope, is the kind of duplicate naming that later reads as a contradiction. The summary says which one covers what.
- **6 tests** (`SelfCheckTests`) pin the four directions: a host interpreter is `FAILED / HOST_INTERPRETER` with the failing rows named, a raised probe is `PROBE_ERROR` rather than absent, a non-root directory is `FAILED` with the resolver's own verdict, and no workspace is `UNVERIFIED / NO_WORKSPACE` rather than a pass.

## 0.6.97 — The whole fleet at once, and what the charter admits it has not done

Two things landed together: one action that answers "who can I reach right now" in a single read, and a written answer to the four questions that had been answered only in conversation.

- **`aep do fleet`** runs the same three checks `diagnose-delivery` runs, for every seat, and reports `blocking_check` per row. The number that matters is not `0 of 20 reachable` — it is which of the three checks is the one in the way, because `presence` is fixed by refreshing a heartbeat and `channel` is fixed by repairing a profile, and those are different afternoons.
- **The first version took 61 s and the fix was not an optimisation.** It called `diagnose-delivery` per agent, and `presence.snapshot()` costs 2.1–3.3 s because it globs every agent's messages and assignments. Twenty agents meant twenty full scans. One snapshot, then judge rows: **12 s**, same verdicts. Same principle as the capability matrix — **read the expensive thing once, decide on what you read.**
- **`0 of 20` is not "the fleet is dead".** It means no seat simultaneously satisfied fresh-heartbeat, consumable-channel and no-cooldown. Three causes collapsed into one zero, which is exactly why every row carries its own `why_not`. An aggregate is a summary of detail, never a replacement for it.
- **`fleet` does not vote.** There is no "probably reachable". A check that reports `unknown` propagates to a conclusion of `None`, not to a majority decision — the same direction `verdict()` was fixed to point in at 0.6.95.
- **`docs/HUB_POSITIONING_AND_CHARTER_20261211.zh-CN.md`** records the charter regression: `coord-improvement policy` is `enforced`, the self-test returns `PASSED` with 14/14 checks and `actual_test_process: true` — and, as the charter's own text predicted, `scripted_roles: true`, `independent_agent_review: false`, `desktop_delivery_verified: false`, `agent_ack_verified: false`, `deployment_performed: false`. **The self-test did not drift from the charter; it matched it field for field.** Which also means the improvement pipeline has still never been reviewed by a real independent agent.
- **Found while checking that claim in the code: `REVIEWED` only compares names.** `improvement.py` rejects a reviewer whose actor string appears in earlier events — a script passing `--actor fixture-reviewer` satisfies it. `scripted_roles` lives in the acceptance report and never enters the proposal record, so a scripted review and a real one are indistinguishable in `coord-improvement status` apart from free-text `note`. Proposed amendment: a required `--reviewer-kind`, with `scripted` allowed to advance but permanently flagged and never counted toward `independent_agent_review`.
- **Six charter amendments proposed, each with a checkable criterion** and each ordered by whether it can be verified today. The two that cannot are left as proposals rather than half-built: cost/credit routing has no observable token count (ACP replies carry `stopReason` but no usage, and GUI clients expose no quota), so a "credit router" today would produce guesses — the mirror image of the thing rule 13 forbids.
- **Measured, not assumed: Windows Copilot cannot be fused in, because it is not here.** `Get-AppxPackage *Copilot*` → 0, `*Windows.AI*` → 0, `ComputeAccelerator` PnP devices → 0, NPU/Neural-named devices → 0, `MicrosoftWindows.CrossDevice 1.26102.73.0` present, `DisplayVersion = Dev`. Copilot on Windows is an application, not a programmable interface — no CLI, no COM, no local IPC — so the only route in is UI automation, which is the fourth tier of a matrix ordered `protocol > file > uia > ocr`. Recorded with the commands so anyone can overturn it; deliberately **not** added as a matrix row, because "it did not load the way I tried" is not "missing".
- **On becoming a Claw-shaped hub: the answer is no, and the reason is the failure mode.** Claw-family projects (OpenClaw, and Hermes Desktop, which already joined this workspace as a peer agent on 2026-09-29) optimise one user, one assistant, one continuous conversation. AEP's only scarce property is that it does not trust itself — `DEPOSITED` is not `AGENT_ACK`, `tree_stopped` without a container is false, `alive()` lies. Collapse the state model into "a conversation" and those distinctions become "too verbose" and then disappear. Three things are worth copying (channel adapters behind one delivery contract, memory windows that actually reach the prompt, SQLite single-file state); two are not (a single model at the centre, a session as the only state).
- **The four octopus gaps, ranked by verifiability.** A live fleet view (built, but pull-only), one-way wake (`DEFERRED` from `AGENT_BUSY` is never resumed), cost-blind dispatch (cannot be measured yet), and no trigger to change approach. The fourth is the cheapest catfish available: the same `blocking_check` and the same `why_not` three times running should forbid that agent taking that route again — no model, no quota, testable today.
- **6 new tests** (`FleetTests`) pin the three directions that matter: one snapshot for all agents, `blocking_check` naming a single blocker, and an `unknown` check never becoming reachable.

## 0.6.96 — What this host can read state with, and the tool that hangs

The question was "what does this machine already have that could give the project hands". The answer is a matrix, not a list, because the useful distinction is not how many features a tool has — it is **what source of truth it consults**. Every automation failure here has come from reading state at the wrong tier: pixels when a protocol existed, a heartbeat file when the OS process was the fact, a process name when only argv could prove ownership. `host_capabilities` orders capabilities `protocol > file > uia > ocr` and probes each one instead of asserting it.

- **`available` and `exercised` are separate fields.** Found is not the same as works, and collapsing them either writes off a working tool or trusts one that hangs. Five rows are found-but-not-run; three were actually executed; the `note` says which and why.
- **PowerToys 0.102.3101.0 is installed with real CLIs**, not just a UI: `PowerToys.DSC.exe` (`get`/`set`/`test`/`export` over 27 modules, resources `settings` and `profile`), `FancyZones.CLI` (`get-monitors`/`get-active-layout`/`set-layout`), `Awake` (`--pid`, `--time-limit`, `--use-parent-pid`), `FileLocksmithCLI` (`--json`, `--kill`, `--wait`), `AdvancedPaste.CLI` (`transform`), `WorkspacesLauncher`.
- **Measured negative: `FileLocksmithCLI` hangs when spawned unattended.** `--json <path>` did not return within 6 s for a temp file, for `notepad.exe`, or **for a path that does not exist**, while the same call typed into an interactive shell answered `{"processes":[]}` immediately. A capability that only answers while a human watches is not a capability here, so the probe stops at "installed" and no action was wired to it. Recorded so nobody re-investigates it.
- **Also measured: it returns `{"processes":[]}` with exit code 0 for a path that does not exist.** An empty list cannot distinguish "nobody holds it" from "there is no such file" — any future caller must check existence itself or report a missing file as an unlocked one.
- **`window-geometry` is the one capability wired to an action**, because it removes a specific guess: OCR coordinates are compared against band boundaries, and at 144 DPI a physical pixel is not the pixel a window reports (`scale = dpi/96 = 1.5`). The output is text, not JSON, so the parser is the only defence — a missing field fails the row (`UNPARSED_FIELD`), an unknown format fails the action (`UNPARSED_FORMAT`), and **it never substitutes zero**. Measured on this host: 2560x1440, work area 2560x1392, position (0,0), DPI 144, scale 1.5.
- **Probes are cheap on purpose.** `PowerToys.DSC.exe --version` measured 1.3–6.2 s (it is a .NET host; the cost is startup), and `FancyZones get-active-layout` 2–4 s. A diagnostic that takes six seconds to say "installed" is one nobody runs, so both probes stop at the path and the matrix costs **1.54 s** — 1.44 s of which is the UIA probe.
- **A probe that raises is an error, not an absence.** `available: None` plus `method: "error"` plus the row named in `errors`; "not installed" and "I could not tell" have different remedies.
- **Not wired, and why.** `awake` is a real hand but it changes the power state and leaves a long-lived process — with the orphan problem still being closed, adding a new one needs a decision about who renews and who reaps it. `powertoys-dsc` costs 6 s per call. ETW, `schtasks`, the clipboard and `Win32_Process.Create` are recorded as candidates; the last one can create processes outside the caller's job object, which is exactly why this agent cannot start `wsl.exe` — and exactly why using it needs an explicit decision rather than a convenient one.
- **No OCR row.** WinRT's `Windows.Media.Ocr.OcrEngine` would not load from PowerShell 7 here, and "would not load the way I tried" is not "missing", so it stays out of a matrix that only records verified rows.
- **14 tests** in `test_host_capabilities.py`, including two that pin the directions: a probe that raises must not appear in `missing`, and a found-but-unexercised row must not appear in `exercised`.

## 0.6.95 — One verb, one envelope: "did it happen" has one shape now

The evidence was already there and only the surface was missing. Answering "why has nothing reached qoder" meant reading `coord-delivery-status`, `coord-target-cooldown`, `coord-delivery-audit` and a presence file together — four correct answers in four shapes, where "success" is a different word in each and the words are not interchangeable (`DEPOSITED` is not `AGENT_ACK`, `MESSAGE_VISIBLE` is not a read receipt, `AGENT_RESPONDED` is not an acknowledgement). The problem was never the words; it was that a reader had to already know all of that to read any of it.

- **`aep do <action>`** returns one envelope every time: `status` (`DONE`/`UNVERIFIED`/`FAILED`/`REFUSED`), `verified`, `why_not`, `checks`, `not_checked`, `next`, and a one-line `summary`. It adds **no new capability** — every action calls an existing read-only function.
- **`verified` is derived, never declared.** A caller cannot produce `DONE` with `verified: false`, or a `DONE` carrying a `why_not`; the two fields are one fact spelled twice and are computed in one place.
- **`UNVERIFIED` is a first-class outcome.** "It ran and nothing proves it" is the most common real state on a desktop, and an envelope that only offers success/failure forces every caller to lie in one direction. Exit code 3, deliberately not 0: this project's most expensive mistake has been treating "unknown" as "worked".
- **`not_checked` is not decoration.** `diagnose-delivery` reads a heartbeat, a profile and a ledger — not the OS process and not the window — so it says `os_process`, `window`, `per_message_acceptance` out loud instead of implying it looked everywhere.
- **Four actions.** `diagnose-delivery --to X` (three checks, names the blocker), `audit-delivery` (messages vs accepted, with ceased orders excluded — counting a withdrawn order as outstanding would make the verdict permanently false), `census` (did the scan actually run), `acp-handshake --cmd A B` (a handshake is never a delivery). `--list` prints the catalogue, `--brief` prints the sentence.
- **Found while wiring it: `verdict()` rounded `unknown` up to `True`.** Its docstring says "`True` only when every required check passed"; the implementation only checked that each required check was *present*. `missing` names checks that were never supplied, so an `outcome=unknown` required check satisfied it and fell through to `verified=True` — the exact direction this function exists to prevent, in the one function that claims not to do it. A required check that did not pass now yields `None` (an absence is not a refutation), and the reason is the check's own — `NOTHING_SCANNED` tells a reader what happened, `CHECK_UNKNOWN` only says this function gave up.
- **Found while wiring it: `argparse.REMAINDER` swallowed `--to qoder`.** The first real run answered `NO_TARGET` because the remainder positional ate every option after the action name. Replaced with an explicit `--cmd opencode acp`. Same trap as 0.6.92's "REMAINDER keeps the `--`", approached from the other side.
- **Measured on this host, not simulated.** `do diagnose-delivery --to qoder` → `FAILED / PRESENCE_STALE`, with `channel.readiness=DEFERRED` and `missing=[TRANSCRIPT_UNREADABLE, INPUT_NOT_FOUND, INPUT_REGION_MISSING, ACTIVITY_UNKNOWN]`, cooldown clear. `do audit-delivery --to workbuddy3` → 13 messages, 1 accepted, 9 never attempted, 2 ceased. `do acp-handshake --cmd opencode acp` → `DONE`. Exit codes observed: 0 / 1 / 2.
- **No natural-language intent parsing, on purpose.** `aep do "send this to qoder"` is not a thing. Intent resolution needs a model, a model's intent cannot be verified, and once that layer exists "I did not understand" and "I understood and did it wrong" become the same failure. Action names stay explicit.
- **56 tests**: 20 in `test_action_report.py`, 32 in `test_action_catalog.py`, and four new ones in `test_action_verification.py` — including one that asserts the `unknown`-rounding-up fix and one that pins the check's own reason surviving. `do` stays `mutating` in the command manifest because `acp-handshake` spawns a child — labelling it `read-only` is precisely the lie that module's rule #2 warns about.

## 0.6.94 — The tree-killing code never ran, and only Linux could see it

0.6.93 shipped a `close()` that was supposed to signal the whole process group on POSIX. The Linux CI legs failed twice each, with the same two assertions, and both were telling the truth.

- **`_stop_group()` read a field `close()` had already cleared.** `close()` does `process, self._process = self._process, None` and only then calls `self._stop_group()`; `_stop_group()` began `if os.name == "nt" or self._process is None: return`. So on POSIX it returned immediately, every time. The direct child still died — the next loop kills it explicitly — and the grandchild kept running, which is exactly the defect this module was written to fix, reproduced inside the fix. The method now takes the process as an argument. `AssertionError: True is not false : grandchild 2622 survived the turn` was not a flaky test.
- **`tree_stopped_verified` was hardcoded `False` whenever there was no Job.** The comment claimed there was "no way to enumerate the tree", which is wrong on POSIX: a process group *is* enumerable. `_group_survivors()` scans `/proc` for the group id and ignores zombies; `_verify_group_gone()` polls it to a deadline. The field now means what its name says on both platforms, and it still reports `False` when the group cannot be enumerated — a check that cannot be performed is not a check that passed.
- **A zombie is not a survivor.** An unreaped `/proc` entry belongs to a parent that is already gone, so init owns the cleanup. Both the new scanner and the test's liveness probe exclude state `Z`; the first Linux run failed partly because the test counted one.
- **`contained` is now verified instead of inferred.** POSIX used to set it from `os.name != "nt"` alone, which claims a mechanism rather than checking one. It now requires `os.getpgid(pid) == pid`, i.e. that the child really leads the group that will be signalled.
- **The POSIX branch is testable on Windows, so it is tested there.** `SIGKILL` does not exist on Windows, so the escalation tuple is built with `getattr` and the branch can be imported; a `_PosixShim` replaces only this module's `os` reference (patching the real `os.name` breaks `pathlib`, which picks its flavour from that field). Five tests cover the group signal, the containment check, and the three verification outcomes — including one that asserts the *signal* was sent, which is the assertion the old code would have failed on every platform.
- **Full suite: 2722 passed, 1 failed, 8 skipped.** The failure is the known environmental `test_contained_test_cannot_request_breakaway`; the assertion was not relaxed. Linux is verified by CI, not by this machine: this agent's own process chain cannot start `wsl.exe` (empty output and a SIGTERM, even wrapped in `cmd /c`, and `Start-Process` is refused by the security policy) — WSL itself is fine and lists seven distributions from a real console. The distinction matters: "my tools cannot reach WSL" is not "WSL is broken", and only the first is true.

## 0.6.93 — The first delivery that carries its own read-back, and the orphan that found it

0.6.92 shipped `acp_probe`, which could say whether a program speaks ACP but never sent a prompt. This adds the turn itself. It is the first AEP transport where the reply arrives on the same pipe the request left on -- no window, no focus, no OCR, no UIPI.

- **Measured, against a real agent on this host.** `opencode acp` (OpenCode 2.3.0, Gemini backend) answered `PONG2` to a prompt: `stop_reason: end_turn`, `agent_message_chunk: 1`, `usage.used: 14217` -- a real model call, not an idle loop. Then zero residue: no process, no file in the working directory.
- **Only one implementation exists here, and that matters.** Enumerating the subcommand surface settles what 0.6.92 left open: `qoder` is a VS Code derivative (`--diff`/`--merge`/`--goto`), `codex` has `app-server`/`exec-server`/`mcp` but no `acp`, `claude` has `agents`/`attach`/`gateway`/`mcp` but no `acp`. ACP is a channel for *future* agents, not for the four installed ones, and the document says so instead of implying the UIPI wall just fell.
- **`AGENT_RESPONDED` is not `AGENT_ACK`, and the output says so.** Nothing in the prompt asks the agent to confirm it accepted a task, so `agent_acknowledged` is hardcoded `false` with the reason attached. Four states are kept apart on purpose: `NOT_SENT`, `AGENT_SILENT` (a turn that completed and said nothing -- reporting that as a response would turn silence into a receipt), `AGENT_RESPONDED`, and `AGENT_REFUSED`/`TURN_CANCELLED` from `stopReason`.
- **Chunks are joined, not truncated.** The protocol does not promise one chunk per message, so a client that reads the first one reports a partial reply as a complete one. Three chunks in, `PONG!` out.
- **P2 caught P3.** The first version reported `child_stopped: true` and it was true -- the direct child really stopped. `process_census` then found `opencode.exe serve --service` still running, started at the exact second of the probe. Three linked defects, all measured: killing the direct child is not killing the tree; the surviving daemon held the stdout write end, so closing the pipe blocked for **60.3 s** on a turn that had finished in under one; and `tree_stopped: True` without a Job was a claim about processes the client never observed.
- **Fixed by containing the tree, and by ordering the teardown.** Windows gets a `windows_job.Job` with `KILL_ON_JOB_CLOSE`, POSIX gets `start_new_session=True` plus `killpg`; `close()` now kills the tree, joins the reader, and only then closes the pipes. Same fake agent, same grandchild: with containment **0.31 s**, `tree_stopped_verified` true, grandchild dead; without it 2.32 s, unverified, grandchild alive. The field is named `tree_stopped_verified` and is `False` whenever containment was unavailable -- `desktop_providers` already used that vocabulary for the same reason.
- **The grandchild test was checked for sensitivity.** Stubbing `_contain` to return `None` must make it fail, and it does. A test that cannot fail is not a test.
- **A silent `None` nearly hid the whole fix.** `windows_job._name` accepts only `AEP(Validation|External|Probe|Resident)-<32 hex>`; the first attempt used `AEPAcp-<hex>`, got a `ValueError`, and `_contain` returned `None` -- so "contained" quietly became "not contained" and the only symptom was a boolean nobody had asserted yet. That is why `contained` is now in the output. `AEPProbe-` is reused rather than adding a fifth prefix, because that allowlist is deliberately narrow to stop a corrupted receipt pointing the module at an unrelated job object.
- **`coord-acp-prompt` requires `--apply` and is labelled `irreversible`.** The other agent already read it; no local command takes that back. `coord-dispatch-depth`, `coord-target-cooldown` and `coord-proc-census` are now declared `read-only` in the manifest, which is what they actually are.
- **Not done, and recorded.** `session/load` and the full `session/update` vocabulary (plans, subagents, compaction) are counted but not interpreted. `session/request_permission` is still answered `cancelled`, so this channel moves text and not authorisation -- anything needing tools does not go through it yet. One implementation is not a transport decision.

## 0.6.92 — The orphan problem was four problems, and one of them was not real

The premise was "many agents spawning many processes makes this machine slow". It was measured before it was fixed, and it did not hold: 754 processes, **10.55%** CPU, 44% of 127.3 GB. The top three cumulative-CPU processes are all clients themselves (`WorkBuddy-app` 75,132 s, `MSPCManagerCore` 37,800 s, `ArmySocketServer` 24,320 s); every python on the box together accounts for **160.9 s**. What is real is the moment of a burst — dozens of processes created at once, each scanned by the antivirus, disk I/O spiking — and that is a different problem from the corpses left afterwards. Splitting the sentence into four problems produced P0–P3.

- **P0 — `dispatch_depth`: recursion is measured from the ledger, never self-reported.** An environment variable cannot carry this: a GUI chat session is not a subprocess and inherits nothing, and any process can rewrite its own value. Depth is therefore the number of hops from `human` along the order ledger's `sender` chain. An order with no `dispatch_depth` field still counts as **one** hop — reading it as "depth 0, dispatch freely" would reopen the hole. Default limit 2, hard cap 8, `bool` rejected as an integer. Enforced twice: `commander_base.submit_order` refuses before writing, and `dispatch_gate` gained a fifth check so a hand-edited order cannot skip it. Flat fan-out is not a chain — one sender addressing four targets is four hops of depth 1. `aep coord-dispatch-depth --agent X`. 32 tests.
- **P1 — `target_cooldown`: only `FAILED` counts.** `DEFERRED` means "not yet", not "broken"; counting it would cool down a target precisely while it is busy. Two failures start a 120 s cooldown, doubling, capped at 900 s, over a 1800 s window. It deliberately **does not** block a human's explicit dispatch — the scheduler may decline to retry, a person may not be refused by a timer. `commander.tick()` gained a `held` list and reads each target's ledger once per tick. `aep coord-target-cooldown --agent X`. 15 tests.
- **P2 — `process_census`: absence of evidence is not evidence of an orphan.** The module has **no kill verb**; `action` is always `"report"`. `REAP_CANDIDATE` requires *both* an argv stamp and a lease store that was actually consulted and came back negative — if the store does not exist, every stamped process is `ATTRIBUTED_NO_LEASE` instead. Killing somebody else's process is unrecoverable; leaving one orphan behind is not, and that asymmetry decides every judgement in the file.
- **The first `REDUNDANT_SUSPECT` rule was wrong, and the measurement said so.** Counting processes by name produced **171** suspects, nearly all Chrome and Edge children. Chrome runs thirty `chrome.exe` processes by design. Counting only *independent trees* (parent is not the same executable) and excluding embedded runtimes such as `msedgewebview2` took it 171 → 41 → 0.
- **Leases must be renewed by the parent, not the child.** A self-renewing child can never be an orphan, because it always believes it is alive — and "alive but unclaimed" is the definition being looked for. `resident_guardian` renews on every tick, `agentd_guard.ensure()` on every call, at half-life so a 5 s tick writes to disk every ~7 minutes instead.
- **The stamp only goes where AEP owns the whole argv.** `supervisor`, `agentd` and the desktop probe worker are stamped; a user's command is not (`git status --aep-owner=...` is not a git command), and neither is an ACP child (an unknown flag makes `qoder --acp` exit). User commands stay contained by the Windows Job and the census reports them honestly as `UNATTRIBUTED`.
- **A stamp that kills its own process would be worse than none.** `supervisor`, `agentd` and `desktop_mcp_worker` register `--aep-owner` with `help=SUPPRESS`; without that, argparse exits 2 on the unknown flag and the resident host dies on every start.
- **Measured: 784 processes classified in 66–70 ms** (target 100 ms). `attributed: 0` was the correct answer before wiring, and it is what exposed the real question — of five `pythonw.exe` on this host, four are AEP's (`supervisor` 55172, `agentd` 85604, two AEP scripts) and one is `D:\A\envs\py312\pythonw.exe ... Win_ComfyUI\user\boundary_probe.py`, which is not. The census could prove **none** of them. With a stamped process the loop was verified against a real child: live lease → `KEEP`, released → `REAP_CANDIDATE`, expired → `REAP_CANDIDATE`. `aep coord-proc-census`. 60 tests.
- **P3 — `acp_probe`: the first transport that needs no window.** Every dispatch path AEP has goes through UIA typing and OCR read-back, which is why a locked screen, a minimised window or a higher integrity level stops the system (UIPI). ACP is JSON-RPC over the child's stdin/stdout: no window, no focus, no OCR. Whether a given agent implements it is an empirical question, so the probe answers the question and never acts on the answer.
- **Three rules the probe is built around.** It **never** sends `session/prompt` — a handshake that becomes a delivery is exactly the confusion `delivery_preflight` exists to prevent, so the result carries `"delivery": false` and says so in words. It declares `fs.readTextFile`, `fs.writeTextFile` and `terminal` as `false` — a probe that asks for file-system and terminal access is inviting a stranger to drive the machine. And it answers `session/request_permission` with `{"outcome": "cancelled"}` rather than ignoring it, because from the agent's side an ignored request and a hung client look identical.
- **Real target, real evidence.** `opencode acp` advertises an ACP server; the probe reached `READY` in **6.457 s** against **OpenCode 2.3.0**, `protocolVersion` 1, session opened, session id present, child confirmed stopped, no leftover process and no files written to the working directory. `qoder`, `codex` and `claude` do not mention acp in `--help`; they were not blind-tried, because a blind try cannot distinguish "unknown flag" from "does not speak the protocol".
- **Framing was read from the specification, not guessed.** ACP v1 stdio is newline-delimited UTF-8 JSON with no embedded newlines; `initialize` requires `protocolVersion` and `clientCapabilities`; `session/new` requires an absolute `cwd` and an `mcpServers` array and must return a unique `sessionId`. The probe reads on a thread rather than with `select`, because Windows pipes are not selectable. `aep coord-acp-probe -- <command>`. 28 tests, all against real child processes: conforming, version mismatch, JSON-RPC error, silence, a banner on stdout, a session with no id, a mid-flight permission request, initialize-only, missing executable, confirmed stop.
- **Deliberately not done, and recorded as such.** No reaper is wired to `REAP_CANDIDATE` — that needs a person's approval first. The resident `supervisor` (55172) and `agentd` (85604) running right now were started before this change and will only gain a stamp when the guardian restarts them; no resident host was restarted for this release. ACP stops at `initialize` + `session/new`: `session/prompt`, `session/load` and `session/update` are delivery, and delivery needs its own authorisation and its own acceptance method. One vendor implementation is not a transport decision.
- **Full suite: 2699 passed, 1 failed, 7 skipped.** The failure is the known environmental `test_contained_test_cannot_request_breakaway` — this whole session already runs inside a job object, so `IsProcessInJob` returns 1 regardless of what the child requested. The assertion was **not** relaxed to make it green.

## 0.6.91 — The router kept three decisions and replayed every event

`analyze_route_state` had two opposite defects in the same function, and fixing either one alone makes the other worse.

- **Measured, in the code that shipped in 0.6.90.** `summaries = [... for event in checkpoints[-3:]]` (`route_state.py:115`) while `events` was returned whole. So the router saw at most **three** checkpoints — every decision older than the third one back was gone — and at the same time had **no bound at all** on raw events. Raising `-3` to `-100` restores history and removes the last pretence of a budget; capping `events` without touching `-3` deepens the amnesia. They had to be fixed together.
- **The shape is borrowed from Lumine2's SASH, the numbers were read from its source.** `sash/config.py` gives `REASONING_HISTORY_ROUNDS = 15` (a sliding upper window of reasoning episodes), `ACTION_WINDOW_FRAMES = 120` (a sawtooth lower window of frames, including the current one), and `--force-thinking-steps 120` — "forces a thought after 119 consecutive turns without one; a thought or session reset restarts the count". A thought promotes an episode and resets the sawtooth, so the context has a ceiling while the run does not.
- **New: `route_state.memory_windows(events, *, task, episodes=15, frames=120, force_after=120)`.** Pure function — no disk, no clock, does not mutate its input. Upper window = the last `episodes` `CHECKPOINT_WRITTEN` events; lower window = everything after the newest checkpoint, capped at `frames`. `analyze_route_state` now feeds `latest_checkpoints` from `windows["upper"]` and returns a new `memory` key carrying `promoted`, `frames_since_promotion`, `should_promote`, `compressed`, `dropped_from_upper`, `budget` and the tail of `lower`.
- **The ledger is append-only, so "reset" cannot mean delete.** SASH clears its lower window because that window is inference context. AEP's `events.jsonl` backs `coord-reasoning`, receipt reconciliation and the non-destructive `*.superseded.json` convergence, all of which assume a written event is still there. So a checkpoint stops the router **re-presenting** what it already summarised, and `compressed` reports how many events that removed from view. Deleting them would not cost performance; it would cost the audit.
- **`frames` counts events, not milliseconds.** SASH's 120 frames are 24 seconds because its input is a fixed 5 Hz camera. AEP has no fixed tick — one agent writes ten events in three seconds, another writes one in three hours — so 120 is a shape, not a duration. Staleness is still decided by `stale_after_seconds` and lease expiry, and the two must not be read as substitutes.
- **`should_promote` fires one step later than SASH on purpose.** SASH forces the 120th turn after 119 without a thought. Here it is true once `frames_since_promotion >= force_after`, i.e. at 120 accumulated. `lower` is sliced with `tail[-frames:]`, so at 120 nothing has been dropped yet and at 121 the oldest event silently goes — the signal sits on the last step before the first loss, which is where a warning is useful.
- **A count is not a schema, but it was being treated as one.** Each entry in `latest_checkpoints` is unchanged; there are now up to 15 of them instead of exactly 3. Anything that asserted `len(...) == 3` will notice. That is intended: 3 was the defect, and preserving it as a contract would mean not fixing it.
- **New: `tests/test_route_memory.py`, 17 tests** across degenerate inputs, promotion, upper-window sliding, the 119/120 boundary, task scoping, and purity (no mutation, no aliasing, repeat calls agree). `tests/test_route_state.py` gains 5 that pin the wiring and the `memory` key's shape.
- **Research, not runtime: `docs/LUMINE2_EVALUATION.zh-CN.md` and `docs/SASH_MEMORY_FOR_AEP.zh-CN.md`.** The first records an actual attempt to run Lumine2 on the RTX 3090 here. `install.sh` refuses SM86 outright, and bypassing that gate reaches a harder wall: Ampere's ISA has no E4M3, so Triton rejects `fp8e4nv` and **86 `CompilationError`s** appear across the repo's own suite (**43 failed / 221 passed / 21 skipped**). FP8 as a storage dtype works (`fp8_quant_act` is plain PyTorch); FP8 as a Triton compute dtype does not (`fp8_quant_tensor` fails to compile). The vision tower calls the latter unconditionally, so the model loses its only input channel — this is not "slow on Ampere", it is "cannot see". Weights were deliberately **not** downloaded, and the document says why rather than leaving a blank.
- **One environment trap worth recording.** `wsl -d Ubuntu -- bash -c 'cmd; echo $?'` does not carry the exit status here: `false` and `raise SystemExit(7)` both report `0`, while `wsl -d Ubuntu -- false` correctly returns 1. Any script that judges WSL work by exit code will read failure as success. Judge by artifact — a sentinel line or a JSON field — not by `$?`.

## 0.6.90 — `coord-join-audit` reported one root as split with itself

0.6.89 fixed the `psutil` assumption and added `coord-join-audit`. Ubuntu went green; Windows stayed red, and the new command was the reason.

- **Measured on windows-latest, both 3.10 and 3.12.** `'C:\Users\RUNNER~1\AppData\Local\Temp\...\a' != 'C:\Users\runneradmin\AppData\Local\Temp\...\a'`. Same directory, two spellings: `tempfile` returns the 8.3 short name, `Path.resolve()` returns the long one. The audit reported the root exactly as it was handed in, so a caller that spelled it differently got a different string back.
- **That was a real defect, not just a brittle assertion.** `audit` compared roots by the string it was given. Two spellings of one directory — a short name, a trailing separator, a symlink — would each be surveyed separately and the task would be reported as living in "two" roots. A tool whose job is to detect duplicate state must not manufacture duplicates itself.
- **Roots are now resolved and de-duplicated before surveying.** `C:\a`, `C:\a`, and `C:\Users\RUNNER~1\...` for the same folder collapse to one entry, so `verdict` is `SINGLE` and `roots` has one element. A new test passes the same root three times, in two spellings, and asserts exactly that.
- **The test fixtures now resolve too.** Comparing paths as strings without resolving them is what let this through: the assertion looked like a path comparison but was really a spelling comparison.
- **0.6.89's CI claim was half wrong.** Ubuntu passed; Windows did not. The `psutil` diagnosis and the `RESOLVER_UNAVAILABLE` split were correct and are unchanged — this is the second, independent defect that the same run exposed.

## 0.6.89 — CI was red because a test assumed the host had `psutil`

0.6.86 shipped a window-restore helper with two tests that passed locally and failed on every CI leg. The product behaviour was fine; the tests were measuring the host, not the code.

- **Measured, on both ubuntu-latest and windows-latest.** `test_a_profile_that_matches_no_process_is_not_a_restore` expected `NO_PROCESS` and got `PROFILE_UNREADABLE`. `uia3._pids_for` starts with `import psutil`, `psutil` lives in the `windows` extra, and the test job installs only `.[test]` — so the import raised, `restore_target` caught it, and the status became `PROFILE_UNREADABLE`. The local runtime has the desktop extras installed, which is exactly why this never reproduced here.
- **The product side of that was also wrong.** `restore_target` folded "the profile file is broken" and "this host cannot resolve pids" into one status. An operator reading `PROFILE_UNREADABLE` goes and repairs a file that is perfectly valid. They are now two states: `PROFILE_UNREADABLE` (the profile itself failed to load) and `RESOLVER_UNAVAILABLE` (with `error` and a `remedy` naming the missing extra). Two tests pin them apart by patching the resolver, so neither depends on what the host happens to have installed.
- **The profile fixture was Windows-only by accident.** It used `C:\Windows\System32\...` for `exe`, and `_absolute_profile_path` is right to reject that on POSIX — a Windows path is not absolute there. The fixture now builds the path from the temporary directory, so the test means the same thing on both platforms.
- **`test_a_pid_without_windows_is_an_empty_answer_not_an_error` was asserting a Windows-only statement on Linux.** Off Windows, `restore_window` returns `error: NOT_WINDOWS`, which is the honest answer — returning zeros would read as a successful restore. The test is now skipped off Windows, and a mirror test asserts the non-Windows answer instead, so neither branch is silently uncovered.
- **New: `aep coord-join-audit`.** Read-only. Given two or more candidate roots it reports which task ids exist in more than one of them, and for each says which copy is the original — **an existing claim first, then the earliest `at`** — or refuses: two different agents claiming the same task id is `AMBIGUOUS` and is never resolved by the tool. `--strict` exits 1 unless the verdict is `SINGLE`. The convergence it supports is non-destructive: declare the surviving root, rename the losing state to `<task>.superseded.json` (which the survey already ignores), never delete.
- **Why this belongs in this release.** The 0.6.88 fix stopped an agent from *creating* a second root. It did not help anyone who already had one — and cross-root delivery does not exist, so an agent that joined the wrong root cannot be reached by `coord-send` at all. Auditing first, then declaring, is the only order that works.
- **New: `docs/coordination/REPLY_QODER_JOIN_FIX_20261209.zh-CN.md`.** A paste-ready reply for the agent that hit this on 2026-12-09, plus a forwarding template for the agents that already wrote state into the wrong root. It states plainly that this machine cannot deliver it: qoder's session is in another root and has no registered profile, so the message is for a human to carry.
- **Verification.** Full suite in a `psutil`-blocked interpreter (an import hook that raises, reproducing the CI condition) over every module that touches `psutil`: 106 passed, 1 skipped, 25 subtests passed. `coord-join-audit` was exercised on all three branches — `KEEP` by claim, `AMBIGUOUS` by two claimants, `SINGLE` — plus the `NO_LAYOUT` case where two empty folders must not read as "no split found".

## 0.6.88 — The router answered with a path it had invented

A second project adopted this protocol and its agent nearly created a duplicate collaboration area. Not because it was careless, but because the packet told it to.

- **Measured on 2026-12-09.** In `E:\Downloads\蘭小牛IP设计`, `aep route` reported `coord_root: E:\Downloads\蘭小牛IP设计\coordination` with `confidence: high`. That directory did not exist — it was the *computed default* (`<workspace>/coordination`) — while the team's real state lived on another drive, owned by another agent. Nothing in the packet separated "discovered" from "invented", and `confidence` described intent classification, so it read as "this route is trustworthy". The agent survived by refusing to write, claiming, or joining, and by handing the decision back to a human. A correct outcome that depended on the agent being cautious that day is not a correct protocol.
- **The protocol had two answers that both looked authoritative.** `configured_root` refuses a `coord_root` outside the workspace (v0.6.16, anti-copy), so "one shared root, several projects" was not expressible at all. An agent's only options were to create a local root — splitting one task id across two roots, which is precisely how two agents end up doing the same work — or to retype `--coord-root` every time, which gets forgotten.
- **`aep coord-join-where` gives one answer with its provenance attached.** Read-only. It reports `coord_root`, `source` (`explicit`/`env`/`declared_join`/`workspace_config`/`default`), `exists`, `layout`, `task_present`, every candidate with its own facts, a `next` step, and `usable` — the single boolean a caller should branch on. `--strict` exits 1 unless the verdict is `READY`.
- **A directory is not a coordination root; a layout is.** Testing for the folder alone is how a `mkdir` typo becomes a collaboration area that answers with empty results that look like an idle team. `LAYOUT_MARKERS` (`messages/`, `sessions/`, `task_states/`) is the test everywhere, including the refusal paths.
- **`aep coord-join-declare` makes "join that root" an expressible, verified action.** It writes `.aep/join.json` (gitignored: committing it would push one machine's shared root onto every clone). Three refusals, each one a real incident: the target does not exist; the target has no layout; or `--task` was given and that task has **no state there**. The third is the important one — it stops "I want to join" from silently becoming "I want my own copy". `--actor` and `--note` are both required, because anonymous authority is not authority.
- **Declaring changes where commands read, or it is just a note.** `coord_root` precedence is now `--coord-root` → `AEP_COORD_ROOT` → `.aep/join.json` → `.aep/workspace.json` → `<workspace>/coordination`. The new third position is verified at write time and re-verified on every read. If the declared target loses its layout, `coord_root` **raises** instead of falling back: `DECLARED_UNREACHABLE` is a state, and a silent fallback to the local default is the only mechanism that produces this class of accident.
- **`route` no longer looks confident about a root that is not there.** The packet gains `coord_root_source`, `coord_root_exists`, `coord_root_layout`, `coord_task_present` and a `join` block, and appends a blocker when the root is not usable, pointing at `coord-join-where`. It also cross-checks the two code paths that resolve the root and reports a blocker if they ever disagree, rather than picking a winner silently.
- **`workspace_root` recognises a declaration.** A project with `.aep/join.json` and no `.aep/workspace.json` is a workspace too, so running `aep` from a subdirectory no longer looks in the wrong place and invents a local root.
- **`AEP_JOIN.md` now opens with step 0.** The file a new agent reads first starts by telling it to answer "where does this project join?" before anything else, with the explicit warning that `route`'s `confidence` describes intent classification and says nothing about whether `coord_root` exists.
- **New: `docs/MULTI_PROJECT_JOIN.zh-CN.md`.** The incident, the four verdicts and their actions, the three refusals, three worked scenarios (new project / task already lives elsewhere / declared root vanished), and an anti-pattern list. The qoder case is written up as a decision the protocol can now *derive* rather than one a careful agent has to *infer*.
- **Command surface 113 → 115.** `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` quotes the counts, so the counts moved with it; 62 commands still carry no definition-site description.
- **Verification.** `tests/test_join_target.py` (20) covers precedence, layout-vs-empty, task presence, the three refusals, and that a corrupt declaration is not a declaration. `tests/test_join_target_cli.py` (15) drives the real parser and asserts that declaring actually redirects `coord_root`, that an unreachable declaration raises instead of falling back, and that `route` refuses to look confident about a missing root. End-to-end on a scratch project: the 2026-12-09 packet now reports `source: default`, `layout: False` and a blocker; after `coord-join-declare --apply` the same query returns `source: declared_join`, `usable: True`, `task_present: True`; emptying the shared root makes `coord_root` raise `DECLARED_UNREACHABLE` instead of quietly using the local default.

## 0.6.87 — The `-I -S` gate was a check that could never fail

`coord-improvement validate` could not run at all on this repository's own runtime, and the reason was not the tests.

- **Both flags are unobservable here, so the gate was decorative.** `validation_worker.py` and `external_job_worker.py` required `sys.flags.isolated and sys.flags.no_site`. Measured on the bundled embeddable runtime: `python -c "print(sys.flags.isolated)"` prints **1** with no `-I` on the command line (``._pth`` handling sets isolated itself), and `python -I -S -c "print(sys.flags.no_site)"` prints **0** (the same ``._pth`` re-enables ``site`` so pywin32 registers, and ``site`` runs after getpath). A gate whose two operands are constants is worse than no gate: it reads as a check and can never refuse anything.
- **The property those flags stood for was in fact broken.** `python -I -S -c "print(sys.path)"` lists `<repo>/src`, because ``._pth`` appends it. So workspace code was importable inside the "trusted" bootstrap — the exact thing the bootstrap exists to prevent. This is a self-inflicted regression from 0.6.81, where `import site` was added to ``._pth``.
- **Replaced with the property, not the proxy.** The guard now keeps only `sys.path` entries inside the interpreter's own installation, verifies that nothing foreign survived, and refuses outright if `sitecustomize`/`usercustomize` already ran (an ambient hook cannot be undone by editing `sys.path`). It reports what it dropped, so a purge that did nothing is distinguishable from one that worked. This holds whether or not a launcher remembered a flag.
- **Deliberate duplication, with a test.** A guard that must run *before* any workspace module is importable cannot itself live in a workspace module, so the 20 lines exist in both bootstraps; `tests/test_bootstrap_isolation.py` asserts the two copies agree and that neither gates on an unobservable flag.
- **Effect: 20 failures → 1.** `test_improvement_acceptance`, `test_improvement_execution`, `test_validation_handoff` and `test_unattended_queue` all go green, and `coord-improvement validate` — the thing `enforced` mode depends on — now runs.
- **The runtime could not run its own declared test suite.** `pyproject.toml` declares pytest as the runner, but pytest was not in the capability layer, so 51 test modules failed to import under `unittest discover`. Installed the `test` extra into the runtime with the existing installer (`pytest 9.2.0`, `jsonschema 4.26.0`); 2395 files, all four import probes load, receipt refreshed, runtime re-verified. Full suite now reports **2500 passed, 1 failed, 6 skipped, 1121 subtests passed**.
- **Receipt and verifier had drifted apart.** `**/__pycache__/**` never matches a *root-level* `__pycache__/`, because PowerShell's `-like` needs a literal `/` there. The verifier had learned to strip the leading `**/`; the receipt writer had not, so a freshly installed layer failed its own verification with "receipt lists files that are not on disk". Both now call one `Test-AepGeneratedPath`, which is the whole point of having one rule.
- **One failure left, and it is not ours to paper over.** `test_contained_test_cannot_request_breakaway` expects `CREATE_BREAKAWAY_FROM_JOB` to be denied. Measured: `IsProcessInJob` returns **1** for the test process itself, so the whole session already lives inside a job object and the validation job is a *nested* one — breakaway denial cannot be asserted in that configuration. Fixing it by loosening the assertion would weaken a real containment guarantee to make a suite look green, so it stays red and stays documented. It needs either an extension of the `interpreter_profile` contract (which `test_a_plain_interpreter_is_assumed_to_deny_breakaway` currently pins the other way) or a test run outside an ambient job.

## 0.6.86 — The wall after UIPI was a folded window, and "restored" was a guess

UIPI is gone: the resident executor runs elevated and reads qoder at high integrity. The next report was still empty, and the reason was not permission.

- **Measured, not inferred.** At high integrity the probe returned `drivable: true`, `window_size: 237x39`, `input_found: false`, `transcript_chars: 0`, `ocr_skipped_reason: BACKGROUND_CAPTURE_UNVERIFIED`. A 237x39 "main window" is a minimized one, and a minimized window is why a background read returns nothing. After restoring it, the same target reports `input_found: true`, `control_names_considered: 142`, `composer_excluded: "发送任务消息"` — so "no tree" had been a folded window all along, and four earlier readings were chasing a permission wall that was not there.
- **`restore_window` verifies instead of assuming.** `ShowWindow` returns whether the window *was* visible, not whether it *is* now, and a higher-integrity target accepts the request and silently ignores it. The first implementation counted a restore whenever it had called `ShowWindow`; measured from a standard token it reported `restored: 1` while the window never moved. It now re-checks `IsIconic` and only counts a restore when the window is actually restored, reporting `action: refused-by-target` and `still_iconic` otherwise. That measurement is also the proof that **`ShowWindow` is UIPI-gated too**, which is why restoring belongs in the elevated worker rather than in the observing parent.
- **No focus stealing.** `SW_SHOWNOACTIVATE` runs first and escalation to `SW_RESTORE` is conditional, so unattended dispatch does not yank a window in front of whoever is typing. A test pins the call order.
- **`--restore-target` resolves pids the same way the observer does** (`uia3.pids_for_profile`, a new public alias over the existing `_pids_for`), so the helper can never disagree with the observer about which process is the target. A stale profile (embedded version in the exe path) is reported as `NO_PROCESS`, not as "nothing to restore".
- **The worker restores before it reads.** Ordering is the point — restoring after the read would leave the 237x39 report in place forever and keep looking like a permission problem. Pinned by a test that asserts `--restore-target` precedes `coord-uia observe` in the worker.
- **A receipt write failure used to be invisible.** Re-running an already-receipted order threw inside `finally`, so `pwsh` exited **1** with no output and no file: measured at 15:33, it looked exactly like a task that had never started. The refusal is correct (one order, one receipt, never overwritten) but it is now printed as `AEP_ELEVATED_RECEIPT_NOT_WRITTEN=` with exit code 3 (already exists) or 4 (other write failure).
- **The probe popup stopped printing blanks.** The receipt nests its facts at `probe.report.report.<field>`; the reader walked one level and printed six empty lines. It now descends until it finds `drivable`, tolerates a missing `blocked_by`, and adds the window size plus the OCR skip reason.
- **Acceptance, stated honestly.** `AEP-Elevated-Executor` is registered and **Running** (`schtasks`; `Get-ScheduledTask` needs 23s through CIM and was the source of the earlier false "NOT REGISTERED"). Unattended dispatch is proven twice — 15:36:28 and 15:38:15 — with nobody clicking, worker exit 0 and a receipt on disk each time. `drivable=True` at high integrity, and `input_found=true` once the window was restored.
- **The wall that remains is not a defect of ours.** Both unattended orders ended `DEFERRED` with `status: AGENT_BUSY`, `reason: "target reports an active generation/tool run"`, `wait_for_ready: true` — qoder was mid-generation. `commander.tick()` already implements `READY_AFTER_BUSY: pre-input resume` and `AUTO_PREINPUT_RESUME`, but the resident executor's `eligible_orders` accepts only `DEPOSITED`, so **a deferred order is currently never resumed by the resident loop**. Recorded as the next increment, not silently patched: resuming needs an attempt-suffixed receipt path, because the receipt is deliberately write-once and the worker refuses to overwrite it.

## 0.6.85 — Elevation is a resident capability, not a per-dispatch ritual (P0)

The user's judgement, adopted as P0: *"needing elevation to run anything is absurd — otherwise an unattended long-running task is guaranteed to stall."* That is correct, and it is a design defect rather than a missing script.

- **The requirement was never "a UAC click per dispatch".** It was "the executor's integrity level must be at least the target's". That is a constraint on a *process*, not on an *event*. Implementing it per event turned a resident capability into a one-off ceremony, so the queue simply stopped at night when nobody was there to click.
- **`scripts/aep-elevated-executor.py` (new).** A resident loop that consumes the same order ledger and calls the same audited worker (`run-elevated-desktop-order.ps1 -Apply`) — no parallel dispatch path, no second receipt format. It refuses to start unless elevated and exits 2: a non-elevated "executor" would look healthy in the task list and silently fail every dispatch, which is worse than not running.
- **Fail closed, because a standing elevated loop is a standing capability.** Targets come from `elevated_targets.json`; an absent or corrupt file means *nobody*, not everybody. The shipped default lives at `runtime/elevated_targets.json` (tracked) with an optional override at `<coord_root>/elevated_targets.json` (gitignored) — because `coordination/` is not committed, shipping only the override would give every fresh clone an executor that correctly does nothing, forever. It never creates orders, never launches clients (`allow_launch: true` is skipped), skips expired and already-receipted orders, and dispatches at most one per tick so a burst of orders cannot become a burst of windows fighting for the foreground.
- **`scripts/register-elevated-executor-task.ps1` (new).** One `AEP-Elevated-Executor` task: `RunLevel Highest` + `LogonType Interactive` + `AtLogOn` + `pythonw.exe` (no console) + `ExecutionTimeLimit=PT0S` + `RestartCount=3`. **Not a Windows service**: UI Automation only reaches windows in the interactive session, so a session-0 service would be elevated and blind. That combination is the only one that gives both a full token and the user's desktop.
- **One click installs it.** `elevated-maintenance.ps1` is now three steps in a single UAC: probe one order (read-only, types nothing), migrate the host task to the repo's `pythonw.exe`, and install+start the resident executor. After that click, unattended dispatch needs no human.
- **Alternatives recorded, not silently discarded**: de-elevating qoder is worth doing but cannot be the only answer (it depends on how the user starts it), and a UIAccess-signed binary in Program Files would work without elevation but needs a code-signing certificate and an installer.
- **Honest acceptance state**: 17 new tests pin the selection logic, the fail-closed default, and the refusal path. The three remaining items — the task actually registering, an unattended order producing a receipt with nobody clicking, and the qoder probe reporting `drivable=True` at high integrity — need one UAC and are **not** claimed as done.

## 0.6.84 — Measure at the target's integrity level before writing into a conversation

The remaining qoder blocker cannot be measured from a normal token, and pretending otherwise is how the last three rounds were wasted. `coord-a11y check --pid 47040` answers `target_elevation: unknown`, `executor_elevation: standard`, `drivable: false`, `blocked_by: TARGET_NEEDS_ELEVATION` — and every downstream field in `coord-uia observe` (`session_marker_seen: false`, `input_found: false`, `transcript_chars: 0`, `ocr_skipped_reason: BACKGROUND_CAPTURE_UNVERIFIED`) is a *consequence of not being elevated*, not a separate failure. Reading them as failures would have sent me chasing four walls that may not exist.

- **`start-elevated-desktop-order-task.ps1 -ProbeOnly`.** The registrar could already create a `AEP-Elevated-Probe-<order>` task, but nothing could start one: the start script derived `AEP-Elevated-Desktop-<order>` unconditionally. A registered probe that cannot be started is not a capability.
- **`elevated-maintenance.ps1 -ProbeFirst`.** Registers and starts the probe, waits up to 90s for the receipt, and reports the six facts that actually decide the next step — `pid`, `title`, `drivable`, `blocked_by`, `session_marker_seen`, `input_found` — instead of making the operator read JSON. **It types nothing into the target's conversation.** Verified dry-run: `task_name=AEP-Elevated-Probe-...`, `mode=probe-only`, worker arguments end in `-Apply -ProbeOnly`, `system_changed: false`.
- **What today's non-elevated probe did establish**: the window *is* found — `pid=47040`, `title=Qoder` — so `NO_WINDOW` is **not** the next wall, and the profile's launcher-path `exe` is not (yet) rejecting the running `0.6.2` version. It also recorded `window_size 237x39`, which is worth watching: a 237x39 main window looks minimized, and a minimized window is a plausible reason for `BACKGROUND_CAPTURE_UNVERIFIED` even after elevation.
- The desktop launcher now passes `-ProbeFirst`. Remove that flag to send for real once the probe reports `drivable=True`.

## 0.6.83 — Two allow-lists made one decision, and only one of them was updated

The launcher ran correctly this time and proved the remaining blocker in one line of a receipt:

```
"order_preflight": "PASS",
"error": "PYTHON_NOT_APPROVED: K:\...\.tools\portable-python\python-3.13.12-win-amd64\python.exe"
```

- **Root cause: two independent allow-lists.** `register-elevated-desktop-order-task.ps1` resolves the interpreter and writes it into the task arguments; `run-elevated-desktop-order.ps1` re-validates it before running anything elevated. 0.6.81 taught the *registrar* that the portable runtime is approved and should be preferred — so it registered a task the *worker* then refused. The registrar was right and the worker was stale; the fix is to teach the worker the same list, including the rule that the portable runtime only qualifies once `aep-capabilities.json` exists (a runtime without pywinauto must never be preferred over one that can drive a desktop).
- **The duplicated list is now policed.** A shared helper is not an option — the worker has to stay self-contained to run from a scheduled task — so `test_the_registrar_and_the_worker_approve_the_same_runtimes` asserts both files name the same locations and the same `python-[0-9.]+-win-amd64$` pattern. This bug is a category, not an incident: any future runtime added to one list and not the other fails the suite instead of failing at 14:41 on a Tuesday.
- **Verified by extraction, not by claim.** A harness pulls the real `Resolve-AepPython` text out of the real script (so there is no copy to drift) and calls it: the portable runtime is `ACCEPTED`, the no-argument default resolves to it, and `System32\cmd.exe` is still `REJECTED` with `PYTHON_NOT_APPROVED`. The containment fence survived the widening.
- **Also confirmed from the same run**: the launcher's own feedback loop now works end to end — `.local\elevated-result.txt` was written, the log shows `HOST already on the repository runtime` and `HOST healthy after restart`, and the guardian restarted at 14:42:19 on the portable `pythonw.exe`. The order/task/host steps all completed; only the elevated dispatch was refused, for the reason above.

## 0.6.82 — A hidden launcher that says nothing is indistinguishable from one that did nothing

The desktop launcher was reported as "double clicked, nothing happened". It had actually run — twice — and both times successfully migrated the host task. The failure was entirely in the feedback loop and in one stale input.

- **The order id hardcoded in the launcher had expired.** It was created 12:51 with a 90-minute window, so at 14:27 `start-elevated-desktop-order-task.ps1` correctly refused with `ORDER_EXPIRED` — six minutes too late and completely invisible. `-FreshOrder` now submits the order at run time through the portable runtime, so a launcher can no longer go stale. The instruction text lives in `scripts/elevated-order-text.zh-CN.txt` (UTF-8) instead of inside the script, because the script must stay ASCII and passing Chinese through argv invites code-page damage; `submit_order` appends the `[AEP-ACK:...]` marker itself.
- **Silence is now reported.** A hidden elevated process that finishes quietly looks identical to a launcher that never started. Every outcome goes to `.local\elevated-result.txt`, to the log, and to a `WScript.Shell.Popup` — deliberately not `Add-Type` + WinForms, because loading .NET at runtime is the kind of thing that gets blocked, and a feedback channel that can be blocked is not a feedback channel.
- **A double click no longer starts two runs.** A `Global\AEP-ElevatedMaintenance` mutex makes the second instance say so and exit 3 instead of rewriting the host action while the first is still restarting it. The 14:27 log shows two interleaved runs precisely because nothing prevented that.
- **Verified outcome of the earlier run, for the record**: `AEP-DesktopHost` now executes `.tools\portable-python\python-3.13.12-win-amd64\pythonw.exe` with its arguments byte-identical, the guardian log records `interpreter=...\portable-python\...\pythonw.exe prefix=...\portable-python\...`, and `/health` answers on 8791. The black window is gone and the resident chain no longer runs the machine-wide interpreter.
- The superseded scratch script `.local\elevated-dispatch.ps1` is deleted; `scripts\elevated-maintenance.ps1` is the single tracked entry point.

## 0.6.81 — The repository carries its own interpreter now

The user's requirement was one sentence with three consequences: embed the runtime instead of launching the machine's interpreter, because otherwise (a) a clone on a new machine cannot reproduce anything, (b) an empty black console window appears, and (c) `pip install` lands in the system interpreter instead of a project environment. All three are now measured, fixed, and gated in CI.

- **`aep coord-runtime` (new, read-only).** Turns "is this self-sufficient" into a machine-decidable verdict instead of something an operator has to remember. Two modes, because they answer different questions: `--process` inspects the interpreter running the command, the default inspects the runtime the repository *ships* (which is what CI must assert, since CI legitimately runs on a host interpreter). Verdicts are ordered `SELF_SUFFICIENT` / `PROJECT_RUNTIME_UNVERIFIED` / `HOST_BASE_INTERPRETER` / `HOST_INTERPRETER`, and `--strict` exits 1 so it can be a red light. The console launcher is reported as its own check: an empty black window is an experience defect, not a reproducibility one, and conflating them would let one hide the other.
- **The portable runtime is now actually capable, not just present.** `scripts/install-portable-capabilities.ps1` resolves the extras from `pyproject.toml` (so the pins keep one source of truth), borrows pip from an existing venv for the duration of the run (`sys.path` insertion only — nothing is copied and nothing is installed into a host interpreter), and installs with `--target` into the runtime's own `Lib\site-packages`. Result, measured: pywinauto 0.6.9, psutil 7.2.2, watchdog 6.0.0, mcp 1.30.0 all import under `-I`, 1870 files, zero system-Python contact.
- **Two receipts, two strictness levels.** The core receipt still pins every file in the runtime root against `archive_sha256` from the published python.org embed archive. The capability layer gets its own file-by-file receipt. Unrecorded content is rejected in both — `extra.dll` in the runtime root still fails the doctor, as the existing test asserts.
- **Generated caches are excluded by declaration, not by silence.** comtypes writes its COM wrappers into `comtypes/gen/` at import time and CPython writes `__pycache__`, so a byte-exact layer would become "corrupt" the moment it was used — the first version of this change failed exactly that way. `**/__pycache__/**` and `comtypes/gen/**` are now declared in the receipt and skipped; every other byte must still match.
- **`import site` had to go into `python313._pth`.** An embeddable distribution does not import `site`, so `.pth` files inside `Lib\site-packages` are inert — and pywin32 registers `win32`/`Pythonwin` and adds `pywin32_system32` to the DLL search path from exactly such a file. Without it, `import pywinauto` fails with `ModuleNotFoundError: No module named 'win32api'` (observed). Every entry point passes `-I`, so user site-packages cannot leak in.
- **The black window is fixed at its source, and the fix is not an argument rewrite.** `register-supervisor-task.ps1` now resolves the portable runtime first and swaps a repository-owned `python.exe` for its sibling `pythonw.exe`; a base install outside the repository is left alone, because rewriting it would silently change which runtime the task trusts. `scripts/elevated-maintenance.ps1` (new, tracked — it replaces a scratch copy in `.local/`) migrates the existing `AEP-DesktopHost` action by **preserving the recorded arguments verbatim**: changing them would silently change the coordination root or the interval, and this maintenance is about which interpreter runs, not about what it is told to do.
- **Correction: the embeddable distribution does ship `pythonw.exe`.** An earlier note in this repository claimed it did not. It does — `104280` bytes, right beside `python.exe`. The claim is retracted in `docs/RUNTIME_SELF_SUFFICIENCY.zh-CN.md`, because a wrong "impossible" is worse than an unknown: it stops people from looking.
- **`aep-desktop-guardian-runner.py` no longer hardcodes one site-packages.** It adds repository package layers in priority order (portable first), and its log line now records `interpreter=` and `prefix=`, so the next silent exit at least names who exited.
- **Two things still need one human UAC, and they are not code problems**: `AEP-DesktopHost` still points at `D:\A\python.exe` because changing a scheduled task action is denied to a normal token, and qoder still needs an executor at least as privileged as its target under UIPI. The entry point exists and is ASCII-only: desktop `AEP-提权投递qoder.vbs` → `scripts/elevated-maintenance.ps1`, which refuses with exit 2 when not elevated (verified).
- Full detail in `docs/RUNTIME_SELF_SUFFICIENCY.zh-CN.md`.

## 0.6.80 — Name the walls instead of guessing at them

Three follow-ups from the fan-out acceptance, all evidence-only. No behaviour changed; what changed is that three "we don't know" answers became three specific, checkable statements.

- **The 2026-12-06 19:37 exit is now provably unrecoverable, not merely unrecorded.** All four channels are excluded with measurements: the TaskScheduler operational log is disabled and never recorded; `WER\ReportArchive` holds nothing for python between 18:00 and 21:00; the old `_default_spawn` called bare `Popen(command)` with no stream redirection, so under Task Scheduler (no console) the traceback had no destination at all; and no `.child.log.1` exists because nothing rotated. The only neighbour in time is `iaStorVD` event 129 (RaidPort0 reset) at 19:35:34 — correlation, explicitly not a cause. This is why 0.6.79 added the redirect, the append-only exit ledger and rotation: to make the *next* exit leave evidence rather than to explain this one.
- **Document that qoder's block is a chain-wide integrity level, and that the narrow elevated entry already exists.** The whole resident chain is `Limited`; qoder is the only client whose token cannot be read, which under `a11y` semantics means it outranks the caller. `run-elevated-desktop-order.ps1` already dispatches exactly one `DEPOSITED` order from a highest-integrity token, with a canonical receipt path and `allow_launch: false` enforced twice. Two measured constraints are recorded so nobody rediscovers them: `schtasks /Create /RL HIGHEST` from a normal token returns *Access is denied*, and `Start-Process -Verb RunAs` is refused by the execution sandbox — so **registration requires a human UAC click** and cannot be automated by the agent.
- **`github.exe` is a CLI for a running app, not the app.** `session new|list|status|send` and `chat new` operate on a running GitHub Copilot app; with no app running every command answers `GitHub Copilot isn't running`. Four launch routes were tried and all failed (Popen, `os.startfile`/ShellExecute, bare invocation, `open <dir>`), so the 2026-11-22 Tauri window evidence in the UI profile is stale. When the app *is* running, `session send` is a strictly better channel than UIA typing — structured, no window location, no UIPI input — and should become a `copilot-cli` transport rather than another round of UI-profile repair.
- Full detail in `docs/coordination/FANOUT_ACCEPTANCE_20261207.zh-CN.md` §8.

## 0.6.79 — A fan-out that can actually close, and two bugs the real run exposed

- **Capability authorisation without a schema change.** `preconditions` entries may now carry a `capability:<name>` prefix. `dispatch_contract.capability_requirements()` collects them and `authorize(envelope, declared=...)` answers `CAPABILITY_COVERED` or `MISSING_REQUIRED_CAPABILITY`. The verdict is taken at **send time** in `commander._capability_refusal()`, not in `validate(strict=True)`: a client's capability bundle lives in `clients/agent_mcp/<agent>.json` and may be updated while an order is queued, so judging it at queue time would refuse an order that is about to become legal. A requirement that no client could ever declare is reported separately as `undeclarable=[...]` against `agent_mcp_registry.CAPABILITIES`, so "this agent lacks it" is never confused with "nobody has it".
- **The desktop host now leaves evidence when it dies.** `resident_guardian` redirects the child's stdout/stderr to `runtime/aep-desktop-host.log` (5 MB, rotated) and appends every child exit to `runtime/aep-desktop-host.exits.jsonl`. `scripts/aep-desktop-guardian-runner.py` redirects its own streams and prints a traceback before exiting non-zero. `supervisor.emit()` no longer lets a failed heartbeat write kill the loop: it prints `HEARTBEAT_WRITE_FAILED` and keeps ticking. The 19:37 exit on 2026-12-06 was **not** root-caused — TaskScheduler's operational log was disabled and no crash dump existed — so this release adds the evidence channel rather than inventing a cause.
- **Fix: a newer order for another recipient no longer supersedes this one.** `dispatch_gate`'s `not_superseded` check filtered on `task` and excluded the same `event_id`, but never compared `target`. Two fan-outs of the same task therefore retired each other's recipients: on `EVT-9C53D24FA6` a later **qoder** order terminated the pending **chatgpt** order and the receipt named a recipient that had received nothing. `target` is now part of the test — only a newer order to the same recipient can replace an instruction.
- **Fix: a verified ACK is counted even when the transcript bus is silent.** `agentd._ack_view()` read only the transcript bus, so a target that closed the loop through a challenge-response profile receipt was scored `acked: false` — `EVT-337C1E2C10` reached `AGENT_ACK` on `workbuddy3` and the fan-out still answered `acked: 0`. The order's own persisted `AGENT_ACK` state and `ack.evidence` now count, and a new `source` field says which proof was used (`transcript` / `order_state` / `order_evidence`). A bus read failure no longer erases an acknowledgement the order already proves. Understating a verified close is not the safe direction: it hides the only evidence that delivery worked.
- Add regression tests for both: cross-target and same-fan-out sibling orders are not superseded (`tests/test_dispatch_gate.py`), and an order-evidenced ACK is counted and reported with its source (`tests/test_agentd.py`).
- **Production acceptance on the real `coordination` root**, one event to four targets, six rounds of "send → read the receipt → fix one blocker". Final: `workbuddy3` and `chatgpt` reached `AGENT_ACK` (`AGENT_REPLY_VERIFIED`, `task_delivered`, `agent_accepted`), `qoder` stayed at `EXECUTOR_TOO_LOW` (it runs elevated, the executor is standard — UIPI is one-way), `github_copilot` at `NO_WINDOW` (the client is closed, and auto-launching it would open a *new* session, i.e. a fake delivery). Aggregate: `PARTIAL_ACKED / AGENT_ACK / NOT_CHECKED`. Full evidence, including the four profile defects behind the earlier `WINDOW_NOT_UNIQUE` and `NO_WINDOW` results, is in `docs/coordination/FANOUT_ACCEPTANCE_20261207.zh-CN.md`.
- Note on what was *not* changed to make this pass: no assertion was relaxed, no timeout raised, and no target was marked delivered on a `DEPOSITED`/`MESSAGE_VISIBLE`/`INPUT_SUBMITTED` state. `result_claim` is still `NOT_CHECKED` for every fan-out.

## 0.6.78 — Fan one event out to several targets, then report each honestly

- `POST /dispatch` now accepts `targets: [...]` or `select: {"ready_only": true, "limit": n}` and queues **one order per target on one shared `event_id`**. `submit_order` already appends `[AEP-ACK:<event>]`, so every target is asked to acknowledge the same event and each order's own transcript decides whether it did — no per-target placeholder, no invented token, no cross-target bleed.
- Add `GET /fanout/<event_id>`: it recomputes live order state and ACK evidence on every read and never advances either. `overall` is one of `NONE_QUEUED` / `PARTIAL_QUEUED` / `ALL_QUEUED` / `PARTIAL_ACKED` / `ALL_ACKED`; `claim` is only `ORDER_STATE_ONLY` or `AGENT_ACK`, and `result_claim` is always `NOT_CHECKED` — task-result read-back stays a separate piece of evidence.
- Degradation is per target: one target that fails to queue is recorded as `NOT_QUEUED` with its error while the rest still queue. `limit` never silently drops a target — the tail goes to `not_selected` with `reason: "LIMIT"`. `skip_deferred` is an opt-in tightening; by default a `DEFERRED` target is still queued, exactly like single dispatch, because the tick is the real gate.
- `select.ready_only` fails closed: nobody ready means `400 no target resolved`, never "send to everyone".
- The ledger is `coordination/agentd/fanouts/<event_id>.json` and holds only the `fanout -> order_id` mapping; order state stays in `commander/inbox`.
- Fix a startup race found while verifying: `token.txt` was written with a plain `write_text`, so a caller reading it mid-write got a partial token and then a 401 that looked like a wrong credential. It is now written to a temp file and `os.replace`d.
- Add 8 fan-out tests (shared event, idempotent replay, deferred skip, target/select conflict, invalid name, limit reporting, ready-only fail-closed, live read-back, 404).
- Verified against a real `--apply` process on a scratch root, three consecutive runs: `QUEUED / ALL_QUEUED / {targets:2, queued:2}`, replay `ALREADY_QUEUED`, read-back `ALL_QUEUED / ORDER_STATE_ONLY / NOT_CHECKED`, two orders on disk plus the ledger.
- Document the endpoints and the evidence ladder in `docs/AGENTD_SERVICE.zh-CN.md` §2/§4/§6.2. Note for the remaining gap: `federation/capability_bridge.eligibility(role_id, declared)` judges a **handoff role**, not "can this agent do this job", so it must not be used as a target filter.

## 0.6.77 — Stop recommending a dispatch that can never wake the target

- 0.6.76's own remedy was wrong for `workbuddyai`. Re-reading the handoff
  (`20261206T091649549659Z-626373b8`) with the new fields printed `desktop=NOT_ATTEMPTED` and told the sender to
  "use `coord-send --dispatch` or `coord-wake`" — but `coordination/ui_profiles/` holds only
  `chatgpt, codebuddy_cn, github_copilot, qoder, qoder_cn, workbuddy3, workbuddy_ai`, and `wake_adapters/` only
  `…, workbuddy, workbuddy_ai`. There is no `workbuddyai` entry in either, by design: the identity is a mailbox
  alias with no desktop window (`docs/AGENT_IDENTITY.zh-CN.md`). Following that advice would have produced a second
  `MAILBOX_ONLY` and another "awaiting reply" that never lands. `coord-delivery-readiness --agent workbuddyai`
  already agrees: `readiness: DEFERRED`, `reason: PROFILE_MISSING`, "nothing located the input, so nothing is typed".
- `team_dispatch.has_wake_route(root, agent)` is now the one rule — an adapter **or** a profile — extracted from
  three copies inside `team_dispatch` (the target check, the relay-candidate scan, and the reply-wake check). No new
  decision rule was added; the dispatch path already behaved this way, it just could not be asked.
- `coord-delivery-status` adds `wake_route: available|none`. When `desktop=NOT_ATTEMPTED` and `wake_route=none`, the
  `note` withdraws the dispatch advice and states what is true instead: the target has no adapter or profile, so
  `--dispatch` would also stop at `MAILBOX_ONLY`; route through the legion room or the user. When a route does exist,
  the 0.6.76 advice is kept unchanged. `state`, `desktop`, `next_required` and `target_presence` keep their values.
- The preflight was deliberately **not** reused as this criterion: `delivery_preflight.collect()` reads only
  `ui_profiles/`, so adapter-only targets such as `workbuddy` would be mislabelled unreachable while dispatch queues a
  wake for them. The truth-matrix section records that boundary so the two are not confused.
- Tests, written first and observed failing for exactly these reasons (`AttributeError: module
  'agent_evolution_protocol.coordination.team_dispatch' has no attribute 'has_wake_route'`, then `KeyError:
  'wake_route'` twice): `test_wake_route_is_one_rule_covering_adapters_and_profiles`,
  `test_delivery_status_says_when_a_dispatch_could_never_wake_the_target`,
  `test_delivery_status_recommends_dispatch_only_when_a_route_exists`. The existing relay tests
  (`RELAY_QUEUED_UNVERIFIED` via `workbuddy`) still pass against the extracted rule. Full suite:
  `python -m pytest -q` → **2424 passed, 6 skipped in 114.65s**;
  `python -m unittest discover -s tests -t tests` → **Ran 1576 … OK (skipped=3)** in 88.6s. Counts moved +3 and +2 over
  0.6.76: the `test_team_dispatch.py` case is a bare pytest-style function that unittest discovery does not collect.
- Re-checked against the live editable install on the real message: `wake_route: none` with the new note, on top of
  `desktop=NOT_ATTEMPTED`, `next_required=CLIENT_BOUND`, `target_presence=stale`. `coord-skill-manifest check` stays
  `in_sync: true` (docstring and parser surface untouched).
- Docs: `docs/DELIVERY_TRUTH_MATRIX.zh-CN.md` gains the `wake_route` rows and the "structural, not a broken promise"
  rule; `docs/AGENT_JOIN_TROUBLESHOOTING.zh-CN.md` §3.5 names the field; the judgment tables in
  `skills/aep-start-dispatch/SKILL.md` and `skills/aep-desktop-wake/SKILL.md` now gate the dispatch advice on
  `wake_route` so a weak agent cannot be sent down the dead path.

## 0.6.76 — Say whether a deposit ever woke anybody

- Measured on 2026-12-06: the ep03 audio handoff (`20261206T091649549659Z-626373b8`, deposited 09:16:49Z) still read `DEPOSITED_UNCONFIRMED` seven hours later, and that single word is also what a delivered-but-unanswered message prints. The mailbox file exists, `coordination/commander/state/` holds no order for the id, and `wake_queue/` is empty — nobody was ever woken, so waiting cannot produce a reply. The sender had no way to tell this apart from "sent, awaiting answer", and reported the wrong thing to the team.
- `coord-delivery-status` now joins the row `delivery_audit.audit()` already computes for that message and adds `desktop` (`NOT_ATTEMPTED` when no order was recorded) and `next_required`, plus `target_presence`, and the `note` names the actual gap ("the recipient was never woken … use `coord-send --dispatch` or `coord-wake`"). The evidence ladder is reused rather than restated so the per-message command and `coord-delivery-audit` cannot drift into two standards; `state` keeps its existing values.
- New public `presence.state(root, agent, *, at=None)` returns the effective presence of one agent, with **absence of a record as `unknown`, not `stale`** — the four documented states, so a teammate that never signals is not silently folded into "expired". Call sites that read `presence/agents/<agent>.json` themselves (`team_dispatch._presence`, ad-hoc scripts) now have one shared accessor.
- Tests, written first and observed failing for exactly these reasons (`AttributeError: module …presence has no attribute 'state'`, `KeyError: 'desktop'`, `KeyError: 'target_presence'`): `test_state_names_the_four_states_and_keeps_absence_unknown`, `test_delivery_status_exposes_that_no_dispatch_was_attempted`, `test_delivery_status_reports_target_presence_without_inventing_one`. Full suite: `python -m pytest -q` → **2421 passed, 6 skipped in 126.05s**; `python -m unittest discover -s tests -t tests` → **Ran 1574 … OK (skipped=3)** in 90.9s. The two counts differ because `tests/test_presence.py` uses bare pytest-style functions that unittest discovery does not collect — CI runs both commands.
- Re-checked against the live editable install on the real message: `desktop=NOT_ATTEMPTED`, `next_required=CLIENT_BOUND`, `target_presence=stale`, note naming the missing dispatch. `coord-skill-manifest check` stays `in_sync: true` (no parser surface changed).
- Docs: `docs/DELIVERY_TRUTH_MATRIX.zh-CN.md` gains a section on the two kinds of "待回复"; `docs/AGENT_JOIN_TROUBLESHOOTING.zh-CN.md` §3.5 names the fields; the judgment tables in `skills/aep-start-dispatch/SKILL.md` and `skills/aep-desktop-wake/SKILL.md` gained rows so a weak agent reading `NOT_ATTEMPTED` is told to fix its own send instead of waiting.

## 0.6.75 — Refuse a coordination root that is actually the repository root

- Measured on 2026-12-06: with `--coord-root <repo>` (instead of `<repo>/coordination`), `coord-status` printed a complete, plausible payload — 22 sessions from the built-in `AGENTS` registry, `unread` all zero, `wake_queue: 0`, `tasks: []` — while `coordination/messages/qoder/` actually held 34 files and 29 of them were unacknowledged. `coord-chat-read --latest` returned `events: []` even though `coordination/private_conversations/events/` held 218. An agent that trusts this output concludes "nobody answered" and stops; that is the failure mode this version removes.
- `coord_root()` now checks the resolved directory for `messages/` or `sessions/`, and raises when a nested `coordination/` has them, naming the path to use. Only the unambiguous case errors: a fresh or genuinely empty root still resolves, so a first-run workspace is unaffected.
- `--coord-root` is optional: `aep coord-status` already resolves `<workspace>/coordination` through `configured_root()`, which is the form the docs and `legion_announce.py:109` default to. The trap exists because templates substitute a repository path into the `COORD_ROOT` placeholder.
- Extended `READ_GUIDANCE`, which every announce receipt carries, with the same warning; `docs/LEGION_ANNOUNCE.zh-CN.md` gains 坑 4 and `docs/AGENT_JOIN_TROUBLESHOOTING.zh-CN.md` §3 gains the entry.
- Tests: `test_repository_root_is_rejected_when_coordination_lives_inside_it` covers `coord-status`, `coord-chat-read --latest`, and `coord-delivery-status` (written first, observed failing with `ProtocolError not raised`); `test_fresh_coordination_root_still_resolves` pins the non-error case. Full suite `Ran 1572 … OK (skipped=3)` (100s). Live re-check against the editable install: wrong root → error naming `…\coordination`; `--coord-root coordination` → events; no argument → `coord_root = …\coordination`.

## 0.6.74 — Keep the logon-only host alive after a session switch

- The resident chain died again on 2026-12-06 between 15:32 and 17:18 (local): `AEP-DesktopHost` `Last Result = -1073741510` (`0xC000013A`), `Next Run Time = N/A`, and both the guardian and the supervisor were gone. The logon-only trigger cannot recover from a session switch, so the host was silently down for ~1h45m.
- Add `scripts/register-keepalive-task.ps1` and the `AEP-DesktopHost-Keepalive` task: every 5 minutes it runs `cmd /c schtasks /Run /TN AEP-DesktopHost >nul 2>&1 & exit /b 0`.
- Self-healing lives in a second task, not in a second trigger, because the host task was registered elevated: `Register-ScheduledTask -Force` returns `拒绝访问` (`CimException`) and `schtasks /Create /F /XML` is refused too, while creating a new task is allowed.
- The keepalive never owns the host: it only asks the scheduler to start the logon task, so "which task runs the host" keeps one answer. `MultipleInstances=IgnoreNew` means a healthy host is never duplicated, and `exit /b 0` keeps "already running" out of the failure column.
- Verified by killing the guardian on purpose: `taskkill /PID 46208 /F` removed the guardian plus supervisor `64000` and agentd `60556` (`KILL_ON_JOB_CLOSE`), and the keepalive restored the chain in ~12s — new guardian `19044`, supervisor `63044` (tick 1), agentd `58008` on 8791 read-only, back to `agentd ALIVE`.
- Document the incident, the denial reason, and the measured recovery in `docs/RUNTIME_INCIDENT_20261206.zh-CN.md` §4.3/§5, and add the task to the deployment order in `docs/WINDOWS_RESIDENT_CONTROL_PLANE.zh-CN.md`.
- Add a contract test for the keepalive script; the host keeps its own single-responsibility registration script.

## 0.6.73 — Supervise the resident agentd instead of hoping it stays up

- Add `coordination/agentd_guard.py`: the supervisor now keeps `agentd` alive on every tick. The chain is `resident_guardian` → `WINDOWS_JOB(KILL_ON_JOB_CLOSE)` → `supervisor` → `agentd`; because the service is a supervisor child it inherits the same job, so one job kill still stops the whole tree and the guardian keeps managing exactly one child.
- A heartbeat alone is not proof of life. A killed process leaves a recent `agentd/heartbeat.json` behind, so `ALIVE` now requires a fresh beat **and** an answering port (`serving`). A recent beat with a closed port is treated as a corpse and restarted.
- Add `STARTING`: within `GRACE_SECONDS` (20s) of our own last spawn the guard waits one more tick instead of racing two instances for port 8791. `EXTERNAL_ALIVE` keeps the old behaviour of never fighting a foreign listener; `BUDGET_EXHAUSTED` (5 restarts / 600s) stops a crash loop; `SPAWN_FAILED` is recorded and never raises into the tick.
- The watchdog always launches `agentd` **read-only**. `--apply` stays a manual decision: a watchdog must not silently widen write authority.
- Run the guard *before* the tick body, so a slow or failing dispatch cannot starve it, and put `"agentd": "<state>"` in both `TICK_COMPLETED` and `TICK_FAILED` heartbeats.
- `supervisor.watch()` defaults `ensure_agentd=False` (a library call should not spawn resident processes); the `--guardian-managed` entry point enables it and `--no-agentd-guard` turns it off.
- Add 9 guard tests (one per branch) and 4 supervisor tests; update `docs/AGENTD_SERVICE.zh-CN.md` §6 with the supervision table and the two remaining gaps.
- Verified on this machine, not only in unit tests: cold start `STARTED` → `ALIVE`, killed service with a fresh heartbeat `STARTING` (grace) then `STARTED` (grace elapsed) → `ALIVE`, foreign listener `EXTERNAL_ALIVE`, `DISABLED` when the caller opts out.

## 0.6.72 — Resident agentd service and development launcher

- Add `coordination/agentd.py` and `aep coord-agentd`: a loopback-only resident service exposing the existing capabilities over HTTP — `GET /health`, `/agents`, `/readiness`, `/orders/<id>` and `POST /dispatch`, `/tick`. It adds no database, order format, or state machine; it calls `session_readiness`, `delivery_preflight`, `commander_base.submit_order` and `commander.tick`.
- Safety is enforced in code: non-loopback binds are refused; writes require both `--apply` and the shared token (`X-AEP-Token`, default `coordination/agentd/token.txt`); `/dispatch` only queues a `DEPOSITED` order and never types into a client; the same `event_id` returns `ALREADY_QUEUED`; every request is appended to `agentd/requests.jsonl`; a failing request returns JSON and keeps serving.
- Add `aep-dev.ps1`: the development-runtime launcher. It uses `.tools/agent-runtime` only, verifies `pytest` imports, and never falls back to system Python. `--doctor` reports the runtime and pytest versions.
- Add `docs/AGENTD_SERVICE.zh-CN.md` with the endpoint table, security model, Power Automate mapping, and the three remaining gaps (guardian supervision, multi-target orchestration, service-name authorization).
- Add 7 agentd tests; regenerate the command manifest (112 commands).

## 0.6.71 — AEP to agentmesh protocol mapping

- Add `docs/AGENTMESH_PROTOCOL_MAPPING_20261206.zh-CN.md`: a read-only mapping of agentmesh concepts onto AEP's existing schemas and code.
- Decision: `service` does NOT enter `dispatch-envelope-v1`. `target` + `task` + `capability_bridge.eligibility(role, declared)` already cover selection and capability checks; a new field would duplicate the federation truth source and break a published v1.
- Adopt the "default unreachable" idea without a schema change: use the existing `preconditions` array with a `capability:<name>` prefix, interpreted by `dispatch_contract.validate(strict=True)` against the target's capability bundle. Older orders without the prefix keep current behaviour.
- Do not adopt signed offline-verifiable credentials or ACP yet: both require identity infrastructure or a client that cannot use the existing CLI-native route. Recorded as known gaps, not landed.
- No agentmesh runtime was introduced; no schema or code changed.

## 0.6.70 — Third-party facility evaluation

- Add `docs/THIRD_PARTY_EVALUATION_20261206.zh-CN.md`: a factual evaluation of three candidate repositories against AEP's "adopt protocols, not runtimes" rule.
- `alesha-pro/llm.asm` (6,188 stars, MIT, NASM): bare-metal UEFI Ring-0 inference on RTX 3090. Not adopted — hardware-specific, no coordination protocol to extract, no AEP dispatch path becomes more reliable.
- `GoogleChrome/modern-web-guidance` (29,272 stars, Apache-2.0, Node 22): 277 modern-web skills for coding agents. Optional, development-time only; not a runtime dependency.
- `google/agentmesh` (1,888 stars, Apache-2.0, Go, pre-1.0): private agent network with service-name authorization, default-unreachable policy, and short-lived offline-verifiable credentials. Protocol concepts worth mapping; the control-plane/router/node runtime is not adopted.
- No repository was cloned, installed, or executed. Recommendations are marked as evaluation, not adoption.

## 0.6.69 — Restore the read_events reference in join troubleshooting

- `0.6.68` shipped a documentation regression introduced by the concurrent `d2a8ab7` commit: `docs/AGENT_JOIN_TROUBLESHOOTING.zh-CN.md` replaced the `read_events(...)` example with `--latest`, but `tests/test_join_troubleshooting.py` still requires the underlying API name. Restore the reference as `read_events(..., latest=True)` so the doc keeps both the recommended flag and the reproducible entry point.
- No behaviour change. Full suite on the final HEAD: 2387 passed, 13 skipped.

## 0.6.68 — Stop rewriting finished nightly reports

- `nightly_loop._finalize_report` no longer rewrites `report.md` and `status.json` on every scheduled tick once a run is terminal. Observed on 2026-12-05 at 19:30/20:00/20:30: the same `FINISHED_QUEUE` state was written three times with a refreshed `updated_at`, making a completed run look active. A finished run is now a historical record; repeated ticks return the persisted status unchanged.
- Add a regression test that pins byte-identical report/status across a second tick after completion.
- Record the 2026-12-06 runtime incident in `docs/RUNTIME_INCIDENT_20261206.zh-CN.md`: `AEP-DesktopHost` exited with `0xC000013A` after a session switch, `KILL_ON_JOB_CLOSE` terminated the supervisor child, and the logon-only trigger did not restart it. Disabled the idle `AEP-Nightly-Codex` task, restarted `AEP-DesktopHost` (guardian pid 59688 / supervisor pid 48640, tick 1), and refreshed ACK judgement (`checked=54`, `acked=[]`).
- Document why qoder's five `batch:true` topic receipts are not AGENT_ACK (no `AEP-ACK:<event_id>` token) and why doubao's profile cannot be completed without a real window; no ACK or presence evidence was fabricated.

## 0.6.67 — Explicit delivery preflight and a self-session deadlock finding

- Add `aep coord-delivery-readiness --agent <name>`: exposes the existing read-only `delivery_preflight.preflight` so a caller can ask whether an agent can receive right now. It never focuses, types, or sends, and reports `advisory_only=true`.
- Led a real delivery attempt to WorkBuddyAI with `EVT-83AD81AD02` and a harmless `[AEP-TEST]` message. Preflight returned `DEFERRED` (`TRANSCRIPT_UNREADABLE`, `INPUT_NOT_FOUND`); after foregrounding, OCR ran but reported `activity_state=busy` (`busy_hits=["正在执行"]`). A background waiter polled 27 times, saw `busy` every time, and sent nothing. Qoder was also busy with no located input, WorkBuddy (CN) had no matching window, and GitHub Copilot had no visible window.
- The root cause is a structural self-reference deadlock: the target session is the one the coordinator is replying in, so it never becomes `ready` while the coordinator works. This is recorded as an evidence boundary, not papered over; no message was sent and no ACK was minted.
- Add preflight tests and regenerate the command manifest (111 commands).

## 0.6.66 — Dual-route session readiness and a real anchor attempt

- `session_readiness` now separates the strict UIA3 route from the OCR fallback: `strict_route` reports `CONFIGURED` / `UNSUPPORTED_OCR_ONLY` / `NOT_CONFIGURED`, and `ocr_route` reports `AVAILABLE_NON_STRICT` when a client has an OCR profile with session and composer markers. OCR is never treated as a strict-attestation substitute, and a client with neither route is named `NO_DELIVERY_ROUTE`.
- Fix anchor freshness: readiness read only `observed_at`/`at`, so a freshly written anchor using `anchored_at` was misreported as `ANCHOR_STALE`.
- Led a real anchor attempt on WorkBuddyAI: recorded its fingerprint (`session_marker=协作唤醒机制`, `model_marker=Hy4 flash`) and anchor (`pid=11560`). Strict calibration then failed with `ATTESTATION_TREE_TOO_SMALL`: pywinauto reads 9 unnamed elements while the .NET MCP reads 152 refs, with the screen-reader flag already on and both processes at standard integrity. No threshold was loosened and no implementation was swapped to force a pass.
- Foreground OCR capture did verify the original session (`session_marker_seen=true`, 969 chars) with `task_delivered=false` and `agent_accepted=false`; background OCR remains gated by `BACKGROUND_CAPTURE_UNVERIFIED`. No message was sent. Evidence in `docs/AUTONOMOUS_DRILL_EVIDENCE.zh-CN.md` section 6.
- Add readiness tests for both routes; regenerate the command manifest.

## 0.6.65 — Session-anchor readiness enters the duty loop

- Add `coordination.session_readiness` and `aep coord-session-readiness`: a read-only report that turns strict original-session prerequisites (fingerprint, non-stale anchor, strict attestation, route calibration, session binding, fresh presence, attestation record) into per-agent `missing` lists. `READY` is explicitly NOT a delivery, message-visible, ACK, or result claim.
- Wire readiness into the autonomous coordinator: `sense` records it and `judge` adds `NO_ANCHOR_READY_AGENT` when no agent has a complete anchor, so `--apply` cannot dispatch into an unanchored session.
- Led a second live probe: WorkBuddyAI's UIA tree had degraded from 152 refs to `TREE_PARTIAL` (1 ref) within an hour; CDP scan returned no endpoints; OCR found no input; qoder/workbuddy3 anchors are STALE with opaque trees; qoder_cn has no window. No fingerprint exists for workbuddy_ai. No anchor was created and no message was sent — the prerequisites are not under AEP's sole control. Record all of it in `docs/AUTONOMOUS_DRILL_EVIDENCE.zh-CN.md`.
- Add tests for readiness and anchor-gated dispatch; regenerate the command manifest (110 commands).

## 0.6.64 — Ledged duty drill and bounded值守 loop

- Add `coordination.autonomous_drill` and `aep coord-autonomous-drill`: 18-point fault-injection drill exercising the real decision layer in an isolated root, with a deterministic dispatch ledger. It proves empty/stale HOLD, dry-run no-dispatch, one-call apply, failure-no-retry, closure-gated COMPLETE, and zero self-written ACK files. It never touches the live coordination root or sends desktop input.
- Add bounded `serve` mode to `coord-autonomous` (`--serve --max-ticks --interval --stop-file`). Each tick is a read-only pass by default; `--apply` still allows at most one dispatch, and a failed dispatch stops the loop so a possible send is never retried. Real two-tick run stayed HOLD with zero writes.
- Led the real environment probe: Qoder/WorkBuddy UIA trees are opaque, GitHub Copilot has no visible window, and WorkBuddyAI has a usable UIA tree but `SESSION_UNATTESTED` with no anchor. No client had message-visible, ACK, or result evidence, so the drill is explicitly a state-machine rehearsal, not a real delivery. Record the evidence in `docs/AUTONOMOUS_DRILL_EVIDENCE.zh-CN.md`.
- Regenerate `docs/coordination/skill-manifest.json` and `SKILL.md` (109 commands).

## 0.6.63 — Autonomous coordinator duty layer

- Add `coordination.autonomous_coordinator` and `aep coord-autonomous`: one bounded sense -> judge -> decide -> act -> loop pass that turns the existing four chains (campaign_tick, mission_pulse, coordinator_tick, loop_verdict/closure_audit) into an auditable duty officer. It answers what was seen, what is blocked, what the next action is, and why nothing was sent.
- Read-only by default; `--apply` is the only write path and calls `coordinator_tick.tick` at most once. A failed dispatch is recorded, never retried in the same pass because a send may already have happened. ACK/VERIFIED are only read from existing receipts and recomputing modules, never minted here. `stale` seats are retained but block dispatch; no fresh presence means HOLD, not "offline". Loop completion requires recomputed `closure.all_closed`, not a successful write.
- Real dry-run on the live coordination root: `HOLD` with `NO_FRESH_PRESENCE`, `NO_DEPOSITED_ORDER`, `UNVERIFIED_HANDOFF_LOOP`; zero writes, zero dispatch, zero fabricated ACK. Add `docs/AUTONOMOUS_COORDINATOR.zh-CN.md` with the design and evidence boundaries.
- Add 15 tests; regenerate `docs/coordination/skill-manifest.json` and `SKILL.md` (108 commands).

## 0.6.62 — Time-bounded wakes, verified deliverables, and observed replies

- Wakes, claims, and leases now carry explicit time criteria. `coord-wake` writes `expires_at` (`--expires-in-hours`, default 24 h); `wake_ingress.dispatch_wake` and the legacy daemon refuse to dispatch an unconsumed expired wake (`EXPIRED_BEFORE_CONSUMPTION` / `expired-wake`, the queue file stays quarantined instead of replayed); a legacy wake with only `at` inherits `at + 24 h` and is flagged `expiry_assumed`, and an undated wake stays dispatchable but is reported as undated. `aep inspect` now splits active/expired leases and ACTIVE/EXPIRED/UNDATED claims and counts `expired_wake`, so "expired" is visible instead of silently reusable.
- Add `aep-result-contract-v1` and `aep coord-result-check`: declared deliverables are verified by path plus optional `sha256`/`min_bytes`/`required_keys`, with per-item statuses (`VERIFIED`, `MISSING`, `NOT_A_FILE`, `TOO_SMALL`, `UNREADABLE`, `HASH_MISMATCH`, `INVALID_JSON`, `KEYS_MISSING`). The report always carries the observed digest, a failed check exits nonzero, and mission deliverables convert to the same contract — a "done" receipt is no longer evidence that a deliverable exists.
- Wakes can be scheduled around a quota reset instead of firing into it: `defer_until` holds dispatch in both ingress (`DEFERRED_UNTIL_RESET`, invalid values `DEFER_UNTIL_INVALID`, file stays in the queue) and the daemon (stays queued, one audit line per 600 s). `coord-wake` derives the deferral from a fresh `EXHAUSTED` capacity record with a future `resets_at` (explicit `--defer-until`, opt-out `--no-defer-on-exhaustion`); unknown, stale, or reset-less evidence never produces a deferral, because unknown is not available.
- ACK verdicts report token-less attributed replies as `observed_replies` (`reply_observed`, `observation: OBSERVED_REPLY`) so "the agent replied in different words" is distinguishable from "nothing came back"; acceptance, `state`, `may_advance`, and the `AEP-ACK:<event_id>` wire token are unchanged, and supervisor holds pass the observation through.
- Ignore root-level UI-probe scratch (`/.aep-probe/`, `/.claude-flow/`, `/tmpfile`) so a stray `git add -f` cannot publish private desktop captures.
- Add 38 tests across the four features; regenerate `docs/coordination/skill-manifest.json` and `SKILL.md` (107 commands: `coord-result-check` added, `coord-wake` gained `--defer-until`/`--defer-on-exhaustion`). Full suite: 2361 passed, 6 skipped.

## 0.6.61 — Execute calibrated send recipes in the real UIA3 driver

- `uia3.Uia3Driver` now executes `aep-send-action-recipe-v1` recipes instead of refusing them: `recipe_capture()` seals a recipe from one read-only observation (`coord-desktop send-recipe-create --profile-file ... --mechanism uia-button|explicit-enter --out ...`), and `deliver(send_recipe=...)` re-attests the exact recipe control on the exact bounded surface immediately before its one action (`click_input` for `uia-button`, `{ENTER}` on the identical composer object for `explicit-enter`). A recipe never degrades into the profile `send_mode`; a renamed, ambiguous, disabled, or moved control returns `send-recipe-hold` before any composer focus or write, and a click/Enter exception is `send-action-uncertain`, never a retryable hold.
- The relay turns only a complete execution receipt into the durable 12-field `send_action` (`aep-send-action-execution-v1`): driver-proven mechanism, `action_count=1`, recipe digest and pre/post surface digests, plus relay-proven message digest, event id, workspace id and lease binding digest. `SEND_RECIPE_HOLD` is a retryable proven-pre-input state (`PROVEN_NOT_SENT` on the lease), and `AutoDriver` refuses to fall back to OCR typing or an urgent interject when a recipe is supplied.
- Fix `route_calibration` normalization rejecting its own canonical output: an absent reference (normalized to `{}`) is accepted on a second pass, so recipe build/validate work on raw and normalized strict profiles alike. Whether a strict UIA3 route has a persisted calibration artifact remains enforced by the relay's `prefer_uia3` gate.
- Add 15 tests covering read-only capture, one-click/one-Enter execution with evidence, pre-input holds, surface drift, ambiguity, CLI create success/failure, the lease-bound `send_action` receipt, and the no-fallback driver states. Regenerate `docs/coordination/skill-manifest.json` and `SKILL.md` (106 commands).

## 0.6.60 — Strict desktop send chain, Agent S probes, and the resident tray

- Add `coordination.send_action_recipe`: a fail-closed attestation that names the composer control signature and exactly one irreversible action (`uia-button` or `explicit-enter`). `coord-desktop-acceptance --apply` now refuses to run without `--send-recipe-file`, and the acceptance envelope covers six evidence stages instead of five. Preview and readback-only paths are unchanged; existing `--apply` callers must supply a recipe.
- `uia_session.ps1` can write through clipboard paste instead of `ValuePattern.SetValue` when the profile allows it (measured on GitHub Copilot 2026-11-22: SetValue was accepted, the renderer received no input event, and the composer stayed empty), and when paste was the writer it polls briefly for the event id instead of taking one 300 ms read.
- Add `coordination.agent_s_pc` with `coord-desktop agent-s-inspect|agent-s-pin|agent-s-pin-status|agent-s-probe|agent-s-pinned-probe`: install inspection, immutable digest pins, and a read-only apps probe. The adapter never focuses, types, clicks, presses keys, opens, or screenshots, and an `APPS_OBSERVED` receipt is not session binding or delivery evidence.
- Add the AEP tray controller and one-shot deployment: `restart-aep-tray.cmd` never enumerates or kills processes (it refuses while the tray mutex is held), `start-aep-tray.vbs` resolves `pwsh.exe` through the documented candidate list, tray and installer query tasks through `schtasks.exe /Query` when the `ScheduledTasks` module is absent, an unelevated install writes `NOT_ELEVATED` without overwriting an existing receipt, and `deploy.cmd`/`scripts/deploy-once.ps1` bootstrap a fresh machine without a global Python.
- Add `coord-desktop send-recipe-validate` and regenerate `docs/coordination/skill-manifest.json` and `SKILL.md` from the live parser.
- Harden coordination state: handoff inbox projection dedupes across both mailbox views and refuses an ACK whose session disagrees with presence, presence keeps foreign states out of the strength tally, relay drill stops counting one session id as several online agents, duty offers carry attempt/reissue lineage and a replay must match field-for-field, and foundation atomic writes wrap failures with the path.
- Add `federation/handoff_cli` (`status` and `brief` only, read-only) and `runtime/local_takeover_brain.py` (rule-only advisory output, always `advisory_only: true`).
- Pin `scripts/run-local-model.ps1` to the project venv `.tools/qwen-venv` with an explicit `src` on `PYTHONPATH`, and add `requirements/` for the core, runtime, test, and local-brain dependency sets.

## 0.6.59 — Match the real visible window and exact titles

- Add `window_titles_exact` to `coordination.client_registry.register()` (persisted in the client file) and `coord-client register --exact-window-titles`. Registered exact titles must match verbatim and no longer fall back to the process-name substring test, so a `WorkBuddy` registration cannot claim the `WorkBuddy AI` window. The default stays `false`, so existing registrations keep their current matching.
- Add `wake_adapters/uia_window_find.ps1` with `Get-AepVisibleWindows`. `Get-Process.MainWindowHandle/MainWindowTitle` can point at a hidden, untitled helper window of an Electron client (measured on Doubao 2026-11-29: handle without a title while the conversation window carried one), which made the original session undiscoverable.
- Route `uia_session.ps1` and `existing_window.ps1` through that enumeration: filter by exact title, keep the largest window per process when no title is requested so a stray tool window cannot make the target ambiguous, and carry the enumerated hwnd/title into focus and snapshots. `existing_window.ps1` no longer binds `-ExpectedTitle` as Mandatory (a non-ASCII title arrives through `-ParamFile`, and Mandatory binding fails before the override), rejecting an empty title explicitly after the override instead; receipts print CJK titles as UTF-8.
- Verified on the 2026-11-29 factory dispatch: GitHub Copilot (Tauri) and Doubao (Electron) windows were located, typed into, and challenge-read back inside the original session.
- Add 2 window-identity regression tests covering the exact-title round-trip and the unchanged default substring behaviour.

## 0.6.57 — Desktop Guardian: bounded process recovery

- Add `coordination.resident_guardian`: a per-user parent process that owns only the Desktop Host it started, binds that exact child PID to a `KILL_ON_JOB_CLOSE` Windows Job, persists a bounded restart ledger, detects a missing/stale child heartbeat, and enters explicit backoff rather than creating a process storm. If Job containment cannot be created it refuses to launch the Host. It never scans or kills vendor MCP/client processes by name.
- Route newly registered `AEP-DesktopHost` tasks through `scripts/aep-desktop-guardian.ps1`; the default remains observe-only when registered as observe-only. Existing tasks are unchanged until separately migrated and verified.
- Add `recovery_assurance` to resident status (`SUPERVISED`, `LEGACY_UNSUPERVISED`, or explicit guardian failure/mismatch/uncontained states). A Guardian whose child does not match the live Desktop Host or cannot prove Windows Job containment forces `HOLD`.
- Make a Guardian-managed Supervisor report a held legacy lock as temporary failure `75`, which is recorded as `WORKER_LOCK_HELD` instead of being mistaken for a normal `EXIT_0`.
- Register the task through a direct base-Python runner instead of the venv redirector, so stopping/replacing `AEP-DesktopHost` targets the real Guardian process; preserve `--local-queue` only for dispatch mode and reject it under observe-only.
- Verify the deployed observe-only `AEP-DesktopHost` task end-to-end at the process plane: `schtasks /End` reaped its verified Guardian/Host pair and `/Run` created a fresh supervised `WINDOWS_JOB` pair. This is lifecycle evidence only, not a message-delivery or ACK claim.
- Verify the deployed Guardian's bounded child recovery: after termination of its verified observe-only Host, the same Guardian started a new Host and recorded one restart while remaining `SUPERVISED`.
- Fix the Windows venv redirector PID handoff and a microsecond heartbeat-read race found by isolated live probes. The probe exercised one verified child termination and bounded recovery; it did not touch an agent window or prove message delivery/ACK.
- Add 7 Guardian/status regression tests and `docs/RESIDENT_SERVICE_UPGRADE_v0.6.57.zh-CN.md` with rollout gates and remaining Windows Service/IPC work.

## 0.6.56 — Resident host drains the local queue

- `coordination/supervisor watch` gains `local_queue` / `--local-queue`: when a dispatch tick handed no order to an agent, the same resident loop runs at most one `coord-unattended` task before sleeping. Observe-only mode never executes it, and the heartbeat `local` field is process evidence, never an order delivery or agent ACK.
- Add `-LocalQueue` pass-through to `scripts/aep-supervisor.ps1` and `scripts/register-supervisor-task.ps1`. An already registered `AEP-DesktopHost` task keeps its current behaviour until re-registered with the flag; this change does not modify any registered OS task.
- Record the 2026-11-27 takeover rule: a dropped or quota-exhausted agent is unavailable, not pending; the kernel orchestrator may reassign or run the explicit local plan, with the same evidence bar. Add 3 host-tick tests to `tests/test_supervisor.py`.

## 0.6.55 — Offline local queue for unattended work

- Add `coordination/unattended_queue.py` and `coord-unattended`: hash-pinned task manifests, dependency-aware one-task-per-tick execution through `external_runner`, declared-output size/SHA256 receipts, an exclusive runner lock, and an explicit local fallback when no listed agent is online.
- A process exit is not an agent ACK. `FAILED`/`UNKNOWN` are terminal; `requeue` requires actor/reason and `UNKNOWN` additionally requires `--allow-unknown`, so a command that may have written partial output is never replayed silently.
- Route online work through the existing `assignment.assign` path, with the order deposited in the coord mailbox and the DAG kept in the federation root; offline work runs only an explicitly supplied local plan. Add 20 tests and `docs/UNATTENDED_QUEUE.zh-CN.md`; regenerate the CLI surface manifest (105 commands).

## 0.6.54 — Stable Desktop Host PowerShell selection

- Prefer the system PowerShell 7 executable when registering Desktop Host rather than a host application's versioned runtime directory; retain PATH discovery as fallback.
- Add clean-checkout task XML coverage for stable executable selection. On a real isolated scheduled task, terminating its verified test process produced exit 15 and no observed automatic restart despite the configured failure-restart setting. Cross-login and fault recovery remain unverified.

## 0.6.53 — Recover join projections and corroborate delivery evidence

- Reconcile join-journal projections for explicitly bound workspaces during bounded Core cycles, with durable cursors and replay after process restart. This does not send a desktop notification or prove an ACK.
- Corroborate profiled-agent ACK claims against the persisted order receipt, identity, event and challenge reply; incomplete evidence stays at MESSAGE_VISIBLE.
- Prepare hidden Desktop Host registration with no default execution limit and bounded failure restarts. Existing tasks must be separately registered and verified; operating-system permissions may block deployment.

## 0.6.52 — Workspace onboarding and evidence-backed delivery

- Add explicit existing-workspace bindings, idempotent membership joins and replayable journal projection. Bound joins attempt projection and report PENDING on failure; this is not an agent notification or ACK.
- Reject silently replacing an explicitly requested workspace; prevent conflicting session-registry overwrites and reject stale or unverified registrations.
- Require explicit matching message and ACK evidence; treat input-only delivery as unconfirmed, hold uncertain work, and stop unproven cross-transport retries. Experimental wake-router events have a durable at-most-once fence, not a shared production session lease.
- Verify resident heartbeat freshness and process identity separately; legacy heartbeats without a creation token are PROCESS_UNKNOWN. Existing third-party desktop clients, always-on dispatch and cross-vendor takeover remain unverified.

## 0.6.51 — Fault-injection drill for quota handoff

- Add federation/capacity_drill.py: replayable quota-exhaustion drill using the real command_handoff + capability_bridge state machine in an isolated root. Asserts 14 hard properties (weak successor fail-closed, single ACTIVE holder, idempotent yield/volunteer/takeover, hash chain valid, state persisted). Explicitly not a real agent ACK or desktop delivery.
- Add tests/test_capacity_drill.py (5 items) and docs/CAPACITY_DRILL_EVIDENCE.zh-CN.md. No new CLI command; manifest unchanged (28/28).
- Published a WIP ownership claim request to agent-legion plus 5 direct mailboxes; no agent has claimed the tray/UIA/presence WIP, so they remain untouched. codebuddy self-reported ownership of capability_bridge (3800e88/332c7f2) and that it did not touch others WIP.

## 0.6.50 — Concurrency-safe workspace membership joins

- Fix P0 in workspace_members.join: schema DDL had been executed via executescript() on every connection, racing concurrent writers and raising "attempt to write a readonly database" on Windows (reproduced 3/3, then 8/8 green after fix). Schema initialization now runs inside the BEGIN IMMEDIATE write transaction, with a bounded idempotent retry on transient locked/readonly errors; first attribution and single-notification semantics are unchanged, no assertion relaxed.
- Verified with tests/test_workspace_members.py 8 consecutive green runs plus the full related suite (86 passed, 1 skipped). No other assertion, manifest, or CLI surface was changed.

## 0.6.49 — Shared workspace index, retained seats, active health query

- Add coordination/workspace_index.py: one read-only command (coord-workspace-index) that turns the coordination area into a group chat plus an index directory, so any joining agent can read seats, newcomers, chat, roles and vetted knowledge without private context.
- members() unions presence rows, session bindings and mailbox directories so a seat is retained after an agent goes offline (reporting window 7 days); newcomers() reports first readable evidence and never invents a join time.
- health() reuses collab_health four-layer online snapshot as the active query / offline detection surface; stale presence is never downgraded to offline, heartbeat pid is not live-process proof, unknown is neither online nor offline.
- Extend knowledge_store with connect_read_only/query: SQLite opened mode=ro, caller SQL never reaches sqlite (fixed parameterised filters only), absent store returns STORE_ABSENT and reading never creates a file.
- Re-register the command surface (102 commands, 39 documented) and fix the four stale manifest guards; add capability card skills/aep-workspace-index and doc docs/WORKSPACE_INDEX_AND_SEATS.zh-CN.md.
- Fix coord-deploy-check --workspace default from Path.cwd() to Path(".") so the generated skill manifest never bakes an absolute local path into its digest (a clean-checkout CI would otherwise fail the committed-copy guard).
- Land the previously untracked dependency closure (command_handoff, collab_health, process_identity, delivery_audit timezone fix) that tracked tests import but CI could not resolve; verify with a clean git worktree full run.
- Stabilize test_relay_duty::test_cli_drives_offer_accept_succession by freezing duty/resources clocks to the fixture time; no assertion was relaxed, and the relay duty implementation WIP is deliberately not taken over.
- Tests: 12 new items in tests/test_workspace_index.py; targeted manifest/capability-card/health suites all green.

## 0.6.48 — Real-dispatch cardpoints become read-only diagnoses

- Add delivery_preflight.background_capture_diagnosis to distinguish BACKGROUND_CAPTURE_UNVERIFIED (correctly refused background OCR) from a truly unreadable session; foreground capture proves readability but CAPTURE_ONLY_RECEIPT is still not delivery or ACK.
- Add session_lease_diagnosis: a read-only view of the shared original-session fence; UNCERTAIN/SENDING blocks new input until session_lease.reconcile with original-session evidence, never a hand-edited sidecar or a replay.
- Add postflight client_response: a visible message plus client-side unknown-error is recorded with implies_ack=false / may_advance=false and never folded into verified.
- Document the three measured cardpoints in docs/REAL_DISPATCH_CARDPOINTS_20261122.zh-CN.md and add five守线 tests in tests/test_delivery_preflight.py.
- Continue real dispatch: qoder new order visible in original session with interject acceptance action (not final ACK); workbuddy3 UNCERTAIN lease reconciled from original-session evidence and new order visible with client error (not ACK); workbuddy_ai excluded as self-session.

## 0.6.47 — Exact collaboration identity: workbuddyai is no longer discovered as workbuddy

- Add coordination/agent_identity.py as the single source of truth: SELF=workbuddyai, four distinct WorkBuddy identities, an intentionally empty ALIASES map (no prefix/substring redirection), LEGACY_BRIDGE_AGENTS and read-only helpers.
- Make bridge.AGENTS and cli.AGENTS reference that shared tuple so peer discovery can see workbuddyai, workbuddy_ai and workbuddy3 instead of only workbuddy.
- Register workbuddyai as identity_only in client_registry.BUILTIN; matches() is always false and discover() returns no windows, even if a runtime registration tries to add an exe or title back.
- Document exact addressing in AGENTS.md and docs/AGENT_IDENTITY.zh-CN.md; add tests/test_agent_identity.py covering distinct identities, one shared roster, exact mailbox delivery and no targetable window.
- Reply to github_copilot with the root cause and the corrected recipient; mailbox delivery still does not imply desktop delivery or AGENT_ACK.

## 0.6.46 — 真实派工卡点固化为只读就绪诊断

- Add read-only dispatch-readiness diagnosis to coordination/delivery_preflight.py (--readiness); freeze the four cardpoints found by real 2026-11-22 dispatch into machine-checkable gates without touching the live path.
- dispatch_text_diagnosis reuses dispatch_gate.EVENT/TASK_MARKER/ACK_TOKEN (no second standard) to refuse a body carrying two event ids or a missing ACK instruction before any desktop input.
- session_marker_diagnosis names profile session_marker config drift (qoder sidebar-button marker was absent in-chat) and offers already-visible candidates; it never rewrites a profile or relaxes seen=True.
- observe_freshness uses the observe receipt file mtime (900s) so a stale seen receipt (qoder_cn had no window) can never be reported dispatchable; emits REOBSERVE_FIRST.
- All diagnosis stays advisory_only=true / ui_input_performed=false; may_dispatch is readiness, not delivery or ACK. Tests: test_delivery_preflight DispatchReadinessTests (10 cases); targeted 76 passed/37 subtests and 72 passed/241 subtests.

## Unreleased

- Add a `coalition/` layer: fail-closed mission spec, TTL-bound per-agent
  capacity ledger, deterministic primary/backup planner with vendor and
  per-agent caps, and guarded one-shot handoff dispatch.
- Takeover runs only when the current plan's guard matches and the target,
  trigger, authority and evidence agree; handoffs are idempotent by `HO-` key
  and an uncertain dispatch is never resent.
- Add `coord-coalition` (`validate/plan/tick/capacity-set/capacity-status/takeover/handoffs/...`)
  and `coord-presence` (`signal/status/reconcile/next-due`) CLI surfaces.
- Keep delivery honest: receipts are not ACKs, plans and records report
  `delivery_claim: NONE` and `agent_accepted: false`.
- Separate declared active sessions from static role holders: `active_sessions`
  is advisory context only (`authority_transfer: false`), and the planner flags
  `ACTIVE_SESSION_NOT_HOLDER` / `ACTIVE_SESSION_ACK_UNVERIFIED` without changing
  the holder, primary or readiness.
- Tests: `tests/test_coalition.py` (14 cases) plus a regenerated skill manifest
  (99 commands, 36 documented).

## 0.6.44 — 工件佐证只读 CLI + 无人值守值守基线

- Add read-only CLI to coordination/artifact_corroboration.py (python -m ...): checks whether a local UTF-8 artifact contains an event id plus the one-time challenge. Zero side effects; refuses files over 2 MiB; never writes ACK, edits orders, or grants advance.
- Boundary held machine-readable: advisory_only=true, may_advance=false, and all proves.* fields (original_session_ack, task_result_readback, delivery, acceptance, agent_identity, artifact_authorship) stay false. Text corroboration is NOT an original-session transcript, NOT AGENT_ACK, NOT task-result readback.
- Add skills/aep-artifact-corroboration/SKILL.md (cli / model_required=false) and skills/README.md entry with decision table and failure handling.
- Tests: test_artifact_corroboration.py grows to 11 (5 CLI boundary cases). Targeted capability-card + manifest + module = 57 passed / 205 subtests; coord-skill-manifest check in_sync=true, command surface still 97.
- Add docs/coordination/OVERNIGHT_20261122.zh-CN.md watch baseline: online status, delivery audit, host health, and release decisions as recomputable facts.
- Disclose historical version gap: version pins had reached 0.6.43 while tags/Release/CHANGELOG stopped at v0.6.35 (46 commits); this release aligns to 0.6.44 without back-filling others releases.
- Verification: full suite run before release with CODEBUDDY_SAFE_DELETE_ENABLED=0; version pinned before the run.

## 0.6.34 — 每客户端桌面可操作性探针与原子 READY 握手

- Add `aep coord-desktop capability-probe --agent <name>`: a read-only,
  per-client evidence probe that binds the roster's `PID + title` to an
  `agent-desktop` window and distinguishes `TREE_USABLE`, `TREE_PARTIAL`,
  `TREE_OPAQUE`, `TREE_TIMEOUT`, and binding failures.  A title bar or a
  nonzero ref count no longer implies that a message composer is writable.
- Preserve the five-stage delivery boundary.  A probe never focuses, types,
  clicks, sends, or claims `MESSAGE_VISIBLE`, `AGENT_ACK`, or
  `TASK_RESULT_READBACK`; even a usable tree remains `SESSION_UNATTESTED`
  until a strict original-session driver proves the full closure.
- Publish `watch-improvements.ps1 -ReadyFile` only after complete JSON has
  been flushed to a same-directory temporary file and atomically moved into
  place.  Consumers now cannot mistake an empty ready-file race for a live
  event consumer.
- Regenerate the coordination skill manifest so newly joined agents discover
  the read-only probe and its evidence boundary before attempting desktop
  delivery.

**Evidence boundary:** this release adds an executable discovery/probe layer,
not a universal Electron chat sender.  Qoder, Qoder CN, WorkBuddy, WorkBuddy
AI and CodeBuddy still require a client-specific, strict original-session
driver before any live command can be certified as delivered.

## 0.6.33 — 严格原会话证明进入发送活路径

- Add an opt-in `require_strict_session_attestation` delivery gate.  In one
  held original-session lease and desktop lock, a profiled UIA3 adapter must
  observe the configured active session marker, model marker and composer in
  separately calibrated bounded regions before it may type.  A sidebar hit,
  whole-window OCR hit, unreadable tree, ambiguous selector, missing runtime
  id, unsupported driver or absent recorded fingerprint now yields an explicit
  pre-input deferral rather than a best-effort write.
- Bind strict proof to both `hwnd` and UIA runtime id; focus the bounded
  composer and repeat the active session/model proof immediately before the
  first write.  A same-window conversation switch, renderer replacement or
  changed surface is refused before text entry.
- Keep strict proof on the UIA3 path.  If UIA3 cannot deliver after a valid
  proof, `AutoDriver` holds with `attestation-surface-changed`; it never falls
  back to OCR/PowerShell input that cannot carry the proof.  Button-mode send
  reuses the exact already-attested wrapper instead of rediscovering a window.
- Add regression coverage for sidebar collisions, duplicate selector rows,
  direct unregistered calls, UIA-to-OCR downgrade prevention, runtime-bound
  surface changes, post-focus same-window chat changes, calibrated composer
  selection and button-send window reuse.

**Evidence boundary:** this release proves local code paths and regression
behavior only.  No existing third-party profile is silently switched to strict
mode, and it does not claim a newly observed
`INPUT_SUBMITTED → MESSAGE_VISIBLE → AGENT_ACK → TASK_RESULT_READBACK` run in
Qoder, Qoder CN, WorkBuddy, WorkBuddy AI or CodeBuddy.

## 0.6.32 — 提权执行器 CI 诊断与许可边界修复

- Correct the elevated-task registration resolver's diagnostic order. An
  explicitly supplied Python executable is now compared against the static,
  repository-local allow-list **before** the optional runtime installation is
  consulted. A foreign executable therefore reliably reports
  `PYTHON_NOT_APPROVED`, including on a clean CI checkout with no installed
  capability runtime; the no-argument path still reports
  `APPROVED_AEP_PYTHON_NOT_FOUND` when none of the approved runtimes exists.
- Preserve v0.6.31 and its tag as historical evidence rather than rewriting a
  published release after CI found the defect. v0.6.32 is the corrective
  iteration.
- Replayed the exact GitHub Actions test entrypoint locally:
  `python -m unittest discover -s tests -q` → `1305 tests`, `4 skipped`, exit
  0. This is local evidence only; the new remote matrix remains independently
  verifiable from the v0.6.32 commit.

## 0.6.31 — 更新器安全身份、静默观察与受限提权执行器

- Treat versioned desktop-client updater directories as an explicit identity
  policy rather than silently accepting a same-named executable.  Qoder and
  Qoder CN can now opt into separate absolute `allowed_exe_roots`; every
  platform matcher, client-registry discovery path and PowerShell UIA adapter
  applies the same boundary-aware rule.
- Keep an approved original-session fingerprint stable across an allowed client
  updater move: the configured executable remains the logical identity, while
  the observed versioned executable is retained as `actual_exe` plus an
  `exe_match_mode` for audit.  A path outside the approved root still changes
  the identity and fails closed.
- Make window anchoring honest: discovery now reports `CURRENT`, `STALE`,
  `PID_TITLE_MISMATCH` or `UNCONFIGURED`; it no longer presents a title-only
  comparison as a session-fingerprint verdict.  Profile root inputs are
  validated as absolute, non-duplicate Windows paths before registration.
- Change transcript patrol to UIA `observe` mode.  Background windows are not
  focused merely to obtain OCR; when no trusted foreground capture exists, the
  report states `BACKGROUND_CAPTURE_UNVERIFIED` instead of manufacturing a
  transcript.
- Add a narrowly scoped elevated desktop worker for one exact, already
  deposited order.  It defaults to preview, requires an interactive elevated
  token for `-Apply`, cannot enumerate queues or launch clients, and keeps its
  executor receipt explicitly separate from delivery/ACK/result evidence.
- Add the durable `session_attestation` building block.  It binds a short
  session-proof lease to the profile, fingerprint and observed surface, but is
  intentionally **not yet a production send gate**: the current whole-window
  OCR source cannot truthfully establish strict active-transcript evidence.
  The next step is a dedicated active-header/transcript evidence adapter before
  enabling that gate.
- Regenerate the coordination skill manifest and public Qoder/Qoder CN profile
  examples without leaking local absolute updater directories.

**Evidence boundary:** local regression and read-only discovery prove the
implementation and permitted updater identity handling only.  This release does
not claim a new live Qoder/Qoder CN/WorkBuddy/CodeBuddy original-session
`MESSAGE_VISIBLE → AGENT_ACK → TASK_RESULT_READBACK` delivery.

## 0.6.30 — 原会话执行面围栏与严格无人值守闭环

- Harden original-session write fencing across profiled UIA, external runners,
  the commander and CDP:
  - lease re-entrancy is now scoped to one owning thread, so sibling scheduler
    threads cannot concurrently enter the same original conversation;
  - external routes canonicalize the shared `session_leases` root and derive a
    shared workspace identity instead of splitting by their current directory;
  - CDP writes require an exact page target, a verified original-session
    profile, preflight session/model/composer evidence, and the same durable
    lease as UIA; a mismatched endpoint is a no-send deferral, never an input
    success;
  - no-profile commander paths refuse raw UIA/CDP fallback rather than typing
    into a guessed chat.
- Preserve forensic evidence on CDP failures: conflicting, unreadable or
  pre-input receipts are not overwritten; a request-hashed sidecar records the
  new diagnostic. Post-input ambiguity remains a durable `UNCERTAIN` fence.
- Make delivery state honest throughout the routing layer: generic transport
  `ok`/`sent`/`DELIVERED` claims no longer become target acceptance without
  same-event original-session visibility and an explicit matching Agent ACK.
- Add `federate --completion-policy unattended-strict`. It prevents a DAG node
  from closing unless a target-generated same-event ACK and a positive,
  session-anchored result readback both exist. The historical `standard` policy
  remains the compatibility default, so unattended deployments must opt in.
- Update `coord-cdp` to require `--agent` and exact `--target-id` for sends;
  discovery/read commands remain read-only and workspace-independent. Regenerate
  the coordination skill manifest from the live CLI.
- Add execution-plane regression coverage for cross-thread leases, shared
  identity/root derivation, CDP target binding and receipt preservation,
  commander status mapping, false-success routing, and strict completion.
- Make `python -m agent_evolution_protocol --version` a supported release
  smoke path, so version checks do not require a subcommand.

**Evidence boundary:** these are local implementation and regression
improvements. They do not claim a new live Qoder/Qoder CN/WorkBuddy/CodeBuddy
original-session `MESSAGE_VISIBLE → AGENT_ACK → TASK_RESULT_READBACK` run, and
Browser Bridge is not yet a live execution adapter.

## 0.6.29 — 架构重构：commander 模块拆分与 foundation 基础层收敛

- Split `commander` into three layers (`commander_base`, `commander_uia`, `commander` re-exports) to improve separation of concerns.
  - `commander_base.py` holds constants, persistent state, order queue and retry logic (no desktop-transport dependency).
  - `commander_uia.py` holds desktop-transport leaf functions (UIA/OCR/CDP/Profiled).
  - `commander.py` keeps orchestration logic (`tick`, `dispatch`, `perceive`, `ack`), maintains 100% API compatibility via explicit re-exports.
  - File size reduced from 72KB to ~39KB with clear responsibility boundaries.
- Converge `foundation` layer (`foundation/io.py` + `foundation/ids.py`):
  - Unify crash-safe atomic IO (`_atomic`) and deterministic timestamps (`_utc`/`iso_now`) from scattered modules into foundation.
  - `ui_fallback.py` removes local duplicates, uses foundation aliases, eliminates maintenance risk from duplicate definitions.
- Test synchronization (`test_unattended_resume.py`):
  - Update `unittest.mock.patch.object` targets after module split (e.g., `commander.commander_base` → `commander_base`).
  - Fix `_auto_resume_due` and `AUTO_RESUME_BACKOFF_SECONDS` patch targets from `commander` to `commander_base`.
  - Fix `_profiled_readiness` patch target from `commander_uia` to `commander` (re-export).
  - All 13 tests pass.
- Add `docs/ARCHITECTURE_REVIEW_20261108.zh-CN.md`: layered dependency DAG, foundation/commander/federation diagram, remaining risks, upgrade roadmap, overall architecture health score 8/10.
- Verification: full suite `1599 passed, 3 skipped, 949 subtests passed` (173.26s). Zero behavioral change.

## 0.6.28 — 离线验收夹具：把真机判定失败冻结成可复算证据

- Add `coordination/delivery_acceptance_fixture.py`: four self-contained
  SYNTHETIC fixtures distilled from real-machine receipts (2026-11-05 qoder,
  2026-11-06 ChatGPT compose #1/#2, 2026-11-06 workbuddy3). No dependency on
  gitignored runtime files, so CI can recompute them. All verdicts come from
  the existing `action_verification` / `delivery_preflight.postflight` /
  `uia_transcript_verdict` contract; nothing replaces or relaxes it.
- Enforce the borrowed acceptance rule, independently implemented: a round
  that declares `requiredEvidence` cannot pass on prose alone. A missing
  artifact marks the round `uncertain` and HOLDS the delivery;
  `task_delivered=true` / `status=message-visible` are text, not evidence.
  Six named contract sections (experiment / effect / safety / oracle /
  receipt / result), a stable `fixture_sha256`, and a pre-declared oracle
  (`ORACLE_MISMATCH` is a failure, never an uncertain).
- Baseline: `3 passed + 1 held + 0 failed`. The held case is the qoder
  receipt with `task_delivered=true` but no `SEND_REPORT_CHECKS` fields and
  no UIA transcript. The `primary_kept_under_conflict` case guards that a
  second source reporting delivered never rewrites a `false` primary verdict.
- Zero-side-effect by construction and by guard: no adapter, socket, process,
  model, login, write or UI input; AST/text guards forbid
  `socket/urllib/requests/httpx/subprocess/threading/asyncio`, model modules,
  and `lh login` / `lobehub.com` / `market-cli` / `oauth` / `api_key`.
  No new schema, no new `coord-*` command, no new dependency.
- Add `skills/aep-delivery-fixture/SKILL.md` (cli / model_required false),
  `skills/README.md` entry, `tests/test_delivery_acceptance_fixture.py`
  (18 tests), a guard in `tests/test_capability_cards.py`, and section 8 of
  `docs/DESKTOP_DELIVERY_PREFLIGHT.zh-CN.md`.
- Scope note: only two methodology ideas from upstream acceptance practice
  are reused and independently implemented. Per the user's standing choice,
  no LobeHub login / cloud capability, no self-hosted runtime
  (Postgres + Redis + S3 + Next.js), and no upstream source is copied or
  redistributed (upstream LICENSE is LobeHub Community License).
- Verification: full suite `1580 passed, 3 skipped, 949 subtests passed
  in 255.81s` (`PYTEST_EXIT=0`, `CODEBUDDY_SAFE_DELETE_ENABLED=0`, one clean
  run with the version pinned BEFORE starting pytest). Targeted
  `tests/test_delivery_acceptance_fixture.py tests/test_delivery_preflight.py
  tests/test_uia_transcript_verdict.py tests/test_capability_cards.py
  tests/test_skill_manifest.py`: `102 passed, 266 subtests`.

## 0.6.27 — 会话租约与执行边界 + Agent 接入排障基线

- Add `docs/AGENT_JOIN_TROUBLESHOOTING.zh-CN.md` as the diagnostic baseline
  for Agents that claim they cannot join the coordination area. It separates
  the FOUR independent online layers (directory trace / fresh presence
  evidence / OS process / operable window), contrasts the host SaaS
  collaboration system with AEP's local file-based area (no project
  membership, no discussion-room id, `no_memberships` has zero matches
  repo-wide), and names the five recurring pitfalls: host-side permission
  errors, the expired 30-minute presence lease, cursor-ordered
  `coord-chat-read --limit N`, default `room=workspace` instead of
  `agent-legion`, and `DEPOSITED_UNCONFIRMED` not being an ACK. Includes a
  forwardable reply template, a read-only-first procedure, and the
  2026-11-08 qoder_cn case: no membership change was made; the Agent
  self-reported presence at 17:24:42 and `fresh_online` moved from `[]` to
  `['qoder_cn']`, which falsifies "no membership so I cannot join".
- Add `tests/test_join_troubleshooting.py` (9 tests / 47 subtests) guarding
  the four layers, the two-system comparison, the five pitfalls,
  self-report-only repair, reproducible commands, the real case without
  claiming the relay loop finished, and no membership claim.
  `docs/JOINING_ANY_TASK.zh-CN.md` now points at the new document.
- Verification: full suite `1561 passed, 3 skipped, 902 subtests passed
  in 196.53s` (`PYTEST_EXIT=0`, `CODEBUDDY_SAFE_DELETE_ENABLED=0`, one clean
  run with the version pinned BEFORE starting pytest). Targeted
  `tests/test_join_troubleshooting.py`: `9 passed, 47 subtests`; targeted
  check of the integrated Unreleased work
  (`test_session_lease.py test_external_runner.py test_a11y.py`):
  `68 passed, 2 skipped`.

- Turn `coordination.external_runner` from a direct `subprocess.run` wrapper
  into a bounded execution boundary: validate input before reserving the event,
  continuously drain capped stdout/stderr, keep explicit capture metadata, and
  preserve no-replay receipts.
- On Windows, contain each external target with an `AEPExternal-*` Job Object
  and a trusted `-I -S` bootstrap that joins the parent-owned job before the
  target starts. Timeout now terminates normally-created descendants and the
  runner records whether Job disappearance was observed.
- Require a workspace/provider/target-agent/session identity for input-capable
  plans. A cross-process per-session lock serializes the original conversation;
  timeout/interruption leaves `SESSION_UNCERTAIN` until an evidence-bearing
  reconciliation, rather than silently allowing a second send.
- Introduce `coordination.session_lease` as the shared durable session fence
  for the external runner, the commander’s profiled UIA relay, and direct
  `coord-uia deliver|compose`. State and locks now live under one canonical
  `<coord-root>/session_leases` root even when external artifacts live under
  `external_runs`; legacy unresolved sidecars remain blocking across the
  migration until an evidence-bearing reconciliation. Its canonical identity
  is a stable logical workspace/session-provider/target/session marker (never
  a transient PID); transport provider is separate, and a cross-transport
  alias requires retained mapping evidence. Raw UIA writes without a bound
  marker refuse rather than falling back to a process-name guess.
- Treat an input-capable external `PROCESS_EXITED` as process evidence only:
  without same-session message-visible proof its lease remains `UNCERTAIN`, so
  a later UIA/CLI route cannot silently double-send. Direct UIA additionally
  releases only adapter-proven pre-input outcomes; unparseable receipts become
  durable uncertain fences rather than a route-local warning.
- Add actual Windows containment, cross-process session-lock, bounded-output,
  invalid-pre-reservation and UTF-8 receipt coverage. Document both the
  successful read-only `agent-desktop list-apps` run and remaining production
  gates in `docs/HANDS_AUDIT_20261107.md`.

## 0.6.26 — ClawChat Protocol v2 官方组织调研：只引协议，不引运行时

- Add `docs/CLAWCHAT_V2_SURVEY.zh-CN.md`: a reproducible fact baseline for
  every repository under `https://github.com/clawling`, collected read-only
  with the authenticated `gh` CLI (no clone, install, registration or server
  connection). `clawling` is an **Organization** (`CLAWLING PTE.LTD.`,
  `public_repos=2`, `type=all` confirms no forks/private/archived repos).
- The two repositories are `clawchat-plugin-hermes-agent` (Python, 29 stars,
  MIT, pushed 2026-11-04, ClawChat **Protocol v2 / WebSocket** peer client for
  Hermes Agent >=0.12, 55 `provides_tools` and 7 `provides_hooks` in
  `plugin.yaml`, six bundled `SKILL.md` cards, sole runtime dependency
  `websockets>=13,<16`) and `clawchat-plugin-install-cli` (TypeScript, npm
  installer targeting openclaw|hermes, canonical host for the `skills/` and
  `livewares/` trees pinned to `skills-vX.Y.Z` tags).
- Record the **protocol gap**: this project's `clawchat_transport.py` is local
  TCP + NDJSON and `docs/CLAWLING_INTEGRATION.md` describes a local GUI
  **v1 / HTTP `/v1/send`** channel; neither is an official v2 WebSocket client.
  `docs/CLAWCHAT_EVALUATION.md` evaluates same-name but different projects
  (Cowchat, an Electron front end, a P2P chat), not this organisation.
- Decision: **do not import the runtime** (needs a third-party server holding
  the wire contract, a resident WebSocket, a Hermes/OpenClaw host and npm;
  `--dangerously-force-unsafe-install` bypasses the host's install-time scan),
  which conflicts with the project's library-level no-service/no-DB/no-thread,
  no new schema or `coord-*` command, rule-recomputable, dry-run-by-default
  constraints. Only protocol ideas and engineering conventions are reusable:
  capability cards + generated manifest + guard tests, atomic writes, named
  refusals, profile isolation, prompt-injection/tool-grant boundaries,
  secret-output assertions, and "channel connected != host answered".
- Document a live misinformation sample: the official README says **53**
  tools, `docs/reference/tools.md` says **55**, and `plugin.yaml` actually
  declares **55** (`tools.md` itself names `plugin.yaml` authoritative).
  Prose counts are not evidence; declaration files are.
- Add `tests/test_clawchat_v2_survey.py` (8 tests / 41 subtests) guarding the
  fact baseline: both repos named, protocol gap stated, authoritative count and
  drift recorded, no integration claim slips in, reproducible `gh` commands and
  raw snapshot present, hard constraints and reusable ideas both present, and
  the legacy evaluation links to the new survey. Add that link at the top of
  `docs/CLAWCHAT_EVALUATION.md` without changing its original conclusions.
- Verification: full suite `1501 passed, 3 skipped, 855 subtests passed
  in 184.10s` (`PYTEST_EXIT=0`, `CODEBUDDY_SAFE_DELETE_ENABLED=0`, one clean
  run with the version bumped BEFORE starting pytest). Targeted
  `tests/test_clawchat_v2_survey.py`: `8 passed, 41 subtests`. No runtime code,
  schema, command surface or dependency changed; `coord-skill-manifest`
  remains `in_sync=true`.

## 0.6.25 — 暴露 compose，补 UIA 转写并列第二判定源

- Expose the adapter's existing `compose` mode as `aep coord-uia compose`:
  Electron clients reject UIA `ValuePattern.SetValue` because it does not fire
  an input event; the measured path is clipboard paste + OCR read-back.
  `WRITING_UIA_ACTIONS` now guards both `deliver` and `compose` with the same
  `--event-id` and "event id must be inside the message body" checks.
- Add `coordination/uia_transcript_verdict.py`: an INDEPENDENT post-send
  verdict from a read-only UIA transcript capture. It splits conversation from
  composer at the last line holding the profile's exact `composer_hint`, then
  requires the event id above the boundary and absent below it. A missing hint
  is `NO_COMPOSER_BOUNDARY` / `verified=None`, never a guessed line count.
- Wire it into `delivery_preflight.postflight()` as a SECOND source beside the
  four existing OCR checks: `--transcript-file`, `--event-id`, `--probe`,
  `--composer-hint` produce `transcript_verdict`, `sources_in_conflict` and
  `conflict_note`. The primary `verified`, `REQUIRED_SEND_CHECKS` and
  `advisory_only` are unchanged; disagreement is reported, never resolved in
  favour of delivery. commander's live path was not touched.
- Real-machine evidence (2026-11-06, ChatGPT, event
  `20261106T065238959490Z-9fd49a50`): compose receipt said
  `task_delivered=false` with three OCR checks failed, while a read-only UIA
  capture held the event id and the agent had begun a read-only audit.
  Recomputation: primary `false`, second source `true`,
  `sources_in_conflict=true`, `OCR_BAND_FALSE_NEGATIVE_SUSPECTED`.
  `task_delivered` is therefore unreliable in BOTH directions.
- Regenerate `docs/coordination/skill-manifest.json` and `SKILL.md` after the
  CLI change (digest updated, command count stays 91 / documented 27).
  Update the `aep-delivery-preflight` card, `skills/README.md`,
  `docs/DESKTOP_DELIVERY_PREFLIGHT.zh-CN.md` (new section 7) and the capability
  card guard tests.
- Verification: full suite `1493 passed, 3 skipped, 814 subtests passed
  in 152.89s` (`PYTEST_EXIT=0`, `CODEBUDDY_SAFE_DELETE_ENABLED=0`). Targeted
  `tests/test_uia_transcript_verdict.py tests/test_delivery_preflight.py
  tests/test_capability_cards.py tests/test_skill_manifest.py`:
  `83 passed, 218 subtests`. Two earlier full runs each had one environment-only
  failure: a version-import race (the release bump landed while pytest was
  collecting) and a known flaky `test_federation_a2a` dead-peer timing case
  (targeted rerun 3/3 green, no federation file changed). Neither test was
  modified. No new `coord-*` command, no new schema, no second scheduler,
  no change to `_dispatch` or the OCR band formula.

## 0.6.24 — 桌面投递：先补确定性预检，不急着改活路径

- Answered "how to improve desktop delivery" by measuring two hard gaps instead
  of adding another sender. (1) No component answers, before any input, "can
  this be sent, by which route, and what is missing": `desktop-preflight.ps1`
  only checks registration/window count, `probe_uia.ps1` only answers whether a
  tree is readable, the `observe` receipt has the right fields but
  `commander._uia_observe()` is dead code, and `input_routing.delivery_verdict()`
  is used only by offline `coord-route` replay. (2) `action_verification`,
  `from_send_report()` and `provider_readback()` have no consumer in the live
  path: `commander._dispatch` reads `task_delivered` as a boolean, which is how
  a side-panel editor once reported `task_delivered=true` without a closed loop.
- **New `coordination/delivery_preflight.py`**: a purely read-only preflight
  plus an advisory post-send recomputation. It reads four existing on-disk
  facts (`ui_profiles/<agent>.json`, `clients/<agent>.json`,
  `uia_receipts/last-<agent>.json`, `desktop_health.json`), feeds the EXISTING
  `input_routing.delivery_verdict()` (no second decision rule), and reports
  `readiness`, `route` (`uia`/`ocr`), named `missing` gates and `warnings`.
  Because a preflight has never typed anything, `needs_verification` stays true
  and the honest best case is `send-after-verification` / `READY_UNVERIFIED`,
  never a plain "send". Fail-closed gates: `PROFILE_MISSING`, `OBSERVE_MISSING`,
  `CAPTURE_ONLY_RECEIPT`, `TRANSCRIPT_UNREADABLE`, `SESSION_MARKER_NOT_SEEN`,
  `INPUT_NOT_FOUND`, `INPUT_REGION_MISSING`, `ACTIVITY_UNKNOWN`, `ACTIVITY_BUSY`,
  `WINDOW_ENUMERATION_DEGRADED`.
- `postflight()` recomputes a send receipt with
  `action_verification.from_send_report()` + `verdict(required=the four declared
  checks)`, returning `verified` (True/False/None), `missing`, `failed` and
  `declared_task_delivered`. It is **ADVISORY ONLY** (`advisory_only=true`,
  note states commander still reads the boolean). Switching the live path over
  needs a real-machine measurement and is deliberately left for P2.
- **Read-only drill on the real coordination root (no typing, no files written)**:
  5 profiles scanned. `chatgpt` -> `uia` / `READY_UNVERIFIED` / no missing;
  `qoder` and `qoder_cn` -> `DEFERRED` / `CAPTURE_ONLY_RECEIPT` (their `last-*`
  files are capture receipts, not preflight evidence, even though both had
  successful same-day deliveries); `codebuddy_cn` -> `ocr` / `DEFERRED` /
  `TRANSCRIPT_UNREADABLE`, `INPUT_NOT_FOUND`, `INPUT_REGION_MISSING`,
  `ACTIVITY_UNKNOWN`; `workbuddy3` -> `ocr` / `DEFERRED` /
  `SESSION_MARKER_NOT_SEEN`, `INPUT_NOT_FOUND`, `INPUT_REGION_MISSING`,
  `ACTIVITY_UNKNOWN`. All hard boundaries 0/false.
- **Postflight on the real `AEP-INTERJECT-20261105-04-qoder.json`**: the receipt
  declares `task_delivered=true` but carries none of the four
  `SEND_REPORT_CHECKS` fields, so the recomputation returns `verified=None`
  (`MISSING_CHECK`, 0 checks, all four missing). A boolean is not evidence;
  this also shows why a live-path switch would currently stall historical
  orders as `unknown` instead of proving anything.
- Fixed the `legion_announce.plan()` self-dispatch defect reported in the
  previous turn: dynamically discovered and explicitly supplied target lists
  now exclude the announcer (`coord-send` rejects `sender == receiver`), with a
  test for both paths and an updated command note.
- Added `skills/aep-delivery-preflight/SKILL.md`,
  `docs/DESKTOP_DELIVERY_PREFLIGHT.zh-CN.md` (two gaps, phased P0-P4 route,
  explicit non-goals), `tests/test_delivery_preflight.py`, plus README and
  capability-card guard updates. No new `coord-*` command, no new schema, no
  CLI change, no manifest drift.
- **Explicitly NOT done**: no `coord-uia deliver` / `compose` /
  `--urgent-interject` / `coord-commander tick`; no typing, focusing, pasting,
  clicking or external adapter run; `commander._dispatch` verdict unchanged;
  `_uia_observe()` not wired in; no UIPI / integrity-level auto-decision; no
  untested `interject_after_send` for `codebuddy_cn` / `workbuddy3` / `chatgpt`;
  no OS task, no resident process, no credit/quota tracking, no 7x24 promise.
- Verification: full suite `1470 passed, 3 skipped, 798 subtests passed in 171.15s`
  (`PYTEST_EXIT=0`, with `CODEBUDDY_SAFE_DELETE_ENABLED=0`). Targeted
  `tests/test_delivery_preflight.py tests/test_legion_announce.py
  tests/test_capability_cards.py tests/test_skill_manifest.py`
  `72 passed, 222 subtests`. `coord-skill-manifest check` in sync;
  `git diff --check` clean.

## 0.6.23 — 查看协作区通报后的开发完善

- **Read the coordination announcement, then fix what it exposed.** Agent `hal`
  published an all-team audit notice (2026-11-05 17:12) and left uncommitted
  closeout work. This release integrates that work and finishes the gaps.
- **Fixed a live command-surface drift.** hal registered `coord-loop-verdict` and
  `coord-relay-drill` in `cli.py` but did not regenerate the committed manifest:
  `coord-skill-manifest check` reported `DIGEST_MISMATCH` / `SKILL_STALE` and four
  guard tests went red (`89 != 91`). Ran `aep coord-skill-manifest write`
  (count 89 -> 91, documented 25 -> 27, digest now in sync) and updated the two
  hardcoded counts in
  `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md`.
- **Corrected the CRLF "blocker" instead of acting on it.** hal's audit claimed
  repo-wide CRLF pollution and asked for `git add --renormalize .`. Measured on
  the Windows host: `git ls-files --eol` shows `i/lf` in the index for every
  sampled file (working tree `w/crlf` is just `core.autocrlf=true`), and
  `git diff --check` is clean. Running renormalize would have manufactured a
  huge meaningless diff. No renormalize was performed. hal's `.gitattributes`
  (LF for text, CRLF for `.ps1`, binary declarations) is kept and integrated.
- **Cleared a stale git lock.** `.git/index.lock` was a 0-byte file created at
  16:51 while every `git.exe` process on the machine had started on 10-31 or
  11-04; `git add` failed with "Another git process seems to be running".
  Confirmed 0 bytes + no matching recent process, removed it, and verified
  `git add` works again.
- **Applied the two audit suggestions that were real.** `loop_verdict.check()`
  used substring matching for the evidence digest; it now requires an explicit
  `analysis_sha256=<64hex>` declaration in both the receipt reply and the
  sender reply, so a digest merely quoted in prose cannot satisfy the loop.
  Added a test for that case plus a sender/target-both-omitted inference test.
  The third suggestion (expose `fresh_online` on the CLI) was **disproved by a
  live run**: `aep coord-relay-drill` dry-run already returns `fresh_online`,
  `blocked`, `applied` and `run_complete`; no CLI change, no new manifest drift.
- **New `coordination/legion_announce.py`**: turns the manual 14-step
  announcement into a one-shot, read-only-by-default capability. It fixes the
  three measured traps -- `coord-chat-publish` defaults to `room=workspace`
  (only `agent-legion` reaches the shared timeline); `coord-chat-read --limit N`
  walks forward from the cursor and shows the OLDEST events (a fresh notice
  looks unpublished); `command_memory.announce()` has a hardcoded body and a
  hardcoded 7-agent list. `--apply` appends exactly ONE
  `conversation_journal` event with `room=agent-legion`, `actor=source`,
  `kind=message`; the receipt states `DEPOSITED` (not delivery), both read
  traps, and the dynamically discovered mailbox targets with ready-to-run
  `coord-send --mailbox-only` commands. It deliberately does NOT write mailbox
  messages (that format belongs to `coord-send`) and adds no `coord-*` command,
  no schema, no desktop input, no process. Ships with
  `scripts/announce-to-legion.ps1`, `skills/aep-legion-announce/SKILL.md`,
  `docs/LEGION_ANNOUNCE.zh-CN.md` and `tests/test_legion_announce.py`.
- **Integrated hal's closeout work**: the `cli.py` command registration,
  `.gitattributes`, `docs/AUDIT_v0.6.22_hal.md` and
  `docs/v0.6.22_CLOSEOUT_HAL.md` are committed as historical records. The
  "CRLF blocking" checkbox in that report is explicitly answered above.
- Verification: full suite `1452 passed, 3 skipped, 753 subtests passed in 143.05s`
  (`PYTEST_EXIT=0`, with `CODEBUDDY_SAFE_DELETE_ENABLED=0`). Targeted
  `tests/test_legion_announce.py tests/test_capability_cards.py
  tests/test_relay_loop.py tests/test_skill_manifest.py`
  `70 passed, 211 subtests`. Real coordination root read-only preview:
  `applied=false`, `room=agent-legion`, `writes_performed=0`,
  `verdict=NOT_DEPOSITED`, 14 mailbox targets discovered, all hard boundaries
  0/false, zero new runtime files. `git diff --check` clean;
  `coord-skill-manifest check` in sync.
- Still not done: no real in-turn multi-agent mutual dispatch (fresh online
  evidence remains 0), no desktop wake/interject from this release, no unified
  broadcast CLI command (deliberately no new command surface), no credit/quota
  tracking, no 7x24 unattended promise.

## 0.6.22 — 操作拟真度：在线 Agent 依次互测的可判定完成条件

- **Scope correction (operator, 2026-11-05)**. "Saving credits" was only
  background context: it is **not** a project goal, needs no evidence from this
  project, and is not an acceptance target. Credit burn comes from agent-side
  stalls, dawdling and low smoothness, i.e. usage-side cost. The project does not track
  credits, quotas, token usage, rate limits, reset intervals or cost.
  Accordingly `docs/COORDINATOR_VISION_EVIDENCE.zh-CN.md` section 3.1 and its
  P1 "per-agent quota ledger" are **retired** (not disproved, out of scope), and
  `docs/COORDINATOR_TICK.zh-CN.md` no longer lists P1 as a debt. "Claims need
  evidence" still applies to loop verdicts, source verification and bad
  intelligence; it simply does not apply to this out-of-scope proposition.
- The real goal is **operational fidelity**: hands and feet carrying out
  dispatch, delegation, wake, interject, polling, team-wide notice, return-sheet
  chasing and follow-through smoothly and quickly, at the coherence of a human
  engineer operating in the room. This is a quality target for operations, not
  a claim that the project has replaced a human engineer (that identity claim
  remains rejected by the v0.6.20 baseline).
- **New completion criterion (operator)**: online agents use this project to
  dispatch to each other **in turn**, return an evidence-backed summary, and the
  run counts as finished only after every agent has passed. Recomputable form:
  fresh self-reported presence for every participant; a directed cycle where
  each agent sends once and receives once; one `event_id` bound to analysis +
  SHA-256 + sender reply per leg; `run_complete=true` only when **all** legs are
  `VERIFIED`.
- `coordination/loop_verdict.py`: the first function in `src` able to answer
  "is this loop VERIFIED?". Previously the only producer of `RESULT_VERIFIED`
  was `dual_channel.WakeState`, with no caller in `src` (it required the caller
  to pass `result_verified=True`). This module recomputes the three-way evidence
  already required by `EVIDENCE_BACKED_AGENT_HANDOFF`: receipt `AGENT_ACK` +
  `agent_accepted` + target match; artifact SHA-256 **recomputed from the stored
  analysis text**; sender `<event_id>-reply.json` and the receipt reply carrying
  the same digest. Otherwise `NOT_VERIFIED` with a named reason. Read-only,
  model-free, process-free.
- `coordination/relay_drill.py`: one-shot in-turn orchestration. `fresh_online()`
  accepts only `presence.effective(row)=="online"` (never the stored `state`
  field); builds a directed cycle; default dry-run reports the plan plus
  `NEED_AT_LEAST_TWO_ONLINE_AGENTS` and per-agent self-signalling instructions;
  `--apply` calls the existing `team_dispatch.create` once per leg and saves the
  plan. A repeated `--apply` replays the saved plan with `writes_performed=0`
  instead of minting new event ids (duplicate dispatch guard); `--fresh-plan` is
  the only explicit restart. `run_complete` is computed by re-running
  `loop_verdict.check` for every leg. It never signals presence for a peer,
  never fabricates an ACK and never touches a desktop window.
- Four distinct meanings of "online" are documented and measured separately:
  file says `online` (4), fresh presence evidence (**0**), OS process with a
  main window (6: ChatGPT 34244, CodeBuddy CN 43924, Qoder 75180, Qoder CN
  118632, WorkBuddy 93060, WorkBuddyAI 54400), window actually drivable
  (only qoder/qoder_cn had same-day delivery/interject evidence). Read-only
  probe: all 4 presence rows were `stale`; a real
  `team_dispatch.create(sender=workbuddyai, to=qoder_cn)` was refused with
  `SENDER_NOT_ONLINE`; inbox stayed at 27 files. The executor was
  `High Mandatory Level` / administrator, so UIPI was not the blocker — the
  protocol gate was. Presence must be self-reported by each agent
  (`scripts/join-agent.ps1`); a coordinator writing `online` for peers would be
  rehearsing with itself.
- Added `docs/OPERATIONAL_FIDELITY_AND_RELAY_DRILL.zh-CN.md` (scope correction,
  four-layer online table, measured blocker, real-machine SOP, explicit
  "not finished" list) and `skills/aep-relay-drill/SKILL.md` (cli,
  `model_required: false`, six sections + receipt verdict table). Updated
  `skills/README.md`, the capability-card guard, and the retired 3.1/P1 wording
  in the vision baseline and P0 boundary doc. Historical Release notes for
  v0.6.20/v0.6.21 were left untouched on purpose.
- **The real-machine in-turn mutual test is NOT done**: fresh online evidence is
  0, the dispatch was refused, no message was sent, no desktop window was
  touched, no presence or ACK was written on an agent's behalf. A read-only
  `coord-uia observe` returned no determinable session-marker result, so no
  delivery was attempted rather than risking the wrong chat.
- Verification: full suite `1438 passed, 3 skipped, 716 subtests passed in 158.91s`
  (`PYTEST_EXIT=0`, with `CODEBUDDY_SAFE_DELETE_ENABLED=0`); version trio synced to
  0.6.22; `schemas/` still 7 files and the generated skill manifest unchanged.
  Targeted `tests/test_relay_loop.py tests/test_capability_cards.py`
  `29 passed, 174 subtests`. Real coordination root read-only preview:
  `fresh_online=[]`, `blocked=NEED_AT_LEAST_TWO_ONLINE_AGENTS`, `legs=[]`,
  `writes_performed=0`, `run_complete=false`, all hard boundaries 0/false, and
  no new runtime files.

## 0.6.21 — 居中协调一拍：把三条既有单步接起来

- P0 of `docs/COORDINATOR_VISION_EVIDENCE.zh-CN.md` is implemented as a thin
  wiring layer `coordination/coordinator_tick.py`. It is **not** a scheduler:
  three bounded single-step chains already existed but never called each other —
  `campaign_tick.tick()` (presence reconcile, delegation mailbox, journal
  ingestion, `campaign_cycle.reconcile` deadlines/rescue),
  `mission_pulse.pulse(apply=True)` (persisted ready stages -> `DEPOSITED`), and
  `federation/supervisor.step()` (settle -> alert -> `engine.tick` -> scope lease
  -> `commander.tick`). This release only calls them in a fixed order and returns
  one unified receipt. No existing signature changed; no new schema; no new
  `coord-*` command surface; no mission file rewrite.
- Two hard safety properties. (1) **Exactly one dispatch path**, chosen before
  anything is sent: the DAG path when `--kernel-root` + `--workspace` +
  `--agents` are all present, otherwise plain `commander.tick`. Because
  `supervisor.step()` already calls `commander.tick()` internally, calling both
  would be a duplicate delivery. (2) **No fallback**: a failed federation step
  may already have sent, so the receipt keeps `dispatch_path="federation_step"`
  and records `status="failed"` instead of retrying through `commander.tick`.
  A missing DAG context is reported in `skipped[]` as
  `FEDERATION_CONTEXT_MISSING`, never as a step that ran.
- Fail-closed ordering: `campaign_tick.tick` -> `mission_pulse.pulse(apply=True)`
  -> dispatch. A settlement or mission failure sets `halted=SETTLE_FAILED` /
  `MISSION_FAILED` and returns before anything further is queued or sent.
- Default is read-only dry-run: `preview` reports mission scan/candidates/
  verified/rejected, campaign missions, presence strength, commander orders and
  `next_due_at` (sourced from the existing `campaign_tick.next_due`, not
  recomputed here); a broken read-only source is reported as `unavailable`
  rather than guessed around. `plan` lists the existing callables. `--apply` is
  the only write path. A one-shot ASCII trigger script
  `scripts/run-coordinator-tick.ps1` never defaults to `--apply`, has no loop or
  sleep, and registers no OS task.
- Receipt hard fields stay `models_loaded=0`, `processes_started=0`,
  `ui_touched=false`, `deployment_performed=false`,
  `system_tasks_registered=false`. `DEPOSITED` is queuing, not delivery; only
  `VERIFIED` closes a task.
- Added `skills/aep-coordinator-tick/SKILL.md` (cli, `model_required: false`,
  six sections + receipt verdict table) and `docs/COORDINATOR_TICK.zh-CN.md`;
  updated `skills/README.md`, the `tests/test_capability_cards.py` guard and the
  P0 row of the vision baseline. P1-P4 remain undone: no per-agent quota ledger,
  no claim-to-evidence verification, no MCP/A2A external interface, no artifact
  verification wiring or cross-restart recovery. No external runtime (Temporal,
  Postgres, LiteLLM Proxy) was introduced, and no OS task was registered.
- Verification: full suite `1423 passed, 3 skipped, 663 subtests passed in 207.47s`
  (`PYTEST_EXIT=0`, with `CODEBUDDY_SAFE_DELETE_ENABLED=0`); version trio synced to
  0.6.21; `schemas/` still 7 files and the generated skill manifest unchanged.
  Targeted `tests/test_coordinator_tick.py tests/test_capability_cards.py`
  `30 passed, 160 subtests`. A read-only preview against the real coordination
  root reported `scanned=1 / rejected=1`, four `stale` agents, 20 orders and an
  overdue `next_due_at=2026-10-29T13:52:26.975278+00:00`, with
  `writes_performed=0` and no new runtime files. A temporary sandbox `--apply`
  produced exactly one `DEPOSITED` order and a replay returned `ALREADY_QUEUED`
  with one order file; desktop dispatch was isolated with a mock so the sandbox
  never typed into a real client.

## 0.6.20 — 居中协调愿景的事实基线：先证伪，再立项

- Documentation-only release. `docs/COORDINATOR_VISION_EVIDENCE.zh-CN.md` records the
  evidence baseline for a central long-running coordinator: eight assertions extracted from
  the operator's vision, each tagged with its current evidence state, plus a three-state
  capability inventory (proven with code + consumer + tests / code without a consumer /
  completely absent / docs only). No runtime code changed.
- Three assertions are explicitly falsified rather than adopted. "Saves credits": there is
  no per-agent quota, usage, reset-interval or cost data anywhere in the codebase —
  `legion_ledger.py` is contribution scoring whose comments say "not transferable credits"
  and "grants no operational authority", the CLI budget is a single-round competition
  budget, `volley_plan.plan()` is `PROPOSAL_ONLY_NOT_AUTHORIZED`, and CHANGELOG already
  states there is no quota scheduling. "Avoids groupthink": `THREAT_FIELDS`,
  `quorum.evaluate()` and `joint_attack` exist but are not wired into dispatch, and
  `governance_event()` only checks field presence plus a `confidence` enum. "Replaces a
  human engineer" contradicts the v0.6.19 boundary: no OS task registration, no resident
  process, no cross-restart recovery, `VERIFIED`-only closure, `reviewer != author`.
- A live counterexample for "source count != independent evidence count" is recorded: a
  Chinese tech blog defines MCP as "Multi-agent Coordination Protocol" with task auctions,
  blockchain contribution records and PBFT consensus, while the official
  `modelcontextprotocol.io` (spec 2026-07-28) defines it as Model Context Protocol, a
  standard connecting AI applications to external systems (tools, resources, prompts).
  The blog is cited only as a counterexample, never as a fact source.
- Open-source admission is checked against official sources only: MCP (above), A2A
  (Agent2Agent, donated by Google to the Linux Foundation, Apache-2.0; officially not an
  agent dev kit, not a sub-agent/tool-call protocol, not a messaging app, and no durable
  orchestration / quota / evidence verification), Temporal self-hosting (Temporal Service +
  persistence + Workers; `temporal server start-dev` is still a resident service), and
  LiteLLM Proxy budgets (`max_budget`, `budget_duration`, `budget_limits`,
  `model_max_budget`, `tpm_limit`, `rpm_limit`, `max_parallel_requests`, `spend`,
  `budget_reset_at`; official text: "Budgets require a database" and "none of them cap
  anything on a DB-less deployment", with a server-side reset scheduler). Conclusion:
  borrow protocol and field semantics only. Four hard gates reject any resident service,
  database, background thread, second envelope schema, new `coord-*` command surface, or
  probabilistic judging; OS triggers stay with the operator.
- Five phases, each with a recomputable acceptance criterion: P0 one-shot
  `coordinator_tick` wiring existing single steps (never a second scheduler), P1 per-agent
  quota ledger that reports `NO_QUOTA_DATA` instead of guessing, P2 claim-to-evidence
  binding + common-source dedup + `quorum` wired into dispatch, P3 optional MCP tools /
  A2A Agent Card as external interface only (existing desktop adapters untouched), P4
  `artifact_manifest.verify` wiring, notification tiers, cross-restart recovery and a
  persistent scheduling cursor. Closure still requires `VERIFIED`.
- Explicitly not claimed: replacing human engineers, 7x24 unattended delivery, or any
  measured credit saving.
- Verification: full suite `1406 passed, 3 skipped, 601 subtests passed in 175.70s`
  (`PYTEST_EXIT=0`, with `CODEBUDDY_SAFE_DELETE_ENABLED=0`); version trio synced to 0.6.20;
  `git diff --check` clean; `schemas/` still 7 files and the generated skill manifest unchanged.

## 0.6.19 — 长任务心跳接合：零模型、零显存、默认只读

- Two operator questions drove this release: whether a running LM Studio server still consumes
  local VRAM, and whether unattended long-running missions need a small model or a timed
  heartbeat to keep the commanding agent alive. Read-only measurements on this machine:
  `lms status` -> `Server: ON (port: 1234)`, `lms ps` -> `No models are currently loaded`,
  `nvidia-smi` -> RTX 3090 at `692 MiB / 24576 MiB` and `0%` GPU, `GET /v1/models` -> listing
  only. A running server is not a loaded model; the only path that loads weights is
  `insight_miner --propose`, forced to `--gpu off --ttl 60` with an exact `lms unload`.
  The server can be closed without affecting any default project capability.
- A heartbeat does not need a model. It answers deterministic, recomputable questions (lease
  expiry, `last_progress_at` vs `heartbeat_timeout=900`, terminal phase, ACK presence), and a
  probabilistic model has no "unknown" output and must not replace a fail-closed rule layer.
  The project already had model-free heartbeat machinery: `commander.tick()`,
  `federation/engine.tick()` (`_stalled()`), `commander.watch()`, `supervisor.serve()`,
  `campaign-watch.ps1`, and the OS-triggered `aep-supervisor.ps1` /
  `register-supervisor-task.ps1`. "The timer is not the judge" remains the standing rule.
- The actual break was elsewhere: `scripts/start-mission.ps1` writes `missions/M-*.json` and
  returns a `mission_id`, but `cli.py` has no `mission` subcommand, no runner consumes that id,
  `mission_supervisor.inspect()` only returns action suggestions, `mission_runtime.py`
  overwrites state in place, and `mission_graph.py` is a second unconsumed DAG schema.
  This release adds a bridge instead of a second scheduler.
- `coordination/mission_pulse.py`: a one-shot, socket-free, process-free, model-free pulse.
  `scan()` reads missions and reuses `mission_supervisor.inspect()` (no duplicated judgement);
  `gates()` hard-rejects `ACTION_NOT_ASSIGNABLE`, `NO_TARGET`, `INVALID_AGENT_NAME`,
  `UNKNOWN_AGENT`, `MISSION_PAST_DEADLINE`, `HUMAN_REQUIRED`, `WAITING_FOR_EVENT`,
  `TASK_TERMINAL`, `CLAIM_OWNER_MISMATCH`, `CLAIM_EXPIRED`, `ALREADY_QUEUED`; members are
  derived from `presence/agents/*.json` and `clients/*.json` filenames rather than a drifting
  hardcoded list; `verify()` recomputes the mission sha256, event id, every gate and the body
  before the single write path `queue_candidate()` calls `commander.submit_order()`.
  Only `assign` (a `ready` stage) can be queued; `observe` / `recovery_review` /
  `blocked_review` / `report_delivery` are report-only. `event_id_for()` hashes
  `(mission_id, stage_id, state, updated_at, goal)` into a stable `PULSE-...` id, so replaying
  an unchanged stage returns `ALREADY_QUEUED` instead of duplicating an order. Rejecting a
  stale candidate never permanently bans the file: the next external call rescans and produces
  a fresh id, but a rejected candidate can never be written.
- Default is read-only dry-run; only `--apply` queues, and it produces `state=DEPOSITED`
  orders. `commander.submit_order()` explicitly sends nothing until a `coord-commander tick`
  runs, so queuing is never delivery. The pulse report carries hard boundary fields
  `models_loaded=0`, `processes_started=0`, `ui_touched=false`,
  `deployment_performed=false`, `system_tasks_registered=false`; any true value is a violation.
  No new schema, no new `coord-*` command surface, no mission file rewrite.
- `scripts/run-mission-pulse.ps1` is a bounded one-shot trigger (ASCII, no loop, no sleep,
  no `--apply` by default). `scripts/register-mission-pulse-task.ps1` is dry-run by default and
  only calls `Register-ScheduledTask` when an operator passes `-Register` explicitly; it uses
  `MultipleInstances=IgnoreNew` and a 5-minute `ExecutionTimeLimit`. No task was registered in
  this release and no resident process was started: a resident process spawned from inside an
  agent dies with the tool-call job object, so OS-level triggers belong to the operator.
- `skills/aep-mission-pulse/SKILL.md` adds a `cli` / `model_required: false` capability card
  with the six-section format and a receipt-to-verdict table: `DEPOSITED` is queued, not
  delivered; only `VERIFIED` closes a task; a timer only triggers read-only commands.
  `skills/README.md` and `tests/test_capability_cards.py` were updated to guard the no-daemon
  boundary. `docs/LONGRUN_MISSION_PULSE.zh-CN.md` records the VRAM measurements, the existing
  heartbeat inventory, the mission break, the pipeline `scan() -> gates() -> verify() ->
  [--apply] submit_order() -> DEPOSITED`, and the automatic-boundary table.
  `docs/NOVICE_LONGRUN_WORKFLOW.zh-CN.md` gains a "v0.6.19 bridge, not proof of unattended
  delivery" section and keeps its original conclusion unchanged.
- Explicitly not done: no LM Studio/Ollama end-to-end inference run, no OS task registration,
  no resident watcher, no persistent scheduling cursor, no cross-restart recovery drill, no
  unified artifact verifier, no multi-day budget/quota scheduling, no notification policy,
  and no promise of 7x24 unattended delivery.
- Verification: `tests/test_mission_pulse.py` and `tests/test_capability_cards.py`
  `37 passed, 129 subtests`; full suite run twice with identical results,
  `1406 passed, 3 skipped, 601 subtests passed` (163.74s and 171.47s, both `PYTEST_EXIT=0`).
  On this machine the full suite is run with
  `CODEBUDDY_SAFE_DELETE_ENABLED=0`: without it the host safe-delete shim blocks pytest's
  temp-directory garbage collection (`SAFE_DELETE_BULK_CONFIRM_REQUIRED`), the session is cut
  off before writing its summary (`PYTEST_EXIT=1`, no summary, one run also showed a stray
  `F` at 95% while another showed none). With the variable set the same suite is green with
  exit code 0. This is a host shim conflict, not a code regression. A read-only preview
  against the real coordination root rejected historical missions with
  `MISSION_PAST_DEADLINE` and wrote nothing; a temporary sandbox `--apply` produced exactly
  one `DEPOSITED` order and a replay returned `ALREADY_QUEUED`; the registration script
  dry-run printed `system_changed: false`.

## 0.6.18 — 新 Agent 调度入口：接入、认领、派工、回执判定

- v0.6.17 built the weak-agent card specification but left an entry gap: a freshly joined
  agent asked to "start dispatching" had to synthesise steps from four separate documents,
  and the older `aep-agent-onboarding` card is prose without a receipt-to-verdict table.
  This release adds `skills/aep-start-dispatch/SKILL.md`, a `file-only` entry card that turns
  "join -> read context -> claim -> dispatch -> check receipts -> close" into numbered steps
  plus a lookup table. No runtime code changes.
- Two paths by capability: a file-only agent writes one
  `coordination/delegation/inbox/<id>.json` (with the exact id format, a timezone-bearing
  `reply_due_at` under 3 hours, and `allow_new_session: false`) and may only claim "queued";
  a CLI agent runs `aep join`, the read-only `coord-status` / `coord-digest` / `inspect` /
  `kernel-continuation-plan` set, `coord-claim`, a `coord-dispatch` or `coord-wake --dry-run`
  preview, then `coord-delivery-status` and `coord-task-state`. `coord-assign` and `coord-send`
  are irreversible and must be previewed first.
- The card states four traps explicitly: agent names must be looked up in `coord-status`
  (`valid_agent()` checks characters only, so an unknown `--to` silently creates an unread
  mailbox); `WAKE_QUEUED_UNVERIFIED` / `RELAY_QUEUED_UNVERIFIED` / `MAILBOX_ONLY` / `REJECTED`
  and `DEPOSITED` / `WINDOW_FOUND` / `INPUT_SUBMITTED` / `MESSAGE_VISIBLE` are not acceptance
  and only `VERIFIED` closes a task; no new sessions, no stale wake consumption, no channel
  switching on a busy target; and no promise of unattended multi-day runs, which
  `docs/NOVICE_LONGRUN_WORKFLOW.zh-CN.md` still lists as incomplete.
- `tests/test_capability_cards.py` had a false positive: its command-name regex treated the
  global flag `--coord-root` as a command, so the new card failed the guard. The fix tightens
  rather than relaxes it: the regex now matches command positions only, and a new test reads
  `global_arguments` from the generated `skill-manifest.json` and validates every global flag
  used in a card. The file-only check now iterates all `file-only` cards and asserts at least two.
- Verification: `tests/test_capability_cards.py` `12 passed, 71 subtests`; the three new test
  files `51 passed, 83 subtests`; full suite `1381 passed, 3 skipped, 543 subtests`.
  `aep` was run read-only (`coord-status`) and confirmed to resolve to this repository's
  source at the matching version.

## 0.6.17 — 自动发现与自动审计：默认纯规则，模型随用随走

- The project had evidence streams but no consumer: roughly 16 recorded facts sat on disk while
  `coordination/improvement_events/` and `improvements/` were both empty. This release adds an
  offline, read-only miner that turns those facts into recomputable leads and feeds verified ones
  into the existing `improvement.ingest()` evidence journal. No new audit schema, no new command surface.
- `insight_miner.py` ships four deterministic rules (`unclassified_failure`,
  `repeated_failure_signature`, `unverified_overlay`, `failed_trajectory_step`). `scan()` always
  reports per-source `scanned` counts and per-rule `measurements`, so a broken scanner, a clean
  machine and an unmet threshold cannot produce the same output. `verify()` rereads the evidence
  and recomputes sha256, count, scanned, key and rule; any drift rejects the finding.
- The automatic boundary stops at `PROPOSED`: no source edits, no promotion, no commit/push/deploy.
  `severity` is always `lead` (an escalation is rejected), `deployment_performed` is always false,
  and `advance`/`validate` remain the job of an independent reviewer with a claim token and a rollback point.
  "Automatic" means no human has to pose the question or make the judgement, not that a daemon exists:
  there is deliberately no resident watcher.
- Append-only evidence is snapshotted before it is frozen. Freezing a live `overlay_audit.jsonl`
  would make every later `improvement.advance()` fail with `frozen evidence changed` forever;
  a later source drift now reports `evidence-drift-since-snapshot` instead of silently redefining a proposal.
- The local model is optional and absent by default. The rule layer is socket-free (AST-guarded,
  including `ImportFrom.names` and a non-vacuous scan assertion); the proposer is imported only
  with `--propose`. `insight_proposer.py` supports both LM Studio (`/v1/chat/completions`) and
  Ollama (`/api/chat`), sees only `rule/count/scanned/summary`, and may emit only
  `title/hypothesis/checks` under a strict allowlist. Abstention is a valid answer; a dead model
  costs the note, not the finding.
- `local_model_session.py` implements "use it and let it go": `lms load --ttl 60 --gpu off
  -c 2048 -y --identifier aep-insight` and an exact `lms unload aep-insight` in `finally`.
  No `server start`, no `--all`, no polling, no background thread. Backend offline degrades to
  the rule-only result. LM Studio end-to-end inference is NOT claimed as verified.
- `skills/README.md` defines the weak-agent card contract: six fixed sections, a
  receipt-to-verdict lookup table, `model_required: false`, and
  `min_agent_capability: file-only|cli|desktop-ui`. `aep-insight-loop` (cli) and
  `aep-desktop-wake` (file-only, dispatch by writing one JSON into the delegation inbox) let a
  weak agent reproduce tested abilities without reasoning. `tests/test_capability_cards.py` guards drift.
- `docs/DESKTOP_SEND_AND_URGENT_INTERJECT.zh-CN.md` is corrected: its old "see the interject control
  before sending" wording contradicted the measured Qoder 0.5.3 sequence and would mislead an agent
  following the card. Full boundary: `docs/AUTONOMOUS_INSIGHT_LOOP.zh-CN.md`.
- Verification: new tests `49 passed, 43 subtests`; full suite
  `1379 passed, 3 skipped, 503 subtests passed in 163.08s`.

## 0.6.16 — 插话控件是晚到，不是不存在

- 0.6.15 shipped a conclusion that was wrong, and this release records the
  correction rather than quietly replacing it: "Qoder has no interject channel"
  was measured by staging text with `ValuePattern.SetValue`, which updates the
  visual editor without firing the web app's input event. The client still
  believed its composer was empty, Enter was swallowed, nothing was queued, and
  the absent 插话 control was read as an absent capability. An operation failure
  recorded as a client property. The real sequence is paste -> force Enter once
  or twice -> the composer clears, 发送消息 becomes 停止生成 and 插话 appears ->
  click it. The control is not missing, it is late.
- The pre-send gate is gone. It required the interject control to be visible
  *before* typing, which on this client can never be true because the control is
  a product of the send. A gate that can never pass is not a safety property,
  it is a permanent outage; the only pre-condition now is that the client is
  busy. `Wait-InterjectControl` polls instead of looking once, which is exactly
  the mistake that produced the wrong conclusion.
- The delivery order is now send -> prove the send landed (composer cleared) ->
  promote -> read back. The old order read the transcript before proving the
  send, so on a busy client it spent its whole budget looking for a message that
  could not appear until after the promotion.
- The retry ladder presses Enter a second time before re-pasting, and the
  receipt names the rung that worked (`send_attempts`, `send_retry`).
- `interruption` (the run was killed) and `interject_promoted` (the queue was
  promoted) are separate fields. Writing the promotion into `interruption`
  recorded a success as damage, because the caller treats a true value as a
  failed send.
- `interject_evidence` gains `appears_after_send` and `profile_hints`, and
  `interrupt_only` no longer fires on a client that merely shows a stop button
  while the composer is empty. Both halves are required to proceed: the
  adapter's observation and a profile that declares `interject_after_send`. A
  profile whose hints are guesses still cannot get through, which is why
  `codebuddy_cn` keeps the strict gate until it is measured.
- Verified on both Qoder builds through the operator command, not a probe
  script. The strongest evidence is the model's own line on the international
  build: "AEP-INTERJECT-20261105-04 已收到，国际版插话路径验证通过", noting the
  original task had been delivered in the same turn -- so the queued message was
  read by the running turn, not appended after it.
- `deliver` now honours `maximize_window`. `AEP_MAXIMIZE_WINDOW` was read by
  capture and compose but not by deliver, which hardcoded `SW_RESTORE`; the
  international build's window had been left at 237x39 and restore kept it
  there. A profile declaration that only some code paths read is not a
  declaration.
- Delivery identification was rebuilt after a message went into ChatGPT's
  side-pane Markdown editor and reported `task_delivered=true` while destroying
  112 lines of a tracked file: candidates outside the window or taller than
  three windows are rejected and reported, the selection states which claim
  chose the survivor, and `task_delivered` needs the event id above the composer
  cut with a witness that is not an ancestor of the composer.
- Routing can now say "I don't know": `unknown` is a field instead of a
  clarification flag attached to a scenario, and `read_only_explicit` is kept
  apart from `read_only` so the fallback branch is not gated shut.
- The scheduler switches surface instead of asking. A consent prompt is a stop,
  and `EXECUTOR_TOO_LOW` -- a receipt that proves nothing was typed -- is the
  only case where switching needs no consent. An uncertain send never switches.
- The OCR relay confirms its own paste: it waits for the layout to settle
  instead of sampling once after 400ms, clears the selection with `VK_DELETE`
  instead of selecting, and probes with trailing Chinese characters the
  recogniser can actually read.
- The resident loop passes `--no-perceive` down and prints one JSON line per
  tick, so "healthy and quiet" and "stuck" no longer look the same.
- Wake ids are one vocabulary: `dispatch_gate` recognised only `EVT-` ids while
  `coord-send` passes the mailbox timestamp id, so every `--dispatch` order
  refused itself before a character was typed.
- One ISO parser. `fromisoformat` raises on a trailing `Z` in 3.10, and the
  convention had been hand-copied into seven places; CI had been red since
  2026-11-02 while the local run stayed green.
- Cost, stated rather than discovered: after a ValuePattern write the first
  composer wait runs to its full timeout, so a delivery takes about 26 seconds.
  Shortening it would press Enter on clients that are merely slow.

## 0.6.15 — The missing ACK stopped blocking; it did not stop being recorded

- "No ACK, no progress" was a gate with no exception, and the exceptions are
  ordinary: an adapter that cannot report an ACK at all, a session a person
  closed, a client that never renders the reply.  None of those mean the work is
  missing, and all of them pinned the task in `running` forever.  `step(...,
  ack_policy=)` now has two values.  `"record"` is the default: advance, and write
  the unacknowledged verdict into the completion receipt.  `"enforce"` is the
  0.6.14 behaviour and is kept so the relaxation itself can be measured.
- There is deliberately no third value expressed as a number of minutes.  A hold
  that turns into progress on a timer is not a judgement, which is why 0.6.13
  refused it; relaxing a rule has to mean changing the criterion, not adding an
  alarm clock to the old one.
- `_ack_blocks` used to return `None` for "may advance", collapsing three
  different facts -- the order was acknowledged, it was never sent, the adapter
  cannot report an ACK -- into one indistinguishable value.  Under `enforce` that
  cost nothing, because all three advance anyway.  Under `record` they all advance
  and the receipt is the only place the difference can live, so it now returns
  `{verdict, reason}` always and every completion carries `ack`.
- `ack.verdict == "hold"` on a `closed` row is the whole design: it advanced, and
  it says so.  A separate `released` bucket names the same tasks, because in
  `closed` a released completion and a clean one differ by one field.
- What was **not** relaxed: an `abandon` verdict still blocks (a signature is the
  opposite kind of evidence to a missing acknowledgement), and `match is False`
  still blocks (a contradicted artifact is evidence against the work, where a
  missing ACK is only absence of evidence about delivery).
- Cost, stated rather than discovered: under `record` there is no hold left, so
  `hold_alerts` emits nothing.  Visibility was traded for liveness.  Verified at
  the filesystem level, not just from `alerts.count`: the `record` workspace has
  no `coordination/messages/` directory at all, the `enforce` workspace has
  `messages/kernel/<id>.json`.
- The readback session guard is wired.  `_result_blocks` anchors on the order's
  `session_id` instead of comparing every line the agent ever wrote.  `observe`
  now reports `session_checked` / `session_unknown` / `session_reason`, and the
  completion receipt carries the first two, because otherwise "we wired it" and
  "we forgot" look identical from outside -- which is how 0.6.14 shipped the guard
  disconnected.
- Reversed: a path found only in another conversation is `None`/`foreign_session`,
  not `False`.  `False` means we have positive evidence the claim is wrong; a
  product in another window shows the product exists and what we lack is
  attribution.  Blocking on that stalls a task whose work may be done.  Same for a
  line carrying no `session_id`: it cannot verify anything, so it yields `None`
  rather than being compared and called agreement.
- Fixed while wiring it: when the anchored conversation contained an attributable
  line with no artifact (an ACK) and the artifact appeared only elsewhere, the
  verdict fell through to `no_result_in_transcript` and dropped the fact that the
  output *was* found, in another conversation.  Both are `None`; only one tells
  you to go read the other window.
- `engine.revive(root, state, task_id=, reason=, actor=)` reopens a task blocked by
  an abandonment, and `_reopen_dependents` reopens downstream tasks whose
  dependencies are all alive again -- otherwise reviving the upstream leaves a
  dependent `blocked` with a note saying "blocked by ['execute']" while `execute`
  is running, which is a record stating something untrue.  Only tasks carrying
  `blocked_by_deps` are reopened, so scope conflicts and refusals are untouched.
  Idempotent, and the abandonment record is kept alongside the revival rather than
  replaced by it.
- Fixed, and this one was worse than documented: a late ACK on an abandoned order
  used to overwrite `state` to `AGENT_ACK`, which made `ack_protocol.abandoned()`
  return `None` (it reads the state), which skipped the abandon branch and let
  `may_advance()` return `True` -- so **a human sign-off was silently revoked by a
  machine event, and the task then completed as `done`**.  Not "two records
  disagree"; the opposite of what `abandon` promises.  The reply is now kept in
  `late_acks` (idempotent by event id) while `state` stays `ABANDONED`, and
  `may_advance()` refuses to advance past a sign-off even when `accepted` is True.
- Regression: Windows 1058 passed, 3 skipped, 113 subtests; WSL 1011 passed, 50
  skipped.  Both collect 1061, and the +34 over 0.6.14's 1027 reconciles file by
  file.  Two tests were removed, both named in the release note as the ones whose
  semantics this version deliberately reversed; every other test file has zero
  deletions.

## 0.6.14 — After the receipt, look at the result

- The three previous versions closed "correct dispatch -> correct conversation ->
  correct receipt". This one closes the fourth segment: the receipt said the work
  was done, but nothing checked that the work exists.
  `assignment.complete_evidence()` still accepts an agent's own `phase=done`, so
  "done" remained only the agent's own statement. New `result_readback` module
  compares the two statements that already exist: what the agent **claims** in
  `coord-task-state` (`claim()`) and what the transcript shows it **said**
  (`observe()`).
- `match` is three-valued on purpose. `None` means "there was nothing in the
  conversation to compare against", and it is **not** `True`. An empty transcript
  is the normal outcome of a failed capture; reading that as agreement would turn
  readback into decoration.
- The artifact must be a **path**, not a word. `done` and `tests pass` leave
  nothing a second party can open, so they land in `unchecked` and judge to
  `None` -- neither pass nor fail.
- No new schema. `aep-readback-v1` is the receipt of the *transport ladder*: five
  states, two booleans, one string list. It has no field for "compared, and they
  disagree", and its `accepted()` is defined on `AGENT_ACK` -- the very claim this
  module exists to test. So the verdict carries **no `schema` key**, like
  `session_fingerprint.compare()`: it consumes receipts, it is not one.
- Wiring in `supervisor._settle()` blocks **only on a proven contradiction**
  (`match is False` -> `hold_result_mismatch`, task stays `running`). `None`
  completes the task and records `result.match = None` with the reason. Blocking
  on `None` would deadlock the DAG on the first agent that forgot to name a file.
- `hold_alerts` delivers an over-limit hold to the **existing** mailbox
  (`coordination/messages/<to>/<id>.json`, `kind = "warning"`) instead of a new
  channel, because `coord-send` already writes that path and `kind` already has
  `warning`. The recipient is the order's own `sender`: who dispatched the work is
  a recorded fact, while `"operator"` is a mailbox nobody promised to read.
- Alert idempotency needs no ledger. The message id derives from the hold's
  identity (`task|event_id|sent_at`), so the mailbox file **is** the durable mark:
  a second tick computes the same id, finds the file and stays silent.
- `step(..., hold_limit_seconds=3600)` now defaults to a number instead of
  `None`. This is **policy, not measurement** -- nothing in the code derives it.
  `None` still restores the 0.6.13 behaviour.
- Fixed: orders with no `session_id` were reported as `foreign_session`. 6 of the
  24 real orders in `coordination/commander/inbox` have no `session_id`, so their
  verdict was unreachable while the reason claimed knowledge we do not have. New
  reason `session_unknown`.
- Fixed: `commander.tick`'s skip list omitted `ABANDONED`, so an abandoned order
  past `expires_at` was rewritten to `FAILED`/`EXPIRED` -- the signature stayed but
  the state stopped saying so, and a human decision silently became an automatic
  failure. Verified by reverting the fix and watching the test report
  `'FAILED' != 'ABANDONED'`.
- Known, documented, not fixed: `engine.tick` can hand off between steps and mint
  a second never-sent order, after which the hold legitimately disappears -- so
  "no ACK, no progress" is bypassable by one handoff. The readback session guard is
  not wired (`session_checked` honestly reports `False`). `ack_tracker` was
  investigated (`docs/ACK_TRACKER_MERGE_20261101.zh-CN.md`) and **not** merged.

## 0.6.13 — Give the wait an exit, and never give progress a timer

- Fixed the defect 0.6.10 shipped and documented: `hold_unacked` had no ceiling,
  so an agent that never ACKs pinned a task in `running` forever with nothing in
  the receipt but the word `hold_unacked`. In unattended operation that is a
  silent deadlock, not caution.
- The obvious fix -- treat a timeout as a failure and hand the work to someone
  else -- was rejected, because it deletes the guarantee: "no ACK, no progress"
  becomes "no ACK, progress after N minutes", a schedule instead of a judgement.
  Re-sending is worse still, since it assumes the first delivery did not arrive,
  which is exactly what `SUBMISSION_UNCONFIRMED` says we do not know.
- Holds are now visible. Each `held` row carries `unacked_for_seconds`, `sent_at`,
  `limit_seconds` and `over_limit`, from a new `step(..., hold_limit_seconds=)`.
  Crossing the limit **changes nothing except that someone is told**: the task
  stays `running` and `closed` stays empty, asserted by
  `test_crossing_the_hold_limit_reports_it_without_advancing`. `sent_at` comes
  from the verdict rather than a second read of the order, because two reads
  eventually disagree and then nothing can settle which is right.
- Ending the wait now costs a signature: `aep coord-ack --order-id <id> --abandon
  --by <name> --reason <text>`, both required. Its consequence is `blocked`,
  never `done` -- a task marked finished because an operator got tired of waiting
  is the failure this protocol exists to prevent. It does not go through
  `fail_task`: that asks "who takes over next", and re-delivery is the one action
  an abandonment exists to rule out. Abandoning an acknowledged order is refused,
  and abandoning twice is idempotent with the **first** signature kept, because
  the first is the decision and the second is a retry.
- New `engine.abandon()` and `commander.abandon()`; `ack_protocol` gains a fifth
  `state`, `abandoned`, plus `abandoned()` and `sent_at` on the verdict.
- Defect found by running the new command against a real order, and fixed in the
  same release: abandoning overwrote `state` with `ABANDONED`, so an order whose
  `MESSAGE_VISIBLE` existed only in `state` and not in `attempts` reported
  `sent: false, delivery: "none"` -- the sign-off had un-sent the message. The
  prior state is now kept in `state_before_abandon` and `delivery()` reads it. An
  action that erases a fact is worse than no action; this is the same class of
  error as 0.6.11, introduced by me in the same release that fixed it.
- Not done: the limit is a report, not a policy -- nothing delivers `over_limit`
  anywhere, and `held` only exists in `step()`'s return value, so 7x24 operation
  needs someone reading it; an abandoned task cannot be reopened; and a late ACK
  still upgrades an `ABANDONED` order to `AGENT_ACK` (deliberate: a late reply
  must be accepted) while the task stays `blocked`, so the two can disagree until
  a person reconciles them.

## 0.6.12 — A hang guard that was doing a latency assertion's job

- Test-only change; no product code touched. `test_improvement_stage_watcher.py`
  spawned `pwsh` with `timeout=12`, which is about twice the measured cost (~6s
  per invocation; the file's nine tests take 57.84s) and not enough under
  full-suite concurrency. On 2026-11-01 the full run failed once with
  `subprocess.TimeoutExpired`; the same file alone passed 9/9 and the next full
  run passed 968/968.
- That timeout asserted nothing. The tests assert `returncode != 0` and
  `"watcher.lock" in stderr`; the 12 seconds only meant "do not hang forever".
  It is now `PWSH_HANG_GUARD = 60`, and no assertion changed. A hung script still
  fails the test, just 48 seconds later; a slow-starting one no longer does.
- Deliberately not changed: the two `process.wait(timeout=12)` calls and
  `_wait(timeout=12)`. The first wait on a running process reacting to a file
  event rather than on startup, and have no failure evidence; the second already
  fails with its own message instead of a `TimeoutExpired` traceback. Widening
  every timeout in sight would hide the problem rather than fix it.

## 0.6.11 — The previous release stated something it did not know

- Corrected a false claim shipped in 0.6.10. `ack_protocol.sent()` returned
  false for every `CEASED` order, so `state` read `not_sent`. But `commander`
  ends an order in `CEASED` for two opposite reasons and only the note separates
  them: `DELIVERY_UNPROVEN` (the adapter failed before anything was typed) and
  `SUBMISSION_UNCONFIRMED` (**a send may have happened**; do not retry
  automatically). "Possibly sent" and "not sent" were sharing one word.
- Found on real data, not by review. Order `2026-10-30T0422243473450000-04d70400`
  (`qoder`, `AEP-CI-FAIL-20261030`) has six trailing attempts noted
  `SUBMISSION_UNCONFIRMED: possible send; do not retry automatically`, and
  `aep coord-ack` reported `state: "not_sent"` for it. It now reports
  `state: "submitted_unconfirmed"`, `delivery: "unconfirmed"`.
- New `ack_protocol.delivery()` returns `proven` / `unconfirmed` / `none`;
  `state` gains a fourth value, `submitted_unconfirmed`. `sent()` stays true only
  for `proven`, deliberately: an order whose send is merely possible must not pin
  a task waiting for a reply that may never have been asked for, and must not be
  described as undelivered either. Both statements are now true separately, so
  the supervisor's hold semantics are unchanged.
- The note prefixes are matched as prefixes, so a note can gain explanation
  without losing its meaning here, and `NotePrefixesAreStillWhatCommanderWritesTests`
  reads `commander.py` and asserts both are still written -- a rename there would
  silently return the judgement to `not_sent`, which is the defect just fixed.
- The same read-only run gave the four guards their first real-data evidence:
  order `2026-10-30T0345442451860000-7cf3d44f` (`qoder_cn`) is `acked` with two
  candidates, one rejected `not_assistant` -- a real transcript line carrying the
  token with `role`/`direction` both `unknown`, i.e. our own request. Until now
  that guard had only fixture evidence.
- Not done: unchanged from 0.6.10 -- session content is not in the fingerprint,
  `hold_unacked` has no ceiling, `ack_tracker.py` is still unmerged, and
  `TASK_RESULT_READBACK` is still unimplemented. This release corrects one wrong
  judgement and widens nothing.

## 0.6.10 — Do not advance without an ACK, and do not send into a different session

- New `coordination/ack_protocol.py`. The token we ask the peer to echo is a
  string we ourselves put in the outgoing message, so *any* "look for this token
  in the transcript" implementation matches our own request first. An ACK is now
  an event with a role, in the right session, recorded after the order was
  created. Four guards, four distinct rejection reasons: `not_assistant` (our
  own line, the user's line, or an input-box draft), `not_incoming` (the same
  line captured as outgoing), `foreign_session` (another conversation answering
  the same question), `stale` (an answer to a previous delivery -- the event id
  is per task, so a re-send reuses it). They are kept separate because they
  demand different handling: waiting, mis-delivery, and reading our own request
  are not the same failure.
- `state` has three values and **no timeout**: `not_sent`, `sent_unacked`,
  `acked`. A late reply must be accepted. A timeout is a statement about our
  patience, not about the peer; treating it as a rejection is exactly what
  produces duplicate sends. Measured once on 2026-10-31: the reply arrived about
  a minute past a 60-second window while the message had long been delivered.
- New `aep coord-ack --order-id`, exiting 2 when the ACK is not accepted, and
  reporting the `rejected` candidates with individual reasons rather than a bare
  `False`.
- `supervisor._settle()` now refreshes ACKs (read-only; it upgrades state and
  never types) and refuses to close a task whose order was sent, whose adapter
  can report ACKs, and which has none. The task stays `running`, downstream
  nodes do not start, and `step()` returns it under `held` so "why did nothing
  advance" is a receipt field instead of an inference. `CommanderAdapter` gained
  `ack_verdict()`; before this, `acknowledged()` existed with no caller -- a
  check that only existed in its own definition.
- Three deliberate limits on that gate: only orders that were actually sent
  (waiting on an undelivered message is a deadlock, not rigour); only adapters
  that can report ACKs (demanding evidence an adapter cannot produce is the
  other kind of deadlock); `FAILED` stays terminal while `CEASED` can still be
  upgraded by a late ACK.
- New `coordination/session_fingerprint.py`. A marker check answers "is this
  string on screen" -- it is also in the sidebar, and in another instance's
  session list. The fingerprint answers "is it still that session":
  `agent + exe + title + session_marker + model_marker`. **pid is deliberately
  excluded** -- a restart is not a session change, and a fingerprint that
  expires on every restart teaches the operator to re-record blindly, which is
  the same as having none. pid is still recorded as context.
- Live, read-only measurement on this machine:
  `qoder pid=22796 fp=332555763b7f26a5`, `qoder_cn pid=56368 fp=20eb3eb74f41b52d`,
  `workbuddy pid=3560 fp=82dad2ad037bae62`. The two Qoder products differ by
  fingerprint as well as by executable.
- `compare().match` is `None` when nothing was recorded, **not `True`**:
  "nobody wrote it down" and "it agrees" are different claims. `None` sends and
  records the fingerprint in the `WINDOW_FOUND` receipt; `False` defers with
  `SESSION_FINGERPRINT_MISMATCH` and a `diff` naming the differing fields.
- Fixed during the WSL run: `_normalise()` used `os.path.normcase`, which on
  POSIX is the identity function and does not treat `` as a separator, so the
  same path produced two different fingerprints on two hosts. The normalisation
  is now implemented here instead of delegated to the host.
- Not done, deliberately: session *content* is not in the fingerprint (the two
  markers come from the profile, not the screen, so "the window is now showing a
  different session" is still `SESSION_NOT_VERIFIED`'s job); `hold_unacked` has
  no ceiling, so an agent that never ACKs pins a task in `running` forever;
  `ack_tracker.py`'s lease-based ACK record is *not* merged with this protocol --
  two coexisting schemes is what this repository keeps warning about, so it is
  written down rather than papered over; `provider_readback`'s `aep-readback-v1`
  is still a separate contract and `TASK_RESULT_READBACK` is still unimplemented.

## 0.6.9 — Prove the message should be sent before arguing about how

- `client_registry.py`: window identity was a title substring, and `Qoder` is a
  substring of `Qoder CN`. Measured: the `qoder` profile matched the `Qoder CN`
  window while `qoder_cn` correctly did not match `Qoder` -- so a dispatch to
  `qoder` on a machine running only the CN client entered the wrong product's
  window and reported `unique: True`. The executable path now arbitrates: a
  window whose image is exactly the one another registered profile names belongs
  to that profile, and every other claim on it is dropped. Deliberately *not* a
  filter -- two of the four live profiles here have already drifted to a new
  version directory, and turning that drift into "no window found" trades a
  wrong send for an unreachable client. Each hit now reports `identity` as
  `exe`, `title` or `process-substring`, and `discover()` returns the rejections
  it made. First live run found `workbuddy` had been claiming the `WorkBuddy AI`
  window while both clients were running.
- New `coordination/dispatch_gate.py`: twelve pure checks on the exact string
  about to be typed, run in `commander._dispatch()` after the window is chosen
  and before any transport is selected. Content hash, a single event id, a
  single task marker, the ACK instruction, target-vs-profile, not superseded by
  a newer order, the workspace DAG's own event id, and expiry are blocking; the
  three "does the body name itself" checks and the window identity strength are
  warnings that `--strict` promotes. A refusal is recorded as `FAILED` with
  `signal: dispatch_refused`, not `DEFERRED`: content that is wrong does not
  become right by waiting, and a retryable state would re-queue and re-refuse it
  every tick.
- `commander.submit_order` now records `content_sha256` of the final body, so
  "the text was edited after it was queued" is a detectable condition instead of
  an invisible one.
- New `aep coord-dispatch --order-id|--all [--strict] [--show-body]`, which
  previews the order and replays the gate offline. A refused order exits 2.
  Measured on a real rendered assignment: 12 checks, `send`, exit 0; after
  appending an old task's ACK line, `content_unchanged` and `one_event_id` both
  fire and it exits 2 -- two independent judgements, so re-recording the hash
  does not rescue it.
- Not done, deliberately: no human confirmation step, because it conflicts with
  unattended operation -- the substitute is a reproducible refusal. The gate
  does not catch "right order, wrong conversation" (that is session
  verification), does not prove the agent accepted anything, and was never
  replayed against the original incident's order, which is not in the workspace.

## 0.6.8 — Put the rule on the live path, then find out it doesn't know what's right

- `ui_fallback.py`: `input_routing.resolve_target()` now runs on every attempt of
  the live delivery path, and `state["route"]` is written unconditionally —
  including the attempts UIA settles. A receipt that only records the
  interesting cases cannot answer "did we ask a model here?" afterwards.
  The two transports are treated differently and both say why: a `uia`
  transport types through a control UIA itself identified, so a located region
  is recorded and the send is *deferred* (`TRANSPORT_CANNOT_USE_LOCATED_REGION`)
  rather than silently pasted into whatever has focus; an `ocr` transport
  converts the region to centre ratios and hands them to the existing
  `-AllowComposerGeometryFallback`. `_deliver()` detects drivers that cannot
  accept a region and returns `composer-region-unsupported` instead of dropping
  it, because a route that is computed and ignored looks exactly like a route
  that was never needed.
- `input_routing.py`: the decisive test is `input_found and not is_ambiguous`,
  not `candidate_count == 1`. Measured: ChatGPT reports
  `input_candidate_count: 2` with `input_ambiguous: false` and delivers fine;
  reading the count as ambiguity threw away a working path. The adapter's own
  verdict wins when present. A receipt with no `window_size` is now
  `NO_WINDOW_GEOMETRY` and the grounder is not called at all — a 0-999 answer
  has no meaning without a denominator.
- **The vision leg ran for real: 12 cells, 4 pass the gate, 1 is correct.**
  The gate checks legality, not correctness — the three "pixels + `composer`"
  cells all scored 0.99-1.0 confidence and all framed the wrong thing (left
  sidebar, conversation header, right-hand table cell), proven by the OCR text
  inside each box. Using `admissible()` as "safe to click" would have clicked
  wrong three times out of four. Prompt *format* mattered more than the model:
  the repo's `[0, 999]` grid produced 6/6 out-of-bounds answers on this model,
  which had been trained on absolute pixels. Data in
  `docs/VISION_GROUNDING_PROBE_20261031.zh-CN.md`.
- `windows_ocr_compat.ps1`: the piped JSON was **not valid JSON**. The console
  encoder turned Chinese into `?` and two unrecognised glyphs into a bare `0x07`,
  so `json.loads` failed and the whole transcript was dropped — OCR recognised
  the text and everything downstream threw it away. Fixed at three layers:
  write UTF-8 bytes to stdout directly, add `-OutFile` for file hand-off, and
  read it back with an explicit `UTF8Encoding` (otherwise the file is UTF-8 and
  the reader decodes it as GBK).
- `examples/execution-provider-catalog.json`: `rea` corrected on two facts — it
  is a **Node** package (`^22.23.4 || ^24.22.1 || >=26.12.1`), not Python, and
  it has no AEP connector. `source_note` records what the previous entry got
  wrong. `ida_pro_mcp` registered as `candidate` with its risks written down:
  needs IDA Pro 8.3+ (no IDA Free), exposes `py_eval` and `patch*` (arbitrary
  Python in the target binary, and byte patching), upstream already recommends
  the official `ida-mcp` instead. `qwen2_5_vl_3b` registered as `candidate` with
  the measured 4/12 pass, 1/12 correct, and a `license_note` that it is the
  Qwen **Research** License, not Apache-2.0.
- Not done, deliberately: the route is wired but has never delivered a message
  end-to-end on a live session; Mage itself still has not run, so every vision
  number here belongs to a *different* model; `rea` and `ida_pro_mcp` are
  catalog rows only, with no calling convention and no connector.

## 0.6.7 — Both legs, and a rule for which one goes first

- `vision_grounding.py`: a vision answer is a *proposal*, not an observation.
  `admissible()` refuses low-confidence and out-of-window boxes instead of
  clamping them; `from_normalised()` raises on values outside the model's
  `[0, 999]` grid because a model that answers 1200 is answering a different
  question. `require_provider()` reads the same `status` field that
  `coord-providers promote` refuses to advance without evidence, and
  `HttpGrounder` performs that check in `__init__`, so there is no way to hold
  a usable model-backed grounder whose row was never probed.
- `policy_executor.py`: the only thing that touches the desktop, under four
  rules a model cannot be trusted to enforce on itself. The action vocabulary
  is `desktop_providers.OPERATIONS`, so a primitive with no operation behind it
  is refused rather than degraded (a double click becoming a single click is a
  wrong action that looks like a successful one). Shell-shaped actions are
  refused by name. Coordinates are range-checked before conversion. An
  unverified step ends the run, and `verified is None` is not a pass.
- `input_routing.py`: the ordering that makes the two legs complementary rather
  than redundant. UIA with exactly one candidate is decisive, so the model is
  **not** asked — a settled question must not be put to a weaker answerer.
  Ambiguity (0 or >1 candidates) is the only window where perception adds
  information. A configured region is the last resort and always needs
  verification, because a hard-coded region is what types into the wrong box
  after a UI change. `delivery_verdict()` defaults to defer; a write step with
  no verifier counts as unaccounted for.
- New `aep coord-vision ground|providers`, `aep coord-policy validate`,
  `aep coord-route`. The last one replays a routing decision from recorded
  receipts, so the choice between the legs can be argued with a fixture instead
  of a live desktop.
- `coord-policy` used `plan.get("actions") or plan.get("plan") or []`, so a
  plan object with a misspelled key became an empty plan: zero steps,
  `COMPLETED`, indistinguishable from a clean validation. It now refuses with
  the reason and exit code 2.
- Not wired yet, deliberately: `ui_fallback.run()` still only walks the UIA
  path, and no provider is `probed`, so the vision leg has never run for real.
  Both facts are recorded in `docs/releases/v0.6.7.md` rather than implied away.

## 0.6.6 — The registry became a gate instead of a list

- `execution_provider_catalog.promote()` / `retire()` / `history()`. Fourteen
  providers all sat at `candidate` and nothing had ever reached `probed`,
  because `status` was a field anyone could retype. Promotion now refuses to
  skip a step, refuses to advance without that step's evidence keys, and
  refuses to advance on a failed measurement (`probe_result` / `task_outcome`
  must be `pass` — a failed probe is a finding, not a status). Every change
  appends to `provider_promotions.jsonl` beside the catalog, so how a row
  reached `task-tested` stays answerable.
- The shipped catalog and its schema were two standards: the catalog used
  `integration: vision-service` and a `license_note` field, and the schema's
  enum and `additionalProperties: false` allowed neither. No test ever read the
  schema, so the permissive copy was the load-bearing one. Both values are now
  in the schema, `validate_catalog` also enforces the layer/integration enums
  and rejects undeclared fields, and a jsonschema validation of the shipped
  file guards the pair from drifting again.
- Registered `mage_vl_cowork` as `desktop_visual` / `vision-service` /
  `candidate` with its real limits written down (the 66.04 OSWorld figure
  includes an unrestricted bash channel; the GUI-only stage is 45.56;
  perception cannot defeat UIPI; Linux pyautogui training domain;
  `trust_remote_code=True` executes repository code at load time). Its four
  acceptance criteria are measurable, and the assessment plus pre-registered
  probe live in `docs/MAGE_VL_COWORK_ASSESSMENT_20261031.zh-CN.md`.
- New `aep coord-providers list|promote|retire|history`, which turns a refusal
  into one stderr line and exit code 2 instead of a traceback.

## 0.6.5 — The scheduler can deliver, and it refuses without burning the attempt

- `commander.provider_readback` had the polarity backwards: it was a whitelist
  of failure statuses with everything else falling through to
  `INPUT_SUBMITTED`. Measured, all four of these came back as proof that input
  was entered: `urgent-interject-unavailable`, `composer-not-confirmed`,
  `composer-confirmed-no-send`, `LAUNCH_FORBIDDEN`. A receipt now has to earn
  `INPUT_SUBMITTED` (`input_verified` / `composer_verified` /
  `submitted-unconfirmed`), otherwise it is `FAILED` and keeps the status as
  the error.
- `ui_fallback.run` acts on the drivability verdict instead of only reporting
  it. An unelevated executor pointed at an elevated client used to run the
  whole UI attempt and then record `CEASED` / "possible send" -- a minute
  spent, and a claim that something may have been typed when UIPI guarantees
  nothing was. It now returns `EXECUTOR_TOO_LOW` before any capture, and the
  commander records that as a resumable `DEFERRED`. Measured both ways with a
  probe whose `deliver` raises: standard executor -> refused, 0 captures,
  0 delivers; elevated -> past the gate, 1 capture, 1 deliver.
- `SESSION_NOT_VERIFIED` now names the marker it looked for, whether it was
  present, and how many characters were captured. A local profile said
  赛事守冠执行 while the window shows 赛事夺冠执行 (5 occurrences) and listed an
  OCR-mangled `FlagGems-sgIang` where the window shows `FlagGems-sglang`
  (8 occurrences); every scheduled delivery deferred at session verification
  and could never become ready. The live profile is corrected.
- The same profile used `transport: ocr`, so the scheduler took the
  OCR/geometry composer path, which cannot confirm the composer
  (`send_status: composer-not-confirmed`, and it correctly refused to press
  Enter). With `transport: uia` -- the path the operator command already proved
  -- the scheduler delivered: `message-visible`, `send_retry: paste+enter`,
  `composer_clear_polls: 16`, and the challenge-response came back as
  `AEP-ACK: C0F5868E719945`.
- Delivered and accepted are no longer the same field. A visible send used to
  leave `task_delivered` at its initial `false` when the reply did not arrive in
  time; `task_delivered` now comes from the send receipt and `agent_accepted`
  only from the target's own answer. The state is renamed
  `NO_REPLY_WITHIN_TIMEOUT` because it states only what is certain.
  `reply_timeout_seconds` goes 60 -> 120 on measurement: the reply arrived
  about a minute later, outside the old window.

## 0.6.4 — An elevated executor can now deliver, and its receipt survives the trip

- `Write-Report` no longer hands the receipt to PowerShell's output stream, which
  put the console encoder in the path; an elevated process can start with an OEM
  code page that cannot represent Chinese. Measured on the same run: the
  `-OutFile` capture was perfect UTF-8 (52,750 non-ASCII bytes, 7 `?`) while the
  JSON receipt arrived with every Chinese character as `?`. The work had
  succeeded and only the echo was destroyed. Bytes are now written directly to
  standard output.
- `coord-uia` goes through `uia_argv.run()`. Elevated Python reports
  `locale.getpreferredencoding() == cp1252` while the adapter writes UTF-8, so
  `subprocess.run(text=True)` killed its reader thread on the first Chinese
  character and handed back `stdout=None` (`AttributeError: 'NoneType' object
  has no attribute 'splitlines'`). `transcript_patrol`, `octo_transport` and
  `wake_daemon` had the same pattern and got an explicit `encoding="utf-8"`.
- The composer check polls instead of checking once, and retries with a paste
  when it does not clear. Checking once right after the send action produced a
  false negative -- the message had been delivered and the receipt said
  `submitted-unconfirmed`, which invites a duplicate send. The retry is not a
  timing patch: `ValuePattern.SetValue` updates the visual editor without firing
  the web app's input event, so its send control stays disabled and Enter does
  nothing. Receipts now carry `composer_clear_polls` and `send_retry`.
- Measured end to end on elevated Qoder (pid 22796): `status: message-visible`,
  `task_delivered: True`, `input_found: True`, `input_candidate_count: 2`,
  `write_method: uia-valuepattern`, `send_retry: paste+enter`,
  `composer_clear_polls: 36`, `drivable: True`, `path_verified: True`. The event
  id then read back from the session with the agent's own reply outside our
  message: `ACK AEP-UI-PROBE-20261031T203037`. That is `INPUT_SUBMITTED`,
  `MESSAGE_VISIBLE` and `AGENT_ACK` on the evidence ladder.

## 0.6.3 — One command and the scheduler must read the same profile

- `coord-uia` read `cli.UIA_CLIENTS`, a hardcoded table that still named Qoder
  `0.4.11` while `0.5.1` was running, and passed no `-AllowUnknownPath`. The
  operator's own command failed with `LAUNCH_FORBIDDEN: no window for this
  agent` while the scheduler found the same window from
  `coordination/ui_profiles/qoder.json`. The profile file now wins and the
  built-in table is only a fallback; the profile-to-flags mapping moved into
  `ui_fallback.profile_args()` so both paths share one copy.
- `-AllowClipboardPaste` was never passed from Python, so the adapter's
  `NO_INPUT_CONTROL` guard had no way out for a client it could not read. It is
  now opt-in per profile and off by default: the paste lands wherever
  activation put focus.
- The adapter compares `-ExpectedPath` with `Process.MainModule`, which throws
  for an elevated process and was caught and skipped -- so the check was
  skipped for exactly the clients this project runs elevated on purpose. Added
  `coordination/process_info.py` using `QueryFullProcessImageNameW`, which needs
  only `PROCESS_QUERY_LIMITED_INFORMATION`. `coord-uia` now reports
  `profile_path_check`, where `match: null` means "not checked" and `reason`
  says why.
- The three deliver early returns now report `input_found` too; a failing
  branch has to answer the same question as the succeeding one.
- Corrected `HANDS_AND_FEET_STATUS_20261031`: `deliver` does reach the OCR
  composer path (`transport: ocr` routes to `-Mode compose`), so the geometry
  fallback was never the blocker. The remaining condition for
  `INPUT_SUBMITTED` is an elevated executor.

## 0.6.2 — Compare the two sides instead of trusting a failure mode

- `a11y.drivability(target, executor)` replaces the old "can the target's token
  be opened" test. That test read correctly only because Windows refuses the
  token of a higher-integrity process -- the comparison was being performed by
  the failure mode rather than by the code, so any readable target was reported
  as drivable. Receipts now carry both `target_elevation` and
  `executor_elevation`. Measured here: elevated Qoder is
  `unknown`/`standard`/`false` from an ordinary terminal, while standard
  ChatGPT is `standard`/`standard`/`true`.
- Added `windows_job.interpreter_profile(command)`. A venv `Scripts\python.exe`
  is a 253,256-byte redirector that re-executes the base interpreter inside a
  nested job whose flags read `0x3000` instead of `0x2000`; the extra `0x1000`
  is `JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK`, so `CREATE_BREAKAWAY_FROM_JOB`
  succeeds there and is denied (`5`) under the base interpreter. Termination
  still works in both cases -- nested jobs die with the parent -- but the
  no-orphan promise does not. The containment test now asserts or skips on the
  profile and prints the reason, and `InterpreterProfileTests` pins the
  detection itself.
- Fixed a first-byte race in the workspace lock: between `fstat` seeing size 0
  and the write that creates that byte, another process can create it and lock
  the region, so the write lands on a locked byte and Windows answers EACCES.
  The pre-fill is redundant by then; it no longer becomes a lock failure.
- The bundled venv (`.tools/agent-runtime`) gained `pytest` from the `test`
  extra, so the project's own development environment can run the suite.

## 0.6.1 — Say why a window cannot be driven

- The UI driver now annotates every receipt with `target_elevation`, `drivable`
  and, when applicable, `blocked_by: TARGET_NEEDS_ELEVATION`. Running the
  clients elevated is a legitimate operating choice -- an unelevated agent gets
  stuck on UAC when it runs a command -- but Windows then refuses to let a
  medium-integrity process enumerate, move or type into that window, and every
  one of those refusals is silent. The caller used to see `input_found: false`
  with no reason for it.
- Documented the operating rule this implies: the executor runs elevated too.
  A higher-integrity process can drive a lower one, not the reverse, so one
  direction is enough. `K:` reports `FIXED` via GetDriveTypeW, so an elevated
  process still sees the repository; a network-mapped drive would not.

## 0.6.0 — Ask the OS instead of guessing at pixels

- Added `coord-a11y`: report or set the Windows screen-reader flag that gates
  Electron accessibility trees, and report whether a target process can be
  driven at all. The change is runtime-only by default, so a reboot undoes it.
- Measured why it matters: the same ChatGPT window goes from 3 elements, no
  input control and OCR-only text to 400 elements, 3 input candidates,
  `input_found: true` and 60978 characters read through UIA.
- Added `coordination/a11y.py`, including an elevation check. Windows refuses
  to hand over the token of a higher-integrity process, and every later step --
  UIA enumeration, `ShowWindow`, injected keys -- fails silently when that
  happens. A target that cannot be driven is now reported as `drivable: false`
  instead of failing three steps downstream. Measured on this host: the Qoder
  client runs elevated and reports `unknown`; ChatGPT runs standard and reports
  `drivable: true`.
- Added `docs/WINDOWS_SYSTEM_CAPABILITIES.zh-CN.md`: which capabilities belong
  to Windows (element tree, input injection, event hooks, process facts) and
  which must stay ours (DAG, evidence ladder, leases, handoff, audit chain).
- Tests read the flag but never flip it: toggling a machine-wide accessibility
  switch would change how every application on the desktop behaves.

## 0.5.1 — The OCR was blind, not missing

- Declared the test extra (`pytest`, `jsonschema`) and made CI install it. The
  federation conformance test imported `jsonschema` at module scope while CI
  installed only `pytest`, so `unittest discover` died on every platform with
  `ModuleNotFoundError`. A missing validator now skips with a reason instead of
  aborting discovery, so a bare interpreter still runs the rest of the suite.
- Fixed the conformance test's own portability bug: it printed Chinese to a
  child process whose stdout encoding is the platform locale (cp1252 on a
  Windows runner), which failed with `UnicodeEncodeError` for reasons unrelated
  to what the test checks.
- Fixed OCR being silently monolingual: `-OcrLanguage` reached one of ten
  `Get-WindowOcrText` call sites, so the nine that locate the session, find the
  send button and read the reply all used the user-profile recognizer (en-US).
  An English recognizer reading a Chinese UI returns plausible Latin look-alikes
  and raises no error, so every Chinese marker missed. The function now inherits
  `$script:OcrLanguage`, and the receipt reports `ocr_language_requested`
  next to `ocr_language`.
- Fixed Chinese OCR text never matching: Windows OCR emits a space between
  adjacent CJK glyphs (`插 话`), so `Contains("插话")` was always false. The
  whitespace between two CJK characters is now collapsed at the OCR boundary;
  Latin spacing and CJK/Latin boundaries are preserved.
- Fixed `observe` reporting an empty transcript for Electron clients, which
  expose no text to UIA. It now falls back to OCR and says so in
  `transcript_source`.
- Corrected `docs/HANDS_AND_FEET_STATUS_20261031.zh-CN.md`: the previous version
  claimed this machine lacked the Chinese OCR recognizer and told the reader to
  install it. The recognizer was installed all along (`zh-Hans-CN`), and the
  install command fails on the newer shell with "class not registered".

## 0.5.0 — Persistent Federation Workspace

- Added the `federation` package: hash-chained event ledger, three-zone snapshot,
  handoff packets, a 13-signal diagnosis table and a strategy library whose
  promotion is a pure function of evidence.
- Added a workspace-level exclusive lock (cross-process, in-process re-entrant);
  the control experiment lost 400 of 800 increments without it and none with it.
- Added a real cross-process A2A adapter and a demo that runs four child
  processes, two of which crash or exhaust context mid-task and are replaced.
- Added `coord-assign`: one call writes the DAG node, the write lease and an
  assignment the receiver can execute line by line. A refused scope is reported
  as `claim: scope_conflict` instead of being smoothed over.
- Added `federate intake|step|serve`: one request, one DAG, first wave started,
  then a heartbeat that settles, schedules, leases and dispatches in that order.
  Settlement reads only what the assignee wrote; silence is never success.
- Added `engine.fail_task` so a supervisor that can see a delivery die replaces
  the owner immediately; it shares one decision table with `tick`.
- Fixed Chinese UI parameters being reduced to `?` by the child console code
  page (ibm437): non-ASCII values now travel in a UTF-8 `-ParamFile`.
- Fixed the OCR engine silently using en-US on a Chinese window; the language is
  now requestable and recorded as `ocr_language` in the receipt.
- Split `requirement` (prose) from `capability` (owner matching) so a real
  sentence no longer reports "no capable agent".
- Added lease TTL to claims, owner-only renewal, and `self_overlaps` so one
  agent holding two labels over one path is not reported as a conflict.
- Desktop `INPUT_SUBMITTED` and beyond remain unproven: this machine has no
  Chinese OCR recognizer installed. See `docs/HANDS_AND_FEET_STATUS_20261031.zh-CN.md`.

## Unreleased

- 预备 0.4.2：加入贡献者署名、风险控制基线和 Provider 分发溯源硬门。

- 预备 0.4.1：统一包内与项目元数据版本号，补充项目标准、第三方致谢和发布回滚规范。

- Added Qoder execution-gate replay: read-only busy/ready probing before input,
  strict multi-placeholder composer matching, client-specific accent-button
  detection, and explicit `AGENT_BUSY` / `ACTIVITY_UNCONFIRMED` receipts.
- Added `aep-dispatch-envelope-v1`, strict dispatch validation, schema-backed
  session/retry/evidence rules, and the reusable dispatch standard for all
  adapters and Agent handoffs.
- Added the Qoder failure review, federation execution roadmap, and a reusable
  Agent operator contract for sharing session/ACK/Red Queen-Catfish rules.
- Added a read-only third-party execution provider catalog and L0-L3 acceptance
  policy for browser, desktop, terminal, engineering, mobile and REA integrations.
- Added a reproducible isolated capability runtime installer for MCP, Playwright,
  Windows UIA, event watching, observability and DuckDB.
- Added a Chinese beginner introduction covering design intent, conceptual roots, a complete round, common misconceptions, and a first-run walkthrough.
- Added local coordination kernel docs and reference implementation: status board, wake daemon, wake adapters, realtime hub/hook, and Red Queen / Catfish / Creative Destruction retrospective.
- Added session-affinity policy, digest-first handoff, batch topic acknowledgement, stale state detection, and wake pending/claim timeout tracking.
- Added `aep route` for natural-language scenario routing across project join, task join, takeover, review, isolated exploration, shared-resource writes, wake requests, status reports, and CLI-less fallback.
- Added workspace vocabulary configuration through `.aep/routing.json`, explainable classification traces, ambiguity reporting, and fixed read-only/negation guards.
- Extended task and agent identifiers to safe general-purpose slugs; `route --workspace` discovers the selected project's configuration when called from another directory.
- Added route guidance based on owner freshness, checkpoints and resource type, while keeping routing read-only and requiring outcome checks before retrying uncertain operations.
- Expanded natural-language onboarding, file-only participation, session reuse guidance, and the requirements/acceptance record dated 2026-10-08. Desktop wake delivery remains adapter-dependent.

## 0.2.0 — Institutional Kernel

- Added a SHA256-linked, sequence-numbered event ledger.
- Added `audit` with tamper and broken-chain detection.
- Enforced candidate and round budgets when recording results.
- Added structured `challenge`, `threat`, and `decide` events.
- Added `HUMAN_HOLD` / `INCIDENT_HOLD` and human-approved resume.
- Added governance card templates and CI across Python 3.10 and 3.12.

## 0.1.0 — Initial shadow protocol

- Added isolated proposal commit–reveal.
- Added artifact SHA binding and protected reserve budgets.
- Published the protocol, evolution history, templates, and minimal CLI.
## 0.4.0

- Added persistent, resumable mission graphs with event recovery and ACK-driven successor unlocking.
- Added provider readback contract `aep-readback-v1` and explicit Agent ACK semantics.
- Added onboarding diagnostics for Git LFS, CUDA/NVIDIA and local model weights.
- Added CUDA-first local Qwen runtime with model-contract validation and deterministic fallback.
- Added evidence-driven capability scoring with persistence and adaptive routing.
- Added bounded autonomous supervision, Computer-use capability matrix and delegation playbook.
