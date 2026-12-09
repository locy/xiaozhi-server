# xiaozhi-server (self-hosted customization layer)

[English](README.md) | [繁體中文](README.zh-TW.md) | [简体中文](README.zh-CN.md)

## What is this

A thin customization layer on top of the MIT-licensed [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server). The `Dockerfile` takes the upstream image and copies `patches/` over it. It targets Traditional Chinese (Taiwan) users and adds e-book read-aloud. It is a personal project, not affiliated with upstream.

## Features

- Traditional Chinese output (OpenCC) for recognized speech, subtitles and read-aloud text
- E-book read-aloud: whole chapters, sentence-level progress stored on the server, resume after a conversation
- Server book library: `.ebook` files indexed into SQLite, fuzzy title search, voice playback, read-only web page and API
- Speech rate by voice (slow / normal / fast), remembered per device
- Per-device persona and voice (`device_overrides`)
- Weather from Taiwan CWA open data, news, IP-based location
- Optional: voice to-do list (`checklist_plugin`) and handing tasks to Claude Code (`ask_claude_code`). Both need companion services on the host that are **not included** in this repository

## Architecture

```
ESP32 device (MeowKit, other xiaozhi boards)
  ├─ OTA        http://your-server:8003/xiaozhi/ota/
  └─ WebSocket  ws://your-server:8000/xiaozhi/v1/
          │
          ▼
xiaozhi-server (Docker, host network)
  ├─ VAD → ASR → LLM → TTS
  ├─ patches/   (this repository)
  └─ data/      .config.yaml, books/*.ebook, library.db
          ▲
          │  http://your-server:8003/library/  (LAN + X-API-Key)
Browser
```

## Installation

Requirements: Linux with Docker Compose, an OpenAI-compatible LLM endpoint, and internet access for Edge TTS.

```bash
git clone https://github.com/locy/xiaozhi-server.git
cd xiaozhi-server
mkdir -p data/books logs models/SenseVoiceSmall
# Download model.pt of SenseVoiceSmall into models/SenseVoiceSmall/ (see the upstream docs)
# Create data/.config.yaml as shown below
docker compose up -d --build
docker compose logs -f
```

`data/.config.yaml` overrides the defaults in `config.yaml`. All values below are placeholders:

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
  api_key: example-token   # optional; generated into data/library.key if omitted
```

> **Security:** device authentication is disabled by default and the container uses the host network. Run it on a trusted LAN only; do not expose ports 8000/8003 to the internet. `ask_claude_code` can execute commands on the host: leave it disabled unless you understand the risk.

The base image tag is `server_latest`. Several patches replace whole upstream files, so a newer upstream image may break them.

## Pointing a device to your server

- **MeowKit-S3**: set `CONFIG_OTA_URL` at build time, see the [board README](https://github.com/locy/xiaozhi-esp32/tree/yunliao-zh-tw/main/boards/meowkit-s3)
- **Other xiaozhi devices**: in the Wi-Fi configuration portal, open the advanced settings and set the OTA address to `http://your-server:8003/xiaozhi/ota/`

## E-book read-aloud and library

Create `.ebook` files with the converter in [Metalio-E-INK4-Plus/tools/ebook](https://github.com/CloudZao/Metalio-E-INK4-Plus/tree/main/tools/ebook), then copy them into `data/books/`. They are picked up on the next query:

```bash
cp my-book.ebook data/books/.my-book.part && mv data/books/.my-book.part data/books/my-book.ebook
```

Only add books you have the right to use. No books are included.

Voice commands are in Chinese:

| Say | Meaning |
|---|---|
| 「我有哪些書」 | List my books |
| 「有沒有星海的書」 | Search by partial title |
| 「念星海遠航第三章」 | Read chapter 3 |
| 「繼續念」 | Resume where it stopped |
| 「念到哪裡了」 | Reading progress |
| 「暫停」 | Stop reading, no auto-resume |
| 「講慢一點」 | Slow down |

Web page: `http://your-server:8003/library/`. API: `GET /v1/library/books` with header `X-API-Key`. Private network addresses only.

## License and credits

MIT, see [LICENSE](LICENSE).

- [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server), MIT, Copyright (c) 2025 xinnan-tech: base image and the files modified in `patches/`
- `patches/epdbook_lite/` is trimmed from [CloudZao/Metalio-E-INK4-Plus](https://github.com/CloudZao/Metalio-E-INK4-Plus), MIT
- [78/xiaozhi-esp32](https://github.com/78/xiaozhi-esp32): device firmware
