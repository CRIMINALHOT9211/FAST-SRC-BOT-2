"""Pause / Skip-processing / Stop control for one running single-file save."""
import asyncio
import contextvars
import itertools
import time

CURRENT = contextvars.ContextVar("pg_job", default=None)     # job of the running transfer
JOBS = {}
MAX_PAUSE_SECS = 600            # auto-resume, so a forgotten pause never blocks connections / the queue
_IDS = itertools.count(int(time.time()) % 100000)


class Job:
    def __init__(self, uid):
        self.id, self.uid = next(_IDS), int(uid)
        self.task = self.status = None
        self.stopped = self.skip_processing = False
        self._paused_at = 0.0
        JOBS[self.id] = self

    @property
    def paused(self):
        if self._paused_at and time.monotonic() - self._paused_at > MAX_PAUSE_SECS:
            self._paused_at = 0.0
        return bool(self._paused_at)

    def toggle_pause(self):
        self._paused_at = 0.0 if self.paused else time.monotonic()
        return self.paused

    def stop(self):
        self.stopped, self._paused_at = True, 0.0
        if self.task and not self.task.done():
            self.task.cancel()

    async def run(self, coro):
        """Run the transfer as its own task, so Stop can cancel it at any stage."""
        token = CURRENT.set(self)
        try:
            self.task = asyncio.ensure_future(coro)            # the task inherits this context
            return await self.task
        finally:
            CURRENT.reset(token)
            JOBS.pop(self.id, None)


async def checkpoint():
    """Called between chunks: waits while the current job is paused."""
    job = CURRENT.get()
    while job is not None and job.paused:
        await asyncio.sleep(0.5)
