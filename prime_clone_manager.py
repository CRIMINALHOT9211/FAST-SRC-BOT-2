#!/usr/bin/env python3
"""
PRIME SRC v8.2 — Continuous Clone Project Scanner, Task Queue,
Task Control System (Pause / Resume / Stop / Skip File) & Security Manager
"""

import asyncio
import logging
import secrets
import time
from typing import Any, Callable, Dict, Optional, Set, Tuple

logger = logging.getLogger("prime_clone_manager")


# =============================================================================
#  CONTIGUOUS CHECKPOINT WATERMARK (SAFE CONCURRENT RESTART RECOVERY)
# =============================================================================
class ContiguousWatermark:
    """Tracks in-flight and completed message IDs so `last_msg_id` in SQLite
    never jumps past an unfinished concurrent item (e.g. a large file still downloading).
    On restart or resume, unfinished IDs are resumed while already-finished IDs above
    the watermark are skipped cleanly by `ps_is_already_cloned`."""

    def __init__(self, initial_watermark: int = 0):
        self.watermark = int(initial_watermark or 0)
        self._in_flight: Set[int] = set()
        self._done: Set[int] = set()

    def mark_started(self, msg_id: int):
        mid = int(msg_id)
        self._in_flight.add(mid)

    def mark_aborted_for_pause(self, msg_id: int):
        """Remove an in-flight item when the project is paused so watermark does not
        advance past it and it will be re-processed on Resume."""
        mid = int(msg_id)
        self._in_flight.discard(mid)

    def mark_finished(self, msg_id: int) -> int:
        mid = int(msg_id)
        self._in_flight.discard(mid)
        self._done.add(mid)
        return self._advance()

    def _advance(self) -> int:
        min_inflight = min(self._in_flight) if self._in_flight else None
        advanced = sorted(
            mid for mid in self._done
            if (min_inflight is None or mid < min_inflight)
        )
        for mid in advanced:
            if mid > self.watermark:
                self.watermark = mid
            self._done.discard(mid)
        return self.watermark

    @property
    def in_flight_ids(self) -> Set[int]:
        return set(self._in_flight)


# =============================================================================
#  TASK CONTROL SECURITY & SINGLE-CONFIRMATION TOKEN MANAGER (v8.2)
# =============================================================================
class TaskControlManager:
    """Manages single-step, single-use confirmation tokens linked to
    `(user_id, project_id, action, msg_id)`.
    - Only the task creator (`uid == owner_uid`) can create or confirm a control action.
    - Every action requires exactly ONE confirmation prompt (no double confirmation).
    - Tokens are single-use and expire after `ttl_seconds` (preventing stale/reused callbacks)."""

    VALID_ACTIONS = ("pause", "resume", "stop", "skip")

    def __init__(self, ttl_seconds: float = 300.0):
        self.ttl_seconds = float(ttl_seconds)
        self._tokens: Dict[str, Dict[str, Any]] = {}

    def _prune(self):
        now = time.monotonic()
        stale = [
            k for k, v in self._tokens.items()
            if v.get("used") or (now - float(v.get("created_at", 0)) > self.ttl_seconds)
        ]
        for k in stale:
            self._tokens.pop(k, None)

    def create_confirmation(
        self,
        *,
        uid: int,
        owner_uid: int,
        pid: int,
        action: str,
        msg_id: int = 0,
    ) -> Tuple[bool, str, Optional[str]]:
        """Validate creator ownership and issue a single-use confirmation token."""
        if int(uid) != int(owner_uid):
            return False, "Only the user who created this task can control it.", None
        if action not in self.VALID_ACTIONS:
            return False, "Invalid task control action.", None

        self._prune()
        tok = secrets.token_urlsafe(8)
        self._tokens[tok] = {
            "uid": int(uid),
            "owner_uid": int(owner_uid),
            "pid": int(pid),
            "action": str(action),
            "msg_id": int(msg_id or 0),
            "created_at": time.monotonic(),
            "used": False,
        }
        return True, "", tok

    def consume_confirmation(
        self,
        tok: str,
        uid: int,
        current_owner_uid: Optional[int] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Atomically validate and consume a confirmation token."""
        entry = self._tokens.get(tok)
        if not entry:
            return False, "Confirmation expired or invalid.", None
        if entry.get("used"):
            return False, "This confirmation was already used.", None
        if (time.monotonic() - float(entry.get("created_at", 0))) > self.ttl_seconds:
            self._tokens.pop(tok, None)
            return False, "Confirmation expired. Please tap the control button again.", None
        if int(uid) != int(entry["uid"]) or (
            current_owner_uid is not None and int(uid) != int(current_owner_uid)
        ):
            return False, "Only the user who created this task can control it.", None

        entry["used"] = True
        self._tokens.pop(tok, None)
        return True, "", dict(entry)

    def cancel_confirmation(self, tok: str, uid: int) -> Tuple[bool, Optional[Dict[str, Any]]]:
        entry = self._tokens.get(tok)
        if not entry:
            return False, None
        if int(uid) != int(entry["uid"]):
            return False, None
        self._tokens.pop(tok, None)
        return True, dict(entry)


TASK_CONTROL_MANAGER = TaskControlManager()


# =============================================================================
#  PER-ITEM & PROJECT TASK CONTROLLER
# =============================================================================
class CloneItemController:
    """Manages per-item `asyncio.Task` handles and `cancel_event`s for active Clone Projects
    and Bulk Tasks so Pause, Stop, and Skip File act cleanly and race-free."""

    def __init__(self):
        # key: (scope, job_id) e.g. ("clone", pid) or ("bulk", tid)
        # value: dict[msg_id, {"task": Task, "cancel_event": Event, "action": str|None, "started_at": float}]
        self._items: Dict[Tuple[str, int], Dict[int, Dict[str, Any]]] = {}

    def register_item(self, scope: str, job_id: int, msg_id: int, task: asyncio.Task, cancel_event: asyncio.Event):
        bucket = self._items.setdefault((scope, int(job_id)), {})
        bucket[int(msg_id)] = {
            "task": task,
            "cancel_event": cancel_event,
            "action": None,
            "started_at": time.monotonic(),
        }

    def unregister_item(self, scope: str, job_id: int, msg_id: int):
        bucket = self._items.get((scope, int(job_id)))
        if bucket is not None:
            bucket.pop(int(msg_id), None)
            if not bucket:
                self._items.pop((scope, int(job_id)), None)

    def get_item_action(self, scope: str, job_id: int, msg_id: int) -> Optional[str]:
        entry = self._items.get((scope, int(job_id)), {}).get(int(msg_id))
        return entry["action"] if entry else None

    def get_active_msg_ids(self, scope: str, job_id: int) -> list:
        bucket = self._items.get((scope, int(job_id)), {})
        return sorted(bucket.keys(), key=lambda m: bucket[m]["started_at"])

    def _pick_target(self, scope: str, job_id: int, msg_id: Optional[int] = None) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
        bucket = self._items.get((scope, int(job_id)))
        if not bucket:
            return None, None
        if msg_id is not None and int(msg_id) > 0 and int(msg_id) in bucket:
            return int(msg_id), bucket[int(msg_id)]
        oldest_mid = min(bucket.keys(), key=lambda m: bucket[m]["started_at"])
        return oldest_mid, bucket[oldest_mid]

    def cancel_item(self, scope: str, job_id: int, action: str, msg_id: Optional[int] = None) -> Tuple[bool, Optional[int]]:
        """Cancel the running item's asyncio task (`action` is 'skip_item' or 'stop_item').
        Does NOT cancel the parent Clone Project or Bulk Task."""
        target_mid, entry = self._pick_target(scope, job_id, msg_id)
        if entry is None:
            return False, None
        entry["action"] = action
        entry["cancel_event"].set()
        task = entry.get("task")
        if task is not None and not task.done():
            task.cancel()
        return True, target_mid

    def cancel_all_items(self, scope: str, job_id: int, action: str = "project_stop"):
        bucket = self._items.get((scope, int(job_id)), {})
        for entry in list(bucket.values()):
            entry["action"] = action
            entry["cancel_event"].set()
            task = entry.get("task")
            if task is not None and not task.done():
                task.cancel()


CLONE_ITEM_CONTROLLER = CloneItemController()


# =============================================================================
#  CONTINUOUS MULTI-BATCH CLONE PROJECT ENGINE (PRODUCER-CONSUMER TASK QUEUE)
# =============================================================================
async def run_continuous_clone_engine(
    *,
    pid: int,
    proj: Dict[str, Any],
    rt: Dict[str, Any],
    scan_client: Any,
    scan_entity: Any,
    dest_entity: Any,
    dest_title: str,
    dest_is_forum: bool,
    src_is_forum: bool,
    source_topics_map: Dict[int, str],
    bot_src_ent: Any,
    uclient: Any,
    user_src_ent: Any,
    ed_cfg: Any,
    rn_cfg: Any,
    is_already_cloned_fn: Callable,
    record_cloned_fn: Callable,
    transfer_fn: Callable,
    db_update_fn: Callable,
    resolve_topic_fn: Optional[Callable] = None,
    extract_src_topic_fn: Optional[Callable] = None,
    topic_action_types: tuple = (),
    rate_limiter: Any = None,
    tracker_factory: Optional[Callable] = None,
    msg_signature_fn: Optional[Callable] = None,
    batch_size: int = 100,
    worker_count: int = 2,
    parallel_processing: bool = True,
    item_controller: Optional[CloneItemController] = None,
) -> Dict[str, Any]:
    """Continuously scan and process Clone Project `pid` until `end_msg_id` (or end of channel).

    v8.2 features:
    - Respects `parallel_processing`:
      * True (default): `worker_count` concurrent workers (default 2).
      * False: strict sequential processing (1 worker, finish current DL+UL before next file).
    - Clean Pause (`rt['control'] == 'pause'`): cancels in-progress transfers without losing
      resumable progress, preserves `last_msg_id` watermark, exits with `final_status='paused'`.
    - Clean Stop (`rt['control'] == 'stop'`): permanently stops project, exits with `final_status='stopped'`.
    - Clean Skip File (`item_action == 'skip_item'`): skips only the targeted item and continues.
    """
    ctrl = item_controller or CLONE_ITEM_CONTROLLER
    uid = int(proj["user_id"])
    src_chat = proj["source_chat"]
    dst_chat = proj["dest_chat"]
    end_msg_id = int(proj.get("end_msg_id") or 0)
    start_msg_id = max(1, int(proj.get("start_msg_id") or 1))
    initial_cursor = max(int(proj.get("last_msg_id") or 0), start_msg_id - 1)

    watermark = ContiguousWatermark(initial_watermark=initial_cursor)
    batch_size = max(10, int(batch_size or 100))
    effective_workers = max(1, min(4, int(worker_count or 2))) if parallel_processing else 1

    # In strict sequential mode, queue maxsize=1 ensures scanner stays tightly coupled
    queue_cap = max(batch_size, effective_workers * 8) if parallel_processing else 1
    work_queue: asyncio.Queue = asyncio.Queue(maxsize=queue_cap)
    stats_lock = asyncio.Lock()
    sequential_lock = asyncio.Lock() if not parallel_processing else None
    skipped_in_run: Set[int] = set()

    stats = {
        "scanned": 0,
        "batches": 0,
        "cloned": 0,
        "skipped": 0,
        "failed": 0,
        "stopped_items": 0,
        "last_msg_id": initial_cursor,
        "reached_end": False,
        "final_status": "completed",
    }

    current_tracker = None
    if tracker_factory is not None:
        current_tracker = tracker_factory(total_msgs=batch_size)
        rt["tracker"] = current_tracker

    def _project_halted() -> bool:
        return rt.get("control") in ("pause", "stop", "cancel")

    def _project_stopped() -> bool:
        return rt.get("control") in ("stop", "cancel")

    async def _scanner_producer():
        cursor_id = initial_cursor
        try:
            while not _project_halted():
                if end_msg_id > 0 and cursor_id >= end_msg_id:
                    stats["reached_end"] = True
                    break

                batch = []
                try:
                    iter_kwargs = {"min_id": cursor_id, "reverse": True, "limit": batch_size}
                    if end_msg_id > 0:
                        iter_kwargs["max_id"] = end_msg_id + 1
                    async for m in scan_client.iter_messages(scan_entity, **iter_kwargs):
                        if m is not None and getattr(m, "id", None) is not None:
                            mid = int(m.id)
                            if end_msg_id > 0 and mid > end_msg_id:
                                continue
                            batch.append(m)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    await db_update_fn("error", pid, error=f"Scan error: {type(e).__name__}: {str(e)[:120]}")
                    break

                if not batch:
                    stats["reached_end"] = True
                    break

                stats["batches"] += 1
                batch.sort(key=lambda x: int(x.id))
                max_in_batch = int(batch[-1].id)

                if current_tracker is not None:
                    async with stats_lock:
                        new_total = stats["scanned"] + len(batch)
                        current_tracker.total_msgs = max(current_tracker.total_msgs, new_total)

                for m in batch:
                    if _project_halted():
                        break
                    mid = int(m.id)
                    stats["scanned"] += 1
                    watermark.mark_started(mid)

                    if mid in skipped_in_run or await is_already_cloned_fn(pid, src_chat, mid, dst_chat):
                        async with stats_lock:
                            stats["skipped"] += 1
                            wm = watermark.mark_finished(mid)
                            stats["last_msg_id"] = wm
                        if current_tracker is not None:
                            current_tracker.skipped_msgs = stats["skipped"]
                        await db_update_fn("skipped", pid, last_msg_id=wm)
                        continue

                    act = getattr(m, "action", None)
                    if act is not None:
                        if topic_action_types and isinstance(act, topic_action_types) and resolve_topic_fn is not None:
                            try:
                                src_tid = extract_src_topic_fn(m) if extract_src_topic_fn else 1
                                t_title = str(getattr(act, "title", "") or "").strip()
                                if t_title:
                                    source_topics_map[src_tid] = t_title
                                    await resolve_topic_fn(src_tid, t_title, sample_text="")
                            except Exception:
                                pass
                            async with stats_lock:
                                wm = watermark.mark_finished(mid)
                                stats["last_msg_id"] = wm
                            await db_update_fn("cursor", pid, last_msg_id=wm)
                        else:
                            async with stats_lock:
                                stats["skipped"] += 1
                                wm = watermark.mark_finished(mid)
                                stats["last_msg_id"] = wm
                            if current_tracker is not None:
                                current_tracker.skipped_msgs = stats["skipped"]
                            await db_update_fn("skipped", pid, last_msg_id=wm)
                        continue

                    await work_queue.put(m)

                if _project_halted():
                    break

                cursor_id = max(cursor_id, max_in_batch)
                if end_msg_id > 0 and cursor_id >= end_msg_id:
                    stats["reached_end"] = True
                    break
                if len(batch) < batch_size:
                    stats["reached_end"] = True
                    break
        finally:
            for _ in range(effective_workers):
                await work_queue.put(None)

    async def _process_one_message(m):
        mid = int(m.id)
        if _project_halted():
            watermark.mark_aborted_for_pause(mid)
            return

        dest_topic_id = None
        if src_is_forum and resolve_topic_fn is not None:
            try:
                src_tid = extract_src_topic_fn(m) if extract_src_topic_fn else 1
                dest_topic_id = await resolve_topic_fn(
                    src_tid,
                    source_topics_map.get(src_tid),
                    sample_text=(getattr(m, "text", "") or ""),
                )
            except Exception:
                dest_topic_id = None

        if current_tracker is not None:
            async with stats_lock:
                done_so_far = stats["cloned"] + stats["failed"] + stats["skipped"] + stats["stopped_items"]
            current_tracker.set_file_index(done_so_far + 1, max(current_tracker.total_msgs, stats["scanned"]))

        rl_tok = None
        if rate_limiter is not None:
            rl_tok = await rate_limiter.acquire_slot(uid, "PRIVATE_SAVE")

        item_cancel_ev = asyncio.Event()
        item_cancel_fn = lambda: bool(item_cancel_ev.is_set() or _project_halted())

        async def _run_item():
            # FIX: a FloodWait longer than Telethon's auto-sleep threshold used to fail the item and the
            # cursor moved on, so that file was never copied. Wait it out (cancellable) and retry.
            attempt = 0
            while True:
                try:
                    return await transfer_fn(
                        uid=uid,
                        source_chat=src_chat,
                        msg_id=mid,
                        destination=dest_entity,
                        reply_to_topic_id=dest_topic_id,
                        ed_cfg=ed_cfg,
                        rn_cfg=rn_cfg,
                        tracker=current_tracker,
                        bot_source_entity=bot_src_ent,
                        user_client=uclient,
                        user_source_entity=user_src_ent,
                        cancel_checker=item_cancel_fn,
                        cancel_event=item_cancel_ev,
                        task_id=f"ps_clone_{pid}_{mid}",
                    )
                except Exception as exc:
                    secs = getattr(exc, "seconds", None)
                    if type(exc).__name__ != "FloodWaitError" or attempt >= 3 or not isinstance(secs, int):
                        raise
                    attempt += 1
                    wait_s = min(max(secs, 1) + 1, 900)
                    logger.warning("Clone #%s msg %s FloodWait %ss - waiting then retrying (%d/3)",
                                   pid, mid, secs, attempt)
                    try:
                        await asyncio.wait_for(item_cancel_ev.wait(), timeout=wait_s)
                        raise asyncio.CancelledError()      # skip/stop pressed during the wait
                    except asyncio.TimeoutError:
                        if _project_halted():
                            raise asyncio.CancelledError()

        item_task = asyncio.create_task(_run_item())
        ctrl.register_item("clone", pid, mid, item_task, item_cancel_ev)
        rt["current_item_id"] = mid

        res_code = "failed:unknown"
        sent_obj = None
        route_used = "NONE"
        item_action = None
        was_paused_or_stopped = False

        try:
            res_code, sent_obj, route_used = await item_task
        except asyncio.CancelledError:
            item_action = ctrl.get_item_action("clone", pid, mid)
            if item_action == "skip_item":
                res_code = "skipped_by_user"
            elif rt.get("control") == "pause" or item_action == "project_pause":
                was_paused_or_stopped = True
            elif _project_stopped() or item_action == "project_stop":
                was_paused_or_stopped = True
            elif item_action == "stop_item":
                res_code = "stopped_by_user"
            else:
                was_paused_or_stopped = _project_halted()
                if not was_paused_or_stopped:
                    res_code = "stopped_by_user"
        except Exception as exc:
            res_code = f"failed:{type(exc).__name__}"
            logger.warning("Clone #%s msg %s failed: %r", pid, mid, exc)
        finally:
            ctrl.unregister_item("clone", pid, mid)

        if was_paused_or_stopped:
            if rate_limiter is not None and rl_tok is not None:
                await rate_limiter.release_slot(uid, rl_tok)
            watermark.mark_aborted_for_pause(mid)
            return

        if res_code == "saved":
            if rate_limiter is not None and rl_tok is not None:
                await rate_limiter.commit_slot(uid, rl_tok, "PRIVATE_SAVE", op_id=f"ps_clone:{pid}:{mid}")
            dest_mid = int(getattr(sent_obj, "id", 0) or 0)
            sig = msg_signature_fn(m) if msg_signature_fn else ""
            await record_cloned_fn(
                project_id=pid,
                user_id=uid,
                source_chat=src_chat,
                source_msg_id=mid,
                dest_chat=dst_chat,
                dest_msg_id=dest_mid,
                dest_topic_id=int(dest_topic_id or 0),
                route=route_used,
                content_sig=sig,
            )
            async with stats_lock:
                stats["cloned"] += 1
                wm = watermark.mark_finished(mid)
                stats["last_msg_id"] = wm
            if current_tracker is not None:
                current_tracker.completed_msgs = stats["cloned"]
            await db_update_fn("cloned", pid, last_msg_id=wm)
        elif res_code in ("skipped", "missing", "skipped_by_user") or str(res_code).startswith("skipped_size:"):
            if res_code == "skipped_by_user":
                skipped_in_run.add(mid)
            if rate_limiter is not None and rl_tok is not None:
                await rate_limiter.release_slot(uid, rl_tok)
            async with stats_lock:
                stats["skipped"] += 1
                wm = watermark.mark_finished(mid)
                stats["last_msg_id"] = wm
            if current_tracker is not None:
                current_tracker.skipped_msgs = stats["skipped"]
            await db_update_fn("skipped", pid, last_msg_id=wm)
        elif res_code == "stopped_by_user":
            if rate_limiter is not None and rl_tok is not None:
                await rate_limiter.release_slot(uid, rl_tok)
            async with stats_lock:
                stats["stopped_items"] += 1
                wm = watermark.mark_finished(mid)
                stats["last_msg_id"] = wm
            if current_tracker is not None:
                current_tracker.skipped_msgs = stats["skipped"] + stats["stopped_items"]
            await db_update_fn("cursor", pid, last_msg_id=wm)
        else:
            if rate_limiter is not None and rl_tok is not None:
                await rate_limiter.release_slot(uid, rl_tok)
            async with stats_lock:
                stats["failed"] += 1
                wm = watermark.mark_finished(mid)
                stats["last_msg_id"] = wm
            if current_tracker is not None:
                current_tracker.failed_msgs = stats["failed"]
            await db_update_fn("failed", pid, last_msg_id=wm, error=res_code[:160])

        if current_tracker is not None and not getattr(current_tracker, "pending_confirm", False):
            await current_tracker.refresh()

    async def _worker_consumer(worker_idx: int):
        while True:
            m = await work_queue.get()
            if m is None:
                work_queue.task_done()
                break
            try:
                if sequential_lock is not None:
                    async with sequential_lock:
                        await _process_one_message(m)
                else:
                    await _process_one_message(m)
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                if _project_halted():
                    break
            finally:
                work_queue.task_done()

    producer_task = asyncio.create_task(_scanner_producer())
    worker_tasks = [asyncio.create_task(_worker_consumer(i)) for i in range(effective_workers)]

    try:
        await producer_task
        await asyncio.gather(*worker_tasks, return_exceptions=True)
    except asyncio.CancelledError:
        ctrl.cancel_all_items("clone", pid, action="project_pause" if rt.get("control") == "pause" else "project_stop")
        for wt in worker_tasks:
            if not wt.done():
                wt.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)
        raise
    finally:
        if not producer_task.done():
            producer_task.cancel()
            await asyncio.gather(producer_task, return_exceptions=True)
        for wt in worker_tasks:
            if not wt.done():
                wt.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)

    ctrl_state = rt.get("control")
    if ctrl_state == "pause":
        stats["final_status"] = "paused"
        await db_update_fn("paused", pid, last_msg_id=stats["last_msg_id"])
    elif ctrl_state == "stop":
        stats["final_status"] = "stopped"
        await db_update_fn("status", pid, status="stopped")
    elif ctrl_state == "cancel":
        stats["final_status"] = "cancelled"
        await db_update_fn("status", pid, status="cancelled")
    elif stats["reached_end"]:
        if end_msg_id > 0:
            stats["final_status"] = "completed"
        else:
            stats["final_status"] = "monitoring"
        await db_update_fn("initial_done", pid, last_msg_id=stats["last_msg_id"], end_reached=(end_msg_id > 0))

    return stats
