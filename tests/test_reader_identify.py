"""_identify：書庫命中不問裝置；裝置目錄逾時降級並負快取。主機測試，xiaozhi 的模組以 stub 代替。"""

import asyncio
import json
import sqlite3
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PATCHES = Path(__file__).resolve().parents[1] / "patches"


@pytest.fixture
def mx(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(PATCHES))
    import book_id
    import reader_progress

    def stub(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs, __path__=[])
        monkeypatch.setitem(sys.modules, name, mod)

    for name in ("core", "core.utils", "core.providers", "core.providers.tools", "core.providers.tools.device_mcp",
                 "core.providers.tts", "core.providers.tts.dto", "plugins_func"):
        stub(name)
    stub("core.providers.tools.base", ToolType=MagicMock(), ToolDefinition=object, ToolExecutor=object)
    stub("plugins_func.register", Action=MagicMock(), ActionResponse=object)
    stub("core.providers.tools.device_mcp.mcp_handler", call_mcp_tool=None)
    stub("core.utils.trad_convert", to_traditional=str)
    stub("core.providers.tts.dto.dto", ContentType=MagicMock(), SentenceType=MagicMock(), TTSMessageDTO=object)
    stub("core.utils.reader_progress", **vars(reader_progress))
    stub("core.utils.book_id", book_id=book_id.book_id)
    stub("core.utils.library_source", TOOL="library.read_page", sentence_offset=lambda *a, **k: None)

    import importlib.util

    spec = importlib.util.spec_from_file_location("core.providers.tools.device_mcp.mcp_executor", PATCHES / "mcp_executor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.STORE = reader_progress.ProgressStore(str(tmp_path / "library.db"))
    return mod


PAGE = {"anchor": "s1/0/0/1", "book_title": "長篇書", "toc_n": 3044}


def test_library_hit_skips_device(mx):
    with sqlite3.connect(mx.STORE.path) as db:
        db.execute("CREATE TABLE books (id TEXT, title TEXT, chapter_count INTEGER)")
        db.execute("INSERT INTO books VALUES ('bk1-x', '長篇書', 3044)")
    mx.call_mcp_tool = AsyncMock()
    assert asyncio.run(mx._identify(MagicMock(), "t", PAGE)) == {"book_id": "bk1-x", "book_title": "長篇書"}
    mx.call_mcp_tool.assert_not_called()


def test_toc_timeout_degrades_and_is_cached(mx):
    # 沒有 books 表 → sqlite 錯誤要記 warning 並改問裝置
    conn = MagicMock()
    mx.call_mcp_tool = AsyncMock(side_effect=TimeoutError("工具调用请求超时"))
    assert asyncio.run(mx._identify(conn, "t", PAGE)) is None
    assert asyncio.run(mx._identify(conn, "t", PAGE)) is None
    assert mx.call_mcp_tool.await_count == 1
    assert conn.logger.bind.return_value.warning.call_count == 2


def test_not_in_library_uses_device_toc(mx):
    mx.call_mcp_tool = AsyncMock(return_value=json.dumps({"text": "", "toc": ["一", "二"]}))
    book = asyncio.run(mx._identify(MagicMock(), "t", PAGE))
    assert book == {"book_id": mx.make_book_id("長篇書", ["一", "二"]), "book_title": "長篇書"}
