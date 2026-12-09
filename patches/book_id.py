"""書 id：只依 .ebook 內容（檔內書名＋全部章名，依章序）計算，與裝置、路徑、檔名、排版無關。

語音續聽進度與 server 端書庫共用同一個函式，兩邊算出來的 id 必須一致：
- 裝置端：read_page(toc=true) 回 .ebook 檔頭的 book_title 與 toc（全部章名）。
- 書庫端：解析同一個 .ebook 檔頭的書名與章節標題列表，直接呼叫 book_id()。

正規化（每個字串各自做）：Unicode NFKC → 移除所有空白（含全形空白、換行）→ 英文轉小寫。
不做繁簡轉換：同一本 .ebook 兩邊讀到的字一樣；繁簡不同的兩個檔視為不同的書。
"""

import hashlib
import re
import unicodedata
from typing import Iterable

VERSION = "bk1"  # 正規化或組合規則改了就換版本前綴，舊進度自然對不上而不是對錯
_SPACE = re.compile(r"\s+")


def normalize(text: str) -> str:
    return _SPACE.sub("", unicodedata.normalize("NFKC", text or "")).lower()


def book_id(title: str, chapter_titles: Iterable[str]) -> str:
    """回傳 "bk1-" + SHA-256 前 20 個十六進位字元。

    組合：normalize(書名) + U+001F + 各章 normalize(章名) 以 U+001E 相接（保留順序與空章名的位置）。
    """
    payload = normalize(title) + "\x1f" + "\x1e".join(normalize(t) for t in chapter_titles)
    return f"{VERSION}-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:20]}"
