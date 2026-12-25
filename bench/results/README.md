# bench/results 索引

离线 bench 结果目录（`<日期>-<标签>/`，固定形状：`report.md` / `turns.csv` / `summary.json`）与真实 API 双臂评估结果（`<日期>-real-api*/<model>.json` + `.log`）都放在这里。

## 真实 API 迭代记录

| 目录 | 方案 | 状态 / 说明 |
|---|---|---|
| `2026-12-23-real-api/` | v1：索引 + 每轮按需 `mem_fetch` 取回原文 | 已废弃；工具往返放大调用次数与输入 |
| `2026-12-24-real-api/` | v2：全量摘要投影 append-only | 历史记录；原 1214 归因结论已撤回 |
| `2026-12-24-real-api-v3/` | v3：ctx 全文渲染即上下文 | 历史记录 |
| `2026-12-24-real-api-v4/` | v4：索引 + 最近 2 轮原文 + fetch 上限 2 | 历史记录；脚本每轮重建 messages 使缓存命中率失真 |
| `2026-12-24-real-api-v5/` | v5a：摘要放 assistant 角色 | 作废；模型模仿摘要格式、不写代码 |
| `2026-12-24-real-api-v5b/` | v5b：同模型子代理摘要 + 历史全 user 角色；报告见 `bench/REAL-API-REPORT.md` | 历史迭代记录 |
| `2026-12-24-real-api-v6ast/` | v6-AST（`max_tokens=4000`）：本地确定性 C++ 结构摘要 | 历史记录；存在长度截断，另有 `verify/` 1214 编译与运行观察记录 |
| `2026-12-25-real-api-v6ast/` | v6-AST（`max_tokens=32768`，无输出截断） | **现行**；报告见 `bench/REAL-API-AST-REPORT.md` |

较早的离线复测与实时评估见 `2026-12-23-conclusion/`、`2026-12-23-fresh/` 及 `bench/CONCLUSION.md`、`bench/TEST-REPORT.md`。
