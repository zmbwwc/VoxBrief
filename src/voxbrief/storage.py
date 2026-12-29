from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from .errors import ApiError

MAX_BYTES = 50 * 1024 * 1024
FORMATS = {"wav", "mp3", "m4a", "aac"}


@dataclass
class SavedFile:
    name: str
    key: str
    size: int
    digest: bytes | None


class Storage:
    def __init__(self, root: Path):
        self.staging = root / "staging"
        self.recordings = root / "recordings"
        for folder in (self.staging, self.recordings):
            folder.mkdir(parents=True, exist_ok=True)

    # 分块保存录音并校验大小，按需计算文件的 SHA-256。
    def save(self, stream: BinaryIO, filename: str, hash_content: bool = False) -> SavedFile:
        name = filename.replace("\\", "/").split("/")[-1]
        suffix = Path(name).suffix.lower().lstrip(".")
        if suffix not in FORMATS:
            raise ApiError(400, "UNSUPPORTED_EXTENSION", "仅支持 wav、mp3、m4a、aac", "file")
        key = f"{uuid4().hex}.{suffix}"
        temp = self.staging / key
        digest = sha256() if hash_content else None
        size = 0
        try:
            with temp.open("xb") as out:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ApiError(413, "FILE_TOO_LARGE", "录音不能超过 50 MB", "file")
                    if digest:
                        digest.update(chunk)
                    out.write(chunk)
            temp.rename(self.recordings / key)
        finally:
            temp.unlink(missing_ok=True)
        return SavedFile(name, key, size, digest.digest() if digest else None)

    def remove(self, key: str):
        (self.recordings / key).unlink(missing_ok=True)
