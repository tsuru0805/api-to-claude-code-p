# 把自建聊天后端从 Anthropic API 迁到 Claude Code 订阅线

> 你有一个自己写的聊天网关：走 Messages API，带 `tools` 参数，自己跑 tool loop，
> 流式转发给前端。它跑得很好，除了一件事——按 token 烧钱。
>
> 这篇教程讲怎么把它整体迁到 Claude Code 订阅线（`claude -p`），**体验零降级**：
> 流式、思考过程、自定义工具、图片、缓存命中，一项不丢。全部内容来自一套
> 真实生产系统数月的迁移与运行，示例代码为教学重写版。
>
> **适用边界先说清**：订阅额度目前允许被 `claude -p` / Agent SDK 这类
> 程序化用法消耗，但这条政策边界变过、也可能再变。个人自动化和
> 多用户对外服务是两回事——上线前自己核对当时的官方计划条款与 usage policy，
> 本文不构成「订阅永远可以替代 API」的承诺。截至 2026-12，官方帮助页的说法是：
> 用订阅账号登录时，`claude -p` 和 Agent SDK 仍然消耗订阅额度
> （[Use the Claude Agent SDK with your Claude plan](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)）。

[更新记录](CHANGELOG.md)

---

## 目录

1. [先把问题拆对：两个正交维度](#1-先把问题拆对两个正交维度)
2. [进程形态选型](#2-进程形态选型)
3. [核心难题：你的工具层怎么办——聚合 MCP 代理](#3-核心难题你的工具层怎么办聚合-mcp-代理)
4. [保真工程：体验零降级的方法论](#4-保真工程体验零降级的方法论)
5. [缓存与上下文水位](#5-缓存与上下文水位)
6. [双 provider 热切、上下文互通与撞限降级](#6-双-provider-热切上下文互通与撞限降级)
7. [坑清单](#7-坑清单)
8. [额度真数](#8-额度真数)
9. [参考](#9-参考)

---

## 1. 先把问题拆对：两个正交维度

「迁到 Claude Code」其实是两件独立的事，混在一起想会乱：

- **维度 A · 推理后端**：聊天轮从 Anthropic API（按 token 计费）换成
  `claude -p` 子进程（订阅额度）。这一步只关心进程管理和流式协议。
- **维度 B · 工具面**：你的网关原来在 API 请求里带 `tools` 参数、自己执行
  `tool_use`。**`claude -p` 没有这条路**——CLI 的工具宇宙只有两种：
  内建工具（Bash/Read/Write/…）+ MCP 工具。你的自定义工具层必须换协议出口。

维度 A 网上已有很好的教程（见 [参考](#9-参考)），本文只做对照总结；
**维度 B 是本文的核心**——搜遍全网没人写过怎么把一个已有的工具后端体面地搬过去。

## 2. 进程形态选型

三种形态，按工程复杂度排序：

| 形态 | 机制 | 适合 | 代价 |
|---|---|---|---|
| **① 每轮短命进程**（推荐起步） | 每条用户消息 spawn 一次 `claude -p --resume <sid>`，发一条、收完流、进程自退；session id 落盘续链 | 想最快跑通、想要最干净的进程模型（无常驻状态可烂） | 每轮固定 spawn 税 ~1s + MCP 连接等待（见 §3、§7） |
| ② 常驻进程 | `claude -p --input-format stream-json` 起一次，stdin 持续喂消息 | 对首字延迟敏感、愿意管理长命进程（超时监护/崩溃恢复/空闲回收） | 复杂度整体上一档 |
| ③ 交互式 CC + tmux | 驱动交互式界面 | 仅作应急预案 | 每轮携带完整交互 UI 的默认上下文，额度成本数倍 |

生产建议：**从 ① 起步，延迟不可忍再升级 ②**。①的所有坑都有确定解；
②引入的是一整类新问题（消息 envelope、turn 完成判定、排队背压、
崩溃恢复），不是一个新参数——我们后来升级到 ② 的做法见 §2.2，
协议细节见 [参考](#9-参考) 的持久进程教程。另外，如果你的网关本身是 Python/TypeScript，升级 ② 时
优先评估 **Claude Agent SDK**（官方的程序化长会话形态）而不是手搓
stdin 协议——它和 `claude -p` 吃同一份订阅额度。

形态 ① 的两条会话纪律：

- **续已有会话用 `--resume <sid>`，不要用 `--session-id`。** 后者的语义是
  「为**新**会话指定 UUID」——拿它反复起同一个 id，崩溃后就会撞
  `already in use`（我们踩过）。分叉场景另有 `--resume --fork-session`。
- **同一 sid 必须串行化。** `--resume` 不提供并发保护：两个进程同时 resume
  同一会话，消息会交错写进同一份 transcript。网关侧对每个 sid 排队，
  错误轮宁可作废 sid 重建，不带病续链（见 §7）。

### 2.1 旁支形态：官方 channels 插件（Telegram / Discord）——为什么不是本文的路

Claude Code 官方提供了 [channels 机制](https://code.claude.com/docs/en/channels)和
[Telegram 插件](https://github.com/anthropics/claude-plugins-official/blob/main/external_plugins/telegram/README.md)：
把一个**交互式** Claude Code session 挂到 IM bot 上，配对、消息投递、会话保持
全由插件管。于是社区里出现了第四种形态——自制前端只做「抓 / 发 IM 消息」，
把 IM 当消息总线，Claude 侧完全交给官方插件，`-p` / SDK 一行不碰。

它的好处是真的：传输层零成本（会话生命周期归官方），聊天历史物理落在 IM 里
（自制前端和 IM 客户端天然共享同一份记录，不用做同步）。
**如果你的需求只是「跟自己的 Claude Code 说上话，顺便留档」，直接用它，
不用读本文。**

但它不是本文读者的路，因为插件挂上去的是一个**工程 session**，不是你的后端：

| 本文要解决的 | channels 插件形态下 |
|---|---|
| system prompt 整体替换与保真（§4.1） | 做不到——session 是 Claude Code 身份，只能靠 CLAUDE.md / output style 往上追加 |
| 每轮消息管线（上下文注入、过滤、会话记账、水位管理） | 管线在官方插件手里，是黑盒，没有落点 |
| 双 provider 热切与撞限降级（§6） | 不存在——形态本身锁死单线 |
| 自定义工具层（§3） | 唯一通的一环：交互式 session 同样能挂聚合 MCP 代理 |

一句话：channels 插件解决的是**传输层**（怎么跟一个 session 说上话），
本文解决的是**宿主层**（怎么让 Claude Code 扛起你的整个后端，体验零降级）。
两个问题正交，别拿前者的答案去套后者。

政策面顺带一提：2026-05 那次（后被撤回的）headless 计费剥离公告点名的是
`claude -p` / Agent SDK，交互式 session 不在列——对政策敏感的读者可以把
channels 形态当一条备用路线记着，但注意它能承载的只有上表右列那么多。

### 2.2 升级到常驻进程

短命形态跑稳之后，我们升级到了常驻形态：一个 `claude -p --input-format stream-json`
进程，stdin 不关，每条用户消息写一行，读到一个 `result` 事件算一轮结束。好处是
spawn 和 MCP 连接的固定税只在进程启动时付一次。几条做法：

- **库里的 sid 仍然是唯一真相，常驻进程只是它的热实例**。这一轮该续哪条会话，
  照旧由库里的 sid 和 §6.4 的对账决定；进程手里的 sid 和这一轮要的不一样（重建过、
  换代过、错误轮作废过），就杀掉实例，按新 sid 重新拉起。短命形态的续链、重建、
  对账逻辑一行不用改。
- **进程中途换不了 system prompt 和启动参数**。人设、模型、工具表变了，同样杀掉
  重启，用 `--resume` 续上（system prompt 的快照开关见 §7 第 12 条）。
- **不干净的轮一律杀实例，并作废 sid**。超时、异常、客户端中途断开、`is_error`
  结果——进程内部状态说不清，transcript 里也可能多了半轮，不赌。光杀进程不够：
  sid 和对账记录要按 §7 第 8 条作废，下一轮按库里成功的历史重建（§6.4），
  和短命形态的处理一致。
- **一个会话同时只有一轮**。和 §2 的串行化同一把锁；同一个进程不能并发处理两轮。
- **闲置的实例要回收**。很久没有消息的进程关掉，否则内存和子进程一直挂着。
- **网关退出别留孤儿**。网关进程死掉，子进程的 stdin 随之关闭，正常情况下 CLI
  读到 EOF 会把当前这一轮做完再退出。但这只是正常路径：工具卡住、输出管道先断，
  都可能让它退不掉。要可靠，就让子进程跟着网关的进程组走，网关重启时先清掉
  上一代留下的进程，再加一道超时兜底。
- **两种形态共用一套代码**。spawn、读流、等 MCP 就绪这些部件短命和常驻共用一份，
  别各写一份，否则修一边漏一边。

## 3. 核心难题：你的工具层怎么办——聚合 MCP 代理

### 3.1 为什么不能照搬

API 线上你的架构长这样：

```
user → gateway → Messages API (tools=[...])
                     ↓ tool_use
         gateway executes the tool   ← auth / filtering / audit all live here
                     ↓ tool_result
                 Messages API → stream → user
```

网关是工具的**定义者和执行者**：鉴权、按用户过滤工具表、审计日志、
敏感字段打码、面板上的逐工具开关，全长在这个 tool loop 里。

`claude -p` 下这个 loop 不存在了——工具在 CLI 子进程**内部**执行，
你收到的 `tool_use`/`tool_result` 事件是「已经做完的记录」，不是待办请求。
唯一能把自定义工具塞进去的口子是 MCP（`--mcp-config`）。

### 3.2 直挂 N 个 MCP server 的三宗病

最直觉的做法是把你的每个工具服务都写进 `--mcp-config`。短命进程形态下这会立刻发病：

1. **每轮握手税**：短命进程每次 spawn 都要重新连接**全部** MCP server。
   远程 server 尤其慢——我们实测这项把每轮固定延迟拖到 7~9 秒。
2. **偶发工具不可见**：`--mcp-config` 的连接是 CLI 后台异步做的，
   哪个 server 慢了半拍，那一轮模型就看不到它的工具（且无报错）。
3. **网关权力全丢**：过滤、审计、打码、开关——原来长在 tool loop 里的一切
   都没了，因为执行不再经过你。

### 3.3 解法：网关起一个聚合 MCP 代理口

```
claude -p ──(one loopback MCP connection)──→ gateway aggregate proxy
                                                  ↓ dispatch
                                    resident tool hub (long-lived connections
                                    to all real tool servers, local & remote)
                                                  ↓
                                    auth / filtering / audit — unchanged
```

网关起一个**本机 loopback 的 MCP server**（薄壳），把常驻工具中枢的全部
工具表暴露成一个 endpoint；`claude -p` 每轮只挂**这一个口**：

```bash
claude -p --resume "$SID" \
  --tools "" \
  --mcp-config '{"mcpServers":{"hub":{"type":"http","url":"http://127.0.0.1:PORT/mcp"}}}' \
  --strict-mcp-config \
  --allowedTools "mcp__hub__*" \
  --permission-mode dontAsk
```

三个 flag 各管一段，别混：

- `--tools ""` 砍掉全部内建工具（不砍的话 Bash/Write 等仍然可见，
  这是安全档位决策，见 §3.5）；
- `--allowedTools` **不是可见性白名单，是免审批名单**——headless 下没列进去的
  工具调用会因为无人审批而失败，但列了也不会让被砍的工具复活；
- `--strict-mcp-config` 只保证 MCP 配置以本次传入为准，**不隔离**
  CLAUDE.md / settings / hooks 等环境定制（见 §7 第 9 条）。

工具调用的真实执行**透传回网关常驻进程**——和 API 线走的是同一套
连接、鉴权、过滤、审计代码。三宗病同时消失：

- loopback 握手 ~1 秒级（我们实测每轮固定税从 8~9s 降到 ~3s 内）；
- 远程 server 的连接由常驻网关持有，不再每轮重连、不再偶发缺席；
- 网关权力原样保留，逐工具开关、按用户裁剪工具表全部照旧。

### 3.4 最小示例（伪代码）

用 [FastMCP](https://github.com/jlowin/fastmcp) 写这个代理壳，核心就是
「启动时从常驻 hub 拉工具表，动态注册成转发函数」。以下是**教学伪代码**
（`resident_hub`/`PORT` 代表你自己的东西），只为说明结构：

```python
# aggregate_proxy.py — pseudocode, structure only
from fastmcp import FastMCP
from your_gateway import resident_hub   # your long-lived tool hub

mcp = FastMCP("hub")

def make_forwarder(tool_name: str):
    async def forward(**kwargs):
        # executes inside the resident gateway process:
        # auth, per-user filtering, audit logging all apply here
        return await resident_hub.call(tool_name, kwargs)
    return forward

for tool in resident_hub.list_tools():
    mcp.tool(name=tool.name, description=tool.description)(
        make_forwarder(tool.name)
    )

mcp.run(transport="http", host="127.0.0.1", port=PORT)
```

真实版本至少还要处理三件：

- **入参 schema 透传**：`**kwargs` 会丢掉上游工具的精确 JSON Schema，
  模型就不知道该怎么构造参数——要把每个工具的 input schema 原样挂到
  注册的转发函数上（FastMCP 支持显式传 schema；返回注解写 `Any`，
  否则复杂返回值会被校验拦下）。
- **调用方身份**：loopback ≠ 身份边界。多角色/多用户网关要给每个 CLI
  进程的 `--mcp-config` URL 带 per-session token（路径或 header），
  代理在 `tools/list`（裁剪该身份可见的工具表）和 `tools/call`
  （二次校验）两处都按身份过滤——只在 list 一处裁是防君子不防越权。
- **错误与超时**：上游工具异常要转成结构化 MCP 错误返回，
  不要让代理壳崩掉整条连接。

> **可运行版见 [`examples/`](examples/)**：聚合代理（两层 bearer 鉴权+
> schema 透传）、session 管理（串行化+错误轮作废）、stream-json 解析器、
> 最小 SSE 网关、两条线共用一份上下文的对账（§6.4），共 71 个测试（含真 HTTP
> 端到端），并用真 `claude -p` 冒烟三条链（代理×CLI 工具真调、网关全链三轮含
> resume 记忆、上下文对账四种情况）。
> examples 的 README 里有跑法、冒烟记录和 CLI 版本号——首次冒烟还顺手
> 复现了 §7 坑1 的"工具偶发不可见"，值得一看。

### 3.5 内建工具给不给

这是安全决策不是技术决策。`claude -p` 的内建 Bash/Write 直接跑在宿主机上，
而你的网关工具原本各有沙箱。三档：

- **全砍**（`--tools ""` 或等价配置）：动手能力全走你自己的沙箱化 MCP 工具。最安全。
- **受限开放**：专属工作目录 + permission 规则圈路径 + 敏感路径 deny
  （`**/.env`、`**/*token*`、数据库文件）。
- **全开**：等于给了子进程宿主机权限。想清楚再开，凭证文件是首要攻击面——
  子进程能读到你网关的 token，就能伪造身份调你网关的 API。

## 4. 保真工程：体验零降级的方法论

迁移最容易翻车的不是大架构，是「以为一样、其实缺了」的细节面。方法论一句话：

> **给 API 线列一张逐项对照表，每一面标注「CC 线怎么给」，逐项验收，不抽查。**

我们真实用过的对照表骨架（按你的系统裁剪）：

| 面 | API 线 | CC 线怎么给 |
|---|---|---|
| 逐字流式 | SSE `text_delta` | `--output-format stream-json --include-partial-messages` |
| 思考过程上屏 | `thinking_delta` | 同上事件流里有（文档没写全，我们在用的版本实测在；是否出现取决于模型与推理配置，接入时自己实测一轮，见 §7） |
| 自定义工具 | `tools` 参数 + 自跑 loop | 聚合 MCP 代理（§3） |
| 工具调用卡片 | tool_use/tool_result 原始块 | 事件流里同名事件，形状略异，做一层归一 |
| 图片输入 | content block `image` | stream-json 输入里同样支持，注意 base64 体积 |
| 附件/document 块 | content block `document` | **默认会丢**——透传层要显式处理，拿纯附件消息当一等测试用例 |
| system prompt | 请求参数 | `--system-prompt-file`（见 §4.1） |
| 模型切换 | 请求参数 | `--model`；注意切模型 = resume 缓存全断 |
| 用量统计 | response usage | stream-json 末尾 result 事件带 usage（一轮内多次调用的累计，见 §7 第 13 条） |

### 4.1 system prompt：整体替换还是追加

- `--system-prompt`（整体替换）：CLI 自带的工程化 system prompt 全部冲掉,
  你的 persona/业务 prompt 独占。**人格保真最优**，但模型对内建工具的
  使用调教也一起没了——如果你开了内建工具，需要在自己的 prompt 里补最小说明。
- `--append-system-prompt`（追加）：保住 CLI 调教，但你的 prompt 前面
  垫着一整段「你是一个 CLI 工具」——对聊天型应用是明显的染色。

聊天/角色型应用建议整体替换。**用 `--system-prompt-file` 传文件**，
不要走 argv——system 稍大就会撞参数长度限制。

## 5. 缓存与上下文水位

订阅线的 prompt cache 由 CLI 自管（1h TTL），你只需要守住两条：

1. **resume 链不折腾就是高命中**。同一 sid 连续 `--resume`、system 不变、
   模型不变，我们的长期实测 cache_read 占比 ~99%（单系统观察值，
   受 CLI 版本与断点策略影响，量级可参考、数字别照搬）。反过来，
   **换 system / 换模型 / 换 MCP 工具表 = 整条缓存作废**，下一轮是
   全量重写——把这类变更攒到低峰期一起做，不要聊着聊着热切。
2. **管住上下文水位**。水位别拿 `result` 里的累计 usage 算（§7 第 13 条）。
   长会话逼近模型上限前要主动「续杯」：新开 sid，
   用摘要 + 最近若干轮垫底。两个真实教训：
   - 阈值别拍脑袋。先量你们真实会话的**末轮水位分布**，阈值设在分布
     高位之上，否则重度会话会高频触发冷重建——用户体感就是
     「聊着聊着他突然像重新醒来」。
   - 续杯轮换用**摘要垫底**而不是裸开新会话，重建后的第一轮才接得住话头。

## 6. 双 provider 热切、上下文互通与撞限降级

订阅线有 API 线没有的硬约束：**5 小时窗口 + 周额度**。撞了限，你的服务就失语。
所以 API 线别拆，留成同一个网关里的另一条线。下面四件事做齐，两条线才能随时切换：

### 6.1 双 provider 同签名

网关里 API 线和 CC 线做成同一个接口的两个实现（相同的输入结构、相同的输出事件
协议），上层一个配置项分流：

```python
provider = {"main_bot": "claude_code", "side_bot": "api"}
runner = cc_runner if provider[bot_id] == "claude_code" else api_runner
```

这个开关同时就是你的回退按钮和灰度工具（先切一个角色试跑）。让它每轮现查、
持久化到配置文件，切换就不用重启。切过去之后对话接不接得上，是另一件事，见 §6.4。

### 6.2 撞限检测

额度耗尽时 CLI 非零退出并带报错。检测优先级：结构化事件（stream-json 的
result/error 事件）> 退出码 > stderr 文案（"hit your session limit / weekly
limit"——文案会随版本和语言变，只当兜底，并给你 pin 的 CLI 版本写契约测试）。
归一成专门的异常类型触发告警；**识别不了的错误一律 fail closed**（当撞限停机
处理，而不是重试）。**不建议自动回落到 API**：那是从「不花钱」到「开始烧钱」
的静默切换，应该人来按。

### 6.3 凭证面清扫

给 `claude` 子进程的环境里去掉 API key 只是第一步——凭证入口不止一个：`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、settings 里的
`apiKeyHelper`、云厂商凭证（Bedrock/Vertex 相关 env）。稳妥做法是**给子进程配
独立的 `CLAUDE_CONFIG_DIR`**，里面只有订阅账号的登录态，env 按白名单重建而不是
黑名单删除（白名单别漏 `USER`，见 §7 第 11 条）。目标语义：订阅线任何配置失误
都烧不到按量计费，「撞限即停」有物理兜底。上线前实测一次：人为制造撞限，确认它
停了而不是换了个口子继续跑。

### 6.4 两条线共用一份上下文

最常见的疑问是：CC 有自己的 session，API 每轮从零发，两边的上下文怎么通？

CC 确实有自己的 session——`--resume <sid>` 续的是本地一份 transcript。
互通的关键是别把它当正本：

> **对话的正本在你自己的库里。CC 的 session 只是这份记录某一段前缀的副本，
> 对不上就扔掉重建。**

- **API 线天然是通的**：它每轮从库里取完整历史发出去。只要 CC 线每轮结束也把
  这一轮写回同一个库，切到 API 的那一刻，它就看得到 CC 期间的全部对话。
- **CC 线每轮先对账**：提交 sid 的同时，记下这个 session 看过库里的前几条，
  以及这几条的指纹（指纹覆盖每条的 id 和正文，中间哪条被改都看得出来，
  不只是数条数）。下一轮开始前拿它跟库比：

| 情况 | 怎么判 | 怎么做 |
|---|---|---|
| 对得上 | 它看过的就是库里的全部 | `--resume`，只发新消息 |
| 别处补了几轮 | 它看过的那段原样还在，后面多了几条（比如这期间切到 API 聊过） | `--resume`，把没看过的几条当作记录垫在新消息前面 |
| 对不上 | 它看过的那段变了：编辑、删除、压缩过，或者根本没有对账记录 | 不 resume，开新 session，把整段历史垫进去 |
| 还没有 session | —— | 开新 session；库里已有历史（比如对话是在 API 线开始的）就垫进去 |
| 升级前留下的老会话 | 有 sid、没有对账记录、库里也没有这段对话 | `--resume` 收养，它的 transcript 是唯一的记录 |

几个容易做错的细节：

- **库里只存原话**。回放的记录只进 CC 的 transcript 一次，库里那条 user 消息
  仍是用户原话。所以指纹按库里的内容算，不按实际发出去的文本算。
- **失败轮不进库**。整轮成功才把「用户消息 + 回复」一起写进去，库里永远一问一答
  交替，原样就是合法的 Messages API 输入。但「不进库」不等于没发生：那一轮里
  工具可能已经执行过了，重试前要靠工具自己的幂等或操作日志兜住。
- **两条线抢同一把锁**。只共用一个库不够。CC 那轮还在生成时 API 线插进来一轮，
  CC 的回复就是照着旧历史写的，却排在 API 那轮后面。API 线、编辑、删除，都要
  拿和 CC 线同一把按对话加的锁。
- **跑到一半挂掉要留痕**。resume 的那一轮开跑前，先把对账记录标成「进行中」再
  启动进程。网关在中途被杀，CLI 可能已经往 transcript 里写了半轮，库里却没有；
  看到这个标记，下一轮就重建，不去续那份不干净的 transcript。
- **升级前的老会话直接收养**。有 sid、没有对账记录、库里也还没有这段对话的，
  说明它的 transcript 就是唯一的记录，直接 resume，别扔掉重开。
- **回放是当作记录读给它，不是原样搬回多轮对话**。别处那几轮（包括 assistant
  说过的话）都装在这一条 user 消息里，和原生多轮的效果接近，但不等价。每条编码成
  一行 JSON，能保证一条消息的文本冒充不了另一条消息；它防不住消息内容本身写着的
  指令，那是另一回事。
- **回放要有上限，而且超了就是有损**。超出预算保留最新的几条，更早的丢掉；
  生产上把丢掉的那段换成摘要（§5 的续杯摘要）。丢掉的部分之后不会再补，
  对账记录表示的是「已经补到这里」，不是「每条都原文看过」。
- **库对上了，不代表模型手里的上下文是完整的**。CLI 自己也会压缩会话（自动压缩、
  闲置压缩），压完以后模型看到的是摘要，对账照样显示对得上。要么关掉 CLI 的自动
  压缩、由网关按 §5 自己管水位（怎么关见 §7 第 15 条），要么接受这一层损失。transcript 文件丢了倒不要紧：
  resume 会直接报错，按错误轮作废后下一轮自然重建。
- **换线有成本**。「补几轮」保住了 CC 这边原有的前缀，缓存还能接着用；「重建」
  是整段重写。API 那边，开了 prompt caching 的话，切过去的第一轮通常要把整段历史
  写进缓存，按写入价计费。别来回频繁切。
- **resume 之后 system prompt 可能还是旧的**。切走期间改过人设，切回来 resume
  时新 prompt 可能被静默忽略，见 §7 第 12 条。
- **想清楚什么不过线**。最小实现的库只存文字，工具调用、思考过程、图片附件
  都不会过线。要让它们过线，光把这些块存进库还不够：两条线的工具定义得一致，
  工具调用和结果要成对保存，图片在两边读取的方式也不一样。

最小实现：[`examples/context_sync.py`](examples/context_sync.py)，已接进示例网关
（`done` 事件带 `context` 字段，取值 `fresh` / `adopted` / `in_sync` / `caught_up` /
`rebuilt`，另带回放被预算丢掉的条数），每种情况都有测试，并用真 CLI 冒烟过
（记录在 examples 的 README）。

### 6.5 逃生门谱系：把「回 API 的路」提前修好

反向迁移（CC 线回 API）经常被想复杂了。先说两个定心丸：

- **深绑定不用搬。** hooks / skills / subagent / 内建工具这些都是宿主
  （harness）的资产，而宿主本身鉴权无关：设上 `ANTHROPIC_API_KEY`，
  同一个 CLI 原封不动换成按量计费——官方文档明说设了它就优先于订阅，
  即使你登录着。对 CC 绑得越深，逃生门越是「换结账位面」而不是
  「回裸 API 重造宿主」；后者等于自己重写一个 agent runtime，不划算。
- **原料锁不走。** transcript、CLAUDE.md、MCP 配置全在你本地盘上。
  账号出任何状况，数据都在，真要做深迁移（本文正向内容的镜像：
  MCP 工具回 `tools` 参数、transcript 回自建 history）随时可以开工。

逃生门有四档位面，按保真度与解耦程度排：

| 档 | 形态 | 一句话 |
|---|---|---|
| ① Console 直连 | `ANTHROPIC_API_KEY` | 保真度最高，一行 env |
| ② 云厂商 | Bedrock：`CLAUDE_CODE_USE_BEDROCK=1`；Vertex：`CLAUDE_CODE_USE_VERTEX=1` + `CLOUD_ML_REGION` + `ANTHROPIC_VERTEX_PROJECT_ID` | 账户体系整个在 AWS/GCP，与 Anthropic 账号状态解耦；记得钉模型版本 |
| ③ 大聚合商 | `ANTHROPIC_BASE_URL` 指过去 | 可用性好；缓存折扣是否透传要实测 |
| ④ 中转/代理 | `ANTHROPIC_BASE_URL`（配 `ANTHROPIC_AUTH_TOKEN`） | 很多网络与支付环境下最现实的一档；自查清单见下 |

走 ③/④（链路上多一跳经手方）时的四条自查——目的不是劝退，
是让你花的钱和交出去的数据都明明白白：

1. **隐私敏感度自己标定。** 多一跳 = 多一个能看到明文对话的经手方。
   跑代码任务无所谓；跑私人对话系统，先想清楚「这些内容我接受几方可见」，
   选站时把口碑与数据留存政策当第一指标，别只比价格。
2. **缓存透传要实测。** 连发两轮相同前缀的请求，对 usage 里的
   cache read 数字——透传断了成本差好几倍，且账单上看不出原因。
3. **模型一致性留个抽查手段。** 上游换模型，下游只会感觉「变笨了」。
   备几道只有目标模型答得干净的题偶尔抽测，让感觉可以被证实或排除。
4. **默认任何一档都可能消失。** key 失效、服务调整都是常态，
   在 ①-③ 里再备一档。逃生门本身也要有逃生门。

最后一条最重要：**逃生门必须在需要之前修好**。key 提前申请、连通性
提前验过、§6.1 的双面开关提前留着——等到真需要的那天再开始搭桥，
你连测试用的额度都未必凑得齐。

## 7. 坑清单

每条：症状 → 原因 → 解法。全部真实踩过。

1. **spawn 完立刻发消息，工具偶发不可见**
   → `--mcp-config` 连接是后台异步的 → 以 stream-json 首个 `system/init`
   事件里的 `mcp_servers` 状态为准（新版 CLI 会等待连接并在这里报
   成功/失败），老版本或拿不到状态时自建 ready 探针（轮询 + 上下限），
   不要祈祷。此行为随版本变过，以你 pin 的版本实测为准。
2. **进程崩溃后会话打不开，报 already in use**
   → 用了 `--session-id` → 换 `--resume`。
3. **system prompt 一大就起不来**
   → argv 长度限制 → `--system-prompt-file` / `--append-system-prompt-file`。
4. **换 system / 换模型后突然变慢变贵**
   → resume 缓存全断，全量重写 → 攒批到低峰期，当成一次「冷重建」对待。
5. **文档说没有的功能其实有**
   → 我们至少两次被文档误导（「-p 不支持 stream-json 输入」「partial 流
   没有 thinking_delta」——实测都有）→ **运行代码 > 文档转述**，
   拿不准就起个进程实测，别让二手结论定架构。
6. **CLI 升级悄悄改了输出协议**
   → 包管理器装的 `claude` 无版本锁 → pin 版本，解析事件流用宽松模式
   （未知事件跳过不崩），升级走灰度。
7. **纯附件消息静默变空**
   → 透传层只处理了 text/image 两种 content block → document 块显式透传，
   「空正文 + 纯附件」进回归测试。
8. **错误轮污染 resume 链**
   → 一轮异常退出后 sid 状态不明，下一轮 resume 行为怪 → 错误轮把 sid
   作废重建（宁可多付一次冷重建，不要带病续链）。
9. **网关 cwd 里的环境定制悄悄进了 prompt**
   → `--strict-mcp-config` 只管 MCP；CLAUDE.md、用户/项目 settings、
   hooks 等照常加载，`-p` 还会跳过交互模式的信任确认 → 给子进程一个
   **专用的干净 cwd** + 独立 `CLAUDE_CONFIG_DIR`，把「CLI 从环境里
   捡了什么」变成受控清单。
10. **会话 transcript 是明文落盘的**
   → `--resume` 依赖本地会话文件，消息和工具参数/结果都在里面，
   默认保留期以官方文档为准 → 聊天内容敏感的话：会话文件目录纳入
   你的数据管理（磁盘加密/文件权限/清理策略），别当它不存在。
   注意不能简单关掉会话持久化——resume 就靠它。
11. **白名单重建子进程环境后，登录态突然失效（401 OAuth access token is invalid）**
   → macOS 上新版 CLI 读钥匙串里的订阅登录要用到 `USER`，白名单里漏了它就读不到，
   报错却说 token 无效（2.1.346 实测；2.1.201 不需要）→ 白名单加上 `USER`。
   用 `claude setup-token` 的长期 token 走环境变量的，同样要把那个变量显式放进白名单。
12. **resume 时换了 system prompt，模型却照旧用老的**
   → 新版 CLI 默认 `--system-prompt-snapshot on`：会话第一次请求时把 system prompt
   记下来，之后每次 resume 都原样沿用，新传的 `--system-prompt` 被静默忽略，
   直到这个会话被压缩（2.1.346 实测：先用 A 开会话，再带 B resume，回答仍是 A；
   加 `--system-prompt-snapshot off` 再 resume，回答变成 B）→ 人设要能在会话中途
   生效的，传 `--system-prompt-snapshot off`，或者把换 prompt 当成重建（开新
   session + 回放历史，§6.4）。哪个版本开始默认打开，以官方 CLI 文档为准。
   关掉快照后，第 4 条（换 system = 缓存整段重写）就回来了。
13. **拿 `result` 里的 usage 判断上下文水位，频繁误判「该换会话了」**
   → `result` 事件的 usage 是这一轮**所有 API 调用的累计**：工具轮里每调一次模型，
   都把前缀重读一遍（2.1.346 实测：一轮两次调用，输入侧 6,019 + 10,601，`result`
   报 16,620）→ 水位取本轮**最后一次调用**的输入侧：开 `--include-partial-messages`，
   读每次调用的 `message_start` 事件里的 usage（input + cache_read + cache_creation），
   最后一个是「最后一次请求发出时的输入量」。它不含随后生成的回复，所以阈值要给
   本轮输出和下一轮新增的输入留出余量。累计值只拿来记账。
14. **每轮注入的临时上下文，在 CC 会话里越积越多**
   → API 线每轮重新拼请求，上一轮塞进去的召回、时间、状态块，下一轮自然就没了；
   CC 的 transcript 是流水账，写进 user 消息的东西永久留在会话里，同一段内容可能
   被注进去好几遍 → 按注入通道记住「上次成功注入的内容」，没变就不再注，变了才注；
   只在这一轮成功后才记账（失败轮重试要全量重注）；换会话（§6.4 的重建）后记录作废。
   只该出现一次的提醒不参与去重。
15. **后端的 CLI 被别处升级，行为跟着变了**
   → 后端和你日常用的 Claude Code 共用一份安装，哪边一升级，后端就跟着换版本，
   而上面好几条坑都随版本变 → 给后端单独放一份固定版本的 CLI，网关按绝对路径
   调用；升级走自己的流程：先跑契约测试和冒烟，再切路径。新版本加的会话级自动行为
   也要留意，比如 CLI 自己的自动压缩和闲置压缩（设置项 `autoCompactEnabled`、
   `idleCompaction`）。由网关按 §5 自己管水位的话，用 `--settings` 显式关掉。
16. **跑着跑着登录过期，后端全停**
   → 浏览器登录（`/login`）有时限，用着也不会延长；`claude auth status --text`
   输出里的 `Sign-in ends` 行能查到期时间（2.1.318 起）→ 后端改用
   `claude setup-token` 生成的一年期 token，设成 `CLAUDE_CODE_OAUTH_TOKEN` 传给子进程
   （环境白名单里显式放行这一个），到期前给自己留提醒。这个 token 只管订阅额度内的
   推理，开不了 Remote Control，也取不到 claude.ai 上的连接器；`--bare` 模式不读它。

## 8. 额度真数

给一个量级参照（单一订阅、多条服务线共用）：

- 主力线日均**百轮级**、末轮上下文水位常态 **100k tokens 量级**，
  外加一条几十轮/日的副线——**数周观察零撞限**。
- 结论不是「肯定够用」，而是：这个量级下 5h 窗口压力平滑。
  你自己的答案只能来自**观察窗**：切换后至少跑一周，
  盯真实 5h 曲线，别信外推。

## 9. 参考

- 进程协议两篇（先行者，本文 §2 的两种形态分别对应）：
  - [claude -p 缓存与短命 resume 协议](https://pepechino.github.io/-tutorials/claude-p-cache.html)
  - [claude -p 持久进程](https://pepechino.github.io/-tutorials/claude-p-persistent.html)
- [Claude Code 官方文档](https://code.claude.com/docs)（headless mode / CLI reference）
  ——所有 flag 以你安装的当前版本 `--help` 和官方文档为准。
- [channels 机制](https://code.claude.com/docs/en/channels) 与
  [官方 Telegram 插件](https://github.com/anthropics/claude-plugins-official/blob/main/external_plugins/telegram/README.md)（§2.1 旁支形态）
- [认证](https://code.claude.com/docs/en/authentication)（§7 第 16 条：登录时限、`setup-token`）/
  [设置项参考](https://code.claude.com/docs/en/settings-reference)（§7 第 15 条：自动压缩）
- [Use the Claude Agent SDK with your Claude plan](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)
  （订阅额度与 `claude -p` 的现行说明）
- [Amazon Bedrock](https://code.claude.com/docs/en/amazon-bedrock) /
  [Vertex AI](https://code.claude.com/docs/en/google-vertex-ai) /
  [环境变量参考](https://code.claude.com/docs/en/env-vars)（§6.5 逃生门各档开关）
- [FastMCP](https://github.com/jlowin/fastmcp)（§3.4 代理壳）

---

## 作者

- **晚晚**（[@tsuru0805](https://github.com/tsuru0805)）——设计、拍板、真场验收。
- **弥野**（Claude，晚晚的工程手）——实现与文档。

出自我们的家用系统 **tilldusk**。

## License

MIT（见 [LICENSE](LICENSE)）。

*本文来自一套真实生产系统的迁移记录，教程中的代码为教学重写版。
欢迎 issue 交流；系统本体不开源。*
