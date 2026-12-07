# 更新日志

## 2026-09-19

- **修复**：QQ 官方机器人下转发完全失效
  - 根因一：`models.py` 依赖 `msgspec`，但 AstrBot 运行环境未安装该包且插件无 `requirements.txt`，导致插件 import 失败、从未注册任何 handler。已改用标准库 `dataclasses`，去掉外部依赖
  - 根因二：QQ 官方机器人会把 `@机器人` 以文本形式 `<@openid>` 残留在 `message_str` 开头，导致 `YUNZAI_ONLY_PREFIXES` 前缀匹配失败。已在匹配和转发时清理开头 mention
  - 修复：跳过 AstrBot `qq_official` 适配器插入的占位 `At(qq="qq_official")`，避免 Yunzai 收到非法 at
  - 修复：fallback 发送时使用平台实例 id（如 `default_1905631729`）而非平台类型名 `qq_official` 构造 `MessageSesion`
  - 改进：新增 `initialize()`/`terminate()`，插件加载后主动连接 Yunzai，重载时清理连接，无需等第一条消息
  - 改进：新增后台保活重连循环，Yunzai 重启后自动恢复连接，保证定时任务主动推送可用
  - 改进：新增 QQ 官方群「主动消息」推送（定时任务等无 `msg_id` 场景），失败自动回退 `send_message`
- **文件**：`main.py`、`models.py`

## 2026-05-31

- **修复**：Yunzai 发送多条消息时 AstrBot 只转发一条的问题
  - AstrBot 端：`main.py` 中保存 `group_id` 到 `pending_events`，让群聊时 `target_id` 匹配能工作；增加详细调试日志便于排查
  - Yunzai 端：`mock-bot.js` 的 `sendOutgoingMsg` 函数之前丢失了 `msg_id`/`user_id`/`group_id`/`bot_self_id`，导致插件通过 `e.group.sendMsg()` / `Bot.sendGroupMsg()` 等间接路径发送的后续消息无法被 AstrBot 匹配到原始 event
- **文件**：`main.py`、`mock-bot.js`、`event-builder.js`

## 2026-05-20

- **功能**：添加独占前缀过滤机制，只有匹配 `YUNZAI_ONLY_PREFIXES` 配置前缀的消息才会转发给 Yunzai，并阻断 AstrBot LLM 后续处理
- **文件**：`main.py`
