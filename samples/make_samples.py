#!/usr/bin/env python3
"""生成仓库附带的场记样例：

- ``samples/field-notes-ok.wav``
    完好的 16 位 PCM WAV（44.1 kHz 单声道，约 2 秒），块顺序为
    ``RIFF/WAVE → LIST(INFO 场记) → fmt  → EQPT(设备备注) → data``。
- ``samples/field-notes-truncated.wav``
    由完好样例截断得到，RIFF 声明长度远大于实际文件，用于演示“块越界/截断”报错。
- ``samples/field-notes-ok.preview.wav`` / ``field-notes-ok.archive.rarc``
    用本项目 wavcore 对完好样例做一次真实拆分得到的成品对，
    网页“样例”面板可一键载入还原演练；脚本同时自检还原必须逐字节一致。

用法：``python3 samples/make_samples.py``（只依赖标准库）。
"""

from __future__ import annotations

import hashlib
import math
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import wavcore  # noqa: E402

SAMPLES = ROOT / "samples"


def chunk(cid: bytes, payload: bytes) -> bytes:
    """构造一个 RIFF 块：4 字节 ID + u32 长度 + 载荷 + 奇数字节填充。"""
    pad = b"\0" if len(payload) & 1 else b""
    return cid + struct.pack("<I", len(payload)) + payload + pad


def info_subchunk(cid: str, text: str) -> bytes:
    return chunk(cid.encode("ascii"), text.encode("utf-8"))


def build_ok_wav() -> bytes:
    sample_rate = 44100
    seconds = 2.0
    n_frames = int(sample_rate * seconds)

    # 一段带简单旋律轮廓的 16 位单声道信号（确定性，便于比对）。
    melody = [440.0, 523.25, 587.33, 659.25, 587.33, 523.25]
    samples = bytearray()
    for i in range(n_frames):
        t = i / sample_rate
        note_idx = min(len(melody) - 1, int(t / (seconds / len(melody))))
        freq = melody[note_idx]
        # 每音段加轻微包络，整体淡入淡出，避免爆音。
        seg_t = t - note_idx * (seconds / len(melody))
        seg_len = seconds / len(melody)
        env = min(1.0, seg_t / 0.02, (seg_len - seg_t) / 0.05)
        env = max(0.0, env)
        fade = min(1.0, t / 0.05, (seconds - t) / 0.08)
        value = 0.32 * env * fade * math.sin(2 * math.pi * freq * t)
        # 叠加一点低频“环境”成分。
        value += 0.04 * math.sin(2 * math.pi * 110 * t)
        pcm = int(max(-1.0, min(1.0, value)) * 32767)
        samples += struct.pack("<h", pcm)

    data_payload = bytes(samples)

    # 场记：LIST/INFO 子块（UTF-8 文本，模拟馆内场记单）。
    info_payload = b"INFO"
    info_payload += info_subchunk("INAM", "北山垭口晨录 · 2026-06-12")
    info_payload += info_subchunk("IART", "录音员：林知夏（馆内档案员）")
    info_payload += info_subchunk(
        "ICMT",
        "场记：06:12 抵达北山垭口，无风；06:20 录制晨鸟合唱约 40 秒；"
        "06:40 巡山员经过并对话两句；07:05 转场至溪边。"
        "本件为送审听长录音的开场样段，完整长档另存馆内。",
    )
    info_payload += info_subchunk("ICOP", "北山声音档案 · 馆藏限内部审听")
    list_chunk = chunk(b"LIST", info_payload)

    # 设备备注：自定义 EQPT 块（RIFF 块 ID 必须为 4 字节；馆内设备台账信息）。
    equip_text = (
        "设备备注：录音机 Zoom F6（32bit 浮点备份关闭，输出 16bit/44.1kHz）；"
        "话筒 Sennheiser MKH 416 配 Rycote 防风笼；"
        "话放增益 -12 dB，限幅关闭；闪存卡 SanDisk Extreme 64G；"
        "现场温度 18℃、湿度 62%；电池为 freshly charged NP-F970 ×2。"
    )
    equip_chunk = chunk(b"EQPT", equip_text.encode("utf-8"))

    # 标准 16-bit PCM fmt 块（16 字节）。
    fmt_payload = struct.pack(
        "<HHIIHH",
        1,                # wFormatTag = PCM
        1,                # channels =  mono
        sample_rate,      # samples per second
        sample_rate * 2,  # byte rate = 88200
        2,                # block align
        16,               # bits per sample
    )
    fmt_chunk = chunk(b"fmt ", fmt_payload)
    data_chunk = chunk(b"data", data_payload)

    body = list_chunk + fmt_chunk + equip_chunk + data_chunk
    riff = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body
    return riff


def main() -> int:
    SAMPLES.mkdir(parents=True, exist_ok=True)

    ok_path = SAMPLES / "field-notes-ok.wav"
    ok_bytes = build_ok_wav()
    ok_path.write_bytes(ok_bytes)
    print(f"[samples] 完好样例: {ok_path} ({len(ok_bytes)} 字节, sha256={hashlib.sha256(ok_bytes).hexdigest()[:16]}…)")

    # 截断样例：保留前 320 字节（落在 LIST 块内部），RIFF 长度字段仍为原值。
    trunc_path = SAMPLES / "field-notes-truncated.wav"
    trunc_path.write_bytes(ok_bytes[:320])
    print(f"[samples] 截断样例: {trunc_path} ({trunc_path.stat().st_size} 字节，原档 {len(ok_bytes)} 字节)")

    # 用真实拆分逻辑生成演练对，并自检还原。
    preview_dst = SAMPLES / "field-notes-ok.preview.wav"
    archive_dst = SAMPLES / "field-notes-ok.archive.rarc"

    with tempfile.TemporaryDirectory(prefix="sample-build-") as tmp:
        meta = wavcore.split_wav(ok_path, ok_path.name, Path(tmp))
        job_dir = Path(tmp) / meta["job_id"]
        preview_src = job_dir / "preview.wav"
        archive_src = job_dir / "archive.rarc"
        preview_dst.write_bytes(preview_src.read_bytes())
        archive_dst.write_bytes(archive_src.read_bytes())

        with tempfile.TemporaryDirectory(prefix="sample-restore-") as rtmp:
            out_path, stem, info = wavcore.restore_files(preview_dst, archive_dst, Path(rtmp))
            restored = Path(out_path).read_bytes()
            assert restored == ok_bytes, "样例对还原结果与完好样例不一致！"
            print(
                f"[samples] 演练对还原自检通过: {stem} ({info['size']} 字节, "
                f"sha256={info['sha256'][:16]}…)"
            )

    print(f"[samples] 试听件: {preview_dst} ({preview_dst.stat().st_size} 字节)")
    print(f"[samples] 留档件: {archive_dst} ({archive_dst.stat().st_size} 字节)")
    print("[samples] 全部样例生成完毕。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
