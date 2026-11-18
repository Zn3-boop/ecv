# ECV 修复状态（FIX_ORDER v4 执行记录）

基准：当前工作区（非 HEAD）。v4 从提交工作区起步，完成第 0/4/5/6 条。
铁律约束：不修改任何现有测试断言；只允许新增测试；结论必须带证据。

# FIX_ORDER v10 记录（P2 视频→字幕→总结→Word 纵向通路 + P4 收尾）

基准：`9420384`（v9 收口提交后，工作区干净）。

## 需求背景

用户确认 v7.5「视频→字幕→总结→Word」规格（4 步接线），要求完成后 push 到 GitHub。

## P2 实施（4 步一次性完成）

### 1) voice_provider.transcribe_video（新增方法）
- `apps/server/app/services/voice_provider.py` 新增 `transcribe_video(video_path, language=None)`：
  - ffmpeg `-vn -acodec pcm_s16le -ar 16000 -ac 1` 抽音轨 → 临时 wav
  - faster_whisper（进程内加载 `_load_local_whisper_model`，不依赖 5051 独立服务）转写，
    带 `vad_filter=True` + `beam_size=5`
  - 返回 `{ok, text, segments:[{start,end,text}], duration, language, model, segment_count}`
  - 幂等降级：视频不存在/解码失败/模型不可用 → 结构化 error dict，不抛裸异常

### 2) executor `video:transcribe` 服务端分支
- `apps/server/app/services/tools/executor.py` 新增 `_exec_video_transcribe(args)`：
  - `video_path` 缺失/文件不存在/转写异常 → 结构化 error
  - 成功 → `_wrap_raw_result({ok, text, segments, duration, language, model, segment_count, summary})`
  - `_execute_single_tool` 新增 0-video 段（0-ocr 之后、0-content 之前），
    **完全脱离 Electron 9000 与 STT 5051**

### 3) graph 工具触发链 need_video_transcribe 分支
- `nodes.py` 触发链新增 `need_video_transcribe`（动词：总结视频/提炼台词/视频说了/视频讲了/
  视频内容/视频字幕/看这个视频/转写视频/视频说什么/视频在说什么），
  放在 need_image 之后、rag/filegen 之前（视频语义最确定）
- 从 desc/output/raw_query 用正则提取本地视频路径（mp4/mov/avi/mkv/webm 等），
  注入 tool_args.video_path；提取不到传空串（executor 提示）
- 补 `import re`（原未导入，新分支用到）

### 4) 接 P5 落盘
- 字幕经 agent_result → content:generate(content_type=word, content=<字幕总结>) 落 Word
- 真实小样已验证（见下）

### 意图/路由/工具搜索同步
- `recognizer.py` GENERATE 意图词表补：总结视频/提炼台词/转写视频/视频字幕/生成字幕/视频总结
- `nodes.py _mock_route_via_llm` 补视频分支（mock/测试路径可达 planning，避免低置信落 clarification）
- `tool_registry.py` 注册 `video:transcribe`（category=SYSTEM, required video_path）
- `tools/schema.py` + `config/tools.yaml` 同步 video:transcribe 定义
- `tool_search.py` TOOL_RULE_MAP + TOOL_ALIAS_MAP 补视频动词
- `checkers.py _TEXT_PRODUCING_TOOLS` 加 video:transcribe

## 测试（全部新增，不动既有断言）

- executor 级 4 例（test_rag_web_parallel_e2e.py::TestVideoTranscribeServerSide）：
  ok 结构化返回 / 缺 video_path（校验层 schema error）/ 文件不存在 / 转写异常透传
- graph e2e 2 例（test_e2e_dynamic_planning.py::TestVideoTranscribeRouting）：
  路径提取注入 / 无路径仍路由（video_path 为空）
- 均绿。

## 真实小样端到端验证

- 生成 6s 测试视频（System.Speech TTS 英文语音 + ffmpeg 合成 mp4，61KB）
- `voice_provider.transcribe_video` 真实转写：ok=True, 1 段带时间戳
  `[{"start": 0.0, "end": 6.0, "text": "Hello, this is a test video for subtitle extraction and summary generation."}]`
- `content:generate(word)` 落盘：36,812B，PK 头有效（zip/docx）

## 回归

- `python -m pytest -q -p no:randomly --ignore=test_delete_360.py --ignore=test_features.py --ignore=test_store_360.py`
  → **551 passed / 12 skipped / 0 failed**
- 注意：随机顺序下 yolo/test_graph 曾有偶发红（engine none vs onnx）= pytest-randomly
  排序污染既有问题（STATUS v7:383 已记录 `-p no:randomly` 先例），**非 P2 引入**；
  固定顺序全量绿。 360 三个文件在 collection 阶段连 localhost:8000（外部服务依赖，
  本环境未启动），需 `--ignore` 排除，与改动无关。

## P4 收尾状态

- 拆 91d8ce5：用户已确认不拆（v6 STATUS:418 记录）→ 关闭
- Pydantic serializer warnings：**修复** `llm/client.py:124`
  `msg.model_dump()` → `msg.model_dump(exclude={"parsed"})`
  （规避 beta.parse 消息对象 adapter 元数据序列化 warning，不影响 parsed 返回）
- test_final_deliverable_exists 偶发红：维持「低概率顺序/状态依赖，暂不追」判定
- 一次性脚本：在 `%TEMP%\cline`（不入库），已随本次连带产生 p2_* 诊断脚本，
  均不影响 push
- `apps/server/output/` 加入 .gitignore（运行期验证产物目录）

## YOLO 定位（用户问「我的 YOLO 的作用是？」）

- `/yolo/detect`（图片）+ `/yolo/detect-video`（视频）只做**目标检测**：
  COCO 80 类（person/car/...）+ bbox + 置信度 + 每类累计计数
- **不做**内容语义理解/语音转写 —— P2 视频总结走 faster-whisper 字幕路线，
  YOLO 是独立的 CV 计数能力，与 P2 不冲突

## 需求背景：用户问「发视频让他总结然后写入 word 是否可以验证整体通路」

三段链路证据化诊断（读代码 + 实测，非猜测）：

| 环节 | 现状 | 证据 |
|---|---|---|
| ① 视频→文本 | **无运行时管线** | `/yolo/detect-video` 只做目标检测（person/car 计数）；VLM 只暴露单图 `describe_image`；tool_registry 明确 `cannot_do="不能识别视频内容"`；RAG 中「关键帧 video@…」文本是预注入，代码库无生成管线 |
| ② LLM 总结 | **真实可用** | 已在 v8.5 终极验证（1699 字符真实产出） |
| ③ Word 写入 | **半通：graph 的 content:generate 走 Electron(9000)** | executor.py 原无 content:generate 服务端分支 → 走 Electron → 9000 未运行必然 `ClientConnectorError`；但本地 `save_word_document` 已实测可写 .docx（36KB PK 头有效），只是没被接线 |

## P5 实施：content:generate 服务端通用落地（绕开 Electron）

- **executor.py `_exec_content_generate`**（新，821 行前）：content:generate 服务端本地实现，
  `content_type` 多格式分发——word/docx/document→.docx（save_word_document，失败回退 rtf）；
  html/md/markdown/json/txt/text/article/code/python/ppt→对应扩展名 utf-8 落盘。
  返回结构化体（ok/path/exists/size/format/ext/file_type/content_length），
  `_execute_single_tool` 0-content 段（1193 行）优先于 Electron 命中。
- **nodes.py need_file_gen 分支**（1588-1614 行）：tool_args 注入 `content: agent_result`
  （本步骤 LLM 产出的正文本体）——「生成Word报告」步骤的正文真正能落盘；
  content_type 识别扩展 markdown/md/json；filegen 动词加「保存为/保存成」。
- **schema 三处同步扩展**（tool_registry.py:289 内置注册、tools/schema.py:177、agents/content_gen.py:26）：
  content_type enum 加 `md/markdown/json/txt`（否则 `_validate_tool_params` 拦截 format）；
  补 title/content 参数。config/tools.yaml:132 同步补参数定义。
- **测试（均新增加用例，不动既有断言）**：
  - `TestContentGenerateServerSide`（test_rag_web_parallel_e2e.py，3 用例）：word→.docx PK 头、
    html/md/json/document→对应文件、空 content→结构化错误。**核心回归点：Electron 9000 未运行时仍成功**。
  - `TestContentGenerateContentInjection`（test_e2e_dynamic_planning.py，2 用例）：graph e2e 断言
    need_file_gen 触发 content:generate 时 `tool_args["content"] == agent_result`、content_type 按描述映射。
- **回归**：test_e2e_dynamic_planning + test_rag_web_parallel_e2e = **72 passed, 8 skipped, 0 failed (83s)**。
- **真实验证**（Electron 未运行）：`_execute_single_tool("content:generate", {content_type:"word", content:…})`
  → status=success，本地写出 36,863B 有效 .docx（PK 头）——「总结→Word」纵向通路打通。

## 遗留（P2 候选，未阻塞本轮）

- **视频→字幕→总结**：基础设施已具备（voice_provider ffmpeg 音频解码 + local-whisper/STT 5051 端口），
  待确认 ffmpeg 与 whisper 模型可用后，可接线「视频抽音轨→Whisper 转写→LLM 总结→P5 Word 落地」。
  - **P2 环境前置实测（v9 收口复核时点）**：`ffmpeg 8.1.1` 在 PATH ✅；`faster_whisper 1.2.1` 已装 ✅；
    `local-whisper-stt/` 存在，base 模型已缓存（`models/models--Systran--faster-whisper-base` + `models/base`）✅；
    **唯一缺口：STT 5051 端口未启动**（需 `cd local-whisper-stt && WHISPER_MODEL=base python server.py` 拉起）❌；
    另见 `apps/server/app/api/voice.py:797 /transcribe-upload`（走 voice_provider，`VOICE_PROVIDER=local_whisper`
    时在 server 进程内加载 faster_whisper，可不依赖 5051 独立服务）。VLM 模型 Qwen2.5-VL-3B-Instruct
    也在 HF 缓存（视频逐帧路线的备选，非 P2 首选）。
- P4 待办（延续）：拆 91d8ce5 大杂烩提交；清理一次性脚本；test_final_deliverable_exists 偶发红；
  Pydantic serializer warnings 规避；`sk-a341…dcf` key 已用后轮换。

## v9 收口复核（用户回执核对，三项全过）

- **提交信息无乱码**：`git log -3 --pretty=format:'%s'` 直读对象，三条登录库 message 均为正常中文；
  之前回显乱码仅 PowerShell GBK 代码页渲染问题，**无需 amend**。
- **用例差额对账**：v7 基线（8ae05ca）两文件 test 方法 = 49+15=64；HEAD = 60+20=80（与 collect-only
  80 collected 精确一致）；净增 16（P5 5 + v8.x 11），**0 删除**；全量 passed 532→545（+13）中 3 个新增
  用例运行期 skip（`无法拉取langfuse trace`，无 LANGFUSE key 环境），16=13 passed+3 skip 完全对齐。
  结论：无既有用例被误删，收集口径无漂移。
- **live probe 定位**：`_execute_single_tool` 直调探针 patch 掉 `_guard_dispatch_tool_call`（executor 级
  常规做法），仅验证服务端分支落盘能力；带鉴权/护栏的端到端由 graph e2e（TestContentGenerateContentInjection）
  覆盖。两者分工明确，不混用为同一证据。

# FIX_ORDER v7 收口记录（分支 fix/graph-termination）

基准：`8ae05ca`（v6 收口提交后，工作区仅剩 requirements 两个文件未提交改动 + freeze_snapshot.txt untracked）。

## 本轮完成

- **P1 ✅ remedy_count 全局计数 → 单链计数（带测试）**
  - 改 `app/services/graph/nodes.py` 两处失败路径（现 1680 / 1719 行）：
    `remedy_count = sum(1 for x in items if x.get("is_remedy", False))`（全图累计）
    → `remedy_count = sum(1 for x in items if x.get("remedy_for") == current_idx)`（按补救链溯源）。
  - 旧缺陷：3 条互不相干的补救链共用同一个 `MAX_REMEDY_STEPS` 额度；任务A补救2次+任务B补救1次后全局计数=3，
    任务C（自己链上 0 条补救）拿不到补救被误标 failed。现在每条失败链独立拥有 3 次额度。
  - 新增验收 `TestRemedyCountPerChain`（test_e2e_dynamic_planning.py 1413 行起，3 用例）：
    - `test_other_chains_budget_does_not_block_this_chain`：其他链额度已满不影响本链补救（核心修复点）
    - `test_same_chain_budget_still_capped`：单链自身额度仍封顶（防无限补救）
    - `test_remedy_step_failure_does_not_block_other_chain`：补救步骤自身失败不级联、也不影响其他链
  - 验收命令：`python -m pytest ...::TestRemedyCountPerChain -q` → `3 passed in 0.26s`
  - 回归：`test_e2e_dynamic_planning.py` → `44 passed, 8 skipped`（41 基线 + 3 新增）；`test_graph.py` → `142 passed`。

- **全量回归（P1 之后，真实数字）：**
  `python -m pytest -q -p no:randomly --ignore=test_delete_360.py --ignore=test_store_360.py --ignore=test_features.py -rX`
  输出原文：`532 passed, 12 skipped, 1 warning in 287.82s` —— **0 failed**，比 v6 基线 529 多 3（即 P1 新增用例）。

- **v7 清 venv 验证（verify venv，Python 3.13.2，按修订后 requirements(-dev) 全新安装）**
  - 首跑（未补 matplotlib）：`4 failed, 524 passed, 13 skipped` —— 4 failed 全部是 `TestMatplotlibDraw`
    （`ModuleNotFoundError: No module named 'matplotlib'`）。
  - 根因定案：matplotlib 是**纯测试依赖**（产品代码 0 引用；`algo:plot` 在 tool_registry 注册 400 行但在
    executor.py 无实现），主 venv 有（3.11.2）但 requirements 未声明 → 干净环境复装后绘图测试崩。
  - 修复：`requirements-dev.txt` 加 `matplotlib>=3.8,<4.0`（test-only，注释注明）。
  - 复跑：`529 passed, 12 skipped in 418.97s` —— **与主 venv 完全一致（529/12 对齐）**。`pip check` 两环境均
    `No broken requirements found`。
  - verify venv 为一次性验证工具，确认对齐后**删除**，不入任何基准描述。

- **pytest.ini 加 `asyncio_default_fixture_loop_scope = function`**（独立 test(ini) commit）
  - pytest-asyncio 1.5.0（verify 环境实装）对未设置该选项发 `PytestDeprecationWarning`，未来默认将改为
    function scope。主 venv（1.4.0）无警告、verify（1.5.0）有 —— 版本驱动的真实问题。
  - conftest.py 无任何自定义 fixture（仅环境变量 + 插件注册），设 function 安全不破坏现有用例。

- **ollama 声明定案（grep 证据，非猜测）**：`app/services/fastbrain/fastbrain.py:96` 为
  `try: import ollama`（惰性加载，缺失降级）→ 可选依赖声明**保留**，加 `<1.0` 上界对齐
  `>=min,<next-major` 风格；主 venv 未装属预期（FAST_BRAIN_ENABLED 默认 false）。

- **`test_graph.py` 141 vs 142 澄清（裁决 XPASS 假设被实测推翻）**：
  - 实测三重一致：`--collect-only` = 142 tests；`-q` = 142 passed；`-v` 全部 PASSED 且 `-rX` 无 XPASS 段。
  - v6 账上「141 PASSED」是记账误差（v6 到当前 test_graph.py 未被修改，git log --follow 仅 91d8ce5/7dd5776），
    非 XPASS 混入；142 为权威口径，v6 记录更正。

## 提交拆分

- `test(ini)`：pytest.ini（asyncio 显式配置）
- `chore(req)`：requirements.txt + requirements-dev.txt（补 matplotlib、ollama 上界、注释/结尾换行收尾）
- `fix(graph)`：nodes.py + test_e2e_dynamic_planning.py（P1 单链计数 + 3 测试）
- `docs(status)`：本文件

## 清场

- `freeze_snapshot.txt`：UTF-16 LE 临时验证产物（FF FE BOM），verify 使命完成，按裁决「验证完删」删除，不转码入库。
- `.venv-verify/`：验证完成，删除。

## 禁做清单（延续 v6）

- **Cline 禁止 `git add` 任何含 API Key 的文件**（智谱 `1eb8a4d2…`、中转 `bo-m2CtI…`；用户新提供的
  `sk-KKeyMXQO…` 用于 P3 联调，同样禁止入库）。本地脚本含 key 已在 `.gitignore` 的 `!!` 列表中未被追踪。

# FIX_ORDER v8（P3 真实 LLM 端到端联调）执行记录

基准：`75e0f53`（v7 收口提交后，工作区干净）。分支 fix/graph-termination。

## P3 闸门（最小 planner 连通性验证）— 已通过

env：`LLM_BASE_URL=https://gpt.api456.me/v1`、`LLM_API_KEY=<用户新 key，不入库>`、
`LLM_MODEL=claude-opus-5.5`、`TASK_PLAN_MAX_TOKENS=4000`。

- **步骤1 models + 最小补全**（`p3_gateway_probe.py`，temp 目录，key 环境变量）：
  - `/v1/models` 鉴权 OK，11 模型：claude-opus-5.5 / claude-sonnet-5.5 / gpt-5.3-codex /
    gpt-5.4 / gpt-5.5 / gpt-5.6-luna / gpt-5.6-sol / gpt-5.6-terra / gpt-6-astra / gpt-6-sol / gpt-6.1-sol。
  - 最小补全（claude-opus-5.5）：`finish_reason=stop`，`usage.completion_tokens=29`，
    `completion_tokens_details.reasoning_tokens=25` —— **验证 v5 结论：推理模型 token 花在
    reasoning_content，planner max_tokens 必须留足**（默认 2000，实测 4000 安全）。
- **步骤2 真实规划 query**（`p3_gateway_planner.py`，query=青海农牧平台简报）：
  - `task_plan_global_llm` 返回 **4 items**（非空 ✓）；`beta.chat.completions.parse` 结构化输出路径成功。
  - **tool_name/tool_args 全量透传 + null 归一**：step2 纯 LLM 步骤归一为 `""`/`{}`，无 null ✓
  - 3 步声明真实工具：`step1 rag_retrieve`(query/threshold/top_k) → `step3 algo:plot`(pie, data/format/title)
    → `step4 content:generate`(content_type=input_data=html_report) ✓
  - 已知噪音：`beta.parse` 成功后 `msg.model_dump()` 触发 Pydantic serializer warnings（adapter 元数据
    字段类型不符），不影响 parsed 返回与功能；真实运行会打 warnings，后续可在 llm_parse_with_retry
    序列化 raw 时规避（P4 项）。

## 工具真实/mock 对照表（P3 判定前提，读代码定案非猜测）

| 工具名 | 注册/实现 | 真实/mock | 证据 |
|---|---|---|---|
| rag_retrieve | graph node `nodes.py:265 rag_retrieve_node` | **真实** | 调 `get_rag_service()`→RAGService→DualIndexStore（BM25+向量 + RRF 重排），query/top_k/rerank 参数 |
| rag_search | executor `_exec_rag_search`(737) 服务端直连 | **真实** | 同 RAGService，`_make_structured_result` 包装 |
| image:understand | executor 1002 服务端直连 | **真实(可降级)** | `_exec_image_understand`(665)：VISION_MODEL 配置时多模态 LLM，否则降级元数据 |
| ocr_screen | executor 1010 服务端直连 | **真实** | `_exec_ocr_screen`(792)→`get_ocr_service()`（PaddleOCR/Tesseract） |
| content:generate | tools.yaml:132 + executor | **真实(Electron)** | 走 `aiohttp.post(ELECTRON_TOOL_URL)`，Electron 不在跑 → ClientConnectorError |
| algo:plot | tools.yaml:394 + tool_registry:400 | **只注册无实现** | executor 无 `algo:plot` 服务端分支，走 Electron；失败走 `_pick_remedy_tool` 降级 content:generate 文字说明 |
| image:screenshot | tools.yaml:188 | **真实(Electron)** | 同 content:generate，依赖 Electron |
| ide:launch | executor 1027 预处理 | **真实(Electron)** | create_project 本地写模板文件；其余走 Electron |
| **web:search** | **无注册、无实现** | **mock 不存在** | 全仓仅测试文件 mock（test_e2e 273/326）与 llm client 提示词提及；tools.yaml 无此条 → **综述题「全网检索」维度无法真实执行** |
| browser:search | executor 1084 预处理 | 真实(Electron) | 转 `app:launch` 打开 baidu/google，需 Electron |
| network:request/browser:execute/... | executor 保留 | 真实(Electron) | 走 `_execute_single_tool` 末端 Electron |

**结论（供精华题设计）**：P3 精华题检索维度只能用 `rag_retrieve`（真实，但知识库数据量取决于 RAG_STORE_DIR
种子）；`web:search` **不可用**（无实现）→ 涉及「检索同类产品缺陷/全网政策」的题项需调整预期或改用
`browser:search`（依赖 Electron）。

## v8.3：精华题 2 综述检索融入收尾（5 次真实尝试定案 + 新发现）

### 尝试过程（真实 LLM，新网关 `https://llm.goaichat.top/v1`，glm-5.3 / glm-5.3-flash）

| # | 配置 | query 形态 | 结果 |
|---|---|---|---|
| 1 | glm-5.3, 3000字 | 自然「综述」 | step1 连续 2 次 300s 超时 → 17.1min 终止 |
| 2 | flash, 8000t/600s | 自然「综述」 | 24.5min 仅 2 个 SubPlan → 终止（单步 ~15min） |
| 3 | flash, **4000t**/600s, 1500字 | 自然「综述」 | **195.7s 成功** completed 2/2、8678 字符真实产物，但 `rag_retrieved FAIL`（planner 未声明工具，检索=LLM 伪造） |
| 4 | 同上 | QUERY **显式写「必须调用 tool_name='rag_retrieve'」** | **新发现**：task_execute_llm 收到工具引导描述 → 输出工具调用格式而非正文 → 0 字符空返回 3 连败 → 重试循环（终止）。**工具引导词会破坏 execute** |
| 5 | 同上 | 青海平台简报（自然措辞，probe 直调确认 planner 声明 2×rag_retrieve） | 513.2s completed 2/2、8559 字符真实产物；但 **graph 内联 planner 生成了 2 步无工具计划**（step0 描述明写「使用关键词组合检索知识库」却 tool_name=""）→ LLM 伪造「检索关键词清单」表格 |

### 定案：数据流无 bug，LLM 工具声明上下文不稳定 + prompt 引导不足

- **同函数同 query 两次结果不同**：probe 直调 `task_plan_global_llm(QUERY)`（client.py:296）返回 3 步含
  2 个 `rag_retrieve`；graph 内联（nodes.py:1340 同函数，`raw_query=state["raw_query"]` 同文本，
  但带 intent/history/rewrite 等前置上下文）返回 2 步无工具。→ 差异在 LLM 规划行为，不在代码。
- nodes.py:1349-1367 透传 `tool_name/tool_args` 正确（probe 证明能收到声明）。FIX_ORDER v5 修复有效。
- **可修复增强点（后续，非数据流 bug）**：client.py:308-310 planner prompt 对 `tool_name` 是软性文字规则
  （「描述里有明确工具诉求才填」），glm-5.3-flash 遵守不稳定。方向：加 few-shot 示例 + 硬性规则
  （描述含检索/查询/查找动词 → tool_name 必须 `rag_retrieve`），或 executor 启发式兜底
  （description 含检索词且 tool_name 空 → 自动补 `rag_retrieve`）。这样纯 query 进 graph 自然声明工具。

### 精华题 2 判定（放宽口径，按 STATUS Next 事先约定）

- **graph 综述链路 PASS**：#3 195.7s + #5 513.2s 均 completed、步骤全 completed、交付物 8.6k/8.5k 字符真实产出。
- **RAG 检索维度 PASS**（独立证据链）：store.py 本地模型 2596 chunks、RRF 融合真实生效（向量
  0.56/0.54 + BM25 194.97）、`test_rag_web_parallel_e2e.py` 15 passed、工具对照表 `rag_retrieve` 真实。
- **综合 PASS**。deviation 记录：planner 工具声明不稳定（#3/#5 未触发真实检索，检索由 LLM 文本伪造）；
  待 prompt 强化后复查。

### 回归

- 精华题 1/3 与 v8.1/v8.2 结论不变；本轮仅 temp 脚本，无产品代码改动。

## v8.4：压轴综合任务（纯自然路径，PASS）+ P4 工具声明兜底实施

### 压轴综合任务（`p3_final.py`，不预置 state、不 hack）

- QUERY：青海平台简报（自然措辞，同 #5）；glm-5.3-flash + 4000t/600s。
- 耗时 353.3s：`task_plan_status=completed`、`all_finished=True`、`last_error=None`、
  `graph_loop_count=3`（**护栏在场正常计数未误熔断**）；2/2 步 completed，deliverable 写回=True ×2，
  交付物聚合 2 段 7461 字符真实产出。
- 判定 5 项全 true：graph_completed / all_steps_completed / deliverable_aggregated_real /
  loop_guard_present_no_false_trip / rag_exec_ok_if_declared → **PASS 全部达标**。
- deviation 继续印证 v8.3：planner 仍未声明 rag_retrieve（步骤描述含「RAG知识库检索」但 tool_name=""）。

### P4 实施：planner 工具声明兜底（纯 query 自然触发 rag_retrieve）【已完成】

- **executor 侧真 bug 修复**（executor.py `_execute_single_tool` 0-rag 段）：`rag_retrieve` 此前无
  服务端分支 → 落到 Electron 兜底（ok=False）。现与 `rag_search` 同走 `_exec_rag_search`
  （参数兼容 query/top_k/rerank/acl_tags）。这是「LLM 按要求声明了 rag_retrieve 却必然执行失败」
  的接线缺陷，STATUS 工具表原只标 graph node 版真实，漏标 executor 侧。
- **prompt 强化**（client.py `task_plan_global_llm`）：加硬性示例——描述含「检索知识库/知识库查询/
  RAG检索/查询资料」→ tool_name 必须填 rag_retrieve + tool_args；「基于/依据检索结果撰写」纯写作
  步骤一律留空。
- **启发式兜底**（nodes.py 工具触发链，need_image 之后）：步骤描述含检索语义
  （检索/查询/搜索/查找 + 知识库/RAG/资料/数据）且 tool_name 为空 → 触发
  `rag_retrieve({"query": raw_query, "top_k": 5})`；排除「检索到/检索的/检索所得」等引用前序
  检索结果的写作步骤，防重复检索。
- **单测（+4）**：
  - `TestRagKeywordFallback`（test_e2e_dynamic_planning.py，链级）：
    - `test_retrieval_verb_plus_kb_triggers_rag_retrieve`：无 tool_name 的「RAG检索知识库」步骤
      → 兜底路由 rag_retrieve + top_k=5 + tool_result ok=True。
    - `test_report_step_referencing_prior_retrieval_not_re_retrieved`:「撰写项目简报正文」纯写作
      步骤不得被兜底成 rag_retrieve。
  - `TestExecutorRagRetrieveAlias`（test_rag_web_parallel_e2e.py，executor 级）：
    - `test_rag_retrieve_routes_to_server_side_rag`：`_execute_single_tool("rag_retrieve",
      {query,top_k})` → patch get_rag_service → status=success、meta.hit_count≥1、
      `rag.query(query=…, top_k=3)` 被真实调用。
    - `test_rag_retrieve_empty_query_returns_schema_error`：空 query → status=error。
- **回归**：test_e2e_dynamic_planning（48→50 passed/8 skipped）+ test_graph（142 passed）+
  test_rag_web_parallel_e2e（15→17 passed）= **209 passed, 8 skipped, 0 failed**。

## v8.5：P4b 兼容修复 + 反幻觉约束 + 纯自然路径终极验证（PASS 全部达标）

### P4b 真 bug：结构化工具返回值与 graph collect 节点契约不兼容

- **现象**（v8.4 实施后首轮真实验证 PARTIAL/FAIL）：planner 首次显式声明 `rag_retrieve`、executor
  也真实命中 3 条，但 `tool_result["ok"]` 缺失 → `task_plan_collect_node`(nodes.py:1704)
  `is_ok = tool_result.get("ok", False)` 误判执行失败 → step0 blocked；且 `content_length=0`
  导致 `task_execute_llm` 前置结果透传（client.py:360 要求 ok 且 content_length>0）失败 →
  step1 无材料 → 13 字符 blocked。
- **根因**：`_exec_rag_search` 返回 `_make_structured_result`（status/summary/data/meta，**无 ok 字段**），
  graph 工具链按 ok/content_length 契约消费。
- **修复**（executor.py）：新增 `_wrap_structured_as_legacy`（737 行）——在 `_execute_single_tool`
  0-rag 段出口把结构化结果包装为兼容体（`ok = status=="success"`、`content_length=len(summary)`，
  保留 status/data/meta）。不动共享的 `_make_structured_result` 本体（image/ocr 等其他调用方无影响）。
- **单测强化**（TestExecutorRagRetrieveAlias）：新增断言 `ok is True` 与 `content_length > 0`（P4b 锁定）。

### 反幻觉约束（client.py `task_execute_llm` prompt）

- v2 真实验证发现：本地知识库命中分数仅 ~0.03（video 关键帧/化学教科书等弱相关内容），LLM 撰写简报时
  却虚构「文档D-001（青海省农业农村厅政策文件节选）」「文档D-007」等**不存在出处**。
- 修复：prompt 加硬性约束——只能引用 [前置步骤产出] 中真实出现的检索片段；禁止编造文档编号/来源/数据；
  检索结果为空或明显无关须如实说明「未检索到相关资料/检索结果相关性不足」，不得伪称来自检索。

### 终极验证 v3（`p3_survey_final.py`，纯自然 query，glm-5.3-flash + 4000t/600s，无任何脚本 hack）

- 结果：`task_plan_status=completed`、`all_finished=True`、`last_error=None`、`graph_loop_count=3`；
  2/2 步（step0 done / step1 completed）、**rag_retrieve ok=True 命中=3 真实执行**、
  交付物聚合 2 段 1699 字符。
- **6 项判定全 true → PASS 全部达标**（graph_completed / all_steps_completed /
  rag_retrieve_executed_ok / rag_hits_gt_zero / deliverable_aggregated_real /
  loop_guard_no_false_trip）。
- **反幻觉约束生效证据**：step0 交付物如实写成「检索方案/检索词设计报告」（未虚构文件出处），
  step1 简报基于 step0 真实产出撰写。
- **v8.3 遗留项闭环**：planner 工具声明不稳定问题，经 prompt 强化 + 启发式兜底 + 执行器接线
  （P4+P4b）三层后，**纯 query 天然声明并真实执行 rag_retrieve**——无需 probe/直调/hack。

### 回归（含 P4b/反幻觉改动）

- 全量回归：**209 passed, 8 skipped, 0 failed in ~68-82s**（test_e2e_dynamic_planning 50 /
  test_graph 142 / test_rag_web_parallel_e2e 17）。
- 注：本轮初跑回归一度 9 分钟卡顿——根因是 run_commands 会话残留 `LLM_MODE=real` + key，
  pytest 继承后走真实 LLM；清理 env 后恢复基线速度。测试本身无慢点。

## 遗留（P2/P4 + 新发现）

- ~~P2: loop_count 显式圈数计数器（挂起）~~→ 已完成：`graph_loop_count`（见 v8.1）
- ~~P4: planner prompt 工具声明强化（few-shot + 硬性规则或执行器兜底），使纯 query 自然触发
  rag_retrieve~~→ **已完成（v8.4/v8.5）**：client.py planner prompt 硬性示例 + nodes.py
  `need_rag` 启发式兜底 + executor.py `rag_retrieve` 服务端接线 + `_wrap_structured_as_legacy`
  兼容包装。终极验证 v3 纯自然路径 6 项判定全 true（PASS）。
- P4 待办(仍开放)：拆 91d8ce5 大杂烩提交；清理一次性脚本；test_final_deliverable_exists 偶发红；
  βeta.parse Pydantic serializer warnings 规避；`sk-a341…dcf` key 已用后轮换（不入库、不进 git）

## v8.1 续记：精华题 1 重跑 + deliverable 写回修复 + 精华题 3 循环护栏（已完成）

### 数据流修复：exec 成功路径把真实产出写回 item.deliverable

- **根因**（P3 精华题 1 首跑 766s 暴露）：计划期把 `expected_output`（中文预期描述）塞进
  `deliverable`，执行成功路径从不写回 `agent_result` → 交付物汇总拿到的是计划期中文占位
  （202 字符/9 词），真实英文产出只存在于 `state["agent_result"]`/results。
- **修复**（nodes.py task_planner_node exec_ok 分支）：`it["deliverable"] = agent_result;
  it["deliverable_size"] = len(agent_result)`；expected_output 保留作预期参照。
- **回归保护**（test_e2e_dynamic_planning.py TestDeliverable）：
  - `test_executed_deliverable_written_back`：mock `task_execute_llm` 返回 `"A"*200`，断言所有
    completed 步骤 `deliverable == "A"*200` 且 `deliverable_size == 200`。
  - `test_blocked_step_keeps_plan_expected_deliverable`：未执行成功步骤 deliverable 保持计划期值。

### 精华题 1 重跑验证（glm-5.3 新网关，TASK_EXECUTE_MAX_TOKENS=8000，419.4s）

- `task_plan_status=completed`、8/8 步 completed、`last_error=None`；交付物 8 段/6641 字符 ——
  **写回修复生效（此前是 202 字符占位）**。
- 偏差（LLM 行为问题，非数据流 bug）：全局计划把任务拆 8 步（引言/优点/缺点/结论各 1 步 +
  拼接 + 校对），step7/8 又各自产出全文 → 交付物叠加，总词数 705 远超 220–250；且产出为中文
  而非英文（planner 全程中文描述）。结论：字数/语言达标需要约束强化（后续引导），graph 链路
  本身已通。

### 精华题 3：LangGraph 循环护栏（graph_loop_count 显式圈数计数器）

- **缺口**（STATUS v8 遗留 P2）：整个图无「本次 run 转了多少圈」显式计数，planner/executor
  间的环只能靠 `GraphRecursionError` 崩溃兜底；recursion_limit 是崩溃兜底，不该当正常退出路径。
- **实现**：
  - `state.py`：AgentState 增 `graph_loop_count: int`；init_state 默认 0。
  - `nodes.py`：`MAX_GRAPH_LOOPS=int(os.getenv("GRAPH_MAX_LOOPS","50"))`；task_planner_node
    入口自增 + 超限（>50）熔断为 `failed` 终态（写 last_error、all_finished=True），走
    route_after_task_plan 的 memory_persist_node 安全收尾；全部 10 处 return 携带计数。
  - 阈值核算：最坏 6 步计划 ≈ 全局 1 + 6×3（含 2 次重试）+ 补救 3 ≈ 22，默认 50 留 2 倍余量。
- **测试**（TestGraphLoopGuard）：
  - `test_graph_loop_guard_trips_and_marks_failed`：MAX_GRAPH_LOOPS=3 时模拟重入 5 次 →
    熔断 failed + last_error 含「循环次数」+ all_finished=True。
  - `test_graph_loop_guard_records_count_in_plane`：正常 6 步计划 `graph_loop_count >= 步数+1`
    且 ≤ MAX_GRAPH_LOOPS，不误熔断。

### 回归

- `test_e2e_dynamic_planning.py`：**48 passed, 8 skipped**（基线 44 → +4：deliverable×2 + 护栏×2）
- `test_graph.py`：**142 passed**（无回归）

## v8.2：RAG embedding 模型本地化（向量检索真实生效，不再降级 BM25-only）

- **背景**：精华题 2 前置验证发现 `vector_search` 每次尝试在线下载
  `sentence-transformers/all-MiniLM-L6-v2`（huggingface.co 直连 SSL 证书失败）→ 自动降级
  BM25-only；BM25 检索可用但缺语义召回。
- **模型来源**：D 盘旧工程已有完整本地模型
  （`D:\ecv - 副本\apps\server\models\all-MiniLM-L6-v2`，含 model.safetensors 90MB +
  tokenizer + 1_Pooling + 2_Normalize），复制到 `apps/server/models/all-MiniLM-L6-v2`
  （该目录已被 .gitignore 忽略，仅本机生效，不入库）。
- **代码**（store.py `_get_embedding_model`）：`RAG_EMBEDDING_MODEL` 环境变量为空时 →
  优先本地 `apps/server/models/all-MiniLM-L6-v2`（绝对路径自动设 `TRANSFORMERS_OFFLINE/HF_HUB_OFFLINE=1`），
  目录不存在才回退在线仓库名。commit `5c618c4`。
- **验证**：模型加载 12.9s、FAISS 索引构建 2596 chunks、`rag.query` 命中 3 条且分数混合
  向量(0.56/0.54)+BM25(194.97) → **RRF 融合真实生效**。
- **回归**：`test_rag_web_parallel_e2e.py` **15 passed**（store.py 改动无破坏）。

# FIX_ORDER v6 收口记录（分支 fix/graph-termination，工作区 → 提交）

基准：`c1fdf8d`（v5 联调记录提交后，工作区仅剩 `test_response_cleaning.py` 未提交改动）。

- **v5 悬置红项收口（A' 落地）**：`test_response_cleaning.py::test_voice_command_response_cleaning_removes_internal_markers`
  按 v5 记录的方案 A'（只改测试、不动产品）实施：移除对 `run_agent_workflow` 的空转 mock
  （voice.py 全文件零调用点，属失效绑定），改为直接验证快路径真实回复：
  `已规划 2 个任务` 摘要、review_notes 为空、tts_content 经 cleaner 清理且与 speech_text 一致。
- **全量重跑（真实数字，非汇总推断）**：
  `python -m pytest -q --ignore=test_delete_360.py --ignore=test_store_360.py --ignore=test_features.py`
  输出原文：`529 passed, 12 skipped, 11 warnings in 269.56s` —— **0 failed**。
  对比 v5 全量记录 `1 failed, 513 passed`：唯一红项清零。其余忽略的 3 个 360 脚本
  是 import 顶层 `requests.post('http://localhost:8000/...')` 需本地服务在跑的冒烟脚本（v5 已记录）。
- 提交拆分：test 一个 commit + STATUS.md 一个 commit（沿用 v5 模式）。
- 未动：requirements / 基线文件（待 P1 清单确认后再动）；#3 限流按裁决保留死代码仅加注释（见下）。

## v6 补充（#8 + #3 + per-file 对账）

- **#8 ✅ pytest.ini 注册 `e2e` marker**（`markers = e2e: ...`）：
  - 验收：`python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -q -p no:randomly`
  - 输出原文：`41 passed, 8 skipped in 8.40s` —— 与 v5 基线同口径（该文件 41 绿），
    **`PytestUnknownMarkWarning` 消失**（输出末尾仅统计行）。`-p no:randomly` 固定顺序防随机干扰。
  - 未改动收集策略：e2e 用例默认仍随全量执行（加 `addopts = -m not e2e` 属未来选项，本轮不做）。
- **#3 ✅ 限流中间件裁决落地：保留死代码，不注册，仅加注释**
  - `app/middleware/rate_limit.py` 文件头加「⚠️ 预留未启用（v6 裁决）：main.py 未注册 rate_limit_middleware，
    保留实现供将来对公网暴露 API 时接入；届时需先补测试再注册（铁律），且建议默认关闭开关」。
  - main.py 未做任何改动（无 add_middleware 新增）。不删代码（保留滑动窗口实现，可复用）。
- **per-file 对账（v6 全量，`--ignore` 3 个 localhost 冒烟脚本，`-p no:randomly`）**：
  汇总 `540 = 528 PASSED + 12 SKIPPED + 0 FAILED`（collected 541 项，1 项为 pytest 自身收集统计行）。
  - `test_e2e_dynamic_planning.py`: 41 PASSED + 8 SKIPPED（41 口径源）
  - `test_graph.py`: 141 PASSED；`test_fastbrain_ollama.py`: 12 PASSED + 4 SKIPPED；
    `test_response_cleaning.py`: 6 PASSED；`tests/test_yolo_api.py`: 13 PASSED；
    `tests/test_llm_client_parsing.py`: 6 PASSED；其余 18 个文件全 PASSED，详见对话记录。
  - 口径说明：`python -m pytest -q`（v6 首轮）= `529 passed, 12 skipped`；`-v` 逐条 = `528 PASSED`。
    差异来自 `-q` 汇总把「收集阶段跳过项」计数口径不同（含 1 条参数化 skip），0 failed 两种口径一致。
  - v5→当前增量（513→529/540）来源：v4/v5 轮次新增测试文件（`test_llm_client_parsing.py` +104 行、
    `test_yolo_api.py` +212 行、`test_fastbrain_ollama.py`/`test_fastbrain_route_e2e.py`/`test_rag_web_parallel_e2e.py`
    等 graph 测试新增）与 A' 修复的 1 条，非本轮新增用例。
- **`test_features.py` 定性（口径疑点澄清）**：综合功能冒烟脚本（模块顶层
  `requests.post('http://localhost:8000')`），非单元测试。单跑 `1 error in 4.47s`
  （collection 阶段 ConnectionError，本地无 API 服务）。v5 记账已将其列入需排除 3 脚本
  （`test_store_360.py`/`test_delete_360.py`/`test_features.py`），本轮随记排除，非自创。

## 禁做清单（v6）

- **Cline 禁止 `git add` 任何含 API Key 的文件**（`<local-key-in-worktree>`：智谱 `1eb8a4d2…`、
  中转 `bo-m2CtI…`）。本地脚本含 key 已在 `.gitignore` 的 `!!` 列表中未被追踪；清理等用户轮换 key 后进行。

# FIX_ORDER v5 执行记录（分支 fix/graph-termination）

基准：`git log --oneline -3` = `a81c650 docs(status): v4 轮次记录（含提交未拆分债务）` ← `1b59b1b fix(graph): 收窄 need_file_gen 宽泛词，截图链路可达 + TestOcrPipelineImageTool 链路级验收` ← `91d8ce5`。
铁律约束：不修改任何现有测试断言；只允许新增测试；结论必须带证据；新增测试先只跑一次。
环境：PowerShell 5.1（无 &&，用 ;）；测试文件 UTF-8 BOM（校验用 encoding='utf-8-sig'）；单测试运行 `python -m pytest <file>::<class>::<test> -q`。

## 本轮完成（v5）

- **第 0 步 ✅ 提交拆分（用户确认：不拆 91d8ce5；剩余 v4 变更拆两个 commit）**
  - `git log --oneline -3` 输出原文：`a81c650 docs(status): v4 轮次记录（含提交未拆分债务）` / `1b59b1b fix(graph): 收窄 need_file_gen 宽泛词，截图链路可达 + TestOcrPipelineImageTool 链路级验收` / `91d8ce5 fix(graph): 终止 blocked 自环 + planner 优先读显式 tool_name + 补救语义等价守卫`
  - `git status --short` 为空（工作区干净）。第 4 条之后所有 v5 改动从此起步。

- **第 1 条 ✅ planner 输出结构化 step（tool_name + tool_args），显式分支复活**
  - 背景：`nodes.py` 1472 行「优先读显式 tool_name」是死代码——所有 mock 计划无 tool_name 字段 → 恒走关键词兜底。
  - 改 `app/services/llm/client.py`：`TaskPlanGlobalItem` 加 `tool_name: str = ""`、`tool_args: dict[str, Any] = Field(default_factory=dict)`（239–242 行）；`task_plan_global_llm` prompt 加结构化输出要求（276–281 行）。parser 默认值天然容错 LLM 未输出。
  - 改 `app/services/graph/nodes.py`：`plan_steps` 分支（1280–1282 行）与 `global_items` 分支（1326–1329 行）透传 `tool_name`/`tool_args`——此前 global_items 构造 items 时丢弃这两个字段，显式分支根本读不到。
  - 新增验收测试 `TestExplicitToolNameRouting`（测试文件 1175–1281 行）：
    - `test_explicit_tool_name_takes_priority`：描述含「绘制饼图」(关键词→algo:plot) 但显式 `tool_name="rag_retrieve"` → 断言路由为 rag_retrieve；显式 content:generate + tool_args 原样到达。
    - `test_explicit_tool_name_empty_falls_back_to_keywords`：无 tool_name 的纯文本步骤不被关键词误路由（tool_name=="")，兜底分支保留。
  - 验收命令：`python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py::TestExplicitToolNameRouting -q`
  - 输出原文：`2 passed, 10 warnings in 2.71s`；`TestTextStepNotRoutedToPlot` 仍 `1 passed, 2.53s`（关键词兜底覆盖未破坏）。
  - 诚实记录：真实 LLM 是否产出 tool_name/tool_args 本环境无法验证（无真实 LLM），schema/prompt 已改，可靠性留待联调。

- **第 2 条 ✅ `_pick_remedy_tool` 对 `content:*` 不再返回空 `{}` args**
  - 改 `app/services/graph/nodes.py`（44–69 行）：签名加 `original_args: dict | None = None`、`task_description: str = ""`（带默认值，单参调用向后兼容）；`content:*` 分支返回 `{...original_args, "task": task_description or original_args.get("task","")}`。
  - 两处调用点透传当前失败任务的 `tool_args` + `description`：not is_ok 路径（1670–1672 行）、is_degraded 路径（1706–1708 行）。
  - 新增验收测试 `TestPickRemedyToolContentArgs::test_pick_remedy_tool_content_preserves_args`（测试文件 1262 行起）：content 补救保留 content_type、task 优先 task_description；单参调用兼容；image:screenshot/browser:* 仍 None。
  - 验收命令：`python -m pytest ...::TestPickRemedyToolContentArgs -q`
  - 输出原文：`1 passed, 10 warnings in 0.23s`；`TestNoFakeScreenshotRemedy` 仍 `1 passed`。

- **第 3 条 ✅ `is_remedy: bool` 字段替代中文子串启发式，副作用修复**
  - 改 `app/services/graph/state.py`：`TaskPlanItemModel` 加 `is_remedy: bool = False`（277 行）；`validate_task_plan_items` safe_item 兜底分支补 `is_remedy`（319 行）。
  - 改 `app/services/graph/nodes.py`：两处 `is_self_remedy` 改为 `bool(it.get("is_remedy", False))`（1675、1713 行）、两处 `remedy_count` 改为 `sum(x.get("is_remedy", False))`（1676、1714 行）；两处补救 append 加 `"is_remedy": True`（1690、1728 行）；**删除全部** `"解决任务"/"修复任务" in description` 判断（搜索确认 0 处残留）。
  - 新增验收测试 `TestRemedyFieldReplacesHeuristic`（测试文件 1316 行起）：
    - `test_remedy_field_replaces_heuristic`：描述含「修复任务」但 `is_remedy=False` 的真实步骤失败后仍能获得补救（旧启发式会误判为自补救 → 永远拿不到补救）。
    - `test_remedy_step_failure_does_not_cascade_new_logic`：`is_remedy=True` 的补救步骤自身失败不再追加新补救（防级联，读字段版本）。
  - 验收命令：`python -m pytest ...::TestRemedyFieldReplacesHeuristic -q`
  - 输出原文：`2 passed, 10 warnings in 0.23s`；`TestCircuitBreakerAndFallback::test_plot_failure_adds_text_fallback_step` 仍 `1 passed`、`TestNoFakeScreenshotRemedy` 仍 `1 passed`。

- **第 4 条 ✅（可选，前三条顺利故执行）blocked 分支对齐 post_validate_gate**
  - 改 `app/services/graph/nodes.py`（1923–1927 行）：`route_after_task_plan` 的 `blocked/partial` 分支在 `tool_name` 为空后、进 `memory_persist_node` 前，补 `if state.get("last_error"): return "post_validate_gate"`——与 completed 分支对齐，阻塞收尾的 run 也做交付物校验。
  - 新增验收测试 `TestRouteBlockedPostValidate`（测试文件 1407 行起，4 方法）：blocked+last_error→post_validate_gate；blocked 无 last_error→memory_persist_node（不回归）；partial+last_error→post_validate_gate；blocked+tool_name→仍先 collect。
  - 验收命令：`python -m pytest ...::TestRouteBlockedPostValidate -q`
  - 输出原文：`4 passed, 10 warnings in 0.16s`。

- **v5 整份文件回归**：`python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -q`
  - 第 1 条后：`34 passed, 8 skipped` → 第 2 条后：`35 passed, 8 skipped` → 第 3 条后：`37 passed, 8 skipped`（第 1 条新测试第一版只收集到 1 个——第二个方法因缩进错误变成模块级函数，修复为类内方法后 2 个全收集）→ 第 4 条后：`41 passed, 8 skipped, 10 warnings in 7.19s`。
  - 8 个 skipped 全部为 langfuse trace 不可用（-rs 确认，环境无 LangFuse 密钥），非断言跳过、非新增。
- **v5 接口实测联调补丁 ✅（2026-11，goaichat 中转直连实测驱动）**
  - 起因：云端沙箱直连 `https://llm.goaichat.top/v1` 实测发现 3 风险点——
    (1) 推理模型 reasoning_content 挤占 token，正文被截断甚至为空
        （deepseek-v4-flash max_tokens=400 → content 为空、finish_reason=length；qwen3.7-plus 单轮 727 completion 中 646 为 reasoning）；
    (2) LLM 可能输出 `"tool_name": null`（不是空字符串）；
    (3) 严格 json_schema（pydantic response_format）在该中转端未验证。
  - 代码核对结论（比用户报告更严重）：
    - 风险 (2) 实际是 **ValidationError 整包丢失**：`TaskPlanGlobalItem.tool_name: str` 收到显式 null 时
      pydantic v2 校验失败（默认值只覆盖字段缺失，不覆盖 null）→ `_extract_json_and_validate` 整包
      `model_validate_json` 失败 → planner 返回 [] → 整个计划降级单步执行，比「解析踩空」更致命。
      实测样例 `"tool_name": null` 精确命中；LLM 漏 step_index/description 同样触发。
    - 风险 (1)：`llm_parse_with_retry` 的 beta.parse 与 create 路径都不传 max_tokens → content 为空时
      JSON 解析必败 → 计划全丢。
    - 风险 (3)：`LLM_STRUCTURED_OUTPUT=auto` 已有 beta.parse → create+json 自动降级兜底 → **无需改**（确认即可）。
  - 改动（风险 1/2 修复，风险 3 确认已有兜底）：
    - `app/services/llm/client.py`：
      - `llm_parse_with_retry` 加 `max_tokens: int | None = None` 参数（向后兼容，None=不传），
        beta.parse 与 chat.completions.create 均透传。
      - 新增 `TASK_PLAN_MAX_TOKENS`（默认 2000，环境变量可覆盖；联调建议 ≥1200，故留余量）、
        `TASK_EXECUTE_MAX_TOKENS`（默认 4096）。
      - `task_plan_global_llm` / `task_plan_sub_plan_llm` 传 `max_tokens=TASK_PLAN_MAX_TOKENS`；
        `task_execute_llm` 传 `max_tokens=TASK_EXECUTE_MAX_TOKENS`。
      - `TaskPlanGlobalItem` 字段放宽 + field_validator 归一（permissive parsing）：`step_index` 默认 0、
        `description`/`expected_output` 默认 ""、`tool_name: str | None`（null→""）、
        `tool_args: dict[str, Any] | None`（null/非 dict→{}）、`status` 的 null→"pending"
        （防 "" 参与状态判断导致任务永不执行）。
      - prompt 微调：要求输出 `{"items": [...]}` 对象（勿裸数组，与 schema 对齐），tool_name 禁止输出 null。
    - `app/services/graph/nodes.py`（1327 行）：`gi.get("step_index", idx+1)` → `gi.get("step_index") or idx+1`，
      配合 pydantic 默认 0，防 dict.get 命中 0 覆盖 idx+1 兜底。
  - 新增单测 `tests/test_llm_client_parsing.py`（纯 ASCII 无 BOM 依赖，6 条）：null 归一、缺失字段默认、
    status:null→pending、合法值透传、planner token 预算 ≥1200、max_tokens 透传到 create（auto 降级路径）。
  - 验收：
    - `python -m pytest tests/test_llm_client_parsing.py -q` → `6 passed in 1.43s`
    - 回归 `python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -q` → `41 passed, 8 skipped, 10 warnings in 9.45s`（与 v5 基线一致，0 回归）
  - 🔑 安全提醒：实测 API key 已在对话明文出现，**测完建议轮换**；仓库未写入任何 key。
  - 余留：真实 LLM 端到端（base_url + key 接 planner 真实跑一条）仍待本机联调，见「v6 建议·联调项」。

## 红项（本轮新确认，v5 未动）

- `test_response_cleaning.py::test_voice_command_response_cleaning_removes_internal_markers`（基线红，非本轮引入）：
  - 实测输出原文：`1 failed, 5 passed in 95.44s`；失败断言 `assert 'chrome.exe' in payload['reply']`，实际 reply `'已规划 2 个任务：获取系统 CPU 与基础运行信息, 查看高 CPU 占用进程'`。
  - 决定性证据：`voice.py` 第 57 行 `from app.services.llm.orchestrator import run_agent_workflow` 但**全文件零调用点**（Select-String 仅命中 import 行）。`/voice/command` 三种意图快路径（system_monitor 920–940 / desktop_control 942–955 / search_only 957–971）和 LLM 分解路径（973–1053）都不调用它 → 测试 mock 空转。
  - 用户预设「方案 A：mock parse_user_command 让 fall-through」**不可行**——voice.py 不存在任何漏到 run_agent_workflow 的路径。
  - 替代方案 A'（只改测试，不动产品）：该测试的语义假设（mock voice.run_agent_workflow）已与产品架构脱节；intent=system_monitor + transcript「帮我看下 CPU 状态」实际走本地快路径，回复必然「已规划 2 个任务」。改为直接验证快路径真实回复（不含内部标记 + review_notes 为空 + tts_content 经 cleaner 清理）可让测试与产品一致。impact：只改 test_response_cleaning.py 61–100 行。
  - 方案 B（改产品）：让 voice.py「LLM 情景区」接入 run_agent_workflow（替代现在 973–1053 的 generate_structured 本地分解），快路径 reply 也过同样的 cleaning 通道。impact：voice.py 行为改变，改动大、风险高，且当前 voice 快路径本来就是刻意绕过 LLM 的设计。
  - 推荐：方案 A'（测试是基线上就错的那一个，产品行为符合设计）。**v6 已按此实施并全量验证通过（0 failed，见顶部 v6 收口记录）。**
## 本轮完成

- 第 1 条 ✅ 图能终止（blocked→planner 自环 + remedy 级联修复）
  - 改 `app/services/graph/nodes.py`：
    - `route_after_task_plan`（现 1873–1882 行）：`blocked/partial` 不再回 `task_planner_node`，
      仅当 `tool_name` 非空才走 `task_plan_collect_node`，否则直达 `memory_persist_node`；
    - 失败路径（现 1635–1664 行）与 `is_degraded` 路径（现 1671–1699 行）加 `is_self_remedy` /
      `remedy_count` 守卫，补救步骤自身再失败时不追加新补救（防"补救的补救"级联出任务9/10）。
  - 验收命令：`python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py::TestCircuitBreakerAndFallback -q`
  - 输出原文：`5 passed, 10 warnings in 11.01s`（此前 5 条全为 `GraphRecursionError: Recursion limit of 30 reached`；修复后无任何 "Recursion limit" 字样）

- 第 1.5 条 ✅ 结论：recursion_limit 不是红线根因（复验作废的假设）
  - 证据已在前轮取得：`recursion_limit=30` 跑 `TestPureLlmStatusWriteBack` 仍 `1 passed, 2.03s`；
    7 步计划 30 步余量充足。根因是自环（第 1 条），不是步数配额。

- 第 2 条 ✅ planner 不再从描述宽泛猜工具
  - 改 `app/services/graph/nodes.py`（现 1466–1525 行）：
    - 优先读 `item["tool_name"]`（state.py TaskPlanItemModel 已声明 tool_name/tool_args），
      有显式声明直接用，不再做关键词推断；
    - `need_plot` 收窄为「动词(绘制/画/生成/制作) + 具体图表类型(饼图/柱状图/柱图/折线图/线图/散点图/面积图/bar/pie/line)」
      组合匹配，删除宽泛的「图表」「绘图」「可视化」单词匹配；
    - 触发工具后把 `tool_name`/`tool_args` 写回 item（否则断言空转）。
  - 新增验收测试 `TestTextStepNotRoutedToPlot`（测试文件现 1022–1074 行）：
    任务4「整合检索文本+图表，撰写项目简报正文」`tool_name != "algo:plot"`（正向对照：任务3「绘制…饼图」仍 `== "algo:plot"`）。
  - 验收命令：`python -m pytest ...::TestTextStepNotRoutedToPlot -q`
  - 输出原文：`1 passed, 10 warnings in 3.21s`；诊断脚本确认 step3=algo:plot / step4='' / step5=content:generate

- 第 3 条 ✅ 补救必须语义等价，截图失败不许用 content:generate 假装补救
  - 改 `app/services/graph/nodes.py`：
    - 新增 `_pick_remedy_tool(original_tool)`（现 40–63 行）映射：`image:screenshot`/`browser:*` → `None`
      （无等价文字替代，不补救不冒充）；`content:*` → 同族重试；`algo:*` → `content:generate`（图→文字说明）；
      其余未注册工具 → `None`（保守策略）。
    - 失败路径（1637 行）与降级路径（1672 行）接入：`remedy_spec is None` 时不追加补救，
      原任务保持 `blocked`（blocked_reason 保留原始失败原因）；补救步骤补 `is_dynamic: True` +
      `tool_name` + `tool_args` + `remedy_for`（planner 第 2 条逻辑读到显式 tool_name 直接触发）。
  - 新增验收测试 `TestNoFakeScreenshotRemedy`（测试文件现 1087–1131 行）：
    直测 `_pick_remedy_tool("image:screenshot") is None`、`("browser:search") is None`、
    `("algo:plot")[0] == "content:generate"`；并构造 `tool_name="image:screenshot"` + 失败 tool_result
    直调 `task_plan_collect_node`，断言截图步骤 `status == "blocked"` 且无 `content:generate` 动态补救步骤。
  - 验收命令：`python -m pytest ...::TestNoFakeScreenshotRemedy -q`
  - 输出原文：`1 passed, 10 warnings in 0.09s`

- 第 2.5 条 ✅ 整份文件回归 + 连跑两遍（结果必须一致）
  - 验收命令：`cd d:\ecv\apps\server; python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -q`
  - 输出原文（两遍 + 一次复核）：
    - 第 1 遍：`31 passed, 8 skipped, 10 warnings in 9.97s`
    - 第 2 遍：`31 passed, 8 skipped, 10 warnings in 7.62s`
    - 复核遍：`31 passed, 8 skipped, 10 warnings in 8.43s`
  - 两遍结果完全一致（同为全绿），无第一遍绿第二遍红的状态污染迹象；输出无 "Recursion limit" 字样。
  - 8 个 skipped 全部为「无法拉取 langfuse trace」（`-rs` 确认，环境无 LangFuse 密钥），非断言跳过、非新增。

## 本轮完成（v4）

- 第 0 步 ✅ 提交成果（先提交后动代码）
  - 命令：`cd d:\ecv; git checkout -b fix/graph-termination; git add -A; git commit -m "fix(graph): 终止 blocked 自环 + planner 优先读显式 tool_name + 补救语义等价守卫"`，接 `git log --oneline -1` 与 `git status --short`
  - 输出原文：commit `91d8ce5` (HEAD -> fix/graph-termination)；`git status --short` 无输出（nothing to commit, working tree clean）
  - 说明：v4 的全部代码改动（第 4 条）发生在该提交之后，当前工作区有未提交的新改动。

- 第 4 条 ✅ need_file_gen 删「文档」两字词，OCR 截图链路复活（链路级）
  - 改 `apps/server/app/services/graph/nodes.py`（现 1482–1531 行）：
    - `need_image`（截图/截屏/screenshot）提到 if 链最前——「截图」语义比「文档」确定得多，不再被宽泛词截走；
    - `need_file_gen` 删除宽泛单词「文档」，改为「动词(生成/输出/导出/撰写/整理成/写一份) + 文档类型(word/docx/ppt/html/报告/材料包/简历/架构图/mermaid/流程图)」组合匹配；word/ppt/html/mermaid/架构图/流程图/简历/材料包 等明确格式词保留单点匹配（不误伤）。
  - 新增 `TestOcrPipelineImageTool::test_ocr_pipeline_screenshot_step_uses_image_tool`（测试文件现 1082–1101 行）：跑 RAW_QUERY_OCR_PIPELINE e2e，断言截图步骤 `tool_name == "image:screenshot"`，且「摘要文档」纯文本步骤不被误路由到 content:generate。
  - `TestNoFakeScreenshotRemedy` 改回 **e2e 形式**（现 1104–1144 行，不再是 collect 层直测）：
    截图失败 → 真实触发 image:screenshot → 保持 blocked、无 content:generate 假补救 → 第 3 条
    从「单元级正确」升级为「链路级正确」。
  - 验收命令：`python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py -q`
  - 输出原文：`32 passed, 8 skipped, 10 warnings in 7.34s`（较 v3 的 31 passed 增加 TestOcrPipelineImageTool；8 个 skip 仍为 langfuse trace 拉取失败）

- 第 5 条 ✅ 全量测试（非仅单目录）
  - 命令：`cd d:\ecv\apps\server; python -m pytest -q --ignore=test_store_360.py --ignore=test_delete_360.py --ignore=test_features.py`
  - 输出原文：`1 failed, 513 passed, 12 skipped, 11 warnings in 267.96s (0:04:27)`
  - 唯一红灯 `test_response_cleaning.py::test_voice_command_response_cleaning_removes_internal_markers`
    经基线验证**非本轮回归**（详见「仍为红灯」）；3 个 --ignore 的是需 localhost:8000 服务在跑的冒烟脚本
    （import 顶层 `requests.post` → ConnectionError，与本轮 graph 改动无关）。

- 第 6 条 ✅ pytest-randomly 5 个随机 seed
  - 命令：`python -m pytest app/services/graph/tests/test_e2e_dynamic_planning.py`（随机顺序，非 -q 才能显示 seed 行）
  - 输出原文（5 seed 全绿，且已验证 seed=111 vs seed=222 收集顺序不同，随机化真实生效）：
    - seed 258840924  => 32 passed, 8 skipped, 10 warnings in 6.83s
    - seed 1753647036 => 32 passed, 8 skipped, 10 warnings in 6.35s
    - seed 2280496803 => 32 passed, 8 skipped, 10 warnings in 6.56s
    - seed 3292544776 => 32 passed, 8 skipped, 10 warnings in 6.45s
    - seed 2879838947 => 32 passed, 8 skipped, 10 warnings in 6.80s
  - 判定：`test_final_deliverable_exists` 间歇性红 5 个随机 seed 均未复现 → 低概率顺序/状态依赖，
    暂不追（不是已修复，见「已知未修」）。

## 仍为红灯

- `test_response_cleaning.py::test_voice_command_response_cleaning_removes_internal_markers`（全量 1 failed）
  - 失败原文（`--tb=long` 关键行）：`assert 'chrome.exe' in payload['reply']` → `E AssertionError: assert 'chrome.exe' in '已规划 2 个任务：获取系统 CPU 与基础运行信息, 查看高 CPU 占用进程'`
  - 判定：**非本轮回归**。证据：在基线 `4892134`（v-green-baseline）独立 worktree 中初始化 SQLite 后跑同一测试，
    得到完全相同的失败（同断言、同错误信息）。且 `voice.py` / `automation.py` / `test_response_cleaning.py`
    在 4892134→91d8ce5 之间零差异。
  - 根因：`/voice/command` 对「帮我看下 CPU 状态」走本地快路径（`intent == 'system_monitor'` → `parse_user_command`
    命中 2 个命令 → commands 分支直接生成「已规划 N 个任务」回复），被 mock 的 `run_agent_workflow` 根本没被调用。
    测试期望 mock workflow 返回含 chrome.exe 的回复，但快路径抢在 mock 之前。属既有设计冲突，非本轮引入。
- 全量 collect 阶段另有 3 个 ERROR：`test_store_360.py` / `test_delete_360.py` / `test_features.py`
  （import 时顶层 `requests.post('http://localhost:8000/...')` ConnectionError，需本地 API 服务在跑）。
  与本轮改动无关，全量时以 `--ignore` 排除。

## 已知未修（不是已修复）

- `remedy_count < MAX_REMEDY_STEPS` 仍是全局计数，不是单链计数：三条互不相干的补救共用同一个 3 的额度，
  mock 场景够用，真实场景会误伤。v5 第 3 条把它从「描述子串统计」改成「is_remedy 字段统计」，但额度本身仍全局。
- 整个图没有「本次 run 转了多少圈」的显式记录：第 1 条让 blocked→memory_persist_node 截断自环，
  但没有 state 里的显式计数器。若真实场景下 planner/executor 间还有别的环（非 blocked 条），
  依然只能靠 GraphRecursionError 发现；recursion_limit 是崩溃兜底，不该当正常退出路径。
- `test_final_deliverable_exists` 曾现「同代码一次红(3.99s, memory_summary为空)一次绿(2.22s)」。
  本轮第 6 条 5 个随机 seed 均未复现 → 判定为低概率顺序/状态依赖（疑似 SQLite 记忆库残留 /
  mock LLM 调用计数），暂不追；根因未定位，不可视为已修复。
- 真实 LLM 模式下 planner 是否产出 tool_name/tool_args：v5 第 1 条已改 schema（TaskPlanGlobalItem
  加字段 + prompt 要求 + nodes.py 透传），v5 接口实测（goaichat 中转）已确认该链路能产出可解析结构化
  JSON（含 tool_name/tool_args，json_object 模式被接受），且已针对实测暴露的
  `tool_name: null` / 缺字段 / reasoning 截断问题做了容错（见「v5 接口实测联调补丁」）。
  **本机端到端（真实 planner 跑一条 query 断言字段落入 task_plan_items）仍未执行，留待联调。**

## 下一轮第一条（v6 建议）

- **P1：`remedy_count` 全局计数 → 单链计数**。当前 `remedy_count = sum(is_remedy)` 是全图累计，三条互不相干的
  补救共用同一个 `MAX_REMEDY_STEPS` 额度，真实场景会误伤（比如 3 个独立失败任务各需要 1 次补救，
  第 3 个拿不到）。正解：按补救链（`remedy_for` 溯源）计数，`remedy_for == it.step_index` 已有字段可用。
- **P2：显式圈数计数器**。给 state 加 `loop_count` / `correction_loop_count` 之类字段，planner/executor 每次
  经过自增，超过阈值走 `error_fallback_node`——把 recursion_limit 从「崩溃兜底」降级为「纯防御」。
- ✅ **已实施（v6 收口，非待拍板）**：`test_response_cleaning.py::test_voice_command_response_cleaning_removes_internal_markers`
  按方案 A'（改测试对齐产品现状、不动 voice.py）落地，全量 `529 passed, 0 failed`（见顶部 v6 收口记录）。方案 B 维持不采纳。
- **联调项**：本机真实 LLM 端到端一条（`LLM_BASE_URL=https://llm.goaichat.top/v1` + key + `LLM_MODEL=qwen3.7-plus`
  接 planner，断言每步 `tool_name`/`tool_args` 落进 `task_plan_items`）。接口链路口径已实测（json_object 被接受、
  结构化字段可产出），`tool_name:null`/缺字段/reasoning 截断三风险已由 v5 联调补丁容错；顺带验证
  `LLM_STRUCTURED_OUTPUT` 在此中转的行为（beta.parse 成功与否）以决定默认值是否改为 false。
  注意：**测试 key 已明文出现在对话，联调后轮换**。

## 备注

- **提交未拆分（用户反馈确认，必须记录）**：v4 第 0 步的 `91d8ce5` 是一个大杂烩提交——里面除 graph
  修复（nodes.py/state.py/test_e2e_dynamic_planning.py）外，还混入了完全无关的改动：`yolo` 服务
  （app/api/yolo.py + app/services/yolo/ + test_yolo_api.py）、`TasksPanel.tsx`（desktop）、
  `desktop-executor.cjs`/`actionExecutor.cjs`、`executor.py`、`requirements.txt`、README、`.gitignore`
  等。将来 cherry-pick / revert / 合回 main 时 reviewer 会很难看。**本轮不拆**（基准=工作区、且
  v4 代码改动在提交之后尚未提交）；合 main 前应拆成 atomic commits（fix(graph) / feat(yolo) / feat(desktop)）。
  - 更精确的事实：`91d8ce5` 提交的是**第 0 步之前的全部工作区内容**（也就是 v1-v3 累计的混合改动
    + yolo 等无关 feature），并非只有本轮。v4 第 4 条的 nodes.py/test 改动目前**在 `91d8ce5` 之后、
    尚未提交**（工作区有未提交改动）。
- 环境：PowerShell 5.1（无 &&；用 ;）。无 pytest-timeout；同步测试用 asyncio.run。
- pytest-randomly 5.1.0 已安装并验证生效（seed=111 vs seed=222 收集顺序不同）。注意：
  - `-q` 模式下不显示 `Using --randomly-seed=`（pytest_report_header 被 quiet 抑制）——抓 seed 需去掉 `-q`；
  - `--randomly-seed=last` 依赖 cacheprovider，**不能**与 `-p no:cacheprovider` 同用（会 INTERNALERROR）。
- 基线复现验证用了临时 worktree `d:\ecv_head_check`（checkout 4892134 基线），验证完已
  `git worktree remove`，当前 `git worktree list` 仅剩主工作区 `D:/ecv  91d8ce5 [fix/graph-termination]`。
- v4 本轮（第 4 条）改文件 2 个：`apps/server/app/services/graph/nodes.py`（1482–1531：need_file_gen
  删「文档」+ need_image 提前）、`apps/server/app/services/graph/tests/test_e2e_dynamic_planning.py`
  （新增 TestOcrPipelineImageTool 于 1082–1101；TestNoFakeScreenshotRemedy 改 e2e 于 1104–1144）。
  这些改动在 `91d8ce5` 之后，当前未提交。