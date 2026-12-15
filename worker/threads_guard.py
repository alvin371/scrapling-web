"""Protection for the one IP every Threads request leaves from (shared by both worker replicas via Redis).

- Rate limit: requests are spaced 60/THREADS_RATE_PER_MIN seconds apart across all workers, so a burst of
  submissions (forbes schedules ~1,200 jobs at 06:00 and 17:00 UTC) becomes a queue instead of a burst at Threads.
- Block detection: when a page carries no data, a canary page (the official @threads profile, which always has
  data) is checked, at most once per THREADS_CANARY_TTL_SEC. If the canary is empty too, Threads is refusing this
  server: the post is not to blame (no dead-target strike) and RQ is suspended for THREADS_BLOCK_PAUSE_SEC, so the
  queue waits instead of failing. Clients keep polling a queued job and spend no attempts.
  On 2026-12-03 thousands of posts were marked dead this way although nothing was wrong with them.
- Proxy hook: THREADS_PROXY (comma-separated, rotated round-robin) is used for Threads only; empty = direct.
- Counters per event in Redis (scrapling:metrics:threads:total), served by the API at /api/v1/metrics.

Outside an RQ job (no Redis connection) every function is a no-op, so the tasks stay usable by hand.
"""
import time

from loguru import logger

import dead_targets
from config import settings

KEY_PREFIX = "scrapling:threads"
NEXT_SLOT_KEY = f"{KEY_PREFIX}:next_slot"
CANARY_KEY = f"{KEY_PREFIX}:canary"
PROXY_INDEX_KEY = f"{KEY_PREFIX}:proxy_index"
METRICS_KEY = "scrapling:metrics:threads:total"
EVENTS = ("request", "ok", "empty", "parse", "unavailable", "blocked", "canary_ok", "canary_fail")

# Reserve the next free request slot (shared clock: Redis TIME). Returns how many ms to wait for it.
_RESERVE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local slot = tonumber(redis.call('GET', KEYS[1]) or now)
if slot < now then slot = now end
redis.call('SET', KEYS[1], slot + tonumber(ARGV[1]), 'PX', tonumber(ARGV[1]) + 60000)
return slot - now
"""


class ThreadsBlocked(RuntimeError):
    """Threads is refusing this server (the canary page is empty too). Transient: submit again later.
    The message avoids words like 'unavailable' or 'private' that clients read as a dead post."""


def _conn():
    return dead_targets._conn()


def count(event: str, n: int = 1) -> None:
    conn = _conn()
    if conn is None:
        return
    try:
        conn.hincrby(METRICS_KEY, event, n)
    except Exception as exc:  # noqa: BLE001 — counters never break a scrape
        logger.debug(f"[threads-guard] count {event} failed: {exc}")


def wait_for_slot() -> None:
    """Block until this worker may send its next Threads request."""
    rate = settings.threads_rate_per_min
    conn = _conn()
    if conn is None or rate <= 0:
        return
    interval_ms = max(1, int(60000 / rate))
    try:
        wait_ms = int(conn.eval(_RESERVE, 1, NEXT_SLOT_KEY, interval_ms))
    except Exception as exc:  # noqa: BLE001 — fail open: an unlimited request beats a stuck queue
        logger.warning(f"[threads-guard] rate limiter unavailable: {exc}")
        return
    if wait_ms > 0:
        time.sleep(wait_ms / 1000)


def proxy() -> str | None:
    proxies = [p.strip() for p in settings.threads_proxy.split(",") if p.strip()]
    if not proxies:
        return None
    if len(proxies) == 1:
        return proxies[0]
    conn = _conn()
    try:
        i = int(conn.incr(PROXY_INDEX_KEY)) if conn is not None else int(time.time())
    except Exception:  # noqa: BLE001
        i = int(time.time())
    return proxies[i % len(proxies)]


def session_kwargs() -> dict:
    kw = {"impersonate": "chrome", "stealthy_headers": True}
    p = proxy()
    if p:
        kw["proxy"] = p
    return kw


def _canary_has_data(fetch) -> bool:
    page = fetch(f"https://www.threads.net/@{settings.threads_canary_username}")
    for script in page.css('script[type="application/json"]'):
        if "follower_count" in (script.text or ""):
            return True
    return False


def server_blocked(fetch) -> bool:
    """True if Threads is refusing this server. ``fetch(url)`` returns a page (rate limited by the caller).
    The answer is cached for THREADS_CANARY_TTL_SEC; without Redis it is always False (old behaviour)."""
    conn = _conn()
    if conn is None or not settings.threads_canary_username:
        return False
    try:
        cached = conn.get(CANARY_KEY)
    except Exception:  # noqa: BLE001
        return False
    if cached is not None:
        return (cached.decode() if isinstance(cached, bytes) else str(cached)) == "blocked"
    try:
        ok = _canary_has_data(fetch)
    except Exception as exc:  # noqa: BLE001 — a network error is not proof of a block
        logger.warning(f"[threads-guard] canary fetch failed: {exc}")
        return False
    count("canary_ok" if ok else "canary_fail")
    try:
        conn.set(CANARY_KEY, "ok" if ok else "blocked", ex=max(1, settings.threads_canary_ttl_seconds))
    except Exception:  # noqa: BLE001
        pass
    return not ok


def trip(reason: str) -> str:
    """Suspend every RQ worker for THREADS_BLOCK_PAUSE_SEC; returns the message for the failing job."""
    pause = max(1, settings.threads_block_pause_seconds)
    until = time.strftime("%H:%M UTC", time.gmtime(time.time() + pause))
    count("blocked")
    conn = _conn()
    if conn is not None:
        try:
            from rq.suspension import suspend
            suspend(conn, ttl=pause)
            logger.error(f"[threads-guard] Threads is refusing this server ({reason}); workers suspended until {until}")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[threads-guard] could not suspend workers: {exc}")
    return f"Threads is refusing this server ({reason}); workers paused until {until}, submit again later"
