# ECV 修复状态（FIX_ORDER v4 执行记录）

基准：当前工作区（非 HEAD）。v4 从提交工作区起步，完成第 0/4/5/6 条。
铁律约束：不修改任何现有测试断言；只允许新增测试；结论必须带证据。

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

- `_pick_remedy_tool` 对 `content:*` 返回 `(original_tool, {})`——空 args：补救步骤拿 `{}` 去调
  `content:generate`，没有 task、没有 content_type，要么生成垃圾要么直接失败。应把原始 tool_args
  传进来，或至少塞一个基于原任务的 task 描述。当前无测试覆盖该路径（第 3 条测试只覆盖
  `image:screenshot`→None、`browser:*`→None、`algo:*`→content:generate）。
- 第 2 条「显式 tool_name」分支从未被执行过：所有 mock 计划（`_make_global_plan_qinghai()` 等）里
  根本没有 `tool_name` 字段 → `explicit_tool_name` 恒为空 → 永远走 else 的关键词兜底。真实 LLM 模式下
  planner 是否产出 tool_name 取决于 prompt / structured output schema，无人验证过。若 schema 没这字段，
  第 2 条只做了一半。需第 7 条：让 planner LLM 输出结构化 step（每 step 带 tool_name + tool_args）。
- `is_self_remedy` 用中文子串 `"解决任务"/"修复任务" in description` 判断，是脆弱启发式。
  副作用：任何描述里恰好含「修复任务」的真实计划步骤会被误判为补救步骤，永远拿不到补救。
  正解：item 加显式 `is_remedy: bool` 字段，planner 追加补救时打标，判断时读字段。本轮未动。
- `blocked` 分支直接去 `memory_persist_node`，跳过了 `post_validate_gate`（completed 分支有
  `if state.get("last_error"): return "post_validate_gate"`，blocked 分支没有）。阻塞收尾的 run
  不做交付物校验。当前无测试覆盖，设计缺口。
- `remedy_count < MAX_REMEDY_STEPS` 是全局计数（按 "解决任务/修复任务" 描述统计），不是单链计数。
  三条互不相干的补救共用同一个 3 的额度，mock 场景够用，真实场景会误伤。
- 整个图没有「本次 run 转了多少圈」的显式记录：第 1 条让 blocked→memory_persist_node 截断自环，
  但没有 state 里的显式计数器。若真实场景下 planner/executor 间还有别的环（非 blocked 条），
  依然只能靠 GraphRecursionError 发现；recursion_limit 是崩溃兜底，不该当正常退出路径。
- `test_final_deliverable_exists` 曾现「同代码一次红(3.99s, memory_summary为空)一次绿(2.22s)」。
  本轮第 6 条 5 个随机 seed 均未复现 → 判定为低概率顺序/状态依赖（疑似 SQLite 记忆库残留 /
  mock LLM 调用计数），暂不追；根因未定位，不可视为已修复。

## 下一轮第一条（v5 建议，按用户反馈选 B：进取路线）

- **P0：让 planner 的 LLM 输出结构化 step（每 step 带 `tool_name` + `tool_args`），兑现第 2 条
  「优先读显式 tool_name」**——否则 `if explicit_tool_name:` 永远是死代码（mock 计划里没有这字段，
  真实 LLM 是否产出完全未知）。参照 LangGraph Plan-and-Execute：planner 输出结构化计划，executor
  直接消费 tool_name/tool_args，不再依赖中文关键词字符串包含推断。
  - 顺带修 `_pick_remedy_tool` 对 `content:*` 返回空 `{}` args 的问题：透传原始 tool_args 或
    塞一个基于原任务的 task 描述。
- **P1（独立小改动）：** `TaskPlanItemModel` 增加 `is_remedy: bool = False` 字段；`_pick_remedy_tool`
  追加的补救步骤置 `is_remedy=True`；`is_self_remedy` 判断改为读字段（删除中文子串启发式），
  并补充测试：描述含「修复任务」字样的真实任务不被误判为补救、仍然有资格获得补救。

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