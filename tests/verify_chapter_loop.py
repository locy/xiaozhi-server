"""容器內驗證連續朗讀迴圈（mock read_page，不碰裝置）：章末、書尾、打斷三種停法與打斷退頁；
續聽：打斷後對話結束自動接續、說暫停不接、沒有新一輪不接、resume 定位（章名＋停頓＋中斷那句）。
用法：docker exec -i xiaozhi-esp32-server python - < tests/verify_chapter_loop.py
"""
import asyncio
import json
import queue
import sys
import threading
import types

sys.path.insert(0, "/opt/xiaozhi-esp32-server")
import core.providers.tools.device_mcp.mcp_executor as mx  # noqa: E402

mx.CHAPTER_POLL_SECONDS = 0.01
mx.CHAPTER_IDLE_SECONDS = 0.03
mx.AUTO_RESUME_IDLE_SECONDS = 0.05
mx.AUTO_RESUME_MAX_WAIT = 1.0


class Log:
    def bind(self, **_):
        return self

    def info(self, *_):
        pass

    error = warning = info


class TTS:
    def __init__(self):
        self.tts_text_queue = queue.Queue()
        self.tts_audio_queue = queue.Queue()
        self.spoken = []

    def tts_one_sentence(self, conn, content_type, content_detail=None, sentence_id=None):
        self.spoken.append(content_detail)

    def store_tts_text(self, *_):
        pass


class Conn:
    def __init__(self):
        self.tts = TTS()
        self.logger = Log()
        self.client_abort = False
        self.client_is_speaking = True
        self.sentence_id = "s1"
        self.calling = True
        self.mcp_client = object()
        self.stop_event = threading.Event()
        self.client_have_voice = False
        self.dialogue = types.SimpleNamespace(dialogue=[])


async def drain(conn):
    # 假播放：一直把文字佇列清掉，模擬 TTS 念完
    while True:
        while not conn.tts.tts_text_queue.empty():
            conn.tts.tts_text_queue.get_nowait()
        await asyncio.sleep(0.005)


def make_device(pages, calls, on_call=None):
    async def fake_call(conn, client, name, args, timeout=30):
        a = json.loads(args)
        calls.append(a["direction"])
        if on_call:
            on_call(conn, len(calls))
        if a["direction"] == "prev":
            return "{}"
        return json.dumps(pages.pop(0))
    return fake_call


async def run(pages, on_call=None):
    conn, calls = Conn(), []
    mx.call_mcp_tool = make_device(list(pages), calls, on_call)
    stops = []

    async def fake_stop(c):
        stops.append(1)
    mx._send_stop = fake_stop
    d = asyncio.ensure_future(drain(conn))
    reason = await asyncio.wait_for(mx.chapter_loop(conn, "self_reader_read_page", "s1", True), 5)
    d.cancel()
    return reason, conn, calls, stops


def page(text, ce=False, be=False):
    return {"text": text, "chapter_end": ce, "book_end": be}


async def main():
    # 1. 翻進下一章（text 空、chapter_end）：不念正文，念「本章念完、下一章是…」提示
    r, c, calls, stops = await run([page("二"), page("三"), dict(page("", ce=True), chapter="第二章 雨落")])
    assert r == "chapter_end" and c.tts.spoken[:2] == ["二", "三"] and calls == ["next"] * 3 and stops == [], (r, c.tts.spoken, calls)
    assert c.tts.spoken[2].startswith("這一章念完了。下一章是第二章 雨落"), c.tts.spoken  # 跨章提示
    assert c.calling is False

    # 2. 書尾：最後一頁要念，calling 先關讓 LAST 送 stop
    r, c, calls, stops = await run([page("二"), page("末頁", ce=True, be=True)])
    assert r == "book_end" and c.tts.spoken == ["二", "末頁"] and stops == [] and c.calling is False, (r, c.tts.spoken)

    # 3. 第二次翻頁途中被喚醒打斷：那頁不念，並退回一頁
    def abort_on_2(conn, n):
        if n == 2:
            conn.client_abort = True
    r, c, calls, _ = await run([page("二"), page("三"), page("四")], abort_on_2)
    assert r == "interrupted" and c.tts.spoken == ["二"] and calls == ["next", "next", "prev"], (r, c.tts.spoken, calls)

    # 3b. 裝置斷線（stop_event）：不再翻頁，也不再記進度
    import threading

    def disconnect(conn, n):
        conn.stop_event = threading.Event()
        conn.stop_event.set()
    r, c, calls, _ = await run([page("二"), page("三")], disconnect)
    assert r == "closed" and calls == ["next"], (r, calls)
    c.reader_tracker = mx.rp.Tracker()
    mx.reader_mark(c, "二")  # 斷線後不寫進度、不出錯

    # 4. 新一輪對話（sentence_id 換了）：等播放時就停，不再翻頁
    def new_turn(conn, n):
        conn.sentence_id = "s2"
    r, c, calls, _ = await run([page("二"), page("三")], new_turn)
    assert r == "interrupted" and calls == ["next", "prev"], (r, calls)

    # 5. 舊韌體純文字：當單頁，不連續
    assert mx._parse_page("純文字")["chapter_end"] is True
    print("chapter loop OK")
    await auto_resume_cases()
    await resume_position_case()
    print("auto resume OK")


async def auto_resume_cases():
    calls = []

    async def fake_resume(conn, tool):
        calls.append(tool)
    mx._resume_turn = fake_resume

    # 新一輪對話（sentence_id 換了）結束、安靜超過門檻 → 接續
    c = Conn()
    c.reader_tracker = object()
    t = asyncio.ensure_future(mx._auto_resume(c, "tool", "s1"))
    await asyncio.sleep(0.05)
    c.sentence_id = "s2"
    c.client_is_speaking = False
    assert await asyncio.wait_for(t, 2) == "resumed" and calls == ["tool"]

    # 對話中說暫停 → 不接
    c = Conn()
    c.reader_tracker = object()
    c.sentence_id, c.client_is_speaking = "s2", False
    c.dialogue.dialogue.append(types.SimpleNamespace(role="user", content="先暫停一下"))
    assert await asyncio.wait_for(mx._auto_resume(c, "tool", "s1"), 2) == "paused"

    # 只按鍵沒說話（沒有新一輪）→ 逾時不接
    c = Conn()
    c.reader_tracker = object()
    assert await asyncio.wait_for(mx._auto_resume(c, "tool", "s1"), 3) == "timeout"

    # 已開始別的朗讀（tracker 換了）→ 放棄
    c = Conn()
    c.reader_tracker = object()
    t = asyncio.ensure_future(mx._auto_resume(c, "tool", "s1"))
    await asyncio.sleep(0.05)
    c.reader_tracker = object()
    assert await asyncio.wait_for(t, 2) == "superseded"


async def resume_position_case():
    # server 進度：頁首 s1/0/0/1、跳過「第一章風起他抬頭說：「走吧！」」→ 從「大家都笑了。」重念；先排章名＋靜音
    store = {}

    class Store:
        path = ":memory:"  # 沒有 books 表 → 走裝置 toc

        def get(self, bid):
            return store.get(bid)

        def put(self, bid, rec):
            store[bid] = rec
    mx.STORE = Store()
    mx._BOOK_IDS.clear()
    text = "他抬頭說：「走吧！」大家都笑了。天色漸暗。"
    page_now = {"text": "別頁", "chapter_end": False, "book_end": False, "anchor": "s1/0/90/0",
                "book_title": "測試書", "toc_n": 2, "chapter": "第一章 風起", "chapter_index": 1}
    page_seek = dict(page_now, text=text, anchor="s1/0/0/1")
    seen = []

    async def fake_call(conn, client, name, args, timeout=30):
        a = json.loads(args)
        seen.append(a)
        if a.get("toc"):
            return json.dumps(dict(page_now, toc=["內容簡介", "第一章 風起"]))
        if a.get("seek"):
            return json.dumps(page_seek)
        return json.dumps(page_now)
    mx.call_mcp_tool = fake_call
    bid = mx.make_book_id("測試書", ["內容簡介", "第一章 風起"])
    store[bid] = {"anchor": "s1/0/0/1", "skip": mx.rp.nonspace_count("他抬頭說：「走吧！」")}
    c = Conn()
    page, spoken = await mx._prepare_reading(c, "tool", dict(page_now), resume=True)
    assert spoken == "大家都笑了。天色漸暗。", spoken
    assert [x for x in seen if x.get("seek")] == [{"direction": "stay", "seek": "s1/0/0/1"}]
    queued = []
    while not c.tts.tts_text_queue.empty():
        queued.append(c.tts.tts_text_queue.get_nowait())
    assert queued and queued[-1].content_type.name == "FILE", queued  # 章名後接靜音
    assert c.tts.spoken == ["第一章 風起。"], c.tts.spoken
    # 播到「天色漸暗」時寫進度：skip 累加
    mx.reader_mark(c, "第一章風起")
    mx.reader_mark(c, "大家都笑了")
    mx.reader_mark(c, "天色漸暗")
    assert store[bid]["skip"] == mx.rp.nonspace_count("他抬頭說：「走吧！」大家都笑了。"), store[bid]
    assert store[bid]["anchor"] == "s1/0/0/1" and store[bid]["chapter"] == "第一章 風起"


asyncio.run(main())
