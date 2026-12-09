"""容器內驗證三個 device_state call site（假 conn；bridge 與新聞 API 用本機 stub／monkeypatch，不打真的）。
用法：docker exec -i xiaozhi-esp32-server python - < tests/verify_device_state.py
"""
import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, "/opt/xiaozhi-esp32-server")
import httpx  # noqa: E402

import plugins_func.functions.ask_claude_code as acc  # noqa: E402
import plugins_func.functions.checklist_plugin as cl  # noqa: E402
import plugins_func.functions.get_news_from_newsnow as news  # noqa: E402
from core.utils.device_state import get_state, put_state  # noqa: E402

DEV = "de:v1:ce:st:at:e0"


class Conn:
    device_id = DEV.upper()
    client_abort = True  # 假 conn 沒有 tts／websocket：跳過語音提醒，畫面顯示失敗只記 log
    config = {"plugins": {"get_news_from_newsnow": {"news_sources": "Hacker News"}}}


class Bridge(BaseHTTPRequestHandler):
    code = 200

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        # bridge 收到請求當下，狀態應已是 running
        Bridge.seen = httpx.get("http://127.0.0.1:8010/device-state/last_claude_task", headers={"Device-Id": DEV}).json()
        self.send_response(202 if Bridge.code == 200 else Bridge.code)
        self.end_headers()
        self.wfile.write(json.dumps({"job_id": "j1", "status": "running"}).encode())

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"job_id": "j1", "status": "done", "summary": "stub 摘要：已完成"}).encode())

    def log_message(self, *a):
        pass


async def main():
    c = Conn()
    # a) 刪除二次確認
    async with httpx.AsyncClient() as h:
        r = await h.post("http://127.0.0.1:8010/checklist/items", json={"device_id": DEV, "title": "驗證用待辦"})
    item_id = r.json()["data"]["id"]
    r1 = await cl.delete_todo(c, "驗證用待辦", confirm=True)  # 第一次就帶 confirm 也只複述
    st = await get_state(DEV, "pending_delete")
    print("a1", "找到這一筆" in r1.result, st)
    assert st["item_id"] == item_id
    await put_state(DEV, "pending_delete", {"item_id": item_id, "expires_at": "2000-01-01T00:00:00+08:00"})
    r2 = await cl.delete_todo(c, "驗證用待辦", confirm=True)  # 已逾時 → 重新複述，舊記錄被新 expires 覆蓋
    st2 = await get_state(DEV, "pending_delete")
    print("a2 expired->", "找到這一筆" in r2.result, st2)
    assert st2["expires_at"] > "2001"
    r3 = await cl.delete_todo(c, "驗證用待辦", confirm=True)
    print("a3", r3.result, await get_state(DEV, "pending_delete"))
    assert "已刪除" in r3.result and await get_state(DEV, "pending_delete") is None

    # b) 新聞追問
    async def fake_list(conn, src):
        return [{"title": "Stub News", "url": "https://example.com/stub"}]

    async def fake_detail(url):
        return f"detail of {url}"

    news.fetch_news_from_api, news.fetch_news_detail = fake_list, fake_detail
    await news.get_news_from_newsnow(c, source="Hacker News")
    print("b1", await get_state(DEV, "last_newsnow_link"))
    rd = await news.get_news_from_newsnow(Conn(), detail=True)  # 新 conn 物件＝模擬重連
    print("b2", "https://example.com/stub" in rd.result)
    assert "https://example.com/stub" in rd.result

    # c) ask_claude_code
    srv = HTTPServer(("127.0.0.1", 0), Bridge)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    acc.BRIDGE_URL = f"http://127.0.0.1:{srv.server_port}"
    os.environ["CLAUDE_BRIDGE_TOKEN"] = "stub"  # 不用真 token
    acc.POLL_SECONDS = 0.05
    await acc.ask_claude_code(c, "驗證任務 A")
    print("c0 running-during-call", Bridge.seen)
    assert Bridge.seen["value"]["status"] == "sending" and "finished_at" not in Bridge.seen["value"]
    print("c1 done", await get_state(DEV, "last_claude_task"))
    Bridge.code = 500
    await acc.ask_claude_code(c, "驗證任務 B")
    print("c2 status", await get_state(DEV, "last_claude_task"))
    acc.BRIDGE_URL = "http://127.0.0.1:1"
    await acc.ask_claude_code(c, "驗證任務 C")
    rec = await get_state(DEV, "last_claude_task")
    print("c3 conn", rec)
    assert rec["status"] == "failed" and rec["task"] == "驗證任務 C" and rec["finished_at"]
    print("c4 check:", (await acc.check_last_task_status(Conn())).result)
    await put_state(DEV, "last_claude_task", None)
    print("c5 empty:", (await acc.check_last_task_status(Conn())).result)
    # 留一筆 running 給 host 端查 DB 用，最後由外部清除
    await put_state(DEV, "last_claude_task", {"task": "db 驗證", "status": "running", "started_at": "x"})
    await put_state(DEV, "last_newsnow_link", {"url": "u"})
    print("ALL OK")


asyncio.run(main())
