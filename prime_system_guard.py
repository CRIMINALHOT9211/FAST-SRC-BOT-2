#!/usr/bin/env python3
"""
PRIME SRC — System Guard & Centralized Audit/Monitoring Module.

Zero external dependencies (Python standard library only).
Provides:
- 12 separate rotating log files with secret redaction
- Lightweight WAL-mode SQLite monitoring & recovery checkpoint store
- Smart transfer routing priority decision engine
- Real output verification for Caption, Thumbnail, and PDF Cover Page
- Clone project monitor & Auto Sync status tracking
- Admin Panel SYSTEM GUARD view builders (12 sections + downloadable logs)
"""

import collections
import logging
import logging.handlers
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

LOG_NAMES = (
    "system.log",
    "forward.log",
    "download.log",
    "upload.log",
    "clone.log",
    "caption.log",
    "thumbnail.log",
    "pdf_cover.log",
    "skip.log",
    "errors.log",
    "users.log",
    "rate_limit.log",
)

# Maps logical categories to their dedicated log file
CATEGORY_TO_LOG = {
    "system": "system.log",
    "forward": "forward.log",
    "direct_forward": "forward.log",
    "reference_copy": "forward.log",
    "download": "download.log",
    "upload": "upload.log",
    "clone": "clone.log",
    "auto_sync": "clone.log",
    "caption": "caption.log",
    "thumbnail": "thumbnail.log",
    "watermark": "thumbnail.log",
    "pdf_cover": "pdf_cover.log",
    "skip": "skip.log",
    "error": "errors.log",
    "errors": "errors.log",
    "user": "users.log",
    "users": "users.log",
    "bot_lock": "users.log",
    "rate_limit": "rate_limit.log",
    "recovery": "system.log",
}

_SECRET_PATTERNS = [
    # Telegram bot tokens: 123456789:ABCdef...
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b"),
    # Generic key=value / key: value secrets
    re.compile(
        r"(?i)\b(bot_token|api_hash|session_string|string_session|session|password|passwd|otp|authorization|bearer|secret|token)\b"
        r"(\s*[:=]\s*)([\"']?)([^\s\"',;|]{4,})(\3)"
    ),
]


def redact_secrets(text: str) -> str:
    """Remove bot tokens, API hashes, OTPs, session strings, and passwords from log lines."""
    if not text:
        return ""
    s = str(text)
    s = _SECRET_PATTERNS[0].sub("[REDACTED_TOKEN]", s)
    s = _SECRET_PATTERNS[1].sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", s)
    return s


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _safe_field(value: Any, max_len: int = 240) -> str:
    if value is None:
        return "-"
    s = str(value).replace("\r", " ").replace("\n", " ").replace("|", "/").strip()
    if not s:
        return "-"
    s = redact_secrets(s)
    if len(s) > max_len:
        s = s[: max_len - 3] + "..."
    return s


def _esc(value: Any) -> str:
    """Minimal HTML escaper for Telegram parse_mode=HTML."""
    return (
        str(value if value is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def decide_transfer_route(
    *,
    is_public_source: bool,
    forward_on: bool,
    is_pdf: bool = False,
    is_video: bool = False,
    needs_rename: bool = False,
    needs_caption_edit: bool = False,
    needs_pdf_cover: bool = False,
    needs_pdf_thumb: bool = False,
    needs_video_thumb: bool = False,
    needs_watermark: bool = False,
    bot_can_copy: bool = False,
    user_can_copy: bool = False,
) -> Dict[str, Any]:
    """Centralized routing priority engine.

    Editing requirements strictly take priority over Forward Mode:
    - PDF cover insertion      -> DOWNLOAD_UPLOAD
    - Watermark                -> DOWNLOAD_UPLOAD
    - Rename / Filename rules  -> DOWNLOAD_UPLOAD
    - Custom PDF/Video thumb   -> DOWNLOAD_UPLOAD
    - Forward OFF              -> DOWNLOAD_UPLOAD
    - Caption edit + Fwd ON    -> REFERENCE_COPY if supported, else DOWNLOAD_UPLOAD
    - No editing + Fwd ON      -> DIRECT_FORWARD if permitted, else DOWNLOAD_UPLOAD
    """
    reasons: List[str] = []
    if is_pdf and needs_pdf_cover:
        reasons.append("pdf_cover")
    if is_pdf and needs_pdf_thumb:
        reasons.append("pdf_thumb")
    if is_video and needs_video_thumb:
        reasons.append("video_thumb")
    if is_video and needs_watermark:
        reasons.append("watermark")
    if needs_rename:
        reasons.append("rename")

    if reasons:
        return {
            "route": "DOWNLOAD_UPLOAD",
            "force_dl_ul": True,
            "reason": ",".join(reasons),
        }

    if not forward_on and not is_public_source:
        return {
            "route": "DOWNLOAD_UPLOAD",
            "force_dl_ul": True,
            "reason": "forward_off",
        }

    if not forward_on and is_public_source:
        # User explicitly turned Forward OFF; honor Download/Upload unless no user/bot dl needed
        return {
            "route": "DOWNLOAD_UPLOAD",
            "force_dl_ul": True,
            "reason": "forward_off_public",
        }

    # Forward ON (or public source with Forward ON)
    if needs_caption_edit:
        if bot_can_copy or user_can_copy:
            return {
                "route": "REFERENCE_COPY",
                "force_dl_ul": False,
                "reason": "caption_edit_reference_copy",
            }
        return {
            "route": "DOWNLOAD_UPLOAD",
            "force_dl_ul": True,
            "reason": "caption_edit_fallback_dl_ul",
        }

    if bot_can_copy or user_can_copy:
        return {
            "route": "DIRECT_FORWARD",
            "force_dl_ul": False,
            "reason": "no_edit_forward_on",
        }

    return {
        "route": "DOWNLOAD_UPLOAD",
        "force_dl_ul": True,
        "reason": "no_copy_permission_fallback",
    }


def verify_caption_output(
    original_text: str,
    final_text: str,
    *,
    caption_limit: int = 1024,
    removed_words: Optional[List[str]] = None,
    replaced_pairs: Optional[List[Tuple[str, str]]] = None,
    prefix: str = "",
    suffix: str = "",
    has_entities: bool = False,
) -> Dict[str, Any]:
    """Verify actual caption output after editing rules are applied."""
    orig = original_text or ""
    out = final_text or ""
    issues: List[str] = []
    checks: Dict[str, bool] = {}

    checks["within_limit"] = len(out) <= caption_limit
    if not checks["within_limit"]:
        issues.append(f"caption_exceeds_limit:{len(out)}>{caption_limit}")

    if removed_words:
        leftover = [w for w in removed_words if w and w.lower() in out.lower()]
        checks["remove_words"] = len(leftover) == 0
        if leftover:
            issues.append(f"remove_word_leftover:{len(leftover)}")

    if replaced_pairs:
        unreplaced = [a for a, b in replaced_pairs if a and a != b and a.lower() in orig.lower() and a.lower() in out.lower()]
        checks["replace_words"] = len(unreplaced) == 0
        if unreplaced:
            issues.append(f"replace_word_unchanged:{len(unreplaced)}")

    if prefix:
        checks["prefix"] = out.startswith(prefix) or (prefix.strip() in out[: max(len(prefix) + 8, 24)])
        if not checks["prefix"]:
            issues.append("prefix_missing")

    if suffix:
        checks["suffix"] = out.endswith(suffix) or (suffix.strip() in out[-max(len(suffix) + 8, 24):])
        if not checks["suffix"]:
            issues.append("suffix_missing")

    checks["has_entities"] = bool(has_entities)
    status = "OK" if not issues else "PARTIAL"
    return {
        "ok": len(issues) == 0,
        "status": status,
        "orig_len": len(orig),
        "out_len": len(out),
        "checks": checks,
        "issues": issues,
    }


def verify_thumbnail_output(thumb_path: Optional[str], max_dim: int = 320) -> Dict[str, Any]:
    """Verify actual normalized thumbnail image on disk."""
    if not thumb_path or not os.path.isfile(thumb_path):
        return {"ok": False, "status": "FAILED", "size_bytes": 0, "width": 0, "height": 0, "error": "file_missing"}
    size_bytes = os.path.getsize(thumb_path)
    if size_bytes <= 0:
        return {"ok": False, "status": "FAILED", "size_bytes": 0, "width": 0, "height": 0, "error": "empty_file"}
    width = height = 0
    try:
        from PIL import Image
        with Image.open(thumb_path) as im:
            width, height = im.size
        if max(width, height) > max_dim:
            return {
                "ok": False,
                "status": "PARTIAL",
                "size_bytes": size_bytes,
                "width": width,
                "height": height,
                "error": f"dim_exceeds_{max_dim}",
            }
    except Exception as exc:
        return {
            "ok": False,
            "status": "FAILED",
            "size_bytes": size_bytes,
            "width": width,
            "height": height,
            "error": f"pil_verify_error:{type(exc).__name__}",
        }
    return {"ok": True, "status": "OK", "size_bytes": size_bytes, "width": width, "height": height, "error": ""}


def verify_pdf_cover_output(
    *,
    orig_pdf_path: str,
    new_pdf_path: Optional[str],
    ok_flag: bool,
    orig_pages: int = 0,
    final_pages: int = 0,
    error: str = "",
) -> Dict[str, Any]:
    """Verify actual PDF cover page insertion result (page 1 added + original pages preserved)."""
    if not ok_flag or not new_pdf_path or new_pdf_path == orig_pdf_path:
        return {
            "ok": False,
            "status": "FAILED",
            "orig_pages": int(orig_pages or 0),
            "final_pages": int(final_pages or 0),
            "error": error or "cover_not_inserted",
        }
    if not os.path.isfile(new_pdf_path) or os.path.getsize(new_pdf_path) <= 0:
        return {
            "ok": False,
            "status": "FAILED",
            "orig_pages": int(orig_pages or 0),
            "final_pages": int(final_pages or 0),
            "error": "output_pdf_missing_or_empty",
        }
    expected = int(orig_pages or 0) + 1
    if orig_pages > 0 and final_pages != expected:
        return {
            "ok": False,
            "status": "PARTIAL",
            "orig_pages": int(orig_pages),
            "final_pages": int(final_pages),
            "error": f"page_count_mismatch:{final_pages}!={expected}",
        }
    return {
        "ok": True,
        "status": "OK",
        "orig_pages": int(orig_pages),
        "final_pages": int(final_pages),
        "error": "",
    }


class PrimeSystemGuard:
    """Centralized monitoring, auditing, verification, and rotating log manager."""

    def __init__(
        self,
        log_dir: Optional[str] = None,
        db_path: Optional[str] = None,
        max_bytes: int = 5 * 1024 * 1024,
        backup_count: int = 3,
    ):
        self.started_at = time.time()
        self.log_dir = os.path.abspath(log_dir or os.getenv("GUARD_LOG_DIR", "./system_guard_logs"))
        self.db_path = os.path.abspath(db_path or os.getenv("GUARD_DB_PATH", "./system_guard.db"))
        self.max_bytes = max(256 * 1024, int(max_bytes))
        self.backup_count = max(1, int(backup_count))

        os.makedirs(self.log_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)

        self._lock = threading.RLock()
        self._loggers: Dict[str, logging.Logger] = {}
        self._init_loggers()

        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

        # Fast in-memory counters & bounded ring buffers for Admin Panel views
        self.counters: Dict[str, int] = collections.Counter()
        self._recent_transfers = collections.deque(maxlen=30)
        self._recent_captions = collections.deque(maxlen=25)
        self._recent_thumbs = collections.deque(maxlen=25)
        self._recent_pdf_covers = collections.deque(maxlen=25)
        self._recent_skips = collections.deque(maxlen=30)
        self._recent_errors = collections.deque(maxlen=30)
        self._recent_speeds = collections.deque(maxlen=30)
        self._user_stats: Dict[int, Dict[str, Any]] = {}

        self.log_event("system", status="GUARD_INITIALIZED", details=f"log_dir={self.log_dir}")

    # ------------------------------------------------------------------
    #  Logging & Secret Redaction
    # ------------------------------------------------------------------
    def _init_loggers(self):
        for fname in LOG_NAMES:
            fpath = os.path.join(self.log_dir, fname)
            lg_name = f"prime_guard.{fname}"
            lg = logging.getLogger(lg_name)
            lg.setLevel(logging.INFO)
            lg.propagate = False
            if not lg.handlers:
                handler = logging.handlers.RotatingFileHandler(
                    fpath,
                    maxBytes=self.max_bytes,
                    backupCount=self.backup_count,
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("%(message)s"))
                lg.addHandler(handler)
            self._loggers[fname] = lg

    def get_log_path(self, log_name: str) -> Optional[str]:
        """Return safe absolute path for an allowlisted log file, else None."""
        clean = os.path.basename(str(log_name or "").strip())
        if clean not in LOG_NAMES:
            return None
        path = os.path.join(self.log_dir, clean)
        if not os.path.isfile(path):
            try:
                open(path, "a", encoding="utf-8").close()
            except Exception:
                return None
        return path

    def list_log_files(self) -> List[Dict[str, Any]]:
        out = []
        for fname in LOG_NAMES:
            path = os.path.join(self.log_dir, fname)
            size = os.path.getsize(path) if os.path.isfile(path) else 0
            out.append({"name": fname, "path": path, "size_bytes": size})
        return out

    def log_event(
        self,
        category: str,
        *,
        user_id: Any = "-",
        project_id: Any = "-",
        source: Any = "-",
        destination: Any = "-",
        file_name: Any = "-",
        method: Any = "-",
        status: str = "INFO",
        duration_s: Optional[float] = None,
        error: Any = "-",
        details: Any = "",
    ) -> str:
        """Write a structured, secret-redacted line to the appropriate rotating log file."""
        cat = str(category or "system").lower()
        log_file = CATEGORY_TO_LOG.get(cat, "system.log")
        dur_str = f"{float(duration_s):.2f}s" if duration_s is not None else "-"
        err_part = error if error not in (None, "", "-") else (details or "-")
        line = " | ".join([
            _utc_now_str(),
            f"uid={_safe_field(user_id, 32)}",
            f"pid={_safe_field(project_id, 32)}",
            f"src={_safe_field(source, 80)}",
            f"dst={_safe_field(destination, 80)}",
            f"file={_safe_field(file_name, 100)}",
            f"method={_safe_field(method, 48)}",
            f"status={_safe_field(status, 40)}",
            f"dur={dur_str}",
            f"err={_safe_field(err_part, 240)}",
        ])
        with self._lock:
            lg = self._loggers.get(log_file) or self._loggers["system.log"]
            lg.info(line)
            if str(status).upper() in ("FAILED", "ERROR", "PARTIAL") and log_file != "errors.log":
                self._loggers["errors.log"].info(line)
        return line

    # ------------------------------------------------------------------
    #  SQLite WAL Storage (single guarded connection)
    # ------------------------------------------------------------------
    def _init_db(self):
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=10000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS guard_clones (
                    project_id INTEGER PRIMARY KEY,
                    owner_id INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT '',
                    destination TEXT NOT NULL DEFAULT '',
                    total_messages INTEGER NOT NULL DEFAULT 0,
                    processed_messages INTEGER NOT NULL DEFAULT 0,
                    successful_messages INTEGER NOT NULL DEFAULT 0,
                    failed_messages INTEGER NOT NULL DEFAULT 0,
                    skipped_messages INTEGER NOT NULL DEFAULT 0,
                    duplicates INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'idle',
                    last_activity TEXT NOT NULL DEFAULT '',
                    auto_sync_status TEXT NOT NULL DEFAULT 'enabled',
                    last_sync_at TEXT NOT NULL DEFAULT '',
                    next_sync_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS guard_recovery (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL DEFAULT 0,
                    project_id INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT '',
                    destination TEXT NOT NULL DEFAULT '',
                    msg_id INTEGER NOT NULL DEFAULT 0,
                    file_name TEXT NOT NULL DEFAULT '',
                    stage TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING_RETRY',
                    retries INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    last_error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_guard_rec_status ON guard_recovery(status, updated_at DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_guard_rec_dedup
                    ON guard_recovery(project_id, msg_id) WHERE project_id > 0 AND msg_id > 0;

                CREATE TABLE IF NOT EXISTS guard_lock_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL DEFAULT 0,
                    action TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            for lg in self._loggers.values():
                for h in list(lg.handlers):
                    try:
                        h.flush()
                        h.close()
                    except Exception:
                        pass
                    lg.removeHandler(h)
            try:
                self._conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    #  Recording Hooks (called from Bot.py / prime_pdf_tools.py)
    # ------------------------------------------------------------------
    def _touch_user(self, uid: Any, status: str = "", method: str = ""):
        try:
            u = int(uid)
        except Exception:
            return
        if u <= 0:
            return
        st = self._user_stats.setdefault(u, {"ops": 0, "ok": 0, "fail": 0, "skip": 0, "last_seen": "", "last_method": ""})
        st["ops"] += 1
        st["last_seen"] = _utc_now_str()
        if method:
            st["last_method"] = str(method)
        su = str(status).upper()
        if su in ("OK", "SAVED", "SUCCESS", "COMPLETED"):
            st["ok"] += 1
        elif su in ("FAILED", "ERROR", "PARTIAL"):
            st["fail"] += 1
        elif "SKIP" in su:
            st["skip"] += 1

    def record_transfer(
        self,
        *,
        category: str,
        user_id: Any = "-",
        project_id: Any = "-",
        source: Any = "-",
        destination: Any = "-",
        file_name: Any = "-",
        method: str = "-",
        status: str = "OK",
        duration_s: Optional[float] = None,
        size_bytes: int = 0,
        error: str = "-",
    ):
        self.log_event(
            category,
            user_id=user_id,
            project_id=project_id,
            source=source,
            destination=destination,
            file_name=file_name,
            method=method,
            status=status,
            duration_s=duration_s,
            error=error,
        )
        with self._lock:
            self.counters[f"cat:{category}"] += 1
            self.counters[f"method:{method}"] += 1
            self.counters[f"status:{status.upper()}"] += 1
            self._touch_user(user_id, status=status, method=method)
            entry = {
                "ts": _utc_now_str(),
                "uid": user_id,
                "pid": project_id,
                "file": _safe_field(file_name, 48),
                "method": method,
                "status": status.upper(),
                "dur": round(float(duration_s), 2) if duration_s is not None else 0.0,
                "size": int(size_bytes or 0),
                "err": _safe_field(error, 80),
            }
            self._recent_transfers.appendleft(entry)
            if duration_s and duration_s > 0 and size_bytes > 0:
                mbps = (float(size_bytes) / (1024 * 1024)) / float(duration_s)
                self._recent_speeds.appendleft({
                    "ts": entry["ts"],
                    "method": method,
                    "mb_s": round(mbps, 2),
                    "size_mb": round(size_bytes / (1024 * 1024), 2),
                    "dur": round(float(duration_s), 2),
                })
            if status.upper() in ("FAILED", "ERROR", "PARTIAL"):
                self._recent_errors.appendleft(entry)
            if "SKIP" in status.upper():
                self._recent_skips.appendleft(entry)

    def record_caption_check(self, user_id: Any, file_name: Any, result: Dict[str, Any], method: str = "-"):
        st = result.get("status", "UNKNOWN")
        issues = ",".join(result.get("issues") or []) or "-"
        self.log_event(
            "caption",
            user_id=user_id,
            file_name=file_name,
            method=method,
            status=st,
            details=f"orig_len={result.get('orig_len',0)} out_len={result.get('out_len',0)} issues={issues}",
        )
        with self._lock:
            self.counters[f"caption:{st}"] += 1
            self._recent_captions.appendleft({
                "ts": _utc_now_str(),
                "uid": user_id,
                "file": _safe_field(file_name, 36),
                "status": st,
                "len": f"{result.get('orig_len',0)}->{result.get('out_len',0)}",
                "issues": issues,
            })

    def record_thumbnail_check(self, user_id: Any, kind: str, file_name: Any, result: Dict[str, Any]):
        st = result.get("status", "FAILED")
        err = result.get("error") or "-"
        self.log_event(
            "thumbnail",
            user_id=user_id,
            file_name=file_name,
            method=kind,
            status=st,
            error=err if err != "-" else "",
            details=f"{result.get('width',0)}x{result.get('height',0)} {result.get('size_bytes',0)}B",
        )
        with self._lock:
            self.counters[f"thumb:{st}"] += 1
            self._recent_thumbs.appendleft({
                "ts": _utc_now_str(),
                "uid": user_id,
                "kind": kind,
                "file": _safe_field(file_name, 36),
                "status": st,
                "dim": f"{result.get('width',0)}x{result.get('height',0)}",
                "err": err,
            })

    def record_pdf_cover_check(self, user_id: Any, file_name: Any, result: Dict[str, Any], duration_s: Optional[float] = None):
        st = result.get("status", "FAILED")
        err = result.get("error") or "-"
        pages = f"{result.get('orig_pages',0)}->{result.get('final_pages',0)}"
        self.log_event(
            "pdf_cover",
            user_id=user_id,
            file_name=file_name,
            method="PDF_COVER_PAGE_1",
            status=st,
            duration_s=duration_s,
            error=err if err != "-" else "",
            details=f"pages={pages}",
        )
        with self._lock:
            self.counters[f"pdfcov:{st}"] += 1
            self._recent_pdf_covers.appendleft({
                "ts": _utc_now_str(),
                "uid": user_id,
                "file": _safe_field(file_name, 36),
                "status": st,
                "pages": pages,
                "err": err,
            })
            if st in ("FAILED", "PARTIAL"):
                self._recent_errors.appendleft({
                    "ts": _utc_now_str(),
                    "uid": user_id,
                    "pid": "-",
                    "file": _safe_field(file_name, 48),
                    "method": "PDF_COVER_PAGE_1",
                    "status": st,
                    "dur": round(float(duration_s or 0), 2),
                    "size": 0,
                    "err": err,
                })

    def record_rate_limit(self, user_id: Any, module: str, status: str, details: str = ""):
        self.log_event(
            "rate_limit",
            user_id=user_id,
            method=module,
            status=status,
            details=details,
        )
        with self._lock:
            self.counters[f"rl:{status.upper()}"] += 1

    def record_bot_lock_attempt(self, user_id: Any, action: str = "command"):
        now_s = _utc_now_str()
        self.log_event("bot_lock", user_id=user_id, method=action, status="BLOCKED_BOT_LOCK")
        with self._lock:
            self.counters["bot_lock_blocked"] += 1
            self._conn.execute(
                "INSERT INTO guard_lock_events(user_id, action, created_at) VALUES (?, ?, ?)",
                (int(user_id or 0), _safe_field(action, 80), now_s),
            )
            self._conn.commit()

    def update_clone_project(
        self,
        project_id: int,
        *,
        owner_id: int = 0,
        source: str = "",
        destination: str = "",
        total_messages: int = 0,
        processed_messages: int = 0,
        successful_messages: int = 0,
        failed_messages: int = 0,
        skipped_messages: int = 0,
        duplicates: int = 0,
        status: str = "active",
        auto_sync_status: str = "enabled",
        last_sync_at: str = "",
        next_sync_at: str = "",
    ):
        now_s = _utc_now_str()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO guard_clones(
                    project_id, owner_id, source, destination,
                    total_messages, processed_messages, successful_messages,
                    failed_messages, skipped_messages, duplicates,
                    status, last_activity, auto_sync_status, last_sync_at, next_sync_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    owner_id=CASE WHEN excluded.owner_id>0 THEN excluded.owner_id ELSE guard_clones.owner_id END,
                    source=CASE WHEN excluded.source!='' THEN excluded.source ELSE guard_clones.source END,
                    destination=CASE WHEN excluded.destination!='' THEN excluded.destination ELSE guard_clones.destination END,
                    total_messages=MAX(guard_clones.total_messages, excluded.total_messages),
                    processed_messages=MAX(guard_clones.processed_messages, excluded.processed_messages),
                    successful_messages=MAX(guard_clones.successful_messages, excluded.successful_messages),
                    failed_messages=excluded.failed_messages,
                    skipped_messages=excluded.skipped_messages,
                    duplicates=MAX(guard_clones.duplicates, excluded.duplicates),
                    status=excluded.status,
                    last_activity=excluded.last_activity,
                    auto_sync_status=excluded.auto_sync_status,
                    last_sync_at=CASE WHEN excluded.last_sync_at!='' THEN excluded.last_sync_at ELSE guard_clones.last_sync_at END,
                    next_sync_at=CASE WHEN excluded.next_sync_at!='' THEN excluded.next_sync_at ELSE guard_clones.next_sync_at END
                """,
                (
                    int(project_id), int(owner_id), _safe_field(source, 80), _safe_field(destination, 80),
                    int(total_messages), int(processed_messages), int(successful_messages),
                    int(failed_messages), int(skipped_messages), int(duplicates),
                    _safe_field(status, 32), now_s, _safe_field(auto_sync_status, 32),
                    last_sync_at, next_sync_at,
                ),
            )
            self._conn.commit()
        self.log_event(
            "clone",
            user_id=owner_id,
            project_id=project_id,
            source=source,
            destination=destination,
            method="CLONE_SYNC",
            status=status.upper(),
            details=f"ok={successful_messages} fail={failed_messages} skip={skipped_messages} dup={duplicates}",
        )

    def record_recovery_item(
        self,
        *,
        user_id: int,
        project_id: int = 0,
        source: str = "",
        destination: str = "",
        msg_id: int = 0,
        file_name: str = "",
        stage: str = "",
        status: str = "PENDING_RETRY",
        error: str = "",
        max_retries: int = 3,
    ):
        now_s = _utc_now_str()
        with self._lock:
            if project_id > 0 and msg_id > 0:
                self._conn.execute(
                    """
                    INSERT INTO guard_recovery(
                        user_id, project_id, source, destination, msg_id,
                        file_name, stage, status, retries, max_retries, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    ON CONFLICT(project_id, msg_id) WHERE project_id > 0 AND msg_id > 0 DO UPDATE SET
                        stage=excluded.stage,
                        status=excluded.status,
                        retries=guard_recovery.retries + 1,
                        last_error=excluded.last_error,
                        updated_at=excluded.updated_at
                    """,
                    (
                        int(user_id), int(project_id), _safe_field(source, 80), _safe_field(destination, 80),
                        int(msg_id), _safe_field(file_name, 100), _safe_field(stage, 32),
                        _safe_field(status, 32), int(max_retries), _safe_field(error, 200), now_s,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO guard_recovery(
                        user_id, project_id, source, destination, msg_id,
                        file_name, stage, status, retries, max_retries, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        int(user_id), int(project_id), _safe_field(source, 80), _safe_field(destination, 80),
                        int(msg_id), _safe_field(file_name, 100), _safe_field(stage, 32),
                        _safe_field(status, 32), int(max_retries), _safe_field(error, 200), now_s,
                    ),
                )
            self._conn.commit()
        self.log_event(
            "recovery",
            user_id=user_id,
            project_id=project_id,
            source=source,
            destination=destination,
            file_name=file_name,
            method=stage,
            status=status,
            error=error,
        )

    def resolve_recovery_item(self, project_id: int, msg_id: int):
        if project_id <= 0 or msg_id <= 0:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE guard_recovery SET status='RESOLVED', updated_at=? WHERE project_id=? AND msg_id=?",
                (_utc_now_str(), int(project_id), int(msg_id)),
            )
            self._conn.commit()

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            uptime_s = int(max(0, time.time() - self.started_at))
            clones = [dict(r) for r in self._conn.execute("SELECT * FROM guard_clones ORDER BY last_activity DESC LIMIT 15").fetchall()]
            recovery = [dict(r) for r in self._conn.execute("SELECT * FROM guard_recovery WHERE status != 'RESOLVED' ORDER BY updated_at DESC LIMIT 15").fetchall()]
            lock_events = [dict(r) for r in self._conn.execute("SELECT * FROM guard_lock_events ORDER BY id DESC LIMIT 10").fetchall()]
            return {
                "uptime_s": uptime_s,
                "counters": dict(self.counters),
                "transfers": list(self._recent_transfers),
                "captions": list(self._recent_captions),
                "thumbs": list(self._recent_thumbs),
                "pdf_covers": list(self._recent_pdf_covers),
                "skips": list(self._recent_skips),
                "errors": list(self._recent_errors),
                "speeds": list(self._recent_speeds),
                "users": dict(self._user_stats),
                "clones": clones,
                "recovery": recovery,
                "lock_events": lock_events,
                "logs": self.list_log_files(),
            }

    # ------------------------------------------------------------------
    #  Admin Panel View Builder (returns HTML + compact button specs)
    # ------------------------------------------------------------------
    def build_admin_view(self, section: str = "menu", *, bot_locked: bool = False) -> Tuple[str, List[List[Tuple[str, str]]]]:
        sec = (section or "menu").lower()
        snap = self.get_snapshot()
        c = snap["counters"]

        if sec == "menu":
            up_m, up_s = divmod(snap["uptime_s"], 60)
            up_h, up_m = divmod(up_m, 60)
            text = (
                "🛡 <b>SYSTEM GUARD — CONTROL CENTER</b>\n"
                "<blockquote>"
                f"⏱ <b>Uptime:</b> <code>{up_h}h {up_m}m {up_s}s</code>  •  "
                f"🔒 <b>Lock:</b> <code>{'ON 🔴' if bot_locked else 'OFF 🟢'}</code>\n"
                f"📤 <b>Transfers:</b> <code>{c.get('status:OK',0)+c.get('status:SAVED',0)}</code> ok • "
                f"<code>{c.get('status:FAILED',0)+c.get('status:ERROR',0)}</code> fail • "
                f"<code>{c.get('status:SKIPPED',0)}</code> skip\n"
                f"📑 <b>PDF Covers:</b> <code>{c.get('pdfcov:OK',0)}</code> ok / <code>{c.get('pdfcov:FAILED',0)}</code> fail\n"
                f"🚫 <b>Lock Blocks:</b> <code>{c.get('bot_lock_blocked',0)}</code>  •  "
                f"🔁 <b>Pending Recovery:</b> <code>{len(snap['recovery'])}</code>"
                "</blockquote>"
            )
            rows = [
                [("🩺 Health", "sg:health"), ("📊 Transfers", "sg:transfers")],
                [("🧬 Clones", "sg:clones"), ("📝 Captions", "sg:caption")],
                [("🖼 Thumbs", "sg:thumb"), ("📑 PDF Cover", "sg:pdfcov")],
                [("⏭ Skips", "sg:skips"), ("⚡ Speed", "sg:speed")],
                [("👤 Users", "sg:users"), ("🚨 Errors", "sg:errors")],
                [("🔁 Recovery", "sg:recovery"), ("📁 Logs", "sg:logs")],
                [("🔙 Admin Panel", "admin_panel_root")],
            ]
            return text, rows

        back = [[("🔙 System Guard", "sg:menu"), ("⚙️ Admin", "admin_panel_root")]]

        if sec == "health":
            up_m, up_s = divmod(snap["uptime_s"], 60)
            up_h, up_m = divmod(up_m, 60)
            total_log_kb = sum(x["size_bytes"] for x in snap["logs"]) / 1024.0
            text = (
                "🩺 <b>SYSTEM HEALTH</b>\n<blockquote>"
                f"• Uptime: <code>{up_h}h {up_m}m {up_s}s</code>\n"
                f"• Bot Lock: <code>{'LOCKED 🔴' if bot_locked else 'UNLOCKED 🟢'}</code>\n"
                f"• Log Storage: <code>{total_log_kb:.1f} KB</code> across <code>{len(snap['logs'])}</code> files\n"
                f"• Pending Recovery Items: <code>{len(snap['recovery'])}</code>\n"
                f"• Active Guarded Clones: <code>{len(snap['clones'])}</code>\n"
                f"• Unauthorized Lock Hits: <code>{c.get('bot_lock_blocked', 0)}</code>"
                "</blockquote>"
            )
            return text, back

        if sec == "transfers":
            lines = ["📊 <b>TRANSFER MONITOR</b>", "<blockquote>"]
            if not snap["transfers"]:
                lines.append("<i>No transfers recorded yet in this session.</i>")
            for item in snap["transfers"][:10]:
                lines.append(
                    f"• <code>{_esc(item['method'])}</code> — <b>{_esc(item['status'])}</b> "
                    f"({item['dur']}s) <code>{_esc(item['file'])}</code>"
                )
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "clones":
            lines = ["🧬 <b>CLONE MONITOR</b>", "<blockquote>"]
            if not snap["clones"]:
                lines.append("<i>No clone sync events recorded yet.</i>")
            for cl in snap["clones"][:10]:
                lines.append(
                    f"• <b>#{cl['project_id']}</b> (u=<code>{cl['owner_id']}</code>) — <code>{_esc(cl['status'])}</code>\n"
                    f"  OK:<code>{cl['successful_messages']}</code> Fail:<code>{cl['failed_messages']}</code> "
                    f"Skip:<code>{cl['skipped_messages']}</code> Dup:<code>{cl['duplicates']}</code> | Sync:<code>{_esc(cl['auto_sync_status'])}</code>"
                )
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "caption":
            lines = [
                "📝 <b>CAPTION INSPECTOR</b>",
                f"<blockquote>OK: <code>{c.get('caption:OK',0)}</code> | PARTIAL: <code>{c.get('caption:PARTIAL',0)}</code>",
            ]
            for it in snap["captions"][:8]:
                lines.append(f"• <b>{_esc(it['status'])}</b> <code>{it['len']}</code> — {_esc(it['issues'])}")
            if not snap["captions"]:
                lines.append("<i>No caption checks recorded yet.</i>")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "thumb":
            lines = [
                "🖼 <b>THUMBNAIL INSPECTOR</b>",
                f"<blockquote>OK: <code>{c.get('thumb:OK',0)}</code> | FAILED: <code>{c.get('thumb:FAILED',0)}</code>",
            ]
            for it in snap["thumbs"][:8]:
                lines.append(f"• <code>{_esc(it['kind'])}</code> <b>{_esc(it['status'])}</b> ({it['dim']}) — {_esc(it['err'])}")
            if not snap["thumbs"]:
                lines.append("<i>No thumbnail checks recorded yet.</i>")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "pdfcov":
            lines = [
                "📑 <b>PDF COVER INSPECTOR (Page 1)</b>",
                f"<blockquote>OK: <code>{c.get('pdfcov:OK',0)}</code> | PARTIAL: <code>{c.get('pdfcov:PARTIAL',0)}</code> | FAILED: <code>{c.get('pdfcov:FAILED',0)}</code>",
            ]
            for it in snap["pdf_covers"][:8]:
                lines.append(f"• <b>{_esc(it['status'])}</b> pages <code>{it['pages']}</code> <code>{_esc(it['file'])}</code> — {_esc(it['err'])}")
            if not snap["pdf_covers"]:
                lines.append("<i>No PDF cover checks recorded yet.</i>")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "skips":
            lines = ["⏭ <b>SKIP MONITOR</b>", "<blockquote>"]
            for it in snap["skips"][:10]:
                lines.append(f"• <code>{_esc(it['file'])}</code> — {_esc(it['err'])}")
            if not snap["skips"]:
                lines.append("<i>No skipped items recorded yet.</i>")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "speed":
            lines = ["⚡ <b>SPEED MONITOR</b>", "<blockquote>"]
            if snap["speeds"]:
                avg = sum(x["mb_s"] for x in snap["speeds"]) / len(snap["speeds"])
                lines.append(f"Avg Throughput: <code>{avg:.2f} MB/s</code>")
                for it in snap["speeds"][:8]:
                    lines.append(f"• <code>{_esc(it['method'])}</code> — <code>{it['mb_s']:.2f} MB/s</code> ({it['size_mb']} MB / {it['dur']}s)")
            else:
                lines.append("<i>No DL/UL speed samples yet.</i>")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "users":
            lines = ["👤 <b>USER MONITOR</b>", "<blockquote>"]
            if not snap["users"]:
                lines.append("<i>No user operations recorded yet.</i>")
            for u, st in list(snap["users"].items())[:10]:
                lines.append(
                    f"• <code>{u}</code> — ops:<code>{st['ops']}</code> ok:<code>{st['ok']}</code> fail:<code>{st['fail']}</code> skip:<code>{st['skip']}</code>"
                )
            if snap["lock_events"]:
                lines.append("\n<b>Recent Bot Lock Blocks:</b>")
                for ev in snap["lock_events"][:5]:
                    lines.append(f"• u=<code>{ev['user_id']}</code> ({_esc(ev['action'])}) @ {_esc(ev['created_at'])}")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "errors":
            lines = ["🚨 <b>ERROR CENTER</b>", "<blockquote>"]
            for it in snap["errors"][:10]:
                lines.append(
                    f"• <code>{_esc(it['method'])}</code> <b>{_esc(it['status'])}</b> "
                    f"u=<code>{_esc(it['uid'])}</code> — {_esc(it['err'])}"
                )
            if not snap["errors"]:
                lines.append("<i>No errors recorded yet.</i>")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "recovery":
            lines = ["🔁 <b>RECOVERY MONITOR</b>", "<blockquote>"]
            for r in snap["recovery"][:10]:
                lines.append(
                    f"• p=<code>{r['project_id']}</code> m=<code>{r['msg_id']}</code> "
                    f"<code>{_esc(r['stage'])}</code> retries=<code>{r['retries']}/{r['max_retries']}</code> — {_esc(r['last_error'])}"
                )
            if not snap["recovery"]:
                lines.append("<i>No pending recovery items.</i>")
            lines.append("</blockquote>")
            return "\n".join(lines), back

        if sec == "logs":
            lines = ["📁 <b>DOWNLOADABLE LOG FILES</b>", "<blockquote>Tap any file below to download:"]
            rows: List[List[Tuple[str, str]]] = [[("📦 Download ALL Logs (.ZIP)", "sg:all")]]
            pair: List[Tuple[str, str]] = []
            for info in snap["logs"]:
                kb = info["size_bytes"] / 1024.0
                lines.append(f"• <code>{_esc(info['name'])}</code> — {kb:.1f} KB")
                pair.append((f"⬇️ {info['name']}", f"sg:dl:{info['name']}"))
                if len(pair) == 2:
                    rows.append(pair)
                    pair = []
            if pair:
                rows.append(pair)
            lines.append("</blockquote>")
            rows.append([("🔙 System Guard", "sg:menu"), ("⚙️ Admin", "admin_panel_root")])
            return "\n".join(lines), rows

        return self.build_admin_view("menu", bot_locked=bot_locked)


# Global singleton (lazy-safe initialization)
SYSTEM_GUARD = PrimeSystemGuard()
