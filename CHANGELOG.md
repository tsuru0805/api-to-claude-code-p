# 更新记录

## 2026-12-15

新增
- 主篇 §6.4「两条线共用一份上下文」：对话正本放在自己的库里，CC session 当副本，每轮对账决定 resume、补发或重建。
- `examples/context_sync.py`：上下文对账的最小实现，已接入示例网关；`done` 事件新增 `context`、`replay_omitted`、`replay_truncated` 字段。
- 对账覆盖：升级前的老会话直接收养；resume 轮开跑前标记「进行中」，中途挂掉下一轮重建；回放总长有上限，单条超长从前面截断。
- `SessionManager.conversation_lock()`：API 线、编辑、删除与 CC 线共用同一把按对话加的锁。
- 旧版 `sessions.db` 启动时自动补列。
- 主篇 §7 第 11、12 条：白名单环境缺 `USER` 导致登录失效；system prompt 快照让 resume 忽略新 prompt。

修复
- 示例网关的子进程环境白名单补上 `USER`。macOS 上新版 CLI 缺它会读不到订阅登录。

调整
- 主篇 §6 拆成 6.1–6.5 小节，修正示例代码里指向「§6.3」的失效引用。
- 测试从 38 个增至 71 个；新增 2.1.346 下的真 CLI 冒烟记录。

## 2026-08-17

第一个公开版本。一篇教程：把自建的聊天后端从 Anthropic API 迁到 Claude Code 订阅线（`claude -p`），流式、思考过程、自定义工具、图片、缓存命中都保留。

附 `examples/` 下四个可运行的最小实现（聚合 MCP 代理、会话链管理、stream-json 解析、最小 SSE 聊天网关）与配套测试。
