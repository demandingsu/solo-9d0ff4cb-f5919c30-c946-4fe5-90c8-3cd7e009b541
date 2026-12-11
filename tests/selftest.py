#!/usr/bin/env python3
"""端到端自测：启动真实服务，跑通拆分/还原/错误矩阵，并测量 128 MiB 采样下的 RSS 增量。

用法：
    python3 tests/selftest.py            # 自动起服务、造 128 MiB 样例、测 RSS
    BASE_URL=http://127.0.0.1:8080 python3 tests/selftest.py --no-server
                                          # 针对已运行的服务跑功能用例（不测 RSS）

依赖：系统有 curl（用于大文件上传，避免测试进程自身缓冲 128 MiB）。
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "tests" / "tmp" / f"selftest-{int(time.time())}"
SAMPLES = ROOT / "samples"

RSS_LIMIT_KB = 32 * 1024  # 题目要求：峰值 RSS 较空闲最多增加 32 MiB
BIG_DATA = 128 * 1024 * 1024  # 128 MiB 采样
DISK_LIMIT_BYTES = 140 * 1024 * 1024  # 数据/系统临时目录新增落盘峰值上限（单次处理）


def log(msg: str) -> None:
    print(f"[selftest] {msg}", flush=True)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(base: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.2)
    raise RuntimeError(f"服务未就绪: {last}")


def rss_kb(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


class RssSampler:
    def __init__(self, pid: int, interval: float = 0.01):
        self.pid = pid
        self.interval = interval
        self.samples: list[int] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            v = rss_kb(self.pid)
            if v is not None:
                self.samples.append(v)
            self._stop.wait(self.interval)

    def __enter__(self) -> "RssSampler":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    @property
    def peak(self) -> int:
        return max(self.samples) if self.samples else 0


def curl(code_out: Path, *args: str, timeout: int = 300) -> int:
    cmd = [
        "curl", "-sS", "--http1.1", "-H", "Expect:",
        "-o", str(code_out), "-w", "%{http_code}",
        *args,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"curl 失败 ({proc.returncode}): {proc.stderr.strip()}")
    try:
        return int(proc.stdout.strip() or "0")
    except ValueError:
        raise RuntimeError(f"curl 未返回 HTTP 码: {proc.stdout!r} {proc.stderr!r}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(1 << 20)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def allocated_bytes(root: Path) -> int:
    """目录下已分配磁盘块（st_blocks，含稀疏文件实际占用）。"""
    total = 0
    try:
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                try:
                    st = os.lstat(os.path.join(dirpath, name))
                    total += st.st_blocks * 512
                except OSError:
                    pass
    except OSError:
        pass
    return total


class DiskSampler:
    """按 st_blocks 采样目录实际占用，峰值为相对请求前的增量。

    只看服务数据目录与系统临时目录；与 du 不同，稀疏文件按实际分配计。
    """

    def __init__(self, dirs: list[Path], interval: float = 0.01):
        self.dirs = [d for d in dirs if d.exists()]
        self.interval = interval
        self.peak = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _measure(self) -> int:
        return sum(allocated_bytes(d) for d in self.dirs)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.peak = max(self.peak, self._measure() - self.base)
            self._stop.wait(self.interval)

    def __enter__(self) -> "DiskSampler":
        self.base = self._measure()
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


def build_big_wav(path: Path) -> str:
    """构造含恰好 128 MiB data 载荷、带 LIST 场记块的 16-bit PCM WAV，流式写盘。"""
    sr = 48000
    # 场记块（小）
    note = "SELFTST 128MiB 流式内存验证样例：场记与设备备注保留在留档中。".encode("utf-8")
    list_payload = b"INFO"
    for cid, text in ((b"INAM", "big-memory-sample"), (b"ICMT", note.decode("utf-8"))):
        payload = text.encode("utf-8") if isinstance(text, str) else text
        list_payload += cid + len(payload).to_bytes(4, "little") + payload
        if len(payload) & 1:
            list_payload += b"\0"
    list_chunk = b"LIST" + len(list_payload).to_bytes(4, "little") + list_payload
    if len(list_payload) & 1:
        list_chunk += b"\0"
    fmt_payload = struct_pack_fmt(1, 1, sr, sr * 2, 2, 16)
    fmt_chunk = b"fmt " + len(fmt_payload).to_bytes(4, "little") + fmt_payload
    data_header = b"data" + BIG_DATA.to_bytes(4, "little")
    body_len = len(list_chunk) + len(fmt_chunk) + len(data_header) + BIG_DATA
    riff = b"RIFF" + (4 + body_len).to_bytes(4, "little") + b"WAVE"

    h = hashlib.sha256()
    pattern = bytes((i * 37 + (i >> 8)) & 0xFF for i in range(4096))
    written_data = 0
    with open(path, "wb") as f:
        for block in (riff, list_chunk, fmt_chunk, data_header):
            f.write(block)
            h.update(block)
        while written_data < BIG_DATA:
            n = min(1 << 20, BIG_DATA - written_data)
            block = (pattern * ((n // len(pattern)) + 1))[:n]
            f.write(block)
            h.update(block)
            written_data += n
    return h.hexdigest()


def struct_pack_fmt(tag: int, ch: int, sr: int, br: int, ba: int, bits: int) -> bytes:
    import struct

    return struct.pack("<HHIIHH", tag, ch, sr, br, ba, bits)


def check(cond: bool, msg: str, failures: list[str]) -> None:
    if cond:
        log(f"PASS  {msg}")
    else:
        log(f"FAIL  {msg}")
        failures.append(msg)


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    server_proc: subprocess.Popen | None = None
    base = os.environ.get("BASE_URL", "").rstrip("/")
    if "--no-server" in sys.argv and not base:
        raise SystemExit(
            "用法：BASE_URL=http://127.0.0.1:8080 python3 tests/selftest.py --no-server"
        )
    spawn = "--no-server" not in sys.argv and not base
    var_dir = WORK / "var"

    port = free_port() if spawn else None
    if spawn:
        var_dir.mkdir(exist_ok=True)
        env = os.environ.copy()
        env.update(
            {
                "HOST": "127.0.0.1",
                "PORT": str(port),
                "APP_VAR_DIR": str(var_dir),
                "MAX_UPLOAD_BYTES": str(512 * 1024 * 1024),
            }
        )
        log_path = WORK / "server.log"
        log_f = open(log_path, "wb")
        server_proc = subprocess.Popen(
            [sys.executable, "-I", str(ROOT / "app" / "server.py")],
            env=env, stdout=log_f, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        base = f"http://127.0.0.1:{port}"
        log(f"启动服务 pid={server_proc.pid} base={base}")
        wait_health(base)
        time.sleep(0.5)
        idle_samples = [rss_kb(server_proc.pid) for _ in range(5)]
        idle_kb = max(v for v in idle_samples if v is not None)
        log(f"空闲 RSS ≈ {idle_kb / 1024:.1f} MiB（/proc VmRSS）")
    else:
        wait_health(base)
        idle_kb = 0
        log(f"针对已有服务 {base} 跑功能用例（不测量 RSS）")

    try:
        # ---------- 页面与静态资源 ----------
        with urllib.request.urlopen(base + "/", timeout=10) as r:
            page = r.read().decode("utf-8")
        check(r.status == 200 and "拆分归档" in page and "还原原档" in page,
              "首页包含中文操作界面", failures)
        for path in ("/app.js", "/styles.css", "/healthz", "/api/samples"):
            with urllib.request.urlopen(base + path, timeout=10) as r:
                check(r.status == 200, f"GET {path} -> 200", failures)

        # ---------- 仓库样例：完好样例拆分 + 还原 ----------
        ok_wav = SAMPLES / "field-notes-ok.wav"
        split_json = WORK / "ok-split.json"
        code = curl(split_json, "-X", "POST", base + "/api/split",
                    "-F", f"wav=@{ok_wav}")
        check(code == 200, f"完好样例拆分 HTTP 200（实际 {code}）", failures)
        meta = json.loads(split_json.read_text(encoding="utf-8"))
        check(meta.get("ok") is True and meta["job"]["notes_chunk_count"] == 2,
              "拆分元信息识别出 LIST 场记与 EQPT 设备备注两块", failures)
        job_id = meta["job"]["job_id"]
        prev = WORK / "ok-preview.wav"
        arc = WORK / "ok-archive.rarc"
        code = curl(prev, f"{base}/api/jobs/{job_id}/download/preview")
        check(code == 200 and prev.stat().st_size == meta["job"]["preview"]["size"],
              "试听 WAV 下载完整", failures)
        code = curl(arc, f"{base}/api/jobs/{job_id}/download/archive")
        check(code == 200 and arc.stat().st_size == meta["job"]["archive"]["size"],
              "留档文件下载完整", failures)
        # 试听件只含 fmt+data
        prev_bytes = prev.read_bytes()
        ids = []
        off = 12
        riff_end = 8 + int.from_bytes(prev_bytes[4:8], "little")
        while off < riff_end:
            ids.append(prev_bytes[off:off + 4])
            size = int.from_bytes(prev_bytes[off + 4:off + 8], "little")
            off += 8 + size + (size & 1)
        check(ids == [b"fmt ", b"data"], f"试听 WAV 仅含 fmt/data（实际 {ids}）", failures)
        check(arc.read_bytes()[:8] == b"RARCARC1", "留档文件魔数正确", failures)
        check(meta["job"]["archive"]["size"] < 4096,
              f"留档文件不含采样、体积极小（{meta['job']['archive']['size']} B）", failures)

        restored = WORK / "ok-restored.wav"
        hdr = WORK / "ok-restore.hdr"
        code = curl(restored, "-D", str(hdr), "-X", "POST", base + "/api/restore",
                    "-F", f"preview=@{prev}", "-F", f"archive=@{arc}")
        check(code == 200, f"样例对还原 HTTP 200（实际 {code}）", failures)
        check(sha256_file(restored) == sha256_file(ok_wav),
              "样例还原与原档 SHA-256 逐字节一致", failures)
        check("filename*=UTF-8''" in hdr.read_text(errors="replace"),
              "还原下载带 UTF-8 中文文件名", failures)

        # ---------- 错误矩阵 ----------
        def expect_error(name: str, out: Path, *curl_args: str, code_expected: str) -> None:
            code = curl(out, *curl_args)
            try:
                data = json.loads(out.read_text(encoding="utf-8"))
                got = data.get("error", {}).get("code")
                msg = data.get("error", {}).get("message", "")
            except Exception:  # noqa: BLE001
                got, msg = None, out.read_text(errors="replace")[:200]
            check(code == 400 and got == code_expected,
                  f"{name}: HTTP400 + {code_expected}（实际 HTTP {code}/{got}）", failures)
            check(bool(msg) and ("魔数" in msg or "越界" in msg or "损坏" in msg
                                 or "不匹配" in msg or "缺少" in msg or "不一致" in msg),
                  f"{name}: 网页可展示中文原因", failures)

        bad_magic = WORK / "bad-magic.wav"
        bad_magic.write_bytes(b"NOT A RIFF WAV" * 30)
        expect_error("魔数错误", WORK / "e-magic.json",
                     "-X", "POST", base + "/api/split", "-F", f"wav=@{bad_magic}",
                     code_expected="NOT_RIFF_MAGIC")

        oob = WORK / "oob.wav"
        oob_bytes = bytearray((SAMPLES / "field-notes-ok.wav").read_bytes()[:200])
        oob_bytes[4:8] = (0xFFFFFFFF).to_bytes(4, "little")
        oob.write_bytes(oob_bytes)
        expect_error("块越界", WORK / "e-oob.json",
                     "-X", "POST", base + "/api/split", "-F", f"wav=@{oob}",
                     code_expected="RIFF_OUT_OF_BOUNDS")

        expect_error("截断样例", WORK / "e-trunc.json",
                     "-X", "POST", base + "/api/split",
                     "-F", f"wav=@{SAMPLES / 'field-notes-truncated.wav'}",
                     code_expected="RIFF_OUT_OF_BOUNDS")

        # 等长但内容不同的试听件
        mismatch = WORK / "preview-mismatch.wav"
        mb = bytearray(prev.read_bytes())
        di = mb.find(b"data")
        pay = di + 8
        mb[pay + 100] ^= 0xFF
        mb[pay + 200] ^= 0x01
        mismatch.write_bytes(mb)
        expect_error("等长不同内容试听件", WORK / "e-mismatch.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{mismatch}", "-F", f"archive=@{arc}",
                     code_expected="PREVIEW_DATA_MISMATCH")

        corrupt = WORK / "arc-corrupt.rarc"
        cb = bytearray(arc.read_bytes())
        cb[400] ^= 0xFF
        corrupt.write_bytes(cb)
        expect_error("留档损坏(摘要)", WORK / "e-arc-hash.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{prev}", "-F", f"archive=@{corrupt}",
                     code_expected="ARCHIVE_RECORD_HASH")

        trunc_arc = WORK / "arc-trunc.rarc"
        trunc_arc.write_bytes(arc.read_bytes()[:200])
        expect_error("留档截断(头部)", WORK / "e-arc-trunc.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{prev}", "-F", f"archive=@{trunc_arc}",
                     code_expected="ARCHIVE_CORRUPT")

        bad_arc = WORK / "arc-badmagic.rarc"
        bad_arc.write_bytes(b"RARCWRONG" + b"\0" * 500)
        expect_error("留档魔数错误", WORK / "e-arc-magic.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{prev}", "-F", f"archive=@{bad_arc}",
                     code_expected="ARCHIVE_BAD_MAGIC")

        # 错误响应不得是可下载成品（JSON 且无 WAV 内容）
        err_body = (WORK / "e-mismatch.json").read_bytes()
        check(not err_body.startswith(b"RIFF"), "错误当次无 WAV 成品", failures)

        # ---------- data 在 fmt 之前的完好样例：拆分与还原 ----------
        df_wav = SAMPLES / "field-notes-data-first.wav"
        df_split_json = WORK / "df-split.json"
        code = curl(df_split_json, "-X", "POST", base + "/api/split",
                    "-F", f"wav=@{df_wav}")
        check(code == 200, f"data 在前样例拆分 HTTP 200（实际 {code}）", failures)
        df_meta = json.loads(df_split_json.read_text(encoding="utf-8"))["job"]
        df_job = df_meta["job_id"]
        df_prev = WORK / "df-preview.wav"
        df_arc = WORK / "df-archive.rarc"
        curl(df_prev, f"{base}/api/jobs/{df_job}/download/preview")
        curl(df_arc, f"{base}/api/jobs/{df_job}/download/archive")
        df_ids = []
        df_bytes = df_prev.read_bytes()
        off = 12
        df_end = 8 + int.from_bytes(df_bytes[4:8], "little")
        while off < df_end:
            df_ids.append(df_bytes[off:off + 4])
            size = int.from_bytes(df_bytes[off + 4:off + 8], "little")
            off += 8 + size + (size & 1)
        check(df_ids == [b"fmt ", b"data"],
              f"data 在前原档拆出的试听件仍为 fmt→data（实际 {df_ids}）", failures)
        df_restored = WORK / "df-restored.wav"
        code = curl(df_restored, "-X", "POST", base + "/api/restore",
                    "-F", f"preview=@{df_prev}", "-F", f"archive=@{df_arc}")
        check(code == 200 and sha256_file(df_restored) == sha256_file(df_wav),
              "data 在前样例可逐字节还原", failures)
        # 与仓库附带配对件一致
        check(sha256_file(df_prev) == sha256_file(
                  SAMPLES / "field-notes-data-first.preview.wav"),
              "data 在前试听件与附带配对件一致", failures)
        check(sha256_file(df_arc) == sha256_file(
                  SAMPLES / "field-notes-data-first.archive.rarc"),
              "data 在前留档与附带配对件一致", failures)

        # ---------- 仅头部整档摘要失配的留档 ----------
        bad_hdr_arc = SAMPLES / "field-notes-bad-header.archive.rarc"
        expect_error("头部整档摘要失配", WORK / "e-bad-header.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{prev}", "-F", f"archive=@{bad_hdr_arc}",
                     code_expected="RESTORE_INTEGRITY")
        err_body = (WORK / "e-bad-header.json").read_bytes()
        check(not err_body.startswith(b"RIFF"), "头部摘要失配当次无 WAV 成品", failures)

        # ---------- 128 MiB 内存与往返 ----------
        if spawn and server_proc is not None:
            big_wav = WORK / "big-128m.wav"
            log("构造 128 MiB 采样 WAV（流式写盘）…")
            big_sha = build_big_wav(big_wav)
            check(big_wav.stat().st_size > BIG_DATA, "128 MiB 样例已生成", failures)

            big_split_json = WORK / "big-split.json"
            disk_dirs = [var_dir]
            with RssSampler(server_proc.pid) as samp, DiskSampler(disk_dirs) as disk:
                code = curl(big_split_json, "-X", "POST", base + "/api/split",
                            "-F", f"wav=@{big_wav}", timeout=600)
            split_peak = samp.peak
            split_disk = disk.peak
            check(code == 200, f"128MiB 拆分 HTTP 200（实际 {code}）", failures)
            big_meta = json.loads(big_split_json.read_text(encoding="utf-8"))["job"]
            big_job = big_meta["job_id"]
            log(f"128MiB 拆分峰值 RSS={split_peak / 1024:.1f} MiB，"
                f"较空闲 +{(split_peak - idle_kb) / 1024:.1f} MiB；"
                f"新增落盘峰值 ≈ {split_disk / (1024 * 1024):.1f} MiB")

            big_prev = WORK / "big-preview.wav"
            big_arc = WORK / "big-archive.rarc"
            curl(big_prev, f"{base}/api/jobs/{big_job}/download/preview", timeout=600)
            curl(big_arc, f"{base}/api/jobs/{big_job}/download/archive", timeout=600)
            check(big_prev.stat().st_size == big_meta["preview"]["size"],
                  "128MiB 试听件大小正确", failures)
            check(big_arc.stat().st_size < 4096, "128MiB 留档仍只有元数据（<4 KiB）", failures)

            big_restored = WORK / "big-restored.wav"
            with RssSampler(server_proc.pid) as samp, DiskSampler(disk_dirs) as disk:
                code = curl(big_restored, "-D", str(WORK / "big-restore.hdr"),
                            "-X", "POST", base + "/api/restore",
                            "-F", f"preview=@{big_prev}",
                            "-F", f"archive=@{big_arc}", timeout=600)
            restore_peak = samp.peak
            restore_disk = disk.peak
            check(code == 200, f"128MiB 还原 HTTP 200（实际 {code}）", failures)
            log(f"128MiB 还原峰值 RSS={restore_peak / 1024:.1f} MiB，"
                f"较空闲 +{(restore_peak - idle_kb) / 1024:.1f} MiB；"
                f"新增落盘峰值 ≈ {restore_disk / (1024 * 1024):.1f} MiB")

            check(sha256_file(big_restored) == big_sha,
                  "128MiB 还原结果与原档 SHA-256 一致（逐字节）", failures)
            check(big_restored.stat().st_size == big_wav.stat().st_size,
                  "128MiB 还原文件大小一致", failures)

            delta_split = split_peak - idle_kb
            delta_restore = restore_peak - idle_kb
            log(f"RSS 增量阈值 32 MiB：拆分 +{delta_split / 1024:.1f} MiB，"
                f"还原 +{delta_restore / 1024:.1f} MiB")
            check(delta_split <= RSS_LIMIT_KB,
                  f"拆分 128MiB RSS 增量 ≤ 32 MiB（实测 +{delta_split / 1024:.1f} MiB）",
                  failures)
            check(delta_restore <= RSS_LIMIT_KB,
                  f"还原 128MiB RSS 增量 ≤ 32 MiB（实测 +{delta_restore / 1024:.1f} MiB）",
                  failures)
            check(split_disk <= DISK_LIMIT_BYTES,
                  f"拆分 128MiB 新增落盘峰值 ≤ 140 MiB（实测 {split_disk / (1024 * 1024):.1f} MiB）",
                  failures)
            check(restore_disk <= DISK_LIMIT_BYTES,
                  f"还原 128MiB 新增落盘峰值 ≤ 140 MiB（实测 {restore_disk / (1024 * 1024):.1f} MiB）",
                  failures)

            # 还原完成后不留临时文件：临时目录里不应再有 restore-*/fmt-spill-*/上传分段。
            leftovers = [
                str(p) for p in (var_dir / "tmp").glob("*")
                if p.is_file()
            ] if (var_dir / "tmp").is_dir() else []
            check(not leftovers, f"还原完成后临时目录无残留（实际 {leftovers[:3]}）", failures)

            hwm = rss_kb(server_proc.pid)
            if hwm:
                log(f"请求后当前 VmRSS={hwm / 1024:.1f} MiB；服务日志见 {WORK / 'server.log'}")

    finally:
        if server_proc is not None:
            server_proc.send_signal(signal.SIGTERM)
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()
            log_f.close()

    print()
    if failures:
        log(f"共 {len(failures)} 项失败：")
        for m in failures:
            print("  -", m)
        return 1
    log("全部自测通过 ✅")
    log(f"工作目录（含 128MiB 夹具，可手动删除）：{WORK}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
