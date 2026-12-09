# xiaozhi-server（自架自訂層）

[English](README.md) | [繁體中文](README.zh-TW.md) | [简体中文](README.zh-CN.md)

## 這是什麼

疊在 MIT 授權的 [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) 上的自訂層。`Dockerfile` 以上游映像為底，把 `patches/` 覆蓋上去。主要給繁體中文（台灣）使用者，並加上電子書朗讀。這是個人專案，與上游無隸屬關係。

## 功能

- 繁體中文輸出（OpenCC）：語音辨識結果、字幕、朗讀文字
- 電子書朗讀：整章連續念、句子級進度存在伺服器、對話後自動接續
- 伺服器書庫：`.ebook` 建 SQLite 索引、書名模糊搜尋、語音點播、唯讀網頁與 API
- 語音調語速（慢／正常／快），依裝置記住
- 依裝置設定人設與聲音（`device_overrides`）
- 中央氣象署 CWA 天氣、新聞、IP 定位
- 選用：語音待辦（`checklist_plugin`）與把任務交給 Claude Code（`ask_claude_code`）。兩者都需要主機上的搭配服務，本 repository **未包含**

## 架構

```
ESP32 裝置（MeowKit、其他 xiaozhi 板子）
  ├─ OTA        http://your-server:8003/xiaozhi/ota/
  └─ WebSocket  ws://your-server:8000/xiaozhi/v1/
          │
          ▼
xiaozhi-server（Docker，host 網路）
  ├─ VAD → ASR → LLM → TTS
  ├─ patches/   （本 repository）
  └─ data/      .config.yaml, books/*.ebook, library.db
          ▲
          │  http://your-server:8003/library/  (LAN + X-API-Key)
瀏覽器
```

## 安裝

需求：Linux＋Docker Compose、OpenAI 相容的 LLM 端點、Edge TTS 需要可上網。

```bash
git clone https://github.com/locy/xiaozhi-server.git
cd xiaozhi-server
mkdir -p data/books logs models/SenseVoiceSmall
# 下載 SenseVoiceSmall 的 model.pt 放到 models/SenseVoiceSmall/（見上游文件）
# 依下方範例建立 data/.config.yaml
docker compose up -d --build
docker compose logs -f
```

`data/.config.yaml` 會覆蓋 `config.yaml` 的預設值。以下全是假值：

```yaml
server:
  websocket: ws://192.168.1.10:8000/xiaozhi/v1/
  vision_explain: http://192.168.1.10:8003/mcp/vision/explain
log:
  log_dir: logs
tool_call_timeout: 200
selected_module:
  ASR: FunASR
  LLM: MyLLM
  TTS: EdgeTTS
  Intent: function_call
LLM:
  MyLLM:
    type: openai
    base_url: http://192.168.1.10:8080/v1
    model_name: your-model
    api_key: example-token
TTS:
  EdgeTTS:
    type: edge
    voice: zh-TW-HsiaoChenNeural
    output_dir: tmp/
Intent:
  function_call:
    functions:
      - library_plugin
      - set_speech_rate
      - get_weather
plugins:
  get_weather:
    default_location: your-city
    cwa_api_key: example-token
library:
  api_key: example-token   # 選填；省略時自動產生到 data/library.key
```

> **安全注意：** 裝置認證預設關閉，容器使用 host 網路。只能在信任的內網執行，不要把 8000／8003 開到網際網路。`ask_claude_code` 可以在主機執行指令，不清楚風險就不要啟用。

基底映像標籤是 `server_latest`。部分 patch 是整檔覆蓋上游檔案，上游映像更新後可能失效。

## 把裝置指到自架伺服器

- **MeowKit-S3**：建置時設定 `CONFIG_OTA_URL`，見[板子說明](https://github.com/locy/xiaozhi-esp32/tree/yunliao-zh-tw/main/boards/meowkit-s3)
- **其他 xiaozhi 裝置**：在 Wi-Fi 配網頁面的進階設定，把 OTA 位址改成 `http://your-server:8003/xiaozhi/ota/`

## 電子書朗讀與書庫

用 [Metalio-E-INK4-Plus/tools/ebook](https://github.com/CloudZao/Metalio-E-INK4-Plus/tree/main/tools/ebook) 的轉換器產生 `.ebook`，複製到 `data/books/`，下次查詢時自動入庫：

```bash
cp my-book.ebook data/books/.my-book.part && mv data/books/.my-book.part data/books/my-book.ebook
```

請只放入你有權使用的書。本專案不含任何書籍。

語音指令例句：

| 你說 | 作用 |
|---|---|
| 「我有哪些書」 | 列出書庫 |
| 「有沒有星海的書」 | 用部分書名搜尋 |
| 「念星海遠航第三章」 | 念第三章 |
| 「繼續念」 | 從中斷處接續 |
| 「念到哪裡了」 | 查進度 |
| 「暫停」 | 停止朗讀，不自動接續 |
| 「講慢一點」 | 調慢語速 |

網頁：`http://your-server:8003/library/`。API：`GET /v1/library/books`，帶 `X-API-Key` header。僅限內網位址。

## 授權與致謝

MIT，見 [LICENSE](LICENSE)。

- [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server)，MIT，Copyright (c) 2025 xinnan-tech：基底映像與 `patches/` 中修改的檔案
- `patches/epdbook_lite/` 精簡自 [CloudZao/Metalio-E-INK4-Plus](https://github.com/CloudZao/Metalio-E-INK4-Plus)，MIT
- [78/xiaozhi-esp32](https://github.com/78/xiaozhi-esp32)：裝置韌體
