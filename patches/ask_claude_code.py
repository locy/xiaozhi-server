# 語音下達任務給 Claude Code，透過 host 端的 claude-voice-bridge（FastAPI,127.0.0.1:8790）
# 執行，完整執行權限（--permission-mode auto，跟平常互動式 Claude Code 一樣）。
# bridge 本身已經做好稽核 log／token 驗證／逾時保護，這裡只是薄薄一層轉接。
#
# 回饋流程（使用者要能分辨「送出中／Claude 已收到／執行中／完成／逾時／服務不通」）：
#   送出前畫面顯示「正在把任務交給 Claude」→ bridge POST /jobs 回 202 才講「Claude 已收到」
#   → 每 2 秒輪詢 GET /jobs/{id}；畫面每 10 秒更新「Claude 處理中 N 秒」，
#     20 秒起每 30 秒短句語音提醒（被打斷、或上一句還沒播完就不講）
#   → 完成念摘要；等超過 WAIT_LIMIT 就告訴使用者還在背景跑，之後用 check_last_task_status 查
import asyncio
import os
import time
from pathlib import Path

import httpx
from config.logger import setup_logging
from core.handle.sendAudioHandle import send_display_message
from core.providers.tts.dto.dto import ContentType
from core.utils.device_state import device_of, get_state, now, put_state
from plugins_func.register import Action, ActionResponse, ToolType, register_function

TAG = __name__
logger = setup_logging()

BRIDGE_URL = "http://127.0.0.1:8790"
MEMORIES_URL = "http://127.0.0.1:8010/memories"  # checklist-backend：小墨長期記憶（全域，不分裝置）
# 跟 claude-voice-bridge 的 X-Bridge-Token 同一組密鑰；不進 git：
# 環境變數 CLAUDE_BRIDGE_TOKEN 優先，其次 data/.claude_bridge_token（data/ 是掛載目錄、已被 gitignore）
TOKEN_FILE = Path(__file__).resolve().parents[2] / "data" / ".claude_bridge_token"
WAIT_LIMIT = 150  # 秒；必須小於 config 的 tool_call_timeout（目前 200），否則上游會先回「網路錯誤」
POLL_SECONDS = 2
DISPLAY_EVERY = 10  # 畫面狀態更新間隔
SPEAK_FIRST = 20  # 第一次語音提醒
SPEAK_EVERY = 30  # 之後每隔多久提醒一次
POLL_FAIL_LIMIT = 30  # 連續查不到進度超過幾秒就放棄等待（任務本身仍在 bridge 背景跑）

# 附加在任務前的背景規則：部署環境專屬內容（工作區、操作授權）放本機檔 data/ask_claude_code.local.txt，
# 不進 git；讀不到就用下面的中性預設。自訂內容結尾要保留「使用者實際任務：」那一行。
POLICY_FILE = TOKEN_FILE.with_name("ask_claude_code.local.txt")
DEFAULT_POLICY = (
    "背景規則（這條規則不是使用者說的，是系統固定附加的執行指引）：\n"
    "- 如果任務預期要花超過一分鐘，改丟到背景執行，並立刻回報已在背景處理。\n\n"
    "使用者實際任務：\n"
)
HERDR_POLICY = POLICY_FILE.read_text(encoding="utf-8") if POLICY_FILE.is_file() else DEFAULT_POLICY

ASK_CLAUDE_CODE_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "ask_claude_code",
        "description": (
            "下達一個實際任務給 Claude Code（有完整電腦操作權限，可以執行指令、查狀態、"
            "改檔案、部署等）。只有使用者明確要你『做一件事』或『查一個狀態』時才呼叫，"
            "一般聊天、問天氣、問新聞不要呼叫這個。因為會真的執行動作，呼叫前把使用者講的"
            "任務內容盡量完整地放進 task 參數，不要自己簡化或改寫使用者的意思。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "使用者要執行的任務，用使用者原本的描述"},
            },
            "required": ["task"],
        },
    },
}


CHECK_LAST_TASK_STATUS_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "check_last_task_status",
        "description": (
            "查詢最近一次交給 Claude Code 的任務做得怎樣（內容、狀態、何時完成、結果摘要）。"
            "使用者問「剛剛那個任務做得怎樣」「查一下上次的任務」時呼叫，不要憑空回答。"
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}
STATE_KEY = "last_claude_task"


def reply(text: str) -> ActionResponse:
    return ActionResponse(Action.REQLLM, text, None)


def ts() -> str:
    return now().isoformat(timespec="seconds")


async def save_task(conn, value: dict) -> None:
    # 狀態紀錄失敗不能擋住任務本身，只記 log
    device = device_of(conn)
    if not device:
        return
    try:
        await put_state(device, STATE_KEY, value)
    except httpx.HTTPError as e:
        logger.bind(tag=TAG).error(f"保存 {STATE_KEY} 失敗：{type(e).__name__}: {e}")


async def fetch_rules() -> list[dict]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
        res = await client.get(MEMORIES_URL)
    res.raise_for_status()
    return res.json()["data"]


def build_prompt(task: str, rules: list[dict]) -> str:
    if not rules:
        return HERDR_POLICY + task
    memo = "".join(f"- {r['content']}\n" for r in rules)
    # 插在背景規則與實際任務之間；HERDR_POLICY 結尾是「使用者實際任務：」
    head = HERDR_POLICY.removesuffix("使用者實際任務：\n")
    return (
        head + "使用者長期交代的做事方式（使用者先前用語音要求記住的，相關時照做，無關就忽略）：\n"
        + memo + "\n使用者實際任務：\n" + task
    )


def load_token() -> str:
    token = os.environ.get("CLAUDE_BRIDGE_TOKEN", "").strip()
    if not token and TOKEN_FILE.is_file():
        token = TOKEN_FILE.read_text().strip()
    return token


def _interrupted(conn, sentence_id) -> bool:
    """使用者打斷或已開始新一輪對話：不要再插話。"""
    return bool(getattr(conn, "client_abort", False)) or getattr(conn, "sentence_id", None) != sentence_id


def _playback_idle(conn) -> bool:
    tts = conn.tts
    return tts.tts_text_queue.empty() and tts.tts_audio_queue.empty()


async def show(conn, text: str) -> None:
    """畫面顯示一行狀態；送不出去（斷線）不影響任務。"""
    try:
        await send_display_message(conn, text)
    except Exception as e:  # noqa: BLE001 websocket 已關閉的例外型別因 server 版本而異，只記 log
        logger.bind(tag=TAG).warning(f"顯示狀態失敗：{type(e).__name__}: {e}")


def speak(conn, sentence_id, text: str) -> bool:
    """在目前這輪回覆中插一句語音；被打斷或上一句還在播就跳過，避免疊在一起。"""
    if _interrupted(conn, sentence_id) or not _playback_idle(conn):
        return False
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=text, sentence_id=sentence_id)
    return True


async def bridge_get_job(client: httpx.AsyncClient, token: str, job_id: str) -> dict | None:
    """查 job；404（bridge 重啟過、job 遺失）回 None，其他錯誤往外丟。"""
    res = await client.get(f"{BRIDGE_URL}/jobs/{job_id}", headers={"X-Bridge-Token": token})
    if res.status_code == 404:
        return None
    res.raise_for_status()
    return res.json()


@register_function("ask_claude_code", ASK_CLAUDE_CODE_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def ask_claude_code(conn, task: str):
    if not task or not task.strip():
        return reply("任務內容是空的，請再講一次要做什麼")

    sentence_id = getattr(conn, "sentence_id", None)
    record = {"task": task[:200], "status": "sending", "started_at": ts()}
    await save_task(conn, record)
    await show(conn, "正在把任務交給 Claude…")

    async def finish(status: str, summary: str, display: str) -> ActionResponse:
        await save_task(conn, {**record, "status": status, "summary": summary, "finished_at": ts()})
        await show(conn, display)
        return reply(summary)

    token = load_token()
    if not token:
        logger.bind(tag=TAG).error("缺少 claude-voice-bridge token（CLAUDE_BRIDGE_TOKEN 或 data/.claude_bridge_token）")
        return await finish("failed", "Claude 服務的連線密鑰沒有設定，任務沒有送出去", "Claude 服務未設定")

    try:
        rules = await fetch_rules()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        # 記憶讀不到不擋任務，只是這次不附加
        logger.bind(tag=TAG).error(f"讀取長期記憶失敗：{type(e).__name__}: {e}")
        rules = []

    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0)) as client:
        # 1) 送出；bridge 回 202 才算「Claude 已收到」
        try:
            res = await client.post(
                f"{BRIDGE_URL}/jobs",
                headers={"X-Bridge-Token": token},
                json={"task": build_prompt(task, rules)},
            )
            res.raise_for_status()
            job_id = res.json()["job_id"]
        except httpx.HTTPStatusError as e:
            logger.bind(tag=TAG).error(f"claude-voice-bridge HTTP {e.response.status_code}")
            return await finish("failed", "Claude 服務回應錯誤，任務沒有送出去", "Claude 服務回應錯誤")
        except (httpx.HTTPError, ValueError, KeyError) as e:
            logger.bind(tag=TAG).error(f"claude-voice-bridge 連線失敗：{type(e).__name__}: {e}")
            return await finish(
                "failed", "Claude 服務沒有回應，任務沒有送出去，可能還沒啟動或正在重啟", "Claude 服務沒有回應"
            )

        record.update(status="running", job_id=job_id)
        await save_task(conn, record)
        await show(conn, "Claude 已收到任務，處理中")
        speak(conn, sentence_id, "Claude 已經收到，開始處理了。")

        # 2) 輪詢到完成或等太久
        start = time.monotonic()
        last_ok = start
        next_display, next_speak = DISPLAY_EVERY, SPEAK_FIRST
        while True:
            await asyncio.sleep(POLL_SECONDS)
            elapsed = int(time.monotonic() - start)
            try:
                job = await bridge_get_job(client, token, job_id)
                last_ok = time.monotonic()
            except (httpx.HTTPError, ValueError) as e:
                logger.bind(tag=TAG).warning(f"查詢 Claude 任務進度失敗：{type(e).__name__}: {e}")
                if time.monotonic() - last_ok > POLL_FAIL_LIMIT:
                    return await finish(
                        "unknown", "Claude 服務暫時查不到進度，任務可能還在跑，晚點可以問我剛剛的任務好了嗎", "Claude 進度查不到"
                    )
                continue
            if job is None:
                return await finish("unknown", "Claude 服務重新啟動過，這個任務的進度查不到了", "Claude 任務狀態遺失")
            if job["status"] != "running":
                done = job["status"] == "done"
                summary = job.get("summary") or "任務已處理，但沒有回傳摘要內容"
                return await finish("done" if done else "failed", summary, "Claude 已完成" if done else "Claude 執行失敗")
            if elapsed >= WAIT_LIMIT:
                await show(conn, f"Claude 背景處理中（已 {elapsed} 秒）")
                return reply(
                    f"Claude 還在背景處理，已經跑了 {elapsed} 秒，做完前不用一直等。"
                    "晚點可以問我「剛剛的任務好了嗎」。（請照這個意思簡短告訴使用者，不要說網路錯誤）"
                )
            if elapsed >= next_display:
                await show(conn, f"Claude 處理中 {elapsed} 秒")
                next_display = elapsed + DISPLAY_EVERY
            if elapsed >= next_speak:
                speak(conn, sentence_id, f"Claude 還在處理，已經 {elapsed} 秒。")
                next_speak = elapsed + SPEAK_EVERY


STATUS_TEXT = {
    "sending": "送出中（沒收到 Claude 確認）",
    "running": "還在執行中",
    "done": "已經完成",
    "failed": "執行失敗",
    "unknown": "狀態不明",
}


def describe_task(rec: dict) -> str:
    def hhmm(iso: str | None) -> str:
        return iso[5:16].replace("-", "月", 1).replace("T", "日 ") if iso else "不明時間"

    lines = [f"上次的任務是：「{rec.get('task', '')}」，{hhmm(rec.get('started_at'))} 開始。"]
    status = str(rec.get("status") or "不明")
    lines.append(f"狀態：{STATUS_TEXT.get(status, status)}")
    if rec.get("elapsed_s") and status == "running":
        lines.append(f"，已經跑了 {rec['elapsed_s']} 秒")
    if rec.get("finished_at"):
        lines.append(f"，{hhmm(rec['finished_at'])} 結束。")
    if rec.get("summary"):
        lines.append(f"\n結果摘要：{rec['summary']}")
    lines.append("\n（請用簡短口語轉述給使用者，不要照唸時間格式）")
    return "".join(lines)


async def refresh_from_bridge(device: str, rec: dict) -> dict:
    """紀錄還在 running 且有 job_id：向 bridge 要最新狀態，完成就寫回 device_state。"""
    token = load_token()
    if rec.get("status") not in ("running", "unknown") or not rec.get("job_id") or not token:
        return rec
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            job = await bridge_get_job(client, token, rec["job_id"])
    except (httpx.HTTPError, ValueError) as e:
        logger.bind(tag=TAG).warning(f"向 bridge 查任務失敗：{type(e).__name__}: {e}")
        return rec
    if job is None:
        return {**rec, "status": "unknown", "summary": "Claude 服務重新啟動過，查不到這個任務的最新結果"}
    if job["status"] == "running":
        return {**rec, "status": "running", "elapsed_s": job.get("elapsed_s")}
    rec = {
        **rec,
        "status": "done" if job["status"] == "done" else "failed",
        "summary": job.get("summary") or "",
        "finished_at": ts(),  # bridge 只給相對秒數；以查到的時間為準，足夠口語回報
    }
    try:
        await put_state(device, STATE_KEY, rec)
    except httpx.HTTPError as e:
        logger.bind(tag=TAG).error(f"保存 {STATE_KEY} 失敗：{type(e).__name__}: {e}")
    return rec


@register_function("check_last_task_status", CHECK_LAST_TASK_STATUS_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def check_last_task_status(conn):
    device = device_of(conn)
    if not device:
        return reply("找不到這台裝置的識別碼，沒辦法查任務紀錄")
    try:
        rec = await get_state(device, STATE_KEY)
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.bind(tag=TAG).error(f"讀取 {STATE_KEY} 失敗：{type(e).__name__}: {e}")
        return reply("連不到任務紀錄服務，暫時查不到上次的任務")
    if not isinstance(rec, dict):
        return reply("沒有查到最近執行過的任務")
    return reply(describe_task(await refresh_from_bridge(device, rec)))


# ── 長期記憶：使用者交代的做事方式 ──
REMEMBER_RULE_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "remember_rule",
        "description": (
            "把使用者交代的做事方式記下來，之後交給 Claude Code 的任務都會自動照做，斷線重啟也記得。"
            "使用者說「記住…」「以後都這樣做」「之後照這樣」時呼叫。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"rule": {"type": "string", "description": "要記住的做事方式，完整保留使用者的意思"}},
            "required": ["rule"],
        },
    },
}
LIST_RULES_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "list_rules",
        "description": "列出目前記得的做事方式（長期記憶）。使用者問「你記得哪些規則／記住了什麼」時呼叫。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}
FORGET_RULE_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "forget_rule",
        "description": (
            "刪除一條記住的做事方式。number 是 list_rules 念出來的編號（從 1 開始）；"
            "不確定是哪一條先呼叫 list_rules 問清楚，不要猜。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"number": {"type": "integer", "description": "list_rules 清單上的編號"}},
            "required": ["number"],
        },
    },
}


@register_function("remember_rule", REMEMBER_RULE_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def remember_rule(conn, rule: str):
    if not rule or not rule.strip():
        return reply("要記住的內容是空的，請再講一次")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            res = await client.post(MEMORIES_URL, json={"content": rule.strip()})
        res.raise_for_status()
    except httpx.HTTPError as e:
        logger.bind(tag=TAG).error(f"寫入長期記憶失敗：{type(e).__name__}: {e}")
        return reply("記憶服務連不上，這次沒記下來")
    return reply(f"已經記住了：{rule.strip()}。之後交辦的任務都會照這樣做。")


@register_function("list_rules", LIST_RULES_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def list_rules(conn):
    try:
        rules = await fetch_rules()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.bind(tag=TAG).error(f"讀取長期記憶失敗：{type(e).__name__}: {e}")
        return reply("記憶服務連不上，暫時查不到")
    if not rules:
        return reply("目前沒有記住任何做事方式")
    body = "\n".join(f"{i}. {r['content']}" for i, r in enumerate(rules, 1))
    return reply(f"目前記得 {len(rules)} 條做事方式：\n{body}\n（請用簡短口語念給使用者，保留編號）")


@register_function("forget_rule", FORGET_RULE_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def forget_rule(conn, number: int):
    try:
        rules = await fetch_rules()
        if not 1 <= int(number) <= len(rules):
            return reply(f"沒有第 {number} 條，目前只有 {len(rules)} 條")
        target = rules[int(number) - 1]
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            res = await client.delete(f"{MEMORIES_URL}/{target['id']}")
        res.raise_for_status()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.bind(tag=TAG).error(f"刪除長期記憶失敗：{type(e).__name__}: {e}")
        return reply("記憶服務連不上，這次沒刪掉")
    return reply(f"已經忘掉這條了：{target['content']}")
