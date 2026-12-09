"""書庫文字來源：分段送入既有 chapter_loop，書庫錨點與裝置錨點明確區分。"""
import re

try:
    from core.utils import reader_progress as rp
    from core.utils.library import chapter_number, normalize_key
except ImportError:
    import reader_progress as rp
    from library import chapter_number, normalize_key

TOOL = "library.read_page"
PAGE_CHARS = 700  # UTF-8 最多約 2.8 KB，不一次把整章排進 TTS


def select_chapter(chapters, query, to_trad):
    value = str(query).strip()
    number = int(value) if value.isdecimal() else chapter_number(value)
    if number is None:
        number = chapter_number(f"第{value}章")
    if number is not None:
        matches = [c for c in chapters if c["number"] == number]
        if not matches and 1 <= number <= len(chapters):
            matches = [chapters[number - 1]]
    else:
        key = normalize_key(value, to_trad)
        matches = [c for c in chapters if key and key in normalize_key(c["title"], to_trad)]
    if len(matches) != 1:
        raise ValueError("找不到唯一的章節，請指定章號或完整章名。")
    return matches[0]["idx"]


def sentence_offset(text, sentence, to_trad):
    """以非空白字串找原文句首，跨來源排版不同仍可比對；不唯一就退章首。"""
    def key(s):
        return "".join(to_trad(s).split())
    needle = key(sentence)
    if not needle:
        return None
    matches = [i for i, s in rp.split_sentences(text) if key(s).startswith(needle)]
    return matches[0] if len(matches) == 1 else None


class LibrarySource:
    def __init__(self, library, book):
        self.library, self.book = library, book
        self.chapters = library.chapters(book["id"], limit=book["chapter_count"])
        self.index = 0
        self.offset = 0
        self.text = ""
        self.history = []
        self._load(0)

    def _load(self, index):
        if not 0 <= index < len(self.chapters):
            raise ValueError("書庫沒有這一章。")
        self.index, self.offset = index, 0
        preview = self.library.chapter_preview(self.book["id"], index, 10**9)
        if preview is None:
            raise ValueError("書籍已從書庫移除。")
        text = preview["text"]
        title = self.chapters[index]["title"]
        self.text = text if rp.starts_with_title(text, title) else title + "\n" + text

    def start(self, chapter=None, resume=True):
        self.history.clear()
        if chapter is not None:
            self._load(select_chapter(self.chapters, chapter, self.library.to_trad))
        elif resume:
            rec = self.library.progress(self.book["id"])
            if rec:
                self.restore(rec)
        else:
            self._load(0)
        return self.page()

    def goto(self, index):
        """跳到第 index 章章首（串流的上一章／下一章）。"""
        self.history.clear()
        self._load(index)
        return self.page()

    def restore(self, rec):
        index = rec.get("chapter_index", 0)
        # 改版 alias 先依章名，再依章號，最後回書首；不能直接沿用舊章序／錨點。
        if rec.get("from_alias"):
            matches = [c for c in self.chapters if c["title"] == rec.get("chapter")]
            number = chapter_number(rec.get("chapter", ""))
            if not matches and number is not None:
                matches = [c for c in self.chapters if c["number"] == number]
            index = matches[0]["idx"] if len(matches) == 1 else 0
        self._load(index if isinstance(index, int) and 0 <= index < len(self.chapters) else 0)
        anchor = re.fullmatch(r"l1/(\d+)/(\d+)", rec.get("anchor", ""))
        if anchor and not rec.get("from_alias") and int(anchor[1]) == self.index:
            offset = int(anchor[2])
            if offset <= len(self.text):
                self.offset = offset + rp.skip_nonspace(self.text[offset:], max(0, int(rec.get("skip") or 0)))
                return
        # 韌體首塊會補章名／改排版，不能把原始段落序號當成 source_block。
        # 換來源或改版時以本章唯一句首定位，找不到則保守退回章首。
        self.offset = sentence_offset(self.text, rec.get("sentence", ""), self.library.to_trad) or 0

    def page(self, empty=False, book_end=False):
        tail = self.text[self.offset:]
        end = min(len(tail), PAGE_CHARS)
        if end < len(tail):
            boundaries = [i for i, _ in rp.split_sentences(tail[:end]) if i > 0]
            if boundaries:
                end = boundaries[-1]
        return {"text": "" if empty else tail[:end], "anchor": f"l1/{self.index}/{self.offset}",
                "book_title": self.book["title"], "toc_n": len(self.chapters),
                "chapter": self.chapters[self.index]["title"], "chapter_index": self.index,
                "chapter_end": empty, "book_end": book_end, "toc": None}

    def read(self, direction="stay", **_):
        if direction == "prev" and self.history:
            index, offset = self.history.pop()
            self._load(index)
            self.offset = offset
        elif direction == "next":
            self.history.append((self.index, self.offset))
            self.offset += len(self.page()["text"])
            if self.offset >= len(self.text):
                if self.index + 1 == len(self.chapters):
                    return self.page(empty=True, book_end=True)
                self._load(self.index + 1)
                return self.page(empty=True)
        return self.page()
