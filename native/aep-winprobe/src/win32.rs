// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//     http://www.apache.org/licenses/LICENSE-2.0
//! Minimal Win32 / NT / Restart Manager FFI bindings for read-only inspection.
//!
//! Zero third-party crates. Every struct layout is checked with compile-time
//! assertions so 64-bit pointer alignment never silently drifts.

#![allow(non_snake_case, non_camel_case_types, dead_code)]

use core::ffi::c_void;

pub type HANDLE = *mut c_void;
pub type BOOL = i32;
pub type DWORD = u32;

pub const TH32CS_SNAPPROCESS: DWORD = 0x0000_0002;
pub const PROCESS_QUERY_LIMITED_INFORMATION: DWORD = 0x1000;
pub const ERROR_SUCCESS: DWORD = 0;
pub const ERROR_MORE_DATA: DWORD = 234;
pub const ERROR_ACCESS_DENIED: DWORD = 5;
pub const ERROR_INVALID_PARAMETER: DWORD = 87;
pub const ERROR_NOT_FOUND: DWORD = 1168;

pub fn invalid_handle_value() -> HANDLE {
    -1isize as HANDLE
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct FILETIME {
    pub dwLowDateTime: u32,
    pub dwHighDateTime: u32,
}

impl FILETIME {
    pub fn as_u64(&self) -> u64 {
        ((self.dwHighDateTime as u64) << 32) | (self.dwLowDateTime as u64)
    }
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct PROCESSENTRY32W {
    pub dwSize: u32,
    pub cntUsage: u32,
    pub th32ProcessID: u32,
    pub th32DefaultHeapID: usize,
    pub th32ModuleID: u32,
    pub cntThreads: u32,
    pub th32ParentProcessID: u32,
    pub pcPriClassBase: i32,
    pub dwFlags: u32,
    pub szExeFile: [u16; 260],
}

impl PROCESSENTRY32W {
    pub fn zeroed() -> Self {
        Self {
            dwSize: core::mem::size_of::<Self>() as u32,
            cntUsage: 0,
            th32ProcessID: 0,
            th32DefaultHeapID: 0,
            th32ModuleID: 0,
            cntThreads: 0,
            th32ParentProcessID: 0,
            pcPriClassBase: 0,
            dwFlags: 0,
            szExeFile: [0u16; 260],
        }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct RM_UNIQUE_PROCESS {
    pub dwProcessId: DWORD,
    pub ProcessStartTime: FILETIME,
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct RM_PROCESS_INFO {
    pub Process: RM_UNIQUE_PROCESS,
    pub strAppName: [u16; 256],
    pub strServiceShortName: [u16; 64],
    pub ApplicationType: i32,
    pub AppStatus: u32,
    pub TSSessionId: DWORD,
    pub bRestartable: BOOL,
}

impl RM_PROCESS_INFO {
    pub fn zeroed() -> Self {
        Self {
            Process: RM_UNIQUE_PROCESS::default(),
            strAppName: [0u16; 256],
            strServiceShortName: [0u16; 64],
            ApplicationType: 0,
            AppStatus: 0,
            TSSessionId: 0,
            bRestartable: 0,
        }
    }
}

// Compile-time ABI layout guards for x86_64 MSVC target.
const _: () = assert!(core::mem::size_of::<PROCESSENTRY32W>() == 568);
const _: () = assert!(core::mem::offset_of!(PROCESSENTRY32W, th32DefaultHeapID) == 16);
const _: () = assert!(core::mem::offset_of!(PROCESSENTRY32W, szExeFile) == 44);
const _: () = assert!(core::mem::size_of::<FILETIME>() == 8);
const _: () = assert!(core::mem::size_of::<RM_UNIQUE_PROCESS>() == 12);
const _: () = assert!(core::mem::offset_of!(RM_UNIQUE_PROCESS, ProcessStartTime) == 4);
const _: () = assert!(core::mem::size_of::<RM_PROCESS_INFO>() == 668);
const _: () = assert!(core::mem::offset_of!(RM_PROCESS_INFO, strAppName) == 12);
const _: () = assert!(core::mem::offset_of!(RM_PROCESS_INFO, strServiceShortName) == 524);
const _: () = assert!(core::mem::offset_of!(RM_PROCESS_INFO, ApplicationType) == 652);

/// RAII guard for Win32 kernel handles.
pub struct OwnedHandle(HANDLE);

impl OwnedHandle {
    pub fn from_raw(h: HANDLE) -> Option<Self> {
        if h.is_null() || h == invalid_handle_value() {
            None
        } else {
            Some(Self(h))
        }
    }

    pub fn raw(&self) -> HANDLE {
        self.0
    }
}

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}

/// RAII guard guaranteeing every Restart Manager session is ended exactly once.
pub struct RmSessionGuard(Option<u32>);

impl RmSessionGuard {
    pub fn new(handle: u32) -> Self {
        Self(Some(handle))
    }

    pub fn handle(&self) -> u32 {
        self.0.unwrap_or(0)
    }
}

impl Drop for RmSessionGuard {
    fn drop(&mut self) {
        if let Some(h) = self.0.take() {
            unsafe {
                RmEndSession(h);
            }
        }
    }
}

#[link(name = "kernel32")]
extern "system" {
    pub fn CreateToolhelp32Snapshot(dwFlags: DWORD, th32ProcessID: DWORD) -> HANDLE;
    pub fn Process32FirstW(hSnapshot: HANDLE, lppe: *mut PROCESSENTRY32W) -> BOOL;
    pub fn Process32NextW(hSnapshot: HANDLE, lppe: *mut PROCESSENTRY32W) -> BOOL;
    pub fn OpenProcess(dwDesiredAccess: DWORD, bInheritHandle: BOOL, dwProcessId: DWORD) -> HANDLE;
    pub fn CloseHandle(hObject: HANDLE) -> BOOL;
    pub fn GetLastError() -> DWORD;
    pub fn GetProcessTimes(
        hProcess: HANDLE,
        lpCreationTime: *mut FILETIME,
        lpExitTime: *mut FILETIME,
        lpKernelTime: *mut FILETIME,
        lpUserTime: *mut FILETIME,
    ) -> BOOL;
    pub fn QueryFullProcessImageNameW(
        hProcess: HANDLE,
        dwFlags: DWORD,
        lpExeName: *mut u16,
        lpdwSize: *mut DWORD,
    ) -> BOOL;
    pub fn ProcessIdToSessionId(dwProcessId: DWORD, pSessionId: *mut DWORD) -> BOOL;
}

#[link(name = "ntdll")]
extern "system" {
    pub fn NtQueryInformationProcess(
        ProcessHandle: HANDLE,
        ProcessInformationClass: u32,
        ProcessInformation: *mut c_void,
        ProcessInformationLength: u32,
        ReturnLength: *mut u32,
    ) -> i32;
}

#[link(name = "rstrtmgr")]
extern "system" {
    pub fn RmStartSession(
        pSessionHandle: *mut u32,
        dwSessionFlags: DWORD,
        strSessionKey: *mut u16,
    ) -> DWORD;
    pub fn RmEndSession(dwSessionHandle: DWORD) -> DWORD;
    pub fn RmRegisterResources(
        dwSessionHandle: DWORD,
        nFiles: u32,
        rgsFileNames: *const *const u16,
        nApplications: u32,
        rgApplications: *const RM_UNIQUE_PROCESS,
        nServices: u32,
        rgsServiceNames: *const *const u16,
    ) -> DWORD;
    pub fn RmGetList(
        dwSessionHandle: DWORD,
        pnProcInfoNeeded: *mut u32,
        pnProcInfo: *mut u32,
        rgAffectedApps: *mut RM_PROCESS_INFO,
        lpdwRebootReasons: *mut DWORD,
    ) -> DWORD;
}
