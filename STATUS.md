# ECV 修复状态（FIX_ORDER v3 执行记录）

基准：当前工作区（非 HEAD）。本轮从 v2 第 1 条续做，至 v3 第 3、2.5 条全部完成。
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

## 仍为红灯

- 无。整份测试文件 31 passed / 8 skipped（全部可运行用例绿）。

## 已知未修（不是已修复）

- `is_self_remedy` 用中文子串 `"解决任务"/"修复任务" in description` 判断，是脆弱启发式。
  副作用：任何描述里恰好含「修复任务」的真实计划步骤会被误判为补救步骤，永远拿不到补救。
  正解：item 加显式 `is_remedy: bool` 字段，planner 追加补救时打标，判断时读字段。本轮未动。
- `blocked` 分支直接去 `memory_persist_node`，跳过了 `post_validate_gate`（completed 分支有
  `if state.get("last_error"): return "post_validate_gate"`，blocked 分支没有）。阻塞收尾的 run
  不做交付物校验。当前无测试覆盖，设计缺口。
- `remedy_count < MAX_REMEDY_STEPS` 是全局计数（按 "解决任务/修复任务" 描述统计），不是单链计数。
  三条互不相干的补救共用同一个 3 的额度，mock 场景够用，真实场景会误伤。
- `test_final_deliverable_exists` 曾现「同代码一次红(3.99s, memory_summary为空)一次绿(2.22s)」，
  与本轮改动无因果（红时 nodes.py 仍是 HEAD 版）。疑似 SQLite 记忆库残留 / mock LLM 调用计数等
  顺序或状态依赖。本轮第 2.5 条连跑三遍均绿（未复现），但根因未定位，不可视为已修复。
- 既有推理遗留：`need_file_gen` 宽泛词含「文档」，`任务1「截图本地项目文档」`会因描述含"文档"
  被抢先路由到 `content:generate`，根本到不了 `image:screenshot`（第 3 条验收即因此改为直测
  collect 决策层）。该宽泛词误路由是 HEAD 旧行为，本轮未修，待规划为独立条目。

## 下一轮第一条

- 给 `TaskPlanItemModel` 增加 `is_remedy: bool = False` 字段；`_pick_remedy_tool` 返回非 None 时
  追加的补救步骤置 `is_remedy=True`；`is_self_remedy` 判断改为读字段（删除中文子串启发式），
  并补充测试：描述含「修复任务」字样的真实任务不被误判为补救、仍然有资格获得补救。

## 备注

- 环境：PowerShell 5.1（无 &&；用 ;）。无 pytest-timeout；同步测试用 asyncio.run。
- `git stash list` 当前为空：mixed-wip-20261116 条目已在上轮 saved/popped cleanly 后不复存在，
  本轮未对其做任何 pop/drop 操作（符合"留着当存档"约束）。nodes.py 本轮修改基线=工作区混合态。
- 本轮修改文件仅 2 个：`apps/server/app/services/graph/nodes.py`、
  `apps/server/app/services/graph/tests/test_e2e_dynamic_planning.py`（追加 3 个测试类）。