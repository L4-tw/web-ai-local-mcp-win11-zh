"""web-ai-local-mcp 的指令安全檢查與預設工作區設定（Windows 11 / macOS 雙平台）。"""

from __future__ import annotations

import os
import re
import shlex
import string
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
HOME_DIR = Path.home().resolve()


def _resolve_default_workspace() -> Path:
    env_ws = (
        os.environ.get("LOCAL_MCP_WORKSPACE", "").strip()
        or os.environ.get("GEMINI_MCP_WORKSPACE", "").strip()
    )
    if env_ws:
        return Path(os.path.expandvars(os.path.expanduser(env_ws.strip('"')))).resolve()
    return Path.cwd().resolve()


DEFAULT_WORKSPACE = _resolve_default_workspace()


# ---------------------------------------------------------------------------
# 路徑正規化工具（Windows 一律大小寫不敏感比對）
# ---------------------------------------------------------------------------

def _norm(p: str | Path) -> str:
    """正規化路徑字串：Windows 會統一成反斜線並轉小寫，去除結尾分隔符號（磁碟根目錄除外）。"""
    s = str(p).strip()
    if not s:
        return ""
    if IS_WINDOWS:
        s = s.replace("/", "\\")
        # 單獨的磁碟代號（例如 C:）視同磁碟根目錄 C:\
        if re.fullmatch(r"[A-Za-z]:", s):
            s += "\\"
        s = os.path.normcase(os.path.normpath(s))
        if not re.fullmatch(r"[a-z]:\\", s):
            s = s.rstrip("\\")
        return s
    s = os.path.normpath(s)
    if sys.platform == "darwin":
        s = s.lower()
    return s


def _env_path(name: str, fallback: str) -> Path:
    val = os.environ.get(name, "").strip()
    return Path(val) if val else Path(fallback)


def _existing_drive_roots() -> list[str]:
    if not IS_WINDOWS:
        return []
    roots: list[str] = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        try:
            if os.path.exists(root):
                roots.append(root)
        except OSError:
            continue
    return roots


# Windows 關鍵系統目錄（禁止寫入，也禁止遞迴刪除）
if IS_WINDOWS:
    SYSTEM_DRIVE = os.environ.get("SystemDrive", "C:").rstrip("\\") + "\\"
    WINDOWS_DIR = _env_path("SystemRoot", SYSTEM_DRIVE + "Windows")
    PROGRAM_FILES = _env_path("ProgramFiles", SYSTEM_DRIVE + "Program Files")
    PROGRAM_FILES_X86 = _env_path("ProgramFiles(x86)", SYSTEM_DRIVE + "Program Files (x86)")
    PROGRAM_DATA = _env_path("ProgramData", SYSTEM_DRIVE + "ProgramData")
    USERS_DIR = Path(SYSTEM_DRIVE) / "Users"
    WINDOWS_WRITE_FORBIDDEN: tuple[Path, ...] = (
        WINDOWS_DIR,
        PROGRAM_FILES,
        PROGRAM_FILES_X86,
        PROGRAM_DATA,
        Path(SYSTEM_DRIVE) / "Recovery",
        Path(SYSTEM_DRIVE) / "System Volume Information",
        Path(SYSTEM_DRIVE) / "$Recycle.Bin",
        Path(SYSTEM_DRIVE) / "Boot",
        Path(SYSTEM_DRIVE) / "EFI",
    )
else:
    SYSTEM_DRIVE = "/"
    WINDOWS_WRITE_FORBIDDEN = ()


def _build_protected_roots() -> tuple[set[str], set[str]]:
    """建立「禁止遞迴/強制刪除」的關鍵路徑集合，以及「禁止在此目錄下刪除 . / *」的工作目錄集合。

    兩個集合內的字串都已經過 _norm() 正規化（Windows 為小寫反斜線）。
    """
    raw_roots: set[str] = {"~", "$HOME", "${HOME}"}
    sensitive_cwd: set[Path] = {HOME_DIR, DEFAULT_WORKSPACE}
    protected_paths: set[Path] = {HOME_DIR, DEFAULT_WORKSPACE}

    if IS_WINDOWS:
        raw_roots |= {
            "\\", "/", "\\*", "/*",
            "%userprofile%", "$env:userprofile", "%systemdrive%", "$env:systemdrive",
            "%systemroot%", "$env:systemroot", "%windir%", "$env:windir",
            "%programfiles%", "$env:programfiles", "%programdata%", "$env:programdata",
        }
        for drive in _existing_drive_roots():
            protected_paths.add(Path(drive))
            sensitive_cwd.add(Path(drive))
        protected_paths |= {
            Path(SYSTEM_DRIVE),
            USERS_DIR,
            WINDOWS_DIR,
            WINDOWS_DIR / "System32",
            WINDOWS_DIR / "SysWOW64",
            PROGRAM_FILES,
            PROGRAM_FILES_X86,
            PROGRAM_DATA,
            HOME_DIR / "AppData",
            HOME_DIR / "AppData" / "Roaming",
            HOME_DIR / "AppData" / "Local",
            HOME_DIR / "OneDrive",
            HOME_DIR / "OneDrive" / "Desktop",
            HOME_DIR / "OneDrive" / "文件",
            HOME_DIR / "OneDrive" / "圖片",
            HOME_DIR / "Documents",
            HOME_DIR / "Desktop",
            HOME_DIR / "Downloads",
            HOME_DIR / "Pictures",
            HOME_DIR / "Videos",
            HOME_DIR / "Music",
            HOME_DIR / ".gemini",
            HOME_DIR / ".ssh",
        }
        sensitive_cwd |= {Path(SYSTEM_DRIVE), USERS_DIR, WINDOWS_DIR, WINDOWS_DIR / "System32",
                          PROGRAM_FILES, PROGRAM_FILES_X86, PROGRAM_DATA}
    else:
        raw_roots |= {"/", "/*", "~/*", "$HOME/*", "${HOME}/*"}
        protected_paths |= {
            Path("/"), Path("/Users"), Path("/Volumes"), Path("/System"), Path("/Applications"),
            Path("/Library"), Path("/usr"), Path("/bin"), Path("/sbin"), Path("/etc"),
            Path("/private/etc"), Path("/var"), Path("/private/var"), Path("/private"),
        }
        sensitive_cwd |= {Path("/"), Path("/Users"), Path("/Volumes")}
        parts = DEFAULT_WORKSPACE.parts
        if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
            vol_root = Path("/Volumes") / parts[2]
            protected_paths.add(vol_root)
            sensitive_cwd.add(vol_root)

    roots = {r.lower() if IS_WINDOWS else r for r in raw_roots}
    roots |= {_norm(p) for p in protected_paths}
    return roots, {_norm(p) for p in sensitive_cwd}


PROTECTED_ROOTS, SENSITIVE_RM_CWD = _build_protected_roots()


# ---------------------------------------------------------------------------
# 高風險指令黑名單（同時涵蓋 Unix / PowerShell / cmd 語法）
# ---------------------------------------------------------------------------

_SEG_START = r"(?:^|[;&|(\n`{]\s*)"

BLOCKED_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(_SEG_START + r"(?:(?:command|env|nohup)\s+)*(?:/[\w./-]*/)?\\?(?:sudo|doas|gsudo)\b", re.IGNORECASE),
        "不允許使用 sudo / doas 提權指令。",
    ),
    (
        re.compile(_SEG_START + r"(?:(?:command|env|nohup)\s+)*(?:/[\w./-]*/)?\\?su(?:\s|$)"),
        "不允許使用 su 切換使用者。",
    ),
    (
        re.compile(r"(?:^|[\s;&|(])runas(?:\.exe)?\s", re.IGNORECASE),
        "不允許使用 runas 以其他身分或系統管理員執行。",
    ),
    (
        re.compile(r"\bStart-Process\b[^\n]*-Verb\s+['\"]?RunAs", re.IGNORECASE),
        "不允許透過 Start-Process -Verb RunAs 觸發系統管理員提權。",
    ),
    (
        re.compile(
            r"\bdiskutil\s+(?:erase\w*|partition\w*|apfs\s+delete\w*|zeroDisk|randomDisk)\b",
            re.IGNORECASE,
        ),
        "不允許執行磁碟抹除或分割區破壞指令 (diskutil)。",
    ),
    (
        re.compile(r"\b(?:newfs_\w+|mkfs(?:\.\w+)?|fdisk|gpt)\b", re.IGNORECASE),
        "不允許執行檔案系統格式化或分割表指令。",
    ),
    (
        re.compile(r"(?:^|[\s;&|(])(?:diskpart\b|format(?:\.com)?\s+['\"]?[A-Za-z]:|bcdedit\b|bootrec\b|bcdboot\b)", re.IGNORECASE),
        "不允許執行 Windows 磁碟分割、格式化或開機設定指令 (diskpart / format / bcdedit)。",
    ),
    (
        re.compile(
            r"\b(?:Format-Volume|Clear-Disk|Initialize-Disk|Remove-Partition|Set-Partition|Remove-PhysicalDisk|Reset-PhysicalDisk)\b",
            re.IGNORECASE,
        ),
        "不允許執行 PowerShell 磁碟格式化或分割區破壞指令。",
    ),
    (
        re.compile(r"\bcipher(?:\.exe)?\s+/w", re.IGNORECASE),
        "不允許使用 cipher /w 抹除磁碟可用空間。",
    ),
    (
        re.compile(r"\b(?:vssadmin|wbadmin)\b[^\n]*\bdelete\b", re.IGNORECASE),
        "不允許刪除系統還原點或備份 (vssadmin / wbadmin delete)。",
    ),
    (
        re.compile(r"\bdd\b[^\n]*\bof=(?:/dev/(?:r?disk\w*|sd\w*|nvme\w*)|\\\\\.\\PhysicalDrive)", re.IGNORECASE),
        "不允許對裝置節點執行 dd 寫入。",
    ),
    (
        re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\b", re.IGNORECASE),
        "不允許執行關機或重新開機指令。",
    ),
    (
        re.compile(r"\b(?:Stop-Computer|Restart-Computer)\b", re.IGNORECASE),
        "不允許執行 PowerShell 關機或重新開機指令。",
    ),
    (
        re.compile(r"\b(?:csrutil|nvram)\b"),
        "不允許修改系統安全原則或 NVRAM。",
    ),
    (
        re.compile(r"\breg(?:\.exe)?\s+(?:delete|add|import|restore|load|unload)\s+['\"]?(?:HKLM|HKEY_LOCAL_MACHINE|HKCR|HKEY_CLASSES_ROOT)", re.IGNORECASE),
        "不允許修改或刪除 HKLM / HKCR 系統登錄機碼。",
    ),
    (
        re.compile(r"\b(?:Remove-Item|Set-ItemProperty|New-ItemProperty|Remove-ItemProperty)\b[^\n]*\b(?:HKLM|HKCR):", re.IGNORECASE),
        "不允許透過 PowerShell 修改或刪除 HKLM / HKCR 系統登錄機碼。",
    ),
    (
        re.compile(r"\bSet-MpPreference\b[^\n]*-Disable", re.IGNORECASE),
        "不允許停用 Microsoft Defender 防護。",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;?\s*:"),
        "偵測到 Fork 炸彈模式，已攔截。",
    ),
    (
        re.compile(r"%0\s*\|\s*%0"),
        "偵測到批次檔 Fork 炸彈模式，已攔截。",
    ),
    (
        re.compile(
            r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:env\s+)?(?:sh|bash|zsh)\b",
            re.IGNORECASE,
        ),
        "不允許將遠端下載的腳本直接透過管線交給 shell 執行。",
    ),
    (
        re.compile(
            r"\b(?:iwr|irm|curl|wget|Invoke-WebRequest|Invoke-RestMethod|DownloadString)\b[^\n]*\|\s*(?:iex|Invoke-Expression)\b",
            re.IGNORECASE,
        ),
        "不允許將遠端下載的內容直接透過管線交給 Invoke-Expression 執行。",
    ),
    (
        re.compile(r"\b(?:iex|Invoke-Expression)\b[^\n]*\b(?:DownloadString|Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b", re.IGNORECASE),
        "不允許以 Invoke-Expression 直接執行遠端下載的內容。",
    ),
    (
        re.compile(r"--no-preserve-root"),
        "不允許使用 --no-preserve-root。",
    ),
    (
        re.compile(
            r"\b(?:chmod|chown)\b[^\n]*\s-(?:[a-zA-Z]*R[a-zA-Z]*)\s+[^\n]*\s(?:/|/\*|~|\$HOME|/Users|/System|/Applications|/Library)\s*(?:$|[;&|])",
            re.IGNORECASE,
        ),
        "不允許對系統或使用者根目錄遞迴修改權限或擁有者。",
    ),
    (
        re.compile(
            r"\b(?:takeown|icacls)(?:\.exe)?\b[^\n]*['\"]?(?:[A-Za-z]:\\?(?:['\"\s]|$)|[A-Za-z]:\\(?:Windows|Program Files|ProgramData|Users)\b)",
            re.IGNORECASE,
        ),
        "不允許對磁碟根目錄或 Windows 系統資料夾變更擁有者或存取權限 (takeown / icacls)。",
    ),
]


def _is_protected_root(candidate: str) -> bool:
    if not candidate:
        return False
    # 任何磁碟根目錄（含尚未掛載的外接磁碟代號）一律視為關鍵路徑
    if IS_WINDOWS and re.fullmatch(r"[a-z]:\\", _norm(candidate.strip("'\""))):
        return True
    if IS_WINDOWS or sys.platform == "darwin":
        return candidate.lower() in PROTECTED_ROOTS or _norm(candidate) in PROTECTED_ROOTS
    return candidate in PROTECTED_ROOTS or _norm(candidate) in PROTECTED_ROOTS


_WILDCARD_SUFFIX = re.compile(r"[\\/]\*(?:\.\*)?$")


def _expand_env_tokens(text: str) -> str:
    """展開 ~、$HOME、${HOME}、$env:VAR、%VAR% 等環境變數寫法。"""
    expanded = text
    expanded = re.sub(r"\$env:(\w+(?:\(x86\))?)", lambda m: "${" + m.group(1) + "}", expanded, flags=re.IGNORECASE)
    expanded = re.sub(r"\$\{?HOME\}?", lambda _m: str(HOME_DIR), expanded)
    if expanded.startswith("~"):
        expanded = str(HOME_DIR) + expanded[1:]
    return os.path.expandvars(expanded)


def _normalize_target_token(token: str, cwd: Path) -> str:
    """若 token 指向關鍵路徑則回傳該路徑字串，否則回傳空字串。"""
    cleaned = token.strip().strip("'\"")
    if not cleaned:
        return ""
    if _is_protected_root(cleaned):
        return cleaned
    base = _WILDCARD_SUFFIX.sub("", cleaned) or cleaned
    for cand in (cleaned, base):
        expanded = _expand_env_tokens(cand)
        if _is_protected_root(expanded):
            return expanded
        try:
            resolved = Path(expanded)
            if IS_WINDOWS and re.fullmatch(r"[A-Za-z]:", expanded):
                resolved = Path(expanded + "\\")
            if not resolved.is_absolute() and not (IS_WINDOWS and expanded[:1] in {"\\", "/"}):
                resolved = cwd / resolved
            resolved_str = str(resolved.resolve())
            if _is_protected_root(resolved_str):
                return resolved_str
        except Exception:
            continue
    return ""


# 刪除類指令名稱（Unix / PowerShell 別名 / cmd 內建）
_DELETE_COMMANDS = {
    "rm", "srm", "unlink", "rmdir", "rd", "del", "erase", "ri", "remove-item", "rimraf", "shred",
}
# 「下一個參數為路徑」的 PowerShell 參數
_PATH_VALUE_FLAGS = {"-path", "-literalpath", "-lp", "-pspath"}
# 「下一個參數不是路徑」的 PowerShell 參數（避免誤判）
_NON_PATH_VALUE_FLAGS = {"-include", "-exclude", "-filter", "-stream", "-credential"}


def _split_segments(command: str) -> list[str]:
    return [s for s in re.split(r"(?:&&|\|\||[;\n|&])", command) if s.strip()]


def _tokenize(seg: str) -> list[str]:
    try:
        return shlex.split(seg, posix=not IS_WINDOWS)
    except ValueError:
        return seg.split()


def _check_rm_segments(command: str, cwd: Path) -> str | None:
    cwd_norm = _norm(cwd.resolve())
    for seg in _split_segments(command):
        tokens = _tokenize(seg.strip())
        if not tokens:
            continue

        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            low = tok.lower()
            if low in {"command", "env", "nohup", "&", "."} or (
                "=" in tok and not tok.startswith(("-", "/", "\\")) and not re.match(r"^[A-Za-z]:", tok)
            ):
                idx += 1
                continue
            break
        if idx >= len(tokens):
            continue

        raw_name = tokens[idx].strip("'\"").lstrip("\\")
        cmd_name = re.split(r"[\\/]", raw_name)[-1].lower()
        if cmd_name.endswith(".exe"):
            cmd_name = cmd_name[:-4]
        if cmd_name not in _DELETE_COMMANDS:
            continue

        args = tokens[idx + 1 :]
        has_recursive_or_force = False
        targets: list[str] = []
        end_of_flags = False
        skip_next = False
        take_next_as_target = False
        for arg in args:
            if skip_next:
                skip_next = False
                continue
            if take_next_as_target:
                take_next_as_target = False
                targets.extend(a for a in arg.split(",") if a)
                continue
            low = arg.lower()
            if not end_of_flags and arg == "--":
                end_of_flags = True
                continue
            if not end_of_flags and arg.startswith("-") and len(arg) > 1:
                if low in _PATH_VALUE_FLAGS:
                    take_next_as_target = True
                    continue
                if low in _NON_PATH_VALUE_FLAGS:
                    skip_next = True
                    continue
                if "r" in low or "f" in low or low == "--recursive":
                    has_recursive_or_force = True
                continue
            # cmd 風格旗標：/s /q /f /a 等（Windows 路徑不會是「/單一字母」）
            if not end_of_flags and IS_WINDOWS and re.fullmatch(r"/[A-Za-z](?::\S*)?", arg):
                if low[1] in {"s", "q", "f"}:
                    has_recursive_or_force = True
                continue
            targets.extend(a for a in (arg.split(",") if cmd_name in {"ri", "remove-item"} else [arg]) if a)

        # cmd 的 rd / rmdir 只有 /s 才會遞迴；del 搭配 /q 或 /s 即視為強制刪除
        if not has_recursive_or_force:
            continue

        # 未加引號且含空白的路徑（例如 C:\Program Files）會被拆成多個 token，額外以合併後的字串再檢查一次
        if len(targets) > 1:
            targets.append(" ".join(targets))
        cwd_is_sensitive = cwd_norm in SENSITIVE_RM_CWD or (IS_WINDOWS and re.fullmatch(r"[a-z]:\\", cwd_norm) is not None)
        for target in targets:
            t = target.strip("'\"")
            if t in {".", "./", ".\\", "..", "../", "..\\", "*", "*.*", "./*", ".\\*"} and cwd_is_sensitive:
                return f"安全攔截：禁止在關鍵資料夾（{cwd}）下遞迴刪除「{target}」。"
            bad = _normalize_target_token(t, cwd)
            if bad:
                return f"安全攔截：禁止對關鍵路徑「{target}」執行遞迴／強制刪除。"
    return None


def validate_command(command: str, cwd: Path, *, allow_sudo: bool = False) -> str | None:
    """若指令被禁止則回傳原因字串，允許則回傳 None。"""
    stripped = command.strip()
    if not stripped:
        return "指令不可為空。"
    if "\x00" in stripped:
        return "安全攔截：指令包含不合法的空字元。"

    for pattern, reason in BLOCKED_REGEXES:
        if allow_sudo and ("sudo / doas" in reason or "RunAs" in reason or "runas" in reason):
            continue
        if pattern.search(stripped):
            return f"安全攔截：{reason}"

    rm_error = _check_rm_segments(stripped, cwd)
    if rm_error:
        return rm_error

    return None


def is_protected_write_path(target: Path) -> bool:
    """防止誤寫入作業系統關鍵目錄（Windows / macOS 皆採大小寫不敏感比對）。

    Windows 禁止寫入：C:\\Windows、C:\\Program Files、C:\\Program Files (x86)、C:\\ProgramData、
    Recovery / Boot / EFI 等系統資料夾，以及任何磁碟根目錄底下的「直接檔案」（例如 C:\\a.txt）。
    """
    try:
        resolved = target.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(target)))

    if IS_WINDOWS:
        r = _norm(resolved)
        for p in WINDOWS_WRITE_FORBIDDEN:
            pn = _norm(p)
            if r == pn or r.startswith(pn + "\\"):
                return True
        # 磁碟根目錄本身或其直接子檔案
        if re.fullmatch(r"[a-z]:\\", r):
            return True
        parent = _norm(resolved.parent)
        if re.fullmatch(r"[a-z]:\\", parent):
            return True
        # UNC 裝置路徑（\\.\PhysicalDrive0、\\?\GLOBALROOT 等）
        raw = str(target)
        if raw.startswith(("\\\\.\\", "\\\\?\\", "//./", "//?/")):
            return True
        return False

    resolved_str = str(resolved)
    forbidden_prefixes = (
        "/System", "/bin", "/sbin", "/usr", "/etc", "/private/etc", "/private/var/db", "/Library",
    )
    if sys.platform == "darwin":
        resolved_cmp = resolved_str.lower()
        return any(
            resolved_cmp == p.lower() or resolved_cmp.startswith(p.lower() + "/")
            for p in forbidden_prefixes
        )
    return any(resolved_str == p or resolved_str.startswith(p + "/") for p in forbidden_prefixes)
