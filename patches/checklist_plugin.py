# 語音新增／查詢待辦，寫進 host 端 checklist-backend（FastAPI，:8010），
# 跟 Metalio 韌體 Daily checklist App 讀的是同一份資料（以 Device-Id 隔離）。
# container 用 network_mode: host，直接打 127.0.0.1:8010。
from datetime import datetime, timedelta

import httpx
from config.logger import setup_logging
from core.utils.device_state import device_of, get_state, now, put_state
from plugins_func.register import Action, ActionResponse, ToolType, register_function

TAG = __name__
logger = setup_logging()

BACKEND = "http://127.0.0.1:8010/checklist/items"
TIMEOUT = httpx.Timeout(10.0, connect=3.0)
LIST_LIMIT = 10  # 語音唸太多筆沒意義
DELETE_CONFIRM_TTL = 120  # 秒；刪除第一次呼叫只複述，同一筆在這段時間內再呼叫 confirm=true 才真的刪

ADD_TODO_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "add_todo",
        "description": (
            "新增一筆待辦事項／備忘到使用者的待辦清單（會顯示在電子紙的每日清單上）。"
            "使用者說「提醒我…」「記一下…」「幫我加待辦…」時呼叫。"
            "使用者講「明天」「下週一」這類相對日期時，依上下文的今天日期換算成 YYYY-MM-DD；"
            "沒講日期或時間就不要帶。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "待辦內容，簡短一句，例如「買牛奶」"},
                "plan_date": {"type": "string", "description": "日期，格式 YYYY-MM-DD，可省略"},
                "plan_time": {"type": "string", "description": "時間，24 小時制 HH:MM，可省略"},
            },
            "required": ["title"],
        },
    },
}

LIST_TODOS_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "list_todos",
        "description": "查詢使用者目前的待辦清單。使用者問「我有什麼待辦」「今天要做什麼」時呼叫。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


COMPLETE_TODO_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "complete_todo",
        "description": (
            "把使用者的一筆待辦標記為完成。使用者說「買牛奶做完了」「完成第一項」時呼叫。"
            "說第幾項時，依剛才 list_todos 唸的編號換成該項的標題再帶入；不知道標題就先呼叫 list_todos。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "待辦的標題或其中一段關鍵字，例如「買牛奶」"},
            },
            "required": ["title"],
        },
    },
}

DELETE_TODO_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "delete_todo",
        "description": (
            "刪除使用者的一筆待辦（不可復原）。分兩步："
            "第一次呼叫不帶 confirm，只會找出那一筆並回傳內容，你要把完整內容唸給使用者並問「確定要刪除嗎」；"
            "使用者明確說確定／要刪之後，才用同一個 title 加 confirm=true 再呼叫一次真的刪除。"
            "使用者沒有明確同意就不可以帶 confirm=true。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "待辦的標題或其中一段關鍵字"},
                "confirm": {"type": "boolean", "description": "使用者已明確確認要刪除時才填 true"},
            },
            "required": ["title"],
        },
    },
}


def reply(text: str) -> ActionResponse:
    return ActionResponse(Action.REQLLM, text, None)


def describe(item: dict) -> str:
    when = " ".join(x for x in (item.get("planDate"), item.get("planTime")) if x)
    return f"{item.get('title', '')}" + (f"（{when}）" if when else "")


def build_report(items: list[dict]) -> str:
    pending = [i for i in items if i.get("status") != "done"]
    done = len(items) - len(pending)
    if not items:
        return "待辦清單目前是空的"
    lines = [f"共有 {len(pending)} 項未完成、{done} 項已完成。"]
    if pending:
        lines.append("未完成：")
        lines += [f"{n}. {describe(i)}" for n, i in enumerate(pending[:LIST_LIMIT], 1)]
        if len(pending) > LIST_LIMIT:
            lines.append(f"還有 {len(pending) - LIST_LIMIT} 項沒列出")
    return "\n".join(lines)


def http_error_text(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        try:
            msg = e.response.json().get("msg")
        except ValueError:
            msg = None
        logger.bind(tag=TAG).error(f"checklist-backend HTTP {e.response.status_code} {msg}")
        return f"待辦服務回應錯誤：{msg}" if msg else "待辦服務回應錯誤，暫時沒辦法處理"
    logger.bind(tag=TAG).error(f"checklist-backend 連線失敗：{type(e).__name__}: {e}")
    return "連不到待辦服務，可能還沒啟動或正在重啟"


@register_function("add_todo", ADD_TODO_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def add_todo(conn, title: str, plan_date: str | None = None, plan_time: str | None = None):
    device = device_of(conn)
    if not device:
        return reply("找不到這台裝置的識別碼，沒辦法新增待辦")
    if not title or not title.strip():
        return reply("待辦內容是空的，請再講一次要記什麼")

    body = {"device_id": device, "title": title.strip()}
    if plan_date:
        body["planDate"] = plan_date
    if plan_time:
        body["planTime"] = plan_time
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            res = await client.post(BACKEND, json=body)
        res.raise_for_status()
        item = res.json()["data"]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return reply(http_error_text(e))
    return reply(f"已新增待辦：{describe(item)}。下次打開待辦清單或重新整理後就會看到")


@register_function("list_todos", LIST_TODOS_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def list_todos(conn):
    device = device_of(conn)
    if not device:
        return reply("找不到這台裝置的識別碼，沒辦法查待辦")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            res = await client.get(BACKEND, headers={"Device-Id": device})
        res.raise_for_status()
        items = res.json()["data"]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return reply(http_error_text(e))
    return reply(build_report(items))


def match_items(items: list[dict], query: str) -> list[dict]:
    """完全比對優先，找不到才用包含比對（雙向：關鍵字在標題內，或標題在使用者講的話內）。"""
    q = query.strip().casefold()
    if not q:
        return []
    exact = [i for i in items if i.get("title", "").strip().casefold() == q]
    if exact:
        return exact
    return [i for i in items if q in (t := i.get("title", "").strip().casefold()) or (t and t in q)]


def ambiguous_text(query: str, hits: list[dict]) -> str:
    names = "、".join(f"「{describe(i)}」" for i in hits[:LIST_LIMIT])
    return f"有 {len(hits)} 筆跟「{query}」相符：{names}。請問是哪一筆？可以講更完整的內容再試一次"


async def fetch_items(device: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        res = await client.get(BACKEND, headers={"Device-Id": device})
    res.raise_for_status()
    return res.json()["data"]


async def find_one(device: str, title: str, pending_only: bool) -> tuple[dict | None, str]:
    """回傳 (唯一那一筆, "") 或 (None, 要回給使用者的話)。"""
    items = await fetch_items(device)
    if pending_only:
        items = [i for i in items if i.get("status") != "done"]
    hits = match_items(items, title)
    if not hits:
        kind = "未完成的待辦" if pending_only else "待辦"
        return None, f"找不到叫做「{title}」的{kind}"
    if len(hits) > 1:
        return None, ambiguous_text(title, hits)
    return hits[0], ""


@register_function("complete_todo", COMPLETE_TODO_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def complete_todo(conn, title: str):
    device = device_of(conn)
    if not device:
        return reply("找不到這台裝置的識別碼，沒辦法更新待辦")
    if not title or not title.strip():
        return reply("沒聽清楚要完成哪一筆待辦，請再講一次")
    title = title.strip()
    try:
        item, msg = await find_one(device, title, pending_only=True)
        if item is None:
            return reply(msg)
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            res = await client.post(f"{BACKEND}/{item['id']}/complete", headers={"Device-Id": device})
        res.raise_for_status()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return reply(http_error_text(e))
    return reply(f"已把「{describe(item)}」標記為完成。電子紙清單重新整理後就會更新")


@register_function("delete_todo", DELETE_TODO_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def delete_todo(conn, title: str, confirm: bool = False):
    device = device_of(conn)
    if not device:
        return reply("找不到這台裝置的識別碼，沒辦法刪除待辦")
    if not title or not title.strip():
        return reply("沒聽清楚要刪除哪一筆待辦，請再講一次")
    title = title.strip()
    try:
        item, msg = await find_one(device, title, pending_only=False)
        if item is None:
            return reply(msg)
        # 確認狀態存 device_state（斷線重連仍有效）；LLM 若第一次就帶 confirm=true 仍只會複述，不會直接刪
        pending = await get_state(device, "pending_delete")
        confirmed = (
            confirm
            and isinstance(pending, dict)
            and pending.get("item_id") == item["id"]
            and now() <= datetime.fromisoformat(pending["expires_at"])
        )
        if not confirmed:
            expires = (now() + timedelta(seconds=DELETE_CONFIRM_TTL)).isoformat(timespec="seconds")
            await put_state(device, "pending_delete", {"item_id": item["id"], "expires_at": expires})
            status = "已完成" if item.get("status") == "done" else "未完成"
            return reply(
                f"找到這一筆待辦：「{describe(item)}」（{status}）。這是刪除操作，刪掉就救不回來。"
                f"請先唸出完整內容問使用者「確定要刪除『{item.get('title', '')}』嗎？」，"
                "使用者明確同意後再用同樣的 title 加 confirm=true 呼叫一次才會真的刪除"
            )
        await put_state(device, "pending_delete", None)
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            res = await client.delete(f"{BACKEND}/{item['id']}", headers={"Device-Id": device})
        res.raise_for_status()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return reply(http_error_text(e))
    return reply(f"已刪除待辦「{describe(item)}」。電子紙清單重新整理後就會更新")
