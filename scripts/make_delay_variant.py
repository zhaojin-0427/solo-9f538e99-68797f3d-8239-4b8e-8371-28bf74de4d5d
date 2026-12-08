#!/usr/bin/env python3
"""生成联播短片导出用的延时变体样片（纯标准库）。

任务要求：用现有 2048×2048、120 帧主样片（``samples/good_intro.apng``）的**副本**，
仅把第 21、22 个动画帧的 fcTL 延时改成**互不相同且不同于其它帧**的分子/分母，
其余字节（像素、矩形、处置、混合、CRC 结构）保持不变，输出为
``samples/good_intro_delay2122.apng``，并写出对应的 ``manifest_delay2122.json``。

帧号约定与主样片一致：文件内第 0 个 fcTL 是独立封面（不计入动画帧号），
动画帧号 1..120 对应文件内第 1..120 个 fcTL，因此“动画帧 21/22”要改的是
文件内第 21/22 个 fcTL（fcTL 列表下标 21/22，即第 22/23 个 fcTL 块）。

延时选择（刻意使用非 100 的分母，验证“保留原分子分母”而非只保留毫秒值）：
  * 动画帧 21：delay_num=3, delay_den=250  → 3/250 s = 12 ms
  * 动画帧 22：delay_num=7, delay_den=500  → 7/500 s = 14 ms
  * 其余帧：原样 1/100（10 ms）

用法：
    python3 scripts/make_delay_variant.py [--samples samples]
"""

from __future__ import annotations

import argparse
import json
import struct
import zlib
from pathlib import Path

SIG = b"\x89PNG\r\n\x1a\n"

# 动画帧号 -> (delay_num, delay_den)
DELAY_OVERRIDES = {
    21: (3, 250),
    22: (7, 500),
}


def parse_chunks(data: bytes) -> list[dict]:
    if data[:8] != SIG:
        raise ValueError("源文件 PNG 签名错误，不是主样片副本")
    off = 8
    chunks: list[dict] = []
    while off + 8 <= len(data):
        ln = struct.unpack(">I", data[off:off + 4])[0]
        typ = data[off + 4:off + 8]
        body_start = off + 8
        body = data[body_start:body_start + ln]
        crc = data[body_start + ln:body_start + ln + 4]
        chunks.append({"type": typ, "data": bytearray(body),
                       "start": off, "end": body_start + ln + 4})
        off = body_start + ln + 4
        if typ == b"IEND":
            break
    return chunks


def rebuild(chunks: list[dict]) -> bytes:
    out = bytearray(SIG)
    for c in chunks:
        body = bytes(c["data"])
        crc = zlib.crc32(c["type"] + body) & 0xFFFFFFFF
        out += struct.pack(">I", len(body)) + c["type"] + body + struct.pack(">I", crc)
    return bytes(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", default=str(
        Path(__file__).resolve().parents[1] / "samples"),
        help="样片目录（默认仓库 samples/）")
    args = ap.parse_args()

    samples = Path(args.samples)
    src = samples / "good_intro.apng"
    if not src.is_file():
        raise SystemExit(f"缺少主样片 {src}，请先运行 scripts/generate_samples.py")

    data = src.read_bytes()
    chunks = parse_chunks(data)
    fctl_indices = [i for i, c in enumerate(chunks) if c["type"] == b"fcTL"]
    if len(fctl_indices) != 121:
        raise SystemExit(f"主样片应有 121 个 fcTL（封面 1 + 动画 120），实际 {len(fctl_indices)}")

    changed: list[dict] = []
    # 文件内第 0 个 fcTL=封面；动画帧 k 对应 fcTL 列表下标 k
    for frame_no, (dn, dd) in DELAY_OVERRIDES.items():
        chunk_idx = fctl_indices[frame_no]
        body = chunks[chunk_idx]["data"]
        if len(body) != 26:
            raise SystemExit(f"fcTL 数据长度异常：{len(body)}")
        seq, fw, fh, fx, fy, old_dn, old_dd, dispose_op, blend_op = \
            struct.unpack(">IIIIIHHBB", bytes(body))
        struct.pack_into(">HH", body, 20, dn, dd)  # delay_num@20, delay_den@22
        changed.append({
            "frame_no": frame_no,
            "fcTL_chunk_index": chunk_idx,
            "sequence_number": seq,
            "old": {"delay_num": old_dn, "delay_den": old_dd},
            "new": {"delay_num": dn, "delay_den": dd},
            "rect": {"x": fx, "y": fy, "width": fw, "height": fh},
            "dispose_op": dispose_op, "blend_op": blend_op,
        })

    out_path = samples / "good_intro_delay2122.apng"
    out_path.write_bytes(rebuild(chunks))

    # 同步一份只覆盖延时字段的清单；像素 SHA-256 与主样片完全一致（未改像素）
    base_manifest = json.loads((samples / "manifest.json").read_text(encoding="utf-8"))
    head = base_manifest["headline"]
    for item in changed:
        fr = head["frames"][item["frame_no"] - 1]
        if fr["frame_no"] != item["frame_no"]:
            raise SystemExit("清单帧号错位，终止")
        fr["delay_num"] = item["new"]["delay_num"]
        fr["delay_den"] = item["new"]["delay_den"]
        fr["delay_ms"] = int(round(
            item["new"]["delay_num"] / item["new"]["delay_den"] * 1000))
        fr["delay_original"] = (
            f"{item['new']['delay_num']}/{item['new']['delay_den']} s")

    variant_manifest = {
        "generator": "scripts/make_delay_variant.py",
        "base_file": "good_intro.apng",
        "file": out_path.name,
        "canvas": base_manifest["canvas"],
        "source_bytes": out_path.stat().st_size,
        "note": "主样片副本；仅动画帧 21/22 的 fcTL 延时分子分母被修改并重算 CRC，"
                "像素与其余帧和 good_intro.apng 逐字节同源",
        "delay_overrides": changed,
        "headline": head,
    }
    mf_path = samples / "manifest_delay2122.json"
    mf_path.write_text(json.dumps(variant_manifest, ensure_ascii=False, indent=2),
                       encoding="utf-8")

    print(f"[ok] 延时变体样片: {out_path} ({out_path.stat().st_size} 字节)")
    for item in changed:
        o, n = item["old"], item["new"]
        print(f"     - 动画帧 {item['frame_no']}: 延时 {o['delay_num']}/{o['delay_den']}"
              f" -> {n['delay_num']}/{n['delay_den']}（fcTL 序列号 {item['sequence_number']}）")
    print(f"[ok] 对应清单: {mf_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
