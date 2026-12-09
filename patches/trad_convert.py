"""簡體轉繁體(台灣用語)小工具。ASR 辨識文字、LLM 回覆文字都經過這裡轉換，
確保系統全線（辨識結果、對話顯示、TTS 唸出的內容）都是繁體中文，不受上游模型/ASR
預設輸出簡體字影響。轉換失敗（例如套件未裝好）時直接回傳原文，不讓對話中斷。
"""
from opencc import OpenCC

_cc = OpenCC("s2twp")


def to_traditional(text):
    if not text or not isinstance(text, str):
        return text
    try:
        return _cc.convert(text)
    except Exception:
        return text
