"""L2 書庫串流：server 逐句 EdgeTTS 合成 MP3，裝置用 HTTP chunked 背景播放（契約 library-l2-contract.md v2）。

- GET  /v1/library/stream/{sid}.mp3：24 kHz mono 48 kbps；章名＋0.5 秒靜音，句間 0.3 秒靜音，章末提示語收尾。
- POST /v1/library/stream/{sid}/stop {"played_bytes", "reason"}：位元組換算成「最後一句已開始播放的句子」寫進度。
- POST /v1/library/stream/{sid}/position {"played_bytes"}（v3）：閱讀畫面跟讀用，回目前章序號與章內字元比例，不寫進度。
- POST /v1/library/stream/{sid}/resume（v2）：裝置播放頁按「播放」，用用過的 sid 換一條從進度開始的新串流。
- resume 可帶 {"chapter_delta": 1|-1}（v4）：實體鍵換章，以舊串流那一章為準開下一章／上一章章首。
- resume 可帶 {"chapter_delta": 1, "reason": "auto"}（v5）：裝置章末自動接續；依裝置設定 auto_chapters
  （0＝一直念、N＝一輪最多 N 章，預設 5）與本輪已念章數決定，到上限回 409 AUTO_LIMIT。
- P3：GET 回應標頭帶 X-Chapter-Number／X-Start-Ratio（萬分比）／X-Chapter-Chars，stop 回應帶 number／ratio／chapter，
  讓裝置存一份「章號＋章內字元比例」，server 連不上時改播 SD 上 make audiobook 的同一章。
sid 為一次性憑證（32 hex、30 分鐘過期、只允許一條連線）；log 只印前 6 碼。
"""
from __future__ import annotations

import asyncio
import bisect
import json
import secrets
import socket
import time
import weakref
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional
from urllib.parse import urlparse

from aiohttp import web

try:
    from core.utils import reader_progress as rp
    from core.utils.library import chapter_number
    from core.utils.trad_convert import to_traditional
    from core.api.library_handler import _is_internal, error, ok, log
except ImportError:  # 主機測試
    import reader_progress as rp  # type: ignore[no-redef]
    from library import chapter_number  # type: ignore[no-redef]
    from library_http import _is_internal, error, ok, log  # type: ignore[no-redef]

    def to_traditional(s: str) -> str:
        return s

TTL = 30 * 60
ENDED_TTL = 12 * 3600  # 結束的 session 保留多久供播放頁續播
PREFETCH = 3
# MPEG-2 Layer III、48 kbps、24 kHz、mono、無 CRC：每 frame 144 bytes＝576 samples＝24 ms
FRAME = bytes([0xFF, 0xF3, 0x64, 0xC0]) + bytes(140)  # side info 全 0＝靜音
FRAME_MS = 24
NO_STOP_GRACE = 60  # 串流送完後等裝置回報 stop 的秒數；逾時改用「已送出 − 緩衝上限」估算
DEVICE_BUFFER = 48000 // 8 * 10  # 估算用：裝置最多緩衝 10 秒
REASONS = {"pause", "preempt", "switch", "end", "error"}
DEFAULT_AUTO_CHAPTERS = 5  # v5：一輪最多連續念幾章（0＝一直念）
DEFAULT_VOICE = "zh-TW-HsiaoChenNeural"

Synth = Callable[[str], Awaitable[bytes]]


def silence(seconds: float) -> bytes:
    return FRAME * max(1, -(-round(seconds * 1000) // FRAME_MS))  # 無條件進位


@dataclass
class Session:
    sid: str
    book: dict  # {"book_id", "book_title"}
    chapter_index: int
    chapter: str
    segments: list  # [(要念的文字, 進度紀錄或 None)]；None＝章名／提示語，不記進度
    store: "rp.ProgressStore"
    next_chapter: Optional[dict] = None  # 章末 reason=end 時進度要指向的下一章開頭
    synth: Optional[Synth] = None
    created: float = field(default_factory=time.monotonic)
    claimed: bool = False
    complete: bool = False
    stopped: bool = False
    sent_done: bool = False  # GET 已結束（送完或中斷）
    sent: int = 0
    marks: list = field(default_factory=list)  # [(句子音訊在 body 的起點 byte, 進度紀錄)]
    first: Optional[dict] = None
    device_id: str = ""
    turn: Optional[str] = None  # 開始播放時連線的 sentence_id；之後換了＝使用者又開了一輪對話
    # v2：restart(chapter_index=None) 從進度（或指定章首）建新 session；on_stop(session, reason) 在 stop 後呼叫
    restart: Optional[Callable[..., Awaitable[Optional["Session"]]]] = None
    on_stop: Optional[Callable[["Session", str], None]] = None
    head: int = 0  # P3：起點前的非空白字數（skip 是從起點算的）
    total: int = 0  # 全章非空白字數
    round_n: int = 1  # v5：本輪（使用者主動開始念起）的第幾章
    auto_next: bool = False  # v5：章末可自動接下一章（建 session 時依設定決定，章末語也照它念）

    def __post_init__(self) -> None:
        self.first = next((r for _, r in self.segments if r), None)

    def position(self, rec: Optional[dict]) -> dict:
        """進度紀錄 → 章號＋章內字元比例（P3，裝置離線改播 SD 有聲書用）。"""
        if rec is not None and rec is self.next_chapter:
            return {"number": chapter_number(rec["chapter"]) or 0, "ratio": 0.0, "chapter": to_traditional(rec["chapter"])}
        at = self.head + int(rec.get("skip") or 0) if rec else self.head
        return {"number": chapter_number(self.chapter) or 0, "ratio": round(min(1.0, at / self.total), 4) if self.total else 0.0,
                "chapter": to_traditional(self.chapter)}

    def ratio_at(self, played: int) -> float:
        """played_bytes → 章內字元比例；句子內依位元組線性內插（閱讀畫面跟讀翻頁用）。"""
        starts = [b for b, _ in self.marks]
        i = bisect.bisect_right(starts, played) - 1
        if i < 0 or not self.total:
            return self.position(None)["ratio"] if self.total else 0.0
        at = float(self.head + int(self.marks[i][1].get("skip") or 0))
        if i + 1 < len(self.marks) and starts[i + 1] > starts[i]:
            nxt = self.head + int(self.marks[i + 1][1].get("skip") or 0)
            at += (nxt - at) * min(1.0, (played - starts[i]) / (starts[i + 1] - starts[i]))
        return round(min(1.0, at / self.total), 4)

    def record_at(self, played: int) -> Optional[dict]:
        """played_bytes → 最後一句已開始播放的句子；還在章名就回第一句（續聽重念）。"""
        i = bisect.bisect_right([b for b, _ in self.marks], played) - 1
        return self.marks[i][1] if i >= 0 else self.first


# v6：BOOT 雙擊繼續念。插件登記 async (device_id, reading, sid, offline) -> (Session, show) | None；
# None＝這台裝置沒有可續的書。放在插件是因為建 session 要用插件的書庫與自動接續設定
CONTINUE: Optional[Callable[..., Awaitable[Optional[tuple]]]] = None

SESSIONS: dict[str, Session] = {}
ENDED: dict[str, Session] = {}  # stop 過的 session，供 resume 換新串流
_DEVICES: "weakref.WeakValueDictionary[str, object]" = weakref.WeakValueDictionary()


def register(conn) -> None:
    """connection.py 拿到 device-id 時登記；串流被搶占後要靠它找到裝置目前的對話連線。"""
    if getattr(conn, "device_id", None):
        _DEVICES[conn.device_id.lower()] = conn


def live_conn(device_id: str):
    conn = _DEVICES.get((device_id or "").lower())
    ev = getattr(conn, "stop_event", None)
    return None if conn is None or (ev and ev.is_set()) else conn


def _short(sid: str) -> str:
    return sid[:6]


def _purge() -> None:
    now = time.monotonic()
    for sid in [s for s, v in SESSIONS.items() if now - v.created > TTL and not v.claimed]:
        SESSIONS.pop(sid, None)
    for sid in [s for s, v in ENDED.items() if now - v.created > ENDED_TTL]:
        ENDED.pop(sid, None)


def _finish(session: Session, reason: str) -> None:
    """session 結束：留給 resume，並通知插件（被搶占時要排自動接續）。"""
    ENDED[session.sid] = session
    if session.on_stop:
        try:
            session.on_stop(session, reason)
        except Exception as e:  # 回呼失敗不影響 stop 回應
            log.warning(f"串流 {_short(session.sid)} stop 回呼失敗：{e!r}")


def build_segments(text: str, offset: int, base: dict, title: str) -> list:
    """從 text[offset:] 斷句；skip 依原文非空白字元計算，與 Tracker.add_page 同規則（續聽 seek 回原文）。"""
    tail = text[offset:]
    segments: list = []
    sentences = rp.split_sentences(tail)
    if sentences and rp.norm(sentences[0][1]) == rp.norm(title):
        sentences = sentences[1:]  # 章首的章名由下方統一念一次
    segments.append((to_traditional(title), None))
    for start, sentence in sentences:
        said = to_traditional(sentence)
        if not rp.norm(said):
            continue  # 純標點（……）EdgeTTS 不出聲還會報錯
        segments.append((said, {**base, "skip": rp.nonspace_count(tail[:start]), "sentence": sentence[:24]}))
    return segments


def auto_continues(auto_chapters: int, round_n: int) -> bool:
    """v5：本輪第 round_n 章念完後要不要自動接下一章（auto_chapters 0＝一直念）。"""
    return auto_chapters == 0 or round_n < auto_chapters


def create_session(book: dict, chapter_index: int, chapter: str, text: str, offset: int, store,
                   next_chapter_title: Optional[str] = None, synth: Optional[Synth] = None,
                   round_n: int = 1, auto_chapters: Optional[int] = None) -> Session:
    """建立串流 session；next_chapter_title 為 None 表示全書最後一章。
    auto_chapters 為 None＝不自動接續（舊行為，章末請使用者說繼續念）。"""
    _purge()
    base = {**book, "chapter": chapter, "chapter_index": chapter_index, "anchor": f"l1/{chapter_index}/{offset}"}
    segments = build_segments(text, offset, base, chapter)
    done = to_traditional(chapter or "這一章")
    auto_next = False
    if next_chapter_title is None:
        tail_msg = f"{done}念完了，全書結束。"
        nxt = None
    else:
        auto_next = auto_chapters is not None and auto_continues(auto_chapters, round_n)
        if auto_next:
            tail_msg = f"{done}念完了。"  # 裝置會自動接下一章，新串流先念章名
        elif auto_chapters is not None and round_n > 1:
            tail_msg = f"{done}念完了。已連續念了{round_n}章，要繼續請說繼續念。"
        else:
            tail_msg = f"{done}念完了。" + (f"下一章是{to_traditional(next_chapter_title)}，" if next_chapter_title else "") \
                + "要繼續請說繼續念。"
        nxt = {**book, "chapter": next_chapter_title, "chapter_index": chapter_index + 1,
               "anchor": f"l1/{chapter_index + 1}/0", "skip": 0, "sentence": ""}
    segments.append((tail_msg, None))
    sid = secrets.token_hex(16)
    SESSIONS[sid] = Session(sid, book, chapter_index, chapter, segments, store, nxt, synth,
                            head=rp.nonspace_count(text[:offset]), total=rp.nonspace_count(text),
                            round_n=round_n, auto_next=auto_next)
    return SESSIONS[sid]


def edge_synth(voice: str = DEFAULT_VOICE, rate: str = "+0%", volume: str = "+0%", pitch: str = "+0Hz") -> Synth:
    async def synth(text: str) -> bytes:
        import edge_tts  # container 才有

        audio = bytearray()
        # edge-tts 預設輸出即 audio-24khz-48kbitrate-mono-mp3
        async for chunk in edge_tts.Communicate(text, voice=voice, rate=rate, volume=volume, pitch=pitch).stream():
            if chunk["type"] == "audio":
                audio += chunk["data"]
        return bytes(audio)

    return synth


def synth_for(tts) -> Synth:
    """沿用連線目前 EdgeTTS 的聲音／語速；其他 TTS 一律用預設聲音。"""
    if all(hasattr(tts, a) for a in ("voice", "edge_rate", "edge_volume", "edge_pitch")):
        return edge_synth(tts.voice, tts.edge_rate, tts.edge_volume, tts.edge_pitch)
    return edge_synth()


def base_url(config: dict) -> str:
    """裝置連得到的 http 位址：與 OTA 下發的 websocket URL 同 host，port 用 http_port。"""
    server = config.get("server") or {}
    ws = str(server.get("websocket") or "")
    host = urlparse(ws).hostname if ws and "你" not in ws else None
    if not host:
        try:  # 與 core.utils.util.get_local_ip 同法（不送封包）
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                host = s.getsockname()[0]
        except OSError:
            host = "127.0.0.1"
    return f"http://{host}:{int(server.get('http_port', 8003))}"


def write_progress(session: Session, rec: Optional[dict]) -> None:
    if rec:
        session.store.put(rec["book_id"], rec)


END_MARGIN = 48000 // 8 * 2  # played 距離送出總量 2 秒內＝整章已播完


def _fallback_record(session: Session) -> Optional[dict]:
    """裝置沒回報 stop 時的進度：整章送完就當念完（指向下一章開頭），否則用「已送出 − 緩衝上限」估算。"""
    if session.complete and session.next_chapter:
        return session.next_chapter
    return session.record_at(max(0, session.sent - DEVICE_BUFFER))


def settle(book_id: str) -> None:
    """同一本書要開新串流前，先把「已送完、裝置還沒回報 stop」的舊串流結案。
    2026-12-09 實機：第九章送完後裝置沒回報 end，使用者說「繼續」時進度還停在第九章，又從第九章開始念。"""
    for session in list(SESSIONS.values()):
        if session.book["book_id"] == book_id and session.sent_done and not session.stopped:
            session.stopped = True
            SESSIONS.pop(session.sid, None)
            ENDED[session.sid] = session
            rec = _fallback_record(session)
            write_progress(session, rec)
            log.warning(f"串流 {_short(session.sid)} 開新串流前結案（裝置未回報 stop）：{rec and rec['sentence']}")


async def _no_stop_fallback(session: Session) -> None:
    await asyncio.sleep(NO_STOP_GRACE)
    if session.sid in SESSIONS and not session.stopped:
        session.stopped = True
        SESSIONS.pop(session.sid, None)
        rec = _fallback_record(session)
        ENDED[session.sid] = session
        log.warning(f"串流 {_short(session.sid)} 裝置未回報 stop，以估算位置記進度：{rec and rec['sentence']}")
        try:
            await asyncio.to_thread(write_progress, session, rec)
        except Exception as e:  # 背景工作沒人接例外
            log.warning(f"串流估算進度寫入失敗：{e!r}")


async def handle_stream(request: web.Request) -> web.StreamResponse:
    if not _is_internal(request.remote):
        return error(403, "FORBIDDEN", "書庫只開放內網存取")
    _purge()
    session = SESSIONS.get(request.match_info["sid"])
    if session is None:
        return error(404, "STREAM_NOT_FOUND", "串流不存在或已過期")
    if session.claimed:
        return error(409, "STREAM_IN_USE", "此串流已有連線")
    session.claimed = True
    synth = session.synth or edge_synth()
    start = session.position(None)
    resp = web.StreamResponse(headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-store",
                                       "X-Chapter-Number": str(start["number"]),
                                       "X-Start-Ratio": str(round(start["ratio"] * 10000)),
                                       "X-Chapter-Chars": str(session.total)})
    resp.enable_chunked_encoding()
    await resp.prepare(request)
    log.info(f"串流 {_short(session.sid)} 開始：《{session.book.get('book_title')}》{session.chapter}，"
             f"{len(session.segments)} 段")
    pending: list[asyncio.Task] = []
    texts = iter(session.segments)

    def refill() -> None:
        while len(pending) < PREFETCH:
            item = next(texts, None)
            if item is None:
                return
            pending.append(asyncio.ensure_future(synth(item[0])))

    async def write(data: bytes) -> None:
        await resp.write(data)
        session.sent += len(data)

    try:
        refill()
        for index, (_, rec) in enumerate(session.segments):
            if session.stopped:
                break
            audio = await pending.pop(0)
            refill()
            if index == 1:
                await write(silence(0.5))  # 章名後停頓
            elif index > 1:
                await write(silence(0.3))
            if rec is not None:
                session.marks.append((session.sent, rec))
            await write(audio)
        else:
            session.complete = True
        await resp.write_eof()
        log.info(f"串流 {_short(session.sid)} 結束：送出 {session.sent} bytes，完整={session.complete}")
    except (ConnectionResetError, asyncio.CancelledError):
        log.info(f"串流 {_short(session.sid)} 連線中斷：已送出 {session.sent} bytes")
        raise
    except Exception as e:  # 合成失敗：提早結束串流，進度等裝置回報
        log.error(f"串流 {_short(session.sid)} 失敗：{e!r}")
    finally:
        for task in pending:
            task.cancel()
        session.sent_done = True
        if session.sid in SESSIONS and not session.stopped:
            asyncio.ensure_future(_no_stop_fallback(session))
    return resp


async def handle_stop(request: web.Request) -> web.StreamResponse:
    if not _is_internal(request.remote):
        return error(403, "FORBIDDEN", "書庫只開放內網存取")
    sid = request.match_info["sid"]
    session = SESSIONS.get(sid)
    if session is None:
        return error(404, "STREAM_NOT_FOUND", "串流不存在或已過期")
    try:
        body = await request.json()
        played, reason = body["played_bytes"], body.get("reason", "pause")
        if not isinstance(played, int) or isinstance(played, bool) or played < 0 or reason not in REASONS:
            raise ValueError
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return error(422, "INVALID_BODY", "需要 {\"played_bytes\": 非負整數, \"reason\": pause|preempt|switch|end|error}")
    SESSIONS.pop(sid, None)
    session.stopped = True
    # 只有整章真的送完才算念完；合成失敗提早結束的串流照位元組記
    # 只有整章真的送完才算念完；裝置回 error（讀到結尾判斷失敗、停滯）但其實播到結尾（差距 < END_MARGIN）也算。
    # pause 不放寬：使用者在最後兩秒暫停，續聽仍重念那一句
    finished = session.complete and (reason == "end" or (reason == "error" and played >= session.sent - END_MARGIN))
    rec = session.next_chapter if finished and session.next_chapter else session.record_at(played)
    await asyncio.to_thread(write_progress, session, rec)
    log.info(f"串流 {_short(sid)} stop（{reason}，{played} bytes）→ {rec and (rec['chapter'], rec['sentence'])}")
    _finish(session, reason)
    return ok({"chapter_index": rec["chapter_index"] if rec else session.chapter_index,
               "sentence": to_traditional(rec["sentence"]) if rec else "", **session.position(rec)})


async def handle_position(request: web.Request) -> web.StreamResponse:
    """閱讀畫面跟讀：裝置每幾秒帶已播位元組來問念到哪（章序號＋章內字元比例），不寫進度。"""
    if not _is_internal(request.remote):
        return error(403, "FORBIDDEN", "書庫只開放內網存取")
    session = SESSIONS.get(request.match_info["sid"])
    if session is None:
        return error(404, "STREAM_NOT_FOUND", "串流不存在或已過期")
    try:
        played = (await request.json())["played_bytes"]
        if not isinstance(played, int) or isinstance(played, bool) or played < 0:
            raise ValueError
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return error(422, "INVALID_BODY", "需要 {\"played_bytes\": 非負整數}")
    return ok({"chapter_index": session.chapter_index, "number": chapter_number(session.chapter) or 0,
               "ratio": session.ratio_at(played)})


def stream_url(base: str, session: Session) -> str:
    return f"{base}/v1/library/stream/{session.sid}.mp3"


async def handle_resume(request: web.Request) -> web.StreamResponse:
    """v2：用用過的 sid 換新串流（從 server 進度開始，先念章名）。裝置拿回的 url 直接播。
    v4：body 可帶 {"chapter_delta": 1|-1}，以舊串流那一章為準換到下一章／上一章章首（實體鍵換章）；
    超出範圍回 409 NO_NEXT_CHAPTER／NO_PREV_CHAPTER。舊串流這裡不動：裝置拿到新 url 後自己 stop(reason=switch)，
    被 409 拒絕時舊串流照常播（最後一章再按下一章不會斷音）。
    v5：{"chapter_delta": 1, "reason": "auto"}＝章末自動接續，本輪章數 +1；舊串流建立時已決定不接（到上限）回
    409 AUTO_LIMIT（章末語已念過「已連續念了 N 章」）。其他 resume（reason 省略或 user）本輪從 1 重算。"""
    if not _is_internal(request.remote):
        return error(403, "FORBIDDEN", "書庫只開放內網存取")
    _purge()
    sid = request.match_info["sid"]
    delta, auto = 0, False
    raw = await request.text()  # 舊韌體送空 body（Content-Length 0）
    if raw.strip():
        try:
            body = json.loads(raw)
            delta, reason = body.get("chapter_delta", 0), body.get("reason", "user")
            if delta not in (0, 1, -1) or isinstance(delta, bool) or reason not in ("user", "auto") \
                    or (reason == "auto" and delta != 1):
                raise ValueError
            auto = reason == "auto"
        except (ValueError, AttributeError, json.JSONDecodeError):
            return error(422, "INVALID_BODY", "需要 {\"chapter_delta\": 1|-1, \"reason\": user|auto}（或空 body）")
    old = ENDED.get(sid) or SESSIONS.get(sid)
    if old is None or old.restart is None:
        return error(404, "STREAM_NOT_FOUND", "串流不存在或已過期，請用語音重新開始")
    if delta == 1 and old.next_chapter is None:
        return error(409, "NO_NEXT_CHAPTER", "已經是最後一章")
    if delta == -1 and old.chapter_index <= 0:
        return error(409, "NO_PREV_CHAPTER", "已經是第一章")
    if auto and not old.auto_next:
        return error(409, "AUTO_LIMIT", f"已連續念了 {old.round_n} 章")
    try:
        if auto:
            new = await old.restart(old.chapter_index + 1, round_n=old.round_n + 1)
        else:
            new = await (old.restart(old.chapter_index + delta) if delta else old.restart())
    except (OSError, ValueError, IndexError) as e:
        return error(409, "BOOK_UNAVAILABLE", str(e))
    if new is None:
        return error(409, "BOOK_UNAVAILABLE", "書庫已沒有這本書")
    log.info(f"串流 {_short(sid)} 續播{'（自動）' if auto else ''} → {_short(new.sid)}：{new.chapter}，本輪第 {new.round_n} 章")
    return ok({"url": stream_url(f"http://{request.host}", new), "title": to_traditional(new.book.get("book_title", "")),
               "chapter": to_traditional(new.chapter)})


async def handle_continue(request: web.Request) -> web.StreamResponse:
    """v6：裝置 BOOT 雙擊＝說「繼續念」。body {"device_id", "reading"?, "sid"?, "offline"?}：
    sid＝裝置上一條串流（有就續那本，同空 body resume）；沒有就續這台裝置最近念的書（server 重啟後用最近寫過的進度）。
    reading＝裝置閱讀畫面開著的書名，與要念的書相同時回 show=true（裝置跟讀）。offline＝離線改播 SD 的位置（同 P3）。
    本輪連續章數從 1 算（使用者主動開始）。"""
    if not _is_internal(request.remote):
        return error(403, "FORBIDDEN", "書庫只開放內網存取")
    _purge()
    try:
        raw = await request.text()
        body = json.loads(raw) if raw.strip() else {}
        device = body.get("device_id") or request.headers.get("Device-Id") or ""
        reading, sid, offline = body.get("reading") or "", body.get("sid") or "", body.get("offline")
        if not isinstance(device, str) or not device.strip() or not isinstance(reading, str) \
                or not isinstance(sid, str) or not (offline is None or isinstance(offline, dict)):
            raise ValueError
    except (ValueError, AttributeError, json.JSONDecodeError):
        return error(422, "INVALID_BODY", "需要 {\"device_id\": 字串, \"reading\"?: 字串, \"sid\"?: 字串, \"offline\"?: 物件}")
    if CONTINUE is None:
        return error(503, "LIBRARY_UNAVAILABLE", "書庫朗讀尚未啟用")
    try:
        result = await CONTINUE(device.strip().lower(), reading, sid, offline)
    except (OSError, ValueError, IndexError) as e:
        return error(409, "BOOK_UNAVAILABLE", str(e))
    if result is None:
        return error(404, "NO_RECENT_BOOK", "還沒有念過的書，請用語音說要念哪本")
    new, show = result
    log.info(f"裝置 {device[-5:]} 按鍵繼續念 → {_short(new.sid)}：《{new.book.get('book_title', '')}》{new.chapter}"
             f"{'，閱讀畫面跟讀' if show else ''}")
    return ok({"url": stream_url(f"http://{request.host}", new), "title": to_traditional(new.book.get("book_title", "")),
               "chapter": to_traditional(new.chapter), "show": bool(show)})


def routes() -> list[web.RouteDef]:
    return [web.get("/v1/library/stream/{sid}.mp3", handle_stream),
            web.post("/v1/library/stream/{sid}/stop", handle_stop),
            web.post("/v1/library/stream/{sid}/resume", handle_resume),
            web.post("/v1/library/stream/{sid}/position", handle_position),
            web.post("/v1/library/continue", handle_continue)]
