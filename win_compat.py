"""Windows 11 相容層：終端機 UTF-8、Shell 指令組裝、子處理程序建立與處理程序樹清理。

此模組集中處理所有與作業系統相關的差異，讓 server.py 與 launcher.py 共用：
- ensure_utf8_stdio()：避免 cp950 / Big5 終端機輸出中文時亂碼或 UnicodeEncodeError
- build_shell_argv()：依 MCP_SHELL 組出 PowerShell / cmd 的實際執行參數
- spawn_shell()：以非同步方式啟動子處理程序（Windows 使用新處理程序群組、不跳出視窗）
- kill_process_tree() / kill_process_tree_sync()：以 taskkill /T /F 終止整個處理程序樹
- decode_output()：先以 UTF-8 解碼，失敗時退回系統 OEM 字碼頁（如 cp950）
"""

from __future__ import annotations

import asyncio
import base64
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"

# Windows CreateProcess 旗標（非 Windows 平台不會用到）
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000

# Windows 命令列長度上限為 32767 字元，保留安全餘量
_MAX_WINDOWS_CMDLINE = 32000

# PowerShell 執行前置：強制主控台輸入/輸出與管線編碼為 UTF-8，避免中文亂碼
_PS_UTF8_PREAMBLE = (
    "$ErrorActionPreference='Continue';"
    "$ProgressPreference='SilentlyContinue';"
    "try{[Console]::OutputEncoding=[System.Text.Encoding]::UTF8}catch{};"
    "try{[Console]::InputEncoding=[System.Text.Encoding]::UTF8}catch{};"
    "$OutputEncoding=[System.Text.Encoding]::UTF8;"
    "$PSDefaultParameterValues['*:Encoding']='utf8';\n"
)


def ensure_utf8_stdio() -> None:
    """將目前處理程序的 stdout / stderr 重新設定為 UTF-8（Windows 終端機防亂碼）。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        if hasattr(stream, "reconfigure") and (getattr(stream, "encoding", "") or "").lower() != "utf-8":
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if IS_WINDOWS:
        # 讓主控台本身也切換到 UTF-8 字碼頁（失敗不影響主流程）
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass


def get_shell_kind() -> str:
    """回傳目前使用的 Shell 種類：powershell（預設）、pwsh、cmd；非 Windows 為 posix。"""
    if not IS_WINDOWS:
        return "posix"
    kind = os.environ.get("MCP_SHELL", "powershell").strip().lower()
    if kind in {"cmd", "cmd.exe"}:
        return "cmd"
    if kind in {"pwsh", "pwsh.exe", "powershell7"}:
        return "pwsh"
    return "powershell"


def describe_shell() -> str:
    kind = get_shell_kind()
    return {
        "powershell": "Windows PowerShell 5.1 (powershell.exe)",
        "pwsh": "PowerShell 7+ (pwsh.exe)",
        "cmd": "命令提示字元 (cmd.exe)",
        "posix": "/bin/sh",
    }[kind]


def _system32() -> Path:
    return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"


def build_shell_argv(command: str) -> tuple[list[str] | str, bool]:
    """依 Shell 種類組出執行參數。

    回傳 (argv_or_cmdline, use_shell_string)。
    - PowerShell 系列：使用 -EncodedCommand（UTF-16LE Base64），完全避開引號跳脫問題。
    - cmd：回傳單一字串，交由 asyncio.create_subprocess_shell（即 COMSPEC /c）原樣解析，
      行為與手動在 cmd 視窗輸入一致。
    """
    kind = get_shell_kind()
    if kind in {"powershell", "pwsh"}:
        exe = "pwsh.exe" if kind == "pwsh" else str(_system32() / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        script = _PS_UTF8_PREAMBLE + command + "\nif ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }"
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        argv = [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
        if len(" ".join(argv)) > _MAX_WINDOWS_CMDLINE:
            raise ValueError("指令過長，超過 Windows 命令列長度上限，請拆分成較短的指令或改寫成腳本檔再執行。")
        return argv, False
    if kind == "cmd":
        cmdline = f"chcp 65001>nul & {command}"
        if len(cmdline) > _MAX_WINDOWS_CMDLINE:
            raise ValueError("指令過長，超過 Windows 命令列長度上限，請拆分成較短的指令或改寫成腳本檔再執行。")
        return cmdline, True
    return ["/bin/sh", "-c", command], False


def build_child_env() -> dict[str, str]:
    """子處理程序環境變數：強制 Python 子程式輸出 UTF-8。"""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if not IS_WINDOWS:
        extra = ["/usr/local/bin", "/opt/homebrew/bin", str(Path.home() / ".local" / "bin"), "/usr/bin", "/bin"]
        cur = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(extra + ([cur] if cur else []))
    return env


def _popen_platform_kwargs() -> dict[str, Any]:
    if IS_WINDOWS:
        return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}
    return {"start_new_session": True}


async def spawn_shell(
    command: str,
    cwd: str,
    *,
    stdout: Any = asyncio.subprocess.PIPE,
    stderr: Any = asyncio.subprocess.PIPE,
    env: dict[str, str] | None = None,
) -> asyncio.subprocess.Process:
    """以非同步方式在指定 Shell 中執行指令。stdin 一律接到 DEVNULL，避免互動式指令卡住。"""
    argv, use_shell_string = build_shell_argv(command)
    kwargs: dict[str, Any] = dict(
        cwd=cwd,
        env=env if env is not None else build_child_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        **_popen_platform_kwargs(),
    )
    if use_shell_string:
        # Windows 上 Popen(shell=True) 會組成：COMSPEC /c "<cmdline>"，cmd 會去掉外層引號後原樣執行。
        return await asyncio.create_subprocess_shell(str(argv), **kwargs)
    return await asyncio.create_subprocess_exec(*argv, **kwargs)


def kill_process_tree_sync(pid: int, *, force: bool = True) -> None:
    """同步終止整個處理程序樹（atexit 或啟動器清理時使用）。"""
    if not pid:
        return
    if IS_WINDOWS:
        args = [str(_system32() / "taskkill.exe"), "/PID", str(pid), "/T"]
        if force:
            args.append("/F")
        try:
            subprocess.run(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass
        return
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
        except OSError:
            pass


async def kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """非同步終止子處理程序與其所有後代，並等待回收。"""
    if proc.returncode is not None:
        return
    await asyncio.to_thread(kill_process_tree_sync, proc.pid)
    try:
        proc.kill()
    except (OSError, ProcessLookupError):
        pass


def _oem_encoding() -> str:
    if IS_WINDOWS:
        try:
            import ctypes

            return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
        except Exception:
            return "mbcs"
    return "utf-8"


def decode_output(data: bytes) -> str:
    """先以 UTF-8 嚴格解碼，失敗時退回系統 OEM 字碼頁（台灣一般為 cp950）。"""
    if not data:
        return ""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode(_oem_encoding())
    except (UnicodeDecodeError, LookupError):
        return data.decode("utf-8", errors="replace")
