from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class Message:
    """单条消息元素"""

    type: str | None = None
    data: Any | None = None


@dataclass
class MessageReceive:
    """AstrBot → Yunzai 的消息格式"""

    type: str = "message"
    bot_self_id: str = ""
    message_type: Literal["group", "private"] = "private"
    user_id: str = ""
    group_id: str | None = None
    sender: dict[str, Any] = field(default_factory=dict)
    message: list[Message] = field(default_factory=list)
    msg_id: str = ""


@dataclass
class MessageSend:
    """Yunzai → AstrBot 的回复格式"""

    type: str = "reply"
    target_type: Literal["group", "private"] = "private"
    target_id: str | None = None
    user_id: str | None = None
    group_id: str | None = None
    msg_id: str | None = None
    bot_self_id: str | None = None
    content: list[Message] | None = None
    quote: bool = False
    time: int = 0
