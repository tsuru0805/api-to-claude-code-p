# examples/ — 教程核心组件的可运行最小实现

主篇（[../README.md](../README.md)）讲机制，这里给能跑的最小代码。五个文件
对应教程的五块核心，全部是**教学尺寸**：从零写的干净实现，不是我们生产系统
的摘录；生产版在这些骨架之上还有队列、监护、多角色鉴权等（见主篇各节）。

| 文件 | 对应章节 | 是什么 |
|---|---|---|
| [`aggregate_proxy.py`](aggregate_proxy.py) | §3 | 聚合 MCP 代理：一个 HTTP 端点暴露整个后端工具层。鉴权两层（ASGI 中间件拦全部请求含 `tools/list` + 工具内二次校验，常数时间比较），schema 从真实签名透传 |
| [`session_manager.py`](session_manager.py) | §2 | session 链管理：`--resume` 续链、同会话串行化、错误轮作废 sid；未结算轮按失败处理、二次结算显式拒绝 |
| [`stream_parser.py`](stream_parser.py) | §2/§7 | stream-json 事件解析：init/text/tool_use/result 归一化；坏 JSON、超长行、**结构不对的合法 JSON** 一律 fail-closed 成协议错误，永不 raise |
| [`context_sync.py`](context_sync.py) | §6.4 | 两条线共用一份上下文：对话正本在自己的库里，CC session 当副本；每轮按「看过的条数 + 指纹」对账，决定直接 resume / resume 并补发别处新增的几轮 / 开新会话整段回放；回放逐条编码成 JSON 行、总长有上限；resume 轮开跑前标「进行中」，中途挂掉下一轮重建 |
| [`gateway.py`](gateway.py) | §2+§6.3+§6.4+§7 | 最小 SSE 聊天网关：消息走 stdin stream-json（不进 argv）、子进程环境白名单重建+中立 cwd、超时/断连/解析失败一律杀干净子进程、`done` 只在进程干净退出后发；每轮先按 §6.4 对账，成功轮写回历史库 |

## 跑测试

```bash
python3 -m venv .venv && .venv/bin/pip install -r examples/requirements.txt
.venv/bin/python -m pytest examples/tests
```

71 个测试。网关测试用 [`tests/fake_claude.py`](tests/fake_claude.py)（讲同款
stream-json 协议的假 CLI）驱动，覆盖 resume 链、四种失败形态（错误 result /
崩溃 / exit 0 无终态 / 挂死超时）后的 sid 作废、"stdout 先关进程慢退"的
EOF 竞态（干净轮不许被误杀成失败）、子进程真实所见环境的白名单断言；
聚合代理测试起真 uvicorn、走真 HTTP 的 MCP 客户端（含错 token 连
`tools/list` 都列不了、以及绕过中间件后第二层校验仍拒的用例）；上下文对账
测试覆盖每种情况（首轮、收养老会话、对得上、API 线插进来几轮、历史被编辑或删除、
跑到一半挂掉）、失败轮不进库、两条线共用同一把锁、回放的消息边界、回放超预算
（含单条超长）。
**这些测试证明实现与文档化的协议形状一致；与真实 CLI 的契约靠下面的
冒烟覆盖。**

依赖钉死在 `requirements.txt`（实测组合：Python 3.14 / fastmcp 3.4.7 /
fastapi 0.141.1）。需要 Python ≥ 3.11。

## 真 CLI 冒烟记录（2026-08-17，macOS，Claude Code **2.1.201**，订阅线，模型 haiku）

**① 聚合代理 × 真 CLI**（工具真调、数据真回）：

```bash
export PROXY_TOKEN=dev-secret
python examples/aggregate_proxy.py &          # 127.0.0.1:8930/mcp
# claude -p --input-format stream-json ... --allowedTools "mcp__backend__search_notes"
# stdin 喂入 user 消息后:模型调 mcp__backend__search_notes(query="milk")
# → {"id": 1, "text": "buy oat milk"} ✅
```

**② 网关全链**（curl → gateway → 真 CLI → SSE 回流 → sid 续链）：

```
POST /chat "Reply with exactly: pong"        → data: {"type":"text","text":"pong"} + done(真 usage)
POST /chat "My favorite number is 47 ..."    → noted
POST /chat "What is my favorite number?"     → 47   ← 新进程,记忆靠 --resume 不靠同进程
sqlite sessions 表: smoke|874612c4…          ← sid 落库续链
```

一个值得记录的细节：**第一次冒烟我们自己撞上了主篇 §7 坑1**——用
`claude -p "prompt"` 参数式提问，init 事件里 `mcp_servers` 状态还是
`pending`，整轮下来模型坚称没有这个工具。换成 `--input-format stream-json`
（spawn 后等一拍再喂消息）立刻通。坑清单不是摆设。

## 真 CLI 冒烟记录（2026-12-15，macOS，Claude Code **2.1.346**，订阅线，模型 haiku）

**③ 两条线共用一份上下文**（curl → gateway → 真 CLI；中间直接往历史库写一轮，模拟 API 线插话）：

```
POST "My favorite number is 47 ..."                 → noted            context=fresh
  (store: + user "my cat is called Mochi" / assistant "...", source=api)
POST "favorite number, and my cat?"                 → 47 ... Mochi     context=caught_up  (session id 不变)
POST "And what is my cat called?"                   → Mochi            context=in_sync    (session id 不变)

另一段对话:
POST "My favorite color is blue ..."                → noted            context=fresh
  (store: 把第一条改成 "...green...")
POST "What is my favorite color?"                   → green            context=rebuilt   (新 session id)
```

这次冒烟顺带抓到一个示例自己的问题：子进程环境白名单里没有 `USER`，新版 CLI 在
macOS 上读不到钥匙串里的登录，报 `401 OAuth access token is invalid`（8 月那次
2.1.201 冒烟时不需要）。已把 `USER` 加进白名单，见主篇 §7 第 11 条。

## 边界（诚实声明）

- 这些是教学实现：没有队列/背压、没有多用户鉴权；没有 API 线的 runner 本体
  （它只需要读写同一个 `HistoryStore`，`to_api_messages()` 给了它的视角）；
  网关的"MCP 就绪后再喂消息"握手也未实现（见 gateway.py 头注与主篇 §7）。
  这些主题主篇讲了思路，代码请按自己的系统补。
- 子进程环境白名单是凭证面清扫的**一层**，不是全部——完整语义还要独立
  `CLAUDE_CONFIG_DIR`、中立 cwd（都已示范）与对 `apiKeyHelper`/settings
  的审计（主篇 §6.3）；上线前用"人为撞限"实测它停了而不是换口子。
- stream-json 事件形状不是稳定公开 API，是与特定 CLI 版本的契约——本仓
  **验证于 Claude Code 2.1.201**（上方冒烟 ①②）**与 2.1.346**（冒烟 ③，未在该版本重跑 ①）；代码本身不锁 CLI 版本
  （`claude_cmd()` 执行 PATH 里的任何版本），生产上请自己钉住安装版本，
  升级后先跑测试和冒烟再上线（主篇 §7）。
