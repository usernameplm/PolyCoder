# feishu/handler.py
"""
飞书消息事件处理器。

并发策略：latest-wins 防抖（debounce）。同一会话连发多条消息时，只处理最新一条、
丢弃中间的——收到消息先进入一个防抖窗口，窗口内若又来新消息，就取消上一条的处理任务。
这样避免了「表情/回复时序错乱」和「一条消息被回复多次」的问题。
（event_id 去重在上游 ws_manager 的同步回调里做，那里是单线程，不会有并发穿透。）
"""
import asyncio
from pc_monitor import meter
import json
import time
from .client import FeishuClient
from coordinator.agent import CoordinatorAgent, clear_session   # 传 session_id 就是带记忆的调用
from observability.logging import logger


class MessageHandler:

    # 防抖窗口：窗口内同一会话的新消息会取代旧消息。正常单条对话几乎无感。
    _DEBOUNCE_SEC = 0.8

    def __init__(self, client: FeishuClient):
        self.client = client
        self._coordinator = CoordinatorAgent()
        # 每个会话当前正在等待/处理的任务，新消息到来时取消它（latest-wins）
        self._pending: dict[str, asyncio.Task] = {}

    async def handle_event(self, event_data: dict):
        """处理飞书推送的事件：解析消息，按会话做 latest-wins 防抖调度。"""
        # 只处理消息接收事件
        if event_data.get("header", {}).get("event_type") != "im.message.receive_v1":
            return

        event = event_data.get("event", {})
        message = event.get("message", {})
        sender = event.get("sender", {})

        # 提取关键信息
        message_id = message.get("message_id", "")
        chat_type = message.get("chat_type", "")    # "p2p"（私聊）或 "group"（群聊）
        sender_id = sender.get("sender_id", {}).get("open_id", "")
        chat_id = message.get("chat_id", message.get("open_id", ""))

        # 确定回复目标（私聊 → 发给用户，群聊 → 发给群）
        if chat_type == "p2p":
            receive_id = sender_id
            receive_id_type = "open_id"
            session_key = f"feishu_p2p:{sender_id}"
        else:
            receive_id = chat_id
            receive_id_type = "chat_id"
            session_key = f"feishu_group:{chat_id}:{sender_id}"

        # 文件/图片消息：直接入库知识库，不走对话流程，也不参与 latest-wins 防抖——
        # 意图识别在协议层完成（msg_type 是确定性信号，"发文件"这个动作本身就是命令），
        # LLM 全程不参与判断。校验/写盘/重建索引都在 kb_ingest 内核里。
        msg_type = message.get("message_type", "")
        if msg_type in ("file", "image"):
            await self._ingest_file_message(
                message_id, msg_type, message.get("content", ""),
                receive_id, receive_id_type,
            )
            return

        # 提取文本内容
        text = ""
        try:
            content = json.loads(message.get("content", "{}"))
            if msg_type == "text":
                text = content.get("text", "").strip()
            elif msg_type == "post":
                # 富文本格式，提取所有文本
                for para in content.get("content", []):
                    for elem in para:
                        if elem.get("tag") == "text":
                            text += elem.get("text", "")
        except Exception:
            pass

        if not text:
            return

        # latest-wins 防抖：同一会话已有待处理任务，先取消（丢弃旧消息，只回最新一条）
        old = self._pending.get(session_key)
        if old and not old.done():
            old.cancel()

        self._pending[session_key] = asyncio.create_task(
            self._debounced_process(session_key, receive_id, receive_id_type, message_id, text)
        )

    @staticmethod
    def _image_ext(data: bytes) -> str:
        """按文件头魔数判断图片真实格式（image_key 下载下来的图不一定是 png，
        扩展名与内容不符会影响 ImageLoader 的 media_type 判断）。"""
        if data[:3] == b"\xff\xd8\xff":
            return ".jpg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return ".png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return ".gif"
        return ".png"   # 兜底：未知魔数按 png 处理

    async def _ingest_file_message(self, message_id: str, msg_type: str,
                                   raw_content: str,
                                   receive_id: str, receive_id_type: str):
        """飞书文件/图片消息 → 下载 → 入库知识库 → 回执。

        复用 core.kb_ingest.ingest_document（白名单校验/写盘/触发重建全在同一内核），
        与网页端 POST /kb/upload 行为完全一致。
        """
        from core.kb_ingest import ingest_document

        async def reply(text: str):
            await self.client.send_text(receive_id, text, receive_id_type)

        try:
            content = json.loads(raw_content or "{}")
            if msg_type == "file":
                file_key = content.get("file_key", "")
                filename = content.get("file_name", "")
            else:  # image 消息没有文件名，按时间戳 + 真实魔数命名
                file_key = content.get("image_key", "")
                filename = ""   # 下载后根据魔数补扩展名
            if not file_key:
                await reply("收到文件但解析不到 file_key，入库失败。")
                return

            data = await self.client.download_resource(
                message_id, file_key, resource_type=msg_type,
            )
            if not filename:
                filename = f"feishu_img_{int(time.time())}{self._image_ext(data)}"

            result = await ingest_document(data, filename)
            extra = "（覆盖了同名旧文件）" if result["overwritten"] else ""
            await reply(
                f"已入库：{result['filename']}{extra}，"
                f"知识库共 {result['doc_count']} 个文档块，可以直接提问。"
            )
            logger.info("kb_ingest_from_feishu", filename=result["filename"],
                        doc_count=result["doc_count"])
        except ValueError as e:
            # kb_ingest 的白名单/大小校验拒收（消息可直接展示给用户）
            await reply(f"拒收：{e}")
        except Exception as e:
            # 常见原因：应用缺少 im:resource 权限（开放平台后台开启后重试）
            await reply(f"入库失败：{e}")
            logger.warning("kb_ingest_from_feishu_failed", error=str(e))

    async def _debounced_process(self, session_key, receive_id, receive_id_type, message_id, text):
        """先等一个防抖窗口，窗口内若被新消息取消就直接退出，否则真正处理。"""
        try:
            await asyncio.sleep(self._DEBOUNCE_SEC)
        except asyncio.CancelledError:
            return   # 窗口内被更新的消息取代，直接放弃这条
        try:
            await self._process(session_key, receive_id, receive_id_type, message_id, text)
        finally:
            # 处理完清理自己（避免 _pending 无限增长）
            if self._pending.get(session_key) is asyncio.current_task():
                self._pending.pop(session_key, None)

    async def _process(self, session_key, receive_id, receive_id_type, message_id, text):
        """真正处理一条消息：命令 / 加表情 → 调 Agent → 回复 → 去表情。"""
        # 内置命令处理
        if text.strip() in ("/help", "帮助"):
            await self.client.send_text(
                receive_id,
                "你好！我是 AI 助手。直接发消息给我就能对话。\n/clear 清除对话历史",
                id_type=receive_id_type,
            )
            return

        if text.strip() in ("/clear", "清除历史"):
            await clear_session(session_key)
            await self.client.send_text(receive_id, "对话历史已清除。", id_type=receive_id_type)
            return

        # 添加"处理中"Emoji 反应（OnIt 是飞书表示"正在处理"的合法枚举值，
        # 大小写敏感；"Thinking" 不是合法值，会返回 231001 reaction type is invalid）
        reaction_id = None
        try:
            reaction_resp = await self.client.add_reaction(message_id, "OnIt")
            reaction_id = reaction_resp.get("reaction_id")
        except Exception as e:
            # Emoji 反应失败不影响主流程，但要打日志（常见原因：没申请 im:message.reaction 权限）
            logger.warning("feishu_add_reaction_failed", session_id=session_key, error=str(e))

        # 调用 Agent
        try:
            async with meter.observe("feishu"):
                result = await self._coordinator.run(text, session_id=session_key)
                if not result.text.strip() and getattr(result, "outcome", None) is None:
                    meter.partial()
            reply_md = result.text
            if (outcome := getattr(result, "outcome", None)) is not None and outcome.overall_status != "completed":
                status_line = f"\n\n> 状态：`{outcome.overall_status}` · 验证：`{outcome.verification}`"
                if outcome.error and outcome.error.message not in reply_md:
                    status_line += f" · {outcome.error.message}"
                reply_md = f"{reply_md}{status_line}" if reply_md else status_line.strip()
            # Agent 回复常含 Markdown（代码块、加粗、列表），用卡片发送才能正确渲染
            await self.client.send_markdown(receive_id, reply_md, id_type=receive_id_type)
        except Exception as e:
            await self.client.send_text(receive_id, f"处理时遇到错误，请稍后重试。", id_type=receive_id_type)
            logger.error("feishu_handle_message_failed", session_id=session_key, error=str(e))
        finally:
            # 移除"处理中"Emoji
            if reaction_id:
                try:
                    await self.client.remove_reaction(message_id, reaction_id)
                except Exception:
                    pass