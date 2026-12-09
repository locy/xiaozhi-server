# 疊加層：官方 image 基礎上加繁簡轉換（opencc）與兩個小 patch
FROM ghcr.nju.edu.cn/xinnan-tech/xiaozhi-esp32-server:server_latest

RUN pip install --no-cache-dir opencc-python-reimplemented

COPY patches/trad_convert.py /opt/xiaozhi-esp32-server/core/utils/trad_convert.py
COPY patches/base.py /opt/xiaozhi-esp32-server/core/providers/asr/base.py
COPY patches/sendAudioHandle.py /opt/xiaozhi-esp32-server/core/handle/sendAudioHandle.py
COPY patches/ip_geolocate.py /opt/xiaozhi-esp32-server/plugins_func/functions/ip_geolocate.py
COPY patches/get_weather.py /opt/xiaozhi-esp32-server/plugins_func/functions/get_weather.py
COPY patches/ask_claude_code.py /opt/xiaozhi-esp32-server/plugins_func/functions/ask_claude_code.py
COPY patches/checklist_plugin.py /opt/xiaozhi-esp32-server/plugins_func/functions/checklist_plugin.py
COPY patches/book_id.py /opt/xiaozhi-esp32-server/core/utils/book_id.py
COPY patches/epdbook_lite/ /opt/xiaozhi-esp32-server/core/utils/epdbook_lite/
COPY patches/library.py /opt/xiaozhi-esp32-server/core/utils/library.py
COPY patches/library_http.py /opt/xiaozhi-esp32-server/core/api/library_handler.py
COPY patches/reader_progress.py /opt/xiaozhi-esp32-server/core/utils/reader_progress.py
COPY patches/mcp_executor.py /opt/xiaozhi-esp32-server/core/providers/tools/device_mcp/mcp_executor.py
COPY patches/device_state.py /opt/xiaozhi-esp32-server/core/utils/device_state.py
COPY patches/get_news_from_newsnow.py /opt/xiaozhi-esp32-server/plugins_func/functions/get_news_from_newsnow.py
COPY patches/edge.py /opt/xiaozhi-esp32-server/core/providers/tts/edge.py
COPY patches/speech_rate.py /opt/xiaozhi-esp32-server/core/utils/speech_rate.py
COPY patches/speech_rate_plugin.py /opt/xiaozhi-esp32-server/plugins_func/functions/speech_rate_plugin.py
COPY patches/weather_handler.py /opt/xiaozhi-esp32-server/core/api/weather_handler.py
COPY patches/http_server.py /opt/xiaozhi-esp32-server/core/http_server.py
COPY patches/connection.py /opt/xiaozhi-esp32-server/core/connection.py
COPY patches/ota_handler.py /opt/xiaozhi-esp32-server/core/api/ota_handler.py

COPY patches/library_stream.py /opt/xiaozhi-esp32-server/core/utils/library_stream.py
COPY patches/library_source.py /opt/xiaozhi-esp32-server/core/utils/library_source.py
COPY patches/library_plugin.py /opt/xiaozhi-esp32-server/plugins_func/functions/library_plugin.py
