"""Persistent per-day quota and cooldown throttle for browser platform actions."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import tempfile
import time
from datetime import date

log = logging.getLogger("boss-throttle")


class DailyThrottle:
    """Enforce daily quota and minimum randomized interval across restarts."""

    def __init__(
        self,
        *,
        label: str,
        throttle_file: str | None,
        min_interval: float,
        jitter_max: float,
        max_per_day: int,
    ):
        self.label = label
        self.throttle_file = throttle_file
        self.min_interval = float(min_interval)
        self.jitter_max = float(jitter_max)
        self.max_per_day = int(max_per_day)
        self._last_ts = 0.0
        self._daily_date = ""
        self._daily_count = 0
        self._stamp = None

    def _file_stamp(self):
        if not self.throttle_file:
            return None
        try:
            info = os.stat(self.throttle_file)
        except FileNotFoundError:
            return None
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    def load(self) -> tuple[str, int, float]:
        today = date.today().isoformat()
        if self._daily_date != today:
            self._stamp = None
        count = self._daily_count if self._daily_date == today else 0
        last_ts = self._last_ts
        try:
            stamp = self._file_stamp()
            if stamp is None:
                self._stamp = None
            elif stamp != self._stamp:
                with open(self.throttle_file, "r", encoding="utf-8") as stream:
                    data = json.load(stream)
                if not isinstance(data, dict):
                    raise TypeError("Invalid throttle file")
                last_ts = max(last_ts, float(data.get("last_ts", 0.0) or 0.0))
                if data.get("date") == today:
                    count = max(count, int(data.get("count", 0) or 0))
                self._stamp = stamp
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            self._stamp = None
            raise OSError(f"{self.label}计数不可用，请检查文件和目录权限。") from exc
        self._daily_date = today
        self._daily_count = count
        self._last_ts = last_ts
        return today, count, last_ts

    def save(self, today: str, count: int, last_ts: float):
        self._daily_date = today
        self._daily_count = count
        self._last_ts = last_ts
        self._stamp = None
        if not self.throttle_file:
            return
        parent = os.path.dirname(os.path.abspath(self.throttle_file))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".throttle-", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"date": today, "count": count, "last_ts": last_ts}, stream)
                stream.flush()
                written = os.fstat(stream.fileno())
            os.replace(temp, self.throttle_file)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise
        with contextlib.suppress(OSError):
            after = self._file_stamp()
            if (
                after is not None
                and written.st_ino != 0
                and after[:4]
                == (
                    written.st_dev,
                    written.st_ino,
                    written.st_size,
                    written.st_mtime_ns,
                )
            ):
                self._stamp = after

    def check_limit(self) -> dict | None:
        if self.max_per_day <= 0:
            return None
        _, count, _ = self.load()
        if count >= self.max_per_day:
            return {
                "error": "rate_limit",
                "message": (
                    f"今日{self.label}次数已达安全上限（{count}/{self.max_per_day}），"
                    "已停止后续操作，请明日再试或由用户核对。"
                ),
            }
        return None

    async def wait_cooldown(self):
        if self.min_interval <= 0:
            return
        _, _, last_ts = await asyncio.to_thread(self.load)
        if last_ts <= 0:
            return
        remaining = self.min_interval - (time.time() - last_ts)
        if remaining > 0:
            jitter = random.uniform(0, self.jitter_max) if self.jitter_max > 0 else 0.0
            delay = remaining + jitter
            log.info("%s cooldown active, sleeping %.1fs", self.label, delay)
            await asyncio.sleep(delay)

    def record(self):
        today, count, _ = self.load()
        self.save(today, count + 1, time.time())

    def snapshot(self) -> dict:
        try:
            today, count, _ = self.load()
        except OSError:
            today, count = date.today().isoformat(), self._daily_count
        return {
            "date": today,
            "used": count,
            "limit": self.max_per_day,
            "remaining": (
                max(0, self.max_per_day - count) if self.max_per_day > 0 else None
            ),
        }
