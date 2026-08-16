# examples/ — 教程核心组件的可运行最小实现

主篇（[../README.md](../README.md)）讲机制，这里给能跑的最小代码。四个文件
对应教程的四块核心，全部是**教学尺寸**：从零写的干净实现，不是我们生产系统
的摘录；生产版在这些骨架之上还有队列、监护、多角色鉴权等（见主篇各节）。

| 文件 | 对应章节 | 是什么 |
|---|---|---|
| [`aggregate_proxy.py`](aggregate_proxy.py) | §3 | 聚合 MCP 代理：一个 HTTP 端点暴露整个后端工具层。鉴权两层（ASGI 中间件拦全部请求含 `tools/list` + 工具内二次校验，常数时间比较），schema 从真实签名透传 |
| [`session_manager.py`](session_manager.py) | §2 | session 链管理：`--resume` 续链、同会话串行化、错误轮作废 sid；未结算轮按失败处理、二次结算显式拒绝 |
| [`stream_parser.py`](stream_parser.py) | §2/§7 | stream-json 事件解析：init/text/tool_use/result 归一化；坏 JSON、超长行、**结构不对的合法 JSON** 一律 fail-closed 成协议错误，永不 raise |
| [`gateway.py`](gateway.py) | §2+§6.3+§7 | 最小 SSE 聊天网关：消息走 stdin stream-json（不进 argv）、子进程环境白名单重建+中立 cwd、超时/断连/解析失败一律杀干净子进程、`done` 只在进程干净退出后发 |

## 跑测试

```bash
python3 -m venv .venv && .venv/bin/pip install -r examples/requirements.txt
.venv/bin/python -m pytest examples/tests
```

38 个测试。网关测试用 [`tests/fake_claude.py`](tests/fake_claude.py)（讲同款
stream-json 协议的假 CLI）驱动，覆盖 resume 链、四种失败形态（错误 result /
崩溃 / exit 0 无终态 / 挂死超时）后的 sid 作废、"stdout 先关进程慢退"的
EOF 竞态（干净轮不许被误杀成失败）、子进程真实所见环境的白名单断言；
聚合代理测试起真 uvicorn、走真 HTTP 的 MCP 客户端（含错 token 连
`tools/list` 都列不了、以及绕过中间件后第二层校验仍拒的用例）。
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

## 边界（诚实声明）

- 这些是教学实现：没有队列/背压、没有多用户鉴权、没有双 provider 热切；
  网关的"MCP 就绪后再喂消息"握手也未实现（见 gateway.py 头注与主篇 §7）。
  这些主题主篇讲了思路，代码请按自己的系统补。
- 子进程环境白名单是凭证面清扫的**一层**，不是全部——完整语义还要独立
  `CLAUDE_CONFIG_DIR`、中立 cwd（都已示范）与对 `apiKeyHelper`/settings
  的审计（主篇 §6.3）；上线前用"人为撞限"实测它停了而不是换口子。
- stream-json 事件形状不是稳定公开 API，是与特定 CLI 版本的契约——本仓
  **验证于 Claude Code 2.1.201**（上方冒烟）；代码本身不锁 CLI 版本
  （`claude_cmd()` 执行 PATH 里的任何版本），生产上请自己钉住安装版本，
  升级后先跑测试和冒烟再上线（主篇 §7）。
