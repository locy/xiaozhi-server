"""Server 書庫（L0）：掃描 data/books/*.ebook 入庫、書名模糊比對、查目錄／單章預覽／續聽進度。

- 書檔由 eink-devtools `make publish` 原子複製進 data/books/；這裡只讀不寫書檔。
- 索引與 P0 續聽進度同一個 SQLite（data/library.db）：本模組只新增 books／chapters／book_aliases 表，
  listen_progress 只讀（結構由 reader_progress.py 管）。
- 懶掃描：每次查詢先比對 books/ 目錄的 (檔名, 大小, mtime) 簽章，有變才重掃。
- 書 id 一律用 P0 的 book_id(書名, 章名列表)；檔案內容改了但章名沒變，id 不變、進度沿用；
  章名改了 id 會變，同檔名或同書名的舊 id 記進 book_aliases（查進度時一併找舊 id）。
純 Python（stdlib＋可選 opencc），主機可測。
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from typing import Callable, Iterator, Optional
from zoneinfo import ZoneInfo

try:  # container 內路徑
    from core.utils.book_id import book_id as make_book_id
    from core.utils.epdbook_lite import chapter_text, open_ebook
except ImportError:  # 主機測試：patches/ 在 sys.path
    from book_id import book_id as make_book_id  # type: ignore[no-redef]
    from epdbook_lite import chapter_text, open_ebook  # type: ignore[no-redef]

TZ = ZoneInfo("Asia/Taipei")
SCHEMA_VERSION = 1  # PRAGMA user_version；書庫表結構改了就 +1 並在 _migrate 加升級步驟
try:  # container：沿用 xiaozhi 的 loguru 設定，docker logs 看得到
    from config.logger import setup_logging

    log = setup_logging().bind(tag=__name__)
except ImportError:
    log = logging.getLogger(__name__)


def _default_to_trad() -> Callable[[str], str]:
    try:
        from core.utils.trad_convert import to_traditional

        return to_traditional
    except ImportError:
        pass
    try:
        from opencc import OpenCC

        return OpenCC("s2twp").convert
    except ImportError:
        return lambda s: s


# ---------- 章號解析（與 eink-devtools ebook.chapter_number 同規則） ----------
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CHAPTER_RE = re.compile(r"\s*第\s*([0-9０-９]+|[零〇一二兩三四五六七八九十百千]+)\s*[章節回]")


def chapter_number(title: str) -> Optional[int]:
    """「第二百五十四章…」「第567章…」→ 章號；不是第N章就 None。"""
    m = _CHAPTER_RE.match(title)
    if not m:
        return None
    num = m.group(1)
    if num[0] in "0123456789０１２３４５６７８９":
        return int(num.translate(str.maketrans("０１２３４５６７８９", "0123456789")))
    total, digit = 0, 0
    for c in num:
        if c in _CN_UNITS:
            total += (digit or 1) * _CN_UNITS[c]
            digit = 0
        else:
            digit = _CN_DIGITS[c]
    return total + digit


# ---------- 書名模糊比對（純函式） ----------
# 口語贅字只從「查詢」去掉（「那本機戰的」「念全金屬風暴這本書」）
_FILLERS = re.compile(r"那一本|這一本|那本|這本|一本|小說|的書|的|書|念|唸|讀|聽|播放|播")


def normalize_key(text: str, to_trad: Callable[[str], str]) -> str:
    """簡轉繁 → NFKC → 小寫 → 只留文字與數字。"""
    text = unicodedata.normalize("NFKC", to_trad(text or "")).lower()
    return "".join(c for c in text if c.isalnum())


def match_score(query_key: str, title_key: str, author_key: str = "") -> float:
    """0～1；≥ MATCH_THRESHOLD 視為命中。"""
    if not query_key or not title_key:
        return 0.0
    if query_key == title_key:
        return 1.0
    if query_key in title_key:
        return 0.9
    if author_key and (query_key == author_key or query_key in author_key):
        return 0.8
    ratio = difflib.SequenceMatcher(None, query_key, title_key).ratio()
    # 部分書名＋錯字（「全金屬風爆」）：查詢與書名中等長片段的最佳相似度
    n = len(query_key)
    partial = max(
        (difflib.SequenceMatcher(None, query_key, title_key[i : i + n]).ratio() for i in range(max(1, len(title_key) - n + 1))),
        default=0.0,
    )
    return max(ratio, partial * 0.85)


MATCH_THRESHOLD = 0.5


def match_books(query: str, books: list[dict], to_trad: Callable[[str], str]) -> list[tuple[float, dict]]:
    """回傳 [(分數, 書)]，依分數高到低，只含命中的。books 每筆需有 title、author。"""
    q = normalize_key(_FILLERS.sub("", to_trad(query or "")), to_trad)
    if not q:  # 整句都是贅字（「那本書」）→ 用原字串再試一次
        q = normalize_key(query, to_trad)
    scored = [
        (match_score(q, normalize_key(b["title"], to_trad), normalize_key(b.get("author", ""), to_trad)), b) for b in books
    ]
    return sorted((s for s in scored if s[0] >= MATCH_THRESHOLD), key=lambda s: -s[0])


# ---------- 書庫 ----------
class Library:
    def __init__(self, db_path: str, books_dir: str, to_trad: Optional[Callable[[str], str]] = None) -> None:
        self.db_path = db_path
        self.books_dir = books_dir
        self.to_trad = to_trad or _default_to_trad()
        self._lock = threading.Lock()
        self._signature: Optional[tuple] = None
        self.rejected: dict[str, str] = {}  # 檔名 → 拒收原因（版本不認識、壞檔）

    # --- DB ---
    @contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            else:
                yield conn
        finally:
            conn.close()

    def migrate(self) -> None:
        """在既有 DB（可能已有 P0 的 listen_progress）上安全建表；整段一個 transaction，可重複執行。"""
        with self._db(write=True) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS books (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        author TEXT NOT NULL DEFAULT '',
                        file_name TEXT NOT NULL UNIQUE,
                        file_sha256 TEXT NOT NULL,
                        file_size INTEGER NOT NULL,
                        file_mtime_ns INTEGER NOT NULL,
                        ebook_book_id TEXT NOT NULL DEFAULT '',
                        chapter_count INTEGER NOT NULL,
                        chars INTEGER NOT NULL,
                        added_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )"""
                )
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS chapters (
                        book_id TEXT NOT NULL,
                        idx INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        number INTEGER,
                        chars INTEGER NOT NULL,
                        PRIMARY KEY (book_id, idx)
                    )"""
                )
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS book_aliases (
                        old_id TEXT PRIMARY KEY,
                        new_id TEXT NOT NULL,
                        title TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    )"""
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_book_aliases_new ON book_aliases(new_id)")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # --- 掃描 ---
    def _dir_signature(self) -> tuple:
        try:
            entries = [e for e in os.scandir(self.books_dir) if e.is_file() and e.name.endswith(".ebook")]
        except FileNotFoundError:
            return ()
        return tuple(sorted((e.name, e.stat().st_size, e.stat().st_mtime_ns) for e in entries))

    def refresh(self, force: bool = False) -> bool:
        """books/ 有變才重掃；回傳是否重掃。"""
        with self._lock:
            sig = self._dir_signature()
            if not force and sig == self._signature:
                return False
            if self._signature is None:
                self.migrate()
            self._scan(sig)
            self._signature = sig
            return True

    def _scan(self, sig: tuple) -> None:
        now = datetime.now(TZ).isoformat(timespec="seconds")
        with self._db() as conn:
            rows = {r["file_name"]: dict(r) for r in conn.execute("SELECT * FROM books")}
        present = {name for name, _, _ in sig}
        for name, size, mtime_ns in sig:
            row = rows.get(name)
            if row and row["file_size"] == size and row["file_mtime_ns"] == mtime_ns:
                continue
            path = os.path.join(self.books_dir, name)
            try:
                sha = _sha256_file(path)
                if row and row["file_sha256"] == sha:  # 只有 mtime 變（重新複製同一檔）
                    with self._db(write=True) as conn:
                        conn.execute("UPDATE books SET file_mtime_ns=? WHERE file_name=?", (mtime_ns, name))
                    continue
                entry = self._read_book(path, name, sha, size, mtime_ns)
            except (OSError, ValueError, EOFError, IndexError) as e:  # 壞檔／版本不認識：拒收、記 log，不影響其他書
                self.rejected[name] = str(e)
                log.warning(f"書庫拒收 {name}：{e}")
                continue
            self.rejected.pop(name, None)
            self._upsert(entry, row, now, present)
        gone = [n for n in rows if n not in present]
        if gone:
            with self._db(write=True) as conn:
                for n in gone:
                    conn.execute("DELETE FROM chapters WHERE book_id=?", (rows[n]["id"],))
                    conn.execute("DELETE FROM books WHERE file_name=?", (n,))
            log.info(f"書庫移除（檔案已不在）：{', '.join(gone)}")

    def _read_book(self, path: str, name: str, sha: str, size: int, mtime_ns: int) -> dict:
        book = open_ebook(path)
        chapters = []
        for ch in book.chapters:
            text = chapter_text(book, ch.index)
            chapters.append((ch.index, ch.title, chapter_number(ch.title), sum(1 for c in text if not c.isspace())))
        return {
            "id": make_book_id(book.meta.title, [ch.title for ch in book.chapters]),
            "title": book.meta.title or os.path.splitext(name)[0],
            "author": book.meta.author,
            "file_name": name,
            "file_sha256": sha,
            "file_size": size,
            "file_mtime_ns": mtime_ns,
            "ebook_book_id": book.meta.book_id,
            "chapters": chapters,
        }

    def _upsert(self, e: dict, old_row: Optional[dict], now: str, present: set) -> None:
        with self._db(write=True) as conn:
            # 舊版本＝同檔名，或同書名且檔案已不在（改名上架）：id 不同就記 alias、刪舊索引
            # （進度表不動，查詢時經 alias 找回）；同書名但檔案還在的視為另一本書
            olds = [o for o in conn.execute("SELECT id, title, file_name, added_at FROM books WHERE (file_name=? OR title=?) AND id<>?",
                                            (e["file_name"], e["title"], e["id"]))
                    if o["file_name"] == e["file_name"] or o["file_name"] not in present]
            added_at = old_row["added_at"] if old_row else now
            for o in olds:
                conn.execute(
                    "INSERT OR REPLACE INTO book_aliases (old_id, new_id, title, created_at) VALUES (?, ?, ?, ?)",
                    (o["id"], e["id"], o["title"], now),
                )
                conn.execute("UPDATE book_aliases SET new_id=? WHERE new_id=?", (e["id"], o["id"]))
                conn.execute("DELETE FROM chapters WHERE book_id=?", (o["id"],))
                conn.execute("DELETE FROM books WHERE id=?", (o["id"],))
                added_at = min(added_at, o["added_at"])
            conn.execute("DELETE FROM book_aliases WHERE old_id=?", (e["id"],))  # 改回舊版時不要自己指向別人
            dup = conn.execute("SELECT file_name FROM books WHERE id=? AND file_name<>?", (e["id"], e["file_name"])).fetchone()
            if dup:
                log.warning(f"書庫：{dup['file_name']} 與 {e['file_name']} 是同一本書（id {e['id']}），以後者為準")
                conn.execute("DELETE FROM books WHERE id=?", (e["id"],))
            conn.execute("DELETE FROM books WHERE file_name=?", (e["file_name"],))
            conn.execute("DELETE FROM chapters WHERE book_id=?", (e["id"],))
            conn.execute(
                """INSERT INTO books (id, title, author, file_name, file_sha256, file_size, file_mtime_ns,
                       ebook_book_id, chapter_count, chars, added_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (e["id"], e["title"], e["author"], e["file_name"], e["file_sha256"], e["file_size"], e["file_mtime_ns"],
                 e["ebook_book_id"], len(e["chapters"]), sum(c[3] for c in e["chapters"]), added_at, now),
            )
            conn.executemany("INSERT INTO chapters (book_id, idx, title, number, chars) VALUES (?, ?, ?, ?, ?)",
                             [(e["id"], *c) for c in e["chapters"]])
        log.info(f"書庫入庫：{e['title']}（{e['id']}，{len(e['chapters'])} 章）")

    # --- 查詢 ---
    def resolve_id(self, book_id: str) -> Optional[str]:
        """現行 id 或舊 id（alias）→ 現行 id；找不到 None。"""
        with self._db() as conn:
            if conn.execute("SELECT 1 FROM books WHERE id=?", (book_id,)).fetchone():
                return book_id
            row = conn.execute("SELECT new_id FROM book_aliases WHERE old_id=?", (book_id,)).fetchone()
            if row and conn.execute("SELECT 1 FROM books WHERE id=?", (row["new_id"],)).fetchone():
                return str(row["new_id"])
        return None

    def books(self) -> list[dict]:
        with self._db() as conn:
            return [_public(dict(r)) for r in conn.execute("SELECT * FROM books ORDER BY added_at, title")]

    def search(self, query: str) -> list[tuple[float, dict]]:
        return match_books(query, self.books(), self.to_trad)

    def book(self, book_id: str) -> Optional[dict]:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        return _public(dict(row)) if row else None

    def chapters(self, book_id: str, offset: int = 0, limit: int = 200) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT idx, title, number, chars FROM chapters WHERE book_id=? ORDER BY idx LIMIT ? OFFSET ?",
                (book_id, limit, offset))]

    def chapter_preview(self, book_id: str, idx: int, max_chars: int) -> Optional[dict]:
        with self._db() as conn:
            b = conn.execute("SELECT file_name, chapter_count FROM books WHERE id=?", (book_id,)).fetchone()
            ch = conn.execute("SELECT title FROM chapters WHERE book_id=? AND idx=?", (book_id, idx)).fetchone()
        if not b or not ch:
            return None
        text = chapter_text(open_ebook(os.path.join(self.books_dir, b["file_name"])), idx)
        return {"idx": idx, "title": ch["title"], "text": text[:max_chars], "truncated": len(text) > max_chars,
                "total_chars": len(text)}

    def progress(self, book_id: str) -> Optional[dict]:
        """listen_progress（P0）唯讀；含 alias 舊 id，取最新一筆。"""
        with self._db() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='listen_progress'").fetchone():
                return None
            ids = [book_id] + [r["old_id"] for r in conn.execute("SELECT old_id FROM book_aliases WHERE new_id=?", (book_id,))]
            marks = ",".join("?" * len(ids))
            row = conn.execute(f"SELECT * FROM listen_progress WHERE book_id IN ({marks}) ORDER BY updated_at DESC LIMIT 1",
                               ids).fetchone()
            total = conn.execute("SELECT chapter_count FROM books WHERE id=?", (book_id,)).fetchone()
        if not row:
            return None
        p = dict(row)
        n = total["chapter_count"] if total else 0
        p["percent"] = round(100 * max(p["chapter_index"], 0) / n, 1) if n and p["chapter_index"] >= 0 else None
        p["from_alias"] = p["book_id"] != book_id
        return p


def _public(row: dict) -> dict:
    row.pop("file_mtime_ns", None)
    return row


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ebook_extra_id(bid: str) -> str:
    """寫進 .ebook Metadata.extra.book_id 的值：書 id 的 sha256 前 32 hex（符合 uuid hex 格式；eink-devtools 同規則）。"""
    return hashlib.sha256(bid.encode("utf-8")).hexdigest()[:32]
