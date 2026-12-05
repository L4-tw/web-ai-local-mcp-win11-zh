"""web-ai-local-mcp Windows 一鍵啟動器（由 start.bat 呼叫）。

流程：讀取 .env -> 檢查連接埠與工作區 -> 尋找 cloudflared -> 清理同埠舊實例 -> 取得金鑰
-> 啟動本機 MCP 服務並等待 /health -> 建立 Cloudflare 臨時隧道 -> 擷取網址並複製到剪貼簿
-> 即時播報 activity.log -> Ctrl+C 或關閉視窗時清理整個處理程序樹。

所有子處理程序都會加入 Windows Job Object（KILL_ON_JOB_CLOSE），即使直接關閉視窗也會一併結束。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from win_compat import CREATE_NO_WINDOW, IS_WINDOWS, ensure_utf8_stdio, kill_process_tree_sync

ensure_utf8_stdio()

SCRIPT_DIR = Path(__file__).resolve().parent
ENV_FILE = SCRIPT_DIR / ".env"
SERVER_SCRIPT = SCRIPT_DIR / "server.py"
MCP_LOG = SCRIPT_DIR / "mcp-server.log"
CF_LOG = SCRIPT_DIR / "cloudflared.log"
ACTIVITY_LOG = SCRIPT_DIR / "activity.log"
URL_FILE = SCRIPT_DIR / "last_mcp_url.txt"
DEFAULT_PORT = 18204
TUNNEL_RE = re.compile(r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com")
LINE = "=" * 70


def info(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# .env 安全載入（僅解析 KEY=VALUE，不執行任何內容）
# ---------------------------------------------------------------------------

def load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        os.environ[key] = val


# ---------------------------------------------------------------------------
# Windows Job Object：確保啟動器結束時，所有子處理程序一併終止
# ---------------------------------------------------------------------------

class _JobObject:
    def __init__(self) -> None:
        self.handle = None
        if not IS_WINDOWS:
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return
            limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            if not ok:
                kernel32.CloseHandle(job)
                return
            self._kernel32 = kernel32
            self.handle = job
        except Exception:
            self.handle = None

    def assign(self, proc: subprocess.Popen) -> bool:
        if not self.handle:
            return False
        try:
            return bool(self._kernel32.AssignProcessToJobObject(self.handle, int(proc._handle)))  # type: ignore[attr-defined]
        except Exception:
            return False


JOB = _JobObject()
CHILDREN: list[subprocess.Popen] = []


def spawn(args: list[str], log_path: Path, env: dict[str, str] | None = None) -> subprocess.Popen:
    log_fp = open(log_path, "wb")
    try:
        proc = subprocess.Popen(
            args,
            cwd=str(SCRIPT_DIR),
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=(CREATE_NO_WINDOW | 0x00000200) if IS_WINDOWS else 0,
        )
    finally:
        log_fp.close()
    JOB.assign(proc)
    CHILDREN.append(proc)
    return proc


def cleanup() -> None:
    alive = [p for p in CHILDREN if p.poll() is None]
    if not alive:
        return
    info("")
    info("正在安全關閉本機連線...")
    for p in reversed(alive):
        kill_process_tree_sync(p.pid)
        try:
            p.wait(timeout=5)
        except Exception:
            pass
    info("已中斷連線，可以安全關閉視窗。")


# ---------------------------------------------------------------------------
# 工具函式
# ---------------------------------------------------------------------------

def find_cloudflared() -> str:
    candidates: list[str] = []
    env_bin = os.environ.get("CLOUDFLARED_BIN", "").strip().strip('"')
    if env_bin:
        candidates.append(env_bin)
    found = shutil.which("cloudflared")
    if found:
        candidates.append(found)
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates += [
        str(Path(pf86) / "cloudflared" / "cloudflared.exe"),
        str(Path(pf) / "cloudflared" / "cloudflared.exe"),
        str(Path(local) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe") if local else "",
        str(SCRIPT_DIR / "bin" / "cloudflared.exe"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return ""


def listening_pids(port: int) -> list[int]:
    """以 netstat -ano 找出監聽指定 TCP 連接埠的 PID（不依賴額外套件）。"""
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"], capture_output=True, timeout=15,
            creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
        ).stdout.decode("ascii", errors="ignore")
    except Exception:
        return []
    pids: set[int] = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            if parts[1].rsplit(":", 1)[-1] == str(port) and parts[4].isdigit():
                pids.add(int(parts[4]))
    return sorted(pids)


def process_cmdline(pid: int) -> str:
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW,
        ).stdout
        return out.decode("utf-8", errors="replace").strip() or out.decode("mbcs", errors="replace").strip()
    except Exception:
        return ""


def http_ok(url: str, timeout: float = 2.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def copy_to_clipboard(text: str) -> bool:
    """複製到 Windows 剪貼簿。ASCII（隧道網址）走 clip.exe；含非 ASCII 時改用 PowerShell Set-Clipboard。

    注意：不可對 clip.exe 送入 UTF-16 BOM，實測 BOM 會被當成字元一起貼上（U+FEFF），導致網址無效。
    """
    try:
        if text.isascii():
            clip = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "clip.exe"
            subprocess.run([str(clip)], input=text.encode("ascii"), check=True, timeout=10,
                           creationflags=CREATE_NO_WINDOW)
        else:
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "Set-Clipboard -Value $env:WEB_AI_CLIP_TEXT"],
                env={**os.environ, "WEB_AI_CLIP_TEXT": text}, check=True, timeout=20,
                creationflags=CREATE_NO_WINDOW,
            )
        return True
    except Exception:
        return False


def tail_lines(path: Path, n: int = 20) -> str:
    try:
        data = path.read_bytes()[-16384:]
        return "\n".join(data.decode("utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def pause(no_pause: bool) -> None:
    if no_pause:
        return
    try:
        input("請按 Enter 鍵關閉此視窗...")
    except (EOFError, KeyboardInterrupt):
        pass


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run(args: argparse.Namespace) -> int:
    load_env_file(ENV_FILE)

    workspace = (os.environ.get("LOCAL_MCP_WORKSPACE") or os.environ.get("GEMINI_MCP_WORKSPACE") or str(Path.home())).strip().strip('"')
    workspace = os.path.expandvars(os.path.expanduser(workspace))
    port_raw = os.environ.get("MCP_PORT", str(DEFAULT_PORT)).strip()

    os.system("cls" if IS_WINDOWS else "clear")
    info("=" * 50)
    info("   web-ai-local-mcp：網頁 AI 本機開發橋接（Windows 版）")
    info("=" * 50)
    info("")

    # 0. 驗證連接埠
    if not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
        info(f"[錯誤] 無效的連接埠：{port_raw}（請在 .env 中設定 1-65535 之間的整數）")
        return 1
    port = int(port_raw)

    # 1. 檢查工作區是否存在（支援外接硬碟偵測）
    if not Path(workspace).is_dir():
        info("[錯誤] 找不到專案資料夾（若使用外接硬碟，請先接上硬碟後重試）：")
        info(f"       {workspace}")
        info("")
        info("[提示] 可在 .env 中設定 LOCAL_MCP_WORKSPACE=D:\\你的專案路徑")
        return 1
    info(f"[完成] 已偵測到工作區：{workspace}")

    # 2. 檢查 cloudflared
    cloudflared = ""
    if not args.local_only:
        cloudflared = find_cloudflared()
        if not cloudflared:
            info("[錯誤] 找不到 cloudflared，請先安裝：")
            info("       winget install --id Cloudflare.cloudflared -e")
            info("       （安裝後請重新開啟此視窗，或在 .env 設定 CLOUDFLARED_BIN=完整路徑）")
            return 1
        info(f"[完成] 已找到 cloudflared：{cloudflared}")

    # 3. 清理同連接埠的舊實例
    for pid in listening_pids(port):
        cmdline = process_cmdline(pid)
        if "server.py" in cmdline:
            info(f"[資訊] 偵測到舊的本機 MCP 服務（PID {pid}），正在重新啟動...")
            kill_process_tree_sync(pid)
        else:
            info(f"[錯誤] 本機連接埠 {port} 已被其他程式佔用（PID {pid}：{cmdline or '未知'}）。")
            return 1
    for _ in range(25):
        if not listening_pids(port):
            break
        time.sleep(0.2)

    # 4. 取得或產生 32 字元隨機金鑰
    child_env = os.environ.copy()
    child_env["LOCAL_MCP_WORKSPACE"] = workspace
    child_env["MCP_PORT"] = str(port)
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"
    try:
        secret = subprocess.run(
            [sys.executable, str(SERVER_SCRIPT), "--print-secret"],
            capture_output=True, env=child_env, timeout=60, cwd=str(SCRIPT_DIR),
            creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
        ).stdout.decode("utf-8", errors="replace").strip().splitlines()[-1].strip()
    except Exception:
        secret = ""
    if not secret:
        info("[錯誤] 產生或讀取 32 字元隨機金鑰失敗。")
        return 1

    # 5. 啟動本機 MCP 服務
    info(f"[啟動] 正在啟動本機 MCP 服務（127.0.0.1:{port}）...")
    server_args = [sys.executable, str(SERVER_SCRIPT), "--host", "127.0.0.1", "--port", str(port)]
    if os.environ.get("MCP_REQUIRE_CHANGE_SUMMARY", "0").strip().lower() in {"1", "true"}:
        server_args.append("--require-change-summary")
    if os.environ.get("MCP_ALLOW_GUI_SUDO", "0").strip().lower() in {"1", "true"}:
        server_args.append("--allow-gui-sudo")
    mcp_proc = spawn(server_args, MCP_LOG, env=child_env)

    ready = False
    for _ in range(60):
        if mcp_proc.poll() is not None:
            break
        if http_ok(f"http://127.0.0.1:{port}/health"):
            ready = True
            break
        time.sleep(0.3)
    if not ready:
        info("[錯誤] 本機 MCP 服務啟動失敗，記錄檔最後幾行如下：")
        info(tail_lines(MCP_LOG))
        return 1
    info("[完成] 本機 MCP 服務已就緒")

    monitor_url = f"http://127.0.0.1:{port}/activity"
    full_url = ""
    cf_proc = None

    # 6. 啟動 Cloudflare 臨時安全隧道（強制 HTTP/2，避免代理環境下 QUIC 斷線導致 530）
    if not args.local_only:
        info("[連線] 正在建立 Cloudflare 臨時安全隧道（HTTP/2 模式），請稍候幾秒...")
        cf_proc = spawn(
            [cloudflared, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{port}"],
            CF_LOG,
        )
        tunnel_base = ""
        for _ in range(90):
            if cf_proc.poll() is not None:
                break
            try:
                m = TUNNEL_RE.search(CF_LOG.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                m = None
            if m:
                tunnel_base = m.group(0)
                break
            time.sleep(0.5)
        if not tunnel_base:
            info("[錯誤] 無法取得 Cloudflare 隧道網址，請檢查網路或代理設定後重試。記錄檔如下：")
            info(tail_lines(CF_LOG))
            return 1
        full_url = f"{tunnel_base}/mcp/{secret}"
        copied = copy_to_clipboard(full_url)
        try:
            URL_FILE.write_text(full_url + "\n", encoding="utf-8")
        except OSError:
            pass

        info("")
        info(LINE)
        info("連線已成功啟動！請將下面這整行網址貼到網頁 AI 的自訂 MCP（Custom）：")
        info("")
        info(f"  {full_url}")
        info("")
        if copied:
            info("（已自動複製到 Windows 剪貼簿，建議等待 5～10 秒讓 DNS 生效後再貼上連線）")
        else:
            info("（自動複製到剪貼簿失敗，請手動選取上方網址複製）")
    else:
        info("")
        info(LINE)
        info("已以「僅本機模式」啟動（未建立 Cloudflare 隧道）。")

    info("")
    info("本機即時異動監控頁（僅限本機瀏覽器開啟，可依專案篩選並檢視紅綠 Diff）：")
    info(f"  {monitor_url}")
    info("")
    info("提示：")
    info("  1. Gemini 網頁版無法直接修改既有的 MCP 網址，重開隧道後請先刪除舊連線再重新新增。")
    info("  2. 連線後建議將應用程式權限設為「一律允許」，避免每次操作都跳出確認視窗。")
    info("  3. 用完請按 Ctrl + C 或直接關閉此視窗，即可安全中斷連線。")
    info(LINE)
    info("")
    info("即時操作播報（網頁 AI 修改檔案或執行指令時會立即顯示在下方）：")
    info("")

    if args.open_monitor:
        try:
            os.startfile(monitor_url)  # type: ignore[attr-defined]
        except Exception:
            pass

    # 7. 即時播報 activity.log，同時監控 MCP 服務與隧道狀態
    ACTIVITY_LOG.touch(exist_ok=True)
    pos = ACTIVITY_LOG.stat().st_size
    buf = b""
    while True:
        try:
            size = ACTIVITY_LOG.stat().st_size
            if size < pos:
                pos = 0
            if size > pos:
                with ACTIVITY_LOG.open("rb") as f:
                    f.seek(pos)
                    buf += f.read()
                    pos = f.tell()
                *lines, buf = buf.split(b"\n")
                for ln in lines:
                    info(ln.decode("utf-8", errors="replace").rstrip("\r"))
        except OSError:
            pass
        if mcp_proc.poll() is not None:
            info("")
            info("[警告] 本機 MCP 服務意外結束，記錄檔最後 15 行：")
            info(tail_lines(MCP_LOG, 15))
            return 1
        if cf_proc is not None and cf_proc.poll() is not None:
            info("")
            info("[警告] Cloudflare 隧道已結束。")
            return 1
        time.sleep(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="web-ai-local-mcp Windows 一鍵啟動器")
    parser.add_argument("--local-only", action="store_true", help="只啟動本機 MCP 服務，不建立 Cloudflare 隧道")
    parser.add_argument("--no-pause", action="store_true", help="結束時不等待按 Enter")
    parser.add_argument("--open-monitor", action="store_true", help="啟動後自動以預設瀏覽器開啟 /activity 監控頁")
    args = parser.parse_args()

    if IS_WINDOWS:
        os.system("title web-ai-local-mcp")
    rc = 1
    try:
        rc = run(args)
    except KeyboardInterrupt:
        rc = 0
    finally:
        cleanup()
    pause(args.no_pause)
    sys.exit(rc)


if __name__ == "__main__":
    main()
