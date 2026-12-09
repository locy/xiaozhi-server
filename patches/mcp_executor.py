"""设备端MCP工具执行器"""

import asyncio
import contextlib
import json
import sqlite3
import time
import uuid
from typing import Dict, Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from ..base import ToolType, ToolDefinition, ToolExecutor
from plugins_func.register import Action, ActionResponse
from .mcp_handler import call_mcp_tool
from core.utils.trad_convert import to_traditional
from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
from core.utils import reader_progress as rp
from core.utils.book_id import book_id as make_book_id
from core.utils.library_source import TOOL as LIBRARY_TOOL, sentence_offset

# 【本地 patch】電子書朗讀：裝置回傳的書頁原文直接交 TTS 逐字念，不經 LLM 轉述／摘要。
# 舊書庫可能是簡體書，先轉繁體（s2twp）再念。
DIRECT_TTS_TOOLS = {"self.reader.read_page"}
OPEN_BOOK_TOOL = "self.reader.open_book"

# 【本地 patch】連續朗讀（read_page mode=chapter）：一頁播完才翻下一頁，裝置進度永遠等於正在念的頁。
# ponytail: 「播完」用三個佇列連續空 IDLE_SECONDS 判定；TTS 首包延遲超過這個值會提早翻一頁（仍依序念，不漏字）
CHAPTER_POLL_SECONDS = 0.2
CHAPTER_IDLE_SECONDS = 1.5
CHAPTER_MAX_PAGES = 200  # 保險絲：章名偵測失效（無目錄的書）時最多連念這麼多頁
# 翻頁沒回應（2026-12-09 實機：read_page next 等滿 30 秒逾時，連續朗讀靜默停住）：每次最多等這麼久，
# 逾時先用 stay 確認裝置到底翻了沒，沒翻就再翻一次；還是不行就念提示語結束
PAGE_TIMEOUT = 15
PAGE_STUCK_MSG = "翻頁沒有回應，請再說繼續念。"
# 【本地 patch】library_plugin 掛上 (能否串流(conn), 轉派(conn, book_id, chapter))：串流裝置上 read_page 續聽／整章念
# 改走 play_book，同一句話不論 LLM 選哪支工具結果一致。None＝不轉派（沒有書庫插件時）
STREAM_HANDOFF = None

# 【本地 patch】續聽（P0）：進度存 server（data/ 是 docker volume），key＝書 id（只依 .ebook 書名＋章名），不分裝置。
# 每句開始播放時（sendAudioHandle 送 sentence_start）記「最後一個開始念的句子」；「繼續念」先念章名、停 0.5 秒、重念中斷那句。
STORE = rp.ProgressStore("data/library.db")
PAUSE_SECONDS = 0.5
AUTO_RESUME_IDLE_SECONDS = 3.0  # chapter 朗讀被打斷後，對話結束且這麼久沒新輸入就自動接續
AUTO_RESUME_MAX_WAIT = 180.0    # 打斷後這麼久都沒等到「對話結束」就放棄自動接續
# ponytail: 書庫→裝置找句子靠逐頁翻（每頁一次 MCP 往返），超過頁數／秒數就退章首；韌體支援章內搜尋再換掉
SEARCH_MAX_PAGES = 40
SEARCH_SECONDS = 10.0
SEARCH_MIN_CHARS = 6  # 太短的句子（「好。」）容易撞到別處，直接退章首
# ponytail: (書名, 章數) → 書 id 的行程內快取，免得每頁都傳全部章名；同名同章數的兩本書會撞，真遇到再改成每次比對章名 hash
_BOOK_IDS: Dict[tuple, Optional[str]] = {}  # None＝裝置給不出目錄（負快取），重啟才重試


def _parse_page(result: Any) -> Dict[str, Any]:
    """read_page 新版回 JSON；舊韌體回純文字時當單頁、不連續。"""
    if isinstance(result, str):
        try:
            data = json.loads(result)
        except ValueError:
            data = None
        if isinstance(data, dict) and "text" in data:
            return {
                "text": str(data.get("text") or ""),
                "chapter_end": bool(data.get("chapter_end", True)),
                "book_end": bool(data.get("book_end", False)),
                # 續聽欄位（2.0.119 起）；舊韌體沒有就不記進度
                "anchor": str(data.get("anchor") or ""),
                "book_title": str(data.get("book_title") or ""),
                "toc_n": int(data.get("toc_n") or 0),
                "chapter": str(data.get("chapter") or ""),
                "chapter_index": int(data.get("chapter_index", -1)),
                "toc": data.get("toc"),
            }
    return {
        "text": str(result), "chapter_end": True, "book_end": False, "anchor": "", "book_title": "",
        "toc_n": 0, "chapter": "", "chapter_index": -1, "toc": None,
    }


async def _read(conn, tool_name: str, timeout: int = 30, **args) -> Dict[str, Any]:
    if tool_name == LIBRARY_TOOL:
        return await asyncio.to_thread(conn.reader_source.read, **args)
    return _parse_page(await call_mcp_tool(conn, conn.mcp_client, tool_name, json.dumps(args), timeout=timeout))


class PageStuck(Exception):
    """翻頁重試後裝置仍沒回應。"""


async def _next_page(conn, tool_name: str) -> Optional[Dict[str, Any]]:
    """chapter 模式翻下一頁；逾時就用 stay 看裝置翻了沒（翻了就用那頁），沒翻再翻一次。
    連線已斷回 None；兩次都失敗丟 PageStuck。"""
    if tool_name == LIBRARY_TOOL:
        return await _read(conn, tool_name, direction="next", mode="chapter")
    log = conn.logger.bind(tag=__name__)
    last_anchor = getattr(conn, "reader_page_anchor", "")
    last_index = getattr(conn, "reader_page_index", -1)
    for attempt in range(2):
        try:
            return await _read(conn, tool_name, PAGE_TIMEOUT, direction="next", mode="chapter")
        except (TimeoutError, asyncio.TimeoutError):
            if _closed(conn):
                return None
            log.warning(f"翻頁逾時（第 {attempt + 1} 次），確認裝置位置")
        try:
            page = await _read(conn, tool_name, PAGE_TIMEOUT, direction="stay", mode="chapter")
        except (TimeoutError, asyncio.TimeoutError):
            if _closed(conn):
                return None
            continue
        if page["anchor"] and last_anchor and page["anchor"] != last_anchor:
            if last_index >= 0 and page["chapter_index"] != last_index:
                # 裝置其實已翻進下一章：照 chapter 模式語意當章末（不念新章）
                return {**page, "text": "", "chapter_end": True, "book_end": False}
            return page
    raise PageStuck()


def _library_book_id(conn, title: str, toc_n: int) -> Optional[str]:
    """用（書名, 章數）查 server 書庫；books.id 與裝置目錄算出的書 id 同演算法。查不到或不唯一回 None。"""
    if not title or not toc_n:
        return None
    try:
        with contextlib.closing(sqlite3.connect(STORE.path, timeout=5)) as db:
            rows = db.execute("SELECT id FROM books WHERE title=? AND chapter_count=? LIMIT 2", (title, toc_n)).fetchall()
    except sqlite3.Error as e:
        conn.logger.bind(tag=__name__).warning(f"書庫查詢失敗，改向裝置要目錄: {e}")
        return None
    return rows[0][0] if len(rows) == 1 else None


async def _identify(conn, tool_name: str, page: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """算書 id：先查 server 書庫，查不到才向裝置要全部章名（toc=true）。舊韌體或目錄拿不到回 None。"""
    if tool_name == LIBRARY_TOOL:
        return {"book_id": conn.reader_source.book["id"], "book_title": page["book_title"]}
    if not page["anchor"] or not (page["book_title"] or page["toc_n"]):
        return None
    key = (page["book_title"], page["toc_n"])
    if key not in _BOOK_IDS:
        book_id = _library_book_id(conn, *key)
        if book_id is None:
            try:
                toc = (await _read(conn, tool_name, direction="stay", toc=True))["toc"]
            except (TimeoutError, asyncio.TimeoutError) as e:
                # 長篇書目錄超過裝置 WebSocket 單 frame 上限（65535）會被裝置丟掉
                conn.logger.bind(tag=__name__).warning(f"裝置目錄逾時，《{key[0]}》（{key[1]} 章）不記續聽進度: {e}")
                _BOOK_IDS[key] = None
                return None
            if not isinstance(toc, list):
                return None
            book_id = make_book_id(page["book_title"], [str(t) for t in toc])
        _BOOK_IDS[key] = book_id
    if _BOOK_IDS[key] is None:
        return None
    return {"book_id": _BOOK_IDS[key], "book_title": page["book_title"]}


def _track_page(conn, page: Dict[str, Any], text: str, skip_base: int = 0) -> str:
    """登記要念的文字供進度對齊，回傳實際要念的（繁體）文字。"""
    tracker = getattr(conn, "reader_tracker", None)
    book = getattr(conn, "reader_book", None)
    conn.reader_chapter = page.get("chapter") or ""  # 跨章提示要念「哪一章念完了」
    conn.reader_page_anchor = page.get("anchor") or ""  # 翻頁逾時時判斷裝置翻了沒
    conn.reader_page_index = page.get("chapter_index", -1)
    if tracker is None:
        return to_traditional(text)
    if book and page["anchor"]:
        base = {**book, "chapter": page["chapter"], "chapter_index": page["chapter_index"], "anchor": page["anchor"]}
        return tracker.add_page(text, base, skip_base, to_traditional)
    spoken = to_traditional(text)
    tracker.add_text(spoken)
    return spoken


def reader_mark(conn, text: Optional[str]) -> None:
    """sendAudioHandle 在 TTS 片段開始播放時呼叫：落在朗讀句子上就寫進度。"""
    tracker = getattr(conn, "reader_tracker", None)
    if tracker is None or not text or _closed(conn):
        return  # 斷線後 TTS 佇列還在吐字，裝置沒聽到，不能記進度
    rec = tracker.on_segment(text)
    if not rec:
        return
    # ponytail: 在事件迴圈裡同步寫 SQLite（一句一筆、毫秒級）；變慢再丟 to_thread
    try:
        STORE.put(rec["book_id"], rec)
    except (sqlite3.Error, OSError, ValueError) as e:
        conn.logger.bind(tag=__name__).warning(f"朗讀進度寫入失敗（不影響朗讀）: {e}")


def _mark_chapter_start(conn, page: Dict[str, Any]) -> None:
    """念完一章、裝置已翻進下一章（chapter 模式回空字）：進度改指新章第一頁，
    否則續聽會 seek 回上一章最後一句、念完又停在章末（2026-12-09 實機卡在第三章）。"""
    book = getattr(conn, "reader_book", None)
    if not book or not page.get("anchor"):
        return
    rec = {**book, "chapter": page["chapter"], "chapter_index": page["chapter_index"],
           "anchor": page["anchor"], "skip": 0, "sentence": ""}
    try:
        STORE.put(book["book_id"], rec)
    except (sqlite3.Error, OSError, ValueError) as e:
        conn.logger.bind(tag=__name__).warning(f"章首進度寫入失敗: {e}")


def _load_progress(conn, book_id: str) -> Optional[dict]:
    try:
        return STORE.get(book_id)
    except sqlite3.Error as e:
        conn.logger.bind(tag=__name__).warning(f"朗讀進度讀取失敗，改從目前頁念: {e}")
        return None


async def _resume_page(conn, tool_name: str, page: Dict[str, Any]):
    """依 server 進度定位：seek 到記錄的頁首、跳過 skip 個非空白字。回傳 (page, 要念的文字, skip_base)。"""
    if tool_name == LIBRARY_TOOL:
        page = await asyncio.to_thread(conn.reader_source.start, resume=True)
        return page, page["text"], 0
    rec = _load_progress(conn, conn.reader_book["book_id"])
    if not rec or not rec.get("anchor"):
        return page, page["text"], 0
    if rec["anchor"].startswith("l1/"):
        # 書庫錨點不能傳給韌體：至少定位同章，不誤用原始段落序號。
        anchor = f"s{max(0, int(rec.get('chapter_index', 0)))}/0/0/1"
        page = await _read(conn, tool_name, direction="stay", seek=anchor)
        return await _find_sentence(conn, tool_name, page, rec)
    if rec["anchor"] != page["anchor"]:
        page = await _read(conn, tool_name, direction="stay", seek=rec["anchor"])
        if page["anchor"] != rec["anchor"]:
            conn.logger.bind(tag=__name__).warning("續聽定位失敗（書可能改過），改從目前頁念")
            return page, page["text"], 0
    skip = int(rec.get("skip") or 0)
    text = page["text"]
    idx = rp.skip_nonspace(text, skip)
    if skip and idx >= len(text) and not page["book_end"]:
        # 別台裝置頁面較小：句子在下一頁
        skip -= rp.nonspace_count(text)
        page = await _read(conn, tool_name, direction="next", mode="page")
        text = page["text"]
        idx = rp.skip_nonspace(text, skip)
    return page, text[idx:], skip


async def _find_sentence(conn, tool_name: str, first: Dict[str, Any], rec: dict):
    """裝置已在章首：逐頁往後比對進度句的句首。回傳同 _resume_page；找不到就退回章首。"""
    sentence = rec.get("sentence") or ""
    index = rec.get("chapter_index", 0)
    if rp.nonspace_count(sentence) < SEARCH_MIN_CHARS or first.get("chapter_index") != index:
        return first, first["text"], 0
    page, prev, moved = first, None, False
    deadline = time.monotonic() + SEARCH_SECONDS
    try:
        for _ in range(SEARCH_MAX_PAGES):
            # 句子可能跨頁：接上一頁一起比，命中點在上一頁就跳回上一頁
            head = prev["text"] if prev else ""
            pos = sentence_offset(head + page["text"], sentence, to_traditional)
            if pos is not None:
                if prev and pos < len(head):
                    page = await _read(conn, tool_name, direction="stay", seek=prev["anchor"])
                else:
                    pos -= len(head)
                return page, page["text"][pos:], rp.nonspace_count(page["text"][:pos])
            if page["book_end"] or time.monotonic() >= deadline:
                break
            prev, moved = page, True
            page = await _read(conn, tool_name, direction="next", mode="page")
            if page["chapter_index"] != index:
                break
    except (TimeoutError, asyncio.TimeoutError, RuntimeError) as e:
        conn.logger.bind(tag=__name__).warning(f"續聽找句子失敗，改從章首念: {e}")
    if moved:
        first = await _read(conn, tool_name, direction="stay", seek=first["anchor"])
    return first, first["text"], 0


def _queue_title(conn, title: str) -> None:
    """先念章名，再插 0.5 秒靜音（FILE 會先把前面的文字送出合成，順序不亂）。"""
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=to_traditional(title) + "。")
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.MIDDLE,
            content_type=ContentType.FILE,
            content_file=rp.silence_wav(PAUSE_SECONDS),
        )
    )
    conn.reader_tracker.add_text(title)


async def _prepare_reading(conn, tool_name: str, page: Dict[str, Any], resume: bool):
    """新的一次朗讀：換新 tracker、算書 id；resume 時定位並排入章名＋停頓。回傳 (page, 要念的文字)。"""
    conn.reader_tracker = rp.Tracker()
    conn.reader_book = await _identify(conn, tool_name, page)
    text, skip_base = page["text"], 0
    if resume and conn.reader_book:
        page, text, skip_base = await _resume_page(conn, tool_name, page)
        # 從章首開始時正文第一行就是章名，只念一次
        if page["chapter"] and text and not rp.starts_with_title(text, page["chapter"]):
            _queue_title(conn, page["chapter"])
    spoken = _track_page(conn, page, text, skip_base) if text else ""
    return page, spoken or to_traditional(page["text"]) or "這一頁沒有可以念的文字。"


def _continues(mode: Optional[str], page: Dict[str, Any]) -> bool:
    return mode == "chapter" and bool(page["text"]) and not (page["chapter_end"] or page["book_end"])


def _start_chapter_loop(conn, tool_name: str) -> None:
    # 本輪 LAST 不送 stop（沿用通話模式旗標），裝置保持說話狀態直到章末或打斷
    prev = getattr(conn, "chapter_task", None)
    if prev and not prev.done():
        prev.cancel()
    conn.calling = True
    conn.chapter_task = asyncio.ensure_future(
        chapter_loop(conn, tool_name, conn.sentence_id, conn.client_is_speaking)
    )


def _last_user_text(conn) -> str:
    for m in reversed(getattr(conn.dialogue, "dialogue", [])):
        if m.role == "user":
            return str(m.content or "")
    return ""


async def _auto_resume(conn, tool_name: str, interrupted_sid: str) -> str:
    """chapter 朗讀被 PTT 打斷：等這輪對話結束、AUTO_RESUME_IDLE_SECONDS 秒沒有新輸入就接續；
    說過暫停類的話、只按鍵沒說話（沒有新一輪）、或已開始別的朗讀就不接。回傳結果（測試／log 用）。"""
    tracker = getattr(conn, "reader_tracker", None)
    started = time.monotonic()
    quiet_since: Optional[float] = None
    quiet_sid = None
    while time.monotonic() - started < AUTO_RESUME_MAX_WAIT:
        await asyncio.sleep(CHAPTER_POLL_SECONDS)
        if conn.stop_event.is_set() or getattr(conn, "reader_tracker", None) is not tracker:
            return "superseded"
        if conn.sentence_id == interrupted_sid:
            continue  # 還沒有新一輪對話
        if conn.client_is_speaking or conn.client_have_voice or not _playback_idle(conn):
            quiet_since = None
            continue
        if quiet_since is None or conn.sentence_id != quiet_sid:
            quiet_since, quiet_sid = time.monotonic(), conn.sentence_id
            continue
        if time.monotonic() - quiet_since < AUTO_RESUME_IDLE_SECONDS:
            continue
        if rp.wants_pause(_last_user_text(conn)):
            return "paused"
        await _resume_turn(conn, tool_name)
        return "resumed"
    return "timeout"


async def _resume_turn(conn, tool_name: str) -> None:
    """伺服器主動開一輪：tts start → 章名＋停頓＋中斷那句起 → 照 chapter 模式連續念。"""
    from core.handle.sendAudioHandle import send_tts_message

    conn.sentence_id = uuid.uuid4().hex
    conn.client_abort = False
    sid = conn.sentence_id
    q = conn.tts.tts_text_queue
    await send_tts_message(conn, "start")
    conn.client_is_speaking = True
    q.put(TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION))
    page = await _read(conn, tool_name, direction="stay", mode="chapter")
    page, spoken = await _prepare_reading(conn, tool_name, page, resume=True)
    go_on = _continues("chapter", page)
    conn.calling = go_on
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=spoken, sentence_id=sid)
    q.put(TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION))
    if go_on:
        _start_chapter_loop(conn, tool_name)


def _playback_idle(conn) -> bool:
    tts = conn.tts
    if not tts.tts_text_queue.empty() or not tts.tts_audio_queue.empty():
        return False
    rc = getattr(conn, "audio_rate_controller", None)
    return not (rc and getattr(rc, "queue", None))


def _closed(conn) -> bool:
    ev = getattr(conn, "stop_event", None)
    return bool(ev and ev.is_set())


def _interrupted(conn, sentence_id: str, was_speaking: bool) -> bool:
    """沿用既有打斷訊號：abort 旗標、新一輪對話（sentence_id 換了）、abort 時清掉的說話狀態。"""
    return (
        conn.client_abort
        or conn.sentence_id != sentence_id
        or (was_speaking and not conn.client_is_speaking)
    )


async def _wait_page_played(conn, sentence_id: str, was_speaking: bool) -> bool:
    """等目前這頁播完；被打斷回 False。"""
    idle_since: Optional[float] = None
    while True:
        if _interrupted(conn, sentence_id, was_speaking):
            return False
        if _playback_idle(conn):
            now = time.monotonic()
            idle_since = idle_since if idle_since is not None else now
            if now - idle_since >= CHAPTER_IDLE_SECONDS:
                return True
        else:
            idle_since = None
        await asyncio.sleep(CHAPTER_POLL_SECONDS)


def _speak_page(conn, sentence_id: str, text: str) -> None:
    """一頁一段 FIRST→TEXT→LAST；LAST 前一段處理完會重置 TTS 斷句游標，接著念不會吃字。"""
    q = conn.tts.tts_text_queue
    q.put(TTSMessageDTO(sentence_id=sentence_id, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION))
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=text, sentence_id=sentence_id)
    q.put(TTSMessageDTO(sentence_id=sentence_id, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION))
    conn.tts.store_tts_text(sentence_id, text)


async def _send_stop(conn) -> None:
    from core.handle.sendAudioHandle import send_tts_message

    await send_tts_message(conn, "stop", None)


async def chapter_loop(conn, tool_name: str, sentence_id: str, was_speaking: bool) -> str:
    """第一頁已由本輪回覆念出；之後自動 read_page(next) 直到章末／書尾／打斷。回傳停止原因（測試用）。"""
    reason = "max_pages"
    try:
        for _ in range(CHAPTER_MAX_PAGES):
            if not await _wait_page_played(conn, sentence_id, was_speaking):
                reason = "interrupted"
                return reason
            if _closed(conn):
                # 裝置斷線：書庫來源不靠裝置回應，不擋會一路念到章末、進度也跟著跑（2026-12-09 MeowKit 實例）
                reason = "closed"
                return reason
            try:
                page = await _next_page(conn, tool_name)
            except PageStuck:
                reason = "page_stuck"
                conn.calling = False
                _speak_page(conn, sentence_id, PAGE_STUCK_MSG)  # LAST 會送 stop，裝置回待命
                return reason
            if page is None:
                reason = "closed"
                return reason
            if _interrupted(conn, sentence_id, was_speaking):
                # 翻頁途中被打斷：這頁還沒念，退回一頁讓續讀從使用者聽到的那頁開始
                if page["text"] and not page["book_end"]:
                    await _read(conn, tool_name, direction="prev", mode="page")
                reason = "interrupted"
                return reason
            last = page["chapter_end"] or page["book_end"]
            if not page["text"]:
                reason = "chapter_end" if not page["book_end"] else "book_end"
                conn.calling = False
                if page["book_end"]:
                    await _send_stop(conn)
                    return reason
                # 已翻進下一章不念：進度指向新章，念一句提示後結束（LAST 會送 stop）
                _mark_chapter_start(conn, page)
                done = to_traditional(getattr(conn, "reader_chapter", "") or "這一章")
                nxt = to_traditional(page.get("chapter") or "")
                msg = f"{done}念完了。" + (f"下一章是{nxt}，" if nxt else "") + "要繼續請說繼續念。"
                _speak_page(conn, sentence_id, msg)
                return reason
            if last:
                conn.calling = False  # 最後一頁的 LAST 照常送 stop，裝置回到待命
                _speak_page(conn, sentence_id, _track_page(conn, page, page["text"]))
                reason = "book_end" if page["book_end"] else "chapter_end"
                return reason
            _speak_page(conn, sentence_id, _track_page(conn, page, page["text"]))
        return reason
    except Exception as e:  # 連續朗讀失敗不影響連線；記錄後結束說話狀態
        conn.logger.bind(tag=__name__).error(f"連續朗讀中止: {e}")
        reason = "error"
        if not _interrupted(conn, sentence_id, was_speaking):
            await _send_stop(conn)
        return reason
    finally:
        # 被新一輪 chapter 取代時不能清掉新任務設的旗標
        if getattr(conn, "chapter_task", None) in (None, asyncio.current_task()):
            conn.calling = False
        conn.logger.bind(tag=__name__).info(f"連續朗讀結束: {reason}")
        if reason == "interrupted":
            prev_watch = getattr(conn, "reader_resume_task", None)
            if prev_watch and not prev_watch.done():
                prev_watch.cancel()
            conn.reader_resume_task = asyncio.ensure_future(_auto_resume(conn, tool_name, sentence_id))


async def _stream_handoff(conn, args: Dict[str, Any], page: Dict[str, Any]):
    """串流裝置上的續聽／整章念，server 書庫有這本就交給 play_book（閱讀畫面跟讀）；否則回 None 照舊念。"""
    if STREAM_HANDOFF is None or not (args.get("direction") == "resume" or args.get("mode") == "chapter"):
        return None
    capable, handoff = STREAM_HANDOFF
    if not capable(conn):
        return None
    book_id = _library_book_id(conn, page["book_title"], page["toc_n"])
    if book_id is None:
        return None
    conn.logger.bind(tag=__name__).info(f"read_page 續聽改走書庫串流（《{page['book_title']}》）")
    return await handoff(conn, book_id, args.get("chapter"))


def _not_found(result: Any) -> bool:
    """open_book 回傳 JSON 的 found=false 才重試；解析不了就不重試。"""
    if not isinstance(result, str):
        return False
    try:
        data = json.loads(result)
    except ValueError:
        return False
    return (
        isinstance(data, dict) and data.get("ok") is True and data.get("found") is False
    )


class DeviceMCPExecutor(ToolExecutor):
    """设备端MCP工具执行器"""

    def __init__(self, conn):
        self.conn = conn

    async def execute(
        self, conn: "ConnectionHandler", tool_name: str, arguments: Dict[str, Any]
    ) -> ActionResponse:
        """执行设备端MCP工具"""
        if not hasattr(conn, "mcp_client") or not conn.mcp_client:
            return ActionResponse(
                action=Action.ERROR,
                response="设备端MCP客户端未初始化",
            )

        if not await conn.mcp_client.is_ready():
            return ActionResponse(
                action=Action.ERROR,
                response="设备端MCP客户端未准备就绪",
            )

        try:
            # 转换参数为JSON字符串
            import json

            args_str = json.dumps(arguments) if arguments else "{}"

            # 调用设备端MCP工具
            result = await call_mcp_tool(conn, conn.mcp_client, tool_name, args_str)

            # LLM 端的工具名稱已 sanitize（點號換底線），比對前還原裝置原名
            device_name = conn.mcp_client.name_mapping.get(tool_name, tool_name)

            # 【本地 patch】選書：書名多為繁體檔名，LLM 可能給簡體；先用原字找，找不到再用繁體重試一次。
            if device_name == OPEN_BOOK_TOOL and arguments:
                title = arguments.get("title")
                trad = to_traditional(title)
                if isinstance(title, str) and trad != title and _not_found(result):
                    retry_args = json.dumps({**arguments, "title": trad})
                    result = await call_mcp_tool(
                        conn, conn.mcp_client, tool_name, retry_args
                    )

            resultJson = None
            if isinstance(result, str):
                try:
                    resultJson = json.loads(result)
                except Exception:
                    pass

            if device_name in DIRECT_TTS_TOOLS:
                args = arguments or {}
                page = _parse_page(result)
                handed = await _stream_handoff(conn, args, page)
                if handed is not None:
                    return handed
                if args.get("mode") == "chapter" and not page["text"] and not page["book_end"]:
                    # 使用者說「繼續念下去」時剛好跨章：裝置只翻頁回空字，改念新章這一頁
                    page = await _read(conn, tool_name, direction="stay", mode="chapter")
                page, spoken = await _prepare_reading(
                    conn, tool_name, page, resume=args.get("direction") == "resume"
                )
                if _continues(args.get("mode"), page):
                    _start_chapter_loop(conn, tool_name)
                return ActionResponse(action=Action.RESPONSE, response=spoken)

            # 视觉大模型不经过二次LLM处理
            if (
                resultJson is not None
                and isinstance(resultJson, dict)
                and "action" in resultJson
            ):
                return ActionResponse(
                    action=Action[resultJson["action"]],
                    response=resultJson.get("response", ""),
                )

            return ActionResponse(action=Action.REQLLM, result=str(result))

        except ValueError as e:
            return ActionResponse(action=Action.NOTFOUND, response=str(e))
        except Exception as e:
            return ActionResponse(action=Action.ERROR, response=str(e))

    def get_tools(self) -> Dict[str, ToolDefinition]:
        """获取所有设备端MCP工具"""
        if not hasattr(self.conn, "mcp_client") or not self.conn.mcp_client:
            return {}

        tools = {}
        mcp_tools = self.conn.mcp_client.get_available_tools()

        for tool in mcp_tools:
            func_def = tool.get("function", {})
            tool_name = func_def.get("name", "")

            if tool_name:
                tools[tool_name] = ToolDefinition(
                    name=tool_name, description=tool, tool_type=ToolType.DEVICE_MCP
                )

        return tools

    def has_tool(self, tool_name: str) -> bool:
        """检查是否有指定的设备端MCP工具"""
        if not hasattr(self.conn, "mcp_client") or not self.conn.mcp_client:
            return False

        return self.conn.mcp_client.has_tool(tool_name)
