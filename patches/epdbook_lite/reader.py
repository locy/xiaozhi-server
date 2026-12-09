"""`.ebook` 唯讀解析（精簡自 epdbook format.py＋reader.py，語意與韌體 EbookDocument 對齊）。

只解析檔頭、Metadata、章節目錄與文字區塊；圖片區塊略過。
"""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, List, Union

MAGIC = b"EBOK"
SUPPORTED_VERSIONS = (1,)
BLOCK_TEXT = 0x01
BF_ZLIB = 1 << 0
CTRL_PARA = 0x1E  # 段落分隔
HEADER_SIZE = 64
CHAPTER_ENTRY_SIZE = 32
BLOCK_HEADER_SIZE = 8
HEADER_STRUCT = struct.Struct("<4sHHIHH12I")
CHAPTER_STRUCT = struct.Struct("<III HH I I 8x")
BLOCK_STRUCT = struct.Struct("<BBHHH")


@dataclass
class ChapterInfo:
    index: int
    title: str
    data_offset: int
    data_length: int
    uncompressed_total: int
    block_count: int


@dataclass
class EbookMeta:
    title: str = ""
    author: str = ""
    lang: str = ""
    extra: str = ""

    @property
    def book_id(self) -> str:
        """Metadata.extra 的 book_id；缺失或不是 JSON 回空字串。"""
        try:
            obj = json.loads(self.extra) if self.extra else {}
        except ValueError:
            return ""
        return str(obj.get("book_id") or "") if isinstance(obj, dict) else ""


@dataclass
class EbookFile:
    path: Path
    version: int = 0
    meta: EbookMeta = field(default_factory=EbookMeta)
    chapters: List[ChapterInfo] = field(default_factory=list)


def _read_exact(fp: BinaryIO, n: int) -> bytes:
    data = fp.read(n)
    if len(data) != n:
        raise EOFError(f"need {n} bytes, got {len(data)}")
    return data


def _read_u16_str(fp: BinaryIO) -> str:
    (n,) = struct.unpack("<H", _read_exact(fp, 2))
    return _read_exact(fp, n).decode("utf-8", errors="replace") if n else ""


def open_ebook(path: Union[str, Path]) -> EbookFile:
    """讀檔頭、Metadata、章節目錄；magic 錯或版本不認識丟 ValueError。"""
    path = Path(path)
    with path.open("rb") as fp:
        fields = HEADER_STRUCT.unpack(_read_exact(fp, HEADER_SIZE))
        if fields[0] != MAGIC:
            raise ValueError(f"bad magic {fields[0]!r}")
        if fields[1] not in SUPPORTED_VERSIONS:
            raise ValueError(f"unsupported version {fields[1]}")
        book = EbookFile(path=path, version=fields[1])
        fp.seek(fields[6])
        book.meta = EbookMeta(*(_read_u16_str(fp) for _ in range(4)))
        fp.seek(fields[8])
        for i in range(fields[3]):
            data_off, data_len, uncomp, bcnt, tlen, toff, _fl = CHAPTER_STRUCT.unpack(_read_exact(fp, CHAPTER_ENTRY_SIZE))
            title = ""
            if tlen > 0:
                cur = fp.tell()
                fp.seek(toff)
                title = _read_exact(fp, tlen).decode("utf-8", errors="replace")
                fp.seek(cur)
            book.chapters.append(ChapterInfo(i, title or f"第{i + 1}章", data_off, data_len, uncomp, bcnt))
    return book


def load_chapter(book: EbookFile, chapter_index: int) -> List[str]:
    """回傳該章文字段落（依序，圖片區塊略過）。"""
    if not 0 <= chapter_index < len(book.chapters):
        raise IndexError("chapter out of range")
    ch = book.chapters[chapter_index]
    out: List[str] = []
    with book.path.open("rb") as fp:
        cursor, end = ch.data_offset, ch.data_offset + ch.data_length
        for _ in range(ch.block_count):
            if cursor >= end:
                break
            fp.seek(cursor)
            type_, bflags, comp_size, raw_size, _ = BLOCK_STRUCT.unpack(_read_exact(fp, BLOCK_HEADER_SIZE))
            raw = _read_exact(fp, comp_size)
            cursor += BLOCK_HEADER_SIZE + comp_size
            if type_ != BLOCK_TEXT:
                continue
            if bflags & BF_ZLIB:
                raw = zlib.decompress(raw)
            if len(raw) < raw_size:
                raise ValueError(f"inflate size {len(raw)} != {raw_size}")
            out.extend(p.decode("utf-8", errors="replace") for p in raw[:raw_size].split(bytes([CTRL_PARA])) if p)
    return out


def chapter_text(book: EbookFile, chapter_index: int) -> str:
    return "\n".join(load_chapter(book, chapter_index))
