"""書庫 L0 主機端測試：書 id 一致性、模糊比對、schema 升級、alias 進度、拒收、HTTP API。
執行（需 opencc-python-reimplemented、aiohttp、pytest-aiohttp）：python -m pytest -q tests/test_library.py
"""

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "patches"))

import book_id as bid  # noqa: E402
import library as lb  # noqa: E402
import library_http as lh  # noqa: E402
import reader_progress as rp  # noqa: E402
from epdbook_lite import open_ebook  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "sample.ebook"  # eink-devtools stamp_ebook 蓋過固定 id 的合成書
FIXTURE_EXTRA_ID = "c0775cb5ebf16fec4cbfe9def019a69a"
REAL_BOOKS = Path.home() / "eink-devtools" / "var" / "sd" / "metalio" / "e-ink" / "books"

# 與 eink-devtools tests/test_book_id.py 的 VECTORS 逐字相同
VECTORS = [
    ("機戰：全金屬風暴", ["內容簡介", "第一章 風起", "第二章　雲湧"], "bk1-894583d7fdc305d79826", "000e25957f0cd6b89ebd71d28b119d68"),
    ("Hello Book", [" Intro ", "Chapter 1", ""], "bk1-ce94ec50804653084984", "a75287fee4f0ba1b5f05e12814b3d0cd"),
    ("从网络神豪开始", [], "bk1-09cd81fa50854846fa74", "d36ef59d6089b8ac20b042a93a090080"),
]


@pytest.mark.parametrize(("title", "chapters", "expect_id", "expect_extra"), VECTORS)
def test_shared_vectors(title, chapters, expect_id, expect_extra):
    assert bid.book_id(title, chapters) == expect_id
    assert lb.ebook_extra_id(expect_id) == expect_extra


@pytest.fixture
def lib(tmp_path):
    books = tmp_path / "books"
    books.mkdir()
    shutil.copy(FIXTURE, books / "測試書：星海遠航.ebook")
    return lb.Library(str(tmp_path / "library.db"), str(books))


def test_scan_uses_p0_book_id_and_matches_devtools_stamp(lib):
    assert lib.refresh() is True
    assert lib.refresh() is False  # 目錄沒變不重掃
    [b] = lib.books()
    e = open_ebook(FIXTURE)
    assert b["id"] == bid.book_id(e.meta.title, [c.title for c in e.chapters])  # 與 P0 續聽同函式
    assert b["ebook_book_id"] == lb.ebook_extra_id(b["id"]) == FIXTURE_EXTRA_ID  # 與 eink-devtools 寫入的一致
    assert (b["title"], b["author"], b["chapter_count"]) == ("測試書：星海遠航", "測試作者", 3)
    chs = lib.chapters(b["id"])
    assert [c["number"] for c in chs] == [None, 1, 2]
    assert chs[2]["chars"] == 5 * 300
    prev = lib.chapter_preview(b["id"], 2, 10)
    assert prev["text"] == "風暴來了。風暴來了。" and prev["truncated"] is True
    assert lib.chapter_preview(b["id"], 9, 10) is None


@pytest.mark.skipif(not REAL_BOOKS.is_dir(), reason="沒有 eink-devtools 轉好的書")
def test_real_books_extra_id_matches_library_id():
    """make ebook（1.13.0 起）寫入的 extra.book_id 必須等於書庫依書名＋章名算出的 id。"""
    files = sorted(REAL_BOOKS.glob("*.ebook"))
    assert files
    for f in files:
        e = open_ebook(f)
        assert e.meta.book_id == lb.ebook_extra_id(bid.book_id(e.meta.title, [c.title for c in e.chapters])), f.name


BOOKS = [{"title": "機戰：全金屬風暴", "author": "辰燃"}, {"title": "從網絡神豪開始", "author": "某作者"}]


@pytest.mark.parametrize("query", ["機戰", "全金屬風爆", "那本機戰的", "机战", "機戰：全金屬風暴", "念全金屬風暴這本書", "辰燃"])
def test_fuzzy_match_hits_full_metal(query):
    hits = lb.match_books(query, BOOKS, lb._default_to_trad())
    assert hits and hits[0][1]["title"] == "機戰：全金屬風暴", query


def test_fuzzy_match_other_and_miss():
    conv = lb._default_to_trad()
    assert lb.match_books("网络神豪", BOOKS, conv)[0][1]["title"] == "從網絡神豪開始"
    assert lb.match_books("三體", BOOKS, conv) == []
    assert lb.match_books("", BOOKS, conv) == []


def _schema(path, name):
    with sqlite3.connect(path) as c:
        return c.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]


def test_migrate_on_existing_p0_db_keeps_listen_progress(tmp_path, lib):
    """在 P0 ProgressStore 建出來的 DB（複本）上升級：listen_progress 結構與資料不變、可重複執行。"""
    db = tmp_path / "library.db"
    rp.ProgressStore(str(db)).put("bk1-old", {"book_title": "x", "chapter_index": 1, "anchor": "s1/0/0/1"})
    before = _schema(db, "listen_progress")
    lib.migrate()
    lib.migrate()
    assert _schema(db, "listen_progress") == before
    with sqlite3.connect(db) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == lb.SCHEMA_VERSION
        assert c.execute("SELECT anchor FROM listen_progress").fetchone()[0] == "s1/0/0/1"
        assert {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")} >= {
            "listen_progress", "books", "chapters", "book_aliases"}


def test_progress_and_alias_when_chapters_change(tmp_path, lib):
    lib.refresh()
    [b] = lib.books()
    old_id = b["id"]
    assert lib.progress(old_id) is None  # 還沒有 listen_progress 表
    rp.ProgressStore(lib.db_path).put(old_id, {"book_title": b["title"], "chapter_index": 1, "chapter": "第一章 啟程",
                                               "anchor": "s1/0/0/1", "skip": 3, "sentence": "大家都很興奮"})
    p = lib.progress(old_id)
    assert p["chapter"] == "第一章 啟程" and p["percent"] == 33.3 and p["from_alias"] is False

    # 同檔名換成章名不同的版本（用另一個合成書模擬）→ 新 id、記 alias、進度經 alias 找回
    sys.path.insert(0, str(Path.home() / "ai" / "Metalio-E-INK4-Plus" / "tools" / "ebook"))
    writer = pytest.importorskip("epdbook.writer")
    w = writer.EbookWriter(title="測試書：星海遠航", author="測試作者", extra='{"book_id": "x"}')
    for t in ("內容簡介", "第一章 啟程", "第二章　風暴", "第三章 歸來"):
        w.add_chapter(writer.ChapterDraft(title=t, items=[writer.ContentItem(kind="text", paragraphs=[t])]))
    w.write(Path(lib.books_dir) / "測試書：星海遠航.ebook")
    assert lib.refresh() is True
    [nb] = lib.books()
    assert nb["id"] != old_id and nb["chapter_count"] == 4
    assert lib.resolve_id(old_id) == nb["id"]
    p = lib.progress(nb["id"])
    assert p["book_id"] == old_id and p["from_alias"] is True and p["percent"] == 25.0


def test_reject_unknown_version_and_remove_missing(lib):
    bad = Path(lib.books_dir) / "壞書.ebook"
    data = bytearray(FIXTURE.read_bytes())
    data[4:6] = (2).to_bytes(2, "little")  # 版本 2：不認識
    bad.write_bytes(bytes(data))
    lib.refresh()
    assert [b["title"] for b in lib.books()] == ["測試書：星海遠航"]
    assert "unsupported version 2" in lib.rejected["壞書.ebook"]
    (Path(lib.books_dir) / "測試書：星海遠航.ebook").unlink()
    lib.refresh()
    assert lib.books() == []


def test_is_internal():
    assert lh._is_internal("127.0.0.1") and lh._is_internal("172.31.255.1") and lh._is_internal("10.255.0.1")
    assert lh._is_internal("::1") and lh._is_internal("::ffff:172.31.255.1")
    assert not lh._is_internal("8.8.8.8") and not lh._is_internal(None) and not lh._is_internal("bogus")


def test_load_api_key_priority(tmp_path, monkeypatch):
    monkeypatch.delenv("LIBRARY_API_KEY", raising=False)
    k = lh.load_api_key({}, str(tmp_path))
    assert len(k) >= 24 and (tmp_path / "library.key").stat().st_mode & 0o777 == 0o600
    assert lh.load_api_key({}, str(tmp_path)) == k  # 第二次讀同一把
    assert lh.load_api_key({"library": {"api_key": "cfg"}}, str(tmp_path)) == "cfg"
    monkeypatch.setenv("LIBRARY_API_KEY", "env")
    assert lh.load_api_key({"library": {"api_key": "cfg"}}, str(tmp_path)) == "env"


@pytest.fixture
async def client(aiohttp_client, lib):
    from aiohttp import web

    app = web.Application()
    app.add_routes(lh.LibraryHandler(lib, "k123").routes())
    return await aiohttp_client(app)


async def test_api_requires_key(client):
    for headers in ({}, {"X-API-Key": "wrong"}):
        r = await client.get("/v1/library/books", headers=headers)
        assert r.status == 401
        j = await r.json()
        assert j["success"] is False and j["error"]["code"] == "UNAUTHORIZED"


async def test_api_endpoints(client):
    h = {"X-API-Key": "k123"}
    r = await client.get("/v1/library/books", headers=h)
    assert r.status == 200
    [b] = (await r.json())["data"]["items"]
    r = await client.get("/v1/library/books", params={"q": "星海远航"}, headers=h)
    assert (await r.json())["data"]["items"][0]["id"] == b["id"]
    r = await client.get(f"/v1/library/books/{b['id']}", headers=h)
    d = (await r.json())["data"]
    assert [c["title"] for c in d["chapters"]] == ["內容簡介", "第一章 啟程", "第二章　風暴"]
    r = await client.get(f"/v1/library/books/{b['id']}/chapters/1", params={"max": "4"}, headers=h)
    assert (await r.json())["data"]["text"] == "船離開港"
    r = await client.get(f"/v1/library/books/{b['id']}/progress", headers=h)
    assert r.status == 200 and (await r.json())["data"]["progress"] is None
    assert (await client.get("/v1/library/books/bk1-none", headers=h)).status == 404
    assert (await client.get(f"/v1/library/books/{b['id']}/chapters/99", headers=h)).status == 404
    assert (await client.get(f"/v1/library/books/{b['id']}/chapters/x", headers=h)).status == 400
    assert (await client.get("/v1/library/books", params={"limit": "0"}, headers=h)).status == 400
    assert (await client.get(f"/v1/library/books/{b['id']}/chapters/1", params={"max": "99999"}, headers=h)).status == 400
    r = await client.get("/library/")
    assert r.status == 200 and "書庫" in await r.text()
