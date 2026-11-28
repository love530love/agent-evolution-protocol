<#
  Enumerate the real visible top-level windows of a client process.

  Get-Process exposes one cached MainWindowHandle/MainWindowTitle pair, and
  Electron clients may point it at a hidden helper window whose title is empty
  (measured on Doubao 2026-11-29: handle 131820 with no title while the real
  conversation window carried "短剧制作建议 - 豆包").  EnumWindows reports every
  visible, unowned, non-tool top-level window, so an exact title can still
  anchor the original session.
#>
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class AepWindowFinder {
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, System.Text.StringBuilder lpString, int nMaxCount);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
  [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);
  [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr hWnd, int nIndex);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
  public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }
  public static string WindowTitle(IntPtr hWnd) {
    var sb = new System.Text.StringBuilder(512);
    GetWindowText(hWnd, sb, sb.Capacity);
    return sb.ToString();
  }
  public static long WindowArea(IntPtr hWnd) {
    RECT rect;
    if (!GetWindowRect(hWnd, out rect)) return 0;
    return (long)Math.Max(0, rect.Right - rect.Left) * Math.Max(0, rect.Bottom - rect.Top);
  }
  public static IntPtr[] VisibleWindows(uint pid) {
    var result = new List<IntPtr>();
    EnumWindows(delegate(IntPtr hWnd, IntPtr lParam) {
      uint windowPid;
      GetWindowThreadProcessId(hWnd, out windowPid);
      if (windowPid != pid) return true;
      if (!IsWindowVisible(hWnd)) return true;
      if (GetWindow(hWnd, 4) != IntPtr.Zero) return true;
      if ((GetWindowLong(hWnd, -20) & 0x80) != 0) return true;
      if (WindowTitle(hWnd).Length == 0) return true;
      result.Add(hWnd);
      return true;
    }, IntPtr.Zero);
    return result.ToArray();
  }
}
'@

function Get-AepVisibleWindows {
  param([string]$ProcessName)
  $result = @()
  foreach ($proc in @(Get-Process -Name $ProcessName -ErrorAction SilentlyContinue)) {
    $path = ''
    try { if ($proc.Path) { $path = [string]$proc.Path } } catch { $path = '' }
    foreach ($hWnd in @([AepWindowFinder]::VisibleWindows([uint32]$proc.Id))) {
      $result += [pscustomobject]@{
        Pid   = $proc.Id
        Hwnd  = $hWnd
        Title = [AepWindowFinder]::WindowTitle($hWnd)
        Area  = [AepWindowFinder]::WindowArea($hWnd)
        Path  = $path
      }
    }
  }
  return , $result
}