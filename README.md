# 录音档案 · 试听拆分与逐字节还原网页

录音档案员把长录音送去审听：**试听 WAV 只含 `fmt ` 与 `data` 两块**，可以外发；
**场记（LIST/INFO 等）与设备备注（自定义块）保留在馆内的留档文件中，不含任何采样数据**。
把“试听 WAV + 留档文件”两份传回网页，校验通过后即可**逐字节还原原档**。
换成内容不同的试听件时，即使采样等长也会因 SHA-256 不一致而报错；魔数错误、
块越界、留档损坏都会给出中文原因，且当次没有任何成品可下载。

- 纯 Python 标准库实现，**零第三方依赖**；原生 HTML/CSS/JS 中文界面。
- 全流式分块处理（256 KiB 块），且拆分/还原都**只保留一份采样落盘**：
  上传件会被就地改写成试听件（拆分），或就地扩展重组为还原成品（还原）。
  实测 128 MiB 采样单次拆分/还原，数据目录新增落盘峰值约 **128 MiB**
  （限额 140 MiB），服务进程峰值 RSS 较空闲仅增加约 **0.7 MiB**（限额 32 MiB）。
- 提供完好、截断、data 在 fmt 之前的场记样例，以及多套可直接演练的配对成品。
- 支持 Docker Compose 一键启动。

## 工作流

```
原档 field-notes-ok.wav                拆分
RIFF/WAVE
 ├─ LIST(INFO 场记)      ──┐
 ├─ fmt  (16bit PCM)      │      ┌──────────────────────────┐
 ├─ EQPT (设备备注)       ├──►   │ 试听 WAV（仅 fmt+data）    │ ──► 送审听
 └─ data (采样)           ┘      └──────────────────────────┘
                                 ┌──────────────────────────┐
                                 │ 留档 .rarc（RARC1，无采样）│ ──► 馆内留存
                                 │ 按原顺序保存 LIST/EQPT…    │
                                 └──────────────────────────┘
        传回 试听 WAV + 留档 .rarc ──► 校验魔数/边界/四重摘要 ──► 逐字节还原原档
```

## 快速启动

### 方式一：Docker Compose（推荐）

```bash
docker compose up --build -d
# 浏览器打开 http://localhost:8080
docker compose logs -f        # 看日志
docker compose down           # 停止（数据卷 archive-data 保留）
```

宿主机端口可用 `WEB_PORT` 覆盖，例如 `WEB_PORT=9090 docker compose up --build -d`。
容器内服务监听 `0.0.0.0:8080`，任务产物与临时文件放在命名卷 `/data`。
镜像基于 `python:3.12-slim`，无需联网安装任何 pip 包。

### 方式二：本地直接运行（Python 3.11+）

```bash
python3 -I app/server.py
# 或指定端口/数据目录
PORT=8080 HOST=0.0.0.0 APP_VAR_DIR=./var python3 -I app/server.py
```

打开 <http://localhost:8080>。

## 网页操作

- **① 拆分归档**：选择一个 `fmt ` 与 `data` 各一块的 16 位 PCM RIFF/WAVE
  （可夹带 `LIST/INFO` 场记、`EQPT` 设备备注等任意其它块），提交后页面展示
  块清单、格式参数、时长与摘要，并给出两张下载卡片：
  - `*-试听.wav`：规范 RIFF/WAVE，仅含 `fmt ` + `data`，两块原始字节与原档一致；
  - `*-场记留档.rarc`：RARC1 容器，**不含采样**，保存其余全部块与结构摘要。
- **② 还原原档**：分别选择同一次拆分得到的试听 WAV 与 `.rarc` 留档，提交后
  服务端校验并重组，成功时自动下载 `*-还原.wav`（响应头带整档 SHA-256）。
- **样例与错误说明**页提供样例下载与“一键载入”，并列出各类错误的含义。

> 也可以用仓库自带的演练对 `samples/field-notes-ok.preview.wav` 与
> `samples/field-notes-ok.archive.rarc` 直接体验还原。

## HTTP API

所有请求/响应均为 UTF-8；错误响应统一为
`{"ok": false, "error": {"code": "...", "message": "中文原因"}}`，HTTP 状态为 4xx。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /` | 中文网页 |
| `GET /healthz` | 健康检查 `{"ok":true,...}` |
| `GET /api/samples` | 样例文件清单 |
| `GET /samples/<name>` | 下载 `samples/` 内样例 |
| `POST /api/split`（别名 `POST /split`） | multipart 字段 `wav=<WAV>`（也接受 `file`；或自动识别唯一 RIFF 文件）。返回 `{ok:true, job:{...}}`，含 `job_id`、两份成品的文件名/大小/SHA-256、块清单 |
| `GET /api/jobs/<job_id>` | 查询某次拆分元信息 |
| `GET /api/jobs/<job_id>/download/preview` | 下载试听 WAV（`Content-Disposition` 带 UTF-8 文件名） |
| `GET /api/jobs/<job_id>/download/archive` | 下载 RARC1 留档 |
| `POST /api/restore`（别名 `POST /restore`） | multipart 字段 `preview=<试听WAV>`、`archive=<留档>`；字段名/顺序不限，按魔数自动分类。成功直接流式返回还原 WAV（`X-Restore-Size`、`X-Restore-Sha256`）；失败返回 4xx JSON |

命令行示例：

```bash
# 拆分
curl -F "wav=@samples/field-notes-ok.wav" http://localhost:8080/api/split
# 下载两份成品（用上一步返回的 job_id）
curl -OJ http://localhost:8080/api/jobs/<job_id>/download/preview
curl -OJ http://localhost:8080/api/jobs/<job_id>/download/archive
# 还原（输出与原档逐字节相同）
curl -F "preview=@field-notes-ok-试听.wav" \
     -F "archive=@field-notes-ok-场记留档.rarc" \
     -o restored.wav http://localhost:8080/api/restore
sha256sum restored.wav samples/field-notes-ok.wav   # 应完全一致
```

## RARC1 留档格式（`*.rarc`）

小端序，结构如下（实现见 `app/wavcore.py`）：

- **312 字节固定头**：8 字节魔数 `RARCARC1`、版本=1、头部长度、原档大小、
  RIFF 长度、`fmt`/`data` 长度、PCM 参数（格式标记/声道/采样率/字节率/
  块对齐/位深）、四个 SHA-256（`fmt` 原始块、`data` 原始块、**整档原文件**、
  记录区）、记录数、128 字节 UTF-8 原文件名。
- **顺序记录区**，每条记录 = 6 字节头（`u8 kind, u8 flags, u32 blob_len`）+ 可选内容：
  - `kind=1 FMT_REF` / `kind=2 DATA_REF`：引用记录，**不携带字节**，
    还原时从试听 WAV 中取出对应的整条原始块（含块头与填充）；
  - `kind=3 RAW_CHUNK`：原档中除 `fmt `、`data` 外的每个块，按原顺序整条
    原样保存（块 ID、长度字段、载荷、奇数字节填充都在）；
  - `kind=4 TRAILER`：RIFF 信封之外的尾部字节（若有），保证任意原档可逐字节重组。
- 记录区整体有 SHA-256，头部之外的任何截断/篡改都会在还原时被发现。

还原时先校验留档魔数/版本/记录边界/记录区摘要，再解析试听 WAV 的魔数与块边界，
比对 `fmt`/`data` 原始块摘要（因此**等长但内容不同的试听件必然被拒**），
随后按记录顺序重组并计算整档 SHA-256，与头部保存的原档摘要一致才发送下载。
重组先写临时文件并完成校验，失败即删除，**当次绝不产生可下载成品**。

## 错误码（网页会显示对应中文原因）

| code | 触发情形 |
| --- | --- |
| `NOT_RIFF_MAGIC` / `NOT_WAVE_MAGIC` / `BAD_MAGIC` | 上传文件魔数不是 RIFF / WAVE / 头部不完整 |
| `RIFF_OUT_OF_BOUNDS` / `CHUNK_OUT_OF_BOUNDS` | RIFF 或块声明长度超出文件/RIFF 范围（截断或长度字段损坏） |
| `NO_FMT` / `NO_DATA` / `MULTIPLE_FMT` / `MULTIPLE_DATA` | fmt/data 缺失或不止一块 |
| `BAD_FMT` / `UNSUPPORTED_FORMAT` | fmt 过短或不是 16 位线性 PCM（wFormatTag=1、bits=16） |
| `ARCHIVE_BAD_MAGIC` / `ARCHIVE_VERSION` | 留档不是 RARC1 或版本不支持 |
| `ARCHIVE_CORRUPT` / `ARCHIVE_RECORD_BOUNDS` / `ARCHIVE_COUNT` / `ARCHIVE_RECORD_HASH` | 留档头部/记录截断、越界、数量不符或摘要不符（损坏/篡改） |
| `PREVIEW_STRUCTURE` / `PREVIEW_FMT_MISMATCH` | 试听 WAV 结构或 fmt 块不配套 |
| `PREVIEW_DATA_SIZE_MISMATCH` | 试听 data 长度与留档记录不同 |
| `PREVIEW_DATA_MISMATCH` | **data 摘要不一致：等长但采样内容不同（换了试听件）** |
| `RESTORE_INTEGRITY` | 留档头部的长度/大小或整档 SHA-256 与重组结果不符（含仅头部被改坏的情况） |
| `UPLOAD_FIELD_MISSING` / `PREVIEW_MISSING` / `ARCHIVE_MISSING` | 缺少上传文件或其中一份 |
| `MULTIPART_ERROR` / `FILE_TOO_LARGE` | 请求体格式错误或超过大小上限（默认 512 MiB，`MAX_UPLOAD_BYTES` 可调） |

## 内存、落盘与临时文件设计

- multipart 解析器按 64 KiB 滚动扫描边界，文件分段落盘到 `var/tmp`，不在内存累积；
  对 `BufferedReader` 使用 `read1()` 语义，避免 `read(n)` 为凑满 n 而在
  keep-alive 尾部阻塞。
- WAV 解析与复制一律 256 KiB 小块；SHA-256 增量更新；下载用分块写并处理短写。
- **拆分**：先由上传件（`var/tmp`）生成仅含非采样块的留档，再用区间重排把
  上传件**原地**改写成“仅 fmt + data”的试听 WAV（fmt 在前、data 在后），
  最后移入 `var/jobs/<job_id>/`。全程不复制采样，峰值只有上传件这一份。
- **还原**：校验全部通过后，把试听件复制为工作副本并扩展到原档大小，
  再在副本内部按留档记录顺序重排/覆盖各块（`var/tmp/restore-*`），
  整档 SHA-256 校验通过后原子替换为成品，发送后立即删除。
  不复用上传件本身，避免把坏输入写成成品。
- 工作文件与成品都先写临时名、校验通过后 `os.replace` 原子落位；
  任何报错都会清理当次新增的全部文件（`TempRegistry`），不留残缺下载。
- 自测 `tests/selftest.py` 构造含 **恰好 128 MiB data** 的 WAV，
  以 10 ms 粒度采样 `/proc/<pid>/status` 的 RSS，并按 `st_blocks` 采样
  数据目录的实际分配量（能识别稀疏文件的真实占用）：
  实测空闲 RSS ≈ 23.4 MiB，拆分/还原峰值各 +0.7 MiB（阈值 32 MiB）；
  新增落盘峰值各约 128 MiB（阈值 140 MiB），且还原文件 SHA-256 与原档一致。

## 附带样例（`samples/`）

| 文件 | 说明 |
| --- | --- |
| `field-notes-ok.wav` | 完好：44.1 kHz/16 bit/单声道/2 s，块顺序 `LIST(INFO 场记) → fmt → EQPT(设备备注) → data` |
| `field-notes-truncated.wav` | 截断：仅保留前 320 字节，RIFF 长度仍为原值，提交拆分即报块越界/截断 |
| `field-notes-ok.preview.wav` | 上述完好样例的拆分试听件（仅 fmt+data） |
| `field-notes-ok.archive.rarc` | 对应的 RARC1 留档（1004 字节，无采样），与试听件配对可还原 |
| `field-notes-data-first.wav` | 完好但 `data` 在 `fmt` 之前的原档（`LIST → data → EQPT → fmt`） |
| `field-notes-data-first.preview.wav` / `.archive.rarc` | 上述原档的配对成品；试听件仍为 fmt 在前 |
| `field-notes-bad-header.archive.rarc` | 仅头部“整档 SHA-256”失配、记录区完好的留档，用于演练 `RESTORE_INTEGRITY` |
| `make_samples.py` | 重新生成全部样例并自检往返：`python3 -I samples/make_samples.py` |

## 自测

```bash
python3 -I tests/selftest.py
# 或对已运行的服务跑功能用例（不造 128 MiB、不测 RSS）：
BASE_URL=http://127.0.0.1:8080 python3 -I tests/selftest.py --no-server
```

> 自测会在 `tests/tmp/` 下生成 128 MiB 夹具与任务产物，跑完可手动删除该目录。

自测覆盖：首页与静态资源、样例拆分/下载/块内容、逐字节还原、
data 在前原档的拆分/还原、仅头部摘要失配的留档、各类错误码与中文原因、
错误时无成品、还原后无临时残留，以及 128 MiB 拆分/还原的正确性、
RSS 增量与数据目录新增落盘峰值。需要 `curl`。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `8080` | 监听端口 |
| `APP_VAR_DIR` | 仓库下 `var/` | 任务与临时文件目录（Compose 中为 `/data`） |
| `MAX_UPLOAD_BYTES` | `536870912`（512 MiB） | 单次请求体上限 |
| `APP_REPO_ROOT` | 代码根目录 | 静态页与样例目录定位（一般无需设置） |

## 目录结构

```
app/
  server.py          HTTP 服务、流式 multipart 解析、路由、下载
  wavcore.py         RIFF/WAVE 流式解析、RARC1 格式、拆分与还原校验
  static/            index.html / app.js / styles.css（中文网页）
samples/             场记完好/截断样例 + 演练对 + 生成脚本
tests/selftest.py    端到端与 128 MiB RSS 自测
Dockerfile
docker-compose.yml
.dockerignore
```

本服务只处理本机/内网档案流转，不向任何外部服务发送数据。
