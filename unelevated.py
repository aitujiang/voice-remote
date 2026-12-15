# -*- coding: utf-8 -*-
"""
以降权方式启动程序：借用 explorer.exe 的登录令牌创建进程。
这样启动的应用是"普通用户"权限，等价于用户自己双击。
"""
import ctypes
import os
import subprocess
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_DUPLICATE = 0x0002
TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_QUERY = 0x0008
TOKEN_IMPERSONATE = 0x0004

MAXIMUM_ALLOWED = 0x02000000
SecurityImpersonation = 2
TokenPrimary = 1
LOGON_WITH_PROFILE = 0x00000001
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NEW_CONSOLE = 0x00000010


class STARTUPINFO(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


def _explorer_pid():
    """桌面 shell（explorer.exe）的 pid —— 用 GetShellWindow，最可靠"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.GetShellWindow()
        if hwnd:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd),
                                            ctypes.byref(pid))
            if pid.value:
                return int(pid.value)
    except Exception:
        pass

    # 方案2：psutil
    try:
        import psutil
        for p in psutil.process_iter(['name', 'pid']):
            try:
                if ((p.info.get('name') or '').lower() == 'explorer.exe'
                        and p.info.get('pid')):
                    return int(p.info['pid'])
            except Exception:
                continue
    except Exception:
        pass

    # 方案3：tasklist
    try:
        import subprocess as sp
        out = sp.run(["tasklist", "/FI", "IMAGENAME eq explorer.exe",
                      "/FO", "CSV", "/NH"],
                     capture_output=True, timeout=10)
        txt = out.stdout.decode("gbk", errors="ignore")
        for ln in txt.splitlines():
            cells = [c.strip('"') for c in ln.split('","')]
            if len(cells) >= 2 and cells[1].isdigit():
                return int(cells[1])
    except Exception:
        pass
    return 0


def _enable_privilege(name):
    """给当前进程启用某个特权（如 SeImpersonatePrivilege）"""
    try:
        TOKEN_ADJUST_PRIVILEGES = 0x0020
        TOKEN_QUERY = 0x0008
        SE_PRIVILEGE_ENABLED = 0x00000002

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD),
                        ("HighPart", wintypes.LONG)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID),
                        ("Attributes", wintypes.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [("PrivilegeCount", wintypes.DWORD),
                        ("Privileges", LUID_AND_ATTRIBUTES * 1)]

        hTok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(),
                                         TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
                                         ctypes.byref(hTok)):
            return False
        luid = LUID()
        if not advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
            kernel32.CloseHandle(hTok)
            return False
        tp = TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
        r = advapi32.AdjustTokenPrivileges(hTok, False, ctypes.byref(tp), 0, None, None)
        kernel32.CloseHandle(hTok)
        return bool(r)
    except Exception:
        return False


def launch_as_user(exe, args=None):
    """
    用 explorer 的令牌启动（降权到普通用户）。
    返回 (成功?, 说明)
    """
    if not os.path.isfile(exe):
        return False, f"文件不存在：{exe}"

    pid = _explorer_pid()
    if not pid:
        return False, "找不到 explorer.exe"

    # 启用所需特权
    _enable_privilege("SeImpersonatePrivilege")
    _enable_privilege("SeAssignPrimaryTokenPrivilege")
    _enable_privilege("SeIncreaseQuotaPrivilege")

    hProc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hProc:
        return False, f"OpenProcess 失败 (err={ctypes.get_last_error()})"

    hTok = wintypes.HANDLE()
    ok = advapi32.OpenProcessToken(
        hProc, TOKEN_DUPLICATE | TOKEN_ASSIGN_PRIMARY | TOKEN_QUERY | TOKEN_IMPERSONATE,
        ctypes.byref(hTok))
    if not ok:
        kernel32.CloseHandle(hProc)
        return False, f"OpenProcessToken 失败 (err={ctypes.get_last_error()})"

    hDup = wintypes.HANDLE()
    ok = advapi32.DuplicateTokenEx(
        hTok, MAXIMUM_ALLOWED, None, SecurityImpersonation, TokenPrimary,
        ctypes.byref(hDup))
    kernel32.CloseHandle(hTok)
    if not ok:
        kernel32.CloseHandle(hProc)
        return False, f"DuplicateTokenEx 失败 (err={ctypes.get_last_error()})"

    si = STARTUPINFO()
    si.cb = ctypes.sizeof(STARTUPINFO)
    pi = PROCESS_INFORMATION()

    cmd = f'"{exe}"'
    if args:
        cmd += " " + args
    cmd_buf = ctypes.create_unicode_buffer(cmd)
    cwd = os.path.dirname(exe) or None

    ok = advapi32.CreateProcessWithTokenW(
        hDup, LOGON_WITH_PROFILE, None, cmd_buf,
        CREATE_UNICODE_ENVIRONMENT, None, cwd,
        ctypes.byref(si), ctypes.byref(pi))

    err = ctypes.get_last_error()
    kernel32.CloseHandle(hDup)
    kernel32.CloseHandle(hProc)

    if not ok:
        return False, f"CreateProcessWithTokenW 失败 (err={err})"

    try:
        kernel32.CloseHandle(pi.hThread)
        kernel32.CloseHandle(pi.hProcess)
    except Exception:
        pass
    return True, f"已以普通用户身份启动 (pid={pi.dwProcessId})"


if __name__ == "__main__":
    import sys
    import time
    if len(sys.argv) < 2:
        print("用法: python unelevated.py <exe路径>")
        sys.exit(1)
    ok, msg = launch_as_user(sys.argv[1])
    print(("OK  " if ok else "XX  ") + msg)
    time.sleep(3)
