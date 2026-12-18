#!/usr/bin/env python3
"""
PRIME SRC v8.3 — Central File Cache + Free-plan watermark helpers.

Additive module. It never touches the existing download / upload engines.

What it does
------------
* Keeps a SQLite mapping  file_unique_id -> (cache chat id, cache message id,
  filename, size, media type)  in its OWN database file (CACHE_DB_PATH), so no
  existing database is migrated, reset or modified.
* After a download -> upload transfer finished successfully, a clean extra copy
  of the uploaded media is placed in the cache channel (server-side copy by
  file reference: nothing is downloaded or uploaded again).
* When the same file is requested again, the media is sent straight from the
  cache message as a NORMAL bot message (no forward header, no source channel).
  If the cache message was deleted / is unavailable / has a different size the
  stale mapping is dropped and the caller falls back to the normal flow.
* Cache hit / miss / bypass / stale / store statistics for the admin dashboard.
* `apply_free_watermark` appends the Free-plan watermark to a caption at
  DELIVERY time only. Cached originals are never modified.

`file_unique_id` note
---------------------
Telethon does not expose Bot-API style `file_unique_id`. The equivalent used here
is derived from the MTProto object id, which is stable across forwards:
``doc:<document.id>`` / ``photo:<photo.id>``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("prime_cache")

CAPTION_LIMIT = 1024          # Telegram caption limit for bot-sent media
WATERMARK_SEPARATOR = "\n\n"

_STAT_KEYS = (
    "hits", "misses", "bypass", "stale_fallbacks", "stores",
    "store_skipped", "store_failures", "size_mismatch", "bytes_saved",
)


# ----------------------------------------------------------------------------
#  Identity helpers
# ----------------------------------------------------------------------------
def media_identity(message: Any) -> Optional[dict]:
    """Return {unique_id, file_name, file_size, media_type} for a Telethon message,
    or None when the message has no cacheable media (text, web page, poll, ...)."""
    media = getattr(message, "media", None)
    if media is None:
        return None
    doc = getattr(media, "document", None)
    if doc is not None and getattr(doc, "id", None) is not None:
        name = ""
        mime = str(getattr(doc, "mime_type", "") or "")
        is_video = False
        is_voice = False
        is_audio = False
        for a in (getattr(doc, "attributes", None) or []):
            n = getattr(a, "file_name", None)
            if n:
                name = str(n)
            cls = type(a).__name__
            if cls == "DocumentAttributeVideo":
                is_video = True
            elif cls == "DocumentAttributeAudio":
                if getattr(a, "voice", False):
                    is_voice = True
                else:
                    is_audio = True
        if is_video or mime.startswith("video/"):
            mtype = "video"
        elif is_voice:
            mtype = "voice"
        elif is_audio or mime.startswith("audio/"):
            mtype = "audio"
        elif mime == "application/pdf":
            mtype = "pdf"
        else:
            mtype = "document"
        return {
            "unique_id": f"doc:{int(doc.id)}",
            "file_name": name,
            "file_size": int(getattr(doc, "size", 0) or 0),
            "media_type": mtype,
        }
    photo = getattr(media, "photo", None)
    if photo is not None and getattr(photo, "id", None) is not None:
        size = 0          # photos are re-compressed on upload: size is not comparable, so it is not validated
        return {
            "unique_id": f"photo:{int(photo.id)}",
            "file_name": "",
            "file_size": size,
            "media_type": "photo",
        }
    return None


# ----------------------------------------------------------------------------
#  Free-plan watermark (delivery-time only)
# ----------------------------------------------------------------------------
def watermark_text(bot_username: str) -> str:
    u = (bot_username or "").strip().lstrip("@")
    return f"Extracted by @{u}" if u else ""


def apply_free_watermark(caption: Optional[str], bot_username: str, limit: int = CAPTION_LIMIT) -> str:
    """Append the watermark BELOW the caption. The caption is truncated (never the
    watermark) when the combined text would exceed Telegram's caption limit.
    Returns the original caption unchanged when no username is available."""
    wm = watermark_text(bot_username)
    cap = caption or ""
    if not wm:
        return cap
    if not cap.strip():
        return wm
    room = limit - len(WATERMARK_SEPARATOR) - len(wm)
    if room < 1:
        return wm[:limit]
    if len(cap) > room:
        cap = cap[: max(0, room - 1)].rstrip() + "…"
    return f"{cap}{WATERMARK_SEPARATOR}{wm}"


# ----------------------------------------------------------------------------
#  SQLite mapping
# ----------------------------------------------------------------------------
class FileCache:
    """Thread-safe SQLite store. All public coroutines run the blocking work in a
    thread so the bot's event loop is never blocked."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._ready = False

    # -- low level ----------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=15)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    def init_sync(self) -> None:
        with self._lock:
            if self._ready:
                return
            d = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(d, exist_ok=True)
            con = self._connect()
            try:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS file_cache ("
                    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    " file_unique_id TEXT NOT NULL,"
                    " variant TEXT NOT NULL DEFAULT 'clean',"
                    " chat_id INTEGER NOT NULL,"
                    " message_id INTEGER NOT NULL,"
                    " file_name TEXT NOT NULL DEFAULT '',"
                    " file_size INTEGER NOT NULL DEFAULT 0,"
                    " media_type TEXT NOT NULL DEFAULT '',"
                    " caption TEXT NOT NULL DEFAULT '',"
                    " created_at REAL NOT NULL,"
                    " last_hit_at REAL NOT NULL DEFAULT 0,"
                    " hits INTEGER NOT NULL DEFAULT 0,"
                    " UNIQUE(file_unique_id, variant))"
                )
                con.execute(
                    "CREATE TABLE IF NOT EXISTS cache_stats ("
                    " key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0)"
                )
                con.commit()
            finally:
                con.close()
            self._ready = True

    def _exec(self, sql: str, params: tuple = (), fetch: str = ""):
        self.init_sync()
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(sql, params)
                out = None
                if fetch == "one":
                    out = cur.fetchone()
                elif fetch == "all":
                    out = cur.fetchall()
                con.commit()
                return out
            finally:
                con.close()

    # -- async API ----------------------------------------------------------
    async def init(self) -> None:
        await asyncio.to_thread(self.init_sync)

    async def lookup(self, unique_id: str, variant: str = "clean") -> Optional[dict]:
        row = await asyncio.to_thread(
            self._exec,
            "SELECT chat_id, message_id, file_name, file_size, media_type, caption, hits "
            "FROM file_cache WHERE file_unique_id=? AND variant=?",
            (unique_id, variant), "one",
        )
        if not row:
            return None
        return {
            "unique_id": unique_id, "variant": variant, "chat_id": int(row[0]),
            "message_id": int(row[1]), "file_name": row[2], "file_size": int(row[3]),
            "media_type": row[4], "caption": row[5], "hits": int(row[6]),
        }

    async def put(self, unique_id: str, chat_id: int, message_id: int, file_name: str,
                  file_size: int, media_type: str, caption: str = "", variant: str = "clean") -> None:
        now = time.time()
        await asyncio.to_thread(
            self._exec,
            "INSERT INTO file_cache (file_unique_id, variant, chat_id, message_id, file_name,"
            " file_size, media_type, caption, created_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(file_unique_id, variant) DO UPDATE SET chat_id=excluded.chat_id,"
            " message_id=excluded.message_id, file_name=excluded.file_name,"
            " file_size=excluded.file_size, media_type=excluded.media_type,"
            " caption=excluded.caption, created_at=excluded.created_at",
            (unique_id, variant, int(chat_id), int(message_id), file_name or "",
             int(file_size or 0), media_type or "", caption or "", now),
        )

    async def invalidate(self, unique_id: str, variant: str = "clean") -> None:
        await asyncio.to_thread(
            self._exec,
            "DELETE FROM file_cache WHERE file_unique_id=? AND variant=?",
            (unique_id, variant),
        )

    async def touch_hit(self, unique_id: str, variant: str = "clean") -> None:
        await asyncio.to_thread(
            self._exec,
            "UPDATE file_cache SET hits=hits+1, last_hit_at=? WHERE file_unique_id=? AND variant=?",
            (time.time(), unique_id, variant),
        )

    async def bump(self, key: str, n: int = 1) -> None:
        if key not in _STAT_KEYS:
            return
        await asyncio.to_thread(
            self._exec,
            "INSERT INTO cache_stats (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
            (key, int(n)),
        )

    async def stats(self) -> dict:
        rows = await asyncio.to_thread(self._exec, "SELECT key, value FROM cache_stats", (), "all") or []
        out = {k: 0 for k in _STAT_KEYS}
        for k, v in rows:
            out[k] = int(v)
        tot = await asyncio.to_thread(
            self._exec, "SELECT COUNT(*), COALESCE(SUM(file_size),0) FROM file_cache", (), "one"
        )
        out["entries"] = int(tot[0]) if tot else 0
        out["cached_bytes"] = int(tot[1]) if tot else 0
        lookups = out["hits"] + out["misses"]
        out["hit_rate"] = (out["hits"] / lookups * 100.0) if lookups else 0.0
        return out


# ----------------------------------------------------------------------------
#  Cache delivery / storage (never raise)
# ----------------------------------------------------------------------------
async def try_deliver(
    client: Any,
    cache: FileCache,
    cache_chat_id: int,
    ident: dict,
    destination: Any,
    *,
    caption: Optional[str] = None,
    formatting_entities: Any = None,
    buttons: Any = None,
    reply_to: Optional[int] = None,
    variant: str = "clean",
) -> Optional[Any]:
    """Send a cached file to `destination` as a normal bot message.

    Returns the sent message on a cache HIT, or None (MISS / stale / unavailable)
    so the caller can fall back to the regular download -> upload flow.
    Never raises (except asyncio.CancelledError)."""
    if not cache_chat_id or not ident:
        return None
    uid_key = ident["unique_id"]
    try:
        entry = await cache.lookup(uid_key, variant)
        if entry is None:
            await cache.bump("misses")
            return None

        cached_msg = None
        try:
            cached_msg = await client.get_messages(int(entry["chat_id"]), ids=int(entry["message_id"]))
        except Exception as e:                                    # channel gone / no access
            logger.info(f"cache fetch failed for {uid_key}: {type(e).__name__}")
        cmedia = getattr(cached_msg, "media", None) if cached_msg is not None else None
        cinfo = media_identity(cached_msg) if cmedia is not None else None
        if cinfo is None:
            await cache.invalidate(uid_key, variant)
            await cache.bump("stale_fallbacks")
            await cache.bump("misses")
            return None
        exp = int(entry.get("file_size") or 0)
        if exp and cinfo["file_size"] and cinfo["file_size"] != exp:
            await cache.invalidate(uid_key, variant)
            await cache.bump("size_mismatch")
            await cache.bump("stale_fallbacks")
            await cache.bump("misses")
            return None

        kw: dict = {}
        if formatting_entities:
            kw["formatting_entities"] = formatting_entities
        if buttons:
            kw["buttons"] = buttons
        if reply_to:
            kw["reply_to"] = int(reply_to)
        cap = caption if caption is not None else entry.get("caption", "")
        try:
            sent = await client.send_file(destination, cmedia, caption=cap or "", **kw)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Flood waits and destination errors must reach the caller's own handlers.
            name = type(e).__name__
            if name in ("FloodWaitError", "SlowModeWaitError", "UserIsBlockedError",
                        "ChatWriteForbiddenError", "ChannelPrivateError"):
                raise
            logger.info(f"cache send failed for {uid_key}: {name}")
            await cache.invalidate(uid_key, variant)
            await cache.bump("stale_fallbacks")
            await cache.bump("misses")
            return None
        if sent is None:
            await cache.bump("misses")
            return None
        await cache.bump("hits")
        await cache.bump("bytes_saved", int(entry.get("file_size") or 0))
        await cache.touch_hit(uid_key, variant)
        return sent
    except asyncio.CancelledError:
        raise
    except Exception as e:
        if type(e).__name__ in ("FloodWaitError", "SlowModeWaitError", "UserIsBlockedError",
                                "ChatWriteForbiddenError", "ChannelPrivateError"):
            raise
        logger.warning(f"cache deliver error (falling back to normal flow): {type(e).__name__}: {e}")
        try:
            await cache.bump("misses")
        except Exception:
            pass
        return None


async def try_store(
    client: Any,
    cache: FileCache,
    cache_chat_id: int,
    sent_msg: Any,
    source_ident: dict,
    *,
    clean_caption: str = "",
    clean_entities: Any = None,
    expected_name: str = "",
    variant: str = "clean",
) -> bool:
    """Store a clean copy of a SUCCESSFULLY delivered upload in the cache channel.

    Safety rules (nothing incomplete / failed is ever cached):
      * `sent_msg` must exist and carry media of the same kind;
      * its size must equal the source size (when both are known);
      * the copy is made by file reference (no re-upload) and verified.
    Never raises (except asyncio.CancelledError). Returns True when stored."""
    if not cache_chat_id or not source_ident or sent_msg is None:
        return False
    try:
        sinfo = media_identity(sent_msg)
        if sinfo is None:
            await cache.bump("store_skipped")
            return False
        src_size = int(source_ident.get("file_size") or 0)
        if src_size and sinfo["file_size"] and sinfo["file_size"] != src_size:
            await cache.bump("size_mismatch")
            await cache.bump("store_skipped")
            logger.warning(
                f"cache store skipped: size mismatch for {source_ident['unique_id']} "
                f"(source {src_size} vs sent {sinfo['file_size']})"
            )
            return False
        kw: dict = {}
        if clean_entities:
            kw["formatting_entities"] = clean_entities
        copy_msg = await client.send_file(
            int(cache_chat_id), sent_msg.media, caption=clean_caption or "", **kw
        )
        if copy_msg is None or getattr(copy_msg, "id", None) is None:
            await cache.bump("store_failures")
            return False
        cinfo = media_identity(copy_msg)
        if cinfo is None or (src_size and cinfo["file_size"] and cinfo["file_size"] != src_size):
            try:
                await client.delete_messages(int(cache_chat_id), [copy_msg.id])
            except Exception:
                pass
            await cache.bump("store_failures")
            return False
        await cache.put(
            source_ident["unique_id"], int(cache_chat_id), int(copy_msg.id),
            expected_name or source_ident.get("file_name") or sinfo.get("file_name", ""),
            src_size or sinfo["file_size"], source_ident.get("media_type") or sinfo["media_type"],
            clean_caption or "", variant,
        )
        await cache.bump("stores")
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(f"cache store failed (ignored): {type(e).__name__}: {e}")
        try:
            await cache.bump("store_failures")
        except Exception:
            pass
        return False
