"""語音書庫工具；正文直接交給 TTS，不交由 LLM 摘要。"""
import asyncio
import json
import sqlite3
import time
from pathlib import Path

from core.utils.library import Library, normalize_key
from core.utils.library_source import LibrarySource, TOOL, select_chapter
from core.utils import library_stream
from core.providers.tools.device_mcp import mcp_executor as reader
from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool
from plugins_func.register import Action, ActionResponse, ToolType, register_function

_LIBRARIES: dict = {}
LIST_CHAPTERS_MAX = 20
SYNC_TIMEOUT = 5
# 裝置工具名稱在 server 端已把點號換成底線
DEVICE_OPEN, DEVICE_LIST, DEVICE_READ = "self_reader_open_book", "self_reader_list_books", "self_reader_read_page"
DEVICE_STREAM = "self_book_stream"  # L2：裝置自己用 HTTP 拉 MP3 背景播放
DEVICE_STREAM_STOP = "self_book_stop"
DEVICE_STREAM_STATUS = "self_book_status"
# P2（契約 v2）：裝置只要在百問對話頁就佔著音訊，串流一定要等這輪回覆念完才開（裝置收到 stream 會離開百問頁）
POLL_SECONDS = 0.2
STREAM_START_IDLE = 1.0       # 本輪回覆念完、安靜這麼久才叫裝置開串流
STREAM_RESUME_IDLE = 3.0      # 被對話搶占後，對話結束且安靜這麼久就自動接續（同 WS 朗讀 AUTO_RESUME_IDLE_SECONDS）
STREAM_RESUME_MAX_WAIT = 180.0
STREAM_STRICT_WAIT = 8.0      # 嚴格安靜條件最多等這麼久，之後改寬鬆條件
STREAM_CONN_WAIT = 20.0       # 搶占後等裝置的對話連線出現
AUTO_RESUME_WINDOW = 120.0    # 同一章在這段時間內最多自動接續一次，避免「搶占→接續→搶占」循環（2026-12-09 實機 7 次）
_AUTO_RESUMED: dict = {}      # 裝置 key →（書 id, 章序號, monotonic 時間）最近一次自動接續
_WATCH: dict = {}  # 裝置 key → 待開串流／自動接續的背景工作；每台最多一個，新的取代舊的


def _library():
    path = reader.STORE.path
    if path not in _LIBRARIES:
        _LIBRARIES[path] = Library(path, str(Path(path).parent / "books"))
    return _LIBRARIES[path]


def _description(name, description, properties=None, required=None):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties or {}, "required": required or []}}}


def _reply(value):
    return ActionResponse(Action.REQLLM, result=json.dumps(value, ensure_ascii=False))


def _summary(library, book):
    return {k: book[k] for k in ("id", "title", "author", "chapter_count")} | {"progress": library.progress(book["id"])}


def _candidates(library, title):
    resolved = library.resolve_id(title)
    if resolved:
        return [library.book(resolved)]
    hits = library.search(title)
    # 完整書名優先；其餘多個命中一律請使用者選，不私自播放第一本。
    exact = [b for score, b in hits if score == 1.0]
    return exact or [b for _, b in hits]


@register_function("list_books", _description("list_books", "列出伺服器書庫及續聽進度。使用者問『我有哪些書』用此工具，包含裝置沒有的書。",
                   {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}), ToolType.SYSTEM_CTL)
async def list_books(conn, limit=20):
    library = _library()
    await asyncio.to_thread(library.refresh)
    books = library.books()
    return _reply({"total": len(books), "books": [_summary(library, b) for b in books[:max(1, min(int(limit), 50))]]})


@register_function("search_book", _description("search_book", "以簡繁書名、部分書名或作者搜尋伺服器書庫，最多三本候選。",
                   {"query": {"type": "string"}}, ["query"]), ToolType.SYSTEM_CTL)
async def search_book(conn, query):
    library = _library()
    await asyncio.to_thread(library.refresh)
    return _reply([dict(_summary(library, b), score=s) for s, b in library.search(query)[:3]])


def _chapter_index(library, chapters, number):
    """章號 → index；查無或重號（分卷）時取第一個同號，否則當第 N 個目錄項。"""
    same = next((c["idx"] for c in chapters if c["number"] == number), None)
    if same is not None:
        return same
    try:
        return select_chapter(chapters, number, library.to_trad)
    except ValueError:
        return max(0, min(number - 1, len(chapters)))


@register_function("list_chapters", _description("list_chapters",
                   "列出書庫某本書的章號與章名，一次最多 20 筆。使用者問『有哪些章』『第 10 到 20 章叫什麼』用此工具。",
                   {"title": {"type": "string", "description": "書名、部分書名或書 id；目前這本可省略"},
                    "start": {"type": "integer", "minimum": 1, "description": "起始章號"},
                    "end": {"type": "integer", "minimum": 1, "description": "結束章號（含）"}}), ToolType.SYSTEM_CTL)
async def list_chapters(conn, title=None, start=None, end=None):
    library = _library()
    await asyncio.to_thread(library.refresh)
    title = title or (getattr(conn, "reader_book", None) or {}).get("book_id")
    if not title:
        return _reply({"message": "請指定書名。"})
    books = _candidates(library, title)
    if len(books) != 1:
        return _reply({"message": "找到多本書，請選一本。" if books else "書庫沒有找到這本書。",
                       "candidates": [_summary(library, b) for b in books[:3]]})
    book = books[0]
    chapters = library.chapters(book["id"], limit=book["chapter_count"])
    first = _chapter_index(library, chapters, int(start)) if start else 0
    last = _chapter_index(library, chapters, int(end)) if end else len(chapters) - 1
    wanted = chapters[first:last + 1]
    return _reply({"title": book["title"], "chapter_count": len(chapters),
                   "chapters": [{"number": c["number"], "title": c["title"]} for c in wanted[:LIST_CHAPTERS_MAX]],
                   "truncated": len(wanted) > LIST_CHAPTERS_MAX})


async def _device_json(conn, tool, **args):
    return json.loads(await call_mcp_tool(conn, conn.mcp_client, tool, json.dumps(args), timeout=SYNC_TIMEOUT))


async def _select_device_book(conn, library, book) -> bool:
    """裝置書庫有同一本（簡繁不分、部分比對）就 open_book 選它；回傳是否找到。"""
    def key(s):
        return normalize_key(s, library.to_trad)

    want = key(book["title"])
    name = reader.to_traditional(book["title"])
    try:
        if conn.mcp_client.has_tool(DEVICE_LIST):
            # 韌體比對不分簡繁，先從裝置清單挑出它自己的寫法
            titles = [b["title"] for b in (await _device_json(conn, DEVICE_LIST)).get("books", [])]
            near = [t for t in titles if key(t) and (key(t) in want or want in key(t))]
            name = next((t for t in near if key(t) == want), near[0] if near else name)
        return bool((await _device_json(conn, DEVICE_OPEN, title=name)).get("found"))
    except Exception as error:  # 裝置逾時／格式錯：當沒有這本
        conn.logger.bind(tag=__name__).warning(f"裝置選書失敗: {error!r}")
        return False


async def _sync_screen(conn, library, book, chapter_index) -> bool:
    """裝置有同一本書就選書並跳到同一章，回傳是否成功；任何失敗只記 warning，不影響朗讀。"""
    def key(s):
        return normalize_key(s, library.to_trad)

    log = conn.logger.bind(tag=__name__)
    if not await _select_device_book(conn, library, book):
        log.info(f"裝置沒有《{book['title']}》，略過畫面同步")
        return False
    try:
        want = key(book["title"])
        if not conn.mcp_client.has_tool(DEVICE_READ):
            return False
        # 韌體是部分比對，可能開到別本：書名與章數都對才移動裝置進度
        page = await _device_json(conn, DEVICE_READ, direction="stay")
        if key(page.get("book_title", "")) != want or page.get("toc_n") != book["chapter_count"]:
            log.warning(f"裝置開到的不是《{book['title']}》同一版本，不跳章")
            return False
        await _device_json(conn, DEVICE_READ, direction="stay", seek=f"s{chapter_index}/0/0/1")
        return True
    except Exception as error:  # 背景工作，例外沒人接；記錄後放棄
        log.warning(f"畫面同步失敗（不影響朗讀）: {error!r}")
        return False


def _device_key(conn):
    return (getattr(conn, "device_id", None) or "").lower() or f"conn-{id(conn)}"


def _cancel_watch(key):
    task = _WATCH.pop(key, None)
    if task and not task.done() and task is not asyncio.current_task():
        task.cancel()


def _watch(key, coro):
    _cancel_watch(key)
    task = asyncio.ensure_future(coro)
    _WATCH[key] = task
    task.add_done_callback(lambda t: _WATCH.pop(key, None) if _WATCH.get(key) is t else None)
    return task


def _dialogue(conn):
    return getattr(getattr(conn, "dialogue", None), "dialogue", [])


def _quiet(conn, loose=False):
    """這輪對話結束：沒在念、沒在收音、TTS 佇列空，而且 LLM 已回覆（最後一則不是使用者的話）。
    loose：不看收音旗標。裝置停在百問頁 hold-through 聆聽時 asr_audio／have_voice 可能一直有值，
    嚴格條件永遠等不到（2026-12-10 實機：說完「開始念第十二章」後沒開串流）。"""
    dialogue = _dialogue(conn)
    busy = conn.client_is_speaking or (dialogue and dialogue[-1].role == "user")
    if not loose:
        busy = busy or conn.client_have_voice or getattr(conn, "asr_audio", None)
    return not busy and reader._playback_idle(conn)


async def _wait_quiet(conn, seconds, turn=None, loose=False):
    """連續安靜 seconds 秒回 True；連線關了、或指定 turn 而使用者又開了新一輪就回 False。"""
    since = None
    while True:
        await asyncio.sleep(POLL_SECONDS)
        if reader._closed(conn) or (turn is not None and conn.sentence_id != turn):
            return False
        if not _quiet(conn, loose):
            since = None
            continue
        since = since if since is not None else time.monotonic()
        if time.monotonic() - since >= seconds:
            return True


def _new_session(conn, library, book, source, device=None):
    """從 source 目前位置建串流 session；restart 讓續播／自動接續能從進度或指定章再開一條。
    session.show＝開閱讀畫面跟讀；自動接續開的新 session 沿用同一個設定（opts 共用）。
    conn 可為 None（v6 按鍵繼續念走 HTTP，沒有對話連線），此時用 device 當裝置 key。"""
    synth = library_stream.synth_for(getattr(conn, "tts", None))
    device = device or _device_key(conn)
    opts = {"show": False}

    def build(src, round_n=1):
        chapters = src.chapters
        nxt = chapters[src.index + 1]["title"] if src.index + 1 < len(chapters) else None
        session = library_stream.create_session(
            {"book_id": book["id"], "book_title": book["title"]}, src.index, chapters[src.index]["title"],
            src.text, src.offset, reader.STORE, nxt, synth, round_n, _auto_chapters(device))
        session.device_id, session.restart, session.on_stop = device, restart, _on_stop
        session.opts, session.library = opts, library
        return session

    async def restart(chapter_index=None, round_n=1):
        """round_n：本輪第幾章（v5 章末自動接續 +1、對話搶占後接續沿用；使用者主動開始＝1）。"""
        if library.book(book["id"]) is None:
            return None
        src = await asyncio.to_thread(LibrarySource, library, book)
        if chapter_index is None:
            await asyncio.to_thread(src.start, None, True)
        else:
            await asyncio.to_thread(src.goto, chapter_index)
        return build(src, round_n)

    return build(source)


def _tool_params(conn, tool):
    client = getattr(conn, "mcp_client", None)
    tool_data = (getattr(client, "tools", None) or {}).get(tool) or {}
    return (tool_data.get("inputSchema") or {}).get("properties") or {}


def _show_capable(conn):
    """2.0.127 起 self.book.stream 有 show：開閱讀畫面邊看邊聽；舊韌體多帶參數會被拒，不能送。"""
    return "show" in _tool_params(conn, DEVICE_STREAM) and conn.mcp_client.has_tool(DEVICE_OPEN)


async def _send_stream(conn, session):
    """叫裝置播放 session；裝置不收就刪掉 session 回 False。"""
    url = library_stream.stream_url(library_stream.base_url(conn.config), session)
    title, chapter = reader.to_traditional(session.book["book_title"]), reader.to_traditional(session.chapter)
    args = {"url": url, "title": title, "chapter": chapter}
    show = (getattr(session, "opts", None) or {}).get("show")
    if show and _show_capable(conn):
        opts = session.opts
        if opts.get("selected_on") != id(conn):
            # 自動接續是新連線：先讓裝置選回同一本書（open_book），show 才知道要開哪本
            if await _select_device_book(conn, session.library, {"title": session.book["book_title"]}):
                opts["selected_on"] = id(conn)
        args["show"] = opts.get("selected_on") == id(conn)
    try:
        reply = await _device_json(conn, DEVICE_STREAM, **args)
    except Exception as error:  # 裝置逾時／回傳格式錯
        reply = {"ok": False, "error": repr(error)}
    log = conn.logger.bind(tag=__name__)
    if not reply.get("ok"):
        library_stream.SESSIONS.pop(session.sid, None)
        log.warning(f"裝置串流啟動失敗: {reply.get('error')}")
        return False
    session.turn = conn.sentence_id
    conn.reader_book = dict(session.book)
    log.info(f"裝置串流播放《{title}》{chapter}（sid {session.sid[:6]}{'，閱讀畫面跟讀' if reply.get('show') else ''}）")
    return True


async def _start_after_turn(conn, session, source, show=False):
    """等本輪確認語念完才開串流；使用者搶先開新一輪就作罷。裝置不收就退回 WebSocket 朗讀。
    show：裝置上有同一本書就先把它的進度移到同一章（確認語念的同時做），串流開播後裝置開閱讀畫面跟讀。"""
    if show and _show_capable(conn):
        session.opts["show"] = await _sync_screen(conn, session.library, source.book, session.chapter_index)
        if session.opts["show"]:
            session.opts["selected_on"] = id(conn)
    log = conn.logger.bind(tag=__name__)
    turn = conn.sentence_id
    try:
        quiet = await asyncio.wait_for(_wait_quiet(conn, STREAM_START_IDLE, turn), STREAM_STRICT_WAIT)
    except asyncio.TimeoutError:
        # 確認語早就念完、使用者也沒開新一輪，只是收音旗標一直亮：改用寬鬆條件，不要讓串流永遠不開
        log.warning(f"串流開播等待逾時，改寬鬆條件（have_voice={conn.client_have_voice}，"
                    f"asr_audio={bool(getattr(conn, 'asr_audio', None))}，speaking={conn.client_is_speaking}）")
        try:
            quiet = await asyncio.wait_for(_wait_quiet(conn, STREAM_START_IDLE, turn, loose=True),
                                           STREAM_RESUME_MAX_WAIT)
        except asyncio.TimeoutError:
            quiet = False
    if not quiet:
        log.warning("串流未開播：使用者已開新一輪對話或等不到安靜")
        library_stream.SESSIONS.pop(session.sid, None)
        return "superseded"
    if await _send_stream(conn, session):
        return "streaming"
    if session.first is None:
        return "failed"
    # 退回 L1：進度先指到要念的那句，再由 server 主動開一輪朗讀（_resume_turn 會從進度念、先念章名）
    await asyncio.to_thread(reader.STORE.put, session.book["book_id"], session.first)
    conn.reader_source = source
    await reader._resume_turn(conn, TOOL)
    return "fallback"


def _on_stop(session, reason):
    """library_stream 在裝置 stop 後呼叫：被對話搶占就排自動接續。"""
    if reason == "preempt" and session.restart:
        _watch(session.device_id, _resume_after_talk(session))


async def _resume_after_talk(session):
    """串流被對話搶走：等那條對話連線安靜 STREAM_RESUME_IDLE 秒，從被打斷那句重開（新串流先念章名）。
    使用者說了暫停類的話、叫了 pause、或對話頁已關（連線斷）就不接。回傳結果（測試／log 用）。"""
    deadline = time.monotonic() + STREAM_CONN_WAIT
    conn = library_stream.live_conn(session.device_id)
    while conn is None:
        if time.monotonic() > deadline:
            return "no_conn"
        await asyncio.sleep(POLL_SECONDS)
        conn = library_stream.live_conn(session.device_id)
    baseline = sum(1 for m in _dialogue(conn) if m.role == "user")
    try:
        quiet = await asyncio.wait_for(_wait_quiet(conn, STREAM_RESUME_IDLE), STREAM_RESUME_MAX_WAIT)
    except asyncio.TimeoutError:
        return "timeout"
    if not quiet:
        return "closed"
    users = [m for m in _dialogue(conn) if m.role == "user"]
    if len(users) <= baseline:
        # 沒問問題（只開了百問頁、按鍵沒說話、或裝置自己搶不到音訊）：不接，免得一直搶來搶去；要聽說「繼續念」
        return "no_talk"
    if reader.rp.wants_pause(str(users[-1].content or "")):
        return "paused"
    last = _AUTO_RESUMED.get(session.device_id)
    here = (session.book.get("book_id"), session.chapter_index)
    if last and last[:2] == here and time.monotonic() - last[2] < AUTO_RESUME_WINDOW:
        conn.logger.bind(tag=__name__).warning("同一章剛自動接續過又被打斷，這次不接（說「繼續念」可續聽）")
        return "capped"
    _AUTO_RESUMED[session.device_id] = (*here, time.monotonic())
    new = await session.restart(round_n=session.round_n)  # 被對話打斷不算新的一輪
    if new is None:
        return "gone"
    return "resumed" if await _send_stream(conn, new) else "failed"


AUTO_CHAPTERS_KEY = "auto_chapters"
AUTO_CHAPTERS_MAX = 50


def _auto_chapters(device):
    """v5：裝置設定「一輪最多連續念幾章」，0＝一直念；沒設過或讀不到用預設 5。"""
    try:
        value = reader.STORE.get_setting(device, AUTO_CHAPTERS_KEY)
        return min(AUTO_CHAPTERS_MAX, max(0, int(value))) if value is not None else library_stream.DEFAULT_AUTO_CHAPTERS
    except (ValueError, OSError, sqlite3.Error) as e:
        library_stream.log.warning(f"讀取 auto_chapters 失敗，用預設：{e!r}")
        return library_stream.DEFAULT_AUTO_CHAPTERS


def _auto_chapters_text(n):
    if n == 0:
        return "念完一章會自動接下一章，一直念下去，要停請說暫停"
    if n == 1:
        return "每次只念一章，念完就停"
    return f"每次最多連續念{n}章，念完就停"


@register_function("book_auto_chapters", _description("book_auto_chapters",
                   "設定書庫朗讀念完一章後要不要自動接著念下一章（記在這台裝置）。"
                   "『一直念』『一直念下去』『念到我說停』→chapters=0；『連續念三章』『一次念五章』→chapters=3／5；"
                   "『念完這章就停』『一次只念一章』『不要自動接下一章』→chapters=1；"
                   "『現在設定是什麼』『會連續念幾章』→不帶 chapters，只查詢。",
                   {"chapters": {"type": "integer", "minimum": 0, "maximum": AUTO_CHAPTERS_MAX,
                                 "description": "0＝一直念；N＝每次開始念起最多連續念 N 章；省略＝查詢目前設定"}}),
                   ToolType.SYSTEM_CTL)
async def book_auto_chapters(conn, chapters=None):
    device = _device_key(conn)
    if chapters is None:
        n = await asyncio.to_thread(_auto_chapters, device)
        return ActionResponse(Action.RESPONSE, response=f"目前設定是{_auto_chapters_text(n)}。")
    try:
        n = int(chapters)
        if not 0 <= n <= AUTO_CHAPTERS_MAX:
            raise ValueError
    except (TypeError, ValueError):
        return _reply({"message": f"章數要是 0 到 {AUTO_CHAPTERS_MAX}，0 代表一直念。"})
    await asyncio.to_thread(reader.STORE.put_setting, device, AUTO_CHAPTERS_KEY, str(n))
    return ActionResponse(Action.RESPONSE, response=f"好，之後{_auto_chapters_text(n)}。")


def _offline_record(source, number, ratio):
    """離線位置（章號＋章內字元比例）→ 該章最接近的句首進度紀錄；章號對不到回 None。"""
    index = next((c["idx"] for c in source.chapters if c["number"] == number), None)
    if index is None:
        return None
    source.goto(index)
    text = source.text
    at = reader.rp.skip_nonspace(text, round(max(0.0, min(1.0, ratio)) * reader.rp.nonspace_count(text)))
    start, sentence = 0, ""
    for begin, said in reader.rp.split_sentences(text):
        if begin > at:
            break
        start, sentence = begin, said
    return {"book_id": source.book["id"], "book_title": source.book["title"], "chapter": source.chapters[index]["title"],
            "chapter_index": index, "anchor": f"l1/{index}/{start}", "skip": 0, "sentence": sentence[:24]}


async def _import_offline(conn, library, book):
    """P3：裝置 server 連不上時改播過 SD 有聲書；「繼續念」前取回它播到的位置寫成 server 進度。
    裝置在下一次 self.book.stream 時清掉這筆，所以只會套用一次。"""
    log = conn.logger.bind(tag=__name__)
    try:
        offline = (await _device_json(conn, DEVICE_STREAM_STATUS)).get("offline")
    except Exception as error:  # 裝置逾時：照 server 進度續聽
        log.warning(f"讀取裝置離線進度失敗: {error!r}")
        return False
    return await _apply_offline(library, book, offline, log)


async def _apply_offline(library, book, offline, log):
    """離線位置（{"title","number","ratio"}）是這本書的就換算成句首寫進度；回傳是否寫入。"""
    if not isinstance(offline, dict) or offline.get("title") != reader.to_traditional(book["title"]):
        return False
    try:
        source = await asyncio.to_thread(LibrarySource, library, book)
        rec = await asyncio.to_thread(_offline_record, source, int(offline.get("number") or 0),
                                      float(offline.get("ratio") or 0))
    except (OSError, ValueError, TypeError, IndexError) as error:
        log.warning(f"離線進度換算失敗: {error!r}")
        return False
    if rec is None:
        return False
    await asyncio.to_thread(reader.STORE.put, book["id"], rec)
    log.info(f"取回裝置離線播放進度：{rec['chapter']}「{rec['sentence']}」")
    return True


def _stream_capable(conn):
    client = getattr(conn, "mcp_client", None)
    return bool(client and client.has_tool(DEVICE_STREAM))


def _schedule_stream(conn, library, book, source, show=False):
    """登記串流並排在本輪回覆念完後開播；回傳要念的簡短確認語。"""
    session = _new_session(conn, library, book, source)
    conn.reader_book = dict(session.book)
    _watch(_device_key(conn), _start_after_turn(conn, session, source, show))
    return f"好，開始念《{reader.to_traditional(book['title'])}》{reader.to_traditional(session.chapter)}。"


async def _stop_reading(conn):
    """取消舊的 WS 朗讀、自動接續與待開串流，避免對話結束後又念回前一本。"""
    _cancel_watch(_device_key(conn))
    for attr in ("chapter_task", "reader_resume_task", "reader_sync_task"):
        task = getattr(conn, attr, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@register_function("play_book", _description("play_book",
                   "指定書名朗讀、念第幾章、繼續念（電子書）都用此工具，不要用 self.reader.read_page；暫停、下一章、上一章用 book_control。"
                   "文字來自伺服器書庫；裝置上有同一本書時會開到閱讀畫面邊念邊翻頁。"
                   "念完全章會提示下一章並停下。未指定章預設從進度接續。只想畫面開書才用 self.reader.open_book。",
                   {"title": {"type": "string", "description": "書名、部分書名或書 id；繼續念目前書可省略"},
                    "chapter": {"type": "string", "description": "章號（12、十二、第十二章）或章名，省略表示續聽"},
                    "resume": {"type": "boolean", "description": "預設 true；false 從書首開始"},
                    "background": {"type": "boolean",
                                   "description": "使用者明說『背景播放』『關螢幕聽』『不用開書』才填 true：回首頁背景播放、不開閱讀畫面"}}),
                   ToolType.SYSTEM_CTL)
async def play_book(conn, title=None, chapter=None, resume=True, background=False):
    library = _library()
    await asyncio.to_thread(library.refresh)
    title = title or (_current_book(conn) or {}).get("book_id")
    if not title:
        return _reply({"message": "請指定要念的書名。"})
    books = _candidates(library, title)
    if len(books) != 1:
        return _reply({"message": "找到多本書，請選一本。" if books else "書庫沒有找到這本書。",
                       "candidates": [_summary(library, b) for b in books[:3]]})
    if chapter is None and resume and _stream_capable(conn):
        await _import_offline(conn, library, books[0])
    if resume:
        await asyncio.to_thread(library_stream.settle, books[0]["id"])
    try:
        source = await asyncio.to_thread(LibrarySource, library, books[0])
        page = await asyncio.to_thread(source.start, chapter, resume)
    except (OSError, ValueError, IndexError) as error:
        return _reply({"message": str(error)})
    return await _begin(conn, library, books[0], source, page, show=not background)


async def _begin(conn, library, book, source, page, show=True):
    """確認新來源可讀之後才取代舊朗讀；串流裝置排串流（show：裝置有這本就開閱讀畫面跟讀），其他裝置走 WebSocket 朗讀。"""
    await _stop_reading(conn)
    client = getattr(conn, "mcp_client", None)
    if _stream_capable(conn):
        return ActionResponse(Action.RESPONSE, response=_schedule_stream(conn, library, book, source, show))
    conn.reader_source = source
    conn.client_abort = False
    page, spoken = await reader._prepare_reading(conn, TOOL, page, resume=False)
    if page["chapter"] and not reader.rp.starts_with_title(spoken, reader.to_traditional(page["chapter"])):
        # 先排章名再登記正文，Tracker 順序必須與 TTS 相同。
        conn.reader_tracker = reader.rp.Tracker()
        reader._queue_title(conn, page["chapter"])
        spoken = reader._track_page(conn, page, page["text"])
    if reader._continues("chapter", page):
        reader._start_chapter_loop(conn, TOOL)
    if client and client.has_tool(DEVICE_OPEN):
        # 背景執行：裝置慢或沒書都不能拖到開始朗讀
        conn.reader_sync_task = asyncio.ensure_future(_sync_screen(conn, library, book, page["chapter_index"]))
    return ActionResponse(Action.RESPONSE, response=spoken)


async def _read_page_handoff(conn, book_id, chapter=None):
    """mcp_executor：串流裝置上 LLM 選了 self.reader.read_page 續聽／整章念，而 server 書庫有這本 → 改走 play_book，
    同一句「繼續念」不論選哪支工具結果都一樣（閱讀畫面跟讀）。"""
    return await play_book(conn, book_id, str(chapter) if chapter else None, True)


reader.STREAM_HANDOFF = (_stream_capable, _read_page_handoff)


def _current_book(conn):
    """目前這本：本連線念過的，否則這台裝置最近一條串流（串流時百問頁已關，續聽是新連線）。"""
    book = getattr(conn, "reader_book", None)
    if book:
        return book
    last = _device_last_session(_device_key(conn))
    return dict(last.book) if last else None


def _device_last_session(key):
    mine = [s for s in [*library_stream.SESSIONS.values(), *library_stream.ENDED.values()] if s.device_id == key]
    return max(mine, key=lambda s: s.created) if mine else None


async def _continue(device, reading="", sid="", offline=None):
    """v6 BOOT 雙擊＝「繼續念」（library_stream.handle_continue 呼叫）。書：裝置帶來的上一條串流 sid →
    這台裝置最近一條串流 → 最近寫過的進度（server 重啟後）。從進度續（先念章名），本輪章數從 1 算。
    回傳 (session, show)；show＝裝置閱讀畫面開的就是這本（簡繁不分、部分比對同 _select_device_book）。"""
    library = _library()
    await asyncio.to_thread(library.refresh)
    old = library_stream.ENDED.get(sid) or library_stream.SESSIONS.get(sid) if sid else None
    old = old or _device_last_session(device)
    # 閱讀畫面開著某本書：就念那本（使用者要「看著文字聽」）；書庫對不到唯一一本才退回最近念的
    opened = _candidates(library, reading) if reading else []
    if len(opened) == 1:
        book = opened[0]
    elif old is not None:
        book = library.book(old.book["book_id"])
    else:
        rec = await asyncio.to_thread(reader.STORE.latest)
        book = library.book(rec["book_id"]) if rec else None
    if book is None:
        return None
    _cancel_watch(device)  # 對話後自動接續等著開的串流作廢，不然會開兩條
    await _apply_offline(library, book, offline, library_stream.log)
    await asyncio.to_thread(library_stream.settle, book["id"])
    source = await asyncio.to_thread(LibrarySource, library, book)
    await asyncio.to_thread(source.start, None, True)
    session = _new_session(library_stream.live_conn(device), library, book, source, device)

    def key(s):
        return normalize_key(s, library.to_trad)

    want, have = key(book["title"]), key(reading)
    return session, bool(have and want and (have == want or have in want or want in have))


library_stream.CONTINUE = _continue


@register_function("book_control", _description("book_control",
                   "控制正在朗讀（或剛被打斷）的書。pause：『暫停』『停止唸書』『先別念了』『不要念了』；"
                   "resume：『繼續念』『接著念』『念下去』；repeat：『重念這句』『剛剛那句再念一次』；"
                   "next：『下一章』；prev：『上一章』。跳到第 N 章改用 play_book 的 chapter。",
                   {"action": {"type": "string", "enum": ["pause", "resume", "repeat", "next", "prev"]}},
                   ["action"]), ToolType.SYSTEM_CTL)
async def book_control(conn, action):
    if action == "pause":
        await _stop_reading(conn)
        if _stream_capable(conn):
            try:  # 被對話搶占時裝置早已停播，會回 not streaming，無妨
                await _device_json(conn, DEVICE_STREAM_STOP)
            except Exception as error:  # 停不到只記錄；進度已由搶占時的 stop 寫入
                conn.logger.bind(tag=__name__).warning(f"裝置停止串流失敗: {error!r}")
        return ActionResponse(Action.RESPONSE, response="好，暫停了。要繼續請說繼續念。")
    book = _current_book(conn)
    if not book:
        return _reply({"message": "目前沒有在念的書，請指定書名。"})
    if action in ("resume", "repeat"):
        # 進度記的是被打斷那句的句首，續聽就是重念這句
        return await play_book(conn, book["book_id"], None, True)
    library = _library()
    await asyncio.to_thread(library.refresh)
    found = library.book(book["book_id"])
    if found is None:
        return _reply({"message": "書庫已沒有這本書。"})
    if _stream_capable(conn):
        await _import_offline(conn, library, found)
    rec = library.progress(found["id"]) or {}
    index = int(rec.get("chapter_index") or 0)
    if action == "next" and (rec.get("skip") or rec.get("sentence")):
        index += 1  # 進度停在章首（上一章念完）時，那一章就是「下一章」
    elif action == "prev":
        index -= 1
    if not 0 <= index < found["chapter_count"]:
        return _reply({"message": "已經是最後一章了。" if action == "next" else "已經是第一章了。"})
    try:
        source = await asyncio.to_thread(LibrarySource, library, found)
        page = await asyncio.to_thread(source.goto, index)
    except (OSError, ValueError, IndexError) as error:
        return _reply({"message": str(error)})
    return await _begin(conn, library, found, source, page)


@register_function("book_status", _description("book_status", "查詢目前或指定書籍的朗讀進度。",
                   {"title": {"type": "string"}}), ToolType.SYSTEM_CTL)
async def book_status(conn, title=None):
    library = _library()
    await asyncio.to_thread(library.refresh)
    current = getattr(conn, "reader_book", None) or {}
    title = title or current.get("book_id")
    if not title:
        return _reply({"message": "目前沒有選書，請指定書名。"})
    return _reply([_summary(library, b) for b in _candidates(library, title)[:3]])
