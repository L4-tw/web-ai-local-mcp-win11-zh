"""自動探索並讀取 Antigravity 全域／專案 Skills 與 GEMINI.md / AGENTS.md 規範檔案（Windows / macOS 通用）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from safety import DEFAULT_WORKSPACE, HOME_DIR

SKIP_DIR_NAMES = {
    ".git",
    ".build",
    "DerivedData",
    "node_modules",
    ".tmp.driveupload",
    ".venv",
    "venv",
    "Pods",
    "__pycache__",
    ".trash",
    # Windows 系統與常見建置資料夾
    "$RECYCLE.BIN",
    "System Volume Information",
    ".vs",
    ".idea",
}

# 掃描時一律忽略的系統雜訊檔案（macOS 與 Windows）
JUNK_FILE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", "ehthumbs.db"}


def is_junk_name(name: str) -> bool:
    return name.startswith("._") or name in JUNK_FILE_NAMES or name.lower() in {"thumbs.db", "desktop.ini"}


@dataclass(frozen=True)
class SkillEntry:
    name: str
    description: str
    source: str
    skill_md_path: Path
    skill_dir: Path


@dataclass(frozen=True)
class GuideEntry:
    name: str
    source: str
    file_path: Path


def _parse_frontmatter(text: str) -> tuple[str, str]:
    """不依賴外部 YAML 套件，從 YAML frontmatter 擷取 name 與 description。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return "", ""

    fm_lines: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        fm_lines.append(line)
    else:
        return "", ""

    name = ""
    description = ""
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line or line[0].isspace():
            i += 1
            continue
        stripped = line.strip()
        if stripped.startswith("name:") and not name:
            name = stripped[len("name:") :].strip().strip("\"'")
        elif stripped.startswith("description:") and not description:
            rest = stripped[len("description:") :].strip()
            if rest in {"|", ">", "|-", ">-"}:
                block: list[str] = []
                i += 1
                while i < len(fm_lines):
                    next_line = fm_lines[i]
                    if next_line and not next_line[0].isspace():
                        i -= 1
                        break
                    block.append(next_line.strip())
                    i += 1
                description = " ".join(part for part in block if part)
            else:
                description = rest.strip("\"'")
        i += 1
    return name, description


def _fallback_description(text: str) -> str:
    in_fm = False
    lines = text.lstrip("\ufeff").splitlines()
    for idx, line in enumerate(lines):
        s = line.strip()
        if idx == 0 and s == "---":
            in_fm = True
            continue
        if in_fm:
            if s == "---":
                in_fm = False
            continue
        if not s or s.startswith("#"):
            continue
        return s[:180]
    return "（無簡介）"


def _read_skill_entry(skill_md: Path, source: str) -> SkillEntry | None:
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fm_name, fm_desc = _parse_frontmatter(text)
    name = fm_name or skill_md.parent.name
    desc = fm_desc or _fallback_description(text)
    return SkillEntry(
        name=name,
        description=desc,
        source=source,
        skill_md_path=skill_md,
        skill_dir=skill_md.parent,
    )


def _global_skill_roots() -> list[tuple[Path, str]]:
    roots: list[tuple[Path, str]] = [
        (HOME_DIR / ".gemini" / "antigravity" / "skills", "global-antigravity"),
        (HOME_DIR / ".gemini" / "skills", "global-gemini"),
        (HOME_DIR / ".gemini" / "config" / "skills", "global-gemini-config"),
        (HOME_DIR / ".agents" / "skills", "global-agents"),
    ]
    plugins_dir = HOME_DIR / ".gemini" / "config" / "plugins"
    if plugins_dir.is_dir():
        try:
            for plugin in sorted(plugins_dir.iterdir()):
                if plugin.is_dir() and not is_junk_name(plugin.name):
                    candidate = plugin / "skills"
                    if candidate.is_dir():
                        roots.append((candidate, f"plugin:{plugin.name}"))
        except OSError:
            pass

    roots.append((HOME_DIR / ".gemini" / "antigravity" / "builtin" / "skills", "builtin"))
    return roots


def _scan_skill_root(root: Path, source: str, seen_dirs: set[Path], results: list[SkillEntry]) -> None:
    if not root.is_dir():
        return
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return

    for entry in entries:
        if is_junk_name(entry.name):
            continue
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if skill_md.is_file():
            try:
                resolved = entry.resolve()
            except OSError:
                resolved = entry
            if resolved in seen_dirs:
                continue
            parsed = _read_skill_entry(skill_md, source)
            if parsed:
                seen_dirs.add(resolved)
                results.append(parsed)


def _scan_project_tree(
    base_dir: Path,
    seen_skill_dirs: set[Path],
    skills: list[SkillEntry],
    seen_guides: set[Path],
    guides: list[GuideEntry],
    max_depth: int = 4,
) -> None:
    if not base_dir.is_dir():
        return

    base_depth = len(base_dir.parts)
    for root_str, dirnames, filenames in os.walk(base_dir):
        root_path = Path(root_str)
        depth = len(root_path.parts) - base_depth

        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIR_NAMES and not is_junk_name(d)
        )

        if depth <= 3:
            for fname in sorted(filenames):
                if is_junk_name(fname):
                    continue
                if fname.upper() in {"GEMINI.MD", "AGENTS.MD"}:
                    fpath = root_path / fname
                    try:
                        resolved = fpath.resolve()
                    except OSError:
                        resolved = fpath
                    if resolved not in seen_guides:
                        seen_guides.add(resolved)
                        rel = str(fpath)
                        try:
                            rel = str(fpath.relative_to(DEFAULT_WORKSPACE))
                        except ValueError:
                            pass
                        guides.append(GuideEntry(name=rel, source="project-guide", file_path=fpath))

        if root_path.name.lower() == "skills":
            _scan_skill_root(root_path, "project", seen_skill_dirs, skills)
            dirnames[:] = []
            continue

        if depth >= max_depth:
            dirnames[:] = []


def discover_all(
    project_path: Path | None = None,
    include_builtin: bool = True,
) -> tuple[list[SkillEntry], list[GuideEntry]]:
    """探索所有全域與專案 Skills，以及 GEMINI.md / AGENTS.md 規範檔案。"""
    seen_skill_dirs: set[Path] = set()
    skills: list[SkillEntry] = []
    seen_guides: set[Path] = set()
    guides: list[GuideEntry] = []

    global_guide_candidates = [
        (HOME_DIR / "GEMINI.md", "global-guide"),
        (HOME_DIR / ".gemini" / "GEMINI.md", "global-guide"),
        (HOME_DIR / ".gemini" / "AGENTS.md", "global-guide"),
        (HOME_DIR / ".gemini" / "config" / "GEMINI.md", "global-guide"),
        (HOME_DIR / ".gemini" / "config" / "AGENTS.md", "global-guide"),
        (HOME_DIR / ".gemini" / "antigravity" / "GEMINI.md", "global-guide"),
        (HOME_DIR / ".agents" / "AGENTS.md", "global-guide"),
    ]
    for gpath, gsource in global_guide_candidates:
        if gpath.is_file():
            resolved = gpath.resolve()
            if resolved not in seen_guides:
                seen_guides.add(resolved)
                guides.append(GuideEntry(name=str(gpath), source=gsource, file_path=gpath))

    # Antigravity 全域規則資料夾（~/.gemini/config/rules/*.md）
    rules_dir = HOME_DIR / ".gemini" / "config" / "rules"
    if rules_dir.is_dir():
        try:
            for rule in sorted(rules_dir.glob("*.md"), key=lambda p: p.name.lower()):
                resolved = rule.resolve()
                if rule.is_file() and resolved not in seen_guides:
                    seen_guides.add(resolved)
                    guides.append(GuideEntry(name=str(rule), source="global-rule", file_path=rule))
        except OSError:
            pass

    scan_root = project_path if project_path is not None else DEFAULT_WORKSPACE
    if scan_root.exists():
        _scan_project_tree(scan_root, seen_skill_dirs, skills, seen_guides, guides)

    for root, source in _global_skill_roots():
        if source == "builtin" and not include_builtin:
            continue
        _scan_skill_root(root, source, seen_skill_dirs, skills)

    return skills, guides
