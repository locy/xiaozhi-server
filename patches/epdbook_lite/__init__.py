"""epdbook 精簡版：只留讀取 .ebook 需要的部分（純 stdlib）。

來源：Metalio-E-INK4-Plus/tools/ebook/epdbook/{format,reader}.py（2026-12-08 版本）。
不複製原 __init__.py（會帶進 writer／Pillow）；不認識的格式版本一律拒讀。
"""

from .reader import SUPPORTED_VERSIONS, ChapterInfo, EbookFile, EbookMeta, chapter_text, load_chapter, open_ebook

__all__ = ["SUPPORTED_VERSIONS", "ChapterInfo", "EbookFile", "EbookMeta", "chapter_text", "load_chapter", "open_ebook"]
