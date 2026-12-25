# ctxlattice

**给对话里的约定一个可反复读写、还能被程序校验的持久形态 —— 并且接管上下文装配，而不是让历史一直堆在窗口里。**

这是 [context-lattice](https://github.com/CJQ0304/context-lattice) 技能包的 **C1 形态 SDK**：
技能包是「模型每轮自己去读库」，这里是「库直接产出 provider 可发送的 payload」。

```
传统做法：[ system ][ 第1轮 ][ 第2轮 ] … [ 第N轮 ][ 本轮 ]     ← 每轮整包重发，线性增长
ctxlattice：[ S ][ F 冻结块 ][ R 边界内原文 ][ U 本轮 ]         ← 由存储装配，两次压缩之间只追加
```

## 它解决什么

上下文管理的默认做法是把全部历史每轮重发一遍。代价随轮数线性增长，而其中大部分内容在绝大多数轮次里根本用不上。

`ctxlattice` 把对话拆成三层键树（事物 → 目的 → 要求）存起来，装配时只放三样东西：
- **S** 静态系统提示（会话内不变）
- **F** 冻结记忆块（钉住项 / 约束 / 改口轨迹 / 骨架索引 / 相关子树 / 事件节点指针）
- **R** 自上次压缩边界起累积的原文轮次

然后 **只在本轮用户消息尾部追加**。两次压缩之间请求是纯追加的，所以 provider 的 prefix cache 能命中。

## 三条设计红线

| # | 红线 | 为什么 |
|---|---|---|
| **I1** | 非边界轮的 payload 必须以上一轮为**字节前缀** | 一旦每轮重写，缓存全失效，省下的 token 钱不够赔缓存损失，而且**不会报任何错** |
| **I2** | `assemble()` 不读存储、不读时钟、不读环境、不读随机 | 确定性靠结构保证，不靠纪律。它只接受已经取好的数据 |
| **I3** | `send()` 永不抛异常 | 单轮装配任何故障都降级为「全量历史直发」；但**配置错误在构造期大声失败** |

## 它明确不做什么

- 不做语义理解。T/P/R 怎么拆由调用方（模型）判断，SDK 只校验和持久化。
- 不做向量检索、embedding、相似度召回 —— 那些不可复现。
- 不做多租户、鉴权、HTTP 服务。它返回 payload，发请求是调用方的事。
- 不承诺「记得更多」。它的收益是**回到同一件事的成本**更低，不是记忆容量更大。

## 边界（必须一起读）

- **当轮不省**。原文还在窗口里，收益从它离开窗口那一刻开始。
- **工作集接近全量时反而更贵**。收益来自任务的局部性，不来自这套方法。
- **短会话更贵**（约 `L < 2N` 轮）。冻结块是净开销，没有回本空间。
- 已发出的历史消息不是「读取源」，替换不了。它能救的只有跨会话、长会话被压缩或截断、窗口吃紧要主动卸载这三种情形。

## 安装

```bash
pip install git+https://github.com/CJQ0304/ctxlattice.git
```

核心包零第三方依赖（只用到标准库）。要跑 `mode=exact` 的精确计数再加一个 extra：
`pip install "ctxlattice[bench] @ git+https://github.com/CJQ0304/ctxlattice.git"`。

## 快速开始

```python
from ctxlattice import Session, Policy, SqliteStore

def call_provider(messages):
    """占位：换成你自己的 provider 调用（OpenAI / Anthropic / 本地模型都行）。"""
    assert messages[0]["role"] == "system", "S+F 走单条 system（Framing.SINGLE_SYSTEM）"
    return "已定位到 render.py 的 _fmt_item()。"

store = SqliteStore("session.db", store_id="demo", session_id="s1")
session = Session.open(store=store, policy=Policy(budget_tokens=8000))

payload = session.send("把 E 行的摘要规则再讲一遍")
session.observe(call_provider(payload.to_messages()))

# 模型给出本轮的结构化归因（SDK 只校验与落库）
session.attribute(["T 存储格式", "  P 事件节点", "    R 摘要禁半角竖线 [约束]"])
session.close()
```

> 上面这段是**被 `tests/test_readme_example.py` 逐字执行过的** —— 它从本文件里把这段
> 代码块抽出来 `exec`，不是"照它另写一份"。所以改这段而没跑通，套件会红。
> 为此 `call_provider` 必须是本地桩：留一个未定义的 `client` 会让"整段可执行"永远做不到，
> 而做不到就等于没人验。
>
> 两处容易照抄错的地方：类名是 `SqliteStore`（不是 `SQLiteStore`）；归因行是 `P 事件节点`
> （编号由 SDK 分配，写 `P1.1 事件节点` 会被 `AttributionError` 拒掉 —— 那是**刻意的**，
> 调用方不指定编号）。

## 测试与自检

```bash
python -m unittest discover -s tests          # 284 个用例
python tools/check_doc.py                     # 文档自检：裸 § / 围栏平衡 / 公式命中可归类
```

## 测量

`bench/` 用同一份 transcript 跑两臂（全量重发 vs 本 SDK），逐轮报三个数：
**输入 token 降幅**、**扣除缓存折扣后的等效成本降幅**、**回本点**。

```bash
python -m ctxlattice.bench                    # 默认写 bench/results/<日期>-<label>
python -m ctxlattice.bench -h                 # 全部开关
```

> **解释器决定口径，必须挑对。** 装了 `tiktoken` 才是 `mode=exact`；没装会**静默**退到
> `mode=estimate`（chars/2）—— 不报错、不少一行，只是换了个人算，而且**连正负号都可能不同**。
> 跑完先看 `summary.json` 里的 `mode`，三份都必须是 `exact` 才能对外引用数字。

口径与禁止声称的结论见 [`docs/design/MEASUREMENT-SPEC.md`](docs/design/MEASUREMENT-SPEC.md)。
现行复测结论见 [`bench/CONCLUSION.md`](bench/CONCLUSION.md)；真实 API 双臂实测报告见 [`bench/REAL-API-AST-REPORT.md`](bench/REAL-API-AST-REPORT.md)；历史基线结果见 [`bench/results/`](bench/results/)。

> 最新真实 API 实测（2026-12-25，3 模型 × 20 轮递进 C++ 任务，`max_tokens=32768` 无输出截断）：
> 本地 AST 结构摘要 B 臂相对全历史 A 臂，费用 **−29.9%（1214）/ −53.2%（qwen）/ −75.2%（kimi）**，
> 主输入 token **−47.2% / −75.3% / −87.0%**。成本分解、控制变量限制见报告。

## 轨迹层与工具循环

除装配之外，SDK 还能把一次会话的**轨迹**记成 `span` 表（schema 的第 12 张表）：一行
一个节点（轮 / LLM 调用 / 工具调用 / 压缩），嵌套由 `parent_id` 表达，时间是**逻辑 tick**
不是墙钟。它**只写不判** —— 不进 `rev`、不进装配、不进 plan 的有效性判定；写失败只让
`Recorder.stats().dropped` +1，对话照常。

```python
from ctxlattice import (AgentLoop, Budget, LogicalClock, MemoryStore, Policy, Recorder,
                        Session, SystemClock)

_calls = {"n": 0}

def call_model(payload):
    """占位：换成你自己的 provider 调用。第一次要求调工具，第二次给最终答案。"""
    _calls["n"] += 1
    if _calls["n"] == 1:
        return {"text": "先看一眼实现",
                "tool_calls": [{"name": "read_file", "args": "render.py"}]}
    return "已定位到 _fmt_item()，缩进改成 4 格。"

def read_file(path):
    """占位工具：真实场景里换成读文件 / 查库 / 调 API。"""
    return "def _fmt_item(leaf, indent=2):"

store = MemoryStore(store_id="demo", session_id="s1", top_text="把 C1 做完")
session = Session.open(store=store, policy=Policy())
rec = Recorder(store=store, session_id="s1", clock=LogicalClock())

loop = AgentLoop(session=session, llm=call_model, tools={"read_file": read_file},
                 budget=Budget(max_steps=4, max_ticks=60_000, max_tokens=8000),
                 recorder=rec, clock=SystemClock())   # 60s 墙钟只是防跑飞
result = loop.run("把 render 的缩进改一下")      # stop_reason ∈ final / budget_exhausted / error
session.close()
```

三重预算（步数 / 逻辑时间 / token）各自独立判定；工具结果作为**下一步的 U 段**回灌，
行首固定 `[tool:<name>]`（U 段只能承载 user 消息，所以 tool 的 role 语义在这里让位给
"每步一轮"）。**开不开轨迹不改变任何一个判定**：`Recorder` 只**读**宿主钟、一次都不
推进（A7 的时钟版），所以 span 数结构上不可能让 tick 预算提前触顶。

时间预算（`max_ticks`）因此只在你给的钟**会自己走**时才有意义：`SystemClock` 天然会走
（上面就是毫秒级墙钟预算）；`LogicalClock` 要你自己 `advance` —— 没人推进它就恒为同一个
tick，那项预算不会触发（步数与 token 预算照常）。`Recorder.clock` 只是把注入的钟原样
交还，不是"替你走"的钟。

要把它挂到 MCP 上：`pip install "ctxlattice[mcp]"` 之后
`python -m mcp_server --db session.db --store demo`，五个 tool（写记忆 / 装配一轮 /
只读查键树 `memory_query` / 只读取回事件原文 `memory_fetch` / 读轨迹）。服务内按
`(库, store)` 复用长驻会话，所以 P9 的停写位跨调用有效；但部署上仍应让**这个服务是该
store 的唯一写者**（本地 SDK 换一个 `store_id`）。MCP 是可选额外包，
**核心包仍然零第三方依赖**。

## 记忆组件：让 AI 回顾时查记忆，而不是读回自己工作流的原文

`MemoryComponent` 把工作流产物（工具结果、文件读取、子代理返回、计划等）**确定性**写进
同一棵三层键树（`T 工作流上下文 → P <kind> → E 摘要 | src | bytes | sha256`，原文按内容
寻址存进 `<库>.atoms/<16 位指纹>`），并把超过阈值的工具结果在下一步只留**一行回执**；
AI 需要细节时调 `mem_query`（渐进查树）/ `mem_fetch`（按指纹取回原文）把内容查回来。
`AgentLoop` 只需多传一个 `memory=`，不传就是原行为。

```python
from ctxlattice import AgentLoop, Budget, MemoryComponent, Policy, Session, SqliteStore

def call_model(payload):
    """占位：换成你自己的 provider 调用。先读文件；见到回执就去记忆里取回原文。"""
    text = payload.text
    if "[tool:read_file]" not in text:
        return {"text": "先读一眼 render.py",
                "tool_calls": [{"name": "read_file", "args": "render.py"}]}
    if "status=ok" not in text:
        sha16 = text.split("sha256=")[1][:16]        # 回执里的指纹
        return {"text": "按回执去记忆里取原文",
                "tool_calls": [{"name": "mem_fetch",
                                "args": '{"sha256": "%s"}' % sha16}]}
    return "已从记忆取回原文并确认缩进。"

def read_file(path):
    """占位工具：返回一大段原文（> 256 字节会被外置进记忆，下一步只留一行回执）。"""
    return "def _fmt_item(leaf, indent=2):\n" + "".join(
        "    step_%02d = leaf\n" % i for i in range(20))

store = SqliteStore("memory.db", store_id="demo", session_id="s1")
session = Session.open(store=store, policy=Policy(budget_tokens=8000))
memory = MemoryComponent(session)

loop = AgentLoop(session=session, llm=call_model,
                 tools={**memory.tools(), "read_file": read_file},
                 budget=Budget(max_steps=4), memory=memory)
result = loop.run("把 render 的缩进改一下")      # stop_reason == "final"（3 步）
session.close()
```

> 与「快速开始」一样，这段也被逐字 `exec` 过（`tests/test_memory_loop.py`）。
> 合成工作流两臂对照：`python bench/workflow.py`（A=现状 loop / B=记忆 loop）。

## 文档

| 文件 | 内容 |
|---|---|
| [`docs/design/ARCHITECTURE.md`](docs/design/ARCHITECTURE.md) | 架构、API 签名、失败矩阵、不变量；文件树、分层依赖与增量模块口径（§3）；记忆组件附录 C |
| [`docs/design/MEASUREMENT-SPEC.md`](docs/design/MEASUREMENT-SPEC.md) | 计费三层口径、反例要求、禁止的结论；离线 harness 与真实 API 评估的分界（§7） |
| [`docs/design/STORE-SCHEMA.md`](docs/design/STORE-SCHEMA.md) | SQLite DDL、事务边界、并发模型、逐表口径、P1–P10 存储侧不变量（`SCHEMA.md` 仅作路径别名） |
| [`docs/design/TRANSCRIPT-FORMAT.md`](docs/design/TRANSCRIPT-FORMAT.md) | bench 输入格式（只放对话，不放装配指令） |
| [`bench/REAL-API-AST-REPORT.md`](bench/REAL-API-AST-REPORT.md) | 真实 API 双臂 20 轮实测报告（3 模型；AST 确定性摘要，无输出截断） |
| [`bench/CONCLUSION.md`](bench/CONCLUSION.md) | 离线复测结论（含 2026-12-25 真实 API 小节） |
| [`bench/TEST-REPORT.md`](bench/TEST-REPORT.md) | 测试与自检报告 |

## 许可

MIT
