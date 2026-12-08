"""Flask 选帧服务：上传 APNG → 服务端按 APNG 规则还原每帧 → 网页来回选帧 → 下载整幅 RGBA PNG。

运行（本地自测与 Docker 内一致）：
    gunicorn -k gthread -w 1 --threads 4 -b 0.0.0.0:8000 --timeout 600 app.server:app
或直接：
    python -m app.server
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import uuid
from pathlib import Path

from flask import (
    Flask, jsonify, request, send_from_directory, abort,
    send_file, g,
)

from .apng import APNGError, process_apng, load_manifest
from .clip import ClipError, build_clip_apng

LOG = logging.getLogger("apng-picker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
JID_RE = re.compile(r"^[0-9a-f]{12}$")
MAX_UPLOAD_BYTES = 300 * 1024 * 1024  # 300 MiB，远大于 2048²/120 帧样片


def create_app(data_dir: str | os.PathLike | None = None) -> Flask:
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    app.json.ensure_ascii = False  # 错误原因等 JSON 直接输出中文，便于 curl/评测阅读

    data_dir = Path(data_dir or os.environ.get("APNG_DATA_DIR") or DEFAULT_DATA_DIR)
    jobs_dir = data_dir / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    app.config["DATA_DIR"] = data_dir
    app.config["JOBS_DIR"] = jobs_dir

    # ------------------------------------------------------------------ 页面
    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True, service="apng-frame-picker",
                       data_dir=str(data_dir))

    @app.get("/api/runtime")
    def runtime():
        """返回当前服务进程（gunicorn worker / Flask 进程）的 RSS，供内存预算核对。"""
        info = {"rss_current_mib": None, "rss_peak_mib": None, "budget_mib": 160}
        try:
            import resource
            info["rss_peak_mib"] = round(
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
        except Exception:
            pass
        try:
            for line in Path("/proc/self/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    info["rss_current_mib"] = round(int(line.split()[1]) / 1024, 1)
                    break
        except OSError:
            pass
        return jsonify(ok=True, runtime=info)

    # ------------------------------------------------------------- 上传/解析
    @app.post("/api/upload")
    @app.post("/upload")  # 兼容更短的上传路径
    def upload():
        up = request.files.get("file") or request.files.get("apng")
        if up is None or not up.filename:
            return jsonify(ok=False, error={
                "code": "NO_FILE",
                "message": "未收到上传文件：请用 multipart 表单字段 file 上传 .apng/.png。",
            }), 400

        filename = Path(up.filename).name  # 去掉任何路径成分
        lower = filename.lower()
        ext = ".apng" if lower.endswith(".apng") else (".png" if lower.endswith(".png") else ".bin")

        jid = uuid.uuid4().hex[:12]
        job_dir = app.config["JOBS_DIR"] / jid
        job_dir.mkdir(parents=True, exist_ok=True)
        src = job_dir / f"upload{ext}"

        try:
            # FileStorage.save 分块拷贝到磁盘，避免整文件读进内存
            up.save(src)
        except Exception as exc:  # 磁盘/IO 问题
            shutil.rmtree(job_dir, ignore_errors=True)
            LOG.exception("保存上传文件失败")
            return jsonify(ok=False, error={
                "code": "UPLOAD_IO_ERROR",
                "message": f"上传文件保存失败：{exc}",
            }), 500

        size = src.stat().st_size
        if size == 0:
            shutil.rmtree(job_dir, ignore_errors=True)
            return jsonify(ok=False, error={
                "code": "EMPTY_FILE",
                "message": "上传文件大小为 0 字节，不是有效的 APNG/PNG，整片拒收。",
            }), 422

        LOG.info("job=%s 收到上传 %s（%d 字节），开始解析", jid, filename, size)
        try:
            manifest = process_apng(src, job_dir, original_filename=filename)
        except APNGError as exc:
            shutil.rmtree(job_dir, ignore_errors=True)
            LOG.warning("job=%s 拒收 %s：[%s] %s", jid, filename, exc.code, exc.message)
            return jsonify(ok=False, error=exc.to_dict()), 422
        except Exception as exc:  # 兜底：绝不让单个坏文件拖垮服务
            shutil.rmtree(job_dir, ignore_errors=True)
            LOG.exception("job=%s 处理时发生未预期错误", jid)
            return jsonify(ok=False, error={
                "code": "INTERNAL",
                "message": f"服务器在还原该文件时出错：{type(exc).__name__}: {exc}。"
                           "请更换样片；服务仍可继续处理下一份上传。",
            }), 500
        finally:
            # 原始上传已完成解析，删除以节省磁盘（帧 PNG 已落盘）
            try:
                src.unlink(missing_ok=True)
            except OSError:
                pass

        LOG.info("job=%s 解析完成：%d 个 APNG 帧，选帧列表 %d 帧（封面不计入=%s）",
                 jid, len(manifest["all_frames"]),
                 manifest["animation_frame_count"],
                 manifest["cover_excluded_from_numbering"])
        return jsonify(ok=True, job=_public_manifest(manifest)), 200

    # ------------------------------------------------------------------ 任务
    @app.get("/api/jobs")
    def list_jobs():
        jobs = []
        for d in sorted(app.config["JOBS_DIR"].iterdir(), reverse=True):
            mf = d / "manifest.json"
            if d.is_dir() and mf.is_file():
                try:
                    m = json.loads(mf.read_text(encoding="utf-8"))
                    jobs.append({
                        "job_id": m["job_id"],
                        "filename": m.get("filename"),
                        "canvas": m.get("canvas"),
                        "all_frame_count": len(m.get("all_frames", [])),
                        "animation_frame_count": m.get("animation_frame_count"),
                        "cover_excluded": m.get("cover_excluded_from_numbering"),
                        "processed_at": m.get("processed_at") if "processed_at" in m else None,
                    })
                except Exception:
                    continue
        return jsonify(ok=True, jobs=jobs)

    @app.get("/api/jobs/<jid>/manifest")
    def get_manifest(jid: str):
        job_dir = _job_dir_or_404(jid)
        try:
            manifest = load_manifest(job_dir)
        except FileNotFoundError:
            abort(404, description="任务清单不存在")
        return jsonify(ok=True, job=_public_manifest(manifest))

    @app.delete("/api/jobs/<jid>")
    def delete_job(jid: str):
        job_dir = _job_dir_or_404(jid)
        shutil.rmtree(job_dir, ignore_errors=True)
        return jsonify(ok=True, deleted=jid)

    # ------------------------------------------------------------ 帧图像资源
    @app.get("/api/jobs/<jid>/frame/<int:index>.png")
    def frame_png(jid: str, index: int):
        manifest, entry = _find_entry(jid, index=index)
        return _send_entry_png(manifest, entry, mode="index")

    @app.get("/api/jobs/<jid>/thumb/<int:index>.png")
    def thumb_png(jid: str, index: int):
        manifest, entry = _find_entry(jid, index=index)
        job_dir = _job_dir(jid)
        return send_from_directory(
            job_dir, entry["thumb"], mimetype="image/png",
            max_age=3600,
        )

    @app.get("/api/jobs/<jid>/picker/<int:frame_no>.png")
    def picker_png(jid: str, frame_no: int):
        manifest = load_manifest(_job_dir_or_404(jid))
        picker = manifest.get("picker_frames", [])
        if frame_no < 1 or frame_no > len(picker):
            abort(404, description=f"动画帧号 {frame_no} 超出 1..{len(picker)}")
        entry = picker[frame_no - 1]
        return _send_entry_png(manifest, entry, mode="picker", frame_no=frame_no)

    @app.get("/api/jobs/<jid>/cover.png")
    def cover_png(jid: str):
        manifest = load_manifest(_job_dir_or_404(jid))
        entry = manifest.get("cover")
        if not entry:
            abort(404, description="该任务没有封面")
        return _send_entry_png(manifest, entry, mode="cover")

    # -------------------------------------------------------- 选段 APNG 短片
    @app.get("/api/jobs/<jid>/clip.apng")
    @app.post("/api/jobs/<jid>/clip.apng")
    def clip_apng(jid: str):
        """导播填首尾动画帧号，下载可独立播放的 APNG 短片。

        范围非法（越界/首帧晚于尾帧）→ 400 提示重选；
        选段内已存 PNG 缺失/截断/CRC/SHA-256 不符 → 422，带原动画帧号，整段拒发；
        同一任务的完好选段不受影响，仍可下载。
        """
        job_dir = _job_dir_or_404(jid)
        manifest = load_manifest(job_dir)
        total = manifest.get("animation_frame_count", 0)

        args = request.args if request.method == "GET" else (
            request.form if request.form else request.args)

        def parse_no(name: str):
            raw = args.get(name)
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None

        first_no, last_no = parse_no("first"), parse_no("last")
        if first_no is None or last_no is None:
            return jsonify(ok=False, error={
                "code": "CLIP_BAD_RANGE",
                "message": "缺少首帧/尾帧参数：请用整数动画帧号 first、last 提交"
                           f"（有效范围 1..{total}）。",
                "detail": {"first": args.get("first"), "last": args.get("last"),
                           "total_frames": total},
            }), 400

        if first_no < 1 or last_no < 1 or first_no > total or last_no > total \
                or first_no > last_no:
            return jsonify(ok=False, error={
                "code": "CLIP_BAD_RANGE",
                "message": f"选帧范围非法：首帧 {first_no}、尾帧 {last_no}，"
                           f"有效动画帧号为 1..{total}，且首帧不得晚于尾帧；请重新选择。",
                "detail": {"first": first_no, "last": last_no,
                           "total_frames": total},
            }), 400

        clips_dir = job_dir / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        out_path = clips_dir / f"clip-{first_no:04d}-{last_no:04d}.apng"
        try:
            info = build_clip_apng(manifest, job_dir, first_no, last_no, out_path)
        except ClipError as exc:
            # 整段拒发：返回原动画帧号；同一任务其它完好选段仍可正常导出
            status = 400 if exc.code == "CLIP_BAD_RANGE" else 422
            LOG.warning("job=%s 选段 %d..%d 拒发：[%s] frame_no=%s %s",
                        jid, first_no, last_no, exc.code, exc.frame_no, exc.message)
            return jsonify(ok=False, error=exc.to_dict()), status

        LOG.info("job=%s 导出 APNG 短片 帧 %d..%d（%d 帧，%d 字节）",
                 jid, first_no, last_no, info["frames"], info["bytes"])
        download_name = f"apng-clip-{jid}-anim-{first_no:03d}-{last_no:03d}.apng"
        response = send_file(
            out_path, mimetype="image/apng", as_attachment=True,
            download_name=download_name, max_age=0, conditional=True,
        )

        # 响应发送完成（含客户端中断）后删除临时短片；任务目录只长期保留逐帧
        # PNG 与 manifest，短片每次按需重新封装，避免磁盘堆积。
        def _cleanup():
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass

        g.setdefault("_cleanups", []).append(_cleanup)
        return response

    # ------------------------------------------------------------ 错误处理
    @app.after_request
    def _run_request_cleanups(response):
        """执行视图函数挂在 ``g._cleanups`` 上的一次性清理（如删除临时短片）。"""
        cleanups = getattr(g, "_cleanups", None)
        if cleanups:
            for fn in cleanups:
                try:
                    fn()
                except Exception:  # 清理失败不影响已生成的响应
                    LOG.exception("请求结束清理失败")
            g._cleanups = []
        return response

    @app.errorhandler(413)
    def too_large(_exc):
        return jsonify(ok=False, error={
            "code": "FILE_TOO_LARGE",
            "message": f"上传文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB 上限，"
                       "请压缩或拆分后再上传。",
        }), 413

    @app.errorhandler(404)
    def not_found(exc):
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error={
                "code": "NOT_FOUND",
                "message": getattr(exc, "description", "资源不存在（任务可能已被删除）。"),
            }), 404
        return exc.get_response()  # 静态资源/页面走 Flask 默认 404 响应

    @app.errorhandler(405)
    def method_not_allowed(_exc):
        return jsonify(ok=False, error={"code": "METHOD_NOT_ALLOWED",
                                        "message": "请求方法不被允许。"}), 405

    return app


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _job_dir(jid: str) -> Path:
    if not JID_RE.match(jid or ""):
        abort(404, description="非法的任务 ID")
    return Path(flask_current_jobs_dir()) / jid


def flask_current_jobs_dir() -> Path:
    from flask import current_app
    return Path(current_app.config["JOBS_DIR"])


def _job_dir_or_404(jid: str) -> Path:
    job_dir = _job_dir(jid)
    if not job_dir.is_dir() or not (job_dir / "manifest.json").is_file():
        abort(404, description=f"任务 {jid} 不存在或已被清理，请重新上传 APNG。")
    return job_dir


def _find_entry(jid: str, *, index: int):
    manifest = load_manifest(_job_dir_or_404(jid))
    for entry in manifest.get("all_frames", []):
        if entry["index"] == index:
            return manifest, entry
    abort(404, description=f"帧索引 {index} 超出 0..{len(manifest.get('all_frames', [])) - 1}")


def _safe_download_name(manifest: dict, entry: dict, mode: str,
                        frame_no: int | None = None) -> str:
    jid = manifest["job_id"]
    if mode == "cover":
        return f"apng-cover-{jid}.png"
    if mode == "picker" and frame_no is not None:
        return f"apng-frame-{jid}-anim-{frame_no:03d}.png"
    return f"apng-frame-{jid}-idx-{entry['index']:04d}.png"


def _send_entry_png(manifest: dict, entry: dict, *, mode: str,
                    frame_no: int | None = None):
    job_dir = _job_dir_or_404(manifest["job_id"])
    download = request.args.get("dl") in ("1", "true", "yes")
    download_name = _safe_download_name(manifest, entry, mode, frame_no) if download else None
    return send_from_directory(
        job_dir, entry["png"], mimetype="image/png",
        as_attachment=download, download_name=download_name,
        max_age=3600,
    )


def _public_manifest(manifest: dict) -> dict:
    """给清单条目补上相对 URL（页面与 API 直接使用）。"""
    jid = manifest["job_id"]

    def decorate(entry: dict) -> dict:
        idx = entry["index"]
        entry["urls"] = {
            "full": f"/api/jobs/{jid}/frame/{idx}.png",
            "thumb": f"/api/jobs/{jid}/thumb/{idx}.png",
            "download": f"/api/jobs/{jid}/frame/{idx}.png?dl=1",
        }
        if "frame_no" in entry:
            no = entry["frame_no"]
            if no > 0:
                entry["urls"]["picker"] = f"/api/jobs/{jid}/picker/{no}.png"
                entry["urls"]["picker_download"] = (
                    f"/api/jobs/{jid}/picker/{no}.png?dl=1"
                )
        return entry

    manifest["cover"] = decorate(manifest["cover"])
    for entry in manifest["all_frames"]:
        decorate(entry)
    return manifest


# gunicorn 入口：app.server:app
app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
