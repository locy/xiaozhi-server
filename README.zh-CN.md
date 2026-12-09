# xiaozhi-server（自托管定制层）

[English](README.md) | [繁體中文](README.zh-TW.md) | [简体中文](README.zh-CN.md)

## 这是什么

叠加在 MIT 授权的 [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) 之上的定制层。`Dockerfile` 以上游镜像为底，把 `patches/` 覆盖上去。主要面向繁体中文（台湾）用户，并加入电子书朗读。这是个人项目，与上游无隶属关系。

## 功能

- 繁体中文输出（OpenCC）：语音识别结果、字幕、朗读文字
- 电子书朗读：整章连续朗读、句子级进度保存在服务器、对话后自动接续
- 服务器书库：`.ebook` 建 SQLite 索引、书名模糊搜索、语音点播、只读网页与 API
- 语音调语速（慢／正常／快），按设备记住
- 按设备设置人设与声音（`device_overrides`）
- 台湾中央气象署 CWA 天气、新闻、IP 定位
- 可选：语音待办（`checklist_plugin`）与把任务交给 Claude Code（`ask_claude_code`）。两者都需要主机上的配套服务，本仓库**未包含**

## 架构

```
ESP32 设备（MeowKit、其他 xiaozhi 开发板）
  ├─ OTA        http://your-server:8003/xiaozhi/ota/
  └─ WebSocket  ws://your-server:8000/xiaozhi/v1/
          │
          ▼
xiaozhi-server（Docker，host 网络）
  ├─ VAD → ASR → LLM → TTS
  ├─ patches/   （本仓库）
  └─ data/      .config.yaml, books/*.ebook, library.db
          ▲
          │  http://your-server:8003/library/  (LAN + X-API-Key)
浏览器
```

## 安装

需求：Linux＋Docker Compose、OpenAI 兼容的 LLM 端点、Edge TTS 需要联网。

```bash
git clone https://github.com/locy/xiaozhi-server.git
cd xiaozhi-server
mkdir -p data/books logs models/SenseVoiceSmall
# 下载 SenseVoiceSmall 的 model.pt 放到 models/SenseVoiceSmall/（见上游文档）
# 按下方示例创建 data/.config.yaml
docker compose up -d --build
docker compose logs -f
```

`data/.config.yaml` 会覆盖 `config.yaml` 的默认值。以下全是假值：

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
  api_key: example-token   # 可选；省略时自动生成到 data/library.key
```

> **安全注意：** 设备认证默认关闭，容器使用 host 网络。只能在可信的内网运行，不要把 8000／8003 开放到互联网。`ask_claude_code` 可以在主机执行命令，不清楚风险就不要启用。

基础镜像标签是 `server_latest`。部分 patch 是整个文件覆盖上游文件，上游镜像更新后可能失效。

## 把设备指向自托管服务器

- **MeowKit-S3**：编译时设置 `CONFIG_OTA_URL`，见[开发板说明](https://github.com/locy/xiaozhi-esp32/tree/yunliao-zh-tw/main/boards/meowkit-s3)
- **其他 xiaozhi 设备**：在 Wi-Fi 配网页面的高级设置里，把 OTA 地址改成 `http://your-server:8003/xiaozhi/ota/`

## 电子书朗读与书库

用 [Metalio-E-INK4-Plus/tools/ebook](https://github.com/CloudZao/Metalio-E-INK4-Plus/tree/main/tools/ebook) 的转换器生成 `.ebook`，复制到 `data/books/`，下次查询时自动入库：

```bash
cp my-book.ebook data/books/.my-book.part && mv data/books/.my-book.part data/books/my-book.ebook
```

请只放入你有权使用的书。本项目不含任何书籍。

语音指令例句（朗读文字会转为繁体）：

| 你说 | 作用 |
|---|---|
| 「我有哪些书」 | 列出书库 |
| 「有没有星海的书」 | 用部分书名搜索 |
| 「念星海远航第三章」 | 念第三章 |
| 「继续念」 | 从中断处接续 |
| 「念到哪里了」 | 查进度 |
| 「暂停」 | 停止朗读，不自动接续 |
| 「讲慢一点」 | 调慢语速 |

网页：`http://your-server:8003/library/`。API：`GET /v1/library/books`，带 `X-API-Key` header。仅限内网地址。

## 授权与致谢

MIT，见 [LICENSE](LICENSE)。

- [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server)，MIT，Copyright (c) 2025 xinnan-tech：基础镜像与 `patches/` 中修改的文件
- `patches/epdbook_lite/` 精简自 [CloudZao/Metalio-E-INK4-Plus](https://github.com/CloudZao/Metalio-E-INK4-Plus)，MIT
- [78/xiaozhi-esp32](https://github.com/78/xiaozhi-esp32)：设备固件
