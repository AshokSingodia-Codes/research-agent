"""Test-only file-backed fakeredis bridge for cross-process chaos SIGKILL tests."""

import json
import os
import time
from pathlib import Path
from typing import Any

import fakeredis

CHAOS_SNAPSHOT_FILE = Path(".chaos_fake_redis.json")


def load_chaos_fake_redis(client: Any | None = None) -> Any:
    c = client or fakeredis.FakeRedis(decode_responses=True)
    if not CHAOS_SNAPSHOT_FILE.exists():
        return c
    try:
        data = json.loads(CHAOS_SNAPSHOT_FILE.read_text(encoding="utf-8"))
        for k, (t, val) in data.items():
            if t == "string":
                c.set(k, val)
            elif t == "set":
                c.delete(k)
                for item in val:
                    c.sadd(k, item)
            elif t == "list":
                c.delete(k)
                for item in val:
                    c.rpush(k, item)
    except Exception:
        pass
    return c


def sync_chaos_fake_redis(client: Any) -> None:
    data: dict[str, Any] = {}
    for k in client.keys():
        t = client.type(k)
        if t == "string":
            val = client.get(k)
            if not isinstance(val, (bytes, bytearray)):
                data[k] = ("string", val)
        elif t == "set":
            data[k] = ("set", list(client.smembers(k)))
        elif t == "list":
            data[k] = ("list", client.lrange(k, 0, -1))
    tmp = CHAOS_SNAPSHOT_FILE.with_suffix(f".tmp_{os.getpid()}_{time.time_ns()}")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    for _ in range(5):
        try:
            tmp.replace(CHAOS_SNAPSHOT_FILE)
            return
        except OSError:
            time.sleep(0.01)
    try:
        CHAOS_SNAPSHOT_FILE.write_text(json.dumps(data), encoding="utf-8")
    finally:
        tmp.unlink(missing_ok=True)
