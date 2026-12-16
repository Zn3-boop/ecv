# AI Desktop Agent

当前已完成：
- pnpm workspace 根配置
- FastAPI 基础服务骨架
- `/health` 健康检查接口
- `/chat/agent` 多模型协作接口
- `/voice/command` 语音指令接口
- `/voice/runtime` 云端语音运行时能力接口
- `/voice/transcribe` 云端 ASR 预留接口
- `/voice/synthesize` 云端 TTS 预留接口
- Agent 工作流已支持注入系统监控上下文与语音上下文
- 已支持通过环境变量接入真实大模型（默认兼容 OpenRouter Chat Completions）
- 已新增 `VoiceProvider` 抽象，支持浏览器能力向云端语音 SDK 平滑迁移

## 测试与质量保障

交付测试思路、缺陷报告格式与 R1–R7 回归清单见 [TESTING.md](TESTING.md)。

## 启动后端

### 1. 安装 Python 依赖
```bash
pip install -r apps/server/requirements.txt
```

### 2. 启动 FastAPI
```bash
pnpm dev:server
```

### 3. 打开接口文档
访问：
- http://127.0.0.1:8000/docs
- http://127.0.0.1:8000/health

## 当前后端接口
- `GET /`
- `GET /health`
- `POST /chat/agent`
- `GET /storage/conversations`
- `POST /storage/conversations`
- `GET /storage/conversations/{conversation_id}`
- `PUT /storage/conversations/{conversation_id}`
- `DELETE /storage/conversations/{conversation_id}`
- `GET /storage/conversations/{conversation_id}/messages`
- `POST /storage/conversations/{conversation_id}/messages`
- `GET /storage/shortcuts`
- `POST /storage/shortcuts`
- `DELETE /storage/shortcuts/{shortcut_id}`
- `GET /storage/favorites`
- `POST /storage/favorites`
- `DELETE /storage/favorites/{favorite_id}`
- `GET /voice/runtime`
- `POST /voice/transcribe`
- `POST /voice/transcribe-upload`
- `POST /voice/synthesize`
- `POST /voice/command`
- `POST /automation/handle-alert`
- `POST /agent/command`
- `POST /agent/solve-problems`
- `GET /yolo/status`
- `POST /yolo/detect`
- `POST /yolo/detect-video`

## 文件写入沙箱（安全边界）

写文件类工具（`content:generate` / `algo:plot` / `image:screenshot`）的输出路径必须落在**沙箱根**内。
判定方式是 `realpath`（跟随符号链接）+ `commonpath`（按路径段比较），因此
符号链接穿透、跨盘符越界、多重 URL 编码（`%252e%252e%252f`）与全角斜杠（`．．／`）都会被拦截。

沙箱根解析优先级：

1. 环境变量 `GRAPH_SANDBOX_ROOT`（最高，适合容器 / 多环境部署）
2. `apps/server/config/security.yaml` 的 `sandbox_root`
3. 进程工作目录（默认，即 `apps/server`）

```bash
# 部署时指向工作区（示例：D 盘）
GRAPH_SANDBOX_ROOT=D:/workspace
```

```yaml
# apps/server/config/security.yaml
sandbox_root: "D:/workspace"   # 留空 = 使用进程工作目录
```

说明：

- 只约束"落盘目标"；`ide:launch` 这类启动工具的 `path` 指向可执行文件，不受沙箱限制。
- 校验在 `_execute_single_tool` 的**单点汇聚处**接线，因此 Graph 节点、`llm/orchestrator`、
  `POST /tools/execute` 三条执行路径都过同一道闸门（共用同一份 `_guard_pre_check` 实现，规则不会漂移）。
- 正文类参数（`content` / `body` / `html` / `markdown` / `prompt` / `title` 等）豁免 shell 元字符检查：
  它们是纯数据载荷、不经过 shell，HTML/Markdown 天然含 `< > & |`，一视同仁地拦会破坏正常内容生成。
- `/screenshot/capture` 属于**用户资产类**接口，不套用工作区沙箱，而是走独立白名单：
  用户主目录（`~/Pictures` 等）、沙箱根、进程 cwd、系统临时目录。默认落 `~/Pictures`；
  显式传入 `output_path` 时若越界（例如 `C:\Windows\System32\x.png`）会被拒绝并返回中文原因——
  截图要"用户能在相册里找到"，所以不能强行压进 `apps/server` 工作区，但也绝不能任意路径写盘。
- 所有安全拦截都会累加 `graph_security_blocked_total{reason=...}` 指标，
  `reason` 固定为 7 类（`path_traversal / shell_metachar / ssrf / system_dir / sandbox_escape / arg_too_long / high_risk_ext`），
  可直接用于告警，例如 `rate(graph_security_blocked_total{reason="path_traversal"}[5m]) > 5`。
- 记忆体系（`agent_memory` / `memory_signal`）已迁移到 SQLite（`apps/server/data/agent.db`），
  写入使用 `BEGIN IMMEDIATE` 事务 + WAL，异步节点统一走 `run_in_executor`，不再阻塞事件循环。

### YOLO 目标检测

YOLO 服务提供目标检测能力（类别 + 边界框 + 置信度），支持两种引擎：

- **ultralytics**（推荐）：`pip install ultralytics` 后首次运行自动下载 `yolov8n.pt` 权重
- **onnxruntime**（轻量降级）：把 `YOLO_MODEL` 指向本地 `.onnx` 模型即可，无需额外安装依赖

模型权重查找顺序：绝对路径 → 当前工作目录 → `apps/server/models/`（默认权重目录，已被 `.gitignore` 忽略）。
国内网络下若自动下载失败，可手动把权重放到 `apps/server/models/yolov8n.pt`。

环境变量（默认已可用，无需配置）：

```bash
YOLO_ENABLED=true
YOLO_ENGINE=auto        # auto / ultralytics / onnx
YOLO_MODEL=yolov8n.pt   # ultralytics 模型名或 .onnx 文件路径
YOLO_DEVICE=cpu         # cpu / cuda / auto
YOLO_CONF=0.25
YOLO_IOU=0.45
YOLO_IMAGE_SIDE=1280    # 图片最长边压缩（CPU 提速）
YOLO_INPUT_SIZE=640     # onnx 引擎 letterbox 尺寸
```

#### `POST /yolo/detect` 请求示例

```json
{
  "image_path": "C:/Users/user/Pictures/screenshot.png"
}
```

或 base64：

```json
{
  "image_base64": "data:image/png;base64,iVBORw0KGgo...",
  "classes": ["person", "car"],
  "conf": 0.3
}
```

返回示例：

```json
{
  "success": true,
  "count": 2,
  "engine": "ultralytics",
  "model": "yolov8n.pt",
  "image_size": [1920, 1080],
  "detections": [
    { "class_id": 0, "class_name": "person", "confidence": 0.92, "bbox": [120, 80, 260, 460] },
    { "class_id": 2, "class_name": "car", "confidence": 0.87, "bbox": [640, 420, 1180, 760] }
  ]
}
```

### `/chat/agent` 请求示例
```json
{
  "message": "帮我规划桌面 AI Agent 的第一阶段开发步骤",
  "mode": "roadmap",
  "conversation_id": 1,
  "role_prompt": "你是一个偏运维诊断与桌面效率助手风格的 AI Agent",
  "system_context": {
    "cpu": { "usagePercent": 82.5, "cores": 8 },
    "memory": { "usagePercent": 76.2, "usedLabel": "12.1 GB", "totalLabel": "15.9 GB" },
    "network": { "defaultInterface": "Wi-Fi" },
    "processes": {
      "topProcesses": [
        { "name": "python", "cpu": 32.1, "memoryLabel": "1.2 GB" },
        { "name": "chrome", "cpu": 18.4, "memoryLabel": "2.8 GB" }
      ]
    },
    "alerts": [
      { "level": "warning", "type": "cpu", "message": "当前 CPU 使用率达到 82.5%" }
    ]
  },
  "voice_context": {
    "source": "manual-text",
    "locale": "zh-CN",
    "device": "desktop"
  }
}
```

### `/voice/command` 请求示例
```json
{
  "transcript": "帮我看看当前 CPU 状态，并给出处置建议",
  "mode": "voice",
  "system_context": {
    "cpu": { "usagePercent": 88.4, "cores": 8 },
    "memory": { "usagePercent": 73.2, "usedLabel": "11.6 GB", "totalLabel": "15.9 GB" },
    "network": { "defaultInterface": "Wi-Fi" },
    "processes": {
      "topProcesses": [
        { "name": "ollama", "cpu": 44.7, "memoryLabel": "2.4 GB" },
        { "name": "chrome", "cpu": 14.3, "memoryLabel": "1.8 GB" }
      ]
    },
    "alerts": [
      { "level": "critical", "type": "cpu", "message": "当前 CPU 使用率达到 88.4%" }
    ]
  },
  "voice_context": {
    "source": "microphone",
    "locale": "zh-CN",
    "device": "desktop",
    "session_id": "voice-session-001",
    "turn_id": "turn-001",
    "interruption_enabled": true
  }
}
```

### `/voice/transcribe` 请求示例
```json
{
  "audio_base64": "BASE64_AUDIO_BYTES",
  "filename": "voice.webm",
  "mime_type": "audio/webm",
  "locale": "zh-CN",
  "session_id": "voice-session-001",
  "turn_id": "turn-001",
  "wake_word_enabled": true,
  "interruption_enabled": true
}
```

### `/voice/synthesize` 请求示例
```json
{
  "text": "语音指令已处理。当前 CPU 使用率较高，建议先关闭高占用进程。",
  "format": "mp3",
  "session_id": "voice-session-001",
  "turn_id": "turn-001",
  "interruption_token": "tts-token-001"
}
```

## 真实大模型配置
1. 复制 `apps/server/.env.example` 为 `apps/server/.env`
2. 配置以下变量：
```bash
LLM_API_KEY=你的密钥
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_MODEL=openai/gpt-4o-mini
LLM_TIMEOUT_SECONDS=45
LLM_APP_NAME=AI Desktop Agent
LLM_HTTP_REFERER=http://localhost:3000
```
3. 重新启动 FastAPI 服务

## 云端语音配置
### 方案 A：免费优先，先把链路跑通（推荐新手先用这个）
```bash
VOICE_PROVIDER=mock
VOICE_API_KEY=
VOICE_BASE_URL=https://api.openai.com/v1
VOICE_STT_MODEL=gpt-4o-mini-transcribe
VOICE_TTS_MODEL=gpt-4o-mini-tts
VOICE_TTS_VOICE=alloy
VOICE_TIMEOUT_SECONDS=60
```

- `VOICE_PROVIDER=mock`：默认走占位模式
- 这时前端继续使用浏览器原生能力：
  - STT：浏览器 Web Speech / MediaRecorder + 本地回退
  - TTS：浏览器 `speechSynthesis`
- 优点：**零额外成本、最容易跑通、最适合先验证产品闭环**
- 建议：你现在先保持这个模式，把“录音 → 转写 → Agent → 播报”整条链路先打通

### 方案 B：切到 OpenAI 官方语音（后续更稳）
```bash
VOICE_PROVIDER=openai
VOICE_API_KEY=sk-...
VOICE_BASE_URL=https://api.openai.com/v1
VOICE_STT_MODEL=gpt-4o-mini-transcribe
VOICE_TTS_MODEL=gpt-4o-mini-tts
VOICE_TTS_VOICE=alloy
VOICE_TIMEOUT_SECONDS=60
```

- 当配置真实 `VOICE_API_KEY` 且 provider 不是 `mock` 时：
  - `/voice/transcribe` 可转发到云端 ASR
  - `/voice/synthesize` 可返回云端音频
  - `/voice/command` 会尝试附带 `tts_audio_base64`

### 为什么暂时不推荐你直接用 OpenRouter 语音
- 你当前已经验证：**同一把 key 可访问模型列表，但 `/audio/speech` 返回 401**
- 这说明 OpenRouter 文本链路可用，**不等于** OpenAI 风格语音端点也能直接用
- 所以对新手最省心的方式是：
  1. **文本模型继续走 OpenRouter**
  2. **语音先保持 `mock` 免费跑通**
  3. 后面真要上云端语音，再切 OpenAI 官方兼容配置

## `/voice/transcribe-upload` 请求示例
使用 `multipart/form-data`：
- `file`: 音频文件（如 `voice.webm`）
- `locale`: `zh-CN`
- `session_id`: `voice-session-001`
- `turn_id`: `turn-001`
- `wake_word_enabled`: `true`
- `interruption_enabled`: `true`

## 当前桌面语音链路
- 支持 `MediaRecorder -> /voice/transcribe-upload -> /voice/command` 直传链路
- 若后端尚未升级 multipart 接口，前端会自动回退到 `/voice/transcribe` 的 base64 JSON 上传
- 支持云端 TTS 音频优先播放，失败后回退浏览器 `speechSynthesis`
- 支持前端切换“优先云端语音链路 / 唤醒词 / 播报打断”
- 已展示 `voice runtime / session_id / turn_id / cloud audio status` 运行态信息

## 本轮新增能力
1. 新增 SQLite 本地存储层，默认保存在 `apps/server/data/agent.db`
2. 新增会话记录 CRUD、消息记录 CRUD、快捷指令 CRUD、收藏管理 CRUD API
3. `/chat/agent` 已支持 `conversation_id` + `role_prompt`，可把最近对话历史拼入 Agent 请求，实现轻量上下文记忆
4. 启动 FastAPI 时会自动初始化本地数据表
5. 记忆体系（`agent_memory` / `memory_signal`）由 JSON + FileLock 迁移到 SQLite：`BEGIN IMMEDIATE` 事务替代文件锁、WAL 读写并发、异步节点统一 `run_in_executor`
6. 安全 Guard 路径穿越防护升级：多重 URL 解码 + NFKC 归一 + `normpath` 快速拒绝，再加 `realpath` + `commonpath` 的**沙箱归属判定**（可拦截符号链接穿透与跨盘越界），沙箱根可通过 `GRAPH_SANDBOX_ROOT` / `security.yaml` 配置
7. 新增安全拦截埋点 `graph_security_blocked_total{reason}`（7 类固定标签），可直接接告警；
   YOLO 新增 `POST /yolo/detect-video`（扩展名白名单 + 200MB 上限 + 抽帧与帧数上限）

## 已完成能力（桌面端）

`apps/desktop`（Electron 37 + React 19）已实现以下能力，主进程见
[`electron/main.cjs`](apps/desktop/electron/main.cjs)：

- **系统托盘**：常驻托盘图标 + 右键菜单（`new Tray` / `toggleMiniMode`），关窗不退出进程
- **迷你模式**：360×480 紧凑窗口，托盘菜单一键切换（`MINI_MODE_SIZE`）
- **开机自启**：`auto-launch` 跨平台注册（`syncAutoLaunch`），开关随窗口偏好持久化（`electron-store`）
- **窗口置顶**：`setAlwaysOnTop` 随偏好实时生效
- **系统监控采集**：`systeminformation` 在主进程采集 CPU / 内存 / 进程，自动处置时随请求携带实时快照
- **本地 VAD**：`electron/main/vad-engine.cjs`（onnxruntime-node）做前端语音端点检测

主进程共 **20 个 IPC handler**，`apps/desktop/src` 下 33 个 ts/tsx 模块。

## 下一步计划

1. 在桌面端 UI 接入会话列表、快捷指令、收藏面板（接口已就绪，见上）
2. 接入真实**流式** ASR / 流式 TTS，降低长回复等待时间
   - 当前 `/voice/transcribe`、`/voice/synthesize`、`/voice/command` 均为一次性请求-响应，
     前端已有 `vad-engine.cjs` 做端点检测，但后端尚未提供 SSE / WebSocket 流式端点
3. 增加播报打断控制与更自然的语音交互状态机
4. 补桌面控制白名单动作（打开目录、执行诊断、清理缓存）
5. 增加 shadcn/ui 主题、Vercel 预览版、Stripe 付费授权与 Win/Mac 打包脚本

## 自动处置增强说明
- Electron 主进程在触发 `/automation/handle-alert` 时，已自动附带实时 `system_context`
- FastAPI 自动处置接口现在会走 Agent 工作流，而不再只是静态 action map
- 返回结果中会包含 `reply / review_notes / review_source / used_system_context`
- 这意味着自动处置建议已经能基于当前机器的实时监控快照动态生成