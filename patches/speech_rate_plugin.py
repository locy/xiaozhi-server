# 語音調語速：「講慢一點」「語速快一點」「恢復正常語速」。三段（慢／正常／快），跟裝置設定頁同一個值。
import httpx
from config.logger import setup_logging
from core.utils import speech_rate
from core.utils.device_state import device_of
from plugins_func.register import Action, ActionResponse, ToolType, register_function

TAG = __name__
logger = setup_logging()

SET_SPEECH_RATE_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "set_speech_rate",
        "description": (
            "調整小墨說話（含朗讀電子書）的語速，共三段：慢、正常、快，會記住。"
            "使用者說「講慢一點」用 slower，「講快一點」用 faster，「恢復正常語速」用 normal，"
            "直接指定「用最慢的」「調成快」就用 slow / fast。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "level": {
                    "type": "string",
                    "enum": ["slow", "normal", "fast", "slower", "faster"],
                    "description": "slow/normal/fast 直接指定；slower/faster 相對目前調一段",
                }
            },
            "required": ["level"],
        },
    },
}

ORDER = list(speech_rate.LEVELS.values())  # 慢→快


def target_rate(current: int, level: str) -> int:
    if level in speech_rate.LEVELS:
        return speech_rate.LEVELS[level]
    i = ORDER.index(speech_rate.nearest(current)) + (1 if level == "faster" else -1)
    return ORDER[max(0, min(i, len(ORDER) - 1))]


@register_function("set_speech_rate", SET_SPEECH_RATE_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def set_speech_rate(conn, level: str):
    if level not in (*speech_rate.LEVELS, "slower", "faster"):
        return ActionResponse(Action.REQLLM, f"不支援的語速：{level}", None)
    if not device_of(conn):
        return ActionResponse(Action.REQLLM, "找不到這台裝置的識別碼，沒辦法調語速", None)
    current = await speech_rate.load(conn)
    rate = target_rate(current, level)
    name = speech_rate.NAMES[rate]
    if rate == current:
        edge = "最慢" if level == "slower" else "最快" if level == "faster" else name
        return ActionResponse(Action.REQLLM, f"語速已經是{edge}了（只有慢、正常、快三段）", None)
    try:
        await speech_rate.save(conn, rate)
    except httpx.HTTPError as e:
        logger.bind(tag=TAG).error(f"儲存語速失敗：{e}")
        return ActionResponse(Action.REQLLM, "語速存檔失敗，請稍後再試", None)
    speech_rate.apply(conn.tts, rate)
    return ActionResponse(Action.REQLLM, f"語速已調成「{name}」，接下來就用這個速度說話，裝置設定頁也會同步", None)
