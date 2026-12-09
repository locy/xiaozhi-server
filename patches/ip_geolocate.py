# 反查本機對外公開 IP 所在的臺灣縣市（LAN 部署：裝置與伺服器同地，連線 IP 是私有網段查不到）
# 不帶 IP 參數，ipwho.is 會用請求來源（＝伺服器對外 IP）判斷；作法同韌體 ntp_server.cc。
import re
import time

import httpx

from config.logger import setup_logging

TAG = __name__
logger = setup_logging()

URL = "http://ipwho.is/?fields=success,country_code,region,city"
OK_TTL = 86400  # 成功結果快取 1 天
FAIL_TTL = 600  # 失敗也快取 10 分鐘，避免每次問天氣都重打免費服務被限流

# ipwho.is 回英文（含威妥瑪拼法，如 Chang-hua）；去掉非字母後比對，
# 只給兩字前綴，市／縣交給 normalize_county 判斷（新竹、嘉義預設取市）
EN_PREFIX = {
    "taipei": "臺北", "newtaipei": "新北", "taoyuan": "桃園", "taichung": "臺中",
    "tainan": "臺南", "kaohsiung": "高雄", "keelung": "基隆", "chilung": "基隆",
    "hsinchu": "新竹", "miaoli": "苗栗", "changhua": "彰化", "nantou": "南投",
    "yunlin": "雲林", "chiayi": "嘉義", "chiai": "嘉義", "pingtung": "屏東",
    "yilan": "宜蘭", "ilan": "宜蘭", "hualien": "花蓮", "taitung": "臺東",
    "penghu": "澎湖", "kinmen": "金門", "chinmen": "金門", "lienchiang": "連江",
    "matsu": "連江",
}

_cache: tuple[float, str | None] | None = None  # (到期 monotonic 秒, 縣市)


def to_county(name: str) -> str | None:
    """'Hsinchu County' → 新竹縣、'Chang-hua' → 彰化縣；對不到回 None。"""
    from plugins_func.functions.get_weather import normalize_county  # 延遲 import 避免循環

    raw = name.lower()
    key = re.sub(r"[^a-z]", "", raw.replace("county", "").replace("city", ""))
    prefix = EN_PREFIX.get(key)
    if not prefix:
        return None
    return normalize_county(prefix + ("縣" if "county" in raw else ""))


async def get_server_location() -> str | None:
    """伺服器所在臺灣縣市；查詢失敗或不在臺灣（例如 VPN 國外出口）回 None，不拋例外。"""
    global _cache
    if _cache and _cache[0] > time.monotonic():
        return _cache[1]

    county = None
    try:
        # 不強制 IPv4/IPv6：實測 IPv4 反查可能誤判縣市，用 httpx 預設行為即可
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            res = await client.get(URL)
        res.raise_for_status()
        data = res.json()
        if not data.get("success") or data.get("country_code") != "TW":
            logger.bind(tag=TAG).warning(f"IP 反查非臺灣或失敗：{data}")
        else:
            county = to_county(data.get("region", "")) or to_county(data.get("city", ""))
            if not county:
                logger.bind(tag=TAG).warning(f"IP 反查地名對不到縣市：{data}")
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        logger.bind(tag=TAG).warning(f"IP 反查失敗：{type(e).__name__}: {e}")

    _cache = (time.monotonic() + (OK_TTL if county else FAIL_TTL), county)
    if county:
        logger.bind(tag=TAG).info(f"IP 反查伺服器所在縣市：{county}")
    return county
