"""電子書語音續聽（P0）：斷句、句首位置、進度存檔、TTS 播放片段對齊。純 Python，不依賴 xiaozhi 模組（主機可測）。

位置模型：句首＝(anchor, skip)
- anchor：裝置回的頁首源位置字串（書檔內位置，與排版無關，任何裝置都能 seek 到同一處）。
- skip：從 anchor 起算、到句首之前的「非空白字元數」。不算空白，是因為裝置把排版行接回段落時
  可能補空白／換行，各裝置視口不同會不一樣；非空白字元只由書的內容決定。
進度只在「這句真的開始播放」時寫（sendAudioHandle 送 sentence_start 的那一刻），記的是最後一個開始念的句子，
所以被打斷時下次會重念中斷的那一句。
"""

import os
import sqlite3
import struct
import tempfile
import threading
import wave
from datetime import datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

SENTENCE_ENDS = "。！？!?；;…\n"
CLOSERS = "」』”’）)》〉】"
TZ = ZoneInfo("Asia/Taipei")


def split_sentences(text: str) -> list[tuple[int, str]]:
    """回傳 [(句首在 text 中的索引, 句子)]；句尾標點與緊接的右引號／括號算在同一句，空白句略過。"""
    out: list[tuple[int, str]] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] in SENTENCE_ENDS:
            j = i + 1
            while j < n and (text[j] in SENTENCE_ENDS or text[j] in CLOSERS) and text[j] != "\n":
                j += 1
            _push(out, text, start, j)
            start = i = j
        else:
            i += 1
    _push(out, text, start, n)
    return out


def _push(out: list[tuple[int, str]], text: str, start: int, end: int) -> None:
    while start < end and text[start].isspace():
        start += 1
    if start < end:
        out.append((start, text[start:end].rstrip()))


def nonspace_count(text: str) -> int:
    return sum(1 for c in text if not c.isspace())


def skip_nonspace(text: str, n: int) -> int:
    """跳過 n 個非空白字元（以及其後的空白）後的索引；不夠跳回 len(text)。"""
    i = 0
    while n > 0 and i < len(text):
        if not text[i].isspace():
            n -= 1
        i += 1
    while i < len(text) and text[i].isspace():
        i += 1
    return i


def norm(text: str) -> str:
    """TTS 片段對齊用：只留文字與數字（去標點、空白、emoji）。"""
    return "".join(c for c in text if c.isalnum())


def starts_with_title(text: str, title: str) -> bool:
    t = norm(title)
    return bool(t) and norm(text[: len(title) * 2 + 8]).startswith(t)


class Tracker:
    """一次朗讀（一個對話輪）排進 TTS 的文字流；播放片段開始時找出它落在哪一句。"""

    WINDOW = 24  # 片段起點允許落在游標後多少字內（correct_words／繁簡轉換造成的小偏移）
    PROBE = 8

    def __init__(self) -> None:
        self.stream = ""
        self.marks: list[tuple[int, Optional[dict]]] = []  # (句首在 stream 的位置, 進度紀錄；None＝不記，如章名)
        self.pos = 0
        self._last: Optional[dict] = None

    def add_text(self, text: str) -> None:
        self.marks.append((len(self.stream), None))
        self.stream += norm(text)

    def add_page(
        self, text: str, base: dict, skip_base: int = 0, convert: Callable[[str], str] = lambda s: s
    ) -> str:
        """登記一頁（已扣掉 skip_base 的剩餘文字）並回傳要念的文字（逐句 convert，例如轉繁體）。
        skip 用原文計算，因為下次 seek 回去裝置給的是原文。"""
        spoken: list[str] = []
        cursor = 0
        for start, sentence in split_sentences(text):
            spoken.append(text[cursor:start])
            said = convert(sentence)
            spoken.append(said)
            cursor = start + len(sentence)
            rec = {**base, "skip": skip_base + nonspace_count(text[:start]), "sentence": sentence[:24]}
            self.marks.append((len(self.stream), rec))
            self.stream += norm(said)
        spoken.append(text[cursor:])
        return "".join(spoken)

    def on_segment(self, segment: str) -> Optional[dict]:
        """TTS 片段開始播放：回傳它所在句子的進度紀錄（跟上次相同或不是朗讀文字時回 None）。"""
        seg = norm(segment or "")
        if not seg:
            return None
        p = self.stream.find(seg[: self.PROBE], self.pos, self.pos + self.WINDOW + self.PROBE)
        if p < 0:
            return None  # LLM 插話、提示音等不屬於這次朗讀的片段
        self.pos = p + len(seg)
        rec: Optional[dict] = None
        for start, r in self.marks:
            if start > p:
                break
            rec = r
        if rec is None or rec is self._last:
            return None
        self._last = rec
        return rec


class ProgressStore:
    """續聽進度存 SQLite（data/library.db 的 listen_progress 表；書庫之後在同一個 DB 加 books/chapters 表）。
    每次寫入一個 transaction；key＝book_id（單一使用者家庭，不分裝置）。"""

    COLUMNS = ("book_title", "chapter_index", "chapter", "anchor", "skip", "sentence")

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5)
        if not self._ready:
            with conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS listen_progress (
                        book_id TEXT PRIMARY KEY,
                        book_title TEXT NOT NULL DEFAULT '',
                        chapter_index INTEGER NOT NULL DEFAULT -1,
                        chapter TEXT NOT NULL DEFAULT '',
                        anchor TEXT NOT NULL,
                        skip INTEGER NOT NULL DEFAULT 0,
                        sentence TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    )"""
                )
                # 依裝置記的設定（v5：auto_chapters）；key＝裝置 id 小寫
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS device_settings (
                        device_id TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (device_id, key)
                    )"""
                )
            self._ready = True
        return conn

    def get(self, book_id: str) -> Optional[dict]:
        with self._lock:
            conn = self._connect()
            try:
                conn.row_factory = sqlite3.Row
                row = conn.execute("SELECT * FROM listen_progress WHERE book_id = ?", (book_id,)).fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    def latest(self) -> Optional[dict]:
        """最近寫過進度的一本（不分裝置；v6 BOOT 雙擊繼續念在 server 重啟、沒有串流紀錄時用）。"""
        with self._lock:
            conn = self._connect()
            try:
                conn.row_factory = sqlite3.Row
                row = conn.execute("SELECT * FROM listen_progress ORDER BY updated_at DESC LIMIT 1").fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    def put(self, book_id: str, record: dict) -> None:
        values = [record.get(c) for c in self.COLUMNS]
        values = [
            str(values[0] or ""),
            int(values[1] if values[1] is not None else -1),
            str(values[2] or ""),
            str(values[3] or ""),
            int(values[4] or 0),
            str(values[5] or ""),
        ]
        now = datetime.now(TZ).isoformat(timespec="seconds")
        with self._lock:
            conn = self._connect()
            try:
                with conn:  # transaction：成功 commit，例外 rollback
                    conn.execute(
                        """INSERT INTO listen_progress
                           (book_id, book_title, chapter_index, chapter, anchor, skip, sentence, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(book_id) DO UPDATE SET
                             book_title=excluded.book_title, chapter_index=excluded.chapter_index,
                             chapter=excluded.chapter, anchor=excluded.anchor, skip=excluded.skip,
                             sentence=excluded.sentence, updated_at=excluded.updated_at""",
                        (book_id, *values, now),
                    )
            finally:
                conn.close()

    def get_setting(self, device_id: str, key: str) -> Optional[str]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value FROM device_settings WHERE device_id = ? AND key = ?",
                                   (device_id, key)).fetchone()
            finally:
                conn.close()
        return row[0] if row else None

    def put_setting(self, device_id: str, key: str, value: str) -> None:
        now = datetime.now(TZ).isoformat(timespec="seconds")
        with self._lock:
            conn = self._connect()
            try:
                with conn:  # transaction：成功 commit，例外 rollback
                    conn.execute(
                        """INSERT INTO device_settings (device_id, key, value, updated_at) VALUES (?, ?, ?, ?)
                           ON CONFLICT(device_id, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                        (device_id, key, value, now),
                    )
            finally:
                conn.close()


def silence_wav(seconds: float, rate: int = 16000) -> str:
    """產生（或沿用）一段靜音 wav，給「章名＋停頓」用。"""
    path = os.path.join(tempfile.gettempdir(), f"reader_pause_{int(seconds * 1000)}ms.wav")
    if not os.path.exists(path):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".wav")
        os.close(fd)
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(struct.pack("<h", 0) * int(rate * seconds))
        os.replace(tmp, path)
    return path


PAUSE_WORDS = ("暫停", "停", "別念", "不要念", "不用念", "先不要", "安靜", "關掉", "暂停", "别念")


def wants_pause(user_text: str) -> bool:
    """對話中說過暫停類的話，對話結束後就不自動接續。"""
    return any(w in (user_text or "") for w in PAUSE_WORDS)
