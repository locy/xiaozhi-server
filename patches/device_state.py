# 語音端「最後執行狀態」持久化：讀寫 host 端 checklist-backend 的 device_state（key-value，以 Device-Id 隔離）。
# 斷線重連／容器重啟後狀態還在。container 用 network_mode: host，直接打 127.0.0.1:8010。
# 呼叫端自己處理 httpx.HTTPError（各 plugin 的錯誤文案不同）。
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

BASE = "http://127.0.0.1:8010/device-state"
TIMEOUT = httpx.Timeout(5.0, connect=3.0)
TZ = ZoneInfo("Asia/Taipei")


def device_of(conn) -> str:
    return (getattr(conn, "device_id", None) or "").strip().lower()


def now() -> datetime:
    return datetime.now(TZ)


async def get_state(device: str, key: str) -> Any:
    """查無回 None。"""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        res = await client.get(f"{BASE}/{key}", headers={"Device-Id": device})
    if res.status_code == 404:
        return None
    res.raise_for_status()
    return res.json()["value"]


async def put_state(device: str, key: str, value: Any) -> None:
    """value=None 代表清除該 key。"""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        res = await client.put(f"{BASE}/{key}", headers={"Device-Id": device}, json={"value": value})
    res.raise_for_status()
