"""L2 書庫串流主機端測試：位元組→句子、stop 進度、404/409/422、MP3 frame 格式。
執行：python -m pytest -q tests/test_library_stream.py
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "patches"))

import library_stream as ls  # noqa: E402
import reader_progress as rp  # noqa: E402

BOOK = {"book_id": "b1", "book_title": "測試書"}
TEXT = "第一章 開始\n他走進門。她說：「你好！」\n……\n最後一句。"


async def fake_synth(text):
    return b"A" * (100 + len(text))  # 長度依文字，方便算位元組


def make(tmp_path, offset=0, nxt="第二章 續"):
    store = rp.ProgressStore(str(tmp_path / "p.db"))
    return ls.create_session(BOOK, 0, "第一章 開始", TEXT, offset, store, nxt, fake_synth), store


def test_segments_title_once_and_skip(tmp_path):
    s, _ = make(tmp_path)
    texts = [t for t, _ in s.segments]
    assert texts[0] == "第一章 開始" and texts.count("第一章 開始") == 1
    assert "……" not in texts  # 純標點略過
    recs = [r for _, r in s.segments if r]
    assert [r["sentence"] for r in recs] == ["他走進門。", "她說：「你好！」", "最後一句。"]
    assert recs[0]["anchor"] == "l1/0/0" and recs[0]["skip"] == rp.nonspace_count("第一章 開始\n")
    assert texts[-1].startswith("第一章 開始念完了。下一章是第二章 續")


def test_resume_offset_anchor(tmp_path):
    off = TEXT.index("她說")
    s, _ = make(tmp_path, off)
    recs = [r for _, r in s.segments if r]
    assert recs[0]["anchor"] == f"l1/0/{off}" and recs[0]["skip"] == 0 and recs[0]["sentence"] == "她說：「你好！」"
    assert s.segments[0][1] is None  # 續聽也先念章名


def test_record_at():
    s = ls.Session("x", BOOK, 0, "c", [("t", None), ("a", {"sentence": "A"}), ("b", {"sentence": "B"})], None)
    s.marks = [(500, {"sentence": "A"}), (900, {"sentence": "B"})]
    assert s.record_at(0)["sentence"] == "A"  # 還在章名：記第一句
    assert s.record_at(499)["sentence"] == "A"
    assert s.record_at(500)["sentence"] == "A"
    assert s.record_at(899)["sentence"] == "A"
    assert s.record_at(900)["sentence"] == "B"
    assert s.record_at(10**9)["sentence"] == "B"


def test_silence_frame():
    assert len(ls.FRAME) == 144 and ls.FRAME[:2] == b"\xff\xf3"
    assert len(ls.silence(0.3)) == 13 * 144 and len(ls.silence(0.5)) == 21 * 144


def test_base_url_uses_websocket_host():
    cfg = {"server": {"websocket": "ws://10.1.2.3:8000/xiaozhi/v1/", "http_port": 8003}}
    assert ls.base_url(cfg) == "http://10.1.2.3:8003"
    assert ls.base_url({"server": {"websocket": "ws://你的ip:8000/xiaozhi/v1/"}}).endswith(":8003")


@pytest.fixture
async def client(aiohttp_client):
    from aiohttp import web

    app = web.Application()
    app.add_routes(ls.routes())
    return await aiohttp_client(app)


async def test_stream_and_stop(client, tmp_path):
    s, store = make(tmp_path)
    r = await client.get(f"/v1/library/stream/{s.sid}.mp3")
    assert r.status == 200 and r.headers["Content-Type"] == "audio/mpeg"
    assert r.headers["X-Chapter-Number"] == "1" and r.headers["X-Start-Ratio"] == "0"
    assert r.headers["X-Chapter-Chars"] == str(rp.nonspace_count(TEXT))
    body = await r.read()
    assert len(body) == s.sent and s.complete
    # 章名後 0.5 秒靜音，句間 0.3 秒
    title_len = 100 + len("第一章 開始")
    assert body[title_len:title_len + len(ls.silence(0.5))] == ls.silence(0.5)
    first_mark = s.marks[0][0]
    assert first_mark == title_len + len(ls.silence(0.5))
    # 同 sid 第二條連線 409
    assert (await client.get(f"/v1/library/stream/{s.sid}.mp3")).status == 409
    # body 錯誤 422（session 不被消耗）
    for bad in ({}, {"played_bytes": -1}, {"played_bytes": "3"}, {"played_bytes": 3, "reason": "x"}):
        resp = await client.post(f"/v1/library/stream/{s.sid}/stop", json=bad)
        assert resp.status == 422 and (await resp.json())["success"] is False
    resp = await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": s.marks[1][0] + 1,
                                                                         "reason": "pause"})
    data = await resp.json()
    # P3：章號＋章內字元比例（句首前的非空白字數 ÷ 全章非空白字數）
    ratio = round(rp.nonspace_count(TEXT[:TEXT.index("她說")]) / rp.nonspace_count(TEXT), 4)
    assert resp.status == 200 and data == {"success": True, "data": {
        "chapter_index": 0, "sentence": "她說：「你好！」", "number": 1, "ratio": ratio, "chapter": "第一章 開始"}}
    assert store.get("b1")["sentence"] == "她說：「你好！」"
    # stop 後 sid 失效
    assert (await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": 0})).status == 404


async def test_stop_end_moves_to_next_chapter(client, tmp_path):
    s, store = make(tmp_path)
    await (await client.get(f"/v1/library/stream/{s.sid}.mp3")).read()
    resp = await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": s.sent, "reason": "end"})
    assert (await resp.json())["data"] == {"chapter_index": 1, "sentence": "", "number": 2, "ratio": 0.0,
                                           "chapter": "第二章 續"}
    rec = store.get("b1")
    assert rec["anchor"] == "l1/1/0" and rec["chapter"] == "第二章 續"


async def test_stop_error_at_end_counts_as_finished(client, tmp_path):
    # 裝置讀到結尾卻回報 error：played 已到送出總量附近，仍視為念完
    s, store = make(tmp_path)
    await (await client.get(f"/v1/library/stream/{s.sid}.mp3")).read()
    await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": s.sent - 100, "reason": "error"})
    assert store.get("b1")["anchor"] == "l1/1/0"


async def test_settle_finishes_unreported_stream(client, tmp_path):
    # 整章送完、裝置沒回報 stop，使用者馬上說「繼續」：開新串流前先結案，進度指向下一章
    s, store = make(tmp_path)
    await (await client.get(f"/v1/library/stream/{s.sid}.mp3")).read()
    assert s.sent_done and not s.stopped
    ls.settle("b1")
    assert s.stopped and s.sid not in ls.SESSIONS
    assert store.get("b1")["anchor"] == "l1/1/0"


async def test_stream_header_start_ratio_from_resume_offset(client, tmp_path):
    off = TEXT.index("最後")
    s, _ = make(tmp_path, off)
    r = await client.get(f"/v1/library/stream/{s.sid}.mp3")
    head = rp.nonspace_count(TEXT[:off])
    assert r.headers["X-Start-Ratio"] == str(round(head / rp.nonspace_count(TEXT) * 10000))
    await r.read()
    # skip 從起點算：stop 換算回全章比例要加回起點前的字數
    resp = await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": s.sent - 1, "reason": "pause"})
    data = (await resp.json())["data"]
    assert data["sentence"] == "最後一句。" and data["ratio"] == round(head / rp.nonspace_count(TEXT), 4)


async def test_stop_end_incomplete_stream_keeps_sentence(client, tmp_path):
    s, store = make(tmp_path)
    s.marks = [(10, s.segments[1][1])]  # 模擬合成失敗提早結束：complete=False
    resp = await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": 50, "reason": "end"})
    assert (await resp.json())["data"]["sentence"] == "他走進門。"
    assert store.get("b1")["anchor"] == "l1/0/0"


async def test_unknown_sid_404(client):
    assert (await client.get("/v1/library/stream/deadbeef.mp3")).status == 404
    resp = await client.post("/v1/library/stream/deadbeef/stop", json={"played_bytes": 0})
    assert resp.status == 404 and (await resp.json())["error"]["code"] == "STREAM_NOT_FOUND"


async def test_resume_issues_new_stream(client, tmp_path):
    s, store = make(tmp_path)
    stops = []
    s.on_stop = lambda sess, reason: stops.append(reason)

    async def restart(chapter_index=None):
        return make(tmp_path, TEXT.index("她說"))[0]

    s.restart = restart
    resp = await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": 0, "reason": "preempt"})
    assert resp.status == 200 and stops == ["preempt"] and s.sid in ls.ENDED
    resp = await client.post(f"/v1/library/stream/{s.sid}/resume")
    data = (await resp.json())["data"]
    new_sid = data["url"].rsplit("/", 1)[1].removesuffix(".mp3")
    assert resp.status == 200 and data["url"].startswith("http://127.0.0.1:") and new_sid in ls.SESSIONS
    assert data["title"] == "測試書" and data["chapter"] == "第一章 開始"
    # 新串流照樣先念章名、從被打斷那句開始
    assert ls.SESSIONS[new_sid].segments[1][0] == "她說：「你好！」"
    assert (await client.post("/v1/library/stream/deadbeef/resume")).status == 404


def test_register_live_conn():
    import threading
    import types

    class Conn(types.SimpleNamespace):
        pass

    conn = Conn(device_id="AA:BB", stop_event=threading.Event())
    ls.register(conn)
    assert ls.live_conn("aa:bb") is conn
    conn.stop_event.set()
    assert ls.live_conn("aa:bb") is None


async def test_position_interpolates_within_sentence(client, tmp_path):
    s, _ = make(tmp_path)
    await (await client.get(f"/v1/library/stream/{s.sid}.mp3")).read()
    total = rp.nonspace_count(TEXT)
    (b0, r0), (b1, r1) = s.marks[0], s.marks[1]

    async def ratio(played):
        resp = await client.post(f"/v1/library/stream/{s.sid}/position", json={"played_bytes": played})
        data = (await resp.json())["data"]
        assert resp.status == 200 and data["chapter_index"] == 0 and data["number"] == 1
        return data["ratio"]

    assert await ratio(0) == 0.0  # 還在章名
    assert await ratio(b0) == round(r0["skip"] / total, 4)
    mid = round((r0["skip"] + (r1["skip"] - r0["skip"]) / 2) / total, 4)
    assert await ratio(b0 + (b1 - b0) // 2) == pytest.approx(mid, abs=0.002)  # 句子內依位元組內插
    assert await ratio(b1) == round(r1["skip"] / total, 4)
    assert (await client.post(f"/v1/library/stream/{s.sid}/position", json={"played_bytes": -1})).status == 422
    assert (await client.post("/v1/library/stream/deadbeef/position", json={"played_bytes": 1})).status == 404


async def test_resume_chapter_delta(client, tmp_path):
    """v4：實體鍵換章，resume 帶 chapter_delta 以舊串流那一章 ±1 開章首；超出範圍 409。"""
    asked = []

    def with_restart(s):
        async def restart(chapter_index=None):
            asked.append(chapter_index)
            index = s.chapter_index if chapter_index is None else chapter_index
            return ls.create_session(BOOK, index, f"第{index + 1}章", TEXT, 0, s.store, None, fake_synth)
        s.restart = restart
        return s

    s = with_restart(make(tmp_path)[0])  # 第 0 章，有下一章
    # 播放中就換章：舊串流不動，由裝置拿到新 url 後自己 stop(reason=switch)
    resp = await client.post(f"/v1/library/stream/{s.sid}/resume", json={"chapter_delta": 1})
    assert resp.status == 200 and asked == [1] and (await resp.json())["data"]["chapter"] == "第2章"
    assert s.sid in ls.SESSIONS and not s.stopped
    assert (await client.post(f"/v1/library/stream/{s.sid}/stop", json={"played_bytes": 0, "reason": "switch"})).status == 200
    # 空 body（舊韌體）＝v2 續播
    resp = await client.post(f"/v1/library/stream/{s.sid}/resume", data=b"")
    assert resp.status == 200 and asked[-1] is None
    # 第 0 章沒有上一章
    resp = await client.post(f"/v1/library/stream/{s.sid}/resume", json={"chapter_delta": -1})
    assert resp.status == 409 and (await resp.json())["error"]["code"] == "NO_PREV_CHAPTER"
    # 最後一章沒有下一章
    last = with_restart(make(tmp_path, nxt=None)[0])
    resp = await client.post(f"/v1/library/stream/{last.sid}/resume", json={"chapter_delta": 1})
    assert resp.status == 409 and (await resp.json())["error"]["code"] == "NO_NEXT_CHAPTER"
    assert last.sid in ls.SESSIONS  # 拒絕時不動舊串流
    # 上一章：以舊串流那一章為準
    mid = with_restart(ls.create_session(BOOK, 3, "第4章", TEXT, 0, s.store, "第5章", fake_synth))
    await client.post(f"/v1/library/stream/{mid.sid}/stop", json={"played_bytes": 0, "reason": "switch"})
    resp = await client.post(f"/v1/library/stream/{mid.sid}/resume", json={"chapter_delta": -1})
    assert resp.status == 200 and asked[-1] == 2
    for bad in ({"chapter_delta": 2}, {"chapter_delta": True}, [1], "x"):
        assert (await client.post(f"/v1/library/stream/{mid.sid}/resume", json=bad)).status == 422


async def test_resume_auto_v5(client, tmp_path):
    """v5：章末自動接續 reason=auto，本輪章數 +1；到上限 409 AUTO_LIMIT；user 的 resume 本輪從 1 重算。"""
    store = rp.ProgressStore(str(tmp_path / "p.db"))
    asked = []

    def session(index, round_n=1, limit=3, nxt="下一章"):
        s = ls.create_session(BOOK, index, f"第{index + 1}章", TEXT, 0, store, nxt, fake_synth, round_n, limit)

        async def restart(chapter_index=None, round_n=1):
            asked.append((chapter_index, round_n))
            return session(s.chapter_index if chapter_index is None else chapter_index, round_n, limit)
        s.restart = restart
        return s

    first = session(0)
    assert first.auto_next and first.segments[-1][0] == "第1章念完了。"
    await client.post(f"/v1/library/stream/{first.sid}/stop", json={"played_bytes": 0, "reason": "end"})
    resp = await client.post(f"/v1/library/stream/{first.sid}/resume", json={"chapter_delta": 1, "reason": "auto"})
    assert resp.status == 200 and asked[-1] == (1, 2)
    second = ls.SESSIONS[(await resp.json())["data"]["url"].rsplit("/", 1)[1].removesuffix(".mp3")]
    third = await second.restart(2, round_n=3)
    assert not third.auto_next and "已連續念了3章，要繼續請說繼續念" in third.segments[-1][0]
    resp = await client.post(f"/v1/library/stream/{third.sid}/resume", json={"chapter_delta": 1, "reason": "auto"})
    assert resp.status == 409 and (await resp.json())["error"]["code"] == "AUTO_LIMIT"
    # 使用者雙擊換章：本輪重算
    resp = await client.post(f"/v1/library/stream/{third.sid}/resume", json={"chapter_delta": 1})
    assert resp.status == 200 and asked[-1] == (3, 1)
    # 一直念（0）永遠接；最後一章照書尾；auto 只能 +1
    forever = session(7, round_n=99, limit=0)
    assert forever.auto_next
    last = session(9, limit=0, nxt=None)
    assert not last.auto_next and "全書結束" in last.segments[-1][0]
    resp = await client.post(f"/v1/library/stream/{last.sid}/resume", json={"chapter_delta": 1, "reason": "auto"})
    assert (await resp.json())["error"]["code"] == "NO_NEXT_CHAPTER"
    for bad in ({"chapter_delta": -1, "reason": "auto"}, {"chapter_delta": 1, "reason": "x"}):
        assert (await client.post(f"/v1/library/stream/{forever.sid}/resume", json=bad)).status == 422
    # 不帶 auto_chapters（舊呼叫端）＝不自動接續，章末語照舊
    old = ls.create_session(BOOK, 0, "第1章", TEXT, 0, store, "第2章", fake_synth)
    assert not old.auto_next and old.segments[-1][0].endswith("要繼續請說繼續念。")


def test_device_settings(tmp_path):
    store = rp.ProgressStore(str(tmp_path / "p.db"))
    assert store.get_setting("dev", "auto_chapters") is None
    store.put_setting("dev", "auto_chapters", "3")
    store.put_setting("dev", "auto_chapters", "0")
    assert store.get_setting("dev", "auto_chapters") == "0" and store.get_setting("other", "auto_chapters") is None


async def test_continue_v6(client, tmp_path, monkeypatch):
    """v6：BOOT 雙擊繼續念。端點只做驗證與回應，選書交給插件登記的 CONTINUE。"""
    s, _ = make(tmp_path)
    calls = []

    async def cont(device, reading, sid, offline):
        calls.append((device, reading, sid, offline))
        return None if device == "none" else (s, reading == "測試書")

    monkeypatch.setattr(ls, "CONTINUE", None)
    assert (await client.post("/v1/library/continue", json={"device_id": "A"})).status == 503
    monkeypatch.setattr(ls, "CONTINUE", cont)
    for bad in ({}, {"device_id": 1}, {"device_id": "A", "reading": 2}, {"device_id": "A", "offline": "x"}):
        resp = await client.post("/v1/library/continue", json=bad)
        assert resp.status == 422 and (await resp.json())["error"]["code"] == "INVALID_BODY"
    resp = await client.post("/v1/library/continue", json={"device_id": "none"})
    assert resp.status == 404 and (await resp.json())["error"]["code"] == "NO_RECENT_BOOK"
    resp = await client.post("/v1/library/continue", json={"device_id": "AA:BB", "reading": "測試書", "sid": "x1",
                                                          "offline": {"title": "測試書", "number": 1, "ratio": 0.5}})
    data = (await resp.json())["data"]
    assert resp.status == 200 and data["show"] is True and data["url"].endswith(f"/v1/library/stream/{s.sid}.mp3")
    assert data["title"] == "測試書" and data["chapter"] == "第一章 開始"
    assert calls[-1] == ("aa:bb", "測試書", "x1", {"title": "測試書", "number": 1, "ratio": 0.5})
    # 裝置 id 也可放在 Device-Id 標頭（同 OTA）
    resp = await client.post("/v1/library/continue", headers={"Device-Id": "CC"})
    assert resp.status == 200 and (await resp.json())["data"]["show"] is False and calls[-1][0] == "cc"
    ls.SESSIONS.pop(s.sid, None)
