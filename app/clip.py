"""选段 APNG 短片导出：校验任务目录里已还原的整幅 PNG，并按原顺序封装成
可独立播放的 APNG（每帧均为整幅 fcTL，故不依赖任何前序帧）。

设计要点
--------
* 只依赖 Python 标准库；PNG 解码逻辑与 :mod:`app.apng` 的还原器共用同一套
  反滤波实现，保证“短片每帧 RGBA == 选帧页已还原画面”。
* 导出前对选段内每一张**已存 PNG** 做四类完整性检查：
  缺失 / 截断（文件不完整、块长越界、缺 IEND、zlib 流不完整）/
  CRC 错误（逐块 CRC32 复核）/ RGBA SHA-256 与 manifest 不符；
  任何一帧失败都抛出 :class:`ClipError`，其中带**原动画帧号**，整段拒发。
* APNG 输出流式写入临时文件：同一时刻内存里只保留一张 2048² RGBA 画布
  （约 16.8 MiB）与少量压缩缓冲，避免 80 帧短片把 RSS 顶过 160 MiB 预算。
* 每帧 fcTL 的 delay_num / delay_den 直接取自上传解析时记录的原始分子分母，
  不做约分、不换算成毫秒，完整保留原 APNG 的延时信息。
"""

from __future__ import annotations

import hashlib
import os
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from .apng import PNG_SIGNATURE, png_chunk

# 选段导出相关错误码（API 与自测按 code 断言）
CLIP_BAD_RANGE = "CLIP_BAD_RANGE"            # 帧号越界或首帧晚于尾帧
CLIP_FRAME_MISSING = "CLIP_FRAME_MISSING"    # 已存 PNG 缺失
CLIP_FRAME_TRUNCATED = "CLIP_FRAME_TRUNCATED"  # PNG 截断 / 结构不完整
CLIP_FRAME_CRC = "CLIP_FRAME_CRC"            # PNG 块 CRC 校验失败
CLIP_FRAME_MISMATCH = "CLIP_FRAME_MISMATCH"  # 还原 RGBA 的 SHA-256 与清单不符
CLIP_BAD_FORMAT = "CLIP_BAD_FORMAT"          # 已存 PNG 画像与清单声明不一致

MAX_PNG_CHUNK = 512 * 1024 * 1024


class ClipError(Exception):
    """选段导出失败；``frame_no`` 为原动画帧号（1 基），范围类错误时为 None。"""

    def __init__(self, code: str, message: str, *,
                 frame_no: int | None = None, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.frame_no = frame_no
        self.detail = detail or {}

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.frame_no is not None:
            d["frame_no"] = self.frame_no
        if self.detail:
            d["detail"] = self.detail
        return d


@dataclass(frozen=True)
class PngImage:
    width: int
    height: int
    rgba: bytes

    @property
    def raw_sha256(self) -> str:
        return hashlib.sha256(self.rgba).hexdigest()


def _read_exact(data: bytes, offset: int, n: int, what: str,
                frame_no: int) -> tuple[bytes, int]:
    if offset + n > len(data):
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 已截断：读取 {what} 需要 {n} 字节，"
            f"但文件在偏移 {offset} 处只剩 {max(0, len(data) - offset)} 字节；"
            "该帧存储不完整，按要求整段拒发，请重新上传源 APNG 后再导出。",
            frame_no=frame_no,
            detail={"offset": offset, "need": n, "file_size": len(data)},
        )
    return data[offset:offset + n], offset + n


def decode_stored_png(path: Path, frame_no: int) -> PngImage:
    """解码任务目录里的一张已存 PNG，严格校验签名/块 CRC/截断/画像。

    任何问题都抛 :class:`ClipError`（带原动画帧号），不向上漏底层异常。
    内存上只保留一份 IDAT 压缩字节与两张画布大小的缓冲（滤波行缓冲 +
    紧凑 RGBA 缓冲），逐行就地反滤波，避免四份 16.8 MiB 缓冲同时存活。
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise ClipError(
            CLIP_FRAME_MISSING,
            f"动画帧 {frame_no} 的已存 PNG 在任务目录中缺失（{path.name}）；"
            "该选段无法保证与选帧页画面一致，整段拒发，请重新上传源 APNG。",
            frame_no=frame_no, detail={"path": path.name},
        )
    except OSError as exc:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 读取失败：{type(exc).__name__}: {exc}；"
            "存储可能已损坏，整段拒发。",
            frame_no=frame_no,
        )

    if len(data) < 8 or data[:8] != PNG_SIGNATURE:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 签名缺失或被截断（文件仅 {len(data)} 字节，"
            "文件头不是标准 PNG 签名 89 50 4E 47 0D 0A 1A 0A）；整段拒发。",
            frame_no=frame_no, detail={"file_size": len(data)},
        )

    offset = 8
    ihdr: tuple[int, int, int, int, int, int, int] | None = None
    idat = bytearray()
    saw_iend = False
    chunk_index = 0

    while offset < len(data):
        chunk_index += 1
        header, offset = _read_exact(data, offset, 8, "块长度/类型头", frame_no)
        length = struct.unpack(">I", header[:4])[0]
        ctype = header[4:8]
        if length > MAX_PNG_CHUNK:
            raise ClipError(
                CLIP_FRAME_TRUNCATED,
                f"动画帧 {frame_no} 的 PNG 第 {chunk_index} 块（{ctype.decode('latin1', 'replace')}）"
                f"声明长度 {length} 超过上限，文件结构已损坏，整段拒发。",
                frame_no=frame_no, detail={"chunk_no": chunk_index, "length": length},
            )
        body, offset = _read_exact(data, offset, length,
                                   f"{ctype.decode('latin1', 'replace')} 块数据", frame_no)
        crc_bytes, offset = _read_exact(data, offset, 4, "块 CRC", frame_no)
        stored_crc = struct.unpack(">I", crc_bytes)[0]
        calc_crc = zlib.crc32(ctype + body) & 0xFFFFFFFF
        if stored_crc != calc_crc:
            raise ClipError(
                CLIP_FRAME_CRC,
                f"动画帧 {frame_no} 的已存 PNG 第 {chunk_index} 块"
                f"（{ctype.decode('latin1', 'replace')}）CRC 校验失败：块内记录 "
                f"CRC=0x{stored_crc:08X}，按实际数据计算 CRC=0x{calc_crc:08X}；"
                "该帧存储数据已损坏，按要求整段拒发，请重新上传源 APNG 后再导出。",
                frame_no=frame_no,
                detail={"chunk_no": chunk_index,
                        "chunk_type": ctype.decode("latin1", "replace"),
                        "stored_crc": f"0x{stored_crc:08X}",
                        "calc_crc": f"0x{calc_crc:08X}"},
            )

        if ctype == b"IHDR":
            if len(body) != 13:
                raise ClipError(
                    CLIP_FRAME_TRUNCATED,
                    f"动画帧 {frame_no} 的 PNG IHDR 数据长度应为 13 字节，实际 {len(body)} 字节；"
                    "文件结构损坏，整段拒发。", frame_no=frame_no,
                )
            ihdr = struct.unpack(">IIBBBBB", body)
        elif ctype == b"IDAT":
            idat.extend(body)
        elif ctype == b"IEND":
            saw_iend = True
            break
        # 其余辅助块（tEXt/gAMA/…）：CRC 已复核，跳过

    if not saw_iend:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 在 IEND 结束块之前中断（文件被截断，"
            "缺少 PNG 结束标记）；整段拒发。",
            frame_no=frame_no,
        )
    if ihdr is None:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 缺少 IHDR 块，文件结构损坏；整段拒发。",
            frame_no=frame_no,
        )

    width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
    if bit_depth != 8 or color_type != 6 or interlace != 0 or compression != 0 or filter_method != 0:
        raise ClipError(
            CLIP_BAD_FORMAT,
            f"动画帧 {frame_no} 的已存 PNG 画像不是非隔行 8 位 RGBA（实际 "
            f"bit_depth={bit_depth}, color_type={color_type}, interlace={interlace}）；"
            "与本服务还原输出格式不一致，整段拒发。",
            frame_no=frame_no,
            detail={"bit_depth": bit_depth, "color_type": color_type,
                    "interlace": interlace},
        )
    if width <= 0 or height <= 0:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的 PNG IHDR 画布尺寸非法：{width}×{height}；整段拒发。",
            frame_no=frame_no,
        )

    if not idat:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 没有任何 IDAT 图像数据块（像素数据缺失）；"
            "整段拒发。", frame_no=frame_no,
        )

    # 流式解压 + 逐行就地反滤波：decompressobj 边吐字节，凑够一行（filter 字节
    # + width*4）就立刻反滤波并搬进紧凑 RGBA 缓冲；内存里只有“待成行的尾部 +
    # 上一已还原行 + 完整 RGBA 画布”，不保存整幅解压结果，峰值约两张画布。
    expected_total = height * (width * 4 + 1)
    row_len = width * 4
    stride_src = row_len + 1
    rgba = bytearray(width * height * 4)
    pending = bytearray()
    prev_row = bytearray(row_len)  # 上一“已还原”行（首行 Up 预测按 0）
    rows_done = 0
    total_seen = 0
    decomp = zlib.decompressobj()

    def handle_row(row: bytes, row_index: int) -> None:
        """对一行（含首字节 filter 标记）就地反滤波，并写入 rgba 画布缓冲。"""
        nonlocal prev_row
        filter_type = row[0]
        cur = bytearray(row[1:])
        if filter_type == 0:  # None
            pass
        elif filter_type == 1:  # Sub
            for i in range(row_len):
                if i >= 4:
                    cur[i] = (cur[i] + cur[i - 4]) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(row_len):
                cur[i] = (cur[i] + prev_row[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(row_len):
                left = cur[i - 4] if i >= 4 else 0
                cur[i] = (cur[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(row_len):
                left = cur[i - 4] if i >= 4 else 0
                up = prev_row[i]
                up_left = prev_row[i - 4] if i >= 4 else 0
                p = left + up - up_left
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
                predictor = left if (pa <= pb and pa <= pc) else (
                    up if pb <= pc else up_left)
                cur[i] = (cur[i] + predictor) & 0xFF
        else:
            raise ClipError(
                CLIP_FRAME_TRUNCATED,
                f"动画帧 {frame_no} 的已存 PNG 第 {row_index + 1} 行滤波器类型非法："
                f"filter={filter_type}（只支持 0–4）；整段拒发。",
                frame_no=frame_no,
            )
        dst = row_index * row_len
        rgba[dst:dst + row_len] = cur
        prev_row = cur

    try:
        idat_view = bytes(idat)
        for chunk_start in range(0, len(idat_view), 1 << 20):
            pending.extend(decomp.decompress(idat_view[chunk_start:chunk_start + (1 << 20)]))
            while len(pending) >= stride_src and rows_done < height:
                handle_row(bytes(pending[:stride_src]), rows_done)
                del pending[:stride_src]
                rows_done += 1
            total_seen = rows_done * stride_src + len(pending)
            if total_seen > expected_total:
                raise ClipError(
                    CLIP_FRAME_TRUNCATED,
                    f"动画帧 {frame_no} 的已存 PNG 解压数据超过预期 {expected_total} 字节；"
                    "像素数据损坏，整段拒发。", frame_no=frame_no,
                )
        pending.extend(decomp.flush())
        while len(pending) >= stride_src and rows_done < height:
            handle_row(bytes(pending[:stride_src]), rows_done)
            del pending[:stride_src]
            rows_done += 1
    except ClipError:
        raise
    except zlib.error as exc:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 像素 zlib 流损坏或不完整（{exc}）；"
            "文件在像素数据处截断，整段拒发。",
            frame_no=frame_no,
        )
    except Exception as exc:  # 其它索引/结构异常一律归为存储损坏
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 解码失败：{type(exc).__name__}: {exc}；整段拒发。",
            frame_no=frame_no,
        )
    # idat 压缩字节与解压器不再需要，尽早释放（pending 仅保留行级尾部）
    del idat, idat_view, decomp

    if rows_done != height:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 像素行数不符：解码出 {rows_done} 行，"
            f"按 IHDR 应有 {height} 行；像素数据被截断，整段拒发。",
            frame_no=frame_no,
            detail={"rows_decoded": rows_done, "rows_expected": height},
        )
    if pending:
        raise ClipError(
            CLIP_FRAME_TRUNCATED,
            f"动画帧 {frame_no} 的已存 PNG 在最后一行后仍有 {len(pending)} 个多余字节；"
            "像素数据长度与 IHDR 不符，整段拒发。", frame_no=frame_no,
            detail={"trailing_bytes": len(pending)},
        )
    del pending

    return PngImage(width=width, height=height, rgba=bytes(rgba))


# ---------------------------------------------------------------------------
# APNG 短片封装
# ---------------------------------------------------------------------------

def _apng_fctl(seq: int, width: int, height: int,
               delay_num: int, delay_den: int) -> bytes:
    # 整幅帧：x_offset=y_offset=0；dispose=NONE(0)、blend=SOURCE(0)
    return png_chunk(
        b"fcTL",
        struct.pack(">IIIIIHHBB", seq, width, height, 0, 0,
                    delay_num, delay_den, 0, 0),
    )


def build_clip_apng(manifest: dict, job_dir: Path, first_no: int,
                    last_no: int, out_path: Path) -> dict:
    """把选帧页动画帧 ``first_no..last_no``（含两端，1 基原动画帧号）封装为
    可独立播放的 APNG，流式写入 ``out_path``。

    成功返回统计信息 dict；任一已存 PNG 未通过完整性/哈希校验时抛
    :class:`ClipError`，且不会留下半成品输出文件。
    """
    picker = manifest.get("picker_frames", [])
    total = len(picker)
    if not isinstance(first_no, int) or not isinstance(last_no, int) \
            or first_no < 1 or last_no < 1 or first_no > total or last_no > total \
            or first_no > last_no:
        raise ClipError(
            CLIP_BAD_RANGE,
            f"选帧范围非法：首帧 {first_no}、尾帧 {last_no}，"
            f"有效动画帧号为 1..{total}，且首帧不得晚于尾帧；请重新选择。",
            detail={"first": first_no, "last": last_no, "total_frames": total},
        )

    canvas = manifest.get("canvas", {})
    cw, ch = canvas.get("width"), canvas.get("height")
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    frame_count = last_no - first_no + 1
    verified: list[dict] = []
    bytes_written = 0

    try:
        with tmp_path.open("wb") as out:
            def write(chunk: bytes) -> None:
                nonlocal bytes_written
                out.write(chunk)
                bytes_written += len(chunk)

            write(PNG_SIGNATURE)
            write(png_chunk(b"IHDR", struct.pack(
                ">IIBBBBB", cw, ch, 8, 6, 0, 0, 0)))
            # num_plays=0：无限循环，片头待机短片可循环播放
            write(png_chunk(b"acTL", struct.pack(">II", frame_count, 0)))

            seq = 0
            stride = cw * 4
            for pos, frame_no in enumerate(range(first_no, last_no + 1)):
                entry = picker[frame_no - 1]
                png_rel = entry.get("png", "")
                png_path = job_dir / png_rel

                img = decode_stored_png(png_path, frame_no)
                if (img.width, img.height) != (cw, ch):
                    raise ClipError(
                        CLIP_FRAME_MISMATCH,
                        f"动画帧 {frame_no} 的已存 PNG 画布为 {img.width}×{img.height}，"
                        f"与任务画布 {cw}×{ch} 不一致；整段拒发。",
                        frame_no=frame_no,
                        detail={"stored_canvas": [img.width, img.height],
                                "job_canvas": [cw, ch]},
                    )
                actual_sha = img.raw_sha256
                expect_sha = entry.get("raw_sha256")
                if expect_sha and actual_sha != expect_sha:
                    raise ClipError(
                        CLIP_FRAME_MISMATCH,
                        f"动画帧 {frame_no} 还原 RGBA 的 SHA-256 与清单记录不符："
                        f"实算 {actual_sha}，清单 {expect_sha}；该帧像素与选帧页"
                        "已还原画面无法保证一致，按要求整段拒发，请重新上传源 APNG。",
                        frame_no=frame_no,
                        detail={"actual_sha256": actual_sha,
                                "expected_sha256": expect_sha},
                    )

                delay_num = int(entry.get("delay_num", 0))
                delay_den = int(entry.get("delay_den", 0))
                write(_apng_fctl(seq, cw, ch, delay_num, delay_den))
                seq += 1

                # 整幅 RGBA 流式压缩。APNG 规范要求首帧图像数据走**唯一一个
                # IDAT**（后续帧才可用多个 fdAT），因此首帧把压缩数据攒在内存
                # （压缩后约数十~数百 KiB，远小于一张 16.8 MiB 画布）后一次写出；
                # 后续帧每攒够 1 MiB 即写一个带序列号的 fdAT，缓冲不落整份。
                comp_obj = zlib.compressobj(6)
                row_prefix = b"\x00"
                is_first = pos == 0

                if is_first:
                    # APNG 首帧图像数据必须是唯一一个 IDAT：压缩数据在内存攒好，
                    # 再一次性写完整 IDAT 块（含长度与 CRC）。
                    comp_parts: list[bytes] = []
                    for y in range(ch):
                        start = y * stride
                        comp_parts.append(comp_obj.compress(
                            row_prefix + img.rgba[start:start + stride]))
                    comp_parts.append(comp_obj.flush())
                    comp_data = b"".join(comp_parts)
                    del comp_parts
                    write(png_chunk(b"IDAT", comp_data))
                    del comp_data
                else:
                    buf = bytearray()

                    def emit_fdAT(compressed: bytes) -> None:
                        nonlocal seq
                        if not compressed:
                            return
                        write(png_chunk(b"fdAT", struct.pack(">I", seq) + compressed))
                        seq += 1

                    for y in range(ch):
                        start = y * stride
                        buf.extend(comp_obj.compress(
                            row_prefix + img.rgba[start:start + stride]))
                        if len(buf) >= (1 << 20):
                            emit_fdAT(bytes(buf))
                            buf.clear()
                    buf.extend(comp_obj.flush())
                    emit_fdAT(bytes(buf))
                    del buf
                del comp_obj

                verified.append({
                    "frame_no": frame_no,
                    "apng_index": entry.get("index"),
                    "delay_num": delay_num,
                    "delay_den": delay_den,
                    "raw_sha256": actual_sha,
                })

            write(png_chunk(b"IEND", b""))
        os.replace(tmp_path, out_path)
    except BaseException:
        # 任何失败（含校验拒发）都清掉半成品，绝不留下看似可用的坏短片
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "frames": frame_count,
        "first_frame_no": first_no,
        "last_frame_no": last_no,
        "canvas": {"width": cw, "height": ch},
        "bytes": out_path.stat().st_size,
        "frame_checks": verified,
    }
