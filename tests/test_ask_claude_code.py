"""ask_claude_code 狀態流轉單元測試：送出→ack→進度提醒→完成／逾時轉背景／bridge 不通／被打斷。
容器模組用 stub 取代、bridge 用本機假服務、時間用假時鐘，主機上直接跑：
    python -m pytest -q tests/test_ask_claude_code.py
"""

import asyncio
import json
import queue
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

# ── 容器內模組的 stub ──
STATE: dict = {}
DISPLAYS: list[str] = []


def _mod(name: str, **attrs) -> None:
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m


class _Log:
    def bind(self, **_):
        return self

    def error(self, *_):
        pass

    warning = info = error


class ActionResponse:
    def __init__(self, action, result, response):
        self.action, self.result, self.response = action, result, response


async def _put_state(device, key, value):
    STATE[key] = value


async def _get_state(device, key):
    return STATE.get(key)


async def _send_display(conn, text):
    DISPLAYS.append(text)


_mod("config.logger", setup_logging=lambda: _Log())
_mod("core.handle.sendAudioHandle", send_display_message=_send_display)
_mod("core.providers.tts.dto.dto", ContentType=types.SimpleNamespace(TEXT="text"))
_mod(
    "core.utils.device_state",
    device_of=lambda conn: conn.device_id,
    get_state=_get_state,
    put_state=_put_state,
    now=lambda: __import__("datetime").datetime(2026, 12, 8, 12, 0, 0),
)
_mod(
    "plugins_func.register",
    Action=types.SimpleNamespace(REQLLM="reqllm"),
    ActionResponse=ActionResponse,
    ToolType=types.SimpleNamespace(SYSTEM_CTL="system_ctl"),
    register_function=lambda *a: (lambda f: f),
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "patches"))
import ask_claude_code as acc

# ── 假時鐘：plugin 的 sleep 只推進時鐘，不真的等 ──
CLOCK = [0.0]


async def _fake_sleep(sec):
    CLOCK[0] += sec
    await asyncio.sleep(0)


# ── 假 bridge ──
class Bridge(BaseHTTPRequestHandler):
    post_code = 202
    done_at: float | None = 65.0  # 假時鐘到這個秒數才完成；None＝永遠跑不完
    jobs: ClassVar[dict] = {}

    def _send(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("X-Bridge-Token") != "tok":
            return self._send(401, {"detail": "unauthorized"})
        if Bridge.post_code != 202:
            return self._send(Bridge.post_code, {"detail": "boom"})
        Bridge.jobs["j1"] = CLOCK[0]
        self._send(202, {"job_id": "j1", "status": "running", "elapsed_s": 0})

    def do_GET(self):
        job_id = self.path.rsplit("/", 1)[-1]
        if job_id not in Bridge.jobs:
            return self._send(404, {"detail": "job not found"})
        if Bridge.done_at is None or CLOCK[0] < Bridge.done_at:
            return self._send(200, {"job_id": job_id, "status": "running", "elapsed_s": int(CLOCK[0])})
        self._send(200, {"job_id": job_id, "status": "done", "elapsed_s": 65, "summary": "假摘要：完成", "ok": True})

    def log_message(self, *a):
        pass


class Conn:
    def __init__(self):
        self.device_id = "dev1"
        self.sentence_id = "s1"
        self.client_abort = False
        self.spoken: list[str] = []
        conn = self

        class TTS:
            tts_text_queue: queue.Queue = queue.Queue()
            tts_audio_queue: queue.Queue = queue.Queue()

            def tts_one_sentence(self, _conn, _ct, content_detail=None, sentence_id=None):
                assert sentence_id == "s1"
                conn.spoken.append(content_detail)

        self.tts = TTS()


@pytest.fixture(autouse=True)
def env(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), Bridge)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(acc, "BRIDGE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(acc, "asyncio", types.SimpleNamespace(sleep=_fake_sleep))
    monkeypatch.setattr(acc, "time", types.SimpleNamespace(monotonic=lambda: CLOCK[0]))
    monkeypatch.setenv("CLAUDE_BRIDGE_TOKEN", "tok")

    async def no_rules():
        return []

    monkeypatch.setattr(acc, "fetch_rules", no_rules)
    STATE.clear()
    DISPLAYS.clear()
    CLOCK[0] = 0.0
    Bridge.post_code, Bridge.done_at, Bridge.jobs = 202, 65.0, {}
    yield
    srv.shutdown()


def run(coro):
    return asyncio.run(coro)


def test_ack_progress_done():
    c = Conn()
    r = run(acc.ask_claude_code(c, "查磁碟空間"))
    assert r.result == "假摘要：完成"
    assert DISPLAYS[0] == "正在把任務交給 Claude…" and DISPLAYS[1] == "Claude 已收到任務，處理中"
    assert "Claude 處理中 10 秒" in DISPLAYS and "Claude 處理中 60 秒" in DISPLAYS
    assert DISPLAYS[-1] == "Claude 已完成"
    assert c.spoken == ["Claude 已經收到，開始處理了。", "Claude 還在處理，已經 20 秒。", "Claude 還在處理，已經 50 秒。"]
    assert STATE["last_claude_task"]["status"] == "done" and STATE["last_claude_task"]["job_id"] == "j1"


def test_wait_limit_goes_background_then_check_status():
    Bridge.done_at = None
    c = Conn()
    r = run(acc.ask_claude_code(c, "長任務"))
    assert "背景" in r.result and "剛剛的任務好了嗎" in r.result and "網路" not in r.result.replace("不要說網路錯誤", "")
    assert STATE["last_claude_task"]["status"] == "running"
    assert DISPLAYS[-1].startswith("Claude 背景處理中")
    # 背景跑完後再問：從 bridge 拿到最新結果並寫回
    Bridge.done_at = 0
    msg = run(acc.check_last_task_status(c)).result
    assert "已經完成" in msg and "假摘要：完成" in msg
    assert STATE["last_claude_task"]["status"] == "done"


def test_bridge_down():
    acc.BRIDGE_URL = "http://127.0.0.1:1"
    c = Conn()
    r = run(acc.ask_claude_code(c, "x"))
    assert "Claude 服務沒有回應" in r.result and c.spoken == []
    assert STATE["last_claude_task"]["status"] == "failed" and DISPLAYS[-1] == "Claude 服務沒有回應"


def test_bridge_http_error():
    Bridge.post_code = 500
    r = run(acc.ask_claude_code(Conn(), "x"))
    assert "回應錯誤" in r.result and STATE["last_claude_task"]["status"] == "failed"


def test_missing_token(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_BRIDGE_TOKEN")
    monkeypatch.setattr(acc, "TOKEN_FILE", tmp_path / "none")
    r = run(acc.ask_claude_code(Conn(), "x"))
    assert "密鑰沒有設定" in r.result
    (tmp_path / "tok").write_text("tok\n")
    monkeypatch.setattr(acc, "TOKEN_FILE", tmp_path / "tok")
    assert acc.load_token() == "tok"


def test_interrupted_no_reminder_speech():
    c = Conn()
    orig = acc.bridge_get_job

    async def abort_then_get(*a):
        c.sentence_id = "s2"  # 使用者開了新一輪對話
        return await orig(*a)

    acc.bridge_get_job = abort_then_get
    try:
        run(acc.ask_claude_code(c, "x"))
    finally:
        acc.bridge_get_job = orig
    assert c.spoken == ["Claude 已經收到，開始處理了。"]
    assert "Claude 處理中 30 秒" in DISPLAYS  # 畫面照樣更新


def test_bridge_restarted_job_lost():
    c = Conn()
    orig = acc.bridge_get_job

    async def lost(*a):
        Bridge.jobs.clear()
        return await orig(*a)

    acc.bridge_get_job = lost
    try:
        r = run(acc.ask_claude_code(c, "x"))
    finally:
        acc.bridge_get_job = orig
    assert "重新啟動過" in r.result and STATE["last_claude_task"]["status"] == "unknown"
