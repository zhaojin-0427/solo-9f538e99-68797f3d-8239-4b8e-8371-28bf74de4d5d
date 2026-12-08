#!/usr/bin/env python3
"""联播短片（选段 APNG）端到端本地复现脚本。

完整复现任务要求的复测流程：

1. 用与 Docker Compose 相同的 gunicorn 命令本地启动选帧服务；
2. 用 2048×2048、120 帧主样片的**延时变体副本**（第 21/22 帧延时不同，
   由 scripts/make_delay_variant.py 生成）上传解析；
3. 导出动画帧 **21..100** 的 APNG 短片：
   - 校验短片为可独立播放的 APNG（acTL/fcTL/IDAT/fdAT、每帧整幅 2048²）；
   - 逐帧 RGBA SHA-256 与选帧页已还原画面（manifest 清单 + 逐帧 PNG 端点）一致；
   - 第 21/22 帧延时保留原分子/分母（3/250、7/500），其余帧为 1/100；
   - 记录好片下载的**首字节等待时间（TTFB）**与**文件字节数**；
4. 把任务目录中**段末已存 PNG（动画帧 100）截断**后重新导出同一选段，
   断言整段拒发（HTTP 422）且报出的原动画帧号为 100；
5. 断言同一任务的**完好选段**（如 21..99）仍可成功下载；
6. 断言帧号越界 / 首帧晚于尾帧返回 400 CLIP_BAD_RANGE；
7. 两次导出期间采样服务进程峰值 RSS，断言 ≤ 160 MiB；
8. 结构化结果写入 clip_repro_result.json。

用法：
    .venv/bin/python scripts/repro_clip_export.py
依赖：requests、Pillow（见 requirements-test.txt）；APNG 解析本身用标准库。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
RESULT_JSON = ROOT / "clip_repro_result.json"
RSS_BUDGET_MIB = 160
FIRST_NO, LAST_NO = 21, 100
VARIANT = "good_intro_delay2122.apng"

CHECKS: list[dict] = []
METRICS: dict = {}


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def proc_status_field(pid: int, field: str) -> int | None:
    try:
        for line in (Path("/proc") / str(pid) / "status").read_text().splitlines():
            if line.startswith(field + ":"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def child_pids(ppid: int) -> list[int]:
    out = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            stat = (p / "stat").read_text()
            rest = stat[stat.rfind(")") + 2:].split()
            if int(rest[1]) == ppid:
                out.append(int(p.name))
        except (OSError, IndexError, ValueError):
            continue
    return out


class RssSampler:
    """后台每 0.2s 读取 master+worker 的 VmHWM/VmRSS，取导出期间峰值。"""

    def __init__(self, pids: list[int]):
        self.pids = pids
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.peak_hwm_mib = 0.0
        self.peak_rss_mib = 0.0
        self.samples = 0

    def _run(self) -> None:
        while not self._stop.is_set():
            for pid in self.pids:
                hwm = proc_status_field(pid, "VmHWM")
                rss = proc_status_field(pid, "VmRSS")
                if hwm:
                    self.peak_hwm_mib = max(self.peak_hwm_mib, hwm / 1024)
                if rss:
                    self.peak_rss_mib = max(self.peak_rss_mib, rss / 1024)
            self.samples += 1
            self._stop.wait(0.2)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 纯标准库 APNG 短片解析（只用于复现脚本侧独立核对，不走服务端代码）
# ---------------------------------------------------------------------------
PNG_SIG = b"\x89PNG\r\n\x1a\n"


def parse_apng(data: bytes) -> dict:
    """解析 APNG 为 acTL 信息与每帧 (fcTL, 解压后整幅 RGBA bytes)。"""
    assert data[:8] == PNG_SIG, "不是 PNG/APNG 签名"
    off = 8
    width = height = None
    num_frames = num_plays = None
    frames: list[dict] = []
    cur_fctl = None
    cur_buf = bytearray()
    seq_prev = None
    saw_iend = False

    def finalize():
        if cur_fctl is None:
            return
        raw = zlib.decompress(bytes(cur_buf))
        fw, fh = cur_fctl["width"], cur_fctl["height"]
        assert len(raw) == fh * (fw * 4 + 1), "帧像素长度不符"
        rgba = bytearray(fw * fh * 4)
        stride_src = fw * 4 + 1
        for y in range(fh):
            s = y * stride_src + 1
            d = y * fw * 4
            rgba[d:d + fw * 4] = raw[s:s + fw * 4]
        frames.append({**cur_fctl, "rgba": bytes(rgba)})

    while off + 8 <= len(data):
        ln = struct.unpack(">I", data[off:off + 4])[0]
        ctype = data[off + 4:off + 8]
        body = data[off + 8:off + 8 + ln]
        crc_stored = struct.unpack(
            ">I", data[off + 8 + ln:off + 12 + ln])[0]
        assert crc_stored == (zlib.crc32(ctype + body) & 0xFFFFFFFF), \
            f"块 {ctype} CRC 不符"
        off += 12 + ln

        if ctype == b"IHDR":
            width, height, bd, ct, _comp, _filt, interlace = \
                struct.unpack(">IIBBBBB", body)
            assert (bd, ct, interlace) == (8, 6, 0), "画像不是非隔行 8bit RGBA"
        elif ctype == b"acTL":
            num_frames, num_plays = struct.unpack(">II", body)
        elif ctype == b"fcTL":
            finalize()
            seq, fw, fh, fx, fy, dn, dd, dispose_op, blend_op = \
                struct.unpack(">IIIIIHHBB", body)
            if seq_prev is not None:
                assert seq > seq_prev, "序列号未严格递增"
            seq_prev = seq
            cur_fctl = {"seq": seq, "width": fw, "height": fh, "x": fx, "y": fy,
                        "delay_num": dn, "delay_den": dd,
                        "dispose_op": dispose_op, "blend_op": blend_op}
            cur_buf = bytearray()
        elif ctype == b"IDAT":
            cur_buf.extend(body)
        elif ctype == b"fdAT":
            seq = struct.unpack(">I", body[:4])[0]
            assert seq_prev is None or seq > seq_prev, "fdAT 序列号乱序"
            seq_prev = seq
            cur_buf.extend(body[4:])
        elif ctype == b"IEND":
            saw_iend = True
            break
    finalize()
    assert saw_iend, "缺 IEND，文件被截断"
    return {"width": width, "height": height, "num_frames": num_frames,
            "num_plays": num_plays, "frames": frames}


def png_rgba_sha(content: bytes) -> tuple[str, tuple[int, int]]:
    im = Image.open(io.BytesIO(content))
    im.load()
    rgba = im.convert("RGBA")
    return hashlib.sha256(rgba.tobytes()).hexdigest(), rgba.size


def main() -> int:
    # ---- 0. 样片准备 -------------------------------------------------------
    variant = SAMPLES / VARIANT
    if not variant.is_file():
        print("== 生成延时变体样片 ==")
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "make_delay_variant.py"),
                            "--samples", str(SAMPLES)],
                           cwd=str(ROOT), capture_output=True, text=True, timeout=180)
        print(r.stdout.strip())
        if r.returncode != 0:
            print(r.stderr)
            raise SystemExit("延时变体样片生成失败")
    variant_manifest = json.loads(
        (SAMPLES / "manifest_delay2122.json").read_text(encoding="utf-8"))

    data_dir = ROOT / ".clip-repro-data"
    import shutil
    if data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True)
    server_log = data_dir / "server.log"

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["APNG_DATA_DIR"] = str(data_dir)
    env["MALLOC_ARENA_MAX"] = "2"
    env["PYTHONUNBUFFERED"] = "1"

    print(f"== 启动 gunicorn（与 Docker CMD 一致）端口 {port} ==")
    log_fh = server_log.open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "gunicorn", "-k", "gthread", "-w", "1",
         "--threads", "4", "-b", f"127.0.0.1:{port}", "--timeout", "600",
         "app.server:app"],
        cwd=str(ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT,
    )
    session = requests.Session()
    rss_budget_ok = False
    try:
        healthy = False
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                rr = session.get(base + "/healthz", timeout=3)
                if rr.status_code == 200 and rr.json().get("ok"):
                    healthy = True
                    break
            except requests.RequestException:
                pass
            time.sleep(1)
        check("服务启动并通过 /healthz", healthy, f"pid={proc.pid}")
        if not healthy:
            print(server_log.read_text(errors="replace")[-4000:])
            return finish(1)

        worker = child_pids(proc.pid)
        pids = [proc.pid] + worker
        check("gunicorn 单 worker 结构", len(worker) == 1, f"pids={pids}")

        # ---- 1. 上传延时变体样片 -------------------------------------------
        t0 = time.time()
        with variant.open("rb") as fh:
            r = session.post(base + "/api/upload",
                             files={"file": (variant.name, fh, "application/octet-stream")},
                             timeout=(10, 600))
        up = r.json() if r.content else {}
        check("延时变体样片上传 200", r.status_code == 200 and up.get("ok") is True,
              f"status={r.status_code} 耗时 {time.time()-t0:.1f}s")
        job = up.get("job") or {}
        jid = job.get("job_id", "")
        check("画布 2048×2048 / 120 动画帧 / 封面不计帧号",
              job.get("canvas", {}).get("width") == 2048
              and job.get("animation_frame_count") == 120
              and job.get("cover_excluded_from_numbering") is True,
              f"jid={jid}")

        # 清单里 21/22 的延时分子分母
        picker = job["picker_frames"]
        d21, d22 = picker[20], picker[21]
        check("manifest 记录第 21/22 帧为不同延时（3/250、7/500）",
              (d21["delay_num"], d21["delay_den"]) == (3, 250)
              and (d22["delay_num"], d22["delay_den"]) == (7, 500),
              f"21={d21['delay_num']}/{d21['delay_den']} 22={d22['delay_num']}/{d22['delay_den']}")

        # ---- 2. 第一次导出 21..100（好片），RSS 采样包裹整个请求 -----------
        url = base + f"/api/jobs/{jid}/clip.apng"
        with RssSampler(pids) as sampler1:
            t_start = time.perf_counter()
            r = session.get(url, params={"first": FIRST_NO, "last": LAST_NO},
                            timeout=(10, 600), stream=True)
            ttfb1 = time.perf_counter() - t_start
            check("好片选段返回 200 且为 image/apng 附件",
                  r.status_code == 200 and "image/apng" in r.headers.get("Content-Type", ""),
                  f"status={r.status_code} ct={r.headers.get('Content-Type')} "
                  f"cd={r.headers.get('Content-Disposition', '')[:80]}")
            clip1 = r.content
        r.close()
        size1 = len(clip1)
        METRICS["good_clip"] = {
            "range": [FIRST_NO, LAST_NO],
            "ttfb_seconds": round(ttfb1, 3),
            "bytes": size1,
        }
        check("记录好片 TTFB 与字节数", size1 > 0 and ttfb1 > 0,
              f"TTFB={ttfb1:.3f}s bytes={size1}")

        # ---- 3. 独立解析短片并逐帧核对 -------------------------------------
        apng = parse_apng(clip1)
        expect_count = LAST_NO - FIRST_NO + 1
        check("短片 acTL 帧数与选段一致（80 帧）",
              apng["num_frames"] == expect_count and len(apng["frames"]) == expect_count,
              f"declared={apng['num_frames']} parsed={len(apng['frames'])}")
        check("短片每帧均为整幅 2048×2048、x/y=0、SOURCE/NONE",
              all(f["width"] == 2048 and f["height"] == 2048 and f["x"] == 0
                  and f["y"] == 0 and f["blend_op"] == 0 and f["dispose_op"] == 0
                  for f in apng["frames"]),
              "全部 80 帧整幅 fcTL")
        check("短片 num_plays=0（可循环独立播放）", apng["num_plays"] == 0)

        # 延时分子分母逐帧核对
        delay_bad = []
        for pos, f in enumerate(apng["frames"]):
            no = FIRST_NO + pos
            src = picker[no - 1]
            if (f["delay_num"], f["delay_den"]) != (src["delay_num"], src["delay_den"]):
                delay_bad.append((no, (f["delay_num"], f["delay_den"]),
                                  (src["delay_num"], src["delay_den"])))
        check("每帧延时保留原分子/分母（含 21=3/250、22=7/500）",
              not delay_bad, f"不符={delay_bad[:3]}")
        check("第 21/22 帧延时在短片中确实不同",
              (apng["frames"][0]["delay_num"], apng["frames"][0]["delay_den"]) == (3, 250)
              and (apng["frames"][1]["delay_num"], apng["frames"][1]["delay_den"]) == (7, 500))

        # RGBA 逐帧核对：短片帧哈希 == 选帧页 PNG 端点 == 变体清单哈希
        ref_frames = {f["frame_no"]: f for f in variant_manifest["headline"]["frames"]}
        pixel_bad = []
        for pos, f in enumerate(apng["frames"]):
            no = FIRST_NO + pos
            clip_sha = hashlib.sha256(f["rgba"]).hexdigest()
            # 选帧页已还原画面（picker 端点返回的 PNG）
            rp = session.get(base + f"/api/jobs/{jid}/picker/{no}.png", timeout=60)
            page_sha, page_size = png_rgba_sha(rp.content) if rp.ok else ("", None)
            manifest_sha = ref_frames[no]["sha256_raw_rgba"]
            if clip_sha != page_sha or clip_sha != manifest_sha \
                    or page_size != (2048, 2048):
                pixel_bad.append((no, clip_sha[:12], page_sha[:12], manifest_sha[:12]))
        check("短片 80 帧整幅 RGBA 与选帧页画面/清单 SHA-256 全部一致"
              "（局部帧起播也独立成立）",
              not pixel_bad, f"不一致={pixel_bad[:3]}")

        # 用 Pillow 交叉验证短片可被独立解码且帧数正确
        try:
            im = Image.open(io.BytesIO(clip1))
            n_frames = getattr(im, "n_frames", 1)
            check("Pillow 可独立打开短片且识别 80 帧", n_frames == expect_count,
                  f"n_frames={n_frames}")
        except Exception as exc:  # Pillow APNG 支持差异时不致命
            check("Pillow 可独立打开短片且识别 80 帧", False, str(exc))

        # ---- 4. 范围错误：越界 / 首帧晚于尾帧 -------------------------------
        r1 = session.get(url, params={"first": 0, "last": 100}, timeout=30)
        r2 = session.get(url, params={"first": 90, "last": 121}, timeout=30)
        r3 = session.get(url, params={"first": 80, "last": 60}, timeout=30)
        r4 = session.get(url, params={"first": "abc", "last": 60}, timeout=30)
        range_ok = all(r.status_code == 400 and r.json().get("error", {}).get("code")
                       == "CLIP_BAD_RANGE" for r in (r1, r2, r3, r4))
        check("帧号越界/首帧晚于尾帧/非整数 → 400 CLIP_BAD_RANGE 提示重选",
              range_ok, f"codes={[r1.status_code, r2.status_code, r3.status_code, r4.status_code]}")

        # ---- 5. 截断段末已存 PNG（动画帧 100）后复测 ------------------------
        job_dir = data_dir / "jobs" / jid
        target_png = job_dir / picker[LAST_NO - 1]["png"]
        original = target_png.read_bytes()
        check("段末已存 PNG 定位正确（动画帧 100）",
              target_png.name == "frame_0100.png" and len(original) > 200,
              f"{target_png} {len(original)} bytes")
        # 截掉末尾 120 字节：同时破坏 IEND/最后一块 CRC，命中截断/CRC 检查
        target_png.write_bytes(original[:-120])
        try:
            with RssSampler(pids) as sampler2:
                t_start = time.perf_counter()
                r = session.get(url, params={"first": FIRST_NO, "last": LAST_NO},
                                timeout=(10, 600))
                ttfb2 = time.perf_counter() - t_start
            body = r.json() if r.content else {}
            err = body.get("error") or {}
            check("截断后同一选段整段拒发（422）",
                  r.status_code == 422 and body.get("ok") is False
                  and err.get("code") in ("CLIP_FRAME_TRUNCATED", "CLIP_FRAME_CRC"),
                  f"status={r.status_code} code={err.get('code')}")
            check("拒发错误报出原动画帧号 100",
                  err.get("frame_no") == 100, f"frame_no={err.get('frame_no')}")
            METRICS["rejected_clip"] = {
                "range": [FIRST_NO, LAST_NO],
                "ttfb_seconds": round(ttfb2, 3),
                "status": r.status_code, "code": err.get("code"),
                "frame_no": err.get("frame_no"),
            }

            # ---- 6. 同一任务的完好选段仍可下载（21..99，不含坏帧 100） ----
            r = session.get(url, params={"first": FIRST_NO, "last": LAST_NO - 1},
                            timeout=(10, 600))
            check("同一任务完好选段 21..99 仍可下载",
                  r.status_code == 200 and "image/apng" in r.headers.get("Content-Type", ""),
                  f"status={r.status_code}")
            if r.ok:
                sub = parse_apng(r.content)
                check("完好选段短片为 79 帧且像素/延时仍正确",
                      sub["num_frames"] == 79
                      and (sub["frames"][0]["delay_num"],
                           sub["frames"][0]["delay_den"]) == (3, 250)
                      and hashlib.sha256(sub["frames"][-1]["rgba"]).hexdigest()
                      == ref_frames[99]["sha256_raw_rgba"],
                      f"frames={sub['num_frames']}")

            # 单帧选段（只含坏帧）也必须拒发且报 100
            r = session.get(url, params={"first": 100, "last": 100}, timeout=60)
            err = (r.json() or {}).get("error", {})
            check("仅含坏帧的单帧选段同样拒发并报帧号 100",
                  r.status_code == 422 and err.get("frame_no") == 100,
                  f"status={r.status_code}")
        finally:
            # 恢复存储，保证脚本可重复运行时状态清晰
            target_png.write_bytes(original)

        # ---- 7. RSS 预算（两次导出期间峰值） -------------------------------
        peak = max(sampler1.peak_hwm_mib, sampler2.peak_hwm_mib)
        api_peak = None
        rr = session.get(base + "/api/runtime", timeout=10)
        if rr.ok:
            api_peak = rr.json().get("runtime", {}).get("rss_peak_mib")
        rss_budget_ok = peak <= RSS_BUDGET_MIB
        METRICS["rss"] = {
            "sampled_peak_hwm_mib": round(peak, 1),
            "api_rss_peak_mib": api_peak,
            "budget_mib": RSS_BUDGET_MIB,
            "sampler1_peak_mib": round(sampler1.peak_hwm_mib, 1),
            "sampler2_peak_mib": round(sampler2.peak_hwm_mib, 1),
        }
        check(f"两次导出期间服务进程峰值 RSS ≤ {RSS_BUDGET_MIB} MiB",
              rss_budget_ok,
              f"采样峰值={peak:.1f} MiB /api/runtime={api_peak} "
              f"（s1={sampler1.peak_hwm_mib:.1f} s2={sampler2.peak_hwm_mib:.1f}）")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fh.close()

    return finish(0 if all(c["ok"] for c in CHECKS) else 1)


def finish(code: int) -> int:
    passed = sum(1 for c in CHECKS if c["ok"])
    result = {
        "passed": passed, "total": len(CHECKS),
        "all_passed": passed == len(CHECKS),
        "metrics": METRICS,
        "rss_budget_mib": RSS_BUDGET_MIB,
        "checks": CHECKS,
    }
    RESULT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(f"\n== 复现结果：{passed}/{len(CHECKS)} 通过 ==")
    print(f"== 指标：{json.dumps(METRICS, ensure_ascii=False)} ==")
    print(f"== 详细结果写入 {RESULT_JSON} ==")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
