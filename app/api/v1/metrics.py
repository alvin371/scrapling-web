"""Prometheus metrics for the Threads guard (worker/threads_guard.py) and the RQ queues.

Public like /health: only counters and queue lengths, no targets or results.
"""
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

from app.dependencies import RedisClient
from app.services import dedup

router = APIRouter()

QUEUES = ("high", "default", "low")
WORKERS_SUSPENDED = "rq:suspended"  # rq.suspension.WORKERS_SUSPENDED


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(redis: RedisClient) -> str:
    lines = [
        "# HELP scrapling_threads_events_total Threads guard events (request, ok, parse, unavailable, blocked, ...).",
        "# TYPE scrapling_threads_events_total counter",
    ]
    counters = {_s(k): int(v) for k, v in (await redis.hgetall(dedup.THREADS_METRICS_KEY)).items()}
    for event in sorted(set(dedup.THREADS_EVENTS) | set(counters)):
        lines.append(f'scrapling_threads_events_total{{event="{event}"}} {counters.get(event, 0)}')
    suspended = int(bool(await redis.exists(WORKERS_SUSPENDED)))
    ttl = await redis.ttl(WORKERS_SUSPENDED) if suspended else 0
    lines += [
        "# HELP scrapling_workers_suspended 1 while the workers are paused because Threads refuses this server.",
        "# TYPE scrapling_workers_suspended gauge",
        f"scrapling_workers_suspended {suspended}",
        "# HELP scrapling_workers_suspended_seconds Seconds left in the current pause.",
        "# TYPE scrapling_workers_suspended_seconds gauge",
        f"scrapling_workers_suspended_seconds {max(int(ttl), 0)}",
        "# HELP scrapling_queue_length Jobs waiting in each RQ queue.",
        "# TYPE scrapling_queue_length gauge",
    ]
    for q in QUEUES:
        lines.append(f'scrapling_queue_length{{queue="{q}"}} {await redis.llen(f"rq:queue:{q}")}')
    return "\n".join(lines) + "\n"
