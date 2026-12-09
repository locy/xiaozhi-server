"""書庫唯讀 HTTP API＋/library/ 頁面（掛在 http_server.py 既有 aiohttp app）。

- 只接受內網／本機來源（RFC1918、loopback、link-local），其餘 403。
- /v1/library/* 需 X-API-Key。key 來源（先找到先用）：環境變數 LIBRARY_API_KEY
  → data/.config.yaml 的 library.api_key → data/library.key（第一次啟動自動產生，0600，原子寫入）。
- /library/ 頁面本身不含資料，頁內輸入 key（存 localStorage）後再打 API。
- 不提供整本 .ebook 下載；單章預覽有長度上限。
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import secrets
import tempfile
from typing import Any, Awaitable, Callable, Optional

from aiohttp import web

try:
    from core.utils.library import Library
except ImportError:  # 主機測試
    from library import Library  # type: ignore[no-redef]

try:  # container：沿用 xiaozhi 的 loguru 設定，docker logs 看得到
    from config.logger import setup_logging

    log = setup_logging().bind(tag=__name__)
except ImportError:
    log = logging.getLogger(__name__)
PREVIEW_DEFAULT, PREVIEW_MAX = 2000, 5000
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"success": False, "error": {"code": code, "message": message}}, status=status,
                             dumps=lambda o: json.dumps(o, ensure_ascii=False))


def ok(data: Any) -> web.Response:
    return web.json_response({"success": True, "data": data}, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def load_api_key(config: dict, data_dir: str) -> str:
    key = os.environ.get("LIBRARY_API_KEY") or str((config.get("library") or {}).get("api_key") or "")
    if key:
        return key
    path = os.path.join(data_dir, "library.key")
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
    except FileNotFoundError:
        key = ""
    if not key:
        key = secrets.token_urlsafe(24)
        os.makedirs(data_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=data_dir, suffix=".part")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        log.info("書庫 API key 已產生於 data/library.key")
    return key


def _is_internal(remote: Optional[str]) -> bool:
    try:
        ip = ipaddress.ip_address((remote or "").split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _int(request: web.Request, name: str, default: int, lo: int, hi: int) -> int:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise web.HTTPBadRequest(text=name)
    if not lo <= v <= hi:
        raise web.HTTPBadRequest(text=name)
    return v


class LibraryHandler:
    def __init__(self, library: Library, api_key: str) -> None:
        self.lib = library
        self.api_key = api_key

    def routes(self) -> list[web.RouteDef]:
        g = self._guard
        return [
            web.get("/library/", self._internal_only(self.page)),
            web.get("/v1/library/books", g(self.list_books)),
            web.get("/v1/library/books/{book_id}", g(self.get_book)),
            web.get("/v1/library/books/{book_id}/chapters/{idx}", g(self.get_chapter)),
            web.get("/v1/library/books/{book_id}/progress", g(self.get_progress)),
        ]

    def _internal_only(self, fn: Handler) -> Handler:
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if not _is_internal(request.remote):
                return error(403, "FORBIDDEN", "書庫只開放內網存取")
            return await fn(request)

        return wrapped

    def _guard(self, fn: Handler) -> Handler:
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if not _is_internal(request.remote):
                return error(403, "FORBIDDEN", "書庫只開放內網存取")
            key = request.headers.get("X-API-Key", "")
            if not key or not hmac.compare_digest(key.encode(), self.api_key.encode()):
                return error(401, "UNAUTHORIZED", "缺少或錯誤的 X-API-Key")
            try:
                await asyncio.to_thread(self.lib.refresh)
                return await fn(request)
            except web.HTTPBadRequest as e:
                return error(400, "BAD_REQUEST", f"參數錯誤：{e.text}")
            except Exception:
                log.exception(f"書庫 API 失敗：{request.path}")
                return error(500, "INTERNAL_ERROR", "書庫內部錯誤")

        return wrapped

    def _book_id(self, request: web.Request) -> Optional[str]:
        return self.lib.resolve_id(request.match_info["book_id"])

    async def list_books(self, request: web.Request) -> web.StreamResponse:
        q = request.query.get("q", "").strip()
        limit = _int(request, "limit", 50, 1, 200)
        offset = _int(request, "offset", 0, 0, 1_000_000)
        if q:
            items = [dict(b, score=round(s, 3)) for s, b in self.lib.search(q)]
        else:
            items = self.lib.books()
        page = items[offset : offset + limit]
        for b in page:
            b["progress"] = _brief_progress(self.lib.progress(b["id"]))
        return ok({"items": page, "total": len(items), "offset": offset, "limit": limit,
                   "rejected": self.lib.rejected})

    async def get_book(self, request: web.Request) -> web.StreamResponse:
        bid = self._book_id(request)
        book = self.lib.book(bid) if bid else None
        if not book:
            return error(404, "BOOK_NOT_FOUND", "書庫沒有這本書")
        offset = _int(request, "offset", 0, 0, 1_000_000)
        limit = _int(request, "limit", 200, 1, 1000)
        book["chapters"] = self.lib.chapters(book["id"], offset, limit)
        book["chapters_offset"], book["chapters_limit"] = offset, limit
        book["progress"] = self.lib.progress(book["id"])
        return ok(book)

    async def get_chapter(self, request: web.Request) -> web.StreamResponse:
        bid = self._book_id(request)
        try:
            idx = int(request.match_info["idx"])
        except ValueError:
            return error(400, "BAD_REQUEST", "章節序號必須是整數")
        max_chars = _int(request, "max", PREVIEW_DEFAULT, 1, PREVIEW_MAX)
        data = await asyncio.to_thread(self.lib.chapter_preview, bid, idx, max_chars) if bid else None
        if not data:
            return error(404, "CHAPTER_NOT_FOUND", "找不到這本書或這一章")
        return ok(data)

    async def get_progress(self, request: web.Request) -> web.StreamResponse:
        bid = self._book_id(request)
        if not bid:
            return error(404, "BOOK_NOT_FOUND", "書庫沒有這本書")
        return ok({"book_id": bid, "progress": self.lib.progress(bid)})

    async def page(self, request: web.Request) -> web.StreamResponse:
        return web.Response(text=PAGE, content_type="text/html", charset="utf-8")


def _brief_progress(p: Optional[dict]) -> Optional[dict]:
    if not p:
        return None
    return {k: p.get(k) for k in ("chapter_index", "chapter", "percent", "updated_at")}


PAGE = """<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>書庫</title>
<style>
body{font-family:system-ui,sans-serif;max-width:860px;margin:1.5rem auto;padding:0 1rem;line-height:1.6;color:#222}
input{font-size:1rem;padding:.35rem .5rem}button{font-size:1rem;padding:.35rem .8rem;cursor:pointer}
.book{border:1px solid #ddd;border-radius:6px;padding:.6rem .8rem;margin:.6rem 0;cursor:pointer}
.book:hover{background:#f6f6f6}.muted{color:#777;font-size:.9rem}
ol{padding-left:3.2rem}li.cur{font-weight:bold;background:#fff3c4}#err{color:#b00}
pre{white-space:pre-wrap;background:#fafafa;border:1px solid #eee;padding:.6rem}
</style></head><body>
<h1>書庫</h1>
<p><label>API Key <input id="key" type="password" size="28" autocomplete="off"></label>
<button id="save">儲存</button> <span class="muted">只存在這台瀏覽器</span></p>
<p><input id="q" placeholder="搜尋書名（可打部分、簡體）" size="30"> <button id="go">搜尋</button></p>
<p id="err"></p><div id="list"></div><div id="detail"></div>
<script>
const $=id=>document.getElementById(id);
$('key').value=localStorage.getItem('libraryKey')||'';
$('save').onclick=()=>{localStorage.setItem('libraryKey',$('key').value.trim());load()};
$('go').onclick=()=>load();$('q').onkeydown=e=>{if(e.key==='Enter')load()};
async function api(path){
  const r=await fetch(path,{headers:{'X-API-Key':localStorage.getItem('libraryKey')||''}});
  const j=await r.json();if(!j.success)throw new Error(j.error.message);return j.data}
function el(tag,text,cls){const e=document.createElement(tag);if(text!=null)e.textContent=text;if(cls)e.className=cls;return e}
function prog(p){return p?`念到 ${p.chapter||('第'+(p.chapter_index+1)+'項')}（${p.percent??'?'}%，${p.updated_at}）`:'還沒開始念'}
async function load(){
  $('err').textContent='';$('detail').textContent='';$('list').textContent='';
  try{const q=$('q').value.trim();
    const d=await api('/v1/library/books'+(q?'?q='+encodeURIComponent(q):''));
    if(!d.items.length)$('list').append(el('p','沒有符合的書','muted'));
    for(const b of d.items){const div=el('div',null,'book');
      div.append(el('strong',b.title),el('span','　'+b.author,'muted'),
        el('div',`${b.chapter_count} 章・${(b.chars/10000).toFixed(1)} 萬字・${prog(b.progress)}`,'muted'));
      div.onclick=()=>show(b.id);$('list').append(div)}
  }catch(e){$('err').textContent=e.message}}
async function show(id){
  try{const b=await api('/v1/library/books/'+id+'?limit=1000');const box=$('detail');box.textContent='';
    box.append(el('h2',b.title),el('p',prog(b.progress),'muted'));
    const ol=el('ol');ol.start=b.chapters_offset+1;
    for(const c of b.chapters){const li=el('li',c.title);
      if(b.progress&&b.progress.chapter_index===c.idx)li.className='cur';
      li.style.cursor='pointer';li.onclick=async()=>{const ch=await api(`/v1/library/books/${id}/chapters/${c.idx}`);
        const pre=el('pre',ch.text+(ch.truncated?'\\n……（預覽到此）':''));li.after(pre)};
      ol.append(li)}
    if(b.chapter_count>b.chapters.length)box.append(el('p',`只列前 ${b.chapters.length} 章，共 ${b.chapter_count} 章`,'muted'));
    box.append(ol);box.scrollIntoView()}catch(e){$('err').textContent=e.message}}
if($('key').value)load();
</script></body></html>
"""
