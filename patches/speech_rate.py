# 語速：每台裝置一個值，存在 checklist-backend 的 device_state（key=tts_rate，整數百分比）。
# 語音指令（speech_rate_plugin）與裝置「設定 → 對話 → 語速」讀寫同一個 key；
# EdgeTTS 開通道時套用，語音指令改完立即套用到當前連線。
import httpx
from config.logger import setup_logging
from core.utils.device_state import device_of, get_state, put_state

TAG = __name__
logger = setup_logging()

KEY = "tts_rate"
LEVELS = {"slow": -25, "normal": 0, "fast": 25}  # 裝置畫面三段，順序即慢→快
NAMES = {-25: "慢", 0: "正常", 25: "快"}


def apply(tts, rate: int) -> None:
    """只有 EdgeTTS 有 edge_rate；其他 TTS 不支援就略過。"""
    if hasattr(tts, "edge_rate"):
        tts.edge_rate = f"{rate:+}%"


def nearest(rate: int) -> int:
    return min(LEVELS.values(), key=lambda v: abs(v - rate))


async def load(conn) -> int:
    device = device_of(conn)
    if not device:
        return 0
    try:
        value = await get_state(device, KEY)
    except httpx.HTTPError as e:
        logger.bind(tag=TAG).warning(f"讀取語速失敗，用預設：{e}")
        return 0
    return nearest(int(value)) if isinstance(value, (int, float)) else 0


async def save(conn, rate: int) -> None:
    await put_state(device_of(conn), KEY, rate)
