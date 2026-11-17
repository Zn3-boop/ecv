from __future__ import annotations

import os
import tempfile
import uuid

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.services.yolo.service import get_yolo_detector

router = APIRouter(prefix="/yolo", tags=["yolo"])


class YOLOStatusResponse(BaseModel):
    success: bool = True
    enabled: bool = False
    engine: str = ""
    model: str = ""
    device: str = ""
    conf: float = 0.25
    iou: float = 0.45
    loaded: bool = False
    ultralytics_available: bool = False
    onnxruntime_available: bool = False
    error: str = ""


class YOLODetectRequest(BaseModel):
    image_path: str | None = Field(default=None, description="图片文件路径")
    image_base64: str | None = Field(
        default=None,
        description="图片 base64（可带 data:image 前缀）或 http(s) 图片 URL",
    )
    conf: float | None = Field(default=None, description="置信度阈值，覆盖服务端默认值")
    iou: float | None = Field(default=None, description="NMS IoU 阈值，覆盖服务端默认值")
    classes: list[int | str] | None = Field(
        default=None, description="只保留指定类别（类别 id 或类别名称）"
    )

    def resolve_image(self) -> str:
        if self.image_path:
            return self.image_path
        if self.image_base64:
            return self.image_base64
        raise HTTPException(status_code=400, detail="必须提供 image_path 或 image_base64")


class YOLODetectResponse(BaseModel):
    success: bool = False
    detections: list[dict] = []
    count: int = 0
    latency_ms: float = 0.0
    engine: str = ""
    model: str = ""
    image_size: list[int] = []
    error: str = ""


@router.get("/status", response_model=YOLOStatusResponse)
async def yolo_status():
    """
    YOLO 检测引擎状态（不触发模型加载/下载）

    示例: GET /yolo/status
    """
    info = get_yolo_detector().info()
    return YOLOStatusResponse(**info)


@router.post("/detect", response_model=YOLODetectResponse)
async def detect_objects(request: YOLODetectRequest):
    """
    对图片执行 YOLO 目标检测

    示例: POST /yolo/detect
    {"image_path": "C:/Users/user/Pictures/screenshot.png"}

    或 base64:
    {"image_base64": "data:image/png;base64,iVBORw0KGgo..."}
    """
    result = await get_yolo_detector().detect(
        request.resolve_image(),
        conf=request.conf,
        iou=request.iou,
        classes=request.classes,
    )
    return YOLODetectResponse(
        success=result.success,
        detections=result.detections,
        count=len(result.detections),
        latency_ms=round(result.latency_ms, 2),
        engine=result.engine,
        model=result.model,
        image_size=result.image_size,
        error=result.error,
    )


class YOLODetectVideoResponse(BaseModel):
    success: bool = False
    video_size: list[int] = []
    total_frames: int = 0
    fps: float = 0.0
    duration_sec: float = 0.0
    frames_analyzed: int = 0
    object_summary: dict[str, int] = {}
    detections: list[dict] = []
    latency_ms: float = 0.0
    engine: str = ""
    model: str = ""
    error: str = ""


# 视频上传大小上限：200MB
_MAX_VIDEO_UPLOAD_BYTES = 200 * 1024 * 1024
# 默认最多分析帧数（防止超长视频拖垮 CPU 推理）
_DEFAULT_MAX_FRAMES = 300
# 允许的视频扩展名
_VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".wmv", ".m4v", ".mpeg", ".mpg"}


def _parse_classes_arg(raw: str | None) -> list[int | str] | None:
    """把 'person,car,0,3' 逗号分隔字符串解析为 类别ID/名称 列表。"""
    if not raw or not raw.strip():
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return None
    result: list[int | str] = []
    for p in parts:
        try:
            result.append(int(p))
        except ValueError:
            result.append(p)
    return result


@router.post("/detect-video", response_model=YOLODetectVideoResponse)
async def detect_video(
    file: UploadFile = File(..., description="视频文件（mp4/mov/avi/mkv/webm 等）"),
    conf: float | None = Form(default=None, description="置信度阈值"),
    iou: float | None = Form(default=None, description="NMS IoU 阈值"),
    classes: str | None = Form(default=None, description="类别过滤，逗号分隔（如 person,car 或 0,2）"),
    max_frames: int = Form(default=_DEFAULT_MAX_FRAMES, description="最多分析帧数，0 表示不限制"),
    sample_step: int = Form(default=1, description="抽帧步长（每隔 N 帧检测一帧）"),
):
    """
    对上传的视频执行 YOLO 逐帧目标检测并返回汇总统计
    （每类累计出现次数 + 每类最高置信度代表框）。

    示例: POST /yolo/detect-video (multipart/form-data)
      file=xxx.mp4  conf=0.25  classes=person,car  max_frames=300
    """
    detector = get_yolo_detector()
    if not detector.enabled:
        return YOLODetectVideoResponse(success=False, error="YOLO is disabled. Set YOLO_ENABLED=true.")

    filename = file.filename or "upload"
    ext = os.path.splitext(filename)[1].lower()
    if ext not in _VIDEO_EXTENSIONS:
        return YOLODetectVideoResponse(
            success=False,
            error=f"不支持的视频格式 {ext or '(无扩展名)'}，支持: {', '.join(sorted(_VIDEO_EXTENSIONS))}",
        )

    # 校验大小 + 落盘（限制内存占用）
    tmp_dir = tempfile.gettempdir()
    tmp_path = os.path.join(tmp_dir, f"yolo_video_{uuid.uuid4().hex}{ext or '.mp4'}")
    try:
        size = 0
        with open(tmp_path, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)  # 1MB 分块
                if not chunk:
                    break
                size += len(chunk)
                if size > _MAX_VIDEO_UPLOAD_BYTES:
                    return YOLODetectVideoResponse(
                        success=False,
                        error=f"视频超过大小上限 {_MAX_VIDEO_UPLOAD_BYTES // (1024 * 1024)}MB",
                    )
                f.write(chunk)

        result = await detector.detect_video(
            tmp_path,
            conf=conf,
            iou=iou,
            classes=_parse_classes_arg(classes),
            max_frames=max_frames,
            sample_step=sample_step,
        )
        return YOLODetectVideoResponse(
            success=result.success,
            video_size=result.video_size,
            total_frames=result.total_frames,
            fps=result.fps,
            duration_sec=result.duration_sec,
            frames_analyzed=result.frames_analyzed,
            object_summary=result.object_summary,
            detections=result.detections,
            latency_ms=round(result.latency_ms, 2),
            engine=result.engine,
            model=result.model,
            error=result.error,
        )
    finally:
        try:
            file.file.close()
        except Exception:
            pass
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass