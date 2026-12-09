"""電子書續聽 P0 主機端單元測試：斷句、skip 往返、書 id 穩定、TTS 片段對齊、SQLite 進度存取。
執行：python -m pytest -q tests/test_reader_progress.py
"""

import sqlite3
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "patches"))

import book_id as bid  # noqa: E402
import reader_progress as rp  # noqa: E402

PAGE = "第一章 風起\n　　他抬頭說：「走吧！」大家都笑了。\n天色漸暗，雨落下來；路很長……\nHello world. End"


def test_split_sentences_keeps_closers_and_indexes():
    out = rp.split_sentences(PAGE)
    texts = [t for _, t in out]
    assert texts[0] == "第一章 風起"
    assert texts[1] == "他抬頭說：「走吧！」"
    assert texts[2] == "大家都笑了。"
    assert texts[3] == "天色漸暗，雨落下來；" and texts[4] == "路很長……"
    assert texts[-1] == "Hello world. End"  # 英文句點不斷句（避免縮寫、小數點誤切）
    for start, sentence in out:
        assert PAGE[start : start + len(sentence)] == sentence


def test_skip_roundtrip_every_sentence():
    for start, sentence in rp.split_sentences(PAGE):
        n = rp.nonspace_count(PAGE[:start])
        assert PAGE[rp.skip_nonspace(PAGE, n) :].startswith(sentence)


def test_skip_ignores_layout_whitespace():
    # 另一台裝置排版不同：換行、空白位置不同，非空白字元數不變
    other = PAGE.replace("\n", " \n ").replace("。", "。 ")
    for start, sentence in rp.split_sentences(PAGE):
        n = rp.nonspace_count(PAGE[:start])
        assert other[rp.skip_nonspace(other, n) :].startswith(sentence.split(" ")[0])


def test_skip_past_end():
    assert rp.skip_nonspace("abc", 10) == 3


def test_book_id_stable_and_content_only():
    chapters = ["內容簡介", "第一章 風起", "第二章　雲湧"]
    a = bid.book_id("全金屬風暴", chapters)
    assert a == bid.book_id(" 全金屬風暴 ", ["內容簡介", "第一章風起", "第二章 雲湧"])  # 空白不影響
    assert a == bid.book_id("全金屬風暴", ["內容簡介", "第一章 風起", "第二章 雲湧"])  # 全形空白
    assert a.startswith("bk1-") and len(a) == 4 + 20
    assert a != bid.book_id("全金屬風暴", ["內容簡介", "第一章 風起"])  # 章數不同
    assert a != bid.book_id("全金屬風暴", ["內容簡介", "第二章 雲湧", "第一章 風起"])  # 章序不同
    assert a != bid.book_id("全金属风暴", chapters)  # 不做繁簡轉換
    assert bid.book_id("ABC", []) == bid.book_id("abc", [])  # NFKC＋小寫
    assert bid.book_id("ＡＢＣ", []) == bid.book_id("abc", [])


def test_tracker_marks_sentence_on_segment_start():
    t = rp.Tracker()
    t.add_text("第一章 風起")
    base = {"book_id": "bk1-x", "anchor": "s1/0/0/1"}
    spoken = t.add_page("他抬頭說：「走吧！」大家都笑了。天色漸暗。", base, skip_base=5)
    assert spoken == "他抬頭說：「走吧！」大家都笑了。天色漸暗。"
    assert t.on_segment("第一章風起") is None  # 章名不記進度
    assert t.on_segment("嗯好的") is None  # LLM 插話：不屬於朗讀，不動游標
    r1 = t.on_segment("他抬頭說")  # TTS 首句常在逗號切開
    assert r1["skip"] == 5 and r1["anchor"] == "s1/0/0/1"
    assert t.on_segment("「走吧！」") is None  # 同一句的後半段不重寫
    r2 = t.on_segment("大家都笑了")
    assert r2["skip"] == 5 + rp.nonspace_count("他抬頭說：「走吧！」")
    r3 = t.on_segment("天色漸暗")
    assert r3["sentence"] == "天色漸暗。"


def test_tracker_convert_keeps_original_skip():
    t = rp.Tracker()
    spoken = t.add_page("U盘坏了。再试一次。", {"book_id": "b", "anchor": "t0/1"}, convert=lambda s: s.replace("U盘", "隨身碟"))
    assert spoken == "隨身碟坏了。再试一次。"
    t.on_segment("隨身碟坏了")
    r = t.on_segment("再试一次")
    assert r["skip"] == rp.nonspace_count("U盘坏了。")  # skip 以裝置原文計


def test_starts_with_title():
    assert rp.starts_with_title("第一章 風起\n正文", "第一章 風起")
    assert not rp.starts_with_title("正文第一章 風起", "第一章 風起")
    assert not rp.starts_with_title("正文", "")


def test_store_put_get_and_upsert(tmp_path):
    db = tmp_path / "data" / "library.db"
    s = rp.ProgressStore(str(db))
    assert s.get("bk1-a") is None
    s.put("bk1-a", {"book_title": "書", "chapter_index": 2, "chapter": "第三章", "anchor": "s3/1/0/1", "skip": 7, "sentence": "句"})
    s.put("bk1-a", {"book_title": "書", "chapter_index": 2, "chapter": "第三章", "anchor": "s3/1/0/1", "skip": 9, "sentence": "下一句"})
    got = s.get("bk1-a")
    assert got["skip"] == 9 and got["anchor"] == "s3/1/0/1" and got["updated_at"].endswith("+08:00")
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM listen_progress").fetchone()[0] == 1


def test_store_failed_write_rolls_back(tmp_path):
    s = rp.ProgressStore(str(tmp_path / "library.db"))
    s.put("bk1-a", {"anchor": "t0/1", "skip": 1})
    try:
        s.put("bk1-a", {"anchor": "t0/1", "skip": "不是數字"})
    except ValueError:
        pass
    assert s.get("bk1-a")["skip"] == 1  # 寫入失敗不留半筆


def test_store_concurrent_writes(tmp_path):
    s = rp.ProgressStore(str(tmp_path / "library.db"))
    threads = [threading.Thread(target=s.put, args=(f"bk1-{i % 3}", {"anchor": "t0/1", "skip": i})) for i in range(30)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert all(s.get(f"bk1-{i}") for i in range(3))


def test_wants_pause():
    assert rp.wants_pause("先暫停一下")
    assert rp.wants_pause("別念了")
    assert not rp.wants_pause("現在幾點")


def test_silence_wav(tmp_path, monkeypatch):
    monkeypatch.setattr(rp.tempfile, "gettempdir", lambda: str(tmp_path))
    import wave

    with wave.open(rp.silence_wav(0.5)) as w:
        assert w.getnframes() == 8000 and w.getframerate() == 16000
