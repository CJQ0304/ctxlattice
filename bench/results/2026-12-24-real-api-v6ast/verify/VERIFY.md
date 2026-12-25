# 1214 最终代码编译与运行观察记录（v6-AST）

**时间**：2026-12-24 21:13–21:24（北京时间）
**目的**：记录 v6-AST 两臂在 20 轮后的最终完整代码经 g++ 编译与基础流程运行时的观察结果；本文只记录现象与根因，不作通过性判定。

## 1. 取最终完整代码

v6-AST 原始 20 轮回复是增量片段，没有可直接编译的最终文件；因此从保存的对话状态再请求一次「输出当前最终版本的完整可编译代码」（同一上下文格式，A 臂=全历史原文；B 臂=20 轮需求+归档摘要）：

| 臂 | 输入 tokens（缓存） | 输出 tokens | finish | 费用(元) | 文件 |
|---|---:|---:|---|---:|---|
| A | 35,815（35,328 缓存） | 7,532 | stop | 0.0626 | `verify/build/1214_A/dist_sys.cpp`（24,829 字符）+ `Makefile` |
| B | 16,267（16,256 缓存） | 9,105 | stop | 0.0735 | `verify/build/1214_B/dist_sys.cpp`（29,398 字符）+ `Makefile` |

- B 首次用 `max_tokens=8192` 生成被截断（8,192，0.0685 元；随后续写 1,329 token/0.0125 元但接缝处字符串断开，弃用）；改用 `max_tokens=16384` 重取得到完整一版（上表数字）。
- 原始调用记录：`final_code_1214.json`（A 与 B-8k）、`final_code_1214_big.json`（B-16k 完整版）。

## 2. 编译（WSL Ubuntu 22.04 / g++ 15.2.0）

```bash
g++ -std=c++17 -O2 -pthread dist_sys.cpp -o dist_sys
```

| 臂 | 退出码 | 警告/错误 | 可执行文件 |
|---|---:|---|---|
| A | 0 | 0 警告 0 错误 | `1214_A/dist_sys`（121,240 B） |
| B | 0 | 0 警告 0 错误 | `1214_B/dist_sys`（142,192 B） |

两臂**都能通过编译**（B 在 16k 重生成版上零警告；被弃用的 8k 截断版不参与结论）。

## 3. 基础流程运行记录（脚本 `verify/smoke2.sh`，所有客户端都套 `timeout`）

### 1214 A

命令：`./dist_sys coord 2` + `./dist_sys worker 1` + `./dist_sys worker 2`；然后
`client query t0`、`client submit "payload5"`、`client list`。

| 动作 | 结果 |
|---|---|
| 启动/注册/心跳 | OK：两个 worker 注册成功，coordinator 每秒打印在线成员 |
| `client submit "payload5"` | **OK**：`submitted task_id=c3, waiting...` → `task c3 state=DONE result=len=8`（耗时约 0.1s） |
| 预置任务 t0/t1（`sleep 200`/`sleep 350`） | **失败**：coordinator 日志有 `TASK req=1 id=t0 -> worker-1`，但 worker 从未执行/回传；任务一直 RUNNING。worker 死亡后 requeue，最终 `task t0 FAILED after 4 attempts`（连带 t1） |
| `client list` | **失败**：`timeout 2` 返回 124（**死循环挂起**、跑满 CPU）；超时前只来得及打印 1 条结果 |
| `client query t0` | 无输出（RUNNING 状态的结果字段为空，`QUERY_RESULT` 只有 2 个字段，客户端要求 ≥3 字段→不打印） |

**根因（代码级）**：
1. 预置任务命令带空格 `"sleep 200"`：协议用空格分隔字段，`encode` 后为 `TASK <rid> t0 sleep 200`，worker `decode` 成 3 个 fields；worker 只接受 `m.fields.size() == 2` 的 TASK → 被丢进 `unknown_type` 分支。`client submit "payload5"` 因无空格（2 fields）而能跑通。
2. `recv_line` 对端关闭返回空串 → `decode("")` 把 `type` 设为 `"BAD"`（不是空）；`client list` 循环只判断 `r.type.empty()` 退出 → 连接关闭后对 EOF 无限 `recv` → 100% CPU 死循环。
3. `client query t0` 的 `QUERY_RESULT` 只编码了 `{id, state}`（result 为空被 `encode` 拼成尾随空格丢弃），客户端要求 `fields.size() >= 3` 才打印。

### 1214 B（AST 摘要重建的版本）

命令：`./dist_sys coordinator 19000 100` + `worker 19000 w1 19101` + `worker 19000 w2 19102`；然后
`client 19000 payload-5 --wait`、`client 19000 payload-3 --wait`。

| 动作 | 结果 |
|---|---|
| 启动/注册/派发 100 个预置任务 | OK：w1/w2 注册、任务执行并回传、coordinator 在 `all_done` 后正常 shutdown，两个 worker 正常 exit |
| 提交 `payload-5 --wait` | 返回 `submitted task_id=101` → `result task_id=101 val=ok:payload-10:100`（**值错**） |
| 提交 `payload-3 --wait` | 返回 `submitted task_id=102` → `result task_id=102 val=ok:payload-5:25`（**值错**） |
| coordinator 日志 | 所有结果都记到 `task=100`：`result task=100 val=ok:payload-5:25`、`... payload-6:36`、…、`result task=101 val=ok:payload-10:100` |

**根因（代码级）**：每个 `Task` 自带 `req_id` 且初始为 0，派发时 `rid = ++it->second.req_id` → **每个任务的第一次派发都用 `rid=1`**；coordinator 用全局 `std::map<long long,int> req_to_task` 以 `rid` 为键，所有任务的 `rid=1` 互相覆盖，最终指向最后派发的任务（task 100）。结果回传 `RESULT rid=1` 被归给错误任务，客户端拿到的值张冠李戴。

## 4. 汇总（按运行观察项）

| 检查 | 1214 A（全历史） | 1214 B（AST 摘要记忆） |
|---|---|---|
| 编译（g++ -std=c++17 -O2 -pthread） | ✅ 0 错 0 警 | ✅ 0 错 0 警 |
| 启动/注册/心跳 | ✅ | ✅ |
| 基本任务提交-回传 | ⚠️ 单 token 命令能跑；带空格命令（预置 sleep 任务）全部不执行 | ⚠️ 链路能跑通但**结果归属全部错位**，客户端拿到别的任务的值 |
| 查询/列表 | ❌ `list` 死循环；`query` 对无结果任务无输出 | 未提供 query/list 角色（不在其 CLI 中） |
| 运行观察 | 见上：协议字段与 EOF 处理存在异常 | 见上：req_id 归属存在异常 |

- 上述记录只描述该次生成的代码在本次运行中的具体现象；功能正确性与两臂等价性需以专门的功能验证为准，不在本文判定范围内。
- 观察到的异常集中在协议分字段与 req_id 作用域等具体实现点（A 臂全历史同样出现 `sleep 200` 空格分字段、`client list` EOF 忙等；B 臂为每任务 `req_id` 从 0 起导致 `req_to_task` 覆盖）。
- 说明：A 臂的 `client list` 死循环会让 `timeout` 的 SIGTERM 生效（rc=124）；B 臂无 `list` 子命令。

## 5. 复现

```bash
# 取最终完整代码（A / B）
CTX_API_KEY=... python bench/final_code_verify.py \
  --result bench/results/2026-12-24-real-api-v6ast/deepseek-v4.1-flash-1214.json \
  --arms A,B --max-tokens 8192 \
  --out bench/results/2026-12-24-real-api-v6ast/verify/final_code_1214.json
# B 用 16384 重取完整版（避免截断）
CTX_API_KEY=... python bench/final_code_verify.py \
  --result bench/results/2026-12-24-real-api-v6ast/deepseek-v4.1-flash-1214.json \
  --arms B --max-tokens 16384 \
  --out bench/results/2026-12-24-real-api-v6ast/verify/final_code_1214_big.json
# 提取代码块 → 编译 → 跑 verify/smoke2.sh
```
