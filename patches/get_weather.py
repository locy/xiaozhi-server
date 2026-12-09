# 中央氣象署 CWA OpenData 版 get_weather：以「同檔名」覆蓋 plugins_func/functions/get_weather.py，
# 因為 core/utils/prompt_manager.py 直接 import 這個模組。
# 僅支援臺灣 22 縣市；鄉鎮層級未支援。
# summarize()／fetch_weather() 也給 core/api/weather_handler.py（裝置待機畫面用的 /xiaozhi/weather）共用。
import asyncio
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import httpx
from opencc import OpenCC

from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from plugins_func.functions.ip_geolocate import get_server_location

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

API = "https://opendata.cwa.gov.tw/api/v1/rest/datastore"
CST = timezone(timedelta(hours=8))
S2T = OpenCC("s2t")  # 簡體地名轉繁體

# 順序有意義：只講「新竹」「嘉義」時取先出現的「市」
COUNTIES = (
    "臺北市 新北市 桃園市 臺中市 臺南市 高雄市 基隆市 新竹市 新竹縣 苗栗縣 彰化縣 南投縣 "
    "雲林縣 嘉義市 嘉義縣 屏東縣 宜蘭縣 花蓮縣 臺東縣 澎湖縣 金門縣 連江縣"
).split()

GET_WEATHER_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": (
            "查詢臺灣縣市的天氣（中央氣象署資料，只支援臺灣）。"
            "location 填縣市名稱，例如臺北市；使用者講鄉鎮或地標時，換成所屬縣市。"
            "本地天氣已在上下文提供時，使用者沒指定其他地點就不要呼叫。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "location": {"type": "string", "description": "臺灣縣市名稱，可省略"},
                "lang": {"type": "string", "description": "使用者語言代碼，例如 zh_TW"},
            },
            "required": [],
        },
    },
}


def normalize_county(text: str) -> str | None:
    """「台北」「臺北」「台北市信義區」→「臺北市」；對不到回 None。"""
    s = S2T.convert("".join(text.split())).replace("台", "臺")
    s = s.removeprefix("中華民國").removeprefix("臺灣省").removeprefix("臺灣")
    s = {"馬祖": "連江縣"}.get(s, s)
    for county in COUNTIES:  # 完整名稱優先，「新竹縣竹北市」才不會被當成新竹市
        if s.startswith(county):
            return county
    return next((c for c in COUNTIES if s.startswith(c[:2])), None)


async def fetch(client: httpx.AsyncClient, dataset: str, county: str, elements: str) -> dict:
    """回傳 {ElementName: [Time, ...]}。查無資料時 CWA 仍回 200 + 空陣列。"""
    res = await client.get(
        f"{API}/{dataset}", params={"LocationName": county, "ElementName": elements}
    )
    res.raise_for_status()
    location = res.json()["records"]["Locations"][0]["Location"][0]
    return {e["ElementName"]: e["Time"] for e in location["WeatherElement"]}


def value(slot: dict, key: str) -> str:
    v = slot["ElementValue"][0].get(key, "")
    return "" if v in ("-", "-99", " ") else v


def current(slots: list, now: datetime) -> dict:
    """第一個尚未結束的時段（逐時資料用 DataTime）。"""
    for s in slots:
        end = datetime.fromisoformat(s.get("EndTime") or s["DataTime"])
        if end > now:
            return s
    return slots[-1]


def summarize(county: str, short: dict, week: dict, now: datetime) -> dict:
    """CWA 兩份預報 → {county, now:{wx,temp,feel,hum,pop}, days:[{date,wx,min,max,pop}]}（數值為字串或 None）。"""
    cur = {
        "wx": value(current(short["天氣現象"], now), "Weather"),
        "temp": value(current(short["溫度"], now), "Temperature"),
        "feel": value(current(short["體感溫度"], now), "ApparentTemperature"),
        "hum": value(current(short["相對濕度"], now), "RelativeHumidity"),
        "pop": value(current(short["3小時降雨機率"], now), "ProbabilityOfPrecipitation"),
    }
    days: dict[str, dict] = {}
    for name, key in (
        ("天氣現象", "Weather"),
        ("最高溫度", "MaxTemperature"),
        ("最低溫度", "MinTemperature"),
        ("12小時降雨機率", "ProbabilityOfPrecipitation"),
    ):
        for slot in week[name]:
            v = value(slot, key)
            if v:
                day = days.setdefault(slot["StartTime"][:10], {})
                day.setdefault(key, []).append(v)
    out = []
    for date, d in sorted(days.items())[:7]:
        out.append({
            "date": date,
            "wx": "/".join(dict.fromkeys(d.get("Weather", ["未知"]))),
            "min": str(min(map(int, d["MinTemperature"]))) if d.get("MinTemperature") else None,
            "max": str(max(map(int, d["MaxTemperature"]))) if d.get("MaxTemperature") else None,
            "pop": str(max(map(int, d["ProbabilityOfPrecipitation"])))
            if d.get("ProbabilityOfPrecipitation") else None,
        })
    return {"county": county, "now": cur, "days": out}


def build_report(county: str, short: dict, week: dict, now: datetime) -> str:
    w = summarize(county, short, week, now)
    c = w["now"]
    lines = [
        f"查詢地點：{county}（中央氣象署預報）",
        f"目前時段：{c['wx']}，氣溫 {c['temp']}℃，體感 {c['feel']}℃，濕度 {c['hum']}%"
        + (f"，降雨機率 {c['pop']}%" if c["pop"] else ""),
        "未來一週：",
    ]
    for d in w["days"]:
        line = f"{d['date']}: {d['wx']}"
        if d["min"] and d["max"]:
            line += f"，{d['min']}~{d['max']}℃"
        if d["pop"]:
            line += f"，降雨機率 {d['pop']}%"
        lines.append(line)
    return "\n".join(lines)


async def fetch_weather(api_key: str, county: str) -> tuple[dict, dict]:
    """抓 CWA 鄉鎮逐 3 小時（089）與一週（091）預報；錯誤原樣丟出（httpx.HTTPError 等）。"""
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(8.0, connect=4.0),
        # 實測偶發連線逾時，重試一次（只重試連線階段）
        transport=httpx.AsyncHTTPTransport(retries=1),
        headers={"Authorization": api_key},  # 放 header，避免 key 出現在 URL log
    ) as client:
        short, week = await asyncio.gather(
            fetch(client, "F-D0047-089", county, "天氣現象,溫度,體感溫度,相對濕度,3小時降雨機率"),
            fetch(client, "F-D0047-091", county, "天氣現象,最高溫度,最低溫度,12小時降雨機率"),
        )
    return short, week


def reply(text: str) -> ActionResponse:
    return ActionResponse(Action.REQLLM, text, None)


@register_function("get_weather", GET_WEATHER_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def get_weather(conn: "ConnectionHandler", location: str = None, lang: str = "zh_TW"):
    from core.utils.cache.manager import cache_manager, CacheType

    config = conn.config.get("plugins", {}).get("get_weather", {})
    # 不沿用 api_key 欄位：config.yaml 預設值是 QWeather 的 key，合併後會混進來
    api_key = config.get("cwa_api_key")
    if not api_key:
        logger.bind(tag=TAG).error("未設定 plugins.get_weather.cwa_api_key")
        return reply("天氣服務尚未設定授權碼，目前無法查詢天氣")

    # 沒指定地點：用伺服器對外 IP 反查的縣市，失敗才退回 default_location；
    # prompt_manager 可能傳「未知位置」
    if not location or location == "未知位置":
        detected = await get_server_location()
        location = detected or config.get("default_location") or "臺北市"
    county = normalize_county(location)
    if not county:
        return reply(
            f"查不到「{location}」。目前只支援臺灣的縣市，請使用者說出縣市名稱，例如臺北市"
        )

    cache_key = f"cwa_weather_{county}"
    cached = cache_manager.get(CacheType.WEATHER, cache_key)
    if cached:
        return reply(cached)

    try:
        short, week = await fetch_weather(api_key, county)
        report = build_report(county, short, week, datetime.now(CST))
    except httpx.HTTPStatusError as e:
        logger.bind(tag=TAG).error(f"CWA API HTTP {e.response.status_code}")
        return reply("天氣服務回應錯誤（授權碼可能無效或超過用量），請稍後再試")
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        logger.bind(tag=TAG).error(f"CWA 天氣查詢失敗：{type(e).__name__}: {e}")
        return reply(f"暫時查不到{county}的天氣，請稍後再試")

    cache_manager.set(CacheType.WEATHER, cache_key, report)
    return reply(report)
