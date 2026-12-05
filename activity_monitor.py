"""web-ai-local-mcp 的操作紀錄器，以及僅限本機存取、依專案分組的即時 Diff 監控頁。"""

from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.requests import Request

from safety import DEFAULT_WORKSPACE

BASE_DIR = Path(__file__).resolve().parent
ACTIVITY_LOG_FILE = BASE_DIR / "activity.log"
ACTIVITY_JSONL_FILE = BASE_DIR / "activity.jsonl"
GROUP_NAMES_FILE = BASE_DIR / "group_names.json"
MAX_MEMORY_EVENTS = 300
DEFAULT_GROUP = "其他操作"

GROUP_COLORS = [
    "#58a6ff",  # 藍
    "#d2a8ff",  # 紫
    "#3fb950",  # 綠
    "#f0883e",  # 橘
    "#ff7b72",  # 紅粉
    "#39c5cf",  # 青
    "#e3b341",  # 琥珀
    "#f778ba",  # 洋紅
]

# 專案根目錄判定標記（含 Windows 常見的 .sln / .csproj 與 Xcode 專案）
PROJECT_MARKERS = (".git", "AGENTS.md", "GEMINI.md", "package.json", "pyproject.toml", "requirements.txt")
PROJECT_GLOBS = ("*.xcodeproj", "*.sln", "*.csproj", "*.uproject", "ProjectSettings")

_LOCK = threading.Lock()
_EVENTS: deque[dict[str, Any]] = deque(maxlen=MAX_MEMORY_EVENTS)
_EVENT_SEQ = 0
_GROUP_REGISTRY: dict[str, dict[str, Any]] = {}
_GROUP_SEQ = 0
_CUSTOM_NAMES: dict[str, str] = {}


def _shorten_path(raw_path: str) -> str:
    """將位於預設工作區或家目錄底下的路徑縮短，方便閱讀。"""
    if not raw_path:
        return ""
    try:
        p = Path(raw_path)
        if p.is_relative_to(DEFAULT_WORKSPACE):
            rel = p.relative_to(DEFAULT_WORKSPACE)
            return str(rel) if rel.parts else str(p)
        home = Path.home()
        if p.is_relative_to(home):
            return str(Path("~") / p.relative_to(home))
    except Exception:
        pass
    return raw_path


def _extract_cwd_from_detail(detail: str) -> str:
    """重新載入歷史紀錄時，從 run_command 的 detail 文字中擷取「(cwd: ...)」。"""
    if not detail:
        return ""
    for line in detail.splitlines()[:10]:
        s = line.strip()
        if s.startswith("(cwd: ") and s.endswith(")"):
            return s[6:-1].strip()
    return ""


def _infer_project_key(*paths: str) -> str:
    """從檔案路徑或工作目錄推斷穩定的專案／儲存庫分組名稱。

    Gemini 網頁版每次呼叫工具都是無狀態連線，依推斷出的專案分組可以讓多個
    平行對話清楚分開，而不會每呼叫一次就多出一個分頁。
    """
    for raw in paths:
        if not raw:
            continue
        try:
            p = Path(raw)
            if not p.is_absolute():
                continue
            if not p.is_relative_to(DEFAULT_WORKSPACE):
                continue

            rel = p.relative_to(DEFAULT_WORKSPACE)
            if not rel.parts:
                continue

            # 修剪建置／worktree 內部子路徑（例如 Project/.build/wt/branch -> Project）
            clean_parts: list[str] = []
            for part in rel.parts:
                if part in {".build", ".worktrees", "DerivedData", "node_modules", ".git", ".venv"}:
                    break
                clean_parts.append(part)
            if not clean_parts:
                clean_parts = [rel.parts[0]]

            # 在預設工作區內往上尋找專案根目錄標記
            cur = DEFAULT_WORKSPACE.joinpath(*clean_parts)
            if cur.is_file() or (not cur.exists() and "." in cur.name):
                cur = cur.parent

            while cur != DEFAULT_WORKSPACE and cur.is_relative_to(DEFAULT_WORKSPACE):
                if cur.is_dir():
                    if any((cur / m).exists() for m in PROJECT_MARKERS) or any(
                        next(cur.glob(g), None) is not None for g in PROJECT_GLOBS
                    ):
                        return cur.name
                cur = cur.parent

            top = clean_parts[0]
            if top and not top.startswith("."):
                return top
        except Exception:
            continue

    return DEFAULT_GROUP


def _format_group_label(info: dict[str, Any]) -> str:
    custom = (info.get("custom_name") or "").strip()
    if custom:
        return custom
    return str(info.get("group_key") or DEFAULT_GROUP)


def _load_custom_names() -> None:
    if not GROUP_NAMES_FILE.is_file():
        return
    try:
        data = json.loads(GROUP_NAMES_FILE.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    _CUSTOM_NAMES[k] = v.strip()[:40]
    except Exception:
        pass


def _save_custom_names_locked() -> None:
    try:
        GROUP_NAMES_FILE.write_text(
            json.dumps(_CUSTOM_NAMES, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def _register_group_locked(group_key: str) -> dict[str, Any]:
    global _GROUP_SEQ
    key = (group_key or DEFAULT_GROUP).strip() or DEFAULT_GROUP
    existing = _GROUP_REGISTRY.get(key)
    if existing is not None:
        if key in _CUSTOM_NAMES:
            existing["custom_name"] = _CUSTOM_NAMES[key]
        existing["group_label"] = _format_group_label(existing)
        return existing

    _GROUP_SEQ += 1
    color = GROUP_COLORS[(_GROUP_SEQ - 1) % len(GROUP_COLORS)]
    info = {
        "group_key": key,
        "custom_name": _CUSTOM_NAMES.get(key, ""),
        "group_color": color,
    }
    info["group_label"] = _format_group_label(info)
    _GROUP_REGISTRY[key] = info
    return info


def _load_recent_from_disk() -> None:
    """伺服器啟動時，預先從磁碟載入自訂名稱與最近的事件（大型紀錄檔僅讀取尾端）。"""
    global _EVENT_SEQ
    _load_custom_names()
    if not ACTIVITY_JSONL_FILE.is_file():
        return
    try:
        max_tail_bytes = 512 * 1024
        with ACTIVITY_JSONL_FILE.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size > max_tail_bytes:
                f.seek(size - max_tail_bytes)
                f.readline()  # 捨棄第一行不完整的內容
            else:
                f.seek(0)
            raw = f.read().decode("utf-8", errors="replace")
        for line in raw.splitlines()[-MAX_MEMORY_EVENTS:]:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    cwd_hint = _extract_cwd_from_detail(str(item.get("detail") or ""))
                    gkey = _infer_project_key(str(item.get("full_target") or ""), cwd_hint)
                    ginfo = _register_group_locked(gkey)
                    item["session_id"] = ginfo["group_key"]
                    item["session_label"] = ginfo["group_label"]
                    item["session_color"] = ginfo["group_color"]
                    _EVENTS.append(item)
                    _EVENT_SEQ = max(_EVENT_SEQ, int(item.get("id", 0)))
            except Exception:
                continue
    except OSError:
        pass


_load_recent_from_disk()


def rename_session(session_id: str, new_name: str) -> dict[str, Any]:
    """設定或清除專案分組的自訂顯示名稱。"""
    key = (session_id or DEFAULT_GROUP).strip() or DEFAULT_GROUP
    cleaned = (new_name or "").strip()[:40]
    with _LOCK:
        if cleaned:
            _CUSTOM_NAMES[key] = cleaned
        else:
            _CUSTOM_NAMES.pop(key, None)
        _save_custom_names_locked()

        info = _register_group_locked(key)
        info["custom_name"] = cleaned
        info["group_label"] = _format_group_label(info)
        return {
            "session_id": info["group_key"],
            "session_label": info["group_label"],
            "custom_name": info["custom_name"],
            "session_color": info["group_color"],
        }


# 動作顯示標籤（純文字，不使用表情符號）
ACTION_LABELS = {
    "edit_file": "[修改] 修改檔案",
    "write_file": "[寫入] 寫入檔案",
    "run_command": "[指令] 執行指令",
    "start_background_command": "[背景] 背景工作",
    "get_background_job": "[查詢] 查詢進度",
    "run_admin_command": "[管理] 系統管理員指令",
    "read_file": "[讀取] 讀取檔案",
    "list_files": "[瀏覽] 檢視資料夾",
    "search_files": "[搜尋] 搜尋程式碼",
    "list_skills": "[技能] 檢視 Skills",
    "read_skill": "[技能] 讀取 Skill",
}


def record_activity(
    action: str,
    target: str,
    summary: str,
    *,
    category: str = "mutation",
    detail: str = "",
    status: str = "ok",
    print_to_terminal: bool = True,
    session_id: str = "",
    client_name: str = "",
    project_hint: str = "",
) -> dict[str, Any]:
    """記錄一筆工具事件，並依專案／儲存庫自動分組。"""
    global _EVENT_SEQ
    now = datetime.now()
    ts_display = now.strftime("%H:%M:%S")
    ts_iso = now.isoformat(timespec="seconds")
    short_target = _shorten_path(target)
    gkey = _infer_project_key(target, project_hint)

    label = ACTION_LABELS.get(action, f"[工具] {action}")
    if status != "ok":
        label = f"[失敗] {label}"

    with _LOCK:
        _EVENT_SEQ += 1
        ginfo = _register_group_locked(gkey)
        event = {
            "id": _EVENT_SEQ,
            "time": ts_display,
            "iso_time": ts_iso,
            "action": action,
            "label": label,
            "category": category,
            "target": short_target,
            "full_target": target,
            "summary": summary,
            "detail": detail[:12000] if detail else "",
            "status": status,
            "session_id": ginfo["group_key"],
            "session_label": ginfo["group_label"],
            "session_color": ginfo["group_color"],
            "client_name": client_name,
        }
        _EVENTS.append(event)

        try:
            with ACTIVITY_JSONL_FILE.open("a", encoding="utf-8") as jf:
                jf.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass

        if print_to_terminal:
            log_line = f"[{ts_display}] [{ginfo['group_label']}] {label}：{short_target}"
            if summary:
                log_line += f"（{summary}）"
            try:
                with ACTIVITY_LOG_FILE.open("a", encoding="utf-8") as lf:
                    lf.write(log_line + "\n")
            except OSError:
                pass

    return event


def get_recent_events(
    only_mutations: bool = False,
    session_id: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """回傳（由新到舊並帶有即時分組標籤的事件, 目前活躍分組摘要）。"""
    with _LOCK:
        all_items = [dict(e) for e in _EVENTS]
        registry_copy = {k: dict(v) for k, v in _GROUP_REGISTRY.items()}

    for ev in all_items:
        gkey = str(ev.get("session_id") or DEFAULT_GROUP)
        info = registry_copy.get(gkey)
        if info:
            ev["session_label"] = info["group_label"]
            ev["session_color"] = info["group_color"]

    if only_mutations:
        base_items = [e for e in all_items if e.get("category") == "mutation"]
    else:
        base_items = all_items

    counts: dict[str, int] = {}
    last_seen: dict[str, int] = {}
    for ev in base_items:
        gkey = str(ev.get("session_id") or DEFAULT_GROUP)
        counts[gkey] = counts.get(gkey, 0) + 1
        last_seen[gkey] = max(last_seen.get(gkey, 0), int(ev.get("id", 0)))

    groups: list[dict[str, Any]] = []
    for gkey, cnt in counts.items():
        info = registry_copy.get(gkey) or {
            "group_key": gkey,
            "group_label": gkey,
            "custom_name": "",
            "group_color": GROUP_COLORS[0],
        }
        groups.append(
            {
                "session_id": info["group_key"],
                "session_label": info["group_label"],
                "custom_name": info.get("custom_name", ""),
                "session_color": info["group_color"],
                "count": cnt,
                "last_id": last_seen.get(gkey, 0),
            }
        )
    groups.sort(key=lambda s: s["last_id"], reverse=True)

    filtered = base_items
    if session_id and session_id != "all":
        filtered = [e for e in base_items if str(e.get("session_id") or DEFAULT_GROUP) == session_id]
    filtered = list(reversed(filtered))
    return filtered, groups


def is_local_only_request(request: Request, *, require_same_origin_post: bool = False) -> bool:
    """嚴格只允許本機直接連線；阻擋經過代理／Cloudflare 隧道的請求與 DNS rebinding。"""
    forbidden_headers = (
        "cf-connecting-ip",
        "cf-ray",
        "cf-visitor",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-real-ip",
    )
    for h in forbidden_headers:
        if request.headers.get(h):
            return False

    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):
        hostname = host.split("]", 1)[0] + "]" if "]" in host else host
    else:
        hostname = host.split(":", 1)[0]
    if hostname not in ("127.0.0.1", "localhost", "[::1]"):
        return False

    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        return False

    if require_same_origin_post:
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" not in ctype:
            return False
        sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch and sec_fetch not in ("same-origin", "none"):
            return False
        origin = (request.headers.get("origin") or "").strip().lower()
        if origin and origin not in (
            f"http://{host}",
            f"https://{host}",
        ):
            return False

    return True


ACTIVITY_PAGE_HTML = """<!doctype html>
<html lang="zh-Hant-TW">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Web AI 本機異動即時監控</title>
  <style>
    :root {
      --bg: #0f1117;
      --card: #171a23;
      --border: #262b38;
      --text: #e6e9f2;
      --muted: #8b93a7;
      --green-bg: rgba(46, 160, 67, 0.16);
      --green: #56d364;
      --red-bg: rgba(248, 81, 73, 0.16);
      --red: #ff7b72;
      --blue: #58a6ff;
      --amber: #e3b341;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", "Microsoft JhengHei UI", "Microsoft JhengHei", "PingFang TC", -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    header {
      position: sticky;
      top: 0;
      z-index: 10;
      background: rgba(15, 17, 23, 0.94);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      padding: 14px 20px 10px;
    }
    .header-top {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .title { font-size: 16px; font-weight: 600; display: flex; align-items: center; gap: 8px; }
    .dot {
      width: 9px; height: 9px; border-radius: 50%;
      background: var(--green); display: inline-block;
      box-shadow: 0 0 8px var(--green);
    }
    .dot.paused { background: var(--amber); box-shadow: none; }
    .controls { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .session-bar {
      margin-top: 10px;
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
    }
    .session-bar-label { font-size: 12px; color: var(--muted); }
    button {
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 5px 11px;
      font-size: 12.5px;
      cursor: pointer;
      font-family: inherit;
    }
    button:hover { border-color: var(--blue); }
    button.active { background: rgba(88, 166, 255, 0.16); border-color: var(--blue); color: var(--blue); }
    .session-group {
      display: inline-flex;
      align-items: center;
      border-radius: 999px;
      overflow: hidden;
      border: 1px solid var(--border);
      background: var(--card);
    }
    .session-group.active {
      border-color: var(--blue);
      background: rgba(88, 166, 255, 0.14);
    }
    .session-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      border: none;
      border-radius: 0;
      background: transparent;
      padding: 4px 8px 4px 10px;
      font-size: 12px;
      color: var(--text);
    }
    .session-group.active .session-pill { color: var(--blue); }
    .rename-btn {
      border: none;
      border-left: 1px solid var(--border);
      border-radius: 0;
      background: transparent;
      padding: 4px 8px;
      font-size: 11px;
      color: var(--muted);
    }
    .rename-btn:hover { color: var(--text); background: rgba(255,255,255,0.06); }
    .session-dot {
      width: 8px; height: 8px; border-radius: 50%; display: inline-block;
    }
    main { max-width: 1020px; margin: 18px auto 48px; padding: 0 16px; }
    .hint { color: var(--muted); font-size: 12px; margin-bottom: 14px; }
    .empty {
      text-align: center; color: var(--muted); padding: 48px 16px;
      background: var(--card); border: 1px dashed var(--border); border-radius: 12px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      margin-bottom: 12px;
      overflow: hidden;
    }
    .card-head {
      padding: 12px 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      cursor: pointer;
    }
    .card-left { display: flex; align-items: center; gap: 8px; min-width: 0; flex-wrap: wrap; }
    .time { font-family: "Cascadia Mono", Consolas, ui-monospace, monospace; font-size: 12px; color: var(--muted); }
    .session-tag {
      font-size: 11.5px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid currentColor;
      white-space: nowrap;
    }
    .badge {
      font-size: 12px; font-weight: 600; padding: 2px 8px; border-radius: 999px;
      background: rgba(88, 166, 255, 0.14); color: var(--blue); white-space: nowrap;
    }
    .badge.edit { background: rgba(227, 179, 65, 0.16); color: var(--amber); }
    .badge.write { background: rgba(86, 211, 100, 0.16); color: var(--green); }
    .badge.cmd { background: rgba(188, 140, 255, 0.16); color: #d2a8ff; }
    .badge.err { background: var(--red-bg); color: var(--red); }
    .target {
      font-family: "Cascadia Mono", Consolas, ui-monospace, monospace;
      font-size: 13px; color: var(--text); word-break: break-all;
    }
    .summary { font-size: 12px; color: var(--muted); white-space: nowrap; }
    .detail {
      border-top: 1px solid var(--border);
      background: #0b0d12;
      padding: 10px 12px;
      font-family: "Cascadia Mono", Consolas, ui-monospace, monospace;
      font-size: 12px;
      overflow-x: auto;
      white-space: pre;
      max-height: 460px;
      overflow-y: auto;
    }
    .diff-add { background: var(--green-bg); color: var(--green); display: block; }
    .diff-del { background: var(--red-bg); color: var(--red); display: block; }
    .diff-hunk { color: var(--blue); display: block; }
    .diff-norm { color: #c9d1d9; display: block; }
  </style>
</head>
<body>
  <header>
    <div class="header-top">
      <div class="title">
        <span id="statusDot" class="dot"></span>
        <span>Web AI 本機異動即時監控</span>
      </div>
      <div class="controls">
        <button id="btnAll" class="active" onclick="setMode(false)">全部操作（含讀取）</button>
        <button id="btnMutations" onclick="setMode(true)">只看檔案異動與指令</button>
        <button id="btnPause" onclick="togglePause()">暫停更新</button>
      </div>
    </div>
    <div id="sessionBar" class="session-bar"></div>
  </header>
  <main>
    <div class="hint">僅限本機存取（127.0.0.1），每 2 秒自動更新。操作會依所屬專案／儲存庫自動分類，也可以點擊上方標籤旁的「改名」自訂顯示名稱；點擊任一筆紀錄可展開查看紅綠差異（Diff）或指令輸出。</div>
    <div id="list"></div>
  </main>
  <script>
    let onlyMutations = false;
    let selectedSession = 'all';
    let paused = false;
    let reqSeq = 0;
    let lastRenderSig = '';
    const expandedIds = new Set();

    function setMode(mutOnly) {
      onlyMutations = mutOnly;
      lastRenderSig = '';
      document.getElementById('btnMutations').classList.toggle('active', mutOnly);
      document.getElementById('btnAll').classList.toggle('active', !mutOnly);
      fetchEvents();
    }

    function setSession(sid) {
      selectedSession = sid;
      lastRenderSig = '';
      fetchEvents();
    }

    async function renameSessionPrompt(sid, currentCustom) {
      const next = window.prompt('為這個專案標籤自訂名稱（留空即恢復預設專案名稱）：', currentCustom || '');
      if (next === null) return;
      try {
        await fetch('/activity/rename', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: sid, name: next })
        });
        lastRenderSig = '';
        fetchEvents();
      } catch (e) {
        console.error(e);
      }
    }

    function togglePause() {
      paused = !paused;
      document.getElementById('btnPause').textContent = paused ? '繼續更新' : '暫停更新';
      document.getElementById('statusDot').classList.toggle('paused', paused);
    }

    function escapeHtml(s) {
      return String(s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function renderDiff(text) {
      return text.split('\\n').map(line => {
        const safe = escapeHtml(line);
        if (line.startsWith('+') && !line.startsWith('+++')) return '<span class="diff-add">' + safe + '</span>';
        if (line.startsWith('-') && !line.startsWith('---')) return '<span class="diff-del">' + safe + '</span>';
        if (line.startsWith('@@') || line.startsWith('---') || line.startsWith('+++')) return '<span class="diff-hunk">' + safe + '</span>';
        return '<span class="diff-norm">' + safe + '</span>';
      }).join('');
    }

    function badgeClass(ev) {
      if (ev.status !== 'ok') return 'badge err';
      if (ev.action === 'edit_file') return 'badge edit';
      if (ev.action === 'write_file') return 'badge write';
      if (ev.action === 'run_command' || ev.action === 'start_background_command' || ev.action === 'run_admin_command') return 'badge cmd';
      return 'badge';
    }

    function toggleExpand(id) {
      if (expandedIds.has(id)) expandedIds.delete(id);
      else expandedIds.add(id);
      lastRenderSig = '';
      fetchEvents();
    }

    function renderSessions(sessions) {
      const bar = document.getElementById('sessionBar');
      bar.innerHTML = '';
      if (!sessions || sessions.length === 0) return;

      const labelEl = document.createElement('span');
      labelEl.className = 'session-bar-label';
      labelEl.textContent = '依專案篩選：';
      bar.appendChild(labelEl);

      const total = sessions.reduce((acc, s) => acc + s.count, 0);
      const allBtn = document.createElement('button');
      allBtn.style.borderRadius = '999px';
      if (selectedSession === 'all') allBtn.className = 'active';
      allBtn.textContent = `全部 (${total})`;
      allBtn.addEventListener('click', () => setSession('all'));
      bar.appendChild(allBtn);

      for (const s of sessions) {
        const grp = document.createElement('span');
        grp.className = 'session-group' + (selectedSession === s.session_id ? ' active' : '');

        const pill = document.createElement('button');
        pill.className = 'session-pill';
        const dot = document.createElement('span');
        dot.className = 'session-dot';
        dot.style.background = s.session_color || '#58a6ff';
        pill.appendChild(dot);
        pill.appendChild(document.createTextNode(`${s.session_label} (${s.count})`));
        pill.addEventListener('click', () => setSession(s.session_id));

        const ren = document.createElement('button');
        ren.className = 'rename-btn';
        ren.title = '自訂標籤名稱';
        ren.textContent = '改名';
        ren.addEventListener('click', () => renameSessionPrompt(s.session_id, s.custom_name || ''));

        grp.appendChild(pill);
        grp.appendChild(ren);
        bar.appendChild(grp);
      }
    }

    async function fetchEvents() {
      const mySeq = ++reqSeq;
      try {
        const qs = new URLSearchParams({
          only_mutations: onlyMutations ? '1' : '0',
          session_id: selectedSession
        });
        const res = await fetch('/activity/events?' + qs.toString());
        if (mySeq !== reqSeq) return;
        const data = await res.json();
        const sessions = data.sessions || [];
        if (selectedSession !== 'all' && !sessions.some(s => s.session_id === selectedSession)) {
          selectedSession = 'all';
          lastRenderSig = '';
          fetchEvents();
          return;
        }
        const events = data.events || [];
        const sig = JSON.stringify({
          m: onlyMutations,
          s: selectedSession,
          e: Array.from(expandedIds).sort(),
          sc: sessions.map(x => [x.session_id, x.session_label, x.count]),
          ev: events.map(x => [x.id, x.session_label, x.status])
        });
        if (sig === lastRenderSig) return;
        lastRenderSig = sig;

        renderSessions(sessions);
        const list = document.getElementById('list');
        if (events.length === 0) {
          list.innerHTML = '<div class="empty">目前還沒有任何操作紀錄。網頁 AI 修改檔案或執行指令後，這裡會立即顯示。</div>';
          return;
        }
        list.innerHTML = events.map(ev => {
          const isOpen = expandedIds.has(ev.id);
          const hasDetail = Boolean(ev.detail && ev.detail.trim());
          const sColor = escapeHtml(ev.session_color || '#58a6ff');
          const sLabel = escapeHtml(ev.session_label || '其他操作');
          return `
            <div class="card">
              <div class="card-head" data-ev-id="${Number(ev.id)}">
                <div class="card-left">
                  <span class="time">${escapeHtml(ev.time)}</span>
                  <span class="session-tag" style="color:${sColor}">${sLabel}</span>
                  <span class="${badgeClass(ev)}">${escapeHtml(ev.label)}</span>
                  <span class="target">${escapeHtml(ev.target)}</span>
                </div>
                <div class="summary">${escapeHtml(ev.summary)}${hasDetail ? (isOpen ? ' ▲' : ' ▼') : ''}</div>
              </div>
              ${isOpen && hasDetail ? `<div class="detail">${renderDiff(ev.detail)}</div>` : ''}
            </div>
          `;
        }).join('');
        list.querySelectorAll('.card-head').forEach(el => {
          el.addEventListener('click', () => toggleExpand(Number(el.dataset.evId)));
        });
      } catch (e) {
        console.error(e);
      }
    }

    fetchEvents();
    setInterval(() => { if (!paused) fetchEvents(); }, 2000);
  </script>
</body>
</html>
"""


def render_activity_html() -> str:
    return ACTIVITY_PAGE_HTML
