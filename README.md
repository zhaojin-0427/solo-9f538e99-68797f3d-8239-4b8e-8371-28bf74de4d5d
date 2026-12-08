# APNG 选帧台 · 旧字幕机待机图导出 / 联播短片选段导出（Flask）

旧字幕机只认静态 PNG。导播在网页上传 APNG 片头后，可以**来回选帧、预览、下载**
按 APNG 混合/处置规则还原出来的**整幅、含透明度的 8 位 RGBA PNG**。
联播台只需片头一段：导播在选帧页填**首/尾动画帧号**，即可下载一段
**可独立播放的 APNG 短片**（每帧整幅 RGBA，从依赖前帧的局部帧起播也成立，
逐帧延时保留原分子/分母）。服务对坏文件整片拒收、对选段内损坏的已存 PNG
**报出原动画帧号并整段拒发**，且同一任务的完好选段仍可下载；单个坏文件
不会影响后续上传。

- 后端：Flask 3 + gunicorn；APNG/PNG 解析、反滤波、合成、PNG 编码、短片
  封装全部用 **Python 标准库**实现（`app/apng.py`、`app/clip.py`），
  不依赖 Pillow/ImageMagick 运行。
- 前端：原生 HTML/CSS/JS（无构建步骤、无外部 CDN），拖放上传、进度、
  封面卡、大预览、上一帧/下一帧/首尾/跳号/键盘方向键/自动播放、胶片条、
  单帧 PNG 下载、首尾帧号选段导出 APNG。
- 交付：`Dockerfile` + `docker-compose.yml`，`docker compose up --build` 即可启动。

---

## 一、做成的功能

1. **上传与解析**：multipart 字段 `file`（兼容字段名 `apng`，并兼容别名路径
   `POST /upload`）；文件分块落盘后流式解析，不把上传内容整体读进内存。
2. **严格按 APNG 规范还原播放画面**：
   - 校验 PNG 签名；逐块读取并校验 **CRC32**（IHDR/acTL/fcTL/IDAT/fdAT/IEND 及辅助块）；
   - 解析 IHDR，仅接受 **非隔行（interlace=0）、8 位、color type=6（RGBA）**，
     其余画像返回明确的“不支持格式”原因；
   - 解析 `acTL.num_frames/num_plays` 与每个 `fcTL` 的矩形、延迟、
     `dispose_op`（NONE/BACKGROUND/PREVIOUS）、`blend_op`（SOURCE/OVER）；
   - 支持 IDAT（首帧默认图）与多个 `fdAT`（含同一帧拆成多个 fdAT 块、
     fdAT 内 4 字节序列号）；实现 PNG 全部 5 种行滤波器（None/Sub/Up/Average/Paeth）；
   - 合成规则：SOURCE 整矩形替换（含 alpha）；OVER 标准 source-over；
     DISPOSE_PREVIOUS 先保存矩形再在帧显示后还原；DISPOSE_BACKGROUND 清空矩形为透明；
   - 每一帧还原结果立即编码为**整幅画布 PNG** 写入任务目录，并生成 320px 缩略图；
     进程内不保存全部帧像素。
3. **选帧页**：胶片条 + 主预览 + 帧号跳转 + 首尾/上下帧 + 键盘 ←/→/Home/End +
   按帧延迟自动播放；显示每帧矩形、处置、混合、延迟等参数；棋盘格背景表现透明度。
4. **下载待机图**：任意选中帧下载 `2048×2048`（或源画布尺寸）整幅 RGBA PNG，
   `Content-Disposition: attachment`，文件名含任务与帧号；封面可单独下载。
5. **独立封面不计入动画帧号**（详见下节“编号约定”）。
6. **联播短片选段导出（可独立播放的 APNG）**：在选帧页“4. 联播短片导出”卡片
   填首/尾动画帧号（或用“首尾填当前帧”），后端
   `GET/POST /api/jobs/<jid>/clip.apng?first=&last=` 按下述规则出片：
   - **按原顺序收录首尾及中间各帧**，独立封面照旧不计入帧号；帧号越界或
     首帧晚于尾帧返回 `400 CLIP_BAD_RANGE`，页面提示重选；
   - 每帧都重封装为**整幅画布 fcTL**（`x_offset=y_offset=0`、整幅宽高、
     `dispose=NONE/blend=SOURCE`），因此**每帧的整幅 RGBA 都与选帧页已还原
     画面一致**，即使选段从依赖前帧的局部帧起播，播放器也无需任何前序帧；
   - **保留各帧延时的原分子分母**（fcTL `delay_num/delay_den` 直接取自上传
     解析结果，不换算毫秒、不约分）；
   - 导出前对选段内每张**已存 PNG** 做四类完整性检查：**缺失 / 截断 /
     CRC 错误 / RGBA 的 SHA-256 与清单不符**，任一失败都带**原动画帧号**
     返回 `422`（`CLIP_FRAME_MISSING / CLIP_FRAME_TRUNCATED / CLIP_FRAME_CRC /
     CLIP_FRAME_MISMATCH`），**整段拒发**；同一任务不含坏帧的完好选段
     （以及其它任务）仍可正常下载；
   - 短片先在任务目录 `clips/` 临时封装，响应发送完成（含客户端中断）后
     自动删除，任务目录只长期保留逐帧 PNG 与清单。
8. **四类硬性错误 + 扩展错误，整片拒收、服务继续**：
   `BAD_SIGNATURE`、`CRC_MISMATCH`（明确到第几个块、类型、偏移、记录/计算 CRC）、
   `RECT_OUT_OF_BOUNDS`（给出矩形与画布边界）、`TRUNCATED`（缺多少字节/缺 IEND/
   帧长度不符），以及 `UNSUPPORTED_FORMAT`、`STRUCTURE`、`DECODE_ERROR`、
   `NO_FILE`、`FILE_TOO_LARGE` 等。拒收时删除本次任务目录并返回 HTTP 422 JSON；
   路由内兜底捕获一切异常，gunicorn worker 不退出，可立刻上传下一份。
9. **好坏样片生成脚本** `scripts/generate_samples.py`（纯标准库；根目录另有
   等价垫片 `generate_samples.py`）：生成任务要求的 **2048×2048、120 动画帧、
   含局部帧与全部还原操作**的主样片、标准 120 帧 APNG、静态封面 PNG、
   8 种坏样片，以及逐帧参考哈希清单 `samples/manifest.json` 和参考帧 PNG。
   另有 `scripts/make_delay_variant.py` 生成**延时变体副本**（见第六节）。
10. **端到端自测/复现脚本**：
    - `tests/selftest.py`：以与 Docker 相同的 gunicorn 命令拉起服务，跑上传→
      120 帧逐帧像素比对→来回选帧→下载→**选段短片导出（范围校验/像素/延时/
      截断拒发/缺失拒发/完好选段可下载）**→8 种坏样片→坏后恢复→静态 PNG→
      删除任务→RSS 测量，共 46 项断言；
    - `scripts/repro_clip_export.py`：任务指定的本地复现脚本，完整复现
      “延时变体样片 → 导出 21..100 → 截断段末 PNG 复测 → 完好选段可下载 →
      RSS/TTFB/字节数记录”，结构化结果写入 `clip_repro_result.json`。

### 封面与帧号约定（重要）

APNG 规范里，文件的 IDAT 默认图就是第 0 个 `fcTL` 帧（静态 PNG 看图器显示的封面）。
本服务把它同时作为**独立封面**资源（`cover` / `/cover.png` / 页面封面卡）。

为落实“独立封面不计入动画帧号”，随附主样片 `good_intro.apng` 在 acTL 之后写了一个
**私有 ancillary 块 `cvMn`**（`cover_excluded_from_numbering: true`）声明编号约定：

- 文件共 **121 个 fcTL**：索引 0 = 独立封面（整幅海报），索引 1..120 = **120 个动画帧**；
- API/页面的选帧列表 `picker_frames` 为这 120 个动画帧，`frame_no` 1..120，
  分别映射 APNG 全序列索引 1..120；`animation_frame_count = 120`；
- 封面单独暴露为 `cover`（索引 0），不计入 `picker_frames`。

对**不带 `cvMn` 标记的普通 APNG**（例如 `good_standard_120.apng`，严格 120 个 fcTL），
服务按规范把**全部帧**放入选帧列表（`frame_no = index+1`，共 120），
索引 0 同时标注为“默认封面/首帧”，保证任意标准 APNG 的帧数都不丢。
未知辅助块（含 `cvMn`）对标准解码器无影响，仅被本服务读取。

---

## 二、目录结构

```
/workspace
├── Dockerfile                  # python:3.11-slim + Flask/gunicorn，CMD 与自测一致
├── docker-compose.yml          # 8000 端口、/data 命名卷、健康检查
├── requirements.txt            # 运行依赖（Flask、gunicorn，已按实测版本锁定）
├── requirements-test.txt       # 仅自测用（requests/Pillow/PyYAML）
├── generate_samples.py         # 根目录垫片：等价于 scripts/generate_samples.py
├── scripts/
│   └── generate_samples.py     # 好/坏样片 + 参考哈希生成器（纯标准库）
├── app/
│   ├── __init__.py
│   ├── apng.py                 # APNG 分块/CRC/解码/合成/PNG 编码/缩略图/manifest
│   ├── clip.py                 # 已存 PNG 完整性校验 + 选段 APNG 短片流式封装
│   ├── server.py               # Flask 路由、错误处理、gunicorn 入口 app.server:app
│   └── static/
│       ├── index.html          # 选帧页（含选段短片导出卡片）
│       ├── style.css
│       └── app.js              # 上传/选帧/播放/下载/短片导出交互
├── scripts/
│   ├── generate_samples.py     # 好/坏样片 + 参考哈希生成器（纯标准库）
│   ├── make_delay_variant.py   # 主样片副本：第 21/22 帧改为不同延时
│   └── repro_clip_export.py    # 选段短片端到端本地复现 + RSS/TTFB/字节数记录
├── tests/
│   └── selftest.py             # 端到端 + 像素比对 + 短片导出 + RSS 自测（46 项）
├── samples/                    # 生成的样片与 manifest（gitignore，脚本可重建）
├── selftest_result.json        # 最近一次 46 项自测结构化结果
└── clip_repro_result.json      # 最近一次短片复现结构化结果（运行复现脚本后生成）
```

运行期数据：`<APNG_DATA_DIR>/jobs/<job_id>/`，内含
`manifest.json`、`frames/frame_XXXX.png`（每帧整幅还原图）、
`thumbs/thumb_XXXX.png`（320px 缩略图）；原始上传解析后即删除。
Docker 中 `APNG_DATA_DIR=/data`，由命名卷 `apng-data` 持久化。

---

## 三、启动方式

### 方式 A：Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
# 健康检查：curl http://localhost:8000/healthz
```

Compose 已配置：端口 `8000:8000`、命名卷 `apng-data:/data`、
`MALLOC_ARENA_MAX=2`（抑制 glibc 多 arena 导致的 RSS 虚高）、
gunicorn `-k gthread -w 1 --threads 4 --timeout 600`、容器内 healthcheck。

在容器内也可以生成样片并自测（自测依赖见 `requirements-test.txt`，
运行镜像默认不装测试依赖）：

```bash
docker compose exec apng-frame-picker python scripts/generate_samples.py --output /data/samples
```

### 方式 B：本地 Python 直接运行（本仓库实测方式）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/gunicorn -k gthread -w 1 --threads 4 -b 0.0.0.0:8000 \
    --timeout 600 app.server:app
# 或开发模式：.venv/bin/python -m app.server
```

> 本开发沙箱的系统 Python 为 3.11.2 且无 pip/ensurepip，
> 我们通过 `get-pip.py` 在 `.venv` 中安装了与 `requirements.txt` 相同的版本完成全部实测。

---

## 四、网页使用流程

1. 打开 `http://localhost:8000`；
2. 把 `samples/good_intro.apng` 拖入上传区（或点击选择），点“上传并解析”；
   主样片在本机约 **18–19 秒**完成 121 帧还原（页面有进度与“逐帧还原中”提示）；
3. 上方元信息显示画布 `2048×2048 · RGBA · 8 位 · 非隔行`、动画帧 `120`；
4. 右侧“独立封面”卡可直接预览/下载封面；
5. 中间大预览区用 `⏮ ◀ 帧号跳转 ▶ ⏭`、方向键或胶片条**来回选帧**，
   可点“▶ 播放”按帧延迟轮播；
6. 点“⬇ 下载待机图 PNG”得到当前帧的整幅 RGBA PNG（棋盘格即透明区域），
   可直接导入旧字幕机。
7. **导出联播短片**：滚到“4. 联播短片导出”卡片，填首/尾动画帧号（点
   “首尾填当前帧”可把当前预览帧同时填入首尾），点“⬇ 下载 APNG 短片”。
   - 帧号越界或首帧晚于尾帧时，卡片内红字提示重选；
   - 选段内某帧已存 PNG 缺失/截断/CRC/SHA-256 不符时，红色面板报出
     **原动画帧号**并整段拒发；换一个不含坏帧的完好选段仍可下载；
   - 下载得到的 `.apng` 每帧都是整幅 RGBA、延时保留原分子分母，
     可独立循环播放，文件名 `apng-clip-<jid>-anim-<首>-<尾>.apng`。
8. 若上传坏文件，红色面板显示错误码与中文原因；重新选择文件即可继续。

---

## 五、HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 选帧页 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/runtime` | 服务进程当前/峰值 RSS（MiB，预算 160） |
| POST | `/api/upload`（别名 `/upload`） | multipart 字段 `file`；成功返回 `{ok:true, job:{...}}`，失败 422 `{ok:false,error:{code,message,...}}` |
| GET | `/api/jobs` | 任务列表 |
| GET | `/api/jobs/<jid>/manifest` | 完整清单（含每帧参数、哈希、URL） |
| GET | `/api/jobs/<jid>/frame/<index>.png` | 按 APNG 全序列 0 基索引取整幅还原图；`?dl=1` 触发下载 |
| GET | `/api/jobs/<jid>/picker/<frame_no>.png` | 按选帧编号（封面规则后的 1..N）取图；`?dl=1` |
| GET/POST | `/api/jobs/<jid>/clip.apng?first=&last=` | **选段 APNG 短片导出**：首/尾动画帧号（含两端）。成功 200 `image/apng` 附件；范围非法 400 `CLIP_BAD_RANGE`；已存 PNG 缺失/截断/CRC/SHA-256 不符 422 并带 `frame_no`，整段拒发 |
| GET | `/api/jobs/<jid>/cover.png` | 独立封面（索引 0） |
| GET | `/api/jobs/<jid>/thumb/<index>.png` | 320px 缩略图 |
| DELETE | `/api/jobs/<jid>` | 删除任务及其磁盘文件 |

示例：

```bash
# 上传
curl -sS -F "file=@samples/good_intro.apng" http://localhost:8000/api/upload | jq .job.job_id
# 下载第 42 个动画帧（整幅 RGBA PNG）
curl -OJ "http://localhost:8000/api/jobs/<jid>/picker/42.png?dl=1"
# 坏文件（返回 422 与原因）
curl -i -F "file=@samples/bad_rect.apng" http://localhost:8000/api/upload
```

上传响应 `job` 中关键字段：`canvas`、`apng`、`cover`、`picker_frames`、
`all_frames`、`animation_frame_count`、`cover_excluded_from_numbering`；
每个条目自带 `urls.full / urls.thumb / urls.download`（动画帧另有
`urls.picker / urls.picker_download`）。

---

## 六、样片脚本

```bash
python3 scripts/generate_samples.py [--output samples] [--frames 120] [--size 2048]
# 根目录垫片等价：python3 generate_samples.py
```

`--frames 120 --size 2048`（默认）产出：

| 文件 | 说明 |
|---|---|
| `good_intro.apng` | **任务主样片**：2048²、非隔行 8 位 RGBA；独立封面 1 帧（IDAT，带 `cvMn` 标记）+ 120 动画帧（共 121 fcTL，约 0.74 MiB）。含移动数字徽章（280–440px 局部矩形、沿轨迹移动）、1792×180 字幕条、(0,0) 与右下角贴边帧、4 个整幅关键帧（SCENE 01/02/03/FINALE 120）；dispose 周期覆盖 NONE/BACKGROUND/PREVIOUS（52/20/48 帧），blend 奇偶覆盖 SOURCE/OVER；关键帧大 fdAT 拆两块以覆盖多 fdAT 路径 |
| `good_standard_120.apng` | 严格标准 APNG：`acTL.num_frames=120`、120 fcTL、无标记，内容同类 |
| `plain_cover.png` | 独立静态 2048² RGBA PNG（验证普通 PNG 上传） |
| `expected/frame_XXXX.png` | 11 张参考还原帧（封面与代表帧，可目检） |
| `manifest.json` | 两个好样片每帧的参考 raw-RGBA SHA-256、矩形、dispose/blend、延迟 |
| `bad_signature.apng` | 签名被替换为 `NOTPNG!!` |
| `bad_crc_fctl.apng` / `bad_crc_fdat.apng` | 破坏一个 fcTL / fdAT 的 CRC 字段 |
| `bad_rect.apng` | fcTL width 改为 2049（**重算 CRC**，确保命中越界而非 CRC） |
| `bad_truncated.apng` | 整文件截断一半（截断在晚段 fdAT 中） |
| `bad_truncated_frame.apng` | 精确截在第 3 个 fcTL 的 CRC 之后（缺帧数据/ IEND） |
| `bad_truncated_data.apng` | 截在第一个 fdAT 数据块中间 |
| `bad_interlaced.apng` | IHDR interlace 置 1（**重算 CRC**） |

### 延时变体样片（短片导出专用）

```bash
python3 scripts/make_delay_variant.py [--samples samples]
```

在**不改动主样片像素**的前提下，复制 `good_intro.apng` 为
`good_intro_delay2122.apng`，仅把**第 21、22 个动画帧**的 fcTL 延时改成
互不相同、且刻意使用非 100 分母的两组分子/分母（重算 CRC），并生成
`manifest_delay2122.json`（像素 SHA-256 与主样片完全一致）：

| 动画帧 | 原延时 | 变体延时 | 等价毫秒 |
|---|---|---|---|
| 21 | 1/100 | **3/250** | 12 ms |
| 22 | 1/100 | **7/500** | 14 ms |
| 其余 118 帧 | 1/100 | 不变 | 10 ms |

用非 100 分母是为了验证短片**保留的是原分子/分母本身**，而不是只保留毫秒值。

---

## 七、自测与实测结果

自测命令（在已安装 `requirements.txt` 与 `requirements-test.txt` 的 venv 中）：

```bash
.venv/bin/python tests/selftest.py            # 使用 samples/ 现有样片（46 项）
.venv/bin/python tests/selftest.py --regen    # 先重新生成样片
.venv/bin/python scripts/repro_clip_export.py # 选段短片任务指定复现脚本（22 项）
```

### 7.1 全量自测（46 项）

最近一次完整运行（最终代码树，gunicorn `-k gthread -w 1 --threads 4`，
与 Docker CMD 相同）结果：**46/46 项通过，退出码 0**；结构化结果见
`selftest_result.json`。原有 35 项能力全部保持，新增 11 项短片断言
（范围校验、acTL/帧数、整幅 fcTL、RGBA 哈希、延时分子分母、截断/缺失
拒发报帧号、完好选段可下载、Pillow 独立解码）。关键实测：

| 项目 | 实测结果 |
|---|---|
| 服务启动/健康检查/首页/静态 JS/`/upload` 别名 | 全部通过（gunicorn 1s 内就绪） |
| 主样片上传解析（121 fcTL、2048²） | HTTP 200，服务端处理 **18.4–19.3 s**（本机 12 核容器） |
| 清单计数 | `all_frames=121`、`picker_frames=120`、`cover.index=0`、`cover_excluded=True`；帧号 1..120 ↔ 索引 1..120 |
| **120 个动画帧下载后像素比对** | 用 Pillow 解码下载 PNG 为 RGBA，与 `samples/manifest.json` 中**独立参考合成器**的逐帧 SHA-256 比对：**0 个不一致** |
| 来回选帧序列 `1→120→2→119→30→90→60→48→1→120→42→7→119` | 全部 200 且像素哈希正确 |
| **短片范围校验** | 越界（0、121）/首帧晚于尾帧（80→60）/非整数 → 全部 `400 CLIP_BAD_RANGE` |
| **短片 21..100（主样片）** | acTL 80 帧、num_plays=0；每帧整幅 2048² fcTL（x/y=0、SOURCE/NONE）；80 帧 RGBA SHA-256 与选帧页画面/清单**逐帧一致**；延时分子分母逐帧保留；Pillow 识别 `n_frames=80` |
| **截断/缺失拒发** | 截断段末 PNG（帧 100）→ `422 CLIP_FRAME_TRUNCATED` 且 `frame_no=100`；删除帧 50 PNG → `422 CLIP_FRAME_MISSING` 且 `frame_no=50`；CRC 损坏→`CLIP_FRAME_CRC`、像素调包→`CLIP_FRAME_MISMATCH` 均报对应帧号 |
| **完好选段不受影响** | 同任务 21..99（不含坏帧）在拒发后仍 200 下载，79 帧像素/延时正确 |
| 8 种坏样片 | 全部 HTTP 422，错误码 `BAD_SIGNATURE / CRC_MISMATCH×2 / RECT_OUT_OF_BOUNDS / TRUNCATED×3 / UNSUPPORTED_FORMAT` |
| 坏文件后服务延续 | 8 个坏样片连续拒收后，再次上传主样片 200；普通 PNG 200 且像素一致；DELETE 后清单 404 |
| **服务进程峰值 RSS（含短片导出）** | gunicorn **worker VmHWM = 136.0 MiB**（`/api/runtime` 同值），**≤ 160 MiB 预算，余量约 24 MiB**；不含短片导出的常规流程仍约 109 MiB |

### 7.2 任务指定复现脚本（22 项，`scripts/repro_clip_export.py`）

完整复现“**延时变体副本（21/22 帧不同延时）→ 导出 21..100 → 截断段末
已存 PNG 复测 → 完好选段可下载 → 两次导出 RSS / 好片 TTFB / 文件字节数**”，
最近一次结果 **22/22 通过**，结构化结果见 `clip_repro_result.json`：

| 指标 | 实测值 |
|---|---|
| 好片选段 21..100 | HTTP 200 `image/apng`，文件名 `apng-clip-<jid>-anim-021-100.apng` |
| **好片文件字节数** | **6,118,996 字节（约 5.84 MiB）**，80 帧 |
| **好片首字节等待时间 TTFB** | **9.30 s（同机多次 9.3–9.9 s）**——含服务端逐帧校验+整幅重封装的完整处理时间，封装完成后才发首字节 |
| 第 21/22 帧延时 | 短片中分别为 **3/250、7/500**，与变体源 fcTL 完全一致；其余帧 1/100 |
| 80 帧 RGBA | 与选帧页 PNG 端点、`manifest_delay2122.json` 三方 SHA-256 全一致；首帧（原 320×320 局部帧）切成静态 PNG 可被 Pillow 独立解码为 2048² |
| 截断段末 PNG（帧 100，去尾 120 字节） | 同选段重导 → `422 CLIP_FRAME_TRUNCATED`、`frame_no=100`，整段拒发 |
| 同任务完好选段 21..99 | 拒发后仍 200，79 帧像素/延时正确；仅含坏帧的 100..100 单帧选段同样拒发并报 100 |
| **两次导出期间峰值 RSS** | **127.4 MiB（采样 VmHWM，/api/runtime=127.4）≤ 160 MiB**，余量约 32.6 MiB |

> TTFB 说明：本实现先在服务端把选段**全部帧校验并封装到临时文件**、确认无坏帧
> 后才开始发响应字节，因此 TTFB 等于“校验+封装”的处理时长（约 9.3 s/80 帧），
> 而文件本身仅约 5.8 MiB；这样能保证客户端要么收到完整好片，要么收到明确的
> 422 拒发 JSON，不会收到半截 APNG。

解析器单进程基准（不含 Flask）：处理主样片约 19 s、`ru_maxrss` 峰值
约 66–82 MiB（随 PNG 编码缓冲优化略有变化）。

**第三方库交叉验证**：Pillow 11.3 能识别主样片 `n_frames=121`、导出短片
`n_frames=80`；对封面、贴边 SOURCE 帧、关键帧（索引 0/1/30/120），Pillow
解出的画面与本服务输出**逐像素 0 差异**。对少数半透明 OVER 帧，Pillow 自带
APNG 合成走 `paste(..., mask=RGBA)` 的近似路径，结果 alpha 停留在源帧 alpha
（例如不透明封面之上的半透明徽章处仍为 215 而非规范 source-over 应得的 255）；
本服务采用规范的非预乘 source-over 整数公式，并与 `generate_samples.py` 中
**另写的一套参考合成器**在全部 241 帧（主样片 121 + 标准样片 120）上哈希完全
一致，因此以规范实现与独立参考为准。ImageMagick 6 此构建的 APNG coder
仅导出默认帧，未作为合成依据。

---

## 八、为什么 RSS 能稳定 ≤ 160 MiB

- 每帧画布只有一张 `2048×2048×4 ≈ 16.8 MiB` 的 `bytearray`，全任务复用；
- 帧矩形解压缓冲最大同为约 16.8 MiB，单帧处理完即释放；
  `DISPOSE_PREVIOUS` 的保存区仅在该帧矩形大小（样片中均为小/中矩形）；
- 不在内存保存 120 帧还原结果：每帧合成后立即编码 PNG 写到
  `jobs/<jid>/frames/`，选帧/下载由 Flask `send_from_directory` 走文件发送；
- 上传用 `FileStorage.save` 分块落盘，不 `read()` 整个文件；
- 缩略图逐像素最近邻生成（输出仅 320²），不引入 numpy/Pillow 运行时；
- **短片导出同样流式控内存**：已存 PNG 用 `decompressobj` 逐行解压、凑够一行
  即就地反滤波并搬入紧凑 RGBA 缓冲（只保留行级尾部 + 上一还原行 + 一张画布，
  不再同时持有 idat/整幅解压/反滤波/紧凑 RGBA 四份大缓冲）；APNG 重新压缩时
  首帧 IDAT 仅暂存压缩后数据（数百 KiB），后续帧每 1 MiB 写一个 fdAT 落盘，
  80 帧短片导出期间 worker 峰值仅约 127 MiB；
- 运行镜像只装 Flask+gunicorn（无 Pillow/numpy），gunicorn 单 worker、
  `MALLOC_ARENA_MAX=2`；实测常规流程 worker 峰值约 109 MiB、含短片导出约 127–136 MiB。

---

## 九、已知限制与待补项

1. **本开发沙箱没有 Docker CLI / daemon（也无 sudo）**，因此未能在本机实际执行
   `docker compose up --build`；已用与 Dockerfile CMD **完全相同的 gunicorn 参数**
   在 Python 3.11.2 + 锁定依赖的 venv 中完成全链路自测（`tests/selftest.py`
   46/46、`scripts/repro_clip_export.py` 22/22，RSS 均达标）。
   交付到带 Docker 的评测机后，建议先跑 `docker compose up --build` 复验镜像构建
   与健康检查（Dockerfile 仅使用官方 `python:3.11-slim` 与 PyPI 依赖，
   新增脚本随 `COPY scripts ./scripts` 自动进入镜像，无需改 Dockerfile）。
2. 输入画像严格限定为**非隔行 8 位 RGBA**；8 位 RGB/索引色/灰度或 Adam7 隔行会被
   明确拒收（样片 `bad_interlaced.apng` 覆盖隔行路径）。如需兼容 RGB，可在
   IHDR 校验后把 `color_type=2` 行按 3 字节解码并扩成 RGBA（改动集中在
   `process_apng` 的期望长度与反滤波 bpp）。
3. 上传解析与短片封装均为**同步**处理：主样片上传约 19 s、80 帧短片导出约 9 s
   （评测机 CPU 若更慢可能更长），gunicorn timeout 设为 600 s，前端超时
   10 分钟；若后续要支持更大/更多样片，可改为“后台线程 +
   `/api/jobs/<jid>/status` 轮询”或分块流式响应。
4. 短片采用“**先整段校验+封装到临时文件，再发响应**”策略，客户端要么收到完整
   好片、要么收到 422 拒发 JSON，不会收到半截 APNG；代价是好片 TTFB 包含完整
   封装时间（80 帧约 9.3 s）。临时短片响应结束即删，不长期占盘。
5. 服务无鉴权/多租户/上传配额（仅有 300 MiB 大小上限）；任务文件保存在
   Compose 命名卷，可通过 `DELETE /api/jobs/<jid>` 清理或 `docker compose down -v` 清空。
6. 本环境无可用浏览器二进制，未做真实浏览器自动化点击；前端已通过
   `node --check` 语法检查、静态资源 200 与后端 API 全流程联调（短片卡片的
   范围预校验、blob 下载、错误面板逻辑均在 `app/static/app.js`，无外部依赖）。
7. `cvMn` 封面标记是本项目为“独立封面不计入帧号”引入的私有约定块；
   不带标记的标准 APNG 按全部 fcTL 帧编号（见第一节说明）。

---

## 十、完工核对（本次改动文件）

本次在原有选帧服务基础上**新增选段 APNG 短片导出能力**（均在 `/workspace`，
git 工作区未自动 commit）：

**新增**

- `app/clip.py`：已存 PNG 四类完整性校验（缺失/截断/CRC/RGBA SHA-256，带原
  动画帧号）+ 流式 APNG 短片封装（整幅 fcTL、原延时分子分母、首帧唯一 IDAT、
  后续帧多 fdAT、临时文件失败即清）；
- `scripts/make_delay_variant.py`：主样片副本，第 21/22 帧改为不同延时
  （3/250、7/500），输出 `good_intro_delay2122.apng` 与 `manifest_delay2122.json`；
- `scripts/repro_clip_export.py`：任务指定的本地复现脚本（22 项，含两次导出
  RSS、好片 TTFB、文件字节数、截断复测、完好选段可下载），结果写
  `clip_repro_result.json`。

**修改**

- `app/server.py`：新增 `GET/POST /api/jobs/<jid>/clip.apng` 路由、范围 400 /
  存储损坏 422 错误、请求结束临时文件清理（`g._cleanups` + 固定 after_request）；
- `app/static/index.html`、`app/static/style.css`、`app/static/app.js`：
  “联播短片导出”卡片（首尾帧号输入、范围预校验、blob 下载、错误面板）；
- `tests/selftest.py`：在原 35 项基础上新增 11 项短片断言（共 46 项）与纯标准
  库 APNG 解析辅助；
- `.gitignore`：忽略新增的复现/注入测试数据目录与 `clip_repro_result.json`；
- `README.md`：功能、API、样片、实测结果、内存与待补项更新。

**生成产物（脚本可重建，均被 .gitignore 忽略）**

- `samples/good_intro_delay2122.apng`、`samples/manifest_delay2122.json`；
- `selftest_result.json`（46 项自测）、`clip_repro_result.json`（22 项复现）。

自测复现：

```bash
.venv/bin/python tests/selftest.py             # 46/46，含短片导出，峰值约 136 MiB
.venv/bin/python scripts/repro_clip_export.py  # 22/22，两次导出峰值 127.4 MiB
```
