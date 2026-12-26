# aep-winprobe (read-only sidecar, P0)

Optional short-lived, strictly read-only Windows process probe. Lives **outside**
`src/` and is **not** packaged into the core Python wheel.

- **Interfaces (only two)**:
  - `aep-winprobe.exe process-snapshot [--format json]`
  - `aep-winprobe.exe restart-manager-locks --path <file>`
- **Schema**: `aep-winprobe-v1`, `tool_version = "0.1.0"`.
- **Dependencies**: zero crates.io crates (`Cargo.lock` contains only this package).
- **CRT**: `+crt-static` (`.cargo/config.toml`) — verified binary imports only
  `KERNEL32.dll`, `ntdll.dll`, `dbghelp.dll`, `api-ms-win-core-synch-l1-2-0.dll`
  (no `VCRUNTIME140.dll` / `api-ms-win-crt`).
- **Safety**: read-only Win32 APIs only (`PROCESS_QUERY_LIMITED_INFORMATION`),
  strict bounds checks on `ProcessCommandLineInformation` (never dereferences a
  pointer outside its own buffer), `RmEndSession` via RAII guard. No kill/write
  verbs, no `RmShutdown`/`RmRestart`, no network code. Process tree verification
  (cycle + PID-reuse checks) lives in Python (`winprobe.verify_process_tree`).
- **Binary trust & fallback**: the Python adapter (`coordination/winprobe.py`)
  **never executes any binary without a matching SHA-256** (argument or
  `AEP_WINPROBE_SHA256`); no `PATH` lookup is performed. If the hash is missing
  or mismatched, binary missing, or on non-zero exit/timeout/schema failure it
  falls back to a bounds-checked ctypes reader (`source="ctypes"`,
  `fallback_reason=...`) — sidecar is optional, ctypes fallback is always safe.
  Successful runs use `CREATE_NO_WINDOW` + hidden `STARTUPINFO` and a bounded
  timeout and strict schema/version/entry validation.
  Restart Manager errors raise `WinprobeError` and are never treated as "no lockers".

## Reproducible build (verified on this machine)

Compiler used: `rustc 1.101.0 (4fe83d837 2026-12-22)` (`stable-x86_64-pc-windows-msvc`).

```text
C:\Users\love\.rustup\toolchains\stable-x86_64-pc-windows-msvc\bin\cargo.exe build --release --target x86_64-pc-windows-msvc --locked
```

Run from `native/aep-winprobe/`. Output:
`native/aep-winprobe/target/x86_64-pc-windows-msvc/release/aep-winprobe.exe`.

Distribution policy (Q3=B dual-AI consensus): source ships under Apache-2.0; a
prebuilt binary + `SHA256SUMS` may accompany a Release, but binaries are never
auto-downloaded by the Python package and Defender exclusions are never added
automatically. We intentionally do **not** pin `rust-toolchain.toml` to a named
toolchain folder that might trigger rustup network downloads; pin/verify via
absolute toolchain path or `SHA256SUMS` at release time.
