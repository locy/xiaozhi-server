"""L1 測試全部使用暫存書庫，真實 chapter_loop 搭配記憶體 TTS／MCP 替身。"""
import asyncio
import importlib.util
import json
import queue
import shutil
import sys
import threading
import types
from enum import Enum
from pathlib import Path

import pytest

PATCHES = Path(__file__).resolve().parents[1] / "patches"
sys.path.insert(0, str(PATCHES))
import library as lb  # noqa: E402
import library_source as source  # noqa: E402
import reader_progress as rp  # noqa: E402
import book_id  # noqa: E402
import library_stream  # noqa: E402


@pytest.fixture
def lib(tmp_path):
    books = tmp_path / "books"
    books.mkdir()
    shutil.copy(Path(__file__).parent / "fixtures/sample.ebook", books / "test.ebook")
    library = lb.Library(str(tmp_path / "library.db"), str(books))
    library.refresh()
    return library


@pytest.fixture
def runtime(monkeypatch, lib):
    # 只替換外部框架，受測的來源、插件、朗讀迴圈與 SQLite 皆為實作。
    names = ["core", "core.utils", "core.providers", "core.providers.tools", "core.providers.tools.base",
             "core.providers.tools.device_mcp", "core.providers.tools.device_mcp.mcp_handler",
             "core.providers.tts", "core.providers.tts.dto", "core.providers.tts.dto.dto",
             "plugins_func", "plugins_func.register", "core.utils.trad_convert"]
    for name in names:
        mod = types.ModuleType(name)
        mod.__path__ = []
        monkeypatch.setitem(sys.modules, name, mod)
    for name, mod in [("library", lb), ("library_source", source), ("reader_progress", rp), ("book_id", book_id),
                      ("library_stream", library_stream)]:
        monkeypatch.setitem(sys.modules, "core.utils." + name, mod)
    sys.modules["core.utils.trad_convert"].to_traditional = lib.to_trad
    base = sys.modules["core.providers.tools.base"]
    base.ToolType = base.ToolDefinition = base.ToolExecutor = object
    async def forbidden(*args):
        raise AssertionError("書庫朗讀不應呼叫裝置 MCP")
    sys.modules["core.providers.tools.device_mcp.mcp_handler"].call_mcp_tool = forbidden
    dto = sys.modules["core.providers.tts.dto.dto"]
    dto.ContentType = Enum("ContentType", "TEXT FILE ACTION")
    dto.SentenceType = Enum("SentenceType", "FIRST MIDDLE LAST")
    dto.TTSMessageDTO = lambda **kw: types.SimpleNamespace(**kw)
    reg = sys.modules["plugins_func.register"]
    reg.Action = Enum("Action", "REQLLM RESPONSE ERROR NOTFOUND NONE RECORD")
    reg.ToolType = types.SimpleNamespace(SYSTEM_CTL=1)
    reg.ActionResponse = lambda action, result=None, response=None: types.SimpleNamespace(action=action, result=result, response=response)
    reg.register_function = lambda *args: lambda f: f
    def load(name, file):
        spec = importlib.util.spec_from_file_location(name, PATCHES / file)
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, mod)
        spec.loader.exec_module(mod)
        return mod
    mx = load("core.providers.tools.device_mcp.mcp_executor", "mcp_executor.py")
    plugin = load("library_plugin", "library_plugin.py")
    mx.STORE = rp.ProgressStore(lib.db_path)
    mx.CHAPTER_POLL_SECONDS = 0.001
    mx.CHAPTER_IDLE_SECONDS = 0.002
    mx.AUTO_RESUME_IDLE_SECONDS = 0.003
    mx.AUTO_RESUME_MAX_WAIT = 0.1
    monkeypatch.setattr(plugin, "_library", lambda: lib)
    log = types.SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, error=lambda *a: None)
    log.bind = lambda **kw: log
    spoken = []
    tts = types.SimpleNamespace(tts_text_queue=queue.Queue(), tts_audio_queue=queue.Queue(),
                                tts_one_sentence=lambda *a, **kw: spoken.append(kw["content_detail"]),
                                store_tts_text=lambda *a: None)
    conn = Conn(tts=tts, logger=log, client_abort=False, client_is_speaking=True,
                                 client_have_voice=False, sentence_id="one", calling=False,
                                 stop_event=threading.Event(), dialogue=types.SimpleNamespace(dialogue=[]))
    return mx, plugin, conn, spoken


class Conn(types.SimpleNamespace):
    """可被 weakref 登記的連線替身（library_stream.register）。"""


async def cancel(conn):
    for name in ("chapter_task", "reader_resume_task", "reader_sync_task"):
        task = getattr(conn, name, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def test_chapter_selection(lib):
    s = source.LibrarySource(lib, lib.books()[0])
    for query in (2, "二", "第二章", "2"):
        assert s.start(query)["chapter_index"] == 2
    with pytest.raises(ValueError):
        s.start("9999")


def test_page_bounds_no_loss_and_boundary(lib):
    s = source.LibrarySource(lib, lib.books()[0])
    page = s.start(2)
    chunks = []
    while page["text"]:
        assert len(page["text"].encode()) <= 2800
        chunks.append(page["text"])
        page = s.read("next")
    assert "".join(chunks) == s.text
    assert page["book_end"]
    s.start(1)
    while s.read("next")["text"]:
        pass
    assert s.index == 2 and s.offset == 0


def test_native_and_device_resume_and_alias(lib):
    s = source.LibrarySource(lib, lib.books()[0])
    page = s.start(1)
    text = page["text"]
    pos = text.index("\n") + 1
    s.restore({"chapter_index": 1, "anchor": f"l1/1/{pos}", "skip": 2})
    assert s.offset == pos + rp.skip_nonspace(text[pos:], 2)
    s.restore({"chapter_index": 1, "anchor": "s1/200/0/1", "sentence": text[pos:pos + 5]})
    assert s.offset == pos
    s.restore({"chapter_index": 100, "chapter": s.chapters[1]["title"], "anchor": "l1/100/500",
               "from_alias": True, "sentence": text[pos:pos + 5]})
    assert s.index == 1 and s.offset == pos
    s.restore({"chapter_index": 1, "anchor": "bad", "sentence": "不存在的句子"})
    assert s.index == 1 and s.offset == 0


@pytest.mark.asyncio
async def test_plugin_lookup_and_play_without_device(runtime):
    mx, p, c, spoken = runtime
    result = await p.list_books(c)
    assert json.loads(result.result)["total"] == 1
    assert json.loads((await p.search_book(c, "星海远航")).result)
    assert (await p.play_book(c, "不存在某書xyz")).action == p.Action.REQLLM
    response = await p.play_book(c, "星海遠航", "第一章")
    assert response.action == p.Action.RESPONSE and response.response
    assert c.reader_source.index == 1
    assert json.loads((await p.book_status(c)).result)[0]["id"] == c.reader_book["book_id"]
    mx.reader_mark(c, response.response)
    assert mx.STORE.get(c.reader_book["book_id"])["anchor"].startswith("l1/1/")
    await cancel(c)


@pytest.mark.asyncio
async def test_chapter_loop_marks_next_chapter(runtime):
    mx, p, c, spoken = runtime
    response = await p.play_book(c, "星海遠航", "1")
    mx.reader_mark(c, response.response)
    # 模擬播放完第一頁；下一次讀到空字的跨章邊界。
    reason = await asyncio.wait_for(c.chapter_task, 1)
    assert reason == "chapter_end"
    record = mx.STORE.get(c.reader_book["book_id"])
    assert record["chapter_index"] == 2 and record["skip"] == 0
    assert "要繼續請說繼續念" in spoken[-1]
    await p.play_book(c, resume=True)
    assert c.reader_source.index == 2
    await cancel(c)


@pytest.mark.asyncio
async def test_interrupt_auto_resume_and_pause(runtime, monkeypatch):
    mx, p, c, spoken = runtime
    response = await p.play_book(c, "星海遠航", "2")
    mx.reader_mark(c, response.response)
    c.client_abort = True
    assert await c.chapter_task == "interrupted"
    c.sentence_id = "question"
    c.client_is_speaking = False
    resumed = []
    async def resume(conn, tool):
        page = await mx._read(conn, tool)
        page, text = await mx._prepare_reading(conn, tool, page, resume=True)
        resumed.append((tool, page["chapter_index"], text))
    monkeypatch.setattr(mx, "_resume_turn", resume)
    assert await c.reader_resume_task == "resumed"
    assert resumed[0][0] == source.TOOL and resumed[0][1] == 2
    c.dialogue.dialogue = [types.SimpleNamespace(role="user", content="先暫停")]
    assert await mx._auto_resume(c, source.TOOL, "one") == "paused"


@pytest.mark.asyncio
async def test_library_anchor_device_fallback(runtime, monkeypatch):
    mx, p, c, spoken = runtime
    b = p._library().books()[0]
    c.reader_book = {"book_id": b["id"], "book_title": b["title"]}
    mx.STORE.put(b["id"], {**c.reader_book, "chapter_index": 2, "chapter": "第二章", "anchor": "l1/2/700", "skip": 20})
    calls = []
    async def read(conn, tool, **kw):
        calls.append(kw)
        return {"text": "第二章\n正文", "anchor": kw["seek"]}
    monkeypatch.setattr(mx, "_read", read)
    page, text, skip = await mx._resume_page(c, "device", {"text": "其他書頁"})
    assert calls == [{"direction": "stay", "seek": "s2/0/0/1"}]
    assert skip == 0 and text.startswith("第二章")


@pytest.mark.asyncio
async def test_list_chapters(runtime):
    mx, p, c, spoken = runtime
    data = json.loads((await p.list_chapters(c, "星海遠航")).result)
    assert data["chapter_count"] == len(data["chapters"]) and not data["truncated"]
    data = json.loads((await p.list_chapters(c, "星海遠航", 1, 2)).result)
    assert [x["number"] for x in data["chapters"]] == [1, 2]
    assert json.loads((await p.list_chapters(c, "星海遠航", 999)).result)["chapters"] == []
    assert "message" in json.loads((await p.list_chapters(c)).result)


@pytest.mark.asyncio
@pytest.mark.parametrize("found,same,fail", [(True, True, False), (False, True, False),
                                             (True, False, False), (True, True, True)])
async def test_screen_sync(runtime, monkeypatch, found, same, fail):
    mx, p, c, spoken = runtime
    book = p._library().books()[0]
    c.mcp_client = types.SimpleNamespace(has_tool=lambda name: name != p.DEVICE_STREAM)
    calls = []

    async def call(conn, client, tool, args, timeout):
        args = json.loads(args)
        calls.append((tool, args))
        assert timeout == 5
        if fail:
            raise TimeoutError("逾時")
        if tool == p.DEVICE_LIST:
            return json.dumps({"books": [{"title": "星海远航"}]})
        if tool == p.DEVICE_OPEN:
            return json.dumps({"ok": True, "found": found})
        return json.dumps({"book_title": book["title"] if same else "別本", "toc_n": book["chapter_count"]})

    monkeypatch.setattr(p, "call_mcp_tool", call)
    response = await p.play_book(c, "星海遠航", "2")
    assert response.action == p.Action.RESPONSE
    await c.reader_sync_task
    opened = [a["title"] for t, a in calls if t == p.DEVICE_OPEN]
    seeks = [a["seek"] for t, a in calls if "seek" in a]
    assert opened == ([] if fail else ["星海远航"])
    assert seeks == (["s2/0/0/1"] if found and same and not fail else [])
    await cancel(c)


@pytest.mark.asyncio
@pytest.mark.parametrize("sentence,expect_anchor,expect_start", [
    ("第三頁才出現的句子。", "a2", "第三頁才"),
    ("這句話橫跨兩頁的中間。", "a0", "這句話橫"),
    ("整章都找不到的句子。", "a0", "章首"),
])
async def test_library_anchor_device_sentence(runtime, monkeypatch, sentence, expect_anchor, expect_start):
    mx, p, c, spoken = runtime
    texts = ["章首。這句話橫跨", "兩頁的中間。", "前文。第三頁才出現的句子。"]
    pages = [{"text": t, "anchor": f"a{i}", "chapter_index": 2, "book_end": i == 2} for i, t in enumerate(texts)]
    c.reader_book = {"book_id": "b", "book_title": "書"}
    mx.STORE.put("b", {**c.reader_book, "chapter_index": 2, "anchor": "l1/2/0", "sentence": sentence})
    at = [0]

    async def read(conn, tool, direction, seek=None, **kw):
        if direction == "next":
            at[0] += 1
        elif seek:
            at[0] = int(seek[1:]) if seek.startswith("a") else 0
        return pages[at[0]]

    monkeypatch.setattr(mx, "_read", read)
    page, text, skip = await mx._resume_page(c, "device", pages[0])
    assert page["anchor"] == expect_anchor and text.startswith(expect_start)
    assert page["text"][rp.skip_nonspace(page["text"], skip):] == text


def _stream_conn(p, c, monkeypatch, ok=True):
    """串流裝置替身：記錄 MCP 呼叫；對話已結束（不在念、LLM 已回覆）。"""
    c.config = {"server": {"websocket": "ws://10.0.0.9:8000/xiaozhi/v1/", "http_port": 8003}}
    c.device_id = "dev-1"
    c.mcp_client = types.SimpleNamespace(has_tool=lambda name: name in (p.DEVICE_STREAM, p.DEVICE_STREAM_STOP))
    calls = []

    async def call(conn, client, tool, args, timeout):
        calls.append((tool, json.loads(args)))
        if tool == p.DEVICE_STREAM_STOP:
            return json.dumps({"ok": False, "error": "not streaming"})
        return json.dumps({"ok": ok} if ok else {"ok": False, "error": "busy"})

    monkeypatch.setattr(p, "call_mcp_tool", call)
    monkeypatch.setattr(p, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(p, "STREAM_START_IDLE", 0.003)
    monkeypatch.setattr(p, "STREAM_RESUME_IDLE", 0.003)
    monkeypatch.setattr(p, "STREAM_CONN_WAIT", 0.05)
    monkeypatch.setattr(p, "STREAM_RESUME_MAX_WAIT", 2)
    library_stream.SESSIONS.clear()
    library_stream.ENDED.clear()
    library_stream.register(c)
    return calls


def _turn_over(c, text="好"):
    c.client_is_speaking = False
    c.dialogue.dialogue.append(types.SimpleNamespace(role="assistant", content=text))


def _sid(url):
    return url.rsplit("/", 1)[1].removesuffix(".mp3")


@pytest.mark.asyncio
@pytest.mark.parametrize("ok", [True, False])
async def test_play_book_stream(runtime, monkeypatch, ok):
    mx, p, c, spoken = runtime
    calls = _stream_conn(p, c, monkeypatch, ok)
    c.dialogue.dialogue.append(types.SimpleNamespace(role="user", content="念星海遠航第二章"))
    fallback = []

    async def resume_turn(conn, tool):
        fallback.append((tool, mx.STORE.get(conn.reader_source.book["id"])["chapter_index"]))
    monkeypatch.setattr(mx, "_resume_turn", resume_turn)
    response = await p.play_book(c, "星海遠航", "2")
    # 先念簡短確認；這輪還沒結束（最後一則是使用者的話）不能叫裝置，否則對話音訊會把串流搶走
    assert response.action == p.Action.RESPONSE and response.response.startswith("好，開始念《測試書：星海遠航》第二章")
    task = p._WATCH["dev-1"]
    await asyncio.sleep(0.02)
    assert not calls
    _turn_over(c, response.response)
    assert await task == ("streaming" if ok else "fallback")
    (tool, args), = calls
    sid = _sid(args["url"])
    assert tool == p.DEVICE_STREAM and args["url"].startswith("http://10.0.0.9:8003/v1/library/stream/")
    if ok:
        session = library_stream.SESSIONS[sid]
        assert session.chapter_index == 2 and session.segments[0][1] is None and session.turn == "one"
        assert c.reader_book["book_id"] == p._library().books()[0]["id"]
    else:
        assert sid not in library_stream.SESSIONS and fallback == [(source.TOOL, 2)]  # 退回 L1 從第三章（idx 2）念
    await cancel(c)


@pytest.mark.asyncio
async def test_stream_start_superseded_by_new_turn(runtime, monkeypatch):
    mx, p, c, spoken = runtime
    calls = _stream_conn(p, c, monkeypatch)
    c.dialogue.dialogue.append(types.SimpleNamespace(role="user", content="念星海遠航"))
    await p.play_book(c, "星海遠航", "2")
    task = p._WATCH["dev-1"]
    c.sentence_id = "next-question"  # 確認語還沒念完使用者又按鍵說話
    assert await task == "superseded" and not calls and not library_stream.SESSIONS


async def _streaming(p, c, monkeypatch):
    calls = _stream_conn(p, c, monkeypatch)
    _turn_over(c)
    await p.play_book(c, "星海遠航", "2")
    assert await p._WATCH["dev-1"] == "streaming"
    return calls, library_stream.SESSIONS[_sid(calls[-1][1]["url"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("said, expect", [("現在幾點", "resumed"), ("先暫停一下", "paused")])
async def test_preempt_auto_resume(runtime, monkeypatch, said, expect):
    mx, p, c, spoken = runtime
    calls, session = await _streaming(p, c, monkeypatch)
    # 使用者按鍵說話：裝置停播回報 preempt；對話結束安靜 3 秒才接續
    c.client_have_voice = True
    library_stream.write_progress(session, session.segments[2][1])  # handle_stop 依 played_bytes 寫的進度
    session.on_stop(session, "preempt")
    task = p._WATCH["dev-1"]
    await asyncio.sleep(0.02)
    assert not task.done()
    c.client_have_voice = False
    c.dialogue.dialogue += [types.SimpleNamespace(role="user", content=said),
                            types.SimpleNamespace(role="assistant", content="答")]
    assert await task == expect
    if expect == "resumed":
        new = library_stream.SESSIONS[_sid(calls[-1][1]["url"])]
        assert new.sid != session.sid and new.chapter_index == 2 and new.segments[0][1] is None
        assert new.segments[1][0] == session.segments[2][0]  # 章名後就是被打斷那句
    else:
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_pause_cancels_auto_resume(runtime, monkeypatch):
    mx, p, c, spoken = runtime
    calls, session = await _streaming(p, c, monkeypatch)
    c.client_have_voice = True
    session.on_stop(session, "preempt")
    task = p._WATCH["dev-1"]
    response = await p.book_control(c, "pause")
    assert "暫停" in response.response and calls[-1][0] == p.DEVICE_STREAM_STOP
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "dev-1" not in p._WATCH


@pytest.mark.asyncio
async def test_preempt_without_live_conn(runtime, monkeypatch):
    mx, p, c, spoken = runtime
    calls, session = await _streaming(p, c, monkeypatch)
    c.stop_event.set()  # 對話頁已關
    session.on_stop(session, "preempt")
    assert await p._WATCH["dev-1"] == "no_conn" and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action, rec_index, sentence, expect", [
    ("next", 1, "第一句", 2), ("prev", 2, "第一句", 1), ("next", 2, "", 2), ("resume", 1, "第一句", 1)])
async def test_book_control_chapters(runtime, monkeypatch, action, rec_index, sentence, expect):
    mx, p, c, spoken = runtime
    calls, session = await _streaming(p, c, monkeypatch)
    # 進度：念到 rec_index 章某句；sentence 空＝上一章念完、進度停在章首
    mx.STORE.put(session.book["book_id"], {**session.book, "chapter": "", "chapter_index": rec_index,
                                           "anchor": f"l1/{rec_index}/0", "skip": 0, "sentence": sentence})
    del c.reader_book  # 新的對話連線：從這台裝置最近的串流找書
    response = await p.book_control(c, action)
    assert response.response.startswith("好，開始念")
    assert await p._WATCH["dev-1"] == "streaming"
    assert library_stream.SESSIONS[_sid(calls[-1][1]["url"])].chapter_index == expect


@pytest.mark.asyncio
async def test_book_control_bounds(runtime, monkeypatch):
    mx, p, c, spoken = runtime
    calls, session = await _streaming(p, c, monkeypatch)
    mx.STORE.put(session.book["book_id"], {**session.book, "chapter": "", "chapter_index": 0,
                                           "anchor": "l1/0/0", "skip": 0, "sentence": "x"})
    response = await p.book_control(c, "prev")
    assert "第一章" in json.loads(response.result)["message"]
    mx.STORE.put(session.book["book_id"], {**session.book, "chapter": "", "chapter_index": 2,
                                           "anchor": "l1/2/0", "skip": 3, "sentence": "x"})
    response = await p.book_control(c, "next")
    assert "最後一章" in json.loads(response.result)["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_title", [True, False])
async def test_resume_imports_offline_position(runtime, monkeypatch, lib, same_title):
    """P3：裝置離線時改播過 SD 有聲書；「繼續念」前 server 用 self.book.status 取回位置寫成進度。"""
    mx, p, c, spoken = runtime
    calls = _stream_conn(p, c, monkeypatch)
    book = p._candidates(lib, "星海遠航")[0]
    src = source.LibrarySource(lib, book)
    src.goto(1)
    sentences = rp.split_sentences(src.text)
    start, target = sentences[len(sentences) // 2]
    ratio = (rp.nonspace_count(src.text[:start]) + 1) / rp.nonspace_count(src.text)  # 落在目標句裡
    title = lib.to_trad(book["title"]) if same_title else "別本書"
    offline = {"title": title, "number": src.chapters[1]["number"], "ratio": ratio}
    device = p.call_mcp_tool

    async def call(conn, client, tool, args, timeout):
        if tool == p.DEVICE_STREAM_STATUS:
            calls.append((tool, {}))
            return json.dumps({"playing": False, "offline": offline})
        return await device(conn, client, tool, args, timeout)

    monkeypatch.setattr(p, "call_mcp_tool", call)
    monkeypatch.setattr(p.library_stream, "SESSIONS", {})
    before = mx.STORE.get(book["id"])
    response = await p.play_book(c, "星海遠航")
    assert response.action == p.Action.RESPONSE and calls[0][0] == p.DEVICE_STREAM_STATUS
    rec = mx.STORE.get(book["id"])
    if same_title:
        assert rec["chapter_index"] == 1 and rec["sentence"] == target[:24] and rec["anchor"] == f"l1/1/{start}"
        session = next(iter(p.library_stream.SESSIONS.values()))
        assert session.chapter_index == 1 and session.first["sentence"] == rp.split_sentences(src.text[start:])[0][1][:24]
    else:
        assert rec == before  # 書名不同：不動 server 進度
    p._cancel_watch("dev-1")


@pytest.mark.asyncio
async def test_preempt_without_question_does_not_resume(runtime, monkeypatch):
    """搶占後只開了百問頁、沒說話（或裝置自己搶不到音訊）：不自動接續，避免循環。"""
    mx, p, c, spoken = runtime
    calls, session = await _streaming(p, c, monkeypatch)
    session.on_stop(session, "preempt")
    assert await p._WATCH["dev-1"] == "no_talk" and len(calls) == 1


@pytest.mark.asyncio
async def test_auto_resume_capped_per_chapter(runtime, monkeypatch):
    """同一章 2 分鐘內只自動接續一次；第二次被打斷就停下等使用者說繼續念。"""
    mx, p, c, spoken = runtime
    p._AUTO_RESUMED.clear()
    calls, session = await _streaming(p, c, monkeypatch)
    results = []
    for _ in range(2):
        c.client_have_voice = True  # 使用者按鍵說話中
        library_stream.write_progress(session, session.segments[2][1])  # handle_stop 依 played_bytes 寫的進度
        session.on_stop(session, "preempt")
        task = p._WATCH["dev-1"]
        await asyncio.sleep(0.02)
        c.client_have_voice = False
        c.dialogue.dialogue += [types.SimpleNamespace(role="user", content="現在幾點"),
                                types.SimpleNamespace(role="assistant", content="十點")]
        results.append(await task)
        session = library_stream.SESSIONS[_sid(calls[-1][1]["url"])]
    assert results == ["resumed", "capped"] and len(calls) == 2


def _show_conn(p, c, monkeypatch, has_book=True):
    """2.0.127 裝置替身：self.book.stream 有 show 參數、裝置書庫有同一本書。"""
    calls = _stream_conn(p, c, monkeypatch)
    book = p._library().books()[0]
    tools = (p.DEVICE_STREAM, p.DEVICE_STREAM_STOP, p.DEVICE_OPEN, p.DEVICE_LIST, p.DEVICE_READ)
    c.mcp_client = types.SimpleNamespace(has_tool=lambda name: name in tools,
                                         tools={p.DEVICE_STREAM: {"inputSchema": {"properties": {"url": {}, "show": {}}}}})

    async def call(conn, client, tool, args, timeout):
        args = json.loads(args)
        calls.append((tool, args))
        if tool == p.DEVICE_LIST:
            return json.dumps({"books": [{"title": book["title"]}] if has_book else []})
        if tool == p.DEVICE_OPEN:
            return json.dumps({"ok": True, "found": has_book})
        if tool == p.DEVICE_READ:
            return json.dumps({"book_title": book["title"], "toc_n": book["chapter_count"]})
        return json.dumps({"ok": True, "show": bool(args.get("show"))})

    monkeypatch.setattr(p, "call_mcp_tool", call)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("has_book, background, show", [(True, False, True), (False, False, False), (True, True, False)])
async def test_play_book_show_reader(runtime, monkeypatch, has_book, background, show):
    """裝置有這本書：先把裝置進度移到同章，串流帶 show=true 開閱讀畫面跟讀；沒這本或說背景播放就回首頁播。"""
    mx, p, c, spoken = runtime
    calls = _show_conn(p, c, monkeypatch, has_book)
    _turn_over(c)
    await p.play_book(c, "星海遠航", "2", background=background)
    assert await p._WATCH["dev-1"] == "streaming"
    stream = [a for t, a in calls if t == p.DEVICE_STREAM]
    assert len(stream) == 1 and stream[0].get("show", False) is show
    seeks = [a["seek"] for t, a in calls if "seek" in a]
    assert seeks == (["s2/0/0/1"] if show else [])
    if show:  # 自動接續（新連線）沿用 show，先選回同一本書
        session = library_stream.SESSIONS[_sid(stream[0]["url"])]
        new = await session.restart()
        assert await p._send_stream(c, new)
        assert calls[-1][1]["show"] is True


@pytest.mark.asyncio
async def test_read_page_resume_hands_off_to_stream(runtime, monkeypatch):
    """串流裝置上 LLM 選 self.reader.read_page(resume) 而書庫有這本：改走 play_book，跟「念某本書」一致。"""
    mx, p, c, spoken = runtime
    book = p._library().books()[0]
    _stream_conn(p, c, monkeypatch)
    page = mx._parse_page(json.dumps({"text": "x", "anchor": "s1/0/0/1", "book_title": book["title"],
                                      "toc_n": book["chapter_count"], "chapter_index": 1}))
    handed = await mx._stream_handoff(c, {"direction": "resume", "mode": "chapter"}, page)
    assert handed.action == p.Action.RESPONSE and "開始念" in handed.response and "dev-1" in p._WATCH
    assert await mx._stream_handoff(c, {"direction": "next", "mode": "page"}, page) is None  # 念下一頁照舊
    await cancel(c)
    p._cancel_watch("dev-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("stay_anchor, outcome", [("a1", "moved"), ("a0", "stuck"), (None, "closed")])
async def test_next_page_timeout_fallback(runtime, monkeypatch, stay_anchor, outcome):
    """read_page next 逾時：stay 看到已翻頁就用那頁；沒翻再翻一次仍逾時就丟 PageStuck；連線已斷回 None。"""
    mx, p, c, spoken = runtime
    c.reader_page_anchor, c.reader_page_index = "a0", 2
    calls = []

    async def read(conn, tool, timeout=30, **kw):
        calls.append(kw["direction"])
        if kw["direction"] == "next":
            if stay_anchor is None:
                conn.stop_event.set()
            raise TimeoutError("工具调用请求超时")
        return {"text": "新頁", "anchor": stay_anchor, "chapter_index": 2, "chapter_end": False, "book_end": False}

    monkeypatch.setattr(mx, "_read", read)
    if outcome == "stuck":
        with pytest.raises(mx.PageStuck):
            await mx._next_page(c, "device")
        assert calls == ["next", "stay", "next", "stay"]
    else:
        page = await mx._next_page(c, "device")
        assert (page is None) if outcome == "closed" else page["anchor"] == "a1"


def test_quiet_loose_ignores_stuck_mic_flags(runtime, monkeypatch):
    # 百問頁 hold-through 聆聽時收音旗標可能一直亮：嚴格條件等不到，寬鬆條件只看說話中與最後一則對話
    _, plugin, conn, _ = runtime
    monkeypatch.setattr(plugin.reader, "_playback_idle", lambda c: True)
    conn.client_is_speaking, conn.client_have_voice, conn.asr_audio = False, True, [b"x"]
    conn.dialogue = types.SimpleNamespace(dialogue=[types.SimpleNamespace(role="assistant")])
    assert not plugin._quiet(conn)
    assert plugin._quiet(conn, loose=True)
    conn.dialogue.dialogue.append(types.SimpleNamespace(role="user"))
    assert not plugin._quiet(conn, loose=True)


@pytest.mark.asyncio
async def test_book_auto_chapters_setting(runtime):
    """v5：語音設定章末自動接續章數，依裝置記在 library.db；新 session 依設定決定章末接不接。"""
    mx, p, c, spoken = runtime
    c.device_id = "DEV-1"
    assert "最多連續念5章" in (await p.book_auto_chapters(c)).response  # 預設 5
    assert "一直念" in (await p.book_auto_chapters(c, 0)).response
    assert p._auto_chapters("dev-1") == 0 and mx.STORE.get_setting("dev-1", "auto_chapters") == "0"
    assert (await p.book_auto_chapters(c, 99)).action == p.Action.REQLLM  # 超出範圍不寫
    assert "只念一章" in (await p.book_auto_chapters(c, 1)).response
    await p.book_auto_chapters(c, 2)
    lib = p._library()
    book = next(b for b in lib.books() if b["chapter_count"] >= 3)
    src = source.LibrarySource(lib, book)
    src.goto(0)
    first = p._new_session(c, lib, book, src)
    assert first.round_n == 1 and first.auto_next
    second = await first.restart(1, round_n=2)
    assert not second.auto_next and "已連續念了2章" in second.segments[-1][0]
    for s in (first, second):
        library_stream.SESSIONS.pop(s.sid, None)


@pytest.mark.asyncio
async def test_continue_by_key_v6(runtime, monkeypatch):
    """v6 BOOT 雙擊：書依 sid → 裝置最近串流 → 最近進度；從進度續、本輪從 1 算；閱讀畫面同一本才 show。"""
    mx, p, c, spoken = runtime
    monkeypatch.setattr(p.library_stream, "SESSIONS", {})
    monkeypatch.setattr(p.library_stream, "ENDED", {})
    lib = p._library()
    book = next(b for b in lib.books() if b["chapter_count"] >= 3)
    assert await p._continue("dev-9") is None  # 沒有串流、沒有進度
    src = source.LibrarySource(lib, book)
    src.goto(2)
    mx.STORE.put(book["id"], {"book_title": book["title"], "chapter": src.chapters[2]["title"], "chapter_index": 2,
                              "anchor": "l1/2/0", "skip": 0, "sentence": ""})
    # server 重啟後：沒有串流紀錄，用最近寫過的進度
    new, show = await p._continue("dev-9", "")
    assert new.chapter_index == 2 and new.round_n == 1 and new.device_id == "dev-9" and not show
    # 裝置最近一條串流（本輪已第 3 章）：同一本、本輪歸零；閱讀畫面是這本就 show
    new.round_n = 3
    p.library_stream.ENDED[new.sid] = p.library_stream.SESSIONS.pop(new.sid)
    again, show = await p._continue("dev-9", lib.to_trad(book["title"]))
    assert again.book["book_id"] == book["id"] and again.round_n == 1 and show
    assert not (await p._continue("dev-9", "別本書"))[1]
    # 對話後自動接續還在等：按鍵開了新串流就作廢
    waiting = asyncio.ensure_future(asyncio.sleep(10))
    p._WATCH["dev-9"] = waiting
    await p._continue("dev-9")
    await asyncio.sleep(0)
    assert waiting.cancelled()
    # 沒有串流、也沒有進度，但閱讀畫面開著書庫裡的書：念那本並跟讀（使用者要看著文字聽）
    monkeypatch.setattr(p, "_device_last_session", lambda d: None)
    monkeypatch.setattr(mx.STORE, "latest", lambda: None)
    assert await p._continue("dev-8", "") is None
    picked, show = await p._continue("dev-8", lib.to_trad(book["title"]))
    assert picked.book["book_id"] == book["id"] and show
