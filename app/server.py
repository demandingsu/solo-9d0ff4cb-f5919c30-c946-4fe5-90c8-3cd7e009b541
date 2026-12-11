#!/usr/bin/env python3
"""录音档案网页服务（Python 标准库，零第三方依赖）。

路由
----
页面/静态：
  GET  /                         中文操作网页
  GET  /app.js /styles.css       前端资源
  GET  /healthz                  健康检查
  GET  /api/samples              样例清单
  GET  /samples/<name>           下载附带的完好/截断场记样例

拆分：
  POST /api/split                multipart 字段 wav=<WAV>
  GET  /api/jobs/<job_id>        某次拆分的元信息
  GET  /api/jobs/<job_id>/download/<preview|archive>  下载两份成品

还原：
  POST /api/restore              multipart 字段 preview=<试听WAV> & archive=<留档>
                                 成功直接流式返回还原 WAV；失败返回 4xx JSON 原因。

所有上传分段都直接落盘到 var/tmp，处理过程按小块流式读写，
128 MiB 采样场景下服务进程 RSS 增量保持在很低水平。
"""

from __future__ import annotations

import io
import json
import mimetypes
import os
import re
import sys
import tempfile
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

# 允许直接 `python3 app/server.py` 运行时导入同目录 wavcore。
sys.path.insert(0, str(Path(__file__).resolve().parent))

import wavcore  # noqa: E402

REPO_ROOT = Path(os.environ.get("APP_REPO_ROOT", Path(__file__).resolve().parent.parent))
STATIC_DIR = REPO_ROOT / "app" / "static"
SAMPLES_DIR = REPO_ROOT / "samples"
VAR_DIR = Path(os.environ.get("APP_VAR_DIR", REPO_ROOT / "var"))
JOBS_DIR = VAR_DIR / "jobs"
TMP_DIR = VAR_DIR / "tmp"

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
MAX_UPLOAD_BYTES = int(
    os.environ.get("MAX_UPLOAD_BYTES", str(512 * 1024 * 1024))
)  # 单次请求体上限 512 MiB（128 MiB 采样绰绰有余）

JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SAMPLE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# 下载分块与 wavcore 保持同一量级。
COPY_BLOCK = wavcore.BLOCK

ARC_DEBUG = bool(os.environ.get("ARC_DEBUG"))


def _dbg(*args) -> None:
    if ARC_DEBUG:
        sys.stderr.write("[dbg] " + " ".join(str(a) for a in args) + "\n")
        sys.stderr.flush()


if ARC_DEBUG:
    import faulthandler
    import signal

    faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)


# ---------------------------------------------------------------- multipart 流式解析

class MultipartError(Exception):
    """multipart 请求本身格式错误（区别于业务校验错误）。"""


class PushbackReader:
    """给流加一小块回推缓冲，供边界扫描使用。

    关键：底层若是 ``BufferedReader``（真实 socket 的 ``handler.rfile``），
    我们用 ``read1(n)`` 而不是 ``read(n)``。``read(n)`` 会循环读满 n 字节，
    当分段尾部剩余字节少于 n、而 HTTP keep-alive 又没有 EOF 时会永久阻塞；
    ``read1`` 至多发起一次底层读，有多少返回多少，正好适合滚动边界扫描。
    """

    def __init__(self, fp):
        self.fp = fp
        self._pushback = b""
        self._use_read1 = isinstance(fp, io.BufferedReader)

    def _raw_read(self, n: int) -> bytes:
        if self._use_read1:
            return self.fp.read1(n)
        return self.fp.read(n)

    def read(self, n=-1):
        if n is None or n < 0:
            if self._pushback:
                data, self._pushback = self._pushback, b""
                return data + self.fp.read()
            return self.fp.read()
        # 流式扫描约定：每次 read 至多返回一块可用数据，绝不为了凑满 n
        # 而发起可能阻塞的补齐读——调用方（头解析/边界扫描）会循环读取。
        if self._pushback:
            if len(self._pushback) <= n:
                data = self._pushback
                self._pushback = b""
            else:
                data = self._pushback[:n]
                self._pushback = self._pushback[n:]
            return data
        return self._raw_read(n)

    def unread(self, data: bytes) -> None:
        if data:
            self._pushback = data + self._pushback


def _skip_until_token(pb: PushbackReader, token: bytes, block: int = 65536) -> bool:
    """丢弃字节直到找到 token，并把 token 之后的字节回推。"""
    carry = b""
    keep_max = len(token) - 1
    while True:
        chunk = pb.read(block)
        if not chunk:
            return False
        data = carry + chunk
        idx = data.find(token)
        if idx >= 0:
            rest = data[idx + len(token) :]
            if rest:
                pb.unread(rest)
            return True
        keep = min(len(data), keep_max)
        carry = data[len(data) - keep :] if keep else b""


def _read_part_headers(pb: PushbackReader, max_header: int = 65536) -> dict:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = pb.read(4096)
        if not chunk:
            raise MultipartError("读取分段头时连接已结束，multipart 请求不完整。")
        buf += chunk
        if len(buf) > max_header:
            raise MultipartError("multipart 分段头超过 64 KiB 上限。")
    head, rest = buf.split(b"\r\n\r\n", 1)
    pb.unread(rest)
    headers = {}
    for line in head.split(b"\r\n"):
        if b":" in line:
            key, value = line.split(b":", 1)
            headers[key.strip().decode("latin-1").lower()] = (
                value.strip().decode("utf-8", "replace")
            )
    return headers


def _parse_content_disposition(value: str) -> tuple[str | None, str | None]:
    name = None
    filename = None
    m = re.search(r'name="([^"]*)"', value)
    if m:
        name = m.group(1)
    mstar = re.search(r"filename\*=([^;]+)", value, re.IGNORECASE)
    if mstar:
        raw = mstar.group(1).strip()
        if raw[:7].lower() == "utf-8''":
            from urllib.parse import unquote

            filename = unquote(raw[7:], encoding="utf-8")
    if filename is None:
        m = re.search(r'filename="([^"]*)"', value)
        if m and m.group(1):
            filename = m.group(1)
    return name, filename


def _copy_part_content(
    pb: PushbackReader, dst, delim: bytes, byte_limit: int
) -> int:
    """把分段正文复制到 dst，直到遇到 delim（``\\r\\n--boundary``）。

    采用滚动匹配，最多保留 ``len(delim)-1`` 字节尾巴，正文不会整段进内存。
    """
    carry = b""
    written = 0
    delim_len = len(delim)
    keep_max = delim_len - 1
    iterations = 0

    while True:
        iterations += 1
        chunk = pb.read(65536)
        if not chunk:
            _dbg("copy_part EOF after iterations=", iterations, "written=", written,
                 "carry=", len(carry), "pb_push=", len(pb._pushback))
            raise MultipartError(
                "上传内容在分段边界之前意外结束：multipart 请求不完整（文件可能未传完）。"
            )
        data = carry + chunk
        idx = data.find(delim)
        if idx >= 0:
            if written + idx > byte_limit:
                raise MultipartError(
                    f"上传文件超过单文件 {byte_limit // (1024 * 1024)} MiB 上限。"
                )
            if idx:
                dst.write(data[:idx])
            written += idx
            rest = data[idx + delim_len :]
            if rest:
                pb.unread(rest)
            _dbg("delimiter found iter=", iterations, "written=", written,
                 "rest_after_delim=", len(rest), "chunk=", len(chunk), "carry=", len(carry))
            return written

        keep = min(len(data), keep_max)
        safe_len = len(data) - keep
        if written + safe_len > byte_limit:
            raise MultipartError(
                f"上传文件超过单文件 {byte_limit // (1024 * 1024)} MiB 上限。"
            )
        if safe_len:
            dst.write(data[:safe_len])
            written += safe_len
        carry = data[safe_len:]
        if iterations % 64 == 0:
            _dbg("copy progress iter=", iterations, "written=", written, "carry=", len(carry))


def parse_multipart(handler: BaseHTTPRequestHandler, tmp_dir: Path) -> list[dict]:
    """流式解析 multipart/form-data；文件分段落盘，返回 part 描述列表。"""
    content_type = handler.headers.get("Content-Type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise MultipartError(
            "请求内容类型不是 multipart/form-data；请通过网页表单或 -F 上传文件。"
        )
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not m:
        raise MultipartError("multipart 请求缺少 boundary 参数。")
    boundary = (m.group(1) or m.group(2)).strip().encode("ascii")
    marker = b"--" + boundary
    _dbg("parse_multipart start, content-length=", handler.headers.get("Content-Length"),
         "boundary_len=", len(boundary), "rfile=", type(handler.rfile).__name__)

    pb = PushbackReader(handler.rfile)
    if not _skip_until_token(pb, marker):
        raise MultipartError("找不到 multipart 起始边界，请求体格式错误。")
    _dbg("leading marker found, pushback=", len(pb._pushback))

    tail = pb.read(2)
    _dbg("marker tail bytes=", tail)
    if tail == b"--":
        pb.read(2)  # 结束标记后的 CRLF
        return []
    if tail != b"\r\n":
        raise MultipartError("multipart 起始边界后的行结束符错误。")

    parts: list[dict] = []
    spooled: list[str] = []
    total = 0

    try:
        while True:
            headers = _read_part_headers(pb)
            name, filename = _parse_content_disposition(
                headers.get("content-disposition", "")
            )
            _dbg("part headers:", headers.get("content-disposition"), "pushback=", len(pb._pushback))
            if filename is not None:
                fd, tmp_path = tempfile.mkstemp(
                    prefix="up-part-", suffix=".part", dir=str(tmp_dir)
                )
                dst = os.fdopen(fd, "wb")
                spooled.append(tmp_path)
            else:
                dst = io.BytesIO()

            delim = b"\r\n" + marker
            size = _copy_part_content(pb, dst, delim, MAX_UPLOAD_BYTES - total)
            total += size
            dst.close()

            if filename is not None:
                parts.append(
                    {"name": name, "filename": filename, "path": tmp_path, "size": size}
                )
            else:
                parts.append(
                    {
                        "name": name,
                        "filename": None,
                        "data": dst.getvalue(),
                        "size": size,
                    }
                )

            tail = pb.read(2)
            _dbg("post-part tail=", tail, "total_size=", size)
            if tail == b"--":
                pb.read(2)  # 最终边界后的 CRLF
                _dbg("multipart parse complete, parts=", len(parts))
                break
            if tail != b"\r\n":
                raise MultipartError("multipart 分段结束标记格式错误。")
        return parts
    except Exception:
        for path in spooled:
            try:
                os.unlink(path)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------- 辅助

def content_disposition_header(filename: str) -> str:
    ascii_fallback = (
        filename.encode("ascii", "ignore").decode("ascii").replace('"', "_")
        or "download"
    )
    return (
        f"attachment; filename=\"{ascii_fallback}\"; "
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )


def sniff_magic(path: str, magic: bytes, n: int = 12) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(n).startswith(magic)
    except OSError:
        return False


def pick_split_part(parts: list[dict]) -> dict | None:
    aliases = {"wav", "file", "audio", "recording", "upload"}
    for p in parts:
        if p.get("filename") and p.get("name") in aliases and p.get("path"):
            return p
    for p in parts:
        if p.get("filename") and p.get("path") and sniff_magic(p["path"], wavcore.RIFF_MAGIC):
            return p
    for p in parts:
        if p.get("filename") and p.get("path"):
            return p
    return None


def pick_restore_parts(parts: list[dict]) -> tuple[dict | None, dict | None]:
    """按魔数优先分类试听件/留档；字段名作为兜底，兼容任意字段顺序。"""
    files = [p for p in parts if p.get("filename") and p.get("path")]

    preview = archive = None
    for p in files:
        if sniff_magic(p["path"], wavcore.ARCHIVE_MAGIC, 8):
            archive = p
        elif sniff_magic(p["path"], wavcore.RIFF_MAGIC, 12):
            preview = p

    preview_aliases = {"preview", "wav", "file", "audio", "preview_wav", "audition"}
    archive_aliases = {"archive", "arc", "rarc", "archive_file", "liudang", "dangan"}

    if preview is None:
        for p in files:
            if p is not archive and p.get("name") in preview_aliases:
                preview = p
                break
    if archive is None:
        for p in files:
            if p is not preview and p.get("name") in archive_aliases:
                archive = p
                break

    # 仍未确定时：按扩展名 / 顺序兜底（两个文件时）。
    if preview is None or archive is None:
        remaining = [p for p in files if p is not preview and p is not archive]
        for p in remaining:
            lower = (p.get("filename") or "").lower()
            if archive is None and lower.endswith((".rarc", ".arc")):
                archive = p
            elif preview is None and lower.endswith((".wav", ".wave")):
                preview = p
        if preview is None and archive is None and len(remaining) == 2:
            preview, archive = remaining[0], remaining[1]
        elif preview is None and remaining:
            preview = remaining[0]
        elif archive is None and remaining:
            archive = remaining[0]

    return preview, archive


# ---------------------------------------------------------------- HTTP 处理器

class ArchiveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # 静默默认访问日志以外的自定义日志（保留默认即可，这里仅统一前缀）。
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write(
            f"[archive-web] {self.address_string()} - {fmt % args}\n"
        )

    # ---- 响应工具 ----
    def _write_all(self, data: bytes) -> None:
        """把 data 全部写入 wfile，兼容裸 SocketIO 的部分写返回。"""
        view = memoryview(data)
        while view:
            written = self.wfile.write(view)
            if written is None:  # 某些缓冲流 write 返回 None
                written = len(view)
            if written <= 0:
                raise BrokenPipeError("wfile 写入返回 0")
            view = view[written:]

    def _send_json(self, status: int, obj: dict, extra_headers: dict | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        _dbg("_send_json enter status=", status, "body=", len(body))
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self._write_all(body)
            self.wfile.flush()
            _dbg("_send_json flushed")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            _dbg("_send_json broken pipe")

    def _send_bytes(self, status: int, data: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self._write_all(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_file(
        self,
        path: Path | str,
        download_name: str | None = None,
        content_type: str = "application/octet-stream",
        extra_headers: dict | None = None,
    ) -> bool:
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError:
            self._send_json(
                404,
                {"ok": False, "error": {"code": "FILE_MISSING", "message": "成品文件不存在或已被清理。"}},
            )
            return False

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            self.send_header("Content-Disposition", content_disposition_header(download_name))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            with open(path, "rb") as f:
                while True:
                    buf = f.read(COPY_BLOCK)
                    if not buf:
                        break
                    self._write_all(buf)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            return False
        return True

    def _send_error(self, exc: Exception) -> None:
        if isinstance(exc, wavcore.WavError):
            self._send_json(
                exc.status,
                {"ok": False, "error": {"code": exc.code, "message": exc.message}},
            )
            self.close_connection = True
            return
        if isinstance(exc, MultipartError):
            self._send_json(
                400,
                {"ok": False, "error": {"code": "MULTIPART_ERROR", "message": str(exc)}},
            )
            self.close_connection = True
            return
        traceback.print_exc()
        self._send_json(
            500,
            {
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": f"服务器内部错误：{exc}",
                },
            },
        )
        self.close_connection = True

    # ---- GET 路由 ----
    def do_GET(self) -> None:  # noqa: N802
        try:
            raw_path = urlsplit(self.path).path
            decoded = Path(raw_path).as_posix()

            if raw_path in ("/", "/index.html"):
                self._serve_static_file("index.html", "text/html; charset=utf-8")
                return
            if raw_path == "/app.js":
                self._serve_static_file("app.js", "application/javascript; charset=utf-8")
                return
            if raw_path == "/styles.css":
                self._serve_static_file("styles.css", "text/css; charset=utf-8")
                return
            if raw_path.startswith("/static/"):
                self._serve_static_file(raw_path[len("/static/") :])
                return
            if raw_path == "/healthz":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "recording-archive-web",
                        "format": "RARC1",
                        "version": "1.0.0",
                    },
                )
                return
            if raw_path == "/api/samples":
                self._handle_samples_list()
                return

            m = re.fullmatch(r"/api/jobs/([0-9a-f]{32})(?:/(download)/(preview|archive))?", raw_path)
            if m:
                job_id = m.group(1)
                kind = m.group(3)
                if kind is None:
                    self._handle_job_meta(job_id)
                else:
                    self._handle_job_download(job_id, kind)
                return

            if raw_path.startswith("/samples/"):
                name = raw_path[len("/samples/") :]
                if SAMPLE_NAME_RE.fullmatch(name):
                    self._handle_sample_download(name)
                    return

            self._send_json(
                404,
                {"ok": False, "error": {"code": "NOT_FOUND", "message": f"路径不存在：{decoded}"}},
            )
        except Exception as exc:  # noqa: BLE001
            self._send_error(exc)

    def _serve_static_file(self, rel: str, content_type: str | None = None) -> None:
        root = STATIC_DIR.resolve()
        target = (STATIC_DIR / rel).resolve()
        if root not in target.parents and target != root:
            self._send_json(403, {"ok": False, "error": {"code": "FORBIDDEN", "message": "非法路径。"}})
            return
        if not target.is_file():
            self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "静态资源不存在。"}})
            return
        if content_type is None:
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if target.suffix in (".html", ".js", ".css"):
                ctype += "; charset=utf-8"
        else:
            ctype = content_type
        self._send_bytes(200, target.read_bytes(), ctype)

    def _handle_samples_list(self) -> None:
        items = []
        if SAMPLES_DIR.is_dir():
            for p in sorted(SAMPLES_DIR.iterdir()):
                if p.is_file() and p.suffix.lower() in (".wav", ".rarc"):
                    items.append(
                        {
                            "name": p.name,
                            "size": p.stat().st_size,
                            "url": f"/samples/{quote(p.name)}",
                        }
                    )
        self._send_json(200, {"ok": True, "samples": items})

    def _handle_sample_download(self, name: str) -> None:
        target = (SAMPLES_DIR / name).resolve()
        root = SAMPLES_DIR.resolve()
        if root not in target.parents or not target.is_file():
            self._send_json(404, {"ok": False, "error": {"code": "SAMPLE_NOT_FOUND", "message": f"样例不存在：{name}"}})
            return
        ctype = "audio/wav" if target.suffix.lower() == ".wav" else "application/octet-stream"
        self._send_file(target, download_name=name, content_type=ctype)

    def _job_dir(self, job_id: str) -> Path | None:
        if not JOB_ID_RE.fullmatch(job_id):
            return None
        job_dir = (JOBS_DIR / job_id).resolve()
        root = JOBS_DIR.resolve()
        if root not in job_dir.parents:
            return None
        return job_dir

    def _load_meta(self, job_id: str) -> dict | None:
        job_dir = self._job_dir(job_id)
        if job_dir is None:
            return None
        meta_path = job_dir / "meta.json"
        if not meta_path.is_file():
            return None
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _handle_job_meta(self, job_id: str) -> None:
        meta = self._load_meta(job_id)
        if meta is None:
            self._send_json(404, {"ok": False, "error": {"code": "JOB_NOT_FOUND", "message": "拆分任务不存在或已过期清理。"}})
            return
        self._send_json(200, {"ok": True, "job": meta})

    def _handle_job_download(self, job_id: str, kind: str) -> None:
        meta = self._load_meta(job_id)
        if meta is None:
            self._send_json(404, {"ok": False, "error": {"code": "JOB_NOT_FOUND", "message": "拆分任务不存在或已过期清理。"}})
            return
        entry = meta.get(kind)
        if not entry or entry.get("file") not in ("preview.wav", "archive.rarc"):
            self._send_json(404, {"ok": False, "error": {"code": "BAD_KIND", "message": "下载类型只能是 preview 或 archive。"}})
            return
        job_dir = self._job_dir(job_id)
        target = (job_dir / entry["file"]).resolve()
        if job_dir is None or job_dir not in target.parents or not target.is_file():
            self._send_json(404, {"ok": False, "error": {"code": "FILE_MISSING", "message": "成品文件缺失。"}})
            return
        ctype = "audio/wav" if kind == "preview" else "application/octet-stream"
        self._send_file(target, download_name=entry.get("download_name", entry["file"]), content_type=ctype)

    # ---- POST 路由 ----
    def do_POST(self) -> None:  # noqa: N802
        try:
            raw_path = urlsplit(self.path).path
            if raw_path in ("/api/split", "/split"):
                self._handle_split()
            elif raw_path in ("/api/restore", "/restore"):
                self._handle_restore()
            else:
                self._send_json(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": f"接口不存在：{raw_path}"}})
        except Exception as exc:  # noqa: BLE001
            self._send_error(exc)

    def _check_content_length(self) -> bool:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_UPLOAD_BYTES:
            self._send_json(
                413,
                {
                    "ok": False,
                    "error": {
                        "code": "FILE_TOO_LARGE",
                        "message": f"上传请求体 {length} 字节超过上限 {MAX_UPLOAD_BYTES} 字节。",
                    },
                },
            )
            self.close_connection = True
            return False
        return True

    def _cleanup_parts(self, parts: list[dict]) -> None:
        for p in parts:
            path = p.get("path")
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def _handle_split(self) -> None:
        if not self._check_content_length():
            return
        parts = parse_multipart(self, TMP_DIR)
        _dbg("split handler: parsed parts=", [(p.get("name"), p.get("size")) for p in parts])
        registry = wavcore.TempRegistry()
        for p in parts:
            if p.get("path"):
                registry.add(p["path"])
        try:
            part = pick_split_part(parts)
            if part is None:
                raise wavcore.WavError(
                    "UPLOAD_FIELD_MISSING",
                    "没有收到 WAV 文件：请在“① 拆分归档”中选择一个 16 位 PCM RIFF/WAVE 文件后再提交。",
                )
            _dbg("split handler: core start path=", part.get("path"), "size=", part.get("size"))
            meta = wavcore.split_wav(
                part["path"],
                part.get("filename") or "recording.wav",
                JOBS_DIR,
                tmp_dir=TMP_DIR,
                registry=registry,
            )
            _dbg("split handler: core done job=", meta["job_id"])
            self._send_json(200, {"ok": True, "job": meta})
            _dbg("split handler: response returned")
        except Exception:
            registry.cleanup()
            raise
        finally:
            self._cleanup_parts(parts)

    def _handle_restore(self) -> None:
        if not self._check_content_length():
            return
        parts = parse_multipart(self, TMP_DIR)
        registry = wavcore.TempRegistry()
        for p in parts:
            if p.get("path"):
                registry.add(p["path"])
        out_path: str | None = None
        try:
            preview, archive = pick_restore_parts(parts)
            if preview is None:
                raise wavcore.WavError(
                    "PREVIEW_MISSING",
                    "缺少试听 WAV：请同时选择拆分下载的“试听 WAV（仅 fmt+data）”。",
                )
            if archive is None:
                raise wavcore.WavError(
                    "ARCHIVE_MISSING",
                    "缺少留档文件：请同时选择拆分下载的“场记留档（.rarc，不含采样数据）”。",
                )
            out_path, stem, info = wavcore.restore_files(
                preview["path"],
                archive["path"],
                TMP_DIR,
                work_dir=TMP_DIR,
                registry=registry,
                consume_preview=True,
            )
            download_name = f"{stem}-还原.wav"
            self._send_file(
                out_path,
                download_name=download_name,
                content_type="audio/wav",
                extra_headers={
                    "X-Restore-Size": str(info["size"]),
                    "X-Restore-Sha256": info["sha256"],
                    "Access-Control-Expose-Headers": "X-Restore-Size, X-Restore-Sha256",
                },
            )
        except Exception:
            registry.cleanup()
            raise
        finally:
            if out_path:
                try:
                    os.unlink(out_path)
                except OSError:
                    pass
            registry.cleanup()
            self._cleanup_parts(parts)


# ---------------------------------------------------------------- 启动

def _ensure_dirs() -> None:
    for d in (VAR_DIR, JOBS_DIR, TMP_DIR, STATIC_DIR, SAMPLES_DIR):
        d.mkdir(parents=True, exist_ok=True)


def main() -> int:
    _ensure_dirs()
    server = ThreadingHTTPServer((HOST, PORT), ArchiveHandler)
    server.daemon_threads = True
    print(
        f"[archive-web] 录音档案网页已启动：http://{HOST}:{PORT} "
        f"(VAR_DIR={VAR_DIR})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[archive-web] 收到中断，正在关闭…", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
