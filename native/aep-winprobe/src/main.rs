// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//     http://www.apache.org/licenses/LICENSE-2.0
//! aep-winprobe: short-lived, strictly read-only Windows process/lock probe.
//!
//! Subcommands:
//!   aep-winprobe process-snapshot [--format json]
//!   aep-winprobe restart-manager-locks --path <file>
//!
//! Output contract: exactly one JSON document on stdout; diagnostics on stderr.

mod win32;

use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use win32::{
    GetLastError, GetProcessTimes, NtQueryInformationProcess, OpenProcess, Process32FirstW,
    Process32NextW, ProcessIdToSessionId, QueryFullProcessImageNameW, OwnedHandle,
    RmSessionGuard, CreateToolhelp32Snapshot, RmGetList, RmRegisterResources, RmStartSession,
    ERROR_ACCESS_DENIED, ERROR_INVALID_PARAMETER, ERROR_MORE_DATA, ERROR_NOT_FOUND, ERROR_SUCCESS,
    FILETIME, HANDLE, PROCESSENTRY32W, RM_PROCESS_INFO, TH32CS_SNAPPROCESS,
    PROCESS_QUERY_LIMITED_INFORMATION,
};

const TOOL_VERSION: &str = "0.2.0";
const SCHEMA: &str = "aep-winprobe-v1";
const PROCESS_COMMAND_LINE_INFORMATION: u32 = 60;
const INITIAL_CMD_BUF: usize = 64 * 1024;
const MAX_CMD_BUF: usize = 1024 * 1024;
const STATUS_SUCCESS: i32 = 0;
const STATUS_INFO_LENGTH_MISMATCH: i32 = 0xC000_0004u32 as i32;
const STATUS_BUFFER_TOO_SMALL: i32 = 0xC000_0023u32 as i32;
const STATUS_ACCESS_DENIED_NT: i32 = 0xC000_0022u32 as i32;

/// Append a string as a strict RFC 8259 JSON string literal.
fn push_json_str(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn json_str_or_null(out: &mut String, val: Option<&str>) {
    match val {
        Some(s) => push_json_str(out, s),
        None => out.push_str("null"),
    }
}

fn json_u64_or_null(out: &mut String, val: Option<u64>) {
    match val {
        Some(v) => out.push_str(&v.to_string()),
        None => out.push_str("null"),
    }
}

/// Convert days since 1970-01-01 to civil (year, month, day) UTC.
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m as u32, d as u32)
}

fn now_rfc3339_utc() -> String {
    let dur = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let secs = dur.as_secs() as i64;
    let millis = dur.subsec_millis();
    let days = secs.div_euclid(86_400);
    let day_secs = secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = day_secs / 3600;
    let minute = (day_secs % 3600) / 60;
    let second = day_secs % 60;
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}Z",
        year, month, day, hour, minute, second, millis
    )
}

fn classify_open_error(err: u32) -> &'static str {
    match err {
        ERROR_ACCESS_DENIED => "access_denied",
        ERROR_INVALID_PARAMETER | ERROR_NOT_FOUND => "exited",
        _ => "open_failed",
    }
}

fn query_creation_time(h: HANDLE) -> Option<u64> {
    let mut created = FILETIME::default();
    let mut exited = FILETIME::default();
    let mut kernel = FILETIME::default();
    let mut user = FILETIME::default();
    let ok = unsafe {
        GetProcessTimes(
            h,
            &mut created,
            &mut exited,
            &mut kernel,
            &mut user,
        )
    };
    if ok != 0 {
        Some(created.as_u64())
    } else {
        None
    }
}

fn query_image_path(h: HANDLE) -> (Option<String>, &'static str) {
    let mut buf = vec![0u16; 4096];
    let mut size: u32 = buf.len() as u32;
    let ok = unsafe { QueryFullProcessImageNameW(h, 0, buf.as_mut_ptr(), &mut size) };
    if ok != 0 {
        let len = (size as usize).min(buf.len());
        if len == 0 {
            return (None, "empty");
        }
        let s = String::from_utf16_lossy(&buf[..len]);
        return (Some(s), "ok");
    }
    let err = unsafe { GetLastError() };
    (None, classify_open_error(err))
}

/// Validate a returned UNICODE_STRING against our owned buffer layout.
///
/// Returns the byte offset of the string data within `buf` on success, or a
/// stable error status on failure. The string data must never overlap the
/// 16-byte UNICODE_STRING header at bytes [0, 16) of our buffer, must be
/// UTF-16 aligned, and must fit completely inside the allocated buffer.
fn cmd_string_offset(buf_len: usize, length: usize, max_length: usize, ptr_addr: usize, base: usize) -> Result<usize, &'static str> {
    if length == 0 {
        return Err("empty");
    }
    if length > max_length || length % 2 != 0 || length > 65_536 {
        return Err("invalid_string");
    }
    if ptr_addr == 0 || ptr_addr < base {
        return Err("invalid_string");
    }
    let offset = ptr_addr - base;
    if offset < 16 || offset % 2 != 0 {
        return Err("invalid_string");
    }
    let end = match offset.checked_add(length) {
        Some(e) => e,
        None => return Err("invalid_string"),
    };
    if offset >= buf_len || end > buf_len {
        return Err("invalid_string");
    }
    Ok(offset)
}

/// Validate `ReturnLength` for class 60 (`UNICODE_STRING` lives in caller buffer).
///
/// Some Windows builds leave `ret_len == 0` on `STATUS_SUCCESS` for class 60; in
/// that case fall back to the caller's buffer length.  A non-zero `ret_len` larger
/// than our allocation or smaller than the 16-byte header is rejected outright
/// (never clamped with `min()`), so string offsets are only checked against the
/// kernel-reported valid prefix.
fn effective_return_len(ret_len: u32, buf_len: usize) -> Option<usize> {
    let reported = ret_len as usize;
    if reported > buf_len {
        return None;
    }
    let effective = if reported == 0 { buf_len } else { reported };
    if effective < 16 {
        return None;
    }
    Some(effective)
}

/// Query ProcessCommandLineInformation (class 60) with strict bounds checks.
///
/// Unlike naive ctypes readers, we NEVER dereference a pointer outside the
/// local buffer we own. Every length, alignment and range check is performed
/// before converting the UTF-16LE bytes into a Rust slice of u16.
fn query_command_line(h: HANDLE) -> (Option<String>, &'static str, Option<u32>) {
    unsafe {
        let mut ret_len: u32 = 0;
        let mut buf = vec![0u8; INITIAL_CMD_BUF];
        let mut st = NtQueryInformationProcess(
            h,
            PROCESS_COMMAND_LINE_INFORMATION,
            buf.as_mut_ptr() as *mut core::ffi::c_void,
            buf.len() as u32,
            &mut ret_len,
        );
        if st != STATUS_SUCCESS
            && (st == STATUS_INFO_LENGTH_MISMATCH
                || st == STATUS_BUFFER_TOO_SMALL
                || (ret_len as usize) > buf.len())
        {
            let needed = (ret_len as usize).max(INITIAL_CMD_BUF * 2);
            if needed > MAX_CMD_BUF {
                return (None, "too_large", Some(st as u32));
            }
            buf = vec![0u8; needed];
            ret_len = 0;
            st = NtQueryInformationProcess(
                h,
                PROCESS_COMMAND_LINE_INFORMATION,
                buf.as_mut_ptr() as *mut core::ffi::c_void,
                buf.len() as u32,
                &mut ret_len,
            );
        }
        if st != STATUS_SUCCESS {
            if st == STATUS_ACCESS_DENIED_NT {
                return (None, "access_denied", Some(st as u32));
            }
            return (None, "query_failed", Some(st as u32));
        }
        // UNICODE_STRING on x64: Length @0 (u16), MaximumLength @2 (u16), Buffer @8 (usize).
        let effective_len = match effective_return_len(ret_len, buf.len()) {
            Some(v) => v,
            None => return (None, "invalid_string", None),
        };
        let length = u16::from_le_bytes([buf[0], buf[1]]) as usize;
        let max_length = u16::from_le_bytes([buf[2], buf[3]]) as usize;
        let mut ptr_bytes = [0u8; 8];
        ptr_bytes.copy_from_slice(&buf[8..16]);
        let ptr_addr = usize::from_le_bytes(ptr_bytes);

        let base = buf.as_ptr() as usize;
        let offset = match cmd_string_offset(effective_len, length, max_length, ptr_addr, base) {
            Ok(off) => off,
            Err("empty") => return (None, "empty", None),
            Err(reason) => return (None, reason, None),
        };
        let end = offset + length;
        let mut units = Vec::with_capacity(length / 2);
        for pair in buf[offset..end].chunks_exact(2) {
            units.push(u16::from_le_bytes([pair[0], pair[1]]));
        }
        let s = String::from_utf16_lossy(&units);
        let s = s.trim_end_matches('\u{0}');
        if s.is_empty() {
            (None, "empty", None)
        } else {
            (Some(s.to_string()), "ok", None)
        }
    }
}

fn enumerate_process_ids() -> Result<Vec<(u32, u32)>, u32> {
    let snap_raw = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
    let snap = OwnedHandle::from_raw(snap_raw).ok_or_else(|| unsafe { GetLastError() })?;
    let mut out = Vec::with_capacity(1024);
    unsafe {
        let mut entry = PROCESSENTRY32W::zeroed();
        if Process32FirstW(snap.raw(), &mut entry) != 0 {
            loop {
                out.push((entry.th32ProcessID, entry.th32ParentProcessID));
                entry = PROCESSENTRY32W::zeroed();
                if Process32NextW(snap.raw(), &mut entry) == 0 {
                    break;
                }
            }
        }
    }
    Ok(out)
}

fn process_snapshot_json() -> String {
    let started = now_rfc3339_utc();
    let pids = enumerate_process_ids().unwrap_or_default();
    let mut body = String::with_capacity(pids.len() * 220);
    body.push('[');
    for (idx, (pid, ppid)) in pids.iter().enumerate() {
        if idx > 0 {
            body.push(',');
        }
        let mut session_id: u32 = 0;
        let session_ok = unsafe { ProcessIdToSessionId(*pid, &mut session_id) } != 0;
        let handle_raw = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, *pid) };
        let handle = OwnedHandle::from_raw(handle_raw);
        let open_err = if handle.is_none() {
            unsafe { GetLastError() }
        } else {
            0
        };

        let (proc_status, creation, image_path, image_status, cmd, cmd_status, cmd_err) =
            match &handle {
                Some(h) => {
                    let creation = query_creation_time(h.raw());
                    let (image_path, image_status) = query_image_path(h.raw());
                    let (cmd, cmd_status, cmd_err) = query_command_line(h.raw());
                    let proc_status = if creation.is_some() { "ok" } else { "open_failed" };
                    (
                        proc_status,
                        creation,
                        image_path,
                        image_status,
                        cmd,
                        cmd_status,
                        cmd_err,
                    )
                }
                None => {
                    let reason = classify_open_error(open_err);
                    (reason, None, None, reason, None, reason, None)
                }
            };

        body.push_str("{\"pid\":");
        body.push_str(&pid.to_string());
        body.push_str(",\"ppid\":");
        body.push_str(&ppid.to_string());
        body.push_str(",\"status\":");
        push_json_str(&mut body, proc_status);
        body.push_str(",\"open_error\":");
        body.push_str(&open_err.to_string());
        body.push_str(",\"creation_time_filetime\":");
        json_u64_or_null(&mut body, creation);
        body.push_str(",\"session_id\":");
        if session_ok {
            body.push_str(&session_id.to_string());
        } else {
            body.push_str("null");
        }
        body.push_str(",\"image_path\":");
        json_str_or_null(&mut body, image_path.as_deref());
        body.push_str(",\"image_path_status\":");
        push_json_str(&mut body, image_status);
        body.push_str(",\"command_line\":");
        json_str_or_null(&mut body, cmd.as_deref());
        body.push_str(",\"command_line_status\":");
        push_json_str(&mut body, cmd_status);
        body.push_str(",\"command_line_error\":");
        match cmd_err {
            Some(c) => body.push_str(&c.to_string()),
            None => body.push_str("null"),
        }
        body.push('}');
    }
    body.push(']');
    let ended = now_rfc3339_utc();

    let mut out = String::with_capacity(body.len() + 256);
    out.push_str("{\"schema\":");
    push_json_str(&mut out, SCHEMA);
    out.push_str(",\"tool_version\":");
    push_json_str(&mut out, TOOL_VERSION);
    out.push_str(",\"command\":\"process-snapshot\",\"sample_started_at\":");
    push_json_str(&mut out, &started);
    out.push_str(",\"sample_ended_at\":");
    push_json_str(&mut out, &ended);
    out.push_str(",\"status\":\"ok\",\"process_count\":");
    out.push_str(&pids.len().to_string());
    out.push_str(",\"processes\":");
    out.push_str(&body);
    out.push('}');
    out
}

fn utf16_fixed_str(buf: &[u16]) -> String {
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    String::from_utf16_lossy(&buf[..end])
}

fn session_key_wide() -> Vec<u16> {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let pid = std::process::id() as u128;
    let stack_marker = &nanos as *const u128 as usize as u128;
    let seed = nanos ^ (pid << 64) ^ stack_marker.rotate_left(29);
    let hex = format!("{:032x}", seed);
    let mut wide: Vec<u16> = hex.encode_utf16().collect();
    wide.truncate(32);
    while wide.len() < 32 {
        wide.push('0' as u16);
    }
    wide.push(0); // CCH_RM_SESSION_KEY (32) + NUL terminator
    wide
}

fn restart_manager_locks_json(path_arg: &str) -> String {
    let start = Instant::now();
    let abs_path: PathBuf = std::path::absolute(Path::new(path_arg))
        .unwrap_or_else(|_| PathBuf::from(path_arg));
    let wide_path: Vec<u16> = abs_path
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();

    let mut session: u32 = 0;
    let mut key = session_key_wide();
    let st_start = unsafe { RmStartSession(&mut session, 0, key.as_mut_ptr()) };
    if st_start != ERROR_SUCCESS {
        let ms = start.elapsed().as_secs_f64() * 1000.0;
        return rm_result_json(
            path_arg,
            "error",
            &[],
            st_start,
            ms,
            Some(&format!("RmStartSession failed with Win32 code {}", st_start)),
        );
    }
    let guard = RmSessionGuard::new(session);

    let file_ptrs: [*const u16; 1] = [wide_path.as_ptr()];
    let st_reg = unsafe {
        RmRegisterResources(
            guard.handle(),
            1,
            file_ptrs.as_ptr(),
            0,
            std::ptr::null(),
            0,
            std::ptr::null(),
        )
    };
    if st_reg != ERROR_SUCCESS {
        let ms = start.elapsed().as_secs_f64() * 1000.0;
        return rm_result_json(
            path_arg,
            "error",
            &[],
            st_reg,
            ms,
            Some(&format!("RmRegisterResources failed with Win32 code {}", st_reg)),
        );
    }

    let mut needed: u32 = 0;
    let mut count: u32 = 0;
    let mut reboot_reasons: u32 = 0;
    let st_first = unsafe {
        RmGetList(
            guard.handle(),
            &mut needed,
            &mut count,
            std::ptr::null_mut(),
            &mut reboot_reasons,
        )
    };

    if st_first == ERROR_SUCCESS && needed == 0 && count == 0 {
        let ms = start.elapsed().as_secs_f64() * 1000.0;
        return rm_result_json(path_arg, "ok", &[], ERROR_SUCCESS, ms, None);
    }
    if st_first != ERROR_SUCCESS && st_first != ERROR_MORE_DATA {
        let ms = start.elapsed().as_secs_f64() * 1000.0;
        return rm_result_json(
            path_arg,
            "error",
            &[],
            st_first,
            ms,
            Some(&format!("RmGetList sizing call failed with Win32 code {}", st_first)),
        );
    }

    let mut cap: usize = (needed.max(count).max(1) as usize).min(4096);
    let mut final_status: u32 = st_first;
    let mut holders: Vec<RM_PROCESS_INFO> = Vec::new();
    let mut succeeded = false;
    for _attempt in 0..3 {
        let mut buf = vec![RM_PROCESS_INFO::zeroed(); cap];
        let mut n_needed: u32 = cap as u32;
        let mut n_info: u32 = cap as u32;
        let mut rb: u32 = 0;
        let st = unsafe {
            RmGetList(
                guard.handle(),
                &mut n_needed,
                &mut n_info,
                buf.as_mut_ptr(),
                &mut rb,
            )
        };
        final_status = st;
        if st == ERROR_SUCCESS {
            let n = (n_info as usize).min(buf.len());
            holders = buf[..n].to_vec();
            succeeded = true;
            break;
        } else if st == ERROR_MORE_DATA {
            let required = n_needed.max(n_info);
            if required > 0 && (required as usize) > buf.len() {
                cap = (required as usize).min(8192);
                continue;
            }
            let n = (n_info as usize).min(buf.len());
            holders = buf[..n].to_vec();
            succeeded = true;
            break;
        } else {
            break;
        }
    }

    let ms = start.elapsed().as_secs_f64() * 1000.0;
    if succeeded {
        rm_result_json(path_arg, "ok", &holders, final_status, ms, None)
    } else {
        rm_result_json(
            path_arg,
            "error",
            &[],
            final_status,
            ms,
            Some(&format!("RmGetList failed with Win32 code {}", final_status)),
        )
    }
}

fn rm_result_json(
    path_arg: &str,
    status: &str,
    holders: &[RM_PROCESS_INFO],
    rm_status: u32,
    query_ms: f64,
    error: Option<&str>,
) -> String {
    let mut out = String::with_capacity(256 + holders.len() * 180);
    out.push_str("{\"schema\":");
    push_json_str(&mut out, SCHEMA);
    out.push_str(",\"tool_version\":");
    push_json_str(&mut out, TOOL_VERSION);
    out.push_str(",\"command\":\"restart-manager-locks\",\"path\":");
    push_json_str(&mut out, path_arg);
    out.push_str(",\"status\":");
    push_json_str(&mut out, status);
    out.push_str(",\"holders\":[");
    for (i, h) in holders.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        let app_name = utf16_fixed_str(&h.strAppName);
        let svc_name = utf16_fixed_str(&h.strServiceShortName);
        out.push_str("{\"pid\":");
        out.push_str(&h.Process.dwProcessId.to_string());
        out.push_str(",\"creation_time_filetime\":");
        out.push_str(&h.Process.ProcessStartTime.as_u64().to_string());
        out.push_str(",\"application_name\":");
        push_json_str(&mut out, &app_name);
        out.push_str(",\"service_status\":");
        push_json_str(&mut out, &svc_name);
        out.push_str(",\"application_type\":");
        out.push_str(&h.ApplicationType.to_string());
        out.push_str(",\"app_status\":");
        out.push_str(&h.AppStatus.to_string());
        out.push_str(",\"restartable\":");
        out.push_str(if h.bRestartable != 0 { "true" } else { "false" });
        out.push('}');
    }
    out.push_str("],\"restart_manager_status\":");
    out.push_str(&rm_status.to_string());
    out.push_str(",\"query_ms\":");
    out.push_str(&format!("{:.3}", query_ms));
    out.push_str(",\"error\":");
    json_str_or_null(&mut out, error);
    out.push('}');
    out
}

fn print_usage() {
    eprintln!(
        "usage:\n  aep-winprobe process-snapshot [--format json]\n  aep-winprobe restart-manager-locks --path <file>"
    );
}

fn main() {
    let args: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|s| s.to_string_lossy().into_owned())
        .collect();
    if args.is_empty() {
        print_usage();
        std::process::exit(2);
    }
    match args[0].as_str() {
        "process-snapshot" => {
            let mut i = 1;
            while i < args.len() {
                if args[i] == "--format" {
                    if i + 1 >= args.len() || args[i + 1] != "json" {
                        eprintln!("only --format json is supported");
                        std::process::exit(2);
                    }
                    i += 2;
                } else if args[i] == "--format=json" {
                    i += 1;
                } else {
                    eprintln!("unknown argument: {}", args[i]);
                    print_usage();
                    std::process::exit(2);
                }
            }
            let json = process_snapshot_json();
            println!("{}", json);
        }
        "restart-manager-locks" => {
            let mut path: Option<String> = None;
            let mut i = 1;
            while i < args.len() {
                if args[i] == "--path" {
                    if i + 1 >= args.len() {
                        eprintln!("--path requires a value");
                        std::process::exit(2);
                    }
                    path = Some(args[i + 1].clone());
                    i += 2;
                } else if let Some(rest) = args[i].strip_prefix("--path=") {
                    path = Some(rest.to_string());
                    i += 1;
                } else {
                    eprintln!("unknown argument: {}", args[i]);
                    print_usage();
                    std::process::exit(2);
                }
            }
            match path {
                Some(p) if !p.is_empty() => {
                    let json = restart_manager_locks_json(&p);
                    println!("{}", json);
                }
                _ => {
                    eprintln!("--path <file> is required");
                    print_usage();
                    std::process::exit(2);
                }
            }
        }
        _ => {
            eprintln!("unknown subcommand: {}", args[0]);
            print_usage();
            std::process::exit(2);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_string_escapes_quotes_backslashes_and_controls() {
        let mut out = String::new();
        push_json_str(&mut out, "a\"b\\c\nd\te\u{0000}\u{001f}中");
        assert_eq!(out, "\"a\\\"b\\\\c\\nd\\te\\u0000\\u001f中\"");
    }

    #[test]
    fn json_null_helpers_and_civil_epoch_and_leap_rules() {
        let mut out = String::new();
        json_str_or_null(&mut out, None);
        assert_eq!(out, "null");
        out.clear();
        json_u64_or_null(&mut out, Some(42));
        assert_eq!(out, "42");
        out.clear();
        json_u64_or_null(&mut out, None);
        assert_eq!(out, "null");

        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(-1), (1969, 12, 31));
        assert_eq!(civil_from_days(31), (1970, 2, 1));
        assert_eq!(civil_from_days(31 + 28), (1970, 3, 1));
        // 2000-02-29 is day 11016 (leap because divisible by 400); 1970->2000 = 30*365 + 7 leap days = 10957 to 2000-01-01.
        assert_eq!(civil_from_days(10957), (2000, 1, 1));
        assert_eq!(civil_from_days(10957 + 59), (2000, 2, 29));
        // 1900 was NOT a leap year: 1900-01-01 is day -25567.
        assert_eq!(civil_from_days(-25567), (1900, 1, 1));
        assert_eq!(civil_from_days(-25567 + 59), (1900, 3, 1));
    }

    #[test]
    fn cmd_string_bounds_reject_header_pointer_and_overflow_and_odd_lengths() {
        let base = 0x1000;
        // Valid string at offset 16, length 4 bytes.
        assert_eq!(cmd_string_offset(256, 4, 4, base + 16, base), Ok(16));
        // Pointer into the 16-byte UNICODE_STRING header must be refused.
        assert_eq!(cmd_string_offset(256, 4, 4, base, base), Err("invalid_string"));
        assert_eq!(cmd_string_offset(256, 4, 4, base + 14, base), Err("invalid_string"));
        // Odd byte length, length > max_length, and out-of-buffer end must fail.
        assert_eq!(cmd_string_offset(256, 3, 4, base + 16, base), Err("invalid_string"));
        assert_eq!(cmd_string_offset(256, 4, 2, base + 16, base), Err("invalid_string"));
        assert_eq!(cmd_string_offset(256, 4, 4, base + 254, base), Err("invalid_string"));
        assert_eq!(cmd_string_offset(256, 4, 4, base - 16, base), Err("invalid_string"));
        // usize overflow in offset + length must not panic.
        assert_eq!(cmd_string_offset(usize::MAX, 64, 64, usize::MAX - 8, 0), Err("invalid_string"));
        // Zero length is reported distinctly as empty.
        assert_eq!(cmd_string_offset(256, 0, 0, base + 16, base), Err("empty"));
    }

    #[test]
    fn effective_return_len_handles_zero_fallback_and_rejects_out_of_range() {
        assert_eq!(effective_return_len(0, 65536), Some(65536));
        assert_eq!(effective_return_len(128, 65536), Some(128));
        assert_eq!(effective_return_len(65536, 65536), Some(65536));
        assert_eq!(effective_return_len(65537, 65536), None);
        assert_eq!(effective_return_len(15, 65536), None);
        assert_eq!(effective_return_len(16, 65536), Some(16));
        assert_eq!(effective_return_len(0, 15), None);
        // String beyond ReturnLength (and beyond buffer) must be rejected.
        assert_eq!(cmd_string_offset(32, 4, 4, 0x1000 + 32, 0x1000), Err("invalid_string"));
        let eff = effective_return_len(24, 256).unwrap();
        assert_eq!(cmd_string_offset(eff, 4, 4, 0x1000 + 24, 0x1000), Err("invalid_string"));
        assert_eq!(cmd_string_offset(eff, 4, 4, 0x1000 + 16, 0x1000), Ok(16));
    }

    #[test]
    fn open_error_classification_never_conflates_exited_with_denied() {
        assert_eq!(classify_open_error(ERROR_ACCESS_DENIED), "access_denied");
        assert_eq!(classify_open_error(ERROR_INVALID_PARAMETER), "exited");
        assert_eq!(classify_open_error(ERROR_NOT_FOUND), "exited");
        assert_eq!(classify_open_error(999), "open_failed");
    }

    #[test]
    fn timestamp_has_expected_rfc3339_millis_shape() {
        let ts = now_rfc3339_utc();
        assert_eq!(ts.len(), 24);
        assert!(ts.ends_with('Z'));
        assert_eq!(&ts[4..5], "-");
        assert_eq!(&ts[10..11], "T");
        assert_eq!(&ts[19..20], ".");
    }
}
