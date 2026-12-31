"""Internal path-safety, stable-read and atomic-write helpers (stdlib only).

These helpers are shared only by the v0.8.2 provider-health and session-handoff
modules.  They never import or modify the existing L3 ledger lock implementation.

Security boundary (stated honestly):

* POSIX: directory file descriptors are opened component by component with
  ``O_DIRECTORY | O_NOFOLLOW`` and every subsequent open/replace uses ``dir_fd``,
  so the kernel resolves the operation relative to the already verified
  directory handle.  Every opened component handle is additionally ``fstat``-ed
  and its ``(st_dev, st_ino)`` must match the previously listed component stat,
  so a stat/open replacement race fails closed.  Callers that must re-derive a
  path string after verification (``Path.resolve()``) re-verify the resolved
  path and compare directory identity with the originally verified one.  Reads
  can additionally be anchored to that verified root identity via
  ``expected_root_identity`` (compared against the ``fstat`` of the actually
  opened base fd), which closes the verification-to-use window for file reads.
  Platforms lacking those primitives fail closed.
* Windows: the standard library has no ``openat`` equivalent, so Windows does
  NOT provide the same continuous handle-level identity binding as POSIX and
  no such equivalence is claimed.  Windows offers verification-time identity
  anchoring only: every component is checked with ``lstat`` for symlinks and
  reparse points, the opened handle's final path is verified through
  ``GetFinalPathNameByHandleW``, ``fstat`` identity is compared with ``lstat``
  (zero ``st_ino`` fails closed), and reads with ``expected_root_identity``
  check the root identity before and re-check it after the read -- a root
  replacement observable at either check rejects the result.  Residual
  same-privilege windows that a stdlib-only implementation cannot close on
  Windows (between the final identity check and the actual open/read, and a
  fully-intra-read ``A->B->A`` oscillation) are explicit known limitations
  and are not claimed to be eliminated.  POSIX reads, by contrast, are fully
  anchored to the opened base fd identity.
* Hard links are treated as regular files on both platforms: the opened handle
  resolves inside the verified root and its identity must match ``lstat``.  A
  same-privilege process able to create a hard link to an outside file is inside
  the same trust boundary as a process able to edit the controlled file, so
  link-count rejection is intentionally not part of this contract.
"""
from __future__ import annotations

import contextlib
import errno
import math
import os
import re
import secrets
import stat as stat_module
import tempfile
import time
from pathlib import Path
from typing import Any

MAX_PATH_LENGTH = 512
MAX_PATH_COMPONENTS = 64
SAFE_LABEL_MAX_LENGTH = 64
SAFE_LABEL_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"
RELATIVE_PATH_PATTERN = (
    r"^(?!/)(?![A-Za-z]:)(?!.*\\)(?!.*//)(?!.*(?:^|/)\.\.?(?:/|$))(?!.*/$)[^\x00-\x1f\x7f]+$"
)
DEFAULT_LOCK_TIMEOUT = 2.0
LOCK_POLL_SECONDS = 0.01
MAX_LOCK_TIMEOUT = 60.0

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_REPARSE_POINT = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class PathSafetyError(ValueError):
    """A deterministic, fail-closed path or file-identity failure."""

    def __init__(self, detail: str, *, path: str = "", code: str = "AEP-H2-004") -> None:
        self.code = code
        self.detail = detail
        self.path = path
        super().__init__(f"{code}:{detail}:{path}" if path else f"{code}:{detail}")


def validate_relative_path(value: Any, *, field: str = "path") -> str:
    """Validate a relative POSIX-style path and return it unchanged."""
    if type(value) is not str or not value:
        raise PathSafetyError(f"invalid_{field}", path=str(value))
    if len(value) > MAX_PATH_LENGTH:
        raise PathSafetyError(f"{field}_too_long", path=value[:80])
    if _CONTROL_CHARS.search(value) or "\\" in value:
        raise PathSafetyError(f"{field}_invalid_chars", path=value)
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise PathSafetyError(f"{field}_absolute_rejected", path=value)
    parts = value.split("/")
    if len(parts) > MAX_PATH_COMPONENTS:
        raise PathSafetyError(f"{field}_too_many_components", path=value)
    for part in parts:
        if part in ("", ".", ".."):
            raise PathSafetyError(f"{field}_traversal_rejected", path=value)
    return value


def validate_safe_label(value: Any, *, field: str = "label",
                        max_length: int = SAFE_LABEL_MAX_LENGTH) -> str:
    pattern = SAFE_LABEL_PATTERN if max_length == SAFE_LABEL_MAX_LENGTH else r"[A-Za-z0-9._-]{1,%d}" % max_length
    if type(value) is not str or not re.fullmatch(pattern, value):
        raise PathSafetyError(f"invalid_{field}", path=str(value)[:80])
    return value


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat_module.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _REPARSE_POINT)


def _lstat_checked(path: Path, *, code: str = "AEP-H2-004") -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise PathSafetyError("file_missing", path=str(path), code=code) from exc
    except OSError as exc:
        raise PathSafetyError("lstat_failed", path=f"{path}:{exc}", code=code) from exc
    if _is_reparse_or_symlink(st):
        raise PathSafetyError("symlink_or_reparse_rejected", path=str(path), code=code)
    return st


def _normalize_windows_path(value: str) -> str:
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return os.path.normcase(os.path.abspath(value))


def _windows_final_path(fd: int) -> str:
    import ctypes
    from ctypes import wintypes

    try:
        import msvcrt

        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        buffer = ctypes.create_unicode_buffer(32768)
        size = kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if size == 0 or size >= len(buffer):
            raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW failed")
        raw = buffer.value
    except (OSError, ValueError, AttributeError) as exc:
        raise PathSafetyError("identity_unverifiable", path=f"final_path:{exc}") from exc
    return _normalize_windows_path(raw)


def _verify_fd_identity(fd: int, path: Path) -> os.stat_result:
    try:
        opened = os.fstat(fd)
        listed = os.lstat(path)
    except OSError as exc:
        raise PathSafetyError("identity_unverifiable", path=str(path)) from exc
    if _is_reparse_or_symlink(listed):
        raise PathSafetyError("symlink_or_reparse_rejected", path=str(path))
    if os.name == "nt":
        expected = _normalize_windows_path(os.path.realpath(str(path)))
        actual = _windows_final_path(fd)
        if actual != expected:
            raise PathSafetyError("final_path_mismatch", path=str(path))
    if opened.st_dev != listed.st_dev or opened.st_ino != listed.st_ino:
        raise PathSafetyError("file_identity_mismatch", path=str(path))
    if opened.st_ino == 0 and os.name == "nt":
        raise PathSafetyError("identity_unverifiable", path=str(path))
    if opened.st_size != listed.st_size or opened.st_mtime_ns != listed.st_mtime_ns:
        raise PathSafetyError("file_identity_mismatch", path=str(path))
    return opened


def _posix_open_dir(base: Path) -> int:
    """Open ``base`` by walking every component from ``/`` with dir_fd.

    ``O_NOFOLLOW`` only constrains the final path component, so opening an
    absolute path in one call would follow symlinked ancestors.  Walking from
    the filesystem root with ``O_DIRECTORY | O_NOFOLLOW`` and a verified
    ``stat`` per component rejects symlinked ancestors (and ``.``/``..``)
    without relying on ``Path.resolve()``, which would follow the link.
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if not (getattr(os, "O_DIRECTORY", 0) and getattr(os, "O_NOFOLLOW", 0)):
        raise PathSafetyError("platform_unsupported", path=str(base))
    raw = str(base)
    raw_parts = [part for part in raw.split(os.sep) if part]
    if any(part in (".", "..") for part in raw_parts):
        raise PathSafetyError("path_traversal_rejected", path=raw)
    absolute = os.path.abspath(raw)
    components = [part for part in absolute.split(os.sep) if part]
    try:
        fd = os.open(os.sep, flags)
    except OSError as exc:
        raise PathSafetyError("directory_open_failed", path=f"{base}:{exc}") from exc
    try:
        for component in components:
            try:
                listed = os.stat(component, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError as exc:
                raise PathSafetyError("directory_open_failed", path=f"{base}:missing") from exc
            except OSError as exc:
                raise PathSafetyError("directory_open_failed", path=f"{base}:{exc}") from exc
            if stat_module.S_ISLNK(listed.st_mode):
                raise PathSafetyError("symlink_or_reparse_rejected", path=str(base))
            if not stat_module.S_ISDIR(listed.st_mode):
                raise PathSafetyError("directory_open_failed", path=f"{base}:not_a_directory")
            try:
                nxt = os.open(component, flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise PathSafetyError("symlink_or_reparse_rejected", path=str(base)) from exc
                raise PathSafetyError("directory_open_failed", path=f"{base}:{exc}") from exc
            # O_NOFOLLOW only blocks the final component symlink; stat and open
            # may still race.  Bind the opened handle to the listed identity.
            try:
                opened = os.fstat(nxt)
            except OSError as exc:
                os.close(nxt)
                raise PathSafetyError("directory_open_failed", path=f"{base}:{exc}") from exc
            if (opened.st_dev, opened.st_ino) != (listed.st_dev, listed.st_ino):
                os.close(nxt)
                raise PathSafetyError("directory_identity_mismatch", path=str(base))
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _windows_verify_base(base: Path) -> None:
    """Verify every component of an absolute Windows base path."""
    absolute = Path(os.path.abspath(str(base)))
    anchor = Path(absolute.anchor)
    current = anchor
    for component in absolute.parts[1:]:
        current = current / component
        st = _lstat_checked(current)
        if not stat_module.S_ISDIR(st.st_mode):
            raise PathSafetyError("not_a_directory", path=str(current))


def directory_identity(base: Path, *, code: str = "AEP-H2-004") -> tuple[int, int]:
    """Verify ``base`` and every ancestor; return its ``(st_dev, st_ino)`` identity.

    POSIX: the identity comes from ``fstat`` of the fd obtained by the
    component-by-component ``O_NOFOLLOW`` walk, so the returned tuple always
    describes a directory handle that was actually opened inside the verified
    ancestors -- not a re-resolved path string.  Windows: identity comes from
    ``lstat`` after the per-component reparse-point walk (the final-path check
    for opened handles is done by ``_verify_fd_identity`` at read time).
    """
    base = Path(base)
    if os.name == "nt":
        try:
            _windows_verify_base(base)
            st = _lstat_checked(base, code=code)
        except PathSafetyError as exc:
            raise PathSafetyError(exc.detail, path=exc.path, code=code) from exc
        if not stat_module.S_ISDIR(st.st_mode):
            raise PathSafetyError("not_a_directory", path=str(base), code=code)
        if st.st_ino == 0:
            # Same policy as _verify_fd_identity: an identity that cannot
            # distinguish two directories must not be used for binding.
            raise PathSafetyError("identity_unverifiable", path=str(base), code=code)
        return (st.st_dev, st.st_ino)
    try:
        fd = _posix_open_dir(base)
    except PathSafetyError as exc:
        raise PathSafetyError(exc.detail, path=exc.path, code=code) from exc
    try:
        st = os.fstat(fd)
    except OSError as exc:
        raise PathSafetyError("identity_unverifiable", path=str(base), code=code) from exc
    finally:
        os.close(fd)
    return (st.st_dev, st.st_ino)


def verify_directory(base: Path, *, code: str = "AEP-H2-004") -> Path:
    """Fail-closed check of a base directory and all of its ancestors."""
    directory_identity(base, code=code)
    return Path(base)


def _posix_open_parent(base: Path, parts: list[str]) -> tuple[int, int, tuple[int, int]]:
    """Return (parent_fd, final_fd, base_identity), all dir_fd based.

    ``base_identity`` is the ``(st_dev, st_ino)`` of the actually opened base
    directory fd, captured before the intermediate-component walk closes it, so
    callers can anchor the read to a previously verified root identity.
    """
    flags_dir = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = _posix_open_dir(base)
    try:
        base_st = os.fstat(parent_fd)
        base_identity = (base_st.st_dev, base_st.st_ino)
        for component in parts[:-1]:
            try:
                listed = os.stat(component, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                raise PathSafetyError(
                    "open_failed", path=f"{base}/{'/'.join(parts)}:{exc}"
                ) from exc
            if stat_module.S_ISLNK(listed.st_mode):
                raise PathSafetyError(
                    "symlink_or_reparse_rejected", path=f"{base}/{'/'.join(parts)}"
                )
            if not stat_module.S_ISDIR(listed.st_mode):
                raise PathSafetyError("not_a_directory", path=f"{base}/{'/'.join(parts)}")
            nxt = os.open(component, flags_dir, dir_fd=parent_fd)
            try:
                opened = os.fstat(nxt)
            except OSError as exc:
                os.close(nxt)
                raise PathSafetyError(
                    "open_failed", path=f"{base}/{'/'.join(parts)}:{exc}"
                ) from exc
            if (opened.st_dev, opened.st_ino) != (listed.st_dev, listed.st_ino):
                os.close(nxt)
                raise PathSafetyError(
                    "directory_identity_mismatch", path=f"{base}/{'/'.join(parts)}"
                )
            os.close(parent_fd)
            parent_fd = nxt
        file_fd = os.open(parts[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
        return parent_fd, file_fd, base_identity
    except OSError as exc:
        os.close(parent_fd)
        if exc.errno == errno.ELOOP:
            raise PathSafetyError(
                "symlink_or_reparse_rejected", path=f"{base}/{'/'.join(parts)}"
            ) from exc
        raise PathSafetyError("open_failed", path=f"{base}/{'/'.join(parts)}:{exc}") from exc
    except BaseException:
        # PathSafetyError raised inside the walk must not leak parent_fd.
        os.close(parent_fd)
        raise


def _windows_verify_components(base: Path, parts: list[str]) -> Path:
    _windows_verify_base(base)
    current = base
    for component in parts:
        current = current / component
        st = _lstat_checked(current)
        if current != base / "/".join(parts) and not stat_module.S_ISDIR(st.st_mode):
            raise PathSafetyError("not_a_directory", path=str(current))
    return current


def safe_read_bytes(base: Path, relative: str, *, max_bytes: int, code: str = "AEP-H2-004",
                    expected_root_identity: tuple[int, int] | None = None) -> tuple[bytes, os.stat_result]:
    """Read a bounded file below ``base`` with stable-read and identity checks.

    When ``expected_root_identity`` is given (as a ``(st_dev, st_ino)`` tuple
    previously returned by :func:`directory_identity`), the read is anchored to
    that verified identity.  POSIX compares the ``fstat`` of the actually opened
    base directory fd, fully binding the read to the verified root.  Windows
    provides verification-time anchoring only (pre-open and post-read identity
    checks; a root replacement observable at either check fails closed with
    ``verified_root_identity_mismatch``), and the residual same-privilege window
    between the final check and the actual open is documented in the module
    docstring -- no POSIX equivalence is claimed.
    """
    rel = validate_relative_path(relative)
    parts = rel.split("/")
    base = Path(base)
    if os.name != "nt":
        parent_fd, file_fd, base_identity = _posix_open_parent(base, parts)
        try:
            if expected_root_identity is not None and base_identity != tuple(expected_root_identity):
                raise PathSafetyError(
                    "verified_root_identity_mismatch", path=str(base), code=code
                )
            opened = os.fstat(file_fd)
            if opened.st_size > max_bytes:
                raise PathSafetyError("file_too_large", path=rel, code=code)
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(file_fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            after = os.fstat(file_fd)
        finally:
            os.close(file_fd)
            os.close(parent_fd)
        if len(data) > max_bytes:
            raise PathSafetyError("file_too_large", path=rel, code=code)
        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino) != (
            opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, opened.st_ino
        ) or len(data) != opened.st_size:
            raise PathSafetyError("file_changed_during_read", path=rel, code=code)
        return data, after

    full = _windows_verify_components(base, parts)
    if expected_root_identity is not None:
        try:
            listed_root = os.lstat(base)
        except OSError as exc:
            raise PathSafetyError("identity_unverifiable", path=str(base), code=code) from exc
        if (listed_root.st_dev, listed_root.st_ino) != tuple(expected_root_identity):
            raise PathSafetyError(
                "verified_root_identity_mismatch", path=str(base), code=code
            )
    try:
        fd = os.open(str(full), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        raise PathSafetyError("open_failed", path=f"{rel}:{exc}", code=code) from exc
    try:
        opened = _verify_fd_identity(fd, full)
        if opened.st_size > max_bytes:
            raise PathSafetyError("file_too_large", path=rel, code=code)
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise PathSafetyError("file_too_large", path=rel, code=code)
    if (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino) != (
        opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, opened.st_ino
    ) or len(data) != opened.st_size:
        raise PathSafetyError("file_changed_during_read", path=rel, code=code)
    if expected_root_identity is not None:
        # Post-read identity re-check (Windows): mirrors the _git_state
        # pre/post pattern -- a root replacement during the read rejects the
        # read result, shrinking the residual same-privilege window to a
        # single open+read sequence (see the module docstring guarantee tiers).
        try:
            listed_after = os.lstat(base)
        except OSError as exc:
            raise PathSafetyError("identity_unverifiable", path=str(base), code=code) from exc
        if (listed_after.st_dev, listed_after.st_ino) != tuple(expected_root_identity):
            raise PathSafetyError(
                "verified_root_identity_mismatch", path=str(base), code=code
            )
    return data, after


def _lock_contention(exc: OSError) -> bool:
    if exc.errno in (errno.EACCES, errno.EAGAIN):
        return True
    if os.name == "nt" and getattr(exc, "winerror", None) in (33, 170):
        return True
    return False


def bounded_lock_timeout(timeout: float | None) -> float:
    if timeout is None:
        return DEFAULT_LOCK_TIMEOUT
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise PathSafetyError("invalid_lock_timeout")
    wait = float(timeout)
    if not math.isfinite(wait) or wait < 0.0 or wait > MAX_LOCK_TIMEOUT:
        raise PathSafetyError("invalid_lock_timeout")
    return wait


@contextlib.contextmanager
def file_lock(base_dir: Path, lock_name: str, *, timeout: float | None = None,
              conflict_code: str = "AEP-H1-002"):
    """Exclusive OS lock on a verified ``<base_dir>/<lock_name>`` object."""
    wait = bounded_lock_timeout(timeout)
    validate_relative_path(lock_name, field="lock_name")
    base = Path(base_dir)
    lock_path = base / lock_name
    if os.name != "nt":
        dir_fd = _posix_open_dir(base)
        try:
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(lock_name, flags, 0o600, dir_fd=dir_fd)
            except OSError as exc:
                raise PathSafetyError("lock_open_failed", path=str(lock_path), code=conflict_code) from exc
            try:
                listed = os.stat(lock_name, dir_fd=dir_fd, follow_symlinks=False)
                if _is_reparse_or_symlink(listed):
                    raise PathSafetyError("lock_symlink_rejected", path=str(lock_path), code=conflict_code)
                opened = os.fstat(fd)
                if opened.st_dev != listed.st_dev or opened.st_ino != listed.st_ino:
                    raise PathSafetyError("lock_identity_mismatch", path=str(lock_path), code=conflict_code)
                import fcntl

                deadline = time.monotonic() + wait
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as exc:
                        if not _lock_contention(exc):
                            raise PathSafetyError("lock_failed", path=str(lock_path), code=conflict_code) from exc
                        if time.monotonic() >= deadline:
                            raise PathSafetyError("lock_timeout", path=str(lock_path), code=conflict_code) from exc
                        time.sleep(LOCK_POLL_SECONDS)
                try:
                    yield lock_path
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)
        return

    # Windows: verify components, open, verify identity/final path, lock fd.
    if lock_path.exists() or lock_path.is_symlink():
        listed = _lstat_checked(lock_path, code=conflict_code)
        if stat_module.S_ISDIR(listed.st_mode):
            raise PathSafetyError("lock_is_directory", path=str(lock_path), code=conflict_code)
    try:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    except OSError as exc:
        raise PathSafetyError("lock_open_failed", path=str(lock_path), code=conflict_code) from exc
    try:
        opened = _verify_fd_identity(fd, lock_path)
        if opened.st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
        import msvcrt

        deadline = time.monotonic() + wait
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if not _lock_contention(exc):
                    raise PathSafetyError("lock_failed", path=str(lock_path), code=conflict_code) from exc
                if time.monotonic() >= deadline:
                    raise PathSafetyError("lock_timeout", path=str(lock_path), code=conflict_code) from exc
                time.sleep(LOCK_POLL_SECONDS)
        try:
            yield lock_path
        finally:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _verify_output_dir(directory: Path) -> Path:
    directory = Path(directory)
    try:
        st = os.lstat(directory)
    except FileNotFoundError as exc:
        raise PathSafetyError("output_directory_missing", path=str(directory)) from exc
    except OSError as exc:
        raise PathSafetyError("output_directory_unreadable", path=f"{directory}:{exc}") from exc
    if _is_reparse_or_symlink(st) or not stat_module.S_ISDIR(st.st_mode):
        raise PathSafetyError("output_directory_unsafe", path=str(directory))
    verify_directory(directory)
    return directory


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def atomic_write_replace(directory: Path, filename: str, data: bytes, *,
                         conflict_code: str = "AEP-H1-002") -> None:
    """Atomically replace ``directory/filename`` via temp file + fsync + replace."""
    validate_relative_path(filename, field="filename")
    directory = _verify_output_dir(directory)
    if os.name != "nt":
        dir_fd = _posix_open_dir(directory)
        tmp_name = ".%s.%s.tmp" % (filename, secrets.token_hex(8))
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            tmp_name = ""
            try:
                os.fsync(dir_fd)
            except OSError as exc:
                raise PathSafetyError("directory_fsync_failed", path=str(directory), code=conflict_code) from exc
        except BaseException:
            if tmp_name:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
            raise
        finally:
            os.close(dir_fd)
        return

    fd, tmp_path = tempfile.mkstemp(prefix=".%s." % filename, suffix=".tmp", dir=str(directory))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(directory / filename))
        tmp_path = ""
    finally:
        if tmp_path:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def atomic_publish_no_clobber(directory: Path, filename: str, data: bytes, *,
                              conflict_code: str = "AEP-H2-001") -> None:
    """Publish ``directory/filename`` only if it does not already exist.

    POSIX uses ``link(2)`` (atomic EEXIST failure); Windows uses ``os.rename``
    which refuses to overwrite an existing destination.  Temp files are always
    removed; cleanup failures are attached to the raised error.
    """
    validate_relative_path(filename, field="filename")
    directory = _verify_output_dir(directory)
    if os.name != "nt":
        dir_fd = _posix_open_dir(directory)
        tmp_name = ".%s.%s.tmp" % (filename, secrets.token_hex(8))
        cleanup_error: OSError | None = None
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except FileExistsError as exc:
                raise PathSafetyError("target_exists", path=str(directory / filename), code=conflict_code) from exc
            except OSError as exc:
                raise PathSafetyError("publish_failed", path=f"{filename}:{exc}", code=conflict_code) from exc
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
                tmp_name = ""
            except OSError as exc:
                cleanup_error = exc
                tmp_name = ""
            try:
                os.fsync(dir_fd)
            except OSError as exc:
                raise PathSafetyError("directory_fsync_failed", path=str(directory), code=conflict_code) from exc
        except BaseException as exc:
            if tmp_name:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError as cleanup_exc:
                    cleanup_error = cleanup_exc
            if cleanup_error is not None:
                raise PathSafetyError(
                    "publish_failed_with_cleanup_error",
                    path=f"{directory / filename}:{cleanup_error}",
                    code=conflict_code,
                ) from exc
            raise
        finally:
            os.close(dir_fd)
        if cleanup_error is not None:
            raise PathSafetyError(
                "temp_cleanup_failed", path=f"{tmp_name or filename}:{cleanup_error}", code=conflict_code
            )
        return

    fd, tmp_path = tempfile.mkstemp(prefix=".%s." % filename, suffix=".tmp", dir=str(directory))
    cleanup_error = None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.rename(tmp_path, str(directory / filename))
        except FileExistsError as exc:
            raise PathSafetyError("target_exists", path=str(directory / filename), code=conflict_code) from exc
        tmp_path = ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError as exc:
                cleanup_error = exc
    if cleanup_error is not None:
        raise PathSafetyError("temp_cleanup_failed", path=str(directory / filename), code=conflict_code)
