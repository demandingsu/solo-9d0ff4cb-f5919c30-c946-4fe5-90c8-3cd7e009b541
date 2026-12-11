"""录音档案拆分 / 还原核心（纯标准库、全流式）。

工作流
------
1. ``split_wav`` 接收一块 ``fmt `` 与一块 ``data`` 的 16 位 PCM RIFF/WAVE
   （允许夹带 LIST/INFO、自定义备注等其它块），产出：

   - ``preview.wav``：只含 ``fmt `` 与 ``data`` 两块的规范试听 WAV，
     两块的原始字节（块头、长度字段、载荷、填充）与原档完全一致；
   - ``archive.rarc``：RARC1 留档容器，**不含任何采样数据**。它按原档块顺序
     保存“块清单”：fmt/data 为引用记录（还原时从试听件取字节），
     其余块（场记、设备备注等）连同块头逐字节保存，尾部杂散字节也保存。

2. ``restore_files`` 读回试听 WAV 与留档容器，先做结构与摘要校验
   （魔数、块越界、记录区摘要、fmt/data 原始块 SHA-256），再按原顺序重组，
   最后用整档 SHA-256 确认与原档逐字节相同。

内存约束：所有文件复制/哈希都以 :data:`BLOCK` 小块进行，128 MiB 采样
不会被整体读入进程内存。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator, Optional

# ---------------------------------------------------------------- 常量

RIFF_MAGIC = b"RIFF"
WAVE_MAGIC = b"WAVE"
FMT_ID = b"fmt "
DATA_ID = b"data"

#: 留档容器魔数（8 字节）。选错文件（例如把试听 WAV 当留档）会报魔数错误。
ARCHIVE_MAGIC = b"RARCARC1"
ARCHIVE_VERSION = 1

#: 记录类型
KIND_FMT_REF = 1      # fmt 块：字节在试听 WAV 中
KIND_DATA_REF = 2     # data 块：字节在试听 WAV 中（采样数据不进留档）
KIND_RAW_CHUNK = 3    # 其它 RIFF 块：整条原始块保存在留档中
KIND_TRAILER = 4      # RIFF 信封之外的尾部字节（为保证逐字节还原而保存）

#: 固定头部结构（小端，无对齐填充）。字段顺序见 HEADER_FIELDS。
HEADER_FORMAT = (
    "<8sHHIQ"          # magic, version, header_size, flags, original_size
    "III"              # riff_size, fmt_size, data_size
    "HH"               # audio_format, channels
    "II"               # sample_rate, byte_rate
    "HH"               # block_align, bits_per_sample
    "32s32s32s32s"     # sha_fmt_raw, sha_data_raw, sha_original, sha_records
    "I"                # record_count
    "128s"             # original_name (UTF-8, NUL 填充)
)
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 312

HEADER_FIELDS = (
    "magic", "version", "header_size", "flags", "original_size",
    "riff_size", "fmt_size", "data_size",
    "audio_format", "channels", "sample_rate", "byte_rate",
    "block_align", "bits_per_sample",
    "sha_fmt_raw", "sha_data_raw", "sha_original", "sha_records",
    "record_count", "original_name",
)

RECORD_HEADER = struct.Struct("<BBI")  # kind, reserved/flags, blob_len
RECORD_HEADER_SIZE = RECORD_HEADER.size  # 6

#: 流式复制 / 哈希块大小（256 KiB）。
BLOCK = 256 * 1024

MAX_NAME_BYTES = 128


class WavError(Exception):
    """面向网页的可预期错误；``code`` 用于程序判断，``message`` 为中文原因。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------- 临时文件登记

class TempRegistry:
    """记录“当次处理新增”的文件，失败时一次性清理。

    成功时用 :meth:`forget` 移出登记（成品由调用方发送并负责删除），
    失败时 :meth:`cleanup` 删除全部登记项——保证报错当次不留残缺文件。
    """

    def __init__(self) -> None:
        self._paths: list[str] = []

    def add(self, path: str | os.PathLike) -> None:
        p = os.fspath(path)
        if p not in self._paths:
            self._paths.append(p)

    def forget(self, path: str | os.PathLike) -> None:
        p = os.fspath(path)
        if p in self._paths:
            self._paths.remove(p)

    def cleanup(self) -> None:
        for p in list(self._paths):
            try:
                os.unlink(p)
            except OSError:
                pass
        self._paths.clear()


# ---------------------------------------------------------------- 小工具

def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(BLOCK)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def sanitize_stem(name: str) -> str:
    """把原始文件名清理成可安全用于下载文件名的主干。"""
    stem = Path(name or "recording").stem
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", stem).strip().strip(".")
    return stem[:80] or "recording"


def _read_exact(fp: BinaryIO, n: int, code: str, message: str) -> bytes:
    """读满 n 字节；提前 EOF 时抛指定 WavError。"""
    chunks = []
    remaining = n
    while remaining > 0:
        buf = fp.read(remaining)
        if not buf:
            raise WavError(code, message)
        chunks.append(buf)
        remaining -= len(buf)
    return b"".join(chunks)


def _copy_through(
    src: BinaryIO,
    dst: Optional[BinaryIO],
    length: int,
    hasher: Optional["hashlib._Hash"] = None,
) -> None:
    """从 src 复制恰好 length 字节到 dst（可为 None），并可选喂给 hasher。"""
    remaining = length
    while remaining > 0:
        buf = src.read(min(BLOCK, remaining))
        if not buf:
            raise WavError(
                "CHUNK_OUT_OF_BOUNDS",
                "块越界：读取块内容时遇到文件结束，声明长度超出了实际文件（文件已截断或长度字段损坏）。",
            )
        if dst is not None:
            dst.write(buf)
        if hasher is not None:
            hasher.update(buf)
        remaining -= len(buf)


def _drain(fp: BinaryIO, length: int, hasher: "hashlib._Hash") -> None:
    """跳过（并哈希）length 字节。"""
    _copy_through(fp, None, length, hasher)


# ---------------------------------------------------------------- 原地重排（低峰值落盘）

def _ensure_range_allocated(fh: BinaryIO, offset: int, length: int) -> None:
    """在扩展/搬移前为区间预留磁盘块，避免后续重写造成重复分配与峰值翻倍。

    优先 ``posix_fallocate`` 预分配（文件系统支持时不会写入零数据块）；
    不支持则退回 ``ftruncate`` 扩展（稀疏文件，后续写入只占一次空间）。
    """
    if length <= 0:
        return
    end = offset + length
    try:
        os.posix_fallocate(fh.fileno(), offset, length)
        return
    except (AttributeError, OSError):
        pass
    cur = fh.seek(0, os.SEEK_END)
    if cur < end:
        fh.truncate(end)


def _copy_range(
    src: BinaryIO, dst: BinaryIO, offset: int, length: int,
    hasher: Optional["hashlib._Hash"] = None,
) -> None:
    """从 src 的 offset 起复制 length 字节到 dst（同一文件时由调用方保证方向安全）。"""
    src.seek(offset)
    remaining = length
    while remaining > 0:
        buf = src.read(min(BLOCK, remaining))
        if not buf:
            raise WavError(
                "CHUNK_OUT_OF_BOUNDS",
                "块越界：重排时读取块内容遇到文件结束，文件已截断。",
            )
        dst.write(buf)
        if hasher is not None:
            hasher.update(buf)
        remaining -= len(buf)


@contextmanager
def staged_temp_file(
    dest_path: str | os.PathLike,
    out_dir: str | os.PathLike,
    registry: Optional[TempRegistry],
) -> Iterator[tuple[BinaryIO, str]]:
    """在 ``out_dir`` 建临时文件，退出时原子替换到 ``dest_path``。

    临时文件建在**目标所在目录**（同一文件系统，rename 保持原子），用
    ``os.replace`` 落位，因此成品在完成写入前绝不会以最终文件名出现；
    异常时临时文件必被删除。
    """
    dest_path = os.fspath(dest_path)
    dest_dir = os.path.dirname(dest_path) or "."
    os.makedirs(dest_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="staged-", suffix=".part", dir=dest_dir)
    if registry is not None:
        registry.add(tmp_path)
    fp = os.fdopen(fd, "w+b")
    try:
        yield fp, tmp_path
        fp.flush()
        os.fsync(fp.fileno())
        fp.close()
        os.replace(tmp_path, dest_path)
        if registry is not None:
            registry.forget(tmp_path)
    except BaseException:
        try:
            fp.close()
        except OSError:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        if registry is not None:
            registry.forget(tmp_path)
        raise


def _move_range_in_place(fh: BinaryIO, src_off: int, length: int, dst_off: int) -> None:
    """在同一文件内把 ``[src_off, src_off+length)`` 搬到 ``dst_off``。

    逐块“先读后写”，并根据方向选择前向/后向遍历，因此源区间与目标区间
    重叠也不会破坏尚未读取的字节；内存里只保留一个块。
    写入前会为目标区间预分配磁盘块，否则“写新块 + 延迟释放旧块”会让文件
    系统瞬时保留两份数据，磁盘峰值翻倍。
    """
    if src_off == dst_off or length == 0:
        return
    _ensure_range_allocated(fh, dst_off, length)
    if dst_off < src_off:
        pos = 0
        while pos < length:
            step = min(BLOCK, length - pos)
            fh.seek(src_off + pos)
            buf = fh.read(step)
            if len(buf) != step:
                raise WavError("CHUNK_OUT_OF_BOUNDS", "块越界：原地重排时文件意外结束。")
            fh.seek(dst_off + pos)
            fh.write(buf)
            pos += step
    else:
        pos = length
        while pos > 0:
            step = min(BLOCK, pos)
            pos -= step
            fh.seek(src_off + pos)
            buf = fh.read(step)
            if len(buf) != step:
                raise WavError("CHUNK_OUT_OF_BOUNDS", "块越界：原地重排时文件意外结束。")
            fh.seek(dst_off + pos)
            fh.write(buf)


def compact_wav_in_place(
    path: str | os.PathLike,
    info: WavInfo,
    tmp_dir: str | os.PathLike,
    registry: Optional[TempRegistry] = None,
) -> int:
    """把已解析的原档原地改写为“仅 fmt + data”的规范试听 WAV。

    不复制采样数据：fmt/data 两个原始块通过区间重排在文件内部挪到
    RIFF 头之后（fmt 在前、data 在后），再把文件截断到新长度。
    无论原档中 data 是否排在 fmt 之前都成立；唯一额外落盘是 fmt 块
    （通常 24 字节）的临时转存，远小于采样本体。
    返回新文件大小。
    """
    assert info.fmt is not None and info.data is not None
    path = os.fspath(path)
    fmt, data = info.fmt, info.data
    fmt_off = 12
    data_off = 12 + fmt.raw_len
    new_riff_size = 4 + fmt.raw_len + data.raw_len
    new_size = 12 + fmt.raw_len + data.raw_len
    file_size = info.file_size

    needs_fmt_spill = fmt.offset != fmt_off  # fmt 不在目标位置：先转存，避免被 data 覆盖
    spill_path: Optional[str] = None
    try:
        if needs_fmt_spill:
            fd, spill_path = tempfile.mkstemp(
                prefix="fmt-spill-", suffix=".bin", dir=os.fspath(tmp_dir)
            )
            if registry is not None:
                registry.add(spill_path)
            with os.fdopen(fd, "wb") as sp:
                with open(path, "rb") as src:
                    _copy_range(src, sp, fmt.offset, fmt.raw_len)
                sp.flush()
                os.fsync(sp.fileno())

        with open(path, "r+b") as f:
            # data 目标区若与 fmt 源区重叠，fmt 已安全转存到临时文件；
            # 此时可放心把 data 原地搬到位，再把 fmt 写入最前面的位置。
            _move_range_in_place(f, data.offset, data.raw_len, data_off)
            if needs_fmt_spill:
                f.seek(fmt_off)
                with open(spill_path, "rb") as sp:
                    remaining = fmt.raw_len
                    while remaining > 0:
                        buf = sp.read(min(BLOCK, remaining))
                        if not buf:
                            raise WavError(
                                "INTERNAL_ERROR", "fmt 临时转存不完整。"
                            )
                        f.write(buf)
                        remaining -= len(buf)
            f.seek(0)
            f.write(RIFF_MAGIC + struct.pack("<I", new_riff_size) + WAVE_MAGIC)
            f.flush()
            os.fsync(f.fileno())
            if new_size != file_size:
                f.truncate(new_size)
    finally:
        if spill_path is not None:
            try:
                os.unlink(spill_path)
            except OSError:
                pass
            if registry is not None:
                registry.forget(spill_path)
    return new_size


# ---------------------------------------------------------------- WAV 解析

@dataclass
class Chunk:
    index: int
    cid: bytes
    offset: int          # 块起始偏移（chunk id 处）
    size: int             # 声明的载荷字节数
    pad: int              # 奇数载荷的填充字节（0/1）
    raw_len: int          # 整条原始块长度 = 8 + size + pad
    raw_sha: bytes        # 整条原始块（含块头与填充）的 SHA-256
    payload_offset: int


@dataclass
class WavInfo:
    path: str
    file_size: int
    riff_size: int
    riff_end: int
    chunks: list[Chunk]
    full_sha: bytes
    trailing_len: int
    fmt: Optional[Chunk] = None
    data: Optional[Chunk] = None
    fmt_params: dict = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.fmt_params is None:
            self.fmt_params = {}


def analyze_wav(path: str | os.PathLike) -> WavInfo:
    """单遍顺序扫描 WAV，校验魔数与块边界并计算各摘要。

    不把任何块整体读入内存；fmt 参数从 fmt 块前 40 字节中解出。
    """
    path = os.fspath(path)
    try:
        file_size = os.path.getsize(path)
    except OSError as exc:
        raise WavError("FILE_UNREADABLE", f"无法读取上传的录音文件：{exc}") from exc

    h_full = hashlib.sha256()
    chunks: list[Chunk] = []
    fmt_chunk: Optional[Chunk] = None
    data_chunk: Optional[Chunk] = None
    fmt_params: dict = {}

    with open(path, "rb") as f:
        head = _read_exact(
            f, 12, "BAD_MAGIC",
            "文件不足 12 字节，连 RIFF/WAVE 头部都不完整，不是有效的 WAV 录音。",
        )
        h_full.update(head)

        if head[:4] != RIFF_MAGIC:
            raise WavError(
                "NOT_RIFF_MAGIC",
                "魔数错误：文件开头 4 字节不是 “RIFF”，无法按 RIFF/WAVE 录音处理。"
                "请确认上传的是本流程接收的 16 位 PCM WAV 文件，而不是改名的其它文件。",
            )
        riff_size = struct.unpack_from("<I", head, 4)[0]
        if head[8:12] != WAVE_MAGIC:
            raise WavError(
                "NOT_WAVE_MAGIC",
                "魔数错误：“RIFF” 之后的格式标识不是 “WAVE”，不是 WAVE 录音文件。",
            )

        riff_end = 8 + riff_size
        if riff_end > file_size:
            raise WavError(
                "RIFF_OUT_OF_BOUNDS",
                f"块越界/文件截断：RIFF 长度字段声明录音应结束于偏移 {riff_end}（RIFF 长度 "
                f"{riff_size} 字节），但文件实际只有 {file_size} 字节。录音未传完整或头部长度被损坏，"
                "本次无法拆分。",
            )

        offset = 12
        index = 0
        while offset < riff_end:
            index += 1
            hdr = _read_exact(
                f, 8, "CHUNK_OUT_OF_BOUNDS",
                f"块越界：读取第 {index} 个块的 8 字节块头时文件已结束"
                f"（RIFF 范围结束于偏移 {riff_end}），文件已截断。",
            )
            h_full.update(hdr)

            cid = hdr[:4]
            size = struct.unpack_from("<I", hdr, 4)[0]
            pad = size & 1
            raw_len = 8 + size + pad
            end = offset + raw_len
            if end > riff_end:
                label = cid.decode("latin-1", "replace").strip() or "(不可见)"
                raise WavError(
                    "CHUNK_OUT_OF_BOUNDS",
                    f"块越界：第 {index} 个块 “{label}” 声明载荷 {size} 字节，"
                    f"加上块头与填充后结束于偏移 {end}，超出 RIFF 范围（结束于 {riff_end}）。"
                    "该块长度字段损坏或录音被截断，本次无法处理。",
                )

            h_raw = hashlib.sha256()
            h_raw.update(hdr)

            fmt_prefix = b""
            remaining = size
            while remaining > 0:
                buf = f.read(min(BLOCK, remaining))
                if not buf:
                    raise WavError(
                        "CHUNK_OUT_OF_BOUNDS",
                        f"块越界：块 “{cid.decode('latin-1', 'replace')}” 的载荷读取中途遇到文件结束，"
                        "文件已截断。",
                    )
                h_full.update(buf)
                h_raw.update(buf)
                if cid == FMT_ID and len(fmt_prefix) < 40:
                    fmt_prefix += buf[: 40 - len(fmt_prefix)]
                remaining -= len(buf)

            if pad:
                pad_byte = _read_exact(
                    f, 1, "CHUNK_OUT_OF_BOUNDS",
                    f"块越界：块 “{cid.decode('latin-1', 'replace')}” 的奇数字节填充缺失。",
                )
                h_full.update(pad_byte)
                h_raw.update(pad_byte)

            if cid == FMT_ID:
                if size < 16:
                    raise WavError(
                        "BAD_FMT",
                        f"fmt 块长度只有 {size} 字节，少于 16 字节 PCM 基础参数，无法识别录音格式。",
                    )
                (
                    audio_format,
                    channels,
                    sample_rate,
                    byte_rate,
                    block_align,
                    bits_per_sample,
                ) = struct.unpack_from("<HHIIHH", fmt_prefix, 0)
                fmt_params = {
                    "audio_format": audio_format,
                    "channels": channels,
                    "sample_rate": sample_rate,
                    "byte_rate": byte_rate,
                    "block_align": block_align,
                    "bits_per_sample": bits_per_sample,
                }

            chunk = Chunk(
                index=index,
                cid=cid,
                offset=offset,
                size=size,
                pad=pad,
                raw_len=raw_len,
                raw_sha=h_raw.digest(),
                payload_offset=offset + 8,
            )
            chunks.append(chunk)

            if cid == FMT_ID:
                if fmt_chunk is not None:
                    raise WavError(
                        "MULTIPLE_FMT",
                        "发现多个 fmt 块：本流程要求 fmt 块恰好一块，请整理录音后再提交。",
                    )
                fmt_chunk = chunk
            elif cid == DATA_ID:
                if data_chunk is not None:
                    raise WavError(
                        "MULTIPLE_DATA",
                        "发现多个 data 块：本流程要求 data 块恰好一块，请先合并采样数据后再提交。",
                    )
                data_chunk = chunk

            offset = end

        # RIFF 信封之后若有尾部杂散字节，也计入整档摘要并作为 TRAILER 记录保存，
        # 以保证重组结果与原档逐字节一致。
        trailing_len = file_size - riff_end
        if trailing_len > 0:
            remaining = trailing_len
            while remaining > 0:
                buf = f.read(min(BLOCK, remaining))
                if not buf:
                    break
                h_full.update(buf)
                remaining -= len(buf)

    return WavInfo(
        path=path,
        file_size=file_size,
        riff_size=riff_size,
        riff_end=riff_end,
        chunks=chunks,
        full_sha=h_full.digest(),
        trailing_len=trailing_len,
        fmt=fmt_chunk,
        data=data_chunk,
        fmt_params=fmt_params,
    )


def require_pcm16(info: WavInfo) -> None:
    p = info.fmt_params
    tag = p.get("audio_format")
    bits = p.get("bits_per_sample")
    if tag != 1:
        raise WavError(
            "UNSUPPORTED_FORMAT",
            f"仅接收 16 位线性 PCM（fmt 的 wFormatTag=1）；该录音的格式标记为 {tag}"
            "（0xFFFE 为 extensible、3 为 IEEE float 等），请先转成 16 位 PCM WAV。",
        )
    if bits != 16:
        raise WavError(
            "UNSUPPORTED_FORMAT",
            f"仅接收 16 位 PCM；该录音 fmt 声明位深为 {bits} 位，请转换为 16 位后再拆分。",
        )


# ---------------------------------------------------------------- 拆分

def _write_ref_record(a: BinaryIO, body_hash: "hashlib._Hash", kind: int) -> None:
    rec = RECORD_HEADER.pack(kind, 0, 0)
    a.write(rec)
    body_hash.update(rec)


def _write_raw_record(
    a: BinaryIO,
    body_hash: "hashlib._Hash",
    kind: int,
    src: BinaryIO,
    offset: int,
    length: int,
) -> None:
    rec = RECORD_HEADER.pack(kind, 0, length)
    a.write(rec)
    body_hash.update(rec)
    src.seek(offset)
    _copy_through(src, a, length, body_hash)


def _chunk_role(cid: bytes) -> str:
    table = {
        FMT_ID: "格式块 fmt",
        DATA_ID: "采样数据块 data",
        b"LIST": "列表块 LIST（通常含场记/信息）",
        b"INFO": "信息块 INFO",
        b"fact": "事实块 fact",
        b"JUNK": "填充块 JUNK",
        b"PADS": "填充块 PADS",
        b"EQPT": "设备备注块 EQPT",
        b"NOTE": "备注块 NOTE",
    }
    return table.get(cid, f"备注/自定义块 {cid.decode('latin-1', 'replace').strip()}")


def split_wav(
    src_path: str | os.PathLike,
    original_filename: str,
    jobs_dir: str | os.PathLike,
    tmp_dir: str | os.PathLike | None = None,
    registry: TempRegistry | None = None,
    consume_source: bool = True,
) -> dict:
    """拆分原档，在 ``jobs_dir/<job_id>/`` 下生成 preview.wav 与 archive.rarc。

    落盘峰值：先把上传的原档“就地”改写为试听 WAV（区间重排 + 截断，不复制采样），
    再把其移入任务目录；因此整个请求不会同时存在两份 128 MiB 采样。
    上传件若被就地产出试听件，``src_path`` 在返回后即成为成品文件（已被移走）。

    成功返回可直接序列化给网页的元信息字典；失败抛 :class:`WavError`，
    由 ``registry`` 记录并清理当次新增的全部临时文件。
    """
    info = analyze_wav(src_path)
    if info.fmt is None:
        raise WavError(
            "NO_FMT",
            "缺少 fmt 块：该 WAV 中没有 fmt 块，无法识别采样格式；本流程要求 fmt 与 data 各一块。",
        )
    if info.data is None:
        raise WavError(
            "NO_DATA",
            "缺少 data 块：该 WAV 中没有采样数据块；本流程要求 fmt 与 data 各一块。",
        )
    require_pcm16(info)

    fmt = info.fmt
    data = info.data
    params = info.fmt_params
    stem = sanitize_stem(original_filename)
    work_dir = Path(tmp_dir) if tmp_dir is not None else Path(jobs_dir)

    job_id = uuid.uuid4().hex
    job_dir = Path(jobs_dir) / job_id
    job_dir.mkdir(parents=True, exist_ok=False)
    preview_path = job_dir / "preview.wav"
    archive_path = job_dir / "archive.rarc"

    try:
        # ---- 留档容器：固定头占位 + 顺序记录（只含非采样块，体积极小）----
        name_field = original_filename.encode("utf-8")[:MAX_NAME_BYTES].ljust(
            MAX_NAME_BYTES, b"\0"
        )
        record_count = len(info.chunks) + (1 if info.trailing_len else 0)
        body_hash = hashlib.sha256()

        with staged_temp_file(archive_path, work_dir, registry) as (a, _tmp):
            a.write(b"\0" * HEADER_SIZE)  # 头部最后回填
            with open(src_path, "rb") as s:
                for ch in info.chunks:
                    if ch.cid == FMT_ID:
                        _write_ref_record(a, body_hash, KIND_FMT_REF)
                    elif ch.cid == DATA_ID:
                        _write_ref_record(a, body_hash, KIND_DATA_REF)
                    else:
                        _write_raw_record(
                            a, body_hash, KIND_RAW_CHUNK, s, ch.offset, ch.raw_len
                        )
                if info.trailing_len:
                    _write_raw_record(
                        a,
                        body_hash,
                        KIND_TRAILER,
                        s,
                        info.riff_end,
                        info.trailing_len,
                    )

            header = struct.pack(
                HEADER_FORMAT,
                ARCHIVE_MAGIC,
                ARCHIVE_VERSION,
                HEADER_SIZE,
                0,
                info.file_size,
                info.riff_size,
                fmt.size,
                data.size,
                params["audio_format"],
                params["channels"],
                params["sample_rate"],
                params["byte_rate"],
                params["block_align"],
                params["bits_per_sample"],
                fmt.raw_sha,
                data.raw_sha,
                info.full_sha,
                body_hash.digest(),
                record_count,
                name_field,
            )
            a.seek(0)
            a.write(header)

        # ---- 试听 WAV：把上传件就地产物化，再移入任务目录 ----
        # 该操作不复制采样（只在文件内部重排），因此落盘峰值不增加第二份 128 MiB 采样。
        if consume_source:
            # 上传件是一次性临时文件：就地产物化后直接移入任务目录，
            # 全程只有一份采样落盘。
            preview_size = compact_wav_in_place(src_path, info, work_dir, registry)
            os.replace(os.fspath(src_path), preview_path)
            if registry is not None:
                registry.forget(src_path)
        else:
            # 进程内调用方保留源文件：先原子复制出成品，再就地压缩为 fmt+data。
            with staged_temp_file(preview_path, work_dir, registry) as (out, _tmp):
                with open(src_path, "rb") as s:
                    _copy_through(s, out, info.file_size)
            preview_size = compact_wav_in_place(preview_path, info, work_dir, registry)

        duration = (
            data.size / params["byte_rate"] if params.get("byte_rate") else None
        )
        meta = {
            "job_id": job_id,
            "created_at": time.time(),
            "original_filename": original_filename,
            "stem": stem,
            "preview": {
                "file": "preview.wav",
                "download_name": f"{stem}-试听.wav",
                "size": preview_size,
                "sha256": sha256_file(preview_path),
            },
            "archive": {
                "file": "archive.rarc",
                "download_name": f"{stem}-场记留档.rarc",
                "size": archive_path.stat().st_size,
                "sha256": sha256_file(archive_path),
            },
            "source": {
                "filename": original_filename,
                "size": info.file_size,
                "riff_size": info.riff_size,
                "sha256": info.full_sha.hex(),
            },
            "format": params,
            "duration_seconds": round(duration, 3) if duration is not None else None,
            "data_size": data.size,
            "trailing_bytes": info.trailing_len,
            "chunks": [
                {
                    "index": ch.index,
                    "id": ch.cid.decode("latin-1", "replace"),
                    "size": ch.size,
                    "raw_length": ch.raw_len,
                    "role": _chunk_role(ch.cid),
                    "is_notes": ch.cid not in (FMT_ID, DATA_ID),
                }
                for ch in info.chunks
            ],
            "notes_chunk_count": sum(
                1 for ch in info.chunks if ch.cid not in (FMT_ID, DATA_ID)
            ),
        }
        (job_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return meta
    except WavError:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise


# ---------------------------------------------------------------- 还原

@dataclass
class ArchiveRecord:
    kind: int
    blob_offset: Optional[int]  # RAW/TRAILER 记录内容在留档文件中的绝对偏移
    blob_len: int


def _unpack_header(raw: bytes) -> dict:
    values = struct.unpack(HEADER_FORMAT, raw)
    hdr = dict(zip(HEADER_FIELDS, values))
    hdr["original_name"] = (
        hdr["original_name"].rstrip(b"\0").decode("utf-8", "replace")
    )
    return hdr


def read_archive_header(archive_path: str | os.PathLike) -> dict:
    with open(archive_path, "rb") as f:
        raw = _read_exact(
            f,
            HEADER_SIZE,
            "ARCHIVE_CORRUPT",
            f"留档文件损坏：文件不足 {HEADER_SIZE} 字节，缺少完整的 RARC1 头部"
            "（可能被截断或不是留档文件）。",
        )
    hdr = _unpack_header(raw)
    if hdr["magic"] != ARCHIVE_MAGIC:
        raise WavError(
            "ARCHIVE_BAD_MAGIC",
            "魔数错误：留档文件开头不是 “RARCARC1”，它不是本流程拆分生成的留档文件"
            "（请确认选择的是下载得到的“场记留档 .rarc”，而不是试听 WAV 或其它文件）。",
        )
    if hdr["version"] != ARCHIVE_VERSION or hdr["header_size"] != HEADER_SIZE:
        raise WavError(
            "ARCHIVE_VERSION",
            f"留档文件版本/头部不受支持（version={hdr['version']}, "
            f"header_size={hdr['header_size']}），本服务仅支持 RARC1。",
        )
    return hdr


def validate_archive_records(
    archive_path: str | os.PathLike, hdr: dict
) -> list[ArchiveRecord]:
    """顺序校验记录边界并重算记录区 SHA-256。"""
    arc_size = os.path.getsize(archive_path)
    records: list[ArchiveRecord] = []
    body_hash = hashlib.sha256()
    pos = HEADER_SIZE
    count = 0

    with open(archive_path, "rb") as f:
        f.seek(HEADER_SIZE)
        while pos < arc_size:
            hdr_bytes = _read_exact(
                f,
                RECORD_HEADER_SIZE,
                "ARCHIVE_CORRUPT",
                f"留档文件损坏：第 {count + 1} 条记录的记录头不完整（偏移 {pos}），文件已截断。",
            )
            body_hash.update(hdr_bytes)
            kind, _flags, blob_len = RECORD_HEADER.unpack(hdr_bytes)
            pos += RECORD_HEADER_SIZE
            count += 1

            if kind not in (
                KIND_FMT_REF,
                KIND_DATA_REF,
                KIND_RAW_CHUNK,
                KIND_TRAILER,
            ):
                raise WavError(
                    "ARCHIVE_CORRUPT",
                    f"留档文件损坏：第 {count} 条记录类型标记未知（kind={kind}），文件内容异常。",
                )

            if kind in (KIND_FMT_REF, KIND_DATA_REF):
                if blob_len != 0:
                    raise WavError(
                        "ARCHIVE_CORRUPT",
                        f"留档文件损坏：第 {count} 条引用记录不应携带内容（声明 {blob_len} 字节）。",
                    )
                records.append(ArchiveRecord(kind, None, 0))
                continue

            if blob_len == 0:
                raise WavError(
                    "ARCHIVE_CORRUPT",
                    f"留档文件损坏：第 {count} 条块记录的长度为 0，无法还原备注块。",
                )
            if pos + blob_len > arc_size:
                raise WavError(
                    "ARCHIVE_RECORD_BOUNDS",
                    f"块越界/留档损坏：第 {count} 条记录声明的 {blob_len} 字节内容结束于偏移 "
                    f"{pos + blob_len}，超出留档文件边界（文件大小 {arc_size}）；留档已截断。",
                )
            _drain(f, blob_len, body_hash)
            records.append(ArchiveRecord(kind, pos, blob_len))
            pos += blob_len

    if count != hdr["record_count"]:
        raise WavError(
            "ARCHIVE_COUNT",
            f"留档文件损坏：实际记录数 {count} 与头部声明的 {hdr['record_count']} 不一致。",
        )
    if body_hash.digest() != hdr["sha_records"]:
        raise WavError(
            "ARCHIVE_RECORD_HASH",
            "留档文件损坏：记录区 SHA-256 校验不通过，内容可能被截断、篡改或在传输中损坏；"
            "本次无法还原，也不会提供下载。",
        )
    return records


def _layout_original(
    body_records: list[ArchiveRecord],
    fmt_raw_len: int,
    data_raw_len: int,
    trailer_len: int,
    hdr: dict,
) -> tuple[int, int, list[tuple[ArchiveRecord, int]], int]:
    """按留档记录顺序推算原档中每个块的目标偏移。

    返回 ``(fmt_offset, data_offset, [(raw_record, offset)...], riff_end)``。
    记录顺序即原档块顺序，因此可精确恢复各块（含 fmt 与 data 之间的块）。
    """
    offset = 12
    fmt_off: int | None = None
    data_off: int | None = None
    placements: list[tuple[ArchiveRecord, int]] = []
    for rec in body_records:
        if rec.kind == KIND_FMT_REF:
            if fmt_off is not None:
                raise WavError(
                    "RESTORE_INTEGRITY", "留档记录中 fmt 引用重复；本次不提供下载。"
                )
            fmt_off = offset
            offset += fmt_raw_len
        elif rec.kind == KIND_DATA_REF:
            if data_off is not None:
                raise WavError(
                    "RESTORE_INTEGRITY", "留档记录中 data 引用重复；本次不提供下载。"
                )
            data_off = offset
            offset += data_raw_len
        elif rec.kind == KIND_RAW_CHUNK:
            placements.append((rec, offset))
            offset += rec.blob_len
        else:
            raise WavError(
                "RESTORE_INTEGRITY", "留档记录类型异常；本次不提供下载。"
            )
    if fmt_off is None or data_off is None:
        raise WavError(
            "RESTORE_INTEGRITY",
            "留档记录缺少 fmt 或 data 引用，无法定位采样块；本次不提供下载。",
        )
    riff_end = offset
    expected_riff_size = riff_end - 8
    if hdr["riff_size"] != expected_riff_size:
        raise WavError(
            "RESTORE_INTEGRITY",
            f"留档头部记录的 RIFF 长度（{hdr['riff_size']} 字节）与按记录重组的"
            f"结构（{expected_riff_size} 字节）不符；本次不提供下载。",
        )
    return fmt_off, data_off, placements, riff_end


def _hash_stream(fh: BinaryIO, hasher: "hashlib._Hash") -> None:
    fh.seek(0)
    while True:
        buf = fh.read(BLOCK)
        if not buf:
            break
        hasher.update(buf)


def _reflink_clone(src: str, dst: str) -> bool:
    """尝试用写时复制克隆 src 到已存在的 dst；不支持时返回 False。"""
    try:
        import fcntl
        FICLONE = 0x40049409
        with open(src, "rb") as s, open(dst, "r+b") as d:
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
        return True
    except (OSError, ImportError, ValueError):
        return False


def restore_files(
    preview_path: str | os.PathLike,
    archive_path: str | os.PathLike,
    out_dir: str | os.PathLike,
    work_dir: str | os.PathLike | None = None,
    registry: TempRegistry | None = None,
    consume_preview: bool = False,
) -> tuple[str, str, dict]:
    """用试听 WAV + 留档容器重组原档（低峰值落盘）。

    校验全部通过后，把试听件复制为工作副本并扩展到原档大小，随后只在副本
    内部做定长缓冲的区间搬移与覆盖写：按留档记录顺序把 fmt/data 与其它块
    放回原档偏移。全程只存在一份含采样的文件；整档摘要校验通过后才原子
    替换为成品，失败时由 ``registry`` 统一清理。
    """
    hdr = read_archive_header(archive_path)
    records = validate_archive_records(archive_path, hdr)

    preview = analyze_wav(preview_path)
    if preview.fmt is None or preview.data is None:
        raise WavError(
            "PREVIEW_STRUCTURE",
            "试听 WAV 结构不完整：必须包含一个 fmt 块和一个 data 块；"
            "请选择拆分时下载的“试听 WAV”。",
        )

    if preview.fmt.raw_sha != hdr["sha_fmt_raw"]:
        if preview.fmt.size != hdr["fmt_size"]:
            raise WavError(
                "PREVIEW_FMT_MISMATCH",
                f"试听 WAV 的 fmt 块长度（{preview.fmt.size} 字节）与留档记录"
                f"（{hdr['fmt_size']} 字节）不一致，两份文件不配套。",
            )
        raise WavError(
            "PREVIEW_FMT_MISMATCH",
            "试听 WAV 的 fmt 块与留档记录的 SHA-256 不一致：请使用同一次拆分得到的试听 WAV。",
        )

    if preview.data.raw_sha != hdr["sha_data_raw"]:
        if preview.data.size != hdr["data_size"]:
            raise WavError(
                "PREVIEW_DATA_SIZE_MISMATCH",
                f"试听件与留档不匹配：试听 WAV 的 data 长度为 {preview.data.size} 字节，"
                f"留档记录为 {hdr['data_size']} 字节，长度不同，无法逐字节还原。",
            )
        raise WavError(
            "PREVIEW_DATA_MISMATCH",
            f"试听件与留档不匹配：data 采样块的 SHA-256 不一致。两者采样长度相同"
            f"（均为 {hdr['data_size']} 字节），但采样内容不同——换成了另一段试听件。"
            "请传回与该留档同一次拆分下载的试听 WAV；本次没有可下载的还原成品。",
        )

    trailer: ArchiveRecord | None = None
    body_records = records
    if records and records[-1].kind == KIND_TRAILER:
        trailer = records[-1]
        body_records = records[:-1]
    t_len = trailer.blob_len if trailer else 0

    fmt = preview.fmt
    data = preview.data
    fmt_off, data_off, placements, riff_end = _layout_original(
        body_records, fmt.raw_len, data.raw_len, t_len, hdr
    )
    expected_size = riff_end + t_len
    original_size = hdr["original_size"]
    if original_size != expected_size or original_size < preview.file_size:
        raise WavError(
            "RESTORE_INTEGRITY",
            f"留档声明的原档大小（{original_size} 字节）与按记录重组的预期"
            f"（{expected_size} 字节）不符；本次不提供下载。",
        )

    work_dir = Path(work_dir or out_dir)
    out_dir = Path(out_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / f"restored-{uuid.uuid4().hex}.wav"

    fd, work_path = tempfile.mkstemp(prefix="restore-", suffix=".wav", dir=work_dir)
    os.close(fd)
    if registry is not None:
        registry.add(work_path)

    # 工作副本策略（按优先级，均不额外叠加第二份采样）：
    # 1. 写时复制克隆（reflink）：扩展/重排只落在副本，上传件保持原样；
    # 2. 服务端可“消费”上传件：同一文件系统内直接改名，零拷贝零新增
    #    （上传件是一次性临时文件，进程内调用方默认保持读取隔离）；
    # 3. 流式复制：跨文件系统/只读输入时的兜底。
    clone_ok = _reflink_clone(os.fspath(preview_path), work_path)
    if not clone_ok and consume_preview:
        try:
            os.unlink(work_path)
            os.replace(os.fspath(preview_path), work_path)
            clone_ok = True
            if registry is not None:
                registry.forget(preview_path)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            open(work_path, "wb").close()
    if not clone_ok:
        shutil.copyfile(os.fspath(preview_path), work_path)

    out_hash = hashlib.sha256()
    fmt_spill: str | None = None
    try:
        # fmt 块只通常几十字节：先转存，避免 data 前移时覆盖它。
        fd2, fmt_spill = tempfile.mkstemp(
            prefix="fmt-spill-", suffix=".bin", dir=work_dir
        )
        os.close(fd2)
        if registry is not None:
            registry.add(fmt_spill)
        with open(work_path, "rb") as p, open(fmt_spill, "wb") as sp:
            _copy_range(p, sp, fmt.offset, fmt.raw_len)

        with open(work_path, "r+b") as f, open(archive_path, "rb") as a:
            f.truncate(original_size)
            # 1) data 搬到原档位置（区间搬移，前后向自适应，不复制第二份采样）。
            _move_range_in_place(f, data.offset, data.raw_len, data_off)
            # 2) fmt 从临时转存写回原档位置。
            f.seek(fmt_off)
            with open(fmt_spill, "rb") as sp:
                remaining = fmt.raw_len
                while remaining > 0:
                    buf = sp.read(min(BLOCK, remaining))
                    if not buf:
                        raise WavError("INTERNAL_ERROR", "fmt 临时转存不完整。")
                    f.write(buf)
                    remaining -= len(buf)
            # 3) 其它块按留档记录顺序填回原档偏移（目标区提前分配，避免重复计费）。
            for rec, off in placements:
                assert rec.blob_offset is not None
                _ensure_range_allocated(f, off, rec.blob_len)
                a.seek(rec.blob_offset)
                f.seek(off)
                _copy_through(a, f, rec.blob_len)
            # 4) RIFF 信封之外的尾部字节。
            if trailer is not None:
                assert trailer.blob_offset is not None
                a.seek(trailer.blob_offset)
                f.seek(riff_end)
                _copy_through(a, f, trailer.blob_len)
            # 5) 写回原档 RIFF 头并精确截断。
            f.seek(0)
            f.write(RIFF_MAGIC + struct.pack("<I", hdr["riff_size"]) + WAVE_MAGIC)
            f.truncate(original_size)
            f.flush()
            os.fsync(f.fileno())
            _hash_stream(f, out_hash)

        if out_hash.digest() != hdr["sha_original"]:
            raise WavError(
                "RESTORE_INTEGRITY",
                "还原结果的整档 SHA-256 与留档中保存的原档摘要不符；"
                "为保证逐字节还原，本次不提供下载。两份文件可能不配套或已损坏。",
            )

        os.replace(work_path, final_path)
        if registry is not None:
            registry.forget(work_path)
            registry.add(final_path)
    except BaseException:
        for path in (work_path, fmt_spill):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                if registry is not None:
                    registry.forget(path)
        if registry is not None:
            registry.forget(final_path)
        raise
    finally:
        if fmt_spill:
            try:
                os.unlink(fmt_spill)
            except OSError:
                pass
            if registry is not None:
                registry.forget(fmt_spill)

    info = {
        "size": original_size,
        "sha256": out_hash.hexdigest(),
        "record_count": len(records),
        "original_name": hdr.get("original_name", ""),
    }
    return (
        os.fspath(final_path),
        sanitize_stem(hdr.get("original_name") or "recording"),
        info,
    )
