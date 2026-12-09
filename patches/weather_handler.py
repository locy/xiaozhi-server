# /xiaozhi/weather：給裝置待機畫面用的精簡天氣 JSON（中央氣象署 CWA）。
# 授權碼留在 server（plugins.get_weather.cwa_api_key），裝置不需持有；資料快取 10 分鐘。
#   GET /xiaozhi/weather[?county=臺北市]
#   200 {"v":1,"county":"臺北市","updated":"2026-12-06T20:40:00+08:00","now":{...},"days":[...]}
#   4xx/5xx {"success":false,"error":{"code":"...","message":"..."}}
import json
import time
from datetime import datetime

import httpx
from aiohttp import web

from config.logger import setup_logging
from plugins_func.functions.get_weather import CST, fetch_weather, normalize_county, summarize
from plugins_func.functions.ip_geolocate import get_server_location

TAG = __name__
CACHE_SECONDS = 600


def _json(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def _error(status: int, code: str, message: str) -> web.Response:
    return _json({"success": False, "error": {"code": code, "message": message}}, status)


class WeatherHandler:
    def __init__(self, config: dict):
        self.config = config
        self.logger = setup_logging()
        self._cache: dict[str, tuple[float, dict]] = {}  # county → (時間, 資料)

    async def handle_get(self, request: web.Request) -> web.Response:
        cfg = self.config.get("plugins", {}).get("get_weather", {})
        api_key = cfg.get("cwa_api_key")
        if not api_key:
            return _error(503, "WEATHER_NOT_CONFIGURED", "未設定 plugins.get_weather.cwa_api_key")
        location = request.query.get("county") or await get_server_location() \
            or cfg.get("default_location") or "臺北市"
        county = normalize_county(location)
        if not county:
            return _error(422, "UNKNOWN_COUNTY", f"只支援臺灣縣市：{location}")
        hit = self._cache.get(county)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return _json(hit[1])
        try:
            short, week = await fetch_weather(api_key, county)
            now = datetime.now(CST)
            data = {"v": 1, "updated": now.isoformat(timespec="seconds"), **summarize(county, short, week, now)}
        except httpx.HTTPStatusError as e:
            self.logger.bind(tag=TAG).error(f"CWA API HTTP {e.response.status_code}")
            return _error(502, "CWA_HTTP_ERROR", f"中央氣象署回應 {e.response.status_code}")
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
            self.logger.bind(tag=TAG).error(f"CWA 天氣查詢失敗：{type(e).__name__}: {e}")
            if hit:  # 抓不到時給舊資料，總比空白好
                return _json(hit[1])
            return _error(502, "CWA_UNAVAILABLE", "暫時查不到天氣")
        self._cache[county] = (time.time(), data)
        return _json(data)
