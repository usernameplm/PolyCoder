import hashlib
import os
import secrets
import stat
import tempfile
from pathlib import Path

from fastapi import HTTPException

LIMIT = 64 * 1024
MAX_FILES = 500
EXTENSIONS = {".py", ".md", ".ts", ".tsx", ".css", ".json"}


def version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(text: str) -> bytes:
    if "\0" in text or "\r" in text or text.startswith("\ufeff"):
        raise HTTPException(422, "只支持 UTF-8 无 BOM、LF 换行的文本")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HTTPException(422, "不是有效的 UTF-8 文本") from exc
    if len(data) > LIMIT:
        raise HTTPException(413, "文件超过 64 KiB")
    return data


class Files:
    """启动时确定授权清单，读写时重新核对；不接受客户端提供的系统路径。"""

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir() or self.root in (Path.home().resolve(), Path(self.root.anchor)):
            raise ValueError("请选择独立的项目目录")
        self.workspace_id = secrets.token_hex(12)
        self.paths: dict[str, Path] = {}
        self.truncated = False
        for folder in ("src", "tests"):
            start = self.root / folder
            if not start.is_dir() or start.is_symlink():
                continue
            for base, dirs, names in os.walk(start, followlinks=False):
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if not d.startswith(".")
                    and not (Path(base) / d).is_symlink()
                    and d not in {"node_modules", "__pycache__", "dist", "target"}
                )
                for name in sorted(names):
                    p = Path(base) / name
                    if name.startswith(".") or p.suffix.lower() not in EXTENSIONS:
                        continue
                    try:
                        info = p.lstat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        continue
                    if len(self.paths) == MAX_FILES:
                        self.truncated = True
                        return
                    self.paths[secrets.token_hex(12)] = p

    def path(self, key: str) -> Path:
        p = self.paths.get(key)
        if p is None:
            raise HTTPException(404, "文件不在清单中")
        try:
            info = p.lstat()
            valid = (
                p.resolve(strict=True) == p
                and p.is_relative_to(self.root)
                and stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
            )
        except OSError, RuntimeError:
            valid = False
        if not valid:
            raise HTTPException(409, "文件已移动、删除或变成链接")
        return p

    def listing(self):
        return [
            {"file_id": key, "path": p.relative_to(self.root).as_posix()} for key, p in self.paths.items()
        ]

    def read(self, key: str) -> dict:
        p = self.path(key)
        try:
            with p.open("rb") as f:
                data = f.read(LIMIT + 1)
        except OSError as exc:
            raise HTTPException(409, "文件已不可读，请检查访问权限或重新配对") from exc
        if len(data) > LIMIT:
            raise HTTPException(413, "文件超过 64 KiB")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(422, "不是 UTF-8 文件")
        encode(content)
        return {
            "file_id": key,
            "path": p.relative_to(self.root).as_posix(),
            "content": content,
            "version": version(data),
        }

    def save(self, key: str, base_version: str, content: str) -> dict:
        data = encode(content)
        p = self.path(key)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=p.parent, prefix=".pc-", delete=False) as f:
                tmp = Path(f.name)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            tmp.chmod(stat.S_IMODE(p.stat().st_mode) & 0o777)
            if self.read(key)["version"] != base_version:
                raise HTTPException(409, "磁盘内容已变更，请重新读取并比较")
            os.replace(tmp, p)
        except OSError as exc:
            raise HTTPException(409, "无法写入文件，请检查文件权限和磁盘空间") from exc
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        return {
            "file_id": key,
            "path": p.relative_to(self.root).as_posix(),
            "content": content,
            "version": version(data),
        }
