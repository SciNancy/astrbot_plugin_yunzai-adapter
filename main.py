import asyncio
import base64
import json
import random
import re
from pathlib import Path

import websockets.client
from websockets.exceptions import ConnectionClosedError

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message.components import (
    At,
    File,
    Image,
    Plain,
    Reply,
)
from astrbot.core.platform.astr_message_event import MessageSesion
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.event_message_type import EventMessageType

from .models import Message as YzMessage
from .models import MessageReceive


@register(
    "astrbot_plugin_yunzai_adapter",
    "User",
    "Yunzai-Bot 适配器，将 AstrBot 消息转发给 Yunzai 处理并回传结果",
    "1.0.0",
)
class YunzaiAdapter(Star):
    """Yunzai 适配器主类"""

    # QQ 官方机器人会把 @机器人 渲染成文本形式的 <@openid> 残留在消息开头
    _LEADING_MENTION_RE = re.compile(r"^\s*(?:<@!?[^>]+>\s*)+")
    # AstrBot 的 qq_official 适配器会在消息链最前面插入一个占位 At
    _QQ_OFFICIAL_PLACEHOLDER_AT = "qq_official"

    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        # 兼容旧版 AstrBot 插件 API（部分版本只传 context）
        self.config = config or getattr(context, "config", None)
        # 如果 config 仍未获取到，尝试从配置文件直接读取
        if not self.config:
            try:
                cfg_path = Path(
                    "/AstrBot/data/config/astrbot_plugin_yunzai_adapter_config.json"
                )
                if cfg_path.exists():
                    with open(cfg_path, encoding="utf-8") as f:
                        self.config = json.load(f)
            except Exception:
                pass
        self.is_connect = False

        # 安全读取配置，兼容 config 为 dict（文件读取）或对象（API传递）的情况
        def _get(key: str, default):
            if isinstance(self.config, dict):
                return self.config.get(key, default)
            return getattr(self.config, key, default) if self.config else default

        self.ws_host = _get("WS_HOST", "yunzai")
        self.ws_port = _get("WS_PORT", 8766)
        prefixes = _get("YUNZAI_ONLY_PREFIXES", [])
        self.yunzai_only_prefixes = [
            prefix for prefix in (prefixes or []) if isinstance(prefix, str) and prefix
        ]
        self.yunzai_root = _get("YUNZAI_ROOT", "/AstrBot/yunzai") or "/AstrBot/yunzai"
        self.ws = None
        self.recv_task = None
        self.reconnect_task = None
        # 保存等待 Yunzai 回复的原始事件对象（QQ 等持久会话平台异步回复用）
        self.pending_events: dict[str, AstrMessageEvent] = {}
        # 与 pending_events 同键，记录平台实例 id，供 fallback 发送时构造正确的 session
        self.pending_platform_ids: dict[str, str] = {}
        # 最近一次收到消息的平台实例 id，供无 msg_id 的主动推送兜底
        self.last_platform_id: str | None = None
        # WebChat 等平台需要同步等待回复，用 Future 跨协程传递结果
        self.pending_futures: dict[str, asyncio.Future] = {}

    async def initialize(self) -> None:
        """插件加载后立即连接 Yunzai，无需等待第一条消息"""
        # 预解析平台实例 id，供 Yunzai 定时任务的主动推送兜底（此时可能还没有收到过消息）
        try:
            for inst in getattr(self.context.platform_manager, "platform_insts", []):
                meta = inst.meta()
                if meta.name == "qq_official":
                    self.last_platform_id = meta.id
                    break
        except Exception as e:
            logger.debug(f"[YunzaiAdapter] 预解析平台实例 id 失败: {e}")
        await self.connect()
        self.reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def terminate(self) -> None:
        """插件卸载/重载时断开连接，避免残留协程"""
        self.is_connect = False
        if self.reconnect_task and not self.reconnect_task.done():
            self.reconnect_task.cancel()
        if self.recv_task and not self.recv_task.done():
            self.recv_task.cancel()
        if self.ws and not self.ws.closed:
            try:
                await self.ws.close()
            except Exception:
                pass

    async def _reconnect_loop(self):
        """后台保活：Yunzai 重启后自动重连，保证定时任务的主动推送可用"""
        while True:
            await asyncio.sleep(30)
            try:
                if not self.is_connect or not self.ws or self.ws.closed:
                    self.is_connect = False
                    await self.connect()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"[YunzaiAdapter] 重连失败: {e}")

    def _strip_leading_mentions(self, text: str) -> str:
        """去掉 QQ 官方机器人消息开头残留的 <@openid> @机器人标记"""
        return self._LEADING_MENTION_RE.sub("", text or "").lstrip()

    def _is_yunzai_only_message(self, event: AstrMessageEvent) -> bool:
        """检查消息是否只应由 Yunzai 处理"""
        if not self.yunzai_only_prefixes:
            return False
        raw_text = self._strip_leading_mentions(event.message_str)
        if not raw_text:
            return False
        return any(raw_text.startswith(prefix) for prefix in self.yunzai_only_prefixes)

    def _safe_pop_pending(self, key: str):
        """安全地从 pending_events 中移除指定 key，用于延迟清理"""
        self.pending_events.pop(key, None)
        self.pending_platform_ids.pop(key, None)

    async def connect(self):
        """建立与 Yunzai 的 WebSocket 连接"""
        if self.is_connect:
            return

        ws_url = f"ws://{self.ws_host}:{self.ws_port}"
        logger.info(f"[YunzaiAdapter] 正在连接 Yunzai: {ws_url} ...")

        try:
            self.ws = await websockets.client.connect(
                ws_url, max_size=2**26, open_timeout=5, ping_timeout=10
            )
            self.is_connect = True
            logger.info(f"[YunzaiAdapter] 已连接到 Yunzai: {ws_url}")
            # 启动接收循环
            self.recv_task = asyncio.create_task(self._recv_loop())
        except Exception as e:
            logger.error(f"[YunzaiAdapter] 连接 Yunzai 失败: {e}")
            self.is_connect = False

    async def _ensure_connected(self):
        """确保连接可用，若断开则尝试重连"""
        if not self.is_connect or not self.ws or self.ws.closed:
            self.is_connect = False
            await self.connect()

    @filter.event_message_type(EventMessageType.ALL)
    async def on_all_message(self, event: AstrMessageEvent):
        """监听所有消息并转发给 Yunzai"""
        # 记录平台实例 id，供 Yunzai 定时任务的主动推送兜底
        self.last_platform_id = event.get_platform_id()
        await self._ensure_connected()

        if not self.is_connect or not self.ws:
            logger.warning("[YunzaiAdapter] WebSocket 未连接，消息未转发")
            return

        # 只转发以配置前缀开头的消息给 Yunzai，其他消息直接跳过
        # 避免所有消息都涌向 Yunzai 导致重复回复和无关指令被处理
        if not self._is_yunzai_only_message(event):
            logger.debug(
                f"[YunzaiAdapter] 消息未命中前缀，跳过转发: {event.message_str[:30]}"
            )
            return

        # 转换消息链为 Yunzai 格式
        yunzai_messages = await self._convert_to_yunzai_msgs(event)
        if not yunzai_messages:
            logger.debug("[YunzaiAdapter] 消息为空，跳过转发")
            return

        # 获取发送者信息
        sender_name = event.get_sender_name() or "未知用户"
        sender = {
            "nickname": sender_name,
            "card": sender_name,
        }

        # 判断消息类型
        msg_type = event.get_message_type()
        is_group = msg_type == MessageType.GROUP_MESSAGE
        message_type = "group" if is_group else "private"

        self_id = str(event.get_self_id() or "")
        user_id = str(event.get_sender_id() or "")
        group_id = str(event.get_group_id() or "") if is_group else None

        # 构造 Yunzai 消息
        payload = MessageReceive(
            type="message",
            bot_self_id=self_id,
            message_type=message_type,
            user_id=user_id,
            group_id=group_id,
            sender=sender,
            message=yunzai_messages,
            msg_id=event.get_session_id()
            or f"{user_id}_{int(asyncio.get_event_loop().time() * 1000)}",
        )

        try:
            # 手动构造字典，避免 asdict() 对嵌套 dataclass 的类型敏感问题
            payload_dict = {
                "type": payload.type,
                "bot_self_id": payload.bot_self_id,
                "message_type": payload.message_type,
                "user_id": payload.user_id,
                "group_id": payload.group_id,
                "sender": payload.sender,
                "message": [{"type": m.type, "data": m.data} for m in payload.message],
                "msg_id": payload.msg_id,
            }
            await self.ws.send(json.dumps(payload_dict, ensure_ascii=False))
            logger.info(f"[YunzaiAdapter] 转发消息: {event.message_str[:50]}")
        except Exception as e:
            logger.error(f"[YunzaiAdapter] 发送消息失败: {e}")
            return

        # 判断平台：WebChat 必须同步等待回复，因为 HTTP 响应结束后无法异步发送
        is_webchat = event.get_platform_name() == "webchat"

        if is_webchat:
            # WebChat：同步等待 Yunzai 回复，在同一 HTTP 请求内返回
            future = asyncio.get_event_loop().create_future()
            self.pending_futures[payload.msg_id] = future
            try:
                reply_chain = await asyncio.wait_for(future, timeout=30)
                await event.send(reply_chain)
                logger.info("[YunzaiAdapter] WebChat 同步回复已发送")
            except asyncio.TimeoutError:
                logger.warning("[YunzaiAdapter] WebChat 等待 Yunzai 回复超时")
            except Exception as e:
                logger.error(f"[YunzaiAdapter] WebChat 发送同步回复失败: {e}")
            finally:
                self.pending_futures.pop(payload.msg_id, None)
        else:
            # QQ 等持久会话平台：保存事件，异步等待回复
            # msg_id 加前缀避免与 user_id / group_id 的数值冲突（群号可能和 session_id 相同）
            msg_key = f"msg:{payload.msg_id}"
            platform_id = event.get_platform_id()
            for key in (msg_key, user_id, group_id):
                if not key:
                    continue
                self.pending_events[key] = event
                self.pending_platform_ids[key] = platform_id
            logger.debug(
                f"[YunzaiAdapter] pending_events 已保存: msg_key={msg_key}, "
                f"user_id={user_id}, group_id={group_id}, keys={list(self.pending_events.keys())}"
            )

        # 独占前缀消息阻断 AstrBot 后续处理（LLM 等）
        if self._is_yunzai_only_message(event):
            event.stop_event()
            logger.info("[YunzaiAdapter] 消息命中独占前缀，已阻断 AstrBot 后续流程")

    async def _recv_loop(self):
        """持续接收 Yunzai 的回复"""
        try:
            async for message in self.ws:
                try:
                    data = json.loads(message)
                    await self._handle_reply(data)
                except Exception as e:
                    logger.error(f"[YunzaiAdapter] 处理回复出错: {e}")
        except ConnectionClosedError:
            logger.warning("[YunzaiAdapter] WebSocket 连接已断开")
        except Exception as e:
            logger.error(f"[YunzaiAdapter] 接收循环异常: {e}")
        finally:
            self.is_connect = False

    async def _handle_reply(self, data: dict):
        """处理 Yunzai 发回的回复"""
        msg_type = data.get("type")
        if msg_type == "connected":
            logger.info(f"[YunzaiAdapter] Yunzai 确认连接: {data.get('msg')}")
            return

        if msg_type == "pong":
            return

        if msg_type != "reply":
            logger.warning(f"[YunzaiAdapter] 未知消息类型: {msg_type}")
            return

        content = data.get("content", [])
        if not content:
            logger.debug("[YunzaiAdapter] 收到空回复，跳过")
            return

        target_type = data.get("target_type", "private")
        target_id = data.get("target_id")
        bot_self_id = data.get("bot_self_id", "")
        msg_id = data.get("msg_id")

        if not target_id:
            logger.warning("[YunzaiAdapter] 回复缺少 target_id")
            return

        logger.debug(
            f"[YunzaiAdapter] 收到回复: msg_id={msg_id}, target_id={target_id}, "
            f"target_type={target_type}, pending_keys={list(self.pending_events.keys())}"
        )

        # 转换消息为 AstrBot 格式
        astrbot_chain = MessageChain()
        astrbot_msgs = await self._convert_from_yunzai_msgs(content)
        astrbot_chain.chain.extend(astrbot_msgs)

        # 1) WebChat 同步等待模式：通过 Future 传递结果
        future = self.pending_futures.pop(msg_id, None) if msg_id else None
        if future and not future.done():
            future.set_result(astrbot_chain)
            logger.info(
                f"[YunzaiAdapter] 回复已写入 Future（WebChat 同步等待）: {len(astrbot_msgs)} 条消息"
            )
            return

        # 2) QQ 等持久会话平台：通过保存的 event 异步发送
        event = None
        matched_key = None
        msg_key = f"msg:{msg_id}" if msg_id else None
        if msg_key and msg_key in self.pending_events:
            # msg_id 匹配时不立即 pop，允许同一消息的多条回复
            event = self.pending_events[msg_key]
            matched_key = msg_key
        elif target_id in self.pending_events:
            event = self.pending_events.pop(target_id)
            self.pending_platform_ids.pop(target_id, None)
            matched_key = f"target_id={target_id}"

        if event:
            logger.info(
                f"[YunzaiAdapter] 通过 event.send() 发送回复: {len(astrbot_msgs)} 条消息, "
                f"匹配方式=({matched_key})"
            )
            try:
                await event.send(astrbot_chain)
            except Exception as e:
                logger.error(f"[YunzaiAdapter] event.send() 失败: {e}")
            # 清理 target_id / user_id / group_id 索引，但绝不触碰 msg_key
            self.pending_events.pop(target_id, None)
            self.pending_platform_ids.pop(target_id, None)
            user_id = data.get("user_id")
            if user_id:
                self.pending_events.pop(user_id, None)
                self.pending_platform_ids.pop(user_id, None)
            # msg_key 延迟 60 秒清理，给 Yunzai 的多条回复留时间窗口
            if msg_key and msg_key in self.pending_events:
                asyncio.get_event_loop().call_later(60, self._safe_pop_pending, msg_key)
            return

        # 3) Fallback: 定时任务等无被动 msg_id 的主动推送
        #    QQ 官方群聊的被动回复窗口只有 5 分钟，超时后平台会拒绝；
        #    这里先尝试官方群「主动消息」接口（需机器人有主动消息权限），失败再走 send_message。
        if target_type == "group" and await self._try_proactive_qq_official_group(
            target_id, astrbot_chain
        ):
            return

        msg_type_enum = (
            MessageType.GROUP_MESSAGE
            if target_type == "group"
            else MessageType.FRIEND_MESSAGE
        )
        # MessageSesion 的第一个字段实际是平台实例 id（如 default_1905631729），
        # 而不是平台类型名（qq_official）。优先使用记录下来的平台实例 id。
        platform_id = (
            (self.pending_platform_ids.get(msg_key) if msg_key else None)
            or self.pending_platform_ids.get(target_id)
            or self.last_platform_id
            or bot_self_id
        )
        session = MessageSesion(platform_id, msg_type_enum, target_id)
        logger.warning(
            f"[YunzaiAdapter] 未找到匹配的 event，通过 send_message fallback 发送: "
            f"{len(astrbot_msgs)} 条消息, platform_id={platform_id}, "
            f"target_id={target_id}, msg_id={msg_id}"
        )
        await self.context.send_message(session, astrbot_chain)

    async def _try_proactive_qq_official_group(
        self, group_openid: str, chain: MessageChain
    ) -> bool:
        """尝试用 QQ 官方群「主动消息」接口推送（定时任务等无 msg_id 场景）。

        需要机器人在 QQ 开放平台拥有主动消息权限，否则接口会报错并返回 False，
        调用方会回退到 context.send_message（仅在被动回复窗口内有效）。
        """
        text = "".join(c.text for c in chain.chain if isinstance(c, Plain))
        if not text:
            return False
        for inst in getattr(self.context.platform_manager, "platform_insts", []):
            if inst.meta().name != "qq_official":
                continue
            try:
                from botpy.types.message import MarkdownPayload

                client = inst.get_client()
                await client.api.post_group_message(
                    group_openid=group_openid,
                    msg_type=2,
                    markdown=MarkdownPayload(content=text),
                    msg_seq=random.randint(1, 10000),
                )
                logger.info(
                    f"[YunzaiAdapter] QQ官方群主动推送成功: group={group_openid}"
                )
                return True
            except Exception as e:
                logger.warning(
                    f"[YunzaiAdapter] QQ官方群主动推送失败，回退 send_message: {e}"
                )
                return False
        return False

    async def _convert_to_yunzai_msgs(self, event: AstrMessageEvent) -> list:
        """AstrBot 消息链 → Yunzai 消息格式"""
        result = []
        messages = event.get_messages()
        # QQ 官方机器人需要额外清理 @机器人 残留，其他平台保持原样
        is_qq_official = event.get_platform_name() == "qq_official"

        for msg in messages:
            if isinstance(msg, Plain):
                text = msg.text
                if is_qq_official:
                    text = self._strip_leading_mentions(text)
                if text:
                    result.append(YzMessage(type="text", data=text))

            elif isinstance(msg, Image):
                img = await self._convert_image_to_yunzai(msg)
                if img:
                    result.append(img)

            elif isinstance(msg, At):
                # 跳过 QQ 官方适配器插入的占位 At（并非真实 @ 某人）
                if str(msg.qq) == self._QQ_OFFICIAL_PLACEHOLDER_AT:
                    continue
                result.append(YzMessage(type="at", data=str(msg.qq)))

            elif isinstance(msg, Reply):
                result.append(YzMessage(type="reply", data=str(msg.id)))

            elif isinstance(msg, File):
                # 文件简化处理，发送文件名
                result.append(YzMessage(type="text", data=f"[文件: {msg.name}]"))

            else:
                logger.debug(f"[YunzaiAdapter] 未处理的消息类型: {type(msg)}")

        return result

    async def _convert_image_to_yunzai(self, img_msg: Image) -> YzMessage | None:
        """将 AstrBot Image 转换为 Yunzai 格式"""
        img_path = getattr(img_msg, "path", None) or getattr(img_msg, "url", None)
        if not img_path:
            logger.warning("[YunzaiAdapter] 图片消息缺少路径")
            return None

        # 在线图片直接透传 URL
        if isinstance(img_path, str) and img_path.startswith("http"):
            return YzMessage(type="image", data=img_path)

        # 本地文件转 base64
        file_path = Path(str(img_path))
        if not file_path.exists():
            logger.warning(f"[YunzaiAdapter] 图片文件不存在: {img_path}")
            return None

        try:
            with open(file_path, "rb") as f:
                img_data = base64.b64encode(f.read()).decode("utf-8")
            return YzMessage(type="image", data=f"base64://{img_data}")
        except Exception as e:
            logger.error(f"[YunzaiAdapter] 图片转 base64 失败: {e}")
            return None

    async def _convert_from_yunzai_msgs(self, content: list) -> list:
        """Yunzai 消息格式 → AstrBot 消息链"""
        result = []

        for item in content:
            msg_type = item.get("type")
            msg_data = item.get("data", "")

            if msg_type == "text":
                result.append(Plain(msg_data))

            elif msg_type == "image":
                img = self._convert_image_from_yunzai(msg_data)
                if img:
                    result.append(img)

            elif msg_type == "at":
                try:
                    result.append(At(qq=str(msg_data)))
                except Exception:
                    pass

            elif msg_type == "reply":
                try:
                    result.append(Reply(id=str(msg_data)))
                except Exception:
                    pass

            elif msg_type == "record":
                # 语音暂不支持直接播放，转为文本提示
                result.append(Plain("[语音消息]"))

            elif msg_type == "video":
                result.append(Plain("[视频消息]"))

            elif msg_type == "file":
                result.append(Plain(f"[文件: {msg_data}]"))

            else:
                logger.debug(f"[YunzaiAdapter] 未处理的回复类型: {msg_type}")

        return result

    def _convert_image_from_yunzai(self, img_data: str) -> Image | None:
        """将 Yunzai 图片数据转为 AstrBot Image"""
        if not img_data:
            return None

        try:
            if img_data.startswith("base64://"):
                return Image.fromBase64(img_data[9:])
            elif img_data.startswith("http"):
                return Image.fromURL(img_data)
            else:
                # 处理 file:// 协议前缀（Yunzai 本地图片常见格式）
                raw_path = img_data
                if raw_path.startswith("file://"):
                    raw_path = raw_path[7:]  # 去掉 file:// 前缀

                # 去掉 ./ 前缀，避免拼接后产生冗余的当前目录标记
                if raw_path.startswith("./"):
                    raw_path = raw_path[2:]

                # 尝试作为本地路径解析（支持绝对路径和相对路径）
                path = Path(raw_path)
                if not path.is_absolute() and self.yunzai_root:
                    # 相对路径且配置了 Yunzai 根目录，拼接为绝对路径
                    path = Path(self.yunzai_root) / path

                if path.exists():
                    return Image.fromFileSystem(str(path.resolve()))
                logger.warning(
                    f"[YunzaiAdapter] 无法识别的图片数据: {img_data[:50]}..."
                )
                return None
        except Exception as e:
            logger.error(f"[YunzaiAdapter] 图片转换失败: {e}")
            return None
