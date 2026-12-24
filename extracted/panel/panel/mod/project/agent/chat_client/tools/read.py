"""本地文本/目录安全读取：严格 UTF-8、分页准确、扫描与输出有界。
PNG/JPEG/GIF/WebP 及 PDF 仅返回文件描述，其余二进制与特殊文件拒绝。
"""

import io
import os
import stat
import time
from typing import Optional, Tuple

from . import register_tool
from .base import _xml_response, display_path


# ============================================================================
# 常量(预算值为内部默认，不暴露为工具参数)
# ============================================================================
MAX_LINES_TO_READ = 2000          # Read 默认 limit
MAX_LINE_LENGTH = 2000            # 单行最多展示字符数，超长截断加省略号
MAX_OUTPUT_CHARS = 64 * 1024      # 本次结果内容预算(字符)
MAX_SCAN_BYTES = 64 * 1024 * 1024  # 本次从源文件读取的累计字节预算
MAX_SCAN_SECONDS = 20             # Read 执行阶段协作式时间预算
MAX_DIRECTORY_ENTRIES = 100000    # 本次目录枚举预算
TYPE_SNIFF_BYTES = 8192           # 类型探测样本大小
FOOTER_RESERVE = 96               # 输出预算中留给分页说明的保守余量

IMAGE_MIME_TYPES = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
PDF_EXTENSION = ".pdf"

# Known binary extensions that should not fall through to text reading.
# Text files are not allow-listed by extension.
BINARY_EXTENSIONS = {
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".o", ".a", ".bin",
    ".class", ".jar", ".war", ".pyc", ".pyo",
    ".bmp", ".ico", ".tif", ".tiff", ".heic", ".heif", ".avif",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".mp3", ".wav", ".flac", ".aac", ".ogg",
    ".mp4", ".avi", ".mov", ".mkv", ".flv", ".webm",
    ".woff", ".woff2", ".eot", ".ttf", ".otf",
    ".db", ".sqlite", ".sqlite3",
}


class ScanBudgetExceeded(Exception):
    """扫描字节/时间或目录枚举预算超限；转 error，不产生半页成功结果。"""


class ScanBudget:
    """本次 Read 的累计字节与协作式时间预算。

    字节按原始读取量计量；时间为协作式检查，不承诺硬超时。
    """

    def __init__(self):
        self.bytes_read = 0
        self.deadline = time.monotonic() + MAX_SCAN_SECONDS

    def add(self, amount):
        self.bytes_read += amount
        self.check()

    def check(self):
        if self.bytes_read > MAX_SCAN_BYTES:
            raise ScanBudgetExceeded(
                "Read scan byte limit exceeded ({0} bytes); "
                "the requested region is too large to scan.".format(MAX_SCAN_BYTES))
        if time.monotonic() >= self.deadline:
            raise ScanBudgetExceeded("Read scan timed out; narrow the requested region.")


class _ScanReader(io.RawIOBase):
    """包住裸 fd 的计数读取器；每次底层读取后做预算检查。"""

    def __init__(self, fd, budget):
        super(_ScanReader, self).__init__()
        self._fd = fd
        self._budget = budget

    def readable(self):
        return True

    def readinto(self, buffer):
        total = 0
        view = memoryview(buffer)
        while total < len(buffer):
            data = os.read(self._fd, len(buffer) - total)
            if not data:
                break
            self._budget.add(len(data))
            view[total:total + len(data)] = data
            total += len(data)
        return total


class ReadTool:
    """Safe local file/directory reader with bounded text output."""

    def __init__(
        self,
        file_path: str,
        offset: int = 1,
        limit: int = MAX_LINES_TO_READ,
    ):
        self.file_path = file_path
        self.offset = offset
        self.limit = limit
        ext = os.path.splitext(file_path)[1].lower() if isinstance(file_path, str) else ""
        self._ext = ext

    def execute(self) -> str:
        try:
            if not isinstance(self.file_path, str) or not self.file_path:
                raise ValueError("file_path must be a non-empty string")
            self._validate_path()
            if os.path.isdir(self.file_path):
                return self._read_directory()
            return self._read_file()
        except ScanBudgetExceeded as error:
            return _xml_response("Read", "error", str(error))
        except UnicodeDecodeError:
            return _xml_response(
                "Read", "error",
                "File is not valid UTF-8; expected UTF-8 (a leading BOM is allowed).")
        except FileNotFoundError as error:
            return _xml_response("Read", "error", str(error))
        except PermissionError as error:
            return _xml_response("Read", "error", "Permission denied: {0}".format(error))
        except (OSError, ValueError) as error:
            return _xml_response("Read", "error", "Read failed: {0}".format(error))
        except Exception as error:
            return _xml_response("Read", "error", "Read failed: {0}".format(error))

    # ------------------------------------------------------------------
    # Path / file safety
    # ------------------------------------------------------------------
    def _validate_path(self) -> None:
        if not os.path.isabs(self.file_path):
            raise ValueError(
                "File path must be absolute: {0}. Please provide an absolute path.".format(
                    self.file_path))
        if not os.path.exists(self.file_path):
            raise FileNotFoundError("File not found: {0}".format(self.file_path))

    def _open_fd(self) -> int:
        """打开并验证 regular file；返回裸 fd，调用方负责关闭。"""
        flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
        fd = os.open(self.file_path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(
                    "Cannot read non-regular file: {0}".format(self.file_path))
        except Exception:
            os.close(fd)
            raise
        return fd

    def _open_regular_file(self, mode: str):
        """Open only regular files; reject FIFO/socket/device nodes."""
        flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
        fd = os.open(self.file_path, flags)

        try:
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode):
                raise ValueError(f"Cannot read non-regular file: {self.file_path}")

            if "b" in mode:
                return os.fdopen(fd, mode)

            return os.fdopen(
                fd,
                mode,
                encoding="utf-8",
                errors="replace",
                newline=None,
            )
        except Exception:
            os.close(fd)
            raise

    # ------------------------------------------------------------------
    # 路径显示
    # ------------------------------------------------------------------
    def _path_line(self) -> str:
        """路径经显示清理后包进 <path> 字段。"""
        return "<path>{0}</path>".format(display_path(self.file_path))

    def _entry_line(self, entry, is_dir: bool) -> str:
        return entry.name + ("/" if is_dir else "")

    # ------------------------------------------------------------------
    # 文件分流：单句柄完成探测、大小与正文读取
    # ------------------------------------------------------------------
    def _read_file(self) -> str:
        fd = self._open_fd()
        budget = ScanBudget()
        try:
            sample = os.read(fd, TYPE_SNIFF_BYTES)
            if sample:
                budget.add(len(sample))
            file_size = os.fstat(fd).st_size

            image_mime = self._sniff_image_mime(sample)
            if image_mime:
                return self._descriptor_response("image", image_mime, file_size)
            if sample.startswith(b"%PDF-"):
                return self._descriptor_response("document", "application/pdf", file_size)

            # 声称是图片/PDF 但内容不匹配：拒绝，不当作文本解码。
            if self._ext in IMAGE_EXTENSIONS or self._ext == PDF_EXTENSION:
                raise ValueError(
                    "File claims to be {0} but its content does not match; "
                    "refusing to read it as text.".format(self._ext))
            if self._ext in BINARY_EXTENSIONS or self._looks_binary_bytes(sample):
                raise ValueError(
                    "File appears to contain unsupported binary data. "
                    "Please use an appropriate binary-file tool.")

            os.lseek(fd, 0, os.SEEK_SET)
            return self._read_text(fd, budget)
        finally:
            os.close(fd)

    def _read_text(self, fd: int, budget) -> str:
        """同句柄继续读正文：utf-8-sig 严格解码，只移除起始 BOM。"""
        reader = _ScanReader(fd, budget)
        wrapper = io.TextIOWrapper(
            io.BufferedReader(reader),
            encoding="utf-8-sig",
            errors="strict",
            newline=None,
        )
        try:
            return self._stream_text(wrapper)
        finally:
            wrapper.close()

    @staticmethod
    def _sniff_image_mime(sample: bytes) -> Optional[str]:
        if sample.startswith(b"\x89PNG\r\n\x1a\n"):
            return IMAGE_MIME_TYPES["png"]
        if sample.startswith(b"\xff\xd8\xff"):
            return IMAGE_MIME_TYPES["jpeg"]
        if sample.startswith((b"GIF87a", b"GIF89a")):
            return IMAGE_MIME_TYPES["gif"]
        if len(sample) >= 12 and sample[:4] == b"RIFF" and sample[8:12] == b"WEBP":
            return IMAGE_MIME_TYPES["webp"]
        return None

    @staticmethod
    def _looks_binary_bytes(sample: bytes) -> bool:
        if not sample:
            return False

        if b"\x00" in sample:
            return True

        # 控制字符占比过高即拒绝，无论其余内容能否按 UTF-8 解码。
        control_bytes = sum(
            1 for byte in sample
            if byte < 32 and byte not in (9, 10, 13)
        )
        if control_bytes / len(sample) > 0.10:
            return True

        # 保留常见非 UTF-8 文本（如 GBK）走文本读取，由严格解码给出明确错误。
        try:
            sample.decode("utf-8")
        except UnicodeDecodeError:
            pass
        return False

    # ------------------------------------------------------------------
    # 文本分页
    # ------------------------------------------------------------------
    @staticmethod
    def _read_physical_line(f) -> Tuple[Optional[str], bool]:
        """读一条物理行；返回 (内容, 是否因超长被截断)；EOF 返回 (None, False)。

        换行语义交给 newline=None 的通用文本流，行号与物理行一致。
        """
        first = f.readline(MAX_LINE_LENGTH + 1)
        if first == "":
            return None, False
        if first.endswith("\n"):
            return first[:-1], False
        if len(first) <= MAX_LINE_LENGTH:
            return first, False
        # 超长行：丢弃展示前缀之外的剩余内容，只确认排到行尾或 EOF。
        while True:
            rest = f.readline(8192)
            if rest == "" or rest.endswith("\n"):
                break
        return first[:MAX_LINE_LENGTH], True

    def _text_response(self, head, lines, total_lines: int, has_more: bool,
                       next_offset, beyond: bool) -> str:
        output = head + "\n".join(lines)
        if has_more:
            end = self.offset + len(lines) - 1
            footer = (
                "(Showing lines {0}-{1}. Use offset={2} to continue.)".format(
                    self.offset, end, next_offset))
        elif beyond:
            footer = (
                "(Offset {0} is beyond end of file - total {1} lines)".format(
                    self.offset, total_lines))
        else:
            footer = "(End of file - total {0} lines)".format(total_lines or 0)
        output += "\n\n" + footer + "\n</content>"
        return _xml_response("Read", "done", output, max_chars=0)

    @staticmethod
    def _offset_beyond(offset: int, total: int) -> bool:
        """offset 是否越过文件末尾；空文件从头读的 offset=1 不算越界。"""
        return offset > total and offset > 1

    def _stream_text(self, f) -> str:
        head = self._path_line() + "\n<type>file</type>\n<content>\n"
        room = max(0, MAX_OUTPUT_CHARS - len(head) - FOOTER_RESERVE)
        line_no = 0
        at_eof = False
        while not at_eof and line_no < self.offset - 1:
            content, _truncated = self._read_physical_line(f)
            if content is None:
                at_eof = True
                break
            line_no += 1

        lines = []
        used = 0
        next_offset = None
        while not at_eof and len(lines) < self.limit:
            content, truncated = self._read_physical_line(f)
            if content is None:
                at_eof = True
                break
            line_no += 1
            item = "{0}: {1}{2}".format(line_no, content, "..." if truncated else "")
            item_len = len(item) + 1
            if lines and used + item_len > room:
                next_offset = line_no
                break
            lines.append(item)
            used += item_len

        if next_offset is None and not at_eof:
            # 达到 limit 后的有限前瞻：只判是否还有内容，不排出完整下一行。
            if f.readline(1):
                next_offset = line_no + 1

        if at_eof and not lines and next_offset is None:
            # EOF 且未返回任何行：起点位于文件末尾之后（含跳过恰好用完的场景）。
            beyond = self._offset_beyond(self.offset, line_no)
            return self._text_response(
                head, [], total_lines=line_no, has_more=False,
                next_offset=None, beyond=beyond)

        return self._text_response(
            head, lines, total_lines=line_no,
            has_more=next_offset is not None, next_offset=next_offset,
            beyond=False)

    # ------------------------------------------------------------------
    # 目录分页
    # ------------------------------------------------------------------
    def _read_directory(self) -> str:
        budget = ScanBudget()
        entries = []
        with os.scandir(self.file_path) as iterator:
            for entry in iterator:
                entries.append(entry)
                if len(entries) > MAX_DIRECTORY_ENTRIES:
                    raise ScanBudgetExceeded(
                        "Read directory entry limit exceeded ({0}); "
                        "cannot list the directory reliably.".format(
                            MAX_DIRECTORY_ENTRIES))
                if len(entries) % 4096 == 0:
                    budget.check()
        entries.sort(key=lambda entry: entry.name)

        total = len(entries)
        head = self._path_line() + "\n<type>directory</type>\n<entries>\n"
        room = max(0, MAX_OUTPUT_CHARS - len(head) - FOOTER_RESERVE)
        lines = []
        used = 0
        index = self.offset - 1
        while index < total and len(lines) < self.limit:
            entry = entries[index]
            line = self._entry_line(entry, entry.is_dir())
            line_len = len(line) + 1
            if lines and used + line_len > room:
                break
            lines.append(line)
            used += line_len
            index += 1
        next_offset = index + 1 if index < total else None

        output = head + "\n".join(lines)
        if next_offset is not None:
            footer = (
                "(Showing {0} of {1} entries. Use offset={2} to continue.)".format(
                    len(lines), total, next_offset))
        elif self.offset > total and total > 0:
            footer = (
                "(Offset {0} is beyond end of directory - total {1} entries)".format(
                    self.offset, total))
        else:
            footer = "({0} entries)".format(total)
        output += "\n\n" + footer + "\n</entries>"
        return _xml_response("Read", "done", output, max_chars=0)

    # ------------------------------------------------------------------
    # 图片 / PDF 描述
    # ------------------------------------------------------------------
    def _descriptor_response(self, content_type: str, mime_type: str,
                             file_size: int) -> str:
        """描述字段：内容未读，不内联 Base64，不判断模型能力。"""
        placeholder = (
            "[Image file reference; content not read.]"
            if content_type == "image"
            else "[PDF document reference; content not read.]")
        output = (
            self._path_line() + "\n"
            "<type>{0}</type>\n"
            "<mimeType>{1}</mimeType>\n"
            "<size>{2}</size>\n"
            "<content>{3}</content>".format(
                content_type, mime_type, file_size, placeholder))
        return _xml_response("Read", "done", output, max_chars=0)


def _invalid_args(file_path, offset, limit) -> Optional[str]:
    """直接调用的参数校验：非法时返回错误消息，不做任何静默修正。"""
    if not isinstance(file_path, str) or not file_path:
        return "file_path must be a non-empty absolute path."
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 1:
        return "offset must be a positive integer (got {0!r}).".format(offset)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return "limit must be a positive integer (got {0!r}).".format(limit)
    return None


@register_tool(category="Agent", name_cn="读取文件", risk_level="low")
def Read(file_path: str, offset: int = 1, limit: int = MAX_LINES_TO_READ, **kwargs) -> str:
    """
    读实现时使用：小文件一次读完，大文件定向读行范围。未定位时用 Grep content。
    读取 UTF-8 文本或分页列目录；正文带行号，单行最多 2000 字符，页末提示续读 offset。
    PNG/JPEG/GIF/WebP/PDF 仅返回描述，内容未读；其他二进制及特殊文件拒绝。
    Args:
        file_path: 文件或目录的绝对路径。
        offset: 起始行号或目录条目序号，正整数。
        limit: 最多返回的行数或条目数，正整数。
    """
    message = _invalid_args(file_path, offset, limit)
    if message is not None:
        return _xml_response("Read", "error", message)
    return ReadTool(file_path=file_path, offset=offset, limit=limit).execute()
