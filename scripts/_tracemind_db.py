from __future__ import annotations

import difflib
import html
import json
import sqlite3
import time
from pathlib import Path
from typing import Iterable


DATA_DIR = ".mpm-data"
DB_NAME = "mcp_memory.db"
TRACE_MIND_RULES_BLOCK = """## TraceMind Protocol

Use TraceMind for project-local memory. The TraceMind skill provides Python scripts; no MCP configuration is required.
Do not use MPM tools for TraceMind runtime; use the bundled scripts directly.

Use the current project root as `--root .` unless the user explicitly names another root.

Required behavior:

- After important code, document, architecture, debugging, validation, or decision changes, record a memo:
  `python <tracemind-skill-dir>/scripts/memo.py add "why this changed" --root . --category 修改 --entity "Entity" --act "Action" --path "relative/path"`
- To recall project history, brainstorm multiple synonyms to overcome strict SQL matching (e.g., "按钮 按键 button"), then use:
  `python <tracemind-skill-dir>/scripts/recall.py "synonym1 synonym2 synonym3" --root . [--category "OptionalTag"]`
- To render the timeline, use:
  `python <tracemind-skill-dir>/scripts/timeline.py --root .`
- When the user says "记住", "记住了", "记下来", "铁律", "避坑", "经验", or "策略记忆", record it as an iron-rule memo that recall can find later:
  `python <tracemind-skill-dir>/scripts/memo.py add "the lesson" --root . --category 铁律 --entity "Entity" --act "Iron Rule" --path "relative/path"`
- When work is blocked, pending, waiting for confirmation, or should become a todo/hook, use:
  `python <tracemind-skill-dir>/scripts/hook.py ... --root .`

Keep memo history and hooks separate.
"""


def project_root(value: str | None = None) -> Path:
    root = Path(value or ".").resolve()
    if not root.exists() or not root.is_dir():
        raise SystemExit(f"project root is not a directory: {root}")
    return root


def skill_root() -> Path:
    return Path(__file__).resolve().parent.parent


def bootstrap_project(root: Path) -> None:
    db_path(root).parent.mkdir(parents=True, exist_ok=True)
    dev_log_archive_path(root).parent.mkdir(parents=True, exist_ok=True)



def db_path(root: Path) -> Path:
    return root / DATA_DIR / DB_NAME


def dev_log_path(root: Path) -> Path:
    return root / "dev-log.md"


def dev_log_archive_path(root: Path) -> Path:
    return root / "dev-log-archive" / "memo_archive.jsonl"


def connect(root: Path) -> sqlite3.Connection:
    path = db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    ensure_schema(conn)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS memos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL DEFAULT '开发',
            entity TEXT NOT NULL DEFAULT 'System',
            act TEXT NOT NULL DEFAULT 'Manual Entry',
            path TEXT NOT NULL DEFAULT '-',
            content TEXT NOT NULL,
            session_id TEXT,
            timestamp TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS pending_hooks (
            hook_id TEXT PRIMARY KEY,
            description TEXT NOT NULL,
            priority TEXT DEFAULT 'medium',
            context TEXT,
            tag TEXT,
            status TEXT DEFAULT 'open',
            related_task_id TEXT,
            result_summary TEXT,
            expires_at TEXT,
            summary TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_memos_category ON memos(category);
        CREATE INDEX IF NOT EXISTS idx_memos_entity ON memos(entity);
        CREATE INDEX IF NOT EXISTS idx_memos_timestamp ON memos(timestamp DESC);
        CREATE INDEX IF NOT EXISTS idx_pending_hooks_status ON pending_hooks(status, created_at);
        """
    )
    conn.commit()


def project_name(root: Path) -> str:
    return root.name or root.resolve().name


def session_id() -> str:
    return f"{time.time_ns():x}"[:8]


def like_filter(columns: Iterable[str], words: list[str], params: list[str]) -> str:
    if not words:
        return ""
    groups = []
    for word in words:
        groups.append("(" + " OR ".join(f"{col} LIKE ?" for col in columns) + ")")
        params.extend([f"%{word}%"] * len(list(columns)))
    return " AND (" + " OR ".join(groups) + ")"


def like_score(columns: Iterable[str], words: list[str], params: list[str]) -> str:
    if not words:
        return "0"
    groups = []
    for word in words:
        groups.append("(" + " OR ".join(f"{col} LIKE ?" for col in columns) + ")")
        params.extend([f"%{word}%"] * len(list(columns)))
    return " + ".join(groups)


def exact_score(columns: Iterable[str], phrase: str, params: list[str]) -> str:
    phrase = phrase.strip()
    if not phrase:
        return "0"
    conditions = []
    for col in columns:
        conditions.append(f"{col} LIKE ?")
        params.append(f"%{phrase}%")
    return "(" + " OR ".join(conditions) + ")"


def expand_fuzzy_keywords(conn: sqlite3.Connection, words: list[str], cutoff: float = 0.5) -> list[str]:
    cursor = conn.execute(
        "SELECT DISTINCT entity FROM memos UNION SELECT DISTINCT category FROM memos"
    )
    index_pool = [row[0] for row in cursor.fetchall() if row[0]]
    
    expanded = set(words)
    for w in words:
        matches = difflib.get_close_matches(w, index_pool, n=3, cutoff=cutoff)
        expanded.update(matches)
    return list(expanded)


def print_rows(title: str, rows: Iterable[sqlite3.Row], formatter) -> None:
    rows = list(rows)
    print(f"{title} ({len(rows)}):")
    if not rows:
        print("- none")
        return
    for row in rows:
        print(formatter(row))


def escape(value: object) -> str:
    return html.escape("" if value is None else str(value))


def memo_archive_entry(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "category": row["category"],
        "entity": row["entity"],
        "act": row["act"],
        "path": row["path"],
        "content": row["content"],
        "session_id": row["session_id"],
        "timestamp": row["timestamp"],
    }


def sync_dev_log(root: Path, conn: sqlite3.Connection, limit: int = 100) -> Path:
    rows = conn.execute("SELECT * FROM memos ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    lines = [
        f"# Dev Log: {project_name(root)} (Surgical Snapshot)",
        "",
        "<!-- 由 TraceMind skill 自动生成，请勿手动编辑 -->",
        "",
    ]
    for row in rows:
        lines.append(
            f"- [{row['content']}] **{row['timestamp']}**: {row['category']} ({row['entity']}) {row['act']}"
        )
    path = dev_log_path(root)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def append_dev_log_archive(root: Path, row: sqlite3.Row) -> Path:
    path = dev_log_archive_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(memo_archive_entry(row), ensure_ascii=False) + "\n")
    return path
