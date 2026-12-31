# core/kb_ingest.py
"""
知识库文档入库核心：校验 → 写入 knowledge_base/ → 触发全量重建。

设计原则（为什么不让 LLM 判断"用户是否想上传"）：
意图识别放在协议层，不放语义层——网页端的"上传按钮"、飞书端的 msg_type=file/image
都是确定性信号，"发文件"这个动作本身就是命令，LLM 全程不参与判断。
网页端 POST /kb/upload 和飞书文件消息共用本模块这一个入口。

并发语义：写盘 + reload 放在同一把 kb_ingest_lock 里（与 POST /kb/reload 共享），
所有入库路径串行化——避免"B 的写盘发生在 A 的 reload 扫描之后、B 的 reload 却因
busy 被跳过"的漏文件竞态；网页端批量上传也是全部写盘后只重建一次。

路径说明：写入相对路径 knowledge_base/（容器内 /app/knowledge_base，经
docker-compose 的 bind mount 双向同步到主机的 PolyCoder/PolyCoder/knowledge_base），
代码不感知容器外路径。同名文件直接覆盖——知识库以文件为唯一真实源。
"""

import asyncio
from pathlib import Path

from core.validation import ValidationError, validate_upload_name
from observability.logging import logger
from tools.builtin.knowledge_base import get_kb_tool

# 入库互斥锁：/kb/upload、飞书文件消息、/kb/reload 共享，
# 保证"写盘 + 重建"整体串行（main.py 里以 _kb_reload_lock 别名引用）
kb_ingest_lock = asyncio.Lock()

# 允许入库的扩展名白名单：与三个 Loader 的 SUPPORTED_EXTENSIONS 对齐
# （text_loader: .txt .md / pdf_loader: .pdf / image_loader: .jpg .jpeg .png .webp .gif）
KB_ALLOWED_EXT = {".pdf", ".md", ".txt", ".jpg", ".jpeg", ".png", ".webp", ".gif"}
# 单文件大小上限：防超大文件拖垮重建（20MB 对文档/图片绰绰有余）
KB_MAX_UPLOAD_BYTES = 20 * 1024 * 1024

_KB_DIR = Path("knowledge_base")


def validate_kb_file(content: bytes, filename: str) -> tuple[str, bool]:
    """校验文件（扩展名白名单 + 大小），返回 (安全文件名, 是否覆盖已有文件)。

    拒收时抛 ValueError（消息可直接展示给用户）。文件名只取名字部分，
    杜绝路径穿越（../ 或绝对路径）。
    """
    raw = (filename or "").strip()
    if not raw:
        raise ValueError("文件名不能为空")
    # 拒绝控制字符和显式路径穿越；浏览器可能带客户端目录前缀时，仍校验基础名合法性
    if any(ord(c) < 32 or ord(c) == 127 for c in raw) or ".." in Path(raw.replace("\\", "/")).parts:
        raise ValueError(f"文件名 '{filename}' 包含非法字符或路径穿越")
    safe_name = validate_upload_name(Path(raw.replace("\\", "/")).name)
    suffix = Path(safe_name).suffix.lower()
    if not safe_name or suffix not in KB_ALLOWED_EXT:
        raise ValueError(
            f"不支持的文件类型 '{filename}'，"
            f"允许：{'、'.join(sorted(KB_ALLOWED_EXT))}"
        )
    if not content:
        raise ValueError(f"'{safe_name}' 是空文件")
    if len(content) > KB_MAX_UPLOAD_BYTES:
        raise ValueError(f"'{safe_name}' 超过 {KB_MAX_UPLOAD_BYTES // 1024 // 1024}MB 上限")
    return safe_name, (_KB_DIR / safe_name).exists()


def save_kb_file(content: bytes, safe_name: str) -> None:
    """写入 knowledge_base/<safe_name>（先校验后调用，safe_name 已清洗）。"""
    _KB_DIR.mkdir(parents=True, exist_ok=True)
    (_KB_DIR / safe_name).write_bytes(content)
    logger.info("kb_file_saved", filename=safe_name, bytes=len(content))


async def ingest_document(content: bytes, filename: str) -> dict:
    """单文件完整入库：校验 → 写盘 → 全量重建（飞书侧单文件消息走这个入口）。"""
    async with kb_ingest_lock:
        safe_name, overwritten = validate_kb_file(content, filename)
        save_kb_file(content, safe_name)
        kb = get_kb_tool()
        await kb.reload()
        result = {"filename": safe_name, "overwritten": overwritten,
                  "doc_count": len(kb._docs)}
        logger.info("kb_doc_ingested", **result)
        return result
