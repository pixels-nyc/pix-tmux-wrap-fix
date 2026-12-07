"""
run_ledger.py — Single agent-run ledger for PiX OS spawn/stop/check flows.

The ledger is the `agents` table in ~/.config/tmux/agents.db
($TMUX_DB_PATH overrides). Every pix/hat spawn records a row here;
stop, reaping, and completion checks update it. Readers (agent runs,
trix, GTK agent surfaces, telemetry) all query this one table instead
of inferring state from tmux alone.

Schema additions over the legacy table (applied idempotently):
  harness        TEXT  harness bin (muse, agy, pi, ...)
  hat            TEXT  hat persona worn at spawn
  account        TEXT  pix auth account identity
  provider       TEXT  credential provider
  conversation   TEXT  harness conversation/session id
  task_id        TEXT  linked calendar task id (when spawned for a task)
  exit_status    TEXT  completion outcome (completed, error, stopped, ...)
  exit_summary   TEXT  one-line completion summary
  exit_at        TEXT  completion timestamp (UTC ISO)

Status values stay within the legacy CHECK constraint
(idle/running/waiting/paused/dead); completion detail lives in the
exit_* columns so the duration trigger keeps working.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LEDGER_ENV_VAR = "TMUX_DB_PATH"

LEDGER_COLUMNS = (
    ("harness", "TEXT"),
    ("hat", "TEXT"),
    ("account", "TEXT"),
    ("provider", "TEXT"),
    ("conversation", "TEXT"),
    ("task_id", "TEXT"),
    ("exit_status", "TEXT"),
    ("exit_summary", "TEXT"),
    ("exit_at", "TEXT"),
    ("suspended_at", "TEXT"),
    ("worktree", "TEXT"),
    ("wt_slug", "TEXT"),
    ("git_plus_mode", "TEXT"),
    ("trashed_at", "TEXT"),
    ("profile_id", "TEXT"),
    ("launch_spec", "TEXT"),
    ("origin_cli", "TEXT"),
    ("origin_id", "TEXT"),
)

_KNOWN_ROLES = ("COORDINATOR", "BUILDER", "TESTER", "MONITOR", "CUSTOM",
                "SUPERVISOR", "PI_AGENT")


CANONICAL_LEDGER_PATH = Path.home() / ".config" / "tmux" / "agents.db"

_LEGACY_LEDGER_NAMES = ("lazy-terminal/agents.db",)


def ledger_path() -> Path:
    """Single canonical ledger: ~/.config/tmux/agents.db.

    $TMUX_DB_PATH is honored only when it names a non-legacy file
    (explicit test/dev override). The old lazy-terminal default is
    always remapped to the canonical path so every writer and reader
    converges on one file.
    """
    override = os.environ.get(LEDGER_ENV_VAR)
    if override:
        for legacy in _LEGACY_LEDGER_NAMES:
            if legacy in override:
                return CANONICAL_LEDGER_PATH
        return Path(override)
    return CANONICAL_LEDGER_PATH


_SCHEMA_ENSURED: set = set()


def _connect_ledger(path: Path, *, readonly: bool = False, timeout: float = 5.0) -> sqlite3.Connection:
    """Open a SQLite connection to the ledger with WAL/busy_timeout tuning."""
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout)
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        return conn
    conn = sqlite3.connect(str(path), timeout=timeout)
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def ensure_ledger_schema(db_path: Optional[Path] = None) -> Path:
    """Create the DB/table when missing and add ledger columns + indexes. Never raises."""
    path = db_path or ledger_path()
    try:
        st = path.stat()
        cache_key = (str(path), st.st_ino)
        if cache_key in _SCHEMA_ENSURED:
            return path
    except OSError:
        cache_key = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.cursor()
            cur.execute(
                """CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'CUSTOM',
                    parent_id TEXT DEFAULT NULL,
                    status TEXT DEFAULT 'idle',
                    pane_id TEXT DEFAULT NULL,
                    session_name TEXT DEFAULT NULL,
                    window_name TEXT DEFAULT NULL,
                    loop_mode TEXT DEFAULT 'manual',
                    spawned_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    socket_name TEXT DEFAULT NULL,
                    host TEXT DEFAULT 'local'
                )"""
            )
            cur.execute("PRAGMA table_info(agents)")
            have = {row[1] for row in cur.fetchall()}
            for col, coltype in LEDGER_COLUMNS:
                if col not in have:
                    cur.execute(
                        f"ALTER TABLE agents ADD COLUMN {col} {coltype}")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_agents_status ON agents(status)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_agents_session_name ON agents(session_name)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_agents_updated_at ON agents(updated_at)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_agents_conversation ON agents(conversation)")
            conn.commit()
            try:
                _SCHEMA_ENSURED.add((str(path), path.stat().st_ino))
            except OSError:
                pass
        finally:
            conn.close()
    except Exception:
        pass
    return path


def _role_for_hat(hat: Optional[str]) -> str:
    mapping = {
        "coordinator": "COORDINATOR",
        "operator": "SUPERVISOR",
        "auditor": "MONITOR",
        "reviewer": "MONITOR",
        "tester": "TESTER",
        "builder": "BUILDER",
        "developer": "CUSTOM",
        "monitor": "MONITOR",
    }
    role = mapping.get((hat or "").strip().lower(), "CUSTOM")
    return role if role in _KNOWN_ROLES else "CUSTOM"


def sanitize_session_name(session: Optional[str], fallback: str) -> Tuple[str, Optional[str]]:
    """Ensure a tmux session_name is never a raw target ID or command string.

    Returns ``(clean_session_name, inferred_pane_id)``. When ``session`` is a
    raw tmux pane ID like ``%58``, it is returned as ``inferred_pane_id`` so
    callers can preserve it in ``agents.pane_id`` while storing ``fallback``
    in ``agents.session_name``.
    """
    raw = (session or "").strip()
    if not raw:
        return fallback, None
    has_ws = any(ch.isspace() for ch in raw)
    has_ctrl = any(ord(ch) < 32 for ch in raw)
    if raw.startswith("%") and not has_ws and not has_ctrl and len(raw) > 1 and raw[1:].isdigit():
        return fallback, raw
    if (
        raw[0] in ("%", "@", "$")
        or ":" in raw
        or "." in raw
        or has_ws
        or has_ctrl
    ):
        return fallback, None
    return raw, None


def record_spawn(run_id: str,
                 session: str,
                 socket: str,
                 harness: str = "",
                 hat: str = "",
                 account: str = "",
                 provider: str = "",
                 conversation: str = "",
                 task_id: Optional[str] = None,
                 loop_mode: str = "full_auto",
                 host: str = "local",
                 worktree: str = "",
                 wt_slug: str = "",
                 git_plus_mode: str = "",
                 profile_id: str = "",
                 launch_spec: str = "",
                 origin_cli: str = "",
                 origin_id: str = "",
                 pane_id: str = "",
                 db_path: Optional[Path] = None) -> bool:
    """Insert or refresh the ledger row for a fresh spawn. Never raises."""
    path = ensure_ledger_schema(db_path)
    clean_session, inferred_pane = sanitize_session_name(session, run_id)
    effective_pane = (pane_id or inferred_pane or "").strip() or None
    try:
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            conn.execute(
                """INSERT INTO agents
                   (id, name, role, status, pane_id, session_name, socket_name,
                    loop_mode, host, harness, hat, account, provider,
                    conversation, task_id, worktree, wt_slug, git_plus_mode,
                    profile_id, launch_spec, origin_cli, origin_id,
                    exit_status, exit_summary, exit_at,
                    spawned_at, updated_at)
                   VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL,
                           CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                   ON CONFLICT(id) DO UPDATE SET
                     status='running',
                     pane_id=COALESCE(excluded.pane_id, agents.pane_id),
                     session_name=excluded.session_name,
                     socket_name=excluded.socket_name,
                     loop_mode=excluded.loop_mode, host=excluded.host,
                     harness=excluded.harness, hat=excluded.hat,
                     account=excluded.account, provider=excluded.provider,
                     conversation=COALESCE(NULLIF(excluded.conversation, ''), agents.conversation),
                     task_id=COALESCE(excluded.task_id, agents.task_id),
                     worktree=COALESCE(excluded.worktree, agents.worktree),
                     wt_slug=COALESCE(excluded.wt_slug, agents.wt_slug),
                     git_plus_mode=COALESCE(excluded.git_plus_mode, agents.git_plus_mode),
                     profile_id=COALESCE(excluded.profile_id, agents.profile_id),
                     launch_spec=COALESCE(excluded.launch_spec, agents.launch_spec),
                     origin_cli=COALESCE(excluded.origin_cli, agents.origin_cli),
                     origin_id=COALESCE(excluded.origin_id, agents.origin_id),
                     exit_status=NULL, exit_summary=NULL, exit_at=NULL,
                     updated_at=CURRENT_TIMESTAMP
                """,
                (run_id, clean_session or run_id, _role_for_hat(hat),
                 effective_pane, clean_session,
                 socket, loop_mode, host, harness or None, hat or None,
                 account or None, provider or None, conversation or None,
                 str(task_id) if task_id not in (None, "") else None,
                 worktree or None, wt_slug or None, git_plus_mode or None,
                 profile_id or None, launch_spec or None,
                 origin_cli or None, origin_id or None),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception:
        return False


def get_run(run_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Fetch a single ledger row by run_id. Never raises."""
    if not run_id:
        return None
    path = ensure_ledger_schema(db_path)
    try:
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM agents WHERE id=?", (run_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception:
        return None


def find_run_by_conversation(conversation: str,
                             db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Fetch the most recent ledger row matching `conversation`. Never raises."""
    if not conversation:
        return None
    path = ensure_ledger_schema(db_path)
    try:
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM agents WHERE conversation=? ORDER BY updated_at DESC LIMIT 1",
                (conversation,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception:
        return None


def update_run_conversation(run_id: str,
                            conversation: str,
                            db_path: Optional[Path] = None) -> bool:
    """Persist discovered conversation_id onto an existing ledger row. Never raises."""
    if not run_id or not conversation:
        return False
    path = ensure_ledger_schema(db_path)
    try:
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.execute(
                "UPDATE agents SET conversation=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (conversation, run_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        return False


def query_remote_run(host: str,
                     run_id: Optional[str] = None,
                     conversation_id: Optional[str] = None,
                     timeout: int = 6) -> Optional[Dict[str, Any]]:
    """Query a remote fleet node's run_ledger over SSH (on-demand D9 sync). Never raises."""
    if not host or host in ("local", "localhost", "self", "127.0.0.1"):
        return get_run(run_id) if run_id else find_run_by_conversation(conversation_id or "")
    if not run_id and not conversation_id:
        return None
    import json as _json
    import shlex as _shlex
    import subprocess as _sp
    py_snippet = (
        "import json, sys; sys.path.insert(0, '/home/super/pixos/cli/src'); "
        "from common.run_ledger import get_run, find_run_by_conversation; "
        f"r = get_run({_json.dumps(run_id)}) if {_json.dumps(bool(run_id))} "
        f"else find_run_by_conversation({_json.dumps(conversation_id or '')}); "
        "print(json.dumps(r) if r else 'null')"
    )
    cmd = [
        "ssh", "-o", f"ConnectTimeout={int(max(1, timeout))}",
        "-o", "BatchMode=yes", host,
        f"python3 -c {_shlex.quote(py_snippet)}",
    ]
    try:
        res = _sp.run(cmd, capture_output=True, text=True, timeout=timeout + 3)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        data = _json.loads(res.stdout.strip().splitlines()[-1])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def record_worktree_event(worktree: str = "",
                          wt_slug: str = "",
                          exit_status: Optional[str] = None,
                          exit_summary: Optional[str] = None,
                          db_path: Optional[Path] = None) -> int:
    """Update ledger rows associated with a worktree/slug on lifecycle events.

    Returns the number of updated rows. Never raises.
    """
    if not worktree and not wt_slug:
        return 0
    path = ensure_ledger_schema(db_path)
    try:
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        clauses = []
        params: List[Any] = []
        if worktree:
            clauses.append("worktree=?")
            params.append(str(worktree))
        if wt_slug:
            clauses.append("wt_slug=?")
            params.append(str(wt_slug))
        where = "(" + " OR ".join(clauses) + ")"
        sets = ["updated_at=CURRENT_TIMESTAMP"]
        set_params: List[Any] = []
        if exit_status:
            sets.append("exit_status=?")
            set_params.append(exit_status)
            sets.append("exit_at=COALESCE(exit_at, ?)")
            set_params.append(stamp)
        if exit_summary:
            sets.append("exit_summary=?")
            set_params.append(exit_summary[:240])
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.execute(
                f"UPDATE agents SET {', '.join(sets)} WHERE {where}",
                (*set_params, *params),
            )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()
    except Exception:
        return 0


def record_stop(run_id: str,
                exit_status: str = "stopped",
                summary: str = "",
                db_path: Optional[Path] = None) -> bool:
    """Mark a run dead with an exit outcome. Never raises."""
    return record_completion(run_id, exit_status=exit_status,
                             summary=summary, db_path=db_path)


def record_suspend(run_id: str,
                   worktree: str = "",
                   db_path: Optional[Path] = None) -> bool:
    """Mark a run recycled (SIGSTOP-frozen, resumable). Never raises."""
    path = ensure_ledger_schema(db_path)
    try:
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.execute(
                """UPDATE agents SET status='recycled', suspended_at=?,
                          worktree=?, updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (stamp, worktree or None, run_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        return False


def record_resume(run_id: str,
                  db_path: Optional[Path] = None) -> bool:
    """Mark a recycled run running again (clears suspend state)."""
    path = ensure_ledger_schema(db_path)
    try:
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.execute(
                """UPDATE agents SET status='running', suspended_at=NULL,
                          updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (run_id,),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        return False


def record_trash(run_id: str,
                 summary: str = "",
                 db_path: Optional[Path] = None) -> bool:
    """Mark a run trashed (retired to SSD, restorable via restore CLI)."""
    path = ensure_ledger_schema(db_path)
    try:
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.execute(
                """UPDATE agents SET status='trashed', trashed_at=?,
                          exit_status='trashed', exit_summary=?,
                          updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (stamp, summary or None, run_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        return False


def record_completion(run_id: str,
                      exit_status: str = "completed",
                      summary: str = "",
                      db_path: Optional[Path] = None) -> bool:
    """Mark a run dead with completion detail. Never raises."""
    path = ensure_ledger_schema(db_path)
    try:
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.execute(
                """UPDATE agents SET status='dead', exit_status=?,
                          exit_summary=?, exit_at=?,
                          updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (exit_status, summary or None, stamp, run_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        return False


def link_task(run_id: str,
              task_id: str,
              db_path: Optional[Path] = None) -> bool:
    """Attach a calendar task id to a run row. Never raises."""
    path = ensure_ledger_schema(db_path)
    try:
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            cur = conn.execute(
                """UPDATE agents SET task_id=?,
                          updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (str(task_id), run_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        return False


def get_run(run_id: str,
            db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Fetch one ledger row as a dict, or None. Never raises."""
    path = db_path or ledger_path()
    try:
        if not path.is_file():
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                               timeout=1.5)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM agents WHERE id=?", (run_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception:
        return None


def list_runs(status: Optional[str] = None,
              limit: int = 200,
              db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List ledger rows newest-first. Never raises."""
    path = db_path or ledger_path()
    try:
        if not path.is_file():
            return []
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                               timeout=1.5)
        try:
            conn.row_factory = sqlite3.Row
            if status:
                rows = conn.execute(
                    "SELECT * FROM agents WHERE status=? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (status, limit)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM agents ORDER BY updated_at DESC LIMIT ?",
                    (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception:
        return []


_GROUP_KEYS = frozenset({
    "socket_name", "harness", "hat", "account", "task_id",
    "status", "role", "loop_mode",
})

_LIVE_STATUSES = ("running", "waiting", "idle", "paused")

_UNASSIGNED = "unassigned"


def _groupable(key: str) -> bool:
    return isinstance(key, str) and key in _GROUP_KEYS


def group_runs(key: str,
               include_dead: bool = False,
               limit: int = 500,
               db_path: Optional[Path] = None) -> Dict[str, Dict[str, int]]:
    """Count ledger rows grouped by one column.

    Returns {group_value: {"count": n, "live": m}} newest-groups-first
    by insertion order. NULL/empty values fold into "unassigned".
    Dead rows are excluded unless include_dead is set. Rejects
    unknown keys (returns {}) so callers can pass fzf/trix input
    straight through. Never raises.
    """
    if not _groupable(key):
        return {}
    path = db_path or ledger_path()
    groups: Dict[str, Dict[str, int]] = {}
    try:
        if not path.is_file():
            return {}
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                               timeout=1.5)
        try:
            conn.row_factory = sqlite3.Row
            if include_dead:
                rows = conn.execute(
                    f"SELECT {key} AS g, status FROM agents "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (limit,)).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {key} AS g, status FROM agents "
                    "WHERE status != 'dead' "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (limit,)).fetchall()
            for row in rows:
                val = row["g"] or _UNASSIGNED
                val = str(val)
                slot = groups.setdefault(val, {"count": 0, "live": 0})
                slot["count"] += 1
                if row["status"] in _LIVE_STATUSES:
                    slot["live"] += 1
            return groups
        finally:
            conn.close()
    except Exception:
        return {}


def run_group_detail(key: str,
                     value: str,
                     include_dead: bool = False,
                     limit: int = 200,
                     db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List ledger rows in one group, newest-first. Never raises.

    "unassigned" matches NULL/empty values. Unknown keys return [].
    """
    if not _groupable(key):
        return []
    path = db_path or ledger_path()
    try:
        if not path.is_file():
            return []
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                               timeout=1.5)
        try:
            conn.row_factory = sqlite3.Row
            where = "WHERE status != 'dead' " if not include_dead else "WHERE 1=1 "
            if str(value) == _UNASSIGNED:
                where += f"AND ({key} IS NULL OR {key} = '') "
                params: tuple = (limit,)
            else:
                where += f"AND {key} = ? "
                params = (str(value), limit)
            rows = conn.execute(
                f"SELECT * FROM agents {where}"
                "ORDER BY updated_at DESC LIMIT ?",
                params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception:
        return []


def _session_live_fallback(session: str) -> bool:
    """Last-resort liveness check via direct tmux probe.

    Used when the caller-supplied live set may be incomplete (e.g. a
    socket that failed to list). Only returns True on positive proof
    the session exists; False means unknown, and the caller decides.
    """
    if not session:
        return False
    try:
        import subprocess
        sock_dir = Path.home() / ".config" / "tmux" / "sockets"
        candidates = []
        if sock_dir.is_dir():
            try:
                candidates = [q for q in sock_dir.iterdir()
                              if q.is_socket() or q.is_file()]
            except OSError:
                candidates = []
        for sock_path in candidates:
            try:
                proc = subprocess.run(
                    ["tmux", "-S", str(sock_path), "has-session",
                     "-t", f"={session}"],
                    capture_output=True, timeout=3)
                if proc.returncode == 0:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def reap_dead(live_ids: set,
              db_path: Optional[Path] = None) -> int:
    """Mark ledger rows dead when their run id is no longer live.

    Only touches rows currently in a live-looking status. Returns the
    number of rows reaped. Never raises.
    """
    path = ensure_ledger_schema(db_path)
    reaped = 0
    try:
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        try:
            rows = conn.execute(
                "SELECT id FROM agents "
                "WHERE status IN ('running','waiting','idle','paused')"
            ).fetchall()
            for (rid,) in rows:
                if rid in live_ids:
                    continue
                sess = rid.split("/", 1)[1] if "/" in rid else rid
                if sess in live_ids or _session_live_fallback(sess):
                    continue
                conn.execute(
                    """UPDATE agents SET status='dead',
                              exit_status=COALESCE(exit_status,'reaped'),
                              exit_at=COALESCE(exit_at,?),
                              updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (stamp, rid),
                )
                reaped += 1
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    return reaped


def _tmux_session_alive(session: str, socket_name: str = "") -> bool:
    """Return True if a local tmux session exists on `socket_name` or default socket."""
    if not session:
        return False
    import subprocess as _sp
    cmds = []
    if socket_name and not str(socket_name).startswith("remote:"):
        cmds.append(["tmux", "-L", str(socket_name), "has-session", "-t", f"={session}"])
    cmds.append(["tmux", "has-session", "-t", f"={session}"])
    for cmd in cmds:
        try:
            proc = _sp.run(cmd, capture_output=True, timeout=3)
            if proc.returncode == 0:
                return True
        except Exception:
            continue
    return _session_live_fallback(session)


def reconcile_orphaned_runs(db_path: Optional[Path] = None,
                            local_host: Optional[str] = None) -> Dict[str, Any]:
    """Reconcile local `running` ledger rows whose tmux session has died.

    Sets `status='dead'` and `exit_status='orphaned'` (preserving the legacy
    CHECK constraint). Remote rows (`host` != local) are left untouched.
    """
    import socket as _sock
    from datetime import datetime, timezone

    path = ensure_ledger_schema(db_path)
    self_name = (local_host or _sock.gethostname().split(".")[0] or "local").lower()
    local_aliases = {"", "local", "localhost", "127.0.0.1", self_name}
    checked = 0
    reconciled_ids: List[str] = []
    try:
        stamp = datetime.now(timezone.utc).isoformat()
        conn = _connect_ledger(path, readonly=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, session_name, socket_name, host FROM agents "
                "WHERE status IN ('running','waiting','idle','paused')"
            ).fetchall()
            for r in rows:
                host_val = str(r["host"] or "").strip().lower()
                if host_val not in local_aliases:
                    continue
                sock_val = str(r["socket_name"] or "").strip()
                if sock_val.startswith("remote:"):
                    continue
                sess = str(r["session_name"] or "").strip()
                if not sess:
                    continue
                checked += 1
                if _tmux_session_alive(sess, sock_val):
                    continue
                conn.execute(
                    """UPDATE agents SET status='dead',
                              exit_status=COALESCE(exit_status,'orphaned'),
                              exit_at=COALESCE(exit_at,?),
                              updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (stamp, r["id"]),
                )
                reconciled_ids.append(str(r["id"]))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    return {
        "checked": checked,
        "reconciled": len(reconciled_ids),
        "run_ids": reconciled_ids,
    }


def _upsert_synced_row(conn: sqlite3.Connection, row: Dict[str, Any], remote_host: str) -> bool:
    """Insert or merge a remote ledger row into local `agents` table. Returns True if changed."""
    rid = row.get("id")
    if not rid:
        return False
    cols_info = conn.execute("PRAGMA table_info(agents)").fetchall()
    valid_cols = {c[1] for c in cols_info}

    norm = dict(row)
    if str(norm.get("host") or "").strip().lower() in ("", "local", "localhost", "127.0.0.1"):
        norm["host"] = remote_host

    existing = conn.execute(
        "SELECT id, status, updated_at, conversation, exit_status, launch_spec "
        "FROM agents WHERE id=?",
        (rid,),
    ).fetchone()
    if existing is None:
        filtered = {k: v for k, v in norm.items() if k in valid_cols}
        if "id" not in filtered:
            return False
        if "name" in valid_cols and not filtered.get("name"):
            filtered["name"] = str(filtered.get("session_name") or rid)
        keys = list(filtered.keys())
        placeholders = ",".join("?" for _ in keys)
        conn.execute(
            f"INSERT OR IGNORE INTO agents ({','.join(keys)}) VALUES ({placeholders})",
            [filtered[k] for k in keys],
        )
        return True

    local_updated = str(existing[2] or "")
    remote_updated = str(norm.get("updated_at") or "")
    needs_fill = (
        (norm.get("conversation") and not existing[3])
        or (norm.get("exit_status") and not existing[4])
        or (norm.get("launch_spec") and not existing[5])
    )
    if remote_updated <= local_updated and not needs_fill:
        return False

    mutable = (
        "status", "conversation", "exit_status", "exit_summary", "exit_at",
        "launch_spec", "updated_at", "host", "profile_id", "origin_cli", "origin_id",
    )
    sets = []
    vals: List[Any] = []
    for col in mutable:
        if col in valid_cols and norm.get(col) is not None:
            sets.append(f"{col}=?")
            vals.append(norm[col])
    if not sets:
        return False
    vals.append(rid)
    conn.execute(f"UPDATE agents SET {','.join(sets)} WHERE id=?", vals)
    return True


def sync_remote_ledgers(nodes: Optional[List[str]] = None,
                        db_path: Optional[Path] = None,
                        timeout: int = 8,
                        since: Optional[str] = None) -> Dict[str, Any]:
    """Incrementally pull & merge run_ledger rows from online fleet nodes over SSH."""
    import json as _json
    import shlex as _shlex
    import socket as _sock
    import subprocess as _sp

    path = ensure_ledger_schema(db_path)
    self_name = (_sock.gethostname().split(".")[0] or "local").lower()
    if nodes is None:
        try:
            from remote.remote import fleet_nodes
            nodes = fleet_nodes(include_offline=False) or []
        except Exception:
            nodes = []

    target_nodes: List[str] = []
    for n in (nodes or []):
        if isinstance(n, dict):
            if n.get("is_self"):
                continue
            cand = str(n.get("hostname") or n.get("ssh_target") or "").strip()
        else:
            cand = str(n).strip()
        if cand and cand.lower() not in ("local", "localhost", "127.0.0.1", self_name):
            target_nodes.append(cand)

    synced = 0
    errors: Dict[str, str] = {}
    queried: List[str] = []

    conn = sqlite3.connect(str(path), timeout=3.0)
    try:
        for host in target_nodes:
            queried.append(host)
            watermark = since
            if not watermark:
                row_wm = conn.execute(
                    "SELECT MAX(COALESCE(updated_at, '')) FROM agents WHERE host=?",
                    (host,),
                ).fetchone()
                watermark = str(row_wm[0] or "") if row_wm else ""

            py_snippet = (
                "import json, sqlite3, sys; "
                "sys.path.insert(0, '/home/super/pixos/cli/src'); "
                "from common.run_ledger import ensure_ledger_schema; "
                "p = ensure_ledger_schema(); "
                "c = sqlite3.connect(str(p), timeout=2.0); "
                "c.row_factory = sqlite3.Row; "
                f"wm = {_json.dumps(watermark)}; "
                "q = 'SELECT * FROM agents WHERE (socket_name IS NULL OR socket_name NOT LIKE \"remote:%\")'; "
                "args = []; "
                "q += ' AND COALESCE(updated_at, \"\") >= ?' if wm else ''; "
                "args.append(wm) if wm else None; "
                "q += ' ORDER BY COALESCE(updated_at, \"\") DESC LIMIT 200'; "
                "rows = [dict(r) for r in c.execute(q, args).fetchall()]; "
                "print(json.dumps(rows))"
            )
            cmd = [
                "ssh", "-o", f"ConnectTimeout={int(max(1, timeout))}",
                "-o", "BatchMode=yes", host,
                f"python3 -c {_shlex.quote(py_snippet)}",
            ]
            try:
                res = _sp.run(cmd, capture_output=True, text=True, timeout=timeout + 4)
                if res.returncode != 0:
                    errors[host] = (res.stderr or f"ssh exit {res.returncode}").strip()[:160]
                    continue
                out_lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
                if not out_lines:
                    continue
                rows = _json.loads(out_lines[-1])
                if not isinstance(rows, list):
                    continue
                for r in rows:
                    if isinstance(r, dict) and _upsert_synced_row(conn, r, host):
                        synced += 1
            except Exception as exc:
                errors[host] = str(exc)[:160]
        conn.commit()
    finally:
        conn.close()

    return {
        "nodes": queried,
        "synced": synced,
        "errors": errors,
    }


def resolve_run(identifier: str,
                db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Resolve a run by exact id, unique id prefix, or session/name."""
    ident = (identifier or "").strip()
    if not ident:
        return None
    exact = get_run(ident, db_path=db_path)
    if exact:
        return exact
    path = db_path or ledger_path()
    try:
        if not path.is_file():
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.5)
        try:
            conn.row_factory = sqlite3.Row
            pref = conn.execute(
                "SELECT * FROM agents WHERE id LIKE ? ORDER BY updated_at DESC LIMIT 2",
                (f"{ident}%",),
            ).fetchall()
            if len(pref) == 1:
                return dict(pref[0])
            by_sess = conn.execute(
                "SELECT * FROM agents WHERE session_name=? OR name=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (ident, ident),
            ).fetchone()
            return dict(by_sess) if by_sess else None
        finally:
            conn.close()
    except Exception:
        return None


def build_attach_command(row: Dict[str, Any],
                         local_host: Optional[str] = None) -> List[str]:
    """Build the local or SSH tmux attach argv for a run_ledger row."""
    import shlex as _shlex
    import socket as _sock
    import subprocess as _sp

    session = str(row.get("session_name") or row.get("name") or "").strip()
    if not session:
        raise ValueError("Run has no tmux session_name")

    socket_name = str(row.get("socket_name") or "").strip()
    host = str(row.get("host") or "").strip()
    if socket_name.startswith("remote:") and not host:
        host = socket_name.split(":", 1)[1].strip()
        socket_name = ""

    self_name = (local_host or _sock.gethostname().split(".")[0] or "local").lower()
    local_aliases = {"", "local", "localhost", "127.0.0.1", self_name}

    if host and host.lower() not in local_aliases:
        q_sess = _shlex.quote(session)
        if socket_name and not socket_name.startswith("remote:"):
            q_sock = _shlex.quote(socket_name)
            remote_cmd = (
                f"tmux -S ~/.config/tmux/sockets/{q_sock} attach-session -t {q_sess} 2>/dev/null "
                f"|| tmux -L {q_sock} attach-session -t {q_sess} 2>/dev/null "
                f"|| tmux attach-session -t {q_sess}"
            )
        else:
            remote_cmd = f"tmux attach-session -t {q_sess}"
        return ["ssh", "-t", host, remote_cmd]

    if socket_name and not socket_name.startswith("remote:"):
        sock_file = Path.home() / ".config" / "tmux" / "sockets" / socket_name
        if sock_file.exists():
            return ["tmux", "-S", str(sock_file), "attach-session", "-t", session]
        try:
            proc = _sp.run(
                ["tmux", "-L", socket_name, "has-session", "-t", f"={session}"],
                capture_output=True,
                timeout=2,
            )
            if proc.returncode == 0:
                return ["tmux", "-L", socket_name, "attach-session", "-t", session]
        except Exception:
            pass
    return ["tmux", "attach-session", "-t", session]
