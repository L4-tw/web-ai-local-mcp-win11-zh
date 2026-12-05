"""web-ai-local-mcp：讓 Gemini 網頁版等遠端 MCP 用戶端操作本機開發環境的 Streamable HTTP 橋接伺服器（Windows 11 相容版）。"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import difflib
import fnmatch
import os
import re
import secrets
import stat as stat_mod
import string
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from win_compat import (
    IS_WINDOWS,
    build_child_env,
    decode_output,
    describe_shell,
    ensure_utf8_stdio,
    get_shell_kind,
    kill_process_tree,
    kill_process_tree_sync,
    spawn_shell,
)

ensure_utf8_stdio()

from mcp.server.mcpserver import Context, MCPServer  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import HTMLResponse, JSONResponse  # noqa: E402

from activity_monitor import (  # noqa: E402
    get_recent_events,
    is_local_only_request,
    record_activity,
    rename_session,
    render_activity_html,
)
from safety import DEFAULT_WORKSPACE, is_protected_write_path, validate_command  # noqa: E402
from skills_scanner import SKIP_DIR_NAMES, discover_all, is_junk_name  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
SECRET_FILE = BASE_DIR / ".mcp_secret"
SECRET_ALPHABET = string.ascii_letters + string.digits
SECRET_LENGTH = 32
DEFAULT_PORT = 18204

MAX_READ_BYTES = 65536
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_COMMAND_OUTPUT_CHARS = 20000
MAX_SKILL_SUPPORTING_CHARS = 24000

TEXT_EXTENSIONS = {
    ".md", ".txt", ".py", ".sh", ".zsh", ".bash", ".ps1", ".psm1", ".bat", ".cmd",
    ".swift", ".m", ".mm", ".h", ".c", ".cpp", ".cs", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".xml", ".plist", ".pbxproj", ".xcconfig", ".strings",
    ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".csv",
}


def get_or_create_secret(rotate: bool = False) -> str:
    """回傳 /mcp/<secret> 路徑使用的 32 字元隨機金鑰（持久化儲存於 .mcp_secret）。"""
    env_secret = os.environ.get("MCP_SECRET", "").strip()
    if env_secret and not rotate:
        return env_secret

    if not rotate and SECRET_FILE.is_file():
        existing = SECRET_FILE.read_text(encoding="utf-8").strip()
        if len(existing) == SECRET_LENGTH and existing.isalnum():
            return existing

    new_secret = "".join(secrets.choice(SECRET_ALPHABET) for _ in range(SECRET_LENGTH))
    fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as sf:
        sf.write(new_secret + "\n")
    return new_secret


_GIT_BASH_DRIVE = re.compile(r"^/([A-Za-z])(?:/(.*))?$")


def _resolve_path(raw_path: str) -> Path:
    """將空白／相對路徑解析到預設工作區，並允許跨磁碟的絕對路徑。

    Windows 額外支援：%USERPROFILE% / $env:USERPROFILE 環境變數、Git Bash 風格 /c/Users/...。
    """
    cleaned = raw_path.strip().strip('"')
    if not cleaned or cleaned == ".":
        return DEFAULT_WORKSPACE
    if IS_WINDOWS:
        cleaned = re.sub(r"\$env:(\w+)", lambda m: "${" + m.group(1) + "}", cleaned, flags=re.IGNORECASE)
        m = _GIT_BASH_DRIVE.match(cleaned)
        if m:
            cleaned = f"{m.group(1).upper()}:\\" + (m.group(2) or "").replace("/", "\\")
    expanded = os.path.expandvars(os.path.expanduser(cleaned))
    p = Path(expanded)
    if IS_WINDOWS and re.fullmatch(r"[A-Za-z]:", expanded):
        p = Path(expanded + "\\")
    if not p.is_absolute():
        p = DEFAULT_WORKSPACE / p
    return Path(os.path.abspath(str(p)))


def _is_binary_bytes(sample: bytes) -> bool:
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    return b"\x00" in sample


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _is_hidden(path: Path, name: str) -> bool:
    """以「.」開頭，或在 Windows 上具有隱藏／系統屬性者視為隱藏項目。"""
    if name.startswith("."):
        return True
    if IS_WINDOWS:
        try:
            attrs = path.stat(follow_symlinks=False).st_file_attributes  # type: ignore[attr-defined]
            return bool(attrs & (stat_mod.FILE_ATTRIBUTE_HIDDEN | stat_mod.FILE_ATTRIBUTE_SYSTEM))
        except (OSError, AttributeError):
            return False
    return False


def _should_skip_dir(dir_path: Path, explicit_root: Path) -> bool:
    name = dir_path.name
    if is_junk_name(name):
        return True
    if name in SKIP_DIR_NAMES:
        # 使用者明確指定此資料夾（或其內部）時才允許進入
        if dir_path == explicit_root or explicit_root.is_relative_to(dir_path):
            return False
        return True
    return False


def _is_change_summary_enabled() -> bool:
    if "--require-change-summary" in sys.argv:
        return True
    return os.environ.get("MCP_REQUIRE_CHANGE_SUMMARY", "0").strip().lower() in {"1", "true", "yes", "on"}


def _is_gui_sudo_enabled() -> bool:
    if "--allow-gui-sudo" in sys.argv:
        return True
    return os.environ.get("MCP_ALLOW_GUI_SUDO", "0").strip().lower() in {"1", "true", "yes", "on"}


REQUIRE_CHANGE_SUMMARY = _is_change_summary_enabled()
ALLOW_GUI_SUDO = _is_gui_sudo_enabled()

if IS_WINDOWS:
    _shell_hint = (
        f"Commands passed to `run_command` / `start_background_command` run in {describe_shell()} on Windows 11. "
        + (
            "Use PowerShell syntax: chain with `;` (NOT `&&`/`||` on 5.1), use `$env:VAR`, "
            "`Get-ChildItem`, `Select-String`, `Get-Content -Tail` instead of POSIX tools like ls -la/grep/head/tail. "
            if get_shell_kind() in {"powershell", "pwsh"}
            else "Use cmd.exe syntax (`&&`, `%VAR%`, `dir`, `findstr`). "
        )
        + "Paths use backslashes (e.g. C:\\Users\\...), and forward slashes are also accepted by file tools. "
    )
    _platform_intro = (
        "You are connected to the user's local Windows 11 MCP bridge for local software development. "
    )
    _long_job_examples = "`npm run build`, `dotnet build`, `pytest`, `cargo build`"
else:
    _shell_hint = "Commands run in /bin/sh. "
    _platform_intro = "You are connected to the user's local MCP bridge for local software development. "
    _long_job_examples = "`xcodebuild`, `swift test`, `npm run build`"

SERVER_INSTRUCTIONS = (
    _platform_intro
    + f"The default project workspace is {DEFAULT_WORKSPACE}, and absolute paths on other drives are supported. "
    + _shell_hint
    + "Before starting project tasks, call `list_skills` and `read_skill` "
    "to follow the user's Antigravity skills and project GEMINI.md/AGENTS.md conventions. "
    f"For long-running builds or tests (>30s, such as {_long_job_examples}), "
    "ALWAYS use `start_background_command` followed by `get_background_job` instead of polling "
    "with `run_command` loops. Reply to the user in Traditional Chinese (Taiwan) unless asked otherwise."
    + (
        " Whenever you call `write_file` or `edit_file` to create or modify any file, "
        "you MUST include a concise summary list at the end of your reply stating every "
        "modified file path and what was changed."
        if REQUIRE_CHANGE_SUMMARY
        else ""
    )
)


def _extract_session_info(ctx: Context | None) -> tuple[str, str]:
    """從 MCP Context 擷取穩定的工作階段識別碼與用戶端名稱（可選）。"""
    if ctx is None:
        return "default", ""
    sid = ""
    client_name = ""
    try:
        headers = ctx.headers
        if headers:
            for k, v in headers.items():
                if str(k).lower() == "mcp-session-id" and v:
                    sid = str(v).strip()
                    break
    except Exception:
        pass
    try:
        sess = ctx.session
        if sess is not None:
            if not sid:
                sid = f"sess-{id(sess) & 0xFFFF:04x}"
            cparams = getattr(sess, "client_params", None)
            cinfo = getattr(cparams, "clientInfo", None) if cparams else None
            cname = getattr(cinfo, "name", "") if cinfo else ""
            if cname:
                client_name = str(cname)
    except Exception:
        pass
    return sid or "default", client_name


mcp = MCPServer(
    name="web-ai-local-mcp",
    version="1.3.1-win-zhTW",
    instructions=SERVER_INSTRUCTIONS,
)

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
EDIT_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
COMMAND_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "workspace_exists": DEFAULT_WORKSPACE.is_dir()})


@mcp.custom_route("/activity", methods=["GET"])
async def activity_page(request: Request) -> HTMLResponse:
    if not is_local_only_request(request):
        return HTMLResponse("403 Forbidden：監控頁僅限本機存取（127.0.0.1）", status_code=403)
    return HTMLResponse(render_activity_html())


@mcp.custom_route("/activity/events", methods=["GET"])
async def activity_events(request: Request) -> JSONResponse:
    if not is_local_only_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    only_mut = request.query_params.get("only_mutations", "1") == "1"
    session_id = request.query_params.get("session_id", "all")
    events, sessions = get_recent_events(only_mutations=only_mut, session_id=session_id)
    return JSONResponse({"events": events, "sessions": sessions})


@mcp.custom_route("/activity/rename", methods=["POST"])
async def activity_rename(request: Request) -> JSONResponse:
    if not is_local_only_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    sid = str(payload.get("session_id") or "").strip()
    new_name = str(payload.get("name") or "")
    if not sid:
        return JSONResponse({"error": "missing_session_id"}, status_code=400)
    updated = rename_session(sid, new_name)
    return JSONResponse({"ok": True, "session": updated})


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def list_files(
    path: str = "",
    recursive: bool = False,
    max_depth: int = 3,
    include_hidden: bool = False,
    max_entries: int = 300,
) -> str:
    """List files and folders. Defaults to the configured workspace (LOCAL_MCP_WORKSPACE); supports absolute paths on any drive."""
    target = _resolve_path(path)
    record_activity(
        "list_files",
        str(target),
        "遞迴列出" if recursive else "檢視資料夾",
        category="read",
        print_to_terminal=False,
    )
    if not target.exists():
        return f"錯誤：路徑不存在：{target}"
    if target.is_file():
        st = target.stat()
        return f"[檔案] {target} ({_human_size(st.st_size)})"

    max_depth = max(1, min(max_depth, 10))
    max_entries = max(1, min(max_entries, 1000))
    lines: list[str] = [f"資料夾：{target}"]
    count = 0
    truncated = False

    if not recursive:
        try:
            entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            return f"錯誤：無法讀取資料夾 {target}：{exc}"

        for entry in entries:
            name = entry.name
            if is_junk_name(name):
                continue
            if not include_hidden and _is_hidden(entry, name):
                continue
            if entry.is_dir():
                lines.append(f"[資料夾] {name}\\")
            else:
                try:
                    size_str = _human_size(entry.stat().st_size)
                except OSError:
                    size_str = "?"
                lines.append(f"[檔案]   {name} ({size_str})")
            count += 1
            if count >= max_entries:
                truncated = True
                break
    else:
        base_depth = len(target.parts)
        for root_str, dirnames, filenames in os.walk(target):
            root_path = Path(root_str)
            depth = len(root_path.parts) - base_depth

            filtered_dirs: list[str] = []
            for d in sorted(dirnames, key=str.lower):
                if is_junk_name(d):
                    continue
                if not include_hidden and _is_hidden(root_path / d, d):
                    continue
                if _should_skip_dir(root_path / d, target):
                    continue
                filtered_dirs.append(d)
            dirnames[:] = filtered_dirs

            if depth > 0:
                rel_dir = root_path.relative_to(target)
                lines.append(f"[資料夾] {rel_dir}\\")
                count += 1
                if count >= max_entries:
                    truncated = True
                    break

            for fname in sorted(filenames, key=str.lower):
                if is_junk_name(fname):
                    continue
                fpath = root_path / fname
                if not include_hidden and _is_hidden(fpath, fname):
                    continue
                rel_file = fpath.relative_to(target)
                try:
                    size_str = _human_size(fpath.stat().st_size)
                except OSError:
                    size_str = "?"
                lines.append(f"[檔案]   {rel_file} ({size_str})")
                count += 1
                if count >= max_entries:
                    truncated = True
                    break
            if truncated:
                break
            if depth >= max_depth:
                dirnames[:] = []

    if truncated:
        lines.append(f"\n[已截斷：僅顯示前 {max_entries} 項，請指定更明確的子資料夾。]")
    elif count == 0:
        lines.append("（空資料夾）")
    return "\n".join(lines)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def read_file(
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    max_bytes: int = MAX_READ_BYTES,
) -> str:
    """Read a text file with line numbers. Supports absolute paths on any drive."""
    target = _resolve_path(path)
    line_hint = f"第 {start_line}–{end_line} 行" if end_line else (f"從第 {start_line} 行起" if start_line > 1 else "全文")
    record_activity(
        "read_file",
        str(target),
        line_hint,
        category="read",
        print_to_terminal=False,
    )
    if not target.exists():
        return f"錯誤：檔案不存在：{target}"
    if not target.is_file():
        return f"錯誤：路徑不是檔案：{target}"

    start_line = max(1, start_line)
    max_bytes = max(1024, min(max_bytes, 262144))

    try:
        with target.open("rb") as f:
            sample = f.read(4096)
            if _is_binary_bytes(sample):
                size = target.stat().st_size
                return f"錯誤：偵測到二進位檔案，無法以文字讀取：{target} ({_human_size(size)})"
    except OSError as exc:
        return f"錯誤：讀取檔案失敗 {target}：{exc}"

    try:
        content = target.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return f"錯誤：讀取檔案失敗 {target}：{exc}"

    all_lines = content.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        return f"檔案：{target}（空檔案，0 行）"

    if start_line > total_lines:
        return f"檔案：{target} 共 {total_lines} 行，要求的起始行 {start_line} 超出範圍。"

    stop_line = total_lines if end_line is None else min(total_lines, max(start_line, end_line))
    out_lines: list[str] = [f"檔案：{target}（共 {total_lines} 行）"]
    used_bytes = 0
    last_shown = start_line - 1
    truncated = False

    for line_no in range(start_line, stop_line + 1):
        formatted = f"{line_no:5d} | {all_lines[line_no - 1]}"
        encoded_len = len(formatted.encode("utf-8")) + 1
        if used_bytes + encoded_len > max_bytes and last_shown >= start_line:
            truncated = True
            break
        out_lines.append(formatted)
        used_bytes += encoded_len
        last_shown = line_no

    if end_line is None and last_shown < total_lines:
        truncated = True
    if truncated and last_shown < total_lines:
        out_lines.append(
            f"\n[已截斷：顯示第 {start_line}-{last_shown} 行，共 {total_lines} 行。"
            f"若要繼續讀取，請傳入 start_line={last_shown + 1}]"
        )
    return "\n".join(out_lines)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def search_files(
    query: str,
    path: str = "",
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    max_results: int = 100,
) -> str:
    """Search text or regex across files. Defaults to the configured workspace (LOCAL_MCP_WORKSPACE); supports absolute paths on any drive."""
    if not query:
        return "錯誤：query 不可為空。"

    target = _resolve_path(path)
    record_activity(
        "search_files",
        str(target),
        f"關鍵字：{query[:60]}",
        category="read",
        print_to_terminal=False,
    )
    if not target.exists():
        return f"錯誤：路徑不存在：{target}"

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if is_regex else re.escape(query), flags)
    except re.error as exc:
        return f"錯誤：規則運算式（Regex）無效：{exc}"

    max_results = max(1, min(max_results, 500))
    matches: list[str] = []
    files_to_scan: list[Path] = []

    if target.is_file():
        files_to_scan.append(target)
    else:
        for root_str, dirnames, filenames in os.walk(target):
            root_path = Path(root_str)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not _should_skip_dir(root_path / d, target)
            )
            for fname in sorted(filenames):
                if is_junk_name(fname):
                    continue
                if file_glob and not fnmatch.fnmatch(fname, file_glob):
                    continue
                fpath = root_path / fname
                try:
                    if fpath.stat().st_size > MAX_SEARCH_FILE_BYTES:
                        continue
                except OSError:
                    continue
                files_to_scan.append(fpath)

    for fpath in files_to_scan:
        try:
            with fpath.open("rb") as f:
                if _is_binary_bytes(f.read(4096)):
                    continue
            text = fpath.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue

        for idx, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                display_path = str(fpath)
                if target.is_dir():
                    try:
                        display_path = str(fpath.relative_to(target))
                    except ValueError:
                        pass
                snippet = line.strip()
                if len(snippet) > 300:
                    snippet = snippet[:300] + "..."
                matches.append(f"{display_path}:{idx}: {snippet}")
                if len(matches) >= max_results:
                    matches.append(f"\n[已達最多回傳筆數 {max_results}，請縮小搜尋範圍或提供 file_glob。]")
                    return f"搜尋：{query}（資料夾：{target}）\n" + "\n".join(matches)

    if not matches:
        return f"找不到符合的內容：{query}（資料夾：{target}）"
    return f"搜尋：{query}（資料夾：{target}，共 {len(matches)} 筆符合）\n" + "\n".join(matches)


@mcp.tool(annotations=EDIT_ANNOTATIONS)
def write_file(path: str, content: str, overwrite: bool = True, ctx: Context | None = None) -> str:
    """Create or overwrite a UTF-8 text file. Automatically creates parent folders."""
    target = _resolve_path(path)
    if is_protected_write_path(target):
        return f"安全攔截：禁止寫入系統保護路徑：{target}"
    if target.exists() and target.is_dir():
        return f"錯誤：目標是資料夾，無法寫入檔案：{target}"
    if target.exists() and not overwrite:
        return f"錯誤：檔案已存在且 overwrite=False：{target}"

    existed = target.is_file()
    old_content = ""
    if existed:
        try:
            old_content = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            old_content = ""

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # newline="" 保留 AI 原樣提供的換行字元，避免 Windows 自動把 \n 轉成 \r\n 造成整檔 diff
        with target.open("w", encoding="utf-8", newline="") as wf:
            wf.write(content)
    except OSError as exc:
        return f"錯誤：寫入檔案失敗 {target}：{exc}"

    line_count = len(content.splitlines())
    byte_count = len(content.encode("utf-8"))
    if existed:
        diff_lines = list(
            difflib.unified_diff(
                old_content.splitlines(),
                content.splitlines(),
                fromfile=f"a/{target.name}",
                tofile=f"b/{target.name}",
                lineterm="",
                n=3,
            )
        )
        detail = "\n".join(diff_lines[:200])
        if len(diff_lines) > 200:
            detail += "\n...（diff 已截斷）"
        summary = f"覆寫檔案，共 {line_count} 行"
    else:
        preview_lines = content.splitlines()[:120]
        detail = "\n".join(f"+{ln}" for ln in preview_lines)
        if line_count > 120:
            detail += "\n...（新檔案內容預覽已截斷）"
        summary = f"新增檔案，共 {line_count} 行"

    sid, cname = _extract_session_info(ctx)
    record_activity(
        "write_file",
        str(target),
        summary,
        category="mutation",
        detail=detail,
        session_id=sid,
        client_name=cname,
    )
    return f"已寫入檔案：{target}（{line_count} 行，{_human_size(byte_count)}）"


@mcp.tool(annotations=EDIT_ANNOTATIONS)
def edit_file(
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    ctx: Context | None = None,
) -> str:
    """Modify an existing file by replacing exact old_text with new_text."""
    target = _resolve_path(path)
    if is_protected_write_path(target):
        return f"安全攔截：禁止修改系統保護路徑：{target}"
    if not target.is_file():
        return f"錯誤：檔案不存在：{target}"
    if not old_text:
        return "錯誤：old_text 不可為空。"

    try:
        with target.open("r", encoding="utf-8", errors="replace", newline="") as rf:
            original = rf.read()
    except OSError as exc:
        return f"錯誤：讀取檔案失敗 {target}：{exc}"

    occurrences = original.count(old_text)
    # Windows 檔案常為 CRLF，而 AI 提供的片段多為 LF：精確比對失敗時自動以 CRLF 重試
    if occurrences == 0 and "\r\n" in original and "\n" in old_text and "\r\n" not in old_text:
        crlf_old = old_text.replace("\n", "\r\n")
        crlf_count = original.count(crlf_old)
        if crlf_count:
            old_text = crlf_old
            new_text = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
            occurrences = crlf_count
    if occurrences == 0:
        return f"錯誤：在 {target} 中找不到完全符合的 old_text。請先用 read_file 確認精確內容與縮排。"
    if occurrences > 1 and not replace_all:
        return (
            f"錯誤：在 {target} 中找到 {occurrences} 處符合。"
            "請提供更多上下文讓 old_text 唯一，或設定 replace_all=True。"
        )

    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    try:
        with target.open("w", encoding="utf-8", newline="") as wf:
            wf.write(updated)
    except OSError as exc:
        return f"錯誤：儲存修改失敗 {target}：{exc}"

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{target.name}",
            tofile=f"b/{target.name}",
            lineterm="",
            n=3,
        )
    )
    diff_text = "\n".join(diff_lines[:80])
    if len(diff_lines) > 80:
        diff_text += "\n...（diff 已截斷）"
    replaced_count = occurrences if replace_all else 1
    added_cnt = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed_cnt = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    full_diff = "\n".join(diff_lines[:200])
    if len(diff_lines) > 200:
        full_diff += "\n...（diff 已截斷）"
    sid, cname = _extract_session_info(ctx)
    record_activity(
        "edit_file",
        str(target),
        f"取代 {replaced_count} 處，+{added_cnt} / -{removed_cnt} 行",
        category="mutation",
        detail=full_diff,
        session_id=sid,
        client_name=cname,
    )
    return f"已修改檔案：{target}（取代 {replaced_count} 處）\n```diff\n{diff_text}\n```"


def _combine_output(stdout_text: str, stderr_text: str) -> str:
    combined = stdout_text or ""
    if stderr_text:
        if combined and not combined.endswith("\n"):
            combined += "\n"
        combined += f"[stderr]\n{stderr_text}"
    return combined


@mcp.tool(annotations=COMMAND_ANNOTATIONS)
async def run_command(
    command: str,
    cwd: str = "",
    timeout_seconds: int = 120,
    ctx: Context | None = None,
) -> str:
    """Run a local terminal command (Windows: PowerShell by default; e.g. git, python, npm, dotnet) with safety checks."""
    workdir = _resolve_path(cwd)
    if not workdir.exists() or not workdir.is_dir():
        return f"錯誤：工作資料夾不存在或不是資料夾：{workdir}"

    blocked_reason = validate_command(command, workdir)
    if blocked_reason:
        return blocked_reason

    timeout_seconds = max(1, min(timeout_seconds, 600))

    try:
        proc = await spawn_shell(command, str(workdir))
    except (OSError, ValueError) as exc:
        return f"錯誤：執行指令失敗：{exc}"

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        # 逾時：終止整個處理程序樹（taskkill /T /F），避免殘留孫處理程序
        await kill_process_tree(proc)
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5)
        except Exception:
            stdout_bytes, stderr_bytes = b"", b""
        partial_out = _combine_output(decode_output(stdout_bytes), decode_output(stderr_bytes))
        if len(partial_out) > 4000:
            partial_out = partial_out[-4000:]
        short_cmd = command.strip().splitlines()[0][:100]
        sid, cname = _extract_session_info(ctx)
        record_activity(
            "run_command",
            short_cmd,
            f"逾時（>{timeout_seconds}s）",
            category="mutation",
            detail=f"$ {command}\n(cwd: {workdir})\n\n{partial_out}",
            status="error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return (
            f"指令逾時（超過 {timeout_seconds} 秒已強制終止整個處理程序樹）。\n"
            f"工作資料夾：{workdir}\n"
            f"最後輸出：\n{partial_out}"
        )
    except asyncio.CancelledError:
        # 用戶端中斷連線時，一併清理子處理程序
        await kill_process_tree(proc)
        raise

    combined = _combine_output(decode_output(stdout_bytes), decode_output(stderr_bytes))

    total_len = len(combined)
    if total_len > MAX_COMMAND_OUTPUT_CHARS:
        combined = (
            f"[輸出過長，共 {total_len} 字元，以下保留最後 {MAX_COMMAND_OUTPUT_CHARS} 字元]\n"
            + combined[-MAX_COMMAND_OUTPUT_CHARS:]
        )

    short_cmd = command.strip().splitlines()[0][:100]
    sid, cname = _extract_session_info(ctx)
    record_activity(
        "run_command",
        short_cmd,
        f"結束代碼 {proc.returncode}",
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})\n\n{combined[:6000]}",
        status="ok" if proc.returncode == 0 else "error",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
    )
    return (
        f"結束代碼：{proc.returncode}\n"
        f"工作資料夾：{workdir}\n"
        f"{combined.strip() if combined.strip() else '（無輸出）'}"
    )


_BG_JOBS: dict[str, dict[str, Any]] = {}
_BG_TASKS: set[asyncio.Task[Any]] = set()
_MAX_BG_JOBS = 30


def _cleanup_bg_jobs_on_exit() -> None:
    for job in list(_BG_JOBS.values()):
        proc = job.get("proc")
        if proc is not None and proc.returncode is None:
            kill_process_tree_sync(proc.pid)
        log_path = job.get("log_path")
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass


atexit.register(_cleanup_bg_jobs_on_exit)


def _prune_old_bg_jobs() -> None:
    if len(_BG_JOBS) <= _MAX_BG_JOBS:
        return
    finished = [
        (jid, job)
        for jid, job in _BG_JOBS.items()
        if job.get("finished_at") is not None
    ]
    finished.sort(key=lambda item: item[1]["started_at"])
    while len(_BG_JOBS) > _MAX_BG_JOBS and finished:
        old_id, old_job = finished.pop(0)
        _BG_JOBS.pop(old_id, None)
        log_path = old_job.get("log_path")
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass


async def _watch_bg_job(job_id: str) -> None:
    job = _BG_JOBS.get(job_id)
    if not job:
        return
    proc = job["proc"]
    try:
        rc = await proc.wait()
        job["returncode"] = rc
    finally:
        job["finished_at"] = time.time()
        job["done_event"].set()


@mcp.tool(annotations=COMMAND_ANNOTATIONS)
async def start_background_command(
    command: str,
    cwd: str = "",
    ctx: Context | None = None,
) -> str:
    """Start a long-running local command (e.g. npm run build, dotnet build, pytest) in the background and return a job_id immediately."""
    workdir = _resolve_path(cwd)
    if not workdir.exists() or not workdir.is_dir():
        return f"錯誤：工作資料夾不存在或不是資料夾：{workdir}"

    blocked_reason = validate_command(command, workdir)
    if blocked_reason:
        return blocked_reason

    _prune_old_bg_jobs()
    job_id = "bg-" + secrets.token_hex(4)
    log_fp = None
    log_path = ""
    try:
        log_fp = tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f"web_ai_{job_id}_",
            suffix=".log",
            delete=False,
        )
        log_path = log_fp.name
        proc = await spawn_shell(
            command,
            str(workdir),
            stdout=log_fp,
            stderr=asyncio.subprocess.STDOUT,
            env=build_child_env(),
        )
    except (OSError, ValueError) as exc:
        if log_fp is not None:
            try:
                log_fp.close()
            except OSError:
                pass
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass
        return f"錯誤：啟動背景指令失敗：{exc}"
    finally:
        if log_fp is not None:
            try:
                log_fp.close()
            except OSError:
                pass

    done_event = asyncio.Event()
    _BG_JOBS[job_id] = {
        "job_id": job_id,
        "command": command,
        "cwd": str(workdir),
        "pid": proc.pid,
        "proc": proc,
        "log_path": log_path,
        "started_at": time.time(),
        "finished_at": None,
        "returncode": None,
        "done_event": done_event,
    }
    task = asyncio.create_task(_watch_bg_job(job_id))
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)

    sid, cname = _extract_session_info(ctx)
    short_cmd = command.strip().splitlines()[0][:100]
    record_activity(
        "start_background_command",
        short_cmd,
        f"已啟動（{job_id}，PID {proc.pid}）",
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})\njob_id: {job_id}, pid: {proc.pid}",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
    )
    return (
        f"已啟動背景工作：{job_id}（PID {proc.pid}）\n"
        f"工作資料夾：{workdir}\n"
        f"請呼叫 get_background_job(job_id=\"{job_id}\", wait_seconds=35) 查看完成狀態與最新記錄，不需要用 run_command 輪詢。"
    )


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_background_job(
    job_id: str,
    wait_seconds: int = 30,
    tail_lines: int = 80,
) -> str:
    """Read-only check for a background job started by start_background_command. Waits up to wait_seconds (max 55s) for completion and returns status + log tail."""
    key = job_id.strip()
    job = _BG_JOBS.get(key)
    if not job:
        active_ids = ", ".join(list(_BG_JOBS.keys())[-10:]) or "無"
        return f"錯誤：找不到背景工作「{key}」。最近的工作：{active_ids}"

    wait_seconds = max(0, min(wait_seconds, 55))
    tail_lines = max(10, min(tail_lines, 300))

    if job["finished_at"] is None and wait_seconds > 0:
        try:
            await asyncio.wait_for(job["done_event"].wait(), timeout=wait_seconds)
        except asyncio.TimeoutError:
            pass

    elapsed = int((job["finished_at"] or time.time()) - job["started_at"])
    status_str = "finished" if job["finished_at"] is not None else "running"
    status_zh = "已完成" if status_str == "finished" else "執行中"

    log_tail = ""
    try:
        max_seek_bytes = 256 * 1024
        with Path(job["log_path"]).open("rb") as lf:
            lf.seek(0, 2)
            size = lf.tell()
            if size > max_seek_bytes:
                lf.seek(size - max_seek_bytes)
                lf.readline()
            else:
                lf.seek(0)
            raw = decode_output(lf.read())
        lines = raw.splitlines()
        log_tail = "\n".join(lines[-tail_lines:])
        if len(log_tail) > MAX_COMMAND_OUTPUT_CHARS:
            log_tail = log_tail[-MAX_COMMAND_OUTPUT_CHARS:]
    except OSError:
        log_tail = "（目前尚無記錄輸出）"

    record_activity(
        "get_background_job",
        key,
        f"{status_zh}（已執行 {elapsed}s" + (f"，結束代碼 {job['returncode']}" if status_str == "finished" else "") + "）",
        category="read",
        print_to_terminal=False,
        project_hint=job["cwd"],
    )

    header = [
        f"工作：{key}（狀態：{status_str} / {status_zh}，耗時：{elapsed} 秒）",
        f"工作資料夾：{job['cwd']}",
    ]
    if status_str == "finished":
        header.append(f"結束代碼：{job['returncode']}")
    else:
        header.append(f"提示：工作仍在執行中，可再次呼叫 get_background_job(job_id=\"{key}\", wait_seconds=35) 繼續等待。")

    return "\n".join(header) + "\n\n" + (log_tail.strip() if log_tail.strip() else "（目前尚無輸出）")


# ---------------------------------------------------------------------------
# 選用功能：系統管理員指令（預設關閉；macOS 使用原生密碼／Touch ID，Windows 使用 UAC）
# ---------------------------------------------------------------------------

def _ps_single_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


async def _run_powershell_script(script: str, *, env_extra: dict[str, str] | None = None, timeout: float = 120) -> tuple[int | None, str]:
    """以 -EncodedCommand 執行一段 PowerShell 腳本，回傳（結束代碼，輸出）；逾時回傳 None。"""
    import base64

    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    env = build_child_env()
    if env_extra:
        env.update(env_extra)
    exe = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    proc = await asyncio.create_subprocess_exec(
        exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-STA",
        "-EncodedCommand", encoded,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await kill_process_tree(proc)
        return None, ""
    return proc.returncode, decode_output(out)


_WIN_CONFIRM_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1,1)
$owner.Show(); $owner.Activate()
$r = [System.Windows.Forms.MessageBox]::Show($owner, $env:WEB_AI_DIALOG_TEXT, 'Web AI 要求系統管理員權限', 'YesNo', 'Warning', 'Button2')
$owner.Close()
if ($r -eq [System.Windows.Forms.DialogResult]::Yes) { exit 0 } else { exit 1 }
"""


if ALLOW_GUI_SUDO:

    @mcp.tool(annotations=COMMAND_ANNOTATIONS)
    async def run_admin_command(
        command: str,
        reason: str = "",
        cwd: str = "",
        timeout_seconds: int = 120,
        ctx: Context | None = None,
    ) -> str:
        """Run an administrator command after the user approves a local confirmation dialog and the native Windows UAC prompt (opt-in via MCP_ALLOW_GUI_SUDO=1)."""
        if not IS_WINDOWS:
            return "錯誤：此 Windows 移植版的 run_admin_command 僅支援 Windows UAC 授權。"

        workdir = _resolve_path(cwd)
        if not workdir.exists() or not workdir.is_dir():
            return f"錯誤：工作資料夾不存在或不是資料夾：{workdir}"

        # AI 若自行加上 sudo / gsudo 前綴則移除，提權交由 UAC 處理
        cleaned_cmd = re.sub(r"^\s*(?:sudo|gsudo)(?:\s+-[a-zA-Z]+)*\s+", "", command.strip())
        blocked_reason = validate_command(cleaned_cmd, workdir, allow_sudo=True)
        if blocked_reason:
            return blocked_reason

        timeout_seconds = max(10, min(timeout_seconds, 300))
        sid, cname = _extract_session_info(ctx)
        short_cmd = cleaned_cmd.splitlines()[0][:100]

        # 第 1 步：在桌面顯示完整指令確認框（預設按鈕為「否」，絕不截斷指令）
        if len(cleaned_cmd) > 800:
            return "安全攔截：系統管理員指令過長（超過 800 字元），為確保確認視窗能完整審核，請拆成較短的單一指令後重試。"
        dialog_lines = []
        if reason.strip():
            dialog_lines.append(f"用途：{reason.strip()[:160]}")
        dialog_lines.append(f"資料夾：{workdir}")
        dialog_lines.append(f"指令：\n{cleaned_cmd}")
        dialog_lines.append("按「是」後會再跳出 Windows UAC 視窗；按「否」即取消。")
        dialog_text = "\n\n".join(dialog_lines)

        rc, _ = await _run_powershell_script(
            _WIN_CONFIRM_SCRIPT, env_extra={"WEB_AI_DIALOG_TEXT": dialog_text}, timeout=120
        )
        if rc is None:
            record_activity(
                "run_admin_command", short_cmd, "使用者確認逾時", category="mutation",
                detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n使用者未在 120 秒內確認。",
                status="error", session_id=sid, client_name=cname, project_hint=str(workdir),
            )
            return "已取消：等待你在 Windows 桌面上確認逾時（120 秒）。"
        if rc != 0:
            record_activity(
                "run_admin_command", short_cmd, "使用者已取消授權", category="mutation",
                detail=f"$ {cleaned_cmd}\n(cwd: {workdir})", status="error",
                session_id=sid, client_name=cname, project_hint=str(workdir),
            )
            return "已取消：你在確認視窗中拒絕了這次系統管理員權限要求。"

        # 第 2 步：寫入暫存 .ps1，透過 Start-Process -Verb RunAs 觸發原生 UAC，輸出導向暫存記錄檔
        script_path = ""
        log_path = ""
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", prefix="web_ai_admin_", suffix=".ps1", delete=False) as tf:
                script_path = tf.name
            with tempfile.NamedTemporaryFile(mode="w", prefix="web_ai_admin_", suffix=".log", delete=False) as lf:
                log_path = lf.name
            inner = (
                "$ErrorActionPreference='Continue'\n"
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8\n"
                f"Set-Location -LiteralPath {_ps_single_quote(str(workdir))}\n"
                "$global:LASTEXITCODE = $null\n"
                f"try {{ & {{\n{cleaned_cmd}\n}} *>&1 | Out-File -LiteralPath {_ps_single_quote(log_path)} -Encoding utf8 -Width 4096 }}\n"
                f"catch {{ $_ | Out-File -LiteralPath {_ps_single_quote(log_path)} -Append -Encoding utf8; exit 1 }}\n"
                "if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE } else { exit 0 }\n"
            )
            Path(script_path).write_text(inner, encoding="utf-8-sig")

            launcher = (
                "try {\n"
                "  $p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -WindowStyle Hidden -Wait -PassThru "
                f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File', '\"{script_path}\"')\n"
                "  exit $p.ExitCode\n"
                "} catch { Write-Output $_.Exception.Message; exit 1223 }\n"
            )
            rc2, launcher_out = await _run_powershell_script(launcher, timeout=timeout_seconds + 60)
            if rc2 is None:
                record_activity(
                    "run_admin_command", short_cmd, f"逾時（>{timeout_seconds}s）", category="mutation",
                    detail=f"$ {cleaned_cmd}\n(cwd: {workdir})", status="error",
                    session_id=sid, client_name=cname, project_hint=str(workdir),
                )
                return f"系統管理員指令逾時（超過 {timeout_seconds} 秒）。提高權限的處理程序可能仍在執行，請到工作管理員確認。"
            if rc2 == 1223:
                record_activity(
                    "run_admin_command", short_cmd, "UAC 已取消", category="mutation",
                    detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n{launcher_out}", status="error",
                    session_id=sid, client_name=cname, project_hint=str(workdir),
                )
                return "已取消：你在 Windows UAC 視窗中拒絕了提高權限。"
            try:
                combined = decode_output(Path(log_path).read_bytes())
            except OSError:
                combined = ""
        except OSError as exc:
            return f"錯誤：呼叫 Windows UAC 授權失敗：{exc}"
        finally:
            for pth in (script_path, log_path):
                if pth:
                    try:
                        os.unlink(pth)
                    except OSError:
                        pass

        if len(combined) > MAX_COMMAND_OUTPUT_CHARS:
            combined = f"[輸出過長，以下保留最後 {MAX_COMMAND_OUTPUT_CHARS} 字元]\n" + combined[-MAX_COMMAND_OUTPUT_CHARS:]

        record_activity(
            "run_admin_command", short_cmd, f"結束代碼 {rc2}", category="mutation",
            detail=f"$ (admin) {cleaned_cmd}\n(cwd: {workdir})\n\n{combined[:6000]}",
            status="ok" if rc2 == 0 else "error",
            session_id=sid, client_name=cname, project_hint=str(workdir),
        )
        return (
            f"系統管理員指令結束代碼：{rc2}\n"
            f"工作資料夾：{workdir}\n"
            f"{combined.strip() if combined.strip() else '（無輸出）'}"
        )


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def list_skills(
    query: str = "",
    project_path: str = "",
    include_builtin: bool = True,
) -> str:
    """List all discovered Antigravity global/project skills and GEMINI.md/AGENTS.md guides."""
    proj = _resolve_path(project_path) if project_path.strip() else DEFAULT_WORKSPACE
    skills, guides = discover_all(project_path=proj, include_builtin=include_builtin)

    q = query.strip().lower()
    if q:
        skills = [
            s
            for s in skills
            if q in s.name.lower() or q in s.description.lower() or q in str(s.skill_md_path).lower()
        ]
        guides = [
            g
            for g in guides
            if q in g.name.lower() or q in str(g.file_path).lower()
        ]

    record_activity(
        "list_skills",
        str(proj),
        f"符合 {len(skills)} 個 Skills / {len(guides)} 份規範" + (f"（篩選：{query}）" if query.strip() else ""),
        category="read",
        print_to_terminal=False,
    )

    lines: list[str] = [f"共找到 {len(skills)} 個 Skills、{len(guides)} 份規範檔案（GEMINI.md / AGENTS.md / rules）："]

    if guides:
        lines.append("\n## 規範檔案（GEMINI.md / AGENTS.md / rules）")
        for g in guides:
            lines.append(f"- [{g.source}] {g.name} -> {g.file_path}")

    if skills:
        lines.append("\n## 可用 Skills")
        for s in skills:
            lines.append(f"- **{s.name}** [{s.source}]: {s.description} | 路徑: {s.skill_md_path}")
    elif not guides:
        lines.append("\n（找不到符合的 Skill 或規範檔案）")

    return "\n".join(lines)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def read_skill(
    skill_name_or_path: str,
    include_supporting_files: bool = True,
) -> str:
    """Read a skill's SKILL.md and supporting files (or a GEMINI.md/AGENTS.md guide) by name or path."""
    target_key = skill_name_or_path.strip()
    if not target_key:
        return "錯誤：請提供 Skill 名稱或路徑。"
    record_activity(
        "read_skill",
        target_key,
        "讀取技能／規範",
        category="read",
        print_to_terminal=False,
    )

    # 1. 直接以路徑判斷
    candidate = Path(os.path.expandvars(os.path.expanduser(target_key)))
    if not candidate.is_absolute() and ("/" in target_key or "\\" in target_key):
        candidate = DEFAULT_WORKSPACE / candidate

    if candidate.is_file():
        return _format_guide_or_skill_file(candidate, include_supporting_files)
    if candidate.is_dir() and (candidate / "SKILL.md").is_file():
        return _format_guide_or_skill_file(candidate / "SKILL.md", include_supporting_files)

    # 2. 與已探索到的 Skills 及規範比對
    skills, guides = discover_all(project_path=DEFAULT_WORKSPACE, include_builtin=True)

    lowered = target_key.lower()
    exact_skills = [s for s in skills if s.name.lower() == lowered or s.skill_dir.name.lower() == lowered]
    if exact_skills:
        return _format_guide_or_skill_file(exact_skills[0].skill_md_path, include_supporting_files)

    partial_skills = [
        s for s in skills if lowered in s.name.lower() or lowered in s.skill_dir.name.lower()
    ]
    if len(partial_skills) == 1:
        return _format_guide_or_skill_file(partial_skills[0].skill_md_path, include_supporting_files)
    if len(partial_skills) > 1:
        names = ", ".join(s.name for s in partial_skills[:15])
        return f"找到多個符合的 Skill，請指定更精確的名稱或路徑：{names}"

    matched_guides = [g for g in guides if lowered in g.name.lower() or lowered == g.file_path.name.lower()]
    if len(matched_guides) == 1:
        return _format_guide_or_skill_file(matched_guides[0].file_path, False)
    if len(matched_guides) > 1:
        paths = "\n".join(f"- {g.file_path}" for g in matched_guides)
        return f"找到多份符合的規範檔案，請直接傳入完整路徑：\n{paths}"

    return f"找不到名為「{target_key}」的 Skill 或規範檔案。請先呼叫 list_skills 查看可用清單。"


def _format_guide_or_skill_file(main_file: Path, include_supporting_files: bool) -> str:
    try:
        main_content = main_file.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return f"錯誤：無法讀取 {main_file}：{exc}"

    parts: list[str] = [f"# {main_file.parent.name if main_file.name == 'SKILL.md' else main_file.name}", f"路徑：{main_file}\n", main_content]

    if not include_supporting_files or main_file.name != "SKILL.md":
        return "\n".join(parts)

    skill_dir = main_file.parent
    supporting_files: list[Path] = []
    for root_str, dirnames, filenames in os.walk(skill_dir):
        root_path = Path(root_str)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES and not is_junk_name(d))
        for fname in sorted(filenames):
            if is_junk_name(fname):
                continue
            fpath = root_path / fname
            if fpath == main_file:
                continue
            supporting_files.append(fpath)

    if not supporting_files:
        return "\n".join(parts)

    parts.append("\n## 附屬檔案清單")
    for sf in supporting_files:
        rel = sf.relative_to(skill_dir)
        parts.append(f"- {rel} ({sf})")

    used_chars = 0
    for sf in supporting_files:
        if sf.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        try:
            if sf.stat().st_size > 16384:
                continue
            txt = sf.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if used_chars + len(txt) > MAX_SKILL_SUPPORTING_CHARS:
            parts.append("\n[其餘附屬檔案可依上方完整路徑，視需要以 read_file 讀取]")
            break
        rel = sf.relative_to(skill_dir)
        parts.append(f"\n### 附屬檔案：{rel}\n```\n{txt}\n```")
        used_chars += len(txt)

    return "\n".join(parts)


def _default_port() -> int:
    raw = os.environ.get("MCP_PORT", "").strip()
    if raw.isdigit() and 1 <= int(raw) <= 65535:
        return int(raw)
    return DEFAULT_PORT


def main() -> None:
    parser = argparse.ArgumentParser(description="web-ai-local-mcp：供 Gemini 網頁版使用的本機 Streamable HTTP MCP 伺服器（Windows 版）")
    parser.add_argument("--host", default="127.0.0.1", help="監聽位址（預設：127.0.0.1）")
    parser.add_argument("--port", type=int, default=_default_port(), help=f"監聽連接埠（預設：.env 的 MCP_PORT，否則 {DEFAULT_PORT}）")
    parser.add_argument("--print-secret", action="store_true", help="印出 32 字元金鑰後結束")
    parser.add_argument("--rotate-secret", action="store_true", help="重新產生新的 32 字元金鑰後結束")
    parser.add_argument(
        "--require-change-summary",
        action="store_true",
        help="選用：要求 Gemini 每次回覆結尾附上已修改檔案清單（預設：關閉）",
    )
    parser.add_argument(
        "--allow-gui-sudo",
        action="store_true",
        help="選用：開放 run_admin_command，透過確認視窗與 Windows UAC 授權執行系統管理員指令（預設：關閉）",
    )
    args = parser.parse_args()

    if args.rotate_secret:
        print(get_or_create_secret(rotate=True))
        return

    secret = get_or_create_secret(rotate=False)
    if args.print_secret:
        print(secret)
        return

    mcp_path = f"/mcp/{secret}"
    masked_secret = f"{secret[:4]}****{secret[-4:]}" if len(secret) >= 8 else "****"
    print(f"[web-ai-local-mcp] 正在監聽 http://{args.host}:{args.port}/mcp/{masked_secret}", flush=True)
    print(f"[web-ai-local-mcp] 預設工作區：{DEFAULT_WORKSPACE}", flush=True)
    print(f"[web-ai-local-mcp] 指令 Shell：{describe_shell()}", flush=True)
    if ALLOW_GUI_SUDO:
        print("[web-ai-local-mcp] 已啟用 run_admin_command（確認視窗 + Windows UAC）", flush=True)

    mcp.run(
        transport="streamable-http",
        host=args.host,
        port=args.port,
        streamable_http_path=mcp_path,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


if __name__ == "__main__":
    main()
