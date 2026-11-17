from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 标准 COCO 80 类名称（onnx 引擎推理结果不含类别名表，用此兜底；
# ultralytics 引擎会从模型权重中读取真实 names）
_COCO_NAMES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup",
    "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier",
    "toothbrush",
)

_yolo_instance: YOLODetector | None = None


@dataclass
class YOLODetection:
    """单条目标检测结果。bbox 为 [x1, y1, x2, y2] 像素坐标（xyxy）。"""

    class_id: int
    class_name: str
    confidence: float
    bbox: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "class_id": self.class_id,
            "class_name": self.class_name,
            "confidence": round(float(self.confidence), 4),
            "bbox": [round(float(v), 2) for v in self.bbox],
        }


@dataclass
class YOLOResult:
    success: bool
    detections: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: float = 0.0
    engine: str = ""
    model: str = ""
    image_size: list[int] = field(default_factory=list)  # [w, h]
    error: str = ""


class YOLODetector:
    """
    YOLO 目标检测服务：图片 → 目标检测 → 类别 + 边界框 + 置信度。

    引擎（YOLO_ENGINE，默认 auto）：
        auto         优先 ultralytics（YOLOv8/v11），不可用时回退 onnxruntime；
                     两者都不可用时 engine 置为 "none"，请求返回明确错误
        ultralytics  需要 pip install ultralytics（首次运行自动下载权重）
        onnx         加载本地 .onnx 模型（依赖 onnxruntime，无需额外 pip 安装）

    环境变量：
        YOLO_ENABLED       是否启用，默认 "true"
        YOLO_ENGINE        "auto" / "ultralytics" / "onnx"，默认 "auto"
        YOLO_MODEL         ultralytics 模型名/路径（默认 "yolov8n.pt"，自动下载）；
                           onnx 引擎时为本地 .onnx 文件路径
        YOLO_DEVICE        ultralytics 设备：cpu / cuda / auto，默认 "cpu"
        YOLO_CONF          置信度阈值，默认 0.25
        YOLO_IOU           NMS IoU 阈值，默认 0.45
        YOLO_IMAGE_SIDE    输入图片最长边压缩（CPU 提速），默认 1280，0 关闭
        YOLO_INPUT_SIZE    onnx 引擎 letterbox 尺寸，默认 640
    """

    def __init__(self) -> None:
        engine = os.getenv("YOLO_ENGINE", "auto").strip().lower()
        if engine not in ("auto", "ultralytics", "onnx"):
            logger.warning(f"YOLO_ENGINE={engine} invalid, fallback to auto")
            engine = "auto"
        self._engine = engine
        self._model = os.getenv("YOLO_MODEL", "yolov8n.pt").strip()
        self._device = os.getenv("YOLO_DEVICE", "cpu").strip()
        self._conf = float(os.getenv("YOLO_CONF", "0.25"))
        self._iou = float(os.getenv("YOLO_IOU", "0.45"))
        self._image_side = int(os.getenv("YOLO_IMAGE_SIDE", "1280"))
        self._input_size = int(os.getenv("YOLO_INPUT_SIZE", "640"))
        self._model_obj: Any = None
        self._names: dict[int, str] | tuple[str, ...] = _COCO_NAMES
        self._load_lock = asyncio.Lock()
        self._load_error = ""

    # ---------- 状态 ----------

    @property
    def enabled(self) -> bool:
        return os.getenv("YOLO_ENABLED", "true").strip().lower() == "true"

    @property
    def loaded(self) -> bool:
        return self._model_obj is not None

    def info(self) -> dict[str, Any]:
        """返回检测器状态（不触发模型加载）。"""
        return {
            "enabled": self.enabled,
            "engine": self._engine,
            "model": self._model,
            "device": self._device,
            "conf": float(os.getenv("YOLO_CONF", "0.25")),
            "iou": float(os.getenv("YOLO_IOU", "0.45")),
            "loaded": self.loaded,
            "ultralytics_available": self._ultralytics_available(),
            "onnxruntime_available": self._onnxruntime_available(),
            "error": self._load_error,
        }

    @staticmethod
    def _ultralytics_available() -> bool:
        import importlib.util

        return importlib.util.find_spec("ultralytics") is not None

    @staticmethod
    def _onnxruntime_available() -> bool:
        import importlib.util

        return importlib.util.find_spec("onnxruntime") is not None

    def _onnx_model_exists(self) -> bool:
        if not self._model.lower().endswith(".onnx"):
            return False
        return self._resolve_model_path(self._model) is not None

    def _resolve_model_path(self, model: str) -> str | None:
        """
        解析模型文件路径：
            1. 绝对路径且存在 → 直接使用
            2. 相对路径且 cwd 下存在 → 使用
            3. 否则到 <server_root>/models/ 目录查找同名权重（默认权重目录）
        返回 None 表示本地不存在（ultralytics 将尝试联网下载）。
        """
        if os.path.isabs(model) and os.path.exists(model):
            return model
        if os.path.exists(model):
            return model
        candidate = Path(__file__).resolve().parents[3] / "models" / os.path.basename(model)
        if candidate.exists():
            return str(candidate)
        return None

    # ---------- 对外入口 ----------

    async def warmup(self) -> None:
        """预加载模型（服务启动时后台调用）。"""
        await self._ensure_loaded()

    async def detect(
        self,
        image: Any,
        *,
        conf: float | None = None,
        iou: float | None = None,
        classes: list[int | str] | None = None,
    ) -> YOLOResult:
        """
        对单张图片执行目标检测。

        image 支持：
            - 本地文件路径 (str / Path)
            - http(s) URL
            - base64 字符串（可带 data:image 前缀）
            - bytes / bytearray
            - PIL.Image 对象
        """
        if not self.enabled:
            return YOLOResult(
                success=False,
                error="YOLO is disabled. Set YOLO_ENABLED=true.",
                engine="none",
            )

        conf = self._conf if conf is None else float(conf)
        iou = self._iou if iou is None else float(iou)
        start = time.monotonic()

        try:
            await self._ensure_loaded()
        except Exception as e:
            logger.exception("[YOLO] model load failed")
            return YOLOResult(
                success=False,
                error=f"YOLO model load failed: {e}",
                engine=self._engine,
                latency_ms=(time.monotonic() - start) * 1000,
            )

        if self._engine == "none":
            return YOLOResult(
                success=False,
                error=self._load_error or "No YOLO engine available "
                "(install ultralytics or provide an .onnx model)",
                engine="none",
                latency_ms=(time.monotonic() - start) * 1000,
            )

        try:
            pil = await asyncio.to_thread(self._to_pil, image)
        except Exception as e:
            return YOLOResult(
                success=False,
                error=f"Invalid image: {e}",
                engine=self._engine,
                latency_ms=(time.monotonic() - start) * 1000,
            )

        return await asyncio.to_thread(self._run_sync, pil, conf, iou, classes, start)

    async def detect_video(
        self,
        video_path: str,
        *,
        conf: float | None = None,
        iou: float | None = None,
        classes: list[int | str] | None = None,
        max_frames: int = 0,
        sample_step: int = 1,
    ) -> YOLOVideoResult:
        """
        对视频执行逐帧目标检测并汇总统计。

        - ultralytics 引擎：predict(source=视频, stream=True) 流式逐帧推理；
        - onnx 引擎：cv2 逐帧转 PIL 后复用单帧推理（较慢，适合短视频）；
        - max_frames>0 限制最多分析帧数；sample_step>1 抽帧加速。

        返回每类累计出现次数 object_summary + 每类最高置信度代表框 detections。
        """
        if not self.enabled:
            return YOLOVideoResult(
                success=False,
                engine="none",
                error="YOLO is disabled. Set YOLO_ENABLED=true.",
            )
        if not isinstance(video_path, (str, os.PathLike)) or not os.path.exists(str(video_path)):
            return YOLOVideoResult(
                success=False,
                engine=self._engine,
                error="video_path 不存在，无法进行视频分析",
            )

        conf = self._conf if conf is None else float(conf)
        iou = self._iou if iou is None else float(iou)
        start = time.monotonic()

        try:
            await self._ensure_loaded()
        except Exception as e:
            logger.exception("[YOLO] model load failed")
            return YOLOVideoResult(
                success=False,
                engine="none",
                error=f"模型加载失败: {e}",
                latency_ms=(time.monotonic() - start) * 1000,
            )

        if self._engine == "none":
            return YOLOVideoResult(
                success=False,
                error=self._load_error
                or "No YOLO engine available (install ultralytics or provide an .onnx model)",
                engine="none",
                latency_ms=(time.monotonic() - start) * 1000,
            )

        try:
            return await asyncio.to_thread(
                self._run_video_sync,
                str(video_path),
                conf,
                iou,
                classes,
                int(max_frames or 0),
                max(1, int(sample_step or 1)),
                start,
            )
        except Exception as e:
            logger.exception("[YOLO] video analysis failed")
            return YOLOVideoResult(
                success=False,
                engine=self._engine,
                error=f"视频分析异常: {e}",
                latency_ms=(time.monotonic() - start) * 1000,
            )

    def _run_video_sync(
        self,
        video_path: str,
        conf: float,
        iou: float,
        classes,
        max_frames: int,
        sample_step: int,
        start_t: float,
    ) -> YOLOVideoResult:
        """同步视频推理入口：读取元信息 + 逐帧检测 + 汇总。"""

        def _fail(msg: str) -> YOLOVideoResult:
            return YOLOVideoResult(
                success=False,
                engine=self._engine,
                error=msg,
                latency_ms=(time.monotonic() - start_t) * 1000,
            )

        # 1) 读取视频元信息（cv2 已随项目环境安装）
        video_size: list[int] = []
        total_frames = 0
        fps = 0.0
        try:
            import cv2

            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return _fail("无法打开视频文件（可能损坏或格式不支持）")
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            if w and h:
                video_size = [w, h]
            cap.release()
        except Exception as e:
            logger.warning(f"[YOLO] 读取视频元信息失败(可忽略): {e}")

        # 2) 逐帧检测：ultralytics stream 或 onnx+cv2
        best_by_class: dict[int, tuple[float, dict[str, Any]]] = {}
        summary: dict[str, int] = {}
        frames_analyzed = 0

        if self._engine == "ultralytics":
            model = self._model_obj
            names = model.names if isinstance(model.names, dict) else {}
            kwargs: dict[str, Any] = {"conf": conf, "iou": iou, "verbose": False}
            if classes:
                resolved = self._resolve_class_ids(classes, names)
                if resolved:
                    kwargs["classes"] = resolved

            for result in model.predict(source=video_path, stream=True, **kwargs):
                frames_analyzed += 1
                if max_frames > 0 and frames_analyzed >= max_frames:
                    break
                boxes = getattr(result, "boxes", None)
                if boxes is None or len(boxes) == 0:
                    continue
                for i in range(len(boxes)):
                    x1, y1, x2, y2 = [float(v) for v in boxes.xyxy[i].tolist()]
                    cls_id = int(boxes.cls[i].item())
                    score = float(boxes.conf[i].item())
                    name = names.get(cls_id, str(cls_id))
                    summary[str(name)] = summary.get(str(name), 0) + 1
                    prev = best_by_class.get(cls_id)
                    if prev is None or score > prev[0]:
                        best_by_class[cls_id] = (
                            score,
                            {
                                "class_id": cls_id,
                                "class_name": str(name),
                                "confidence": round(score, 4),
                                "bbox": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
                            },
                        )
        else:
            # onnx 引擎：cv2 逐帧 -> PIL -> 单帧推理
            from PIL import Image

            import cv2

            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return _fail("无法打开视频文件（可能损坏或格式不支持）")
            frame_idx = -1
            try:
                while True:
                    ret, frame = cap.read()
                    if not ret:
                        break
                    frame_idx += 1
                    if sample_step > 1 and frame_idx % sample_step != 0:
                        continue
                    frames_analyzed += 1
                    if max_frames > 0 and frames_analyzed >= max_frames:
                        break
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    pil = Image.fromarray(rgb)
                    res = self._run_sync(pil, conf, iou, classes, time.monotonic())
                    for d in res.detections:
                        cname = str(d.get("class_name", ""))
                        score = float(d.get("confidence", 0.0))
                        summary[cname] = summary.get(cname, 0) + 1
                        cid = int(d.get("class_id", -1))
                        prev = best_by_class.get(cid)
                        if prev is None or score > prev[0]:
                            best_by_class[cid] = (score, d)
            finally:
                cap.release()

        detections = sorted(
            (item for _, item in best_by_class.values()),
            key=lambda d: d["confidence"],
            reverse=True,
        )[:20]

        return YOLOVideoResult(
            success=True,
            video_size=video_size,
            total_frames=total_frames,
            fps=round(fps, 2),
            duration_sec=round(total_frames / fps, 2) if fps > 0 else 0.0,
            frames_analyzed=frames_analyzed,
            object_summary=summary,
            detections=detections,
            latency_ms=round((time.monotonic() - start_t) * 1000, 2),
            engine=self._engine,
            model=self._model,
        )

    @staticmethod
    def _resolve_class_ids(
        classes: list[int | str], names: dict[int, str] | tuple[str, ...]
    ) -> list[int]:
        """把 classes 名称/ID 列表解析为模型类别 ID 列表。"""
        resolved: list[int] = []
        for c in classes:
            if isinstance(c, int):
                resolved.append(c)
            elif isinstance(names, dict):
                for cid, nm in names.items():
                    if nm == str(c):
                        resolved.append(int(cid))
                        break
            elif isinstance(names, (tuple, list)):
                try:
                    resolved.append(names.index(str(c)))
                except ValueError:
                    continue
        return resolved

    # ---------- 模型加载 ----------

    async def _ensure_loaded(self) -> None:
        async with self._load_lock:
            if self._model_obj is not None or self._engine == "none":
                return
            await asyncio.to_thread(self._load)

    def _load(self) -> None:
        engine = self._engine
        if engine == "auto":
            if self._ultralytics_available():
                engine = "ultralytics"
            elif self._onnx_model_exists():
                engine = "onnx"
            else:
                engine = "none"
        self._engine = engine

        if engine == "ultralytics":
            try:
                from ultralytics import YOLO as UltralyticsYOLO

                model_path = self._resolve_model_path(self._model)
                if model_path is not None:
                    logger.info(f"[YOLO] using local model file: {model_path}")
                else:
                    logger.info(
                        f"[YOLO] local model not found, will try to download {self._model} "
                        f"(GitHub releases); if download fails, put the weight file into "
                        f"apps/server/models/"
                    )
                self._model_obj = UltralyticsYOLO(model_path or self._model)
                self._names = self._model_obj.names
                logger.info("[YOLO] ultralytics model loaded.")
                return
            except Exception as e:
                self._engine = "none"
                self._load_error = f"ultralytics load failed: {e}"
                logger.warning(f"[YOLO] {self._load_error}")
                return

        if engine == "onnx":
            try:
                import onnxruntime as ort

                model_path = self._resolve_model_path(self._model)
                if model_path is None:
                    raise FileNotFoundError(f"ONNX model not found: {self._model}")
                self._model_obj = ort.InferenceSession(
                    model_path, providers=["CPUExecutionProvider"]
                )
                logger.info(f"[YOLO] onnxruntime model loaded: {model_path}")
                return
            except Exception as e:
                self._engine = "none"
                self._load_error = f"onnxruntime load failed: {e}"
                logger.warning(f"[YOLO] {self._load_error}")
                return

        self._engine = "none"
        self._load_error = self._load_error or (
            "No YOLO engine available (install ultralytics or provide an .onnx model path)"
        )
        logger.warning(f"[YOLO] {self._load_error}")

    # ---------- 图像归一化 ----------

    def _to_pil(self, image: Any):
        from PIL import Image

        if isinstance(image, Image.Image):
            pil = image.convert("RGB")
        elif isinstance(image, (bytes, bytearray)):
            pil = Image.open(io.BytesIO(bytes(image))).convert("RGB")
        elif isinstance(image, Path):
            pil = Image.open(image).convert("RGB")
        elif isinstance(image, str):
            s = image
            if s.startswith("data:image"):
                s = s.split(",", 1)[1]
                pil = Image.open(io.BytesIO(base64.b64decode(s))).convert("RGB")
            elif os.path.exists(s):
                pil = Image.open(s).convert("RGB")
            elif s.startswith(("http://", "https://")):
                import httpx

                resp = httpx.get(s, timeout=30)
                resp.raise_for_status()
                pil = Image.open(io.BytesIO(resp.content)).convert("RGB")
            else:
                pil = Image.open(io.BytesIO(base64.b64decode(s))).convert("RGB")
        else:
            raise ValueError(f"Unsupported image type: {type(image)}")

        if self._image_side > 0 and max(pil.size) > self._image_side:
            pil.thumbnail((self._image_side, self._image_side))
        return pil

    # ---------- 推理 ----------

    def _run_sync(self, pil, conf: float, iou: float, classes, start_t: float) -> YOLOResult:
        if self._engine == "ultralytics":
            dets, size = self._run_ultralytics(pil, conf, iou, classes)
        elif self._engine == "onnx":
            dets, size = self._run_onnx(pil, conf, iou, classes)
        else:
            return YOLOResult(
                success=False,
                error=self._load_error or "No YOLO engine available",
                engine=self._engine,
                latency_ms=(time.monotonic() - start_t) * 1000,
            )

        return YOLOResult(
            success=True,
            detections=[d.to_dict() for d in dets],
            latency_ms=(time.monotonic() - start_t) * 1000,
            engine=self._engine,
            model=self._model,
            image_size=size,
        )

    def _run_ultralytics(self, pil, conf: float, iou: float, classes):
        model = self._model_obj
        img_w, img_h = pil.size

        kwargs: dict[str, Any] = {"conf": conf, "iou": iou, "verbose": False}
        if classes:
            resolved: list[int] = []
            names = model.names if isinstance(model.names, dict) else {}
            for c in classes:
                if isinstance(c, int):
                    resolved.append(c)
                else:
                    for cid, nm in names.items():
                        if nm == str(c):
                            resolved.append(int(cid))
                            break
            if resolved:
                kwargs["classes"] = resolved

        results = model.predict(source=pil, **kwargs)

        dets: list[YOLODetection] = []
        names = model.names if isinstance(model.names, dict) else {}
        for r in results:
            boxes = getattr(r, "boxes", None)
            if boxes is None or len(boxes) == 0:
                continue
            for i in range(len(boxes)):
                x1, y1, x2, y2 = [float(v) for v in boxes.xyxy[i].tolist()]
                cls_id = int(boxes.cls[i].item())
                score = float(boxes.conf[i].item())
                name = names.get(cls_id, str(cls_id))
                dets.append(YOLODetection(cls_id, str(name), score, [x1, y1, x2, y2]))

        dets.sort(key=lambda d: d.confidence, reverse=True)
        return dets, [img_w, img_h]

    def _run_onnx(self, pil, conf: float, iou: float, classes):
        import numpy as np

        model = self._model_obj
        img_w, img_h = pil.size

        inp = model.get_inputs()[0]
        ishape = inp.shape  # [1, 3, h, w]，可能含动态维度
        ih = int(ishape[2]) if len(ishape) >= 3 and ishape[2] else self._input_size
        iw = int(ishape[3]) if len(ishape) >= 4 and ishape[3] else self._input_size

        padded, ratio, pad = self._letterbox(pil, (ih, iw))
        blob = np.asarray(padded, dtype=np.float32) / 255.0
        blob = np.transpose(blob, (2, 0, 1))[None]  # [1, 3, h, w] RGB

        out = model.run(None, {inp.name: blob})[0]

        names = self._names
        if classes:
            resolved: list[int] = []
            for c in classes:
                if isinstance(c, int):
                    resolved.append(int(c))
                elif isinstance(names, dict):
                    for cid, nm in names.items():
                        if nm == str(c):
                            resolved.append(int(cid))
                            break
                elif isinstance(names, (tuple, list)):
                    try:
                        resolved.append(names.index(str(c)))
                    except ValueError:
                        continue
            if not resolved:
                return [], [img_w, img_h]
            classes = resolved

        dets = self._decode_onnx_output(out, conf, iou, classes, ratio, pad, names)
        return dets, [img_w, img_h]

    # ---------- onnx 预处理 / 后处理 ----------

    @staticmethod
    def _letterbox(pil, target: tuple[int, int], color: tuple[int, int, int] = (114, 114, 114)):
        """等比缩放 + 灰边填充到 target (h, w)，返回 (HWC_RGB, ratio, (pad_left, pad_top))。"""
        import numpy as np
        from PIL import Image

        th, tw = target
        w, h = pil.size
        ratio = min(tw / w, th / h)
        nw, nh = max(round(w * ratio), 1), max(round(h * ratio), 1)
        resized = pil.resize((nw, nh), Image.BILINEAR)
        arr = np.asarray(resized, dtype=np.uint8)
        pad_left = (tw - nw) // 2
        pad_top = (th - nh) // 2
        canvas = np.full((th, tw, 3), color, dtype=np.uint8)
        canvas[pad_top:pad_top + nh, pad_left:pad_left + nw] = arr
        return canvas, ratio, (pad_left, pad_top)

    @staticmethod
    def _nms(boxes, scores, iou_thr: float) -> list[int]:
        """朴素 NMS，返回保留框的下标。boxes: [N, 4] xyxy。"""
        import numpy as np

        if len(boxes) == 0:
            return []
        x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
        areas = (x2 - x1).clip(min=0) * (y2 - y1).clip(min=0)
        order = scores.argsort()[::-1]
        keep: list[int] = []

        while order.size > 0:
            i = int(order[0])
            keep.append(i)
            if order.size == 1:
                break
            rest = order[1:]
            xx1 = np.maximum(x1[i], x1[rest])
            yy1 = np.maximum(y1[i], y1[rest])
            xx2 = np.minimum(x2[i], x2[rest])
            yy2 = np.minimum(y2[i], y2[rest])
            w = np.maximum(0.0, xx2 - xx1)
            h = np.maximum(0.0, yy2 - yy1)
            inter = w * h
            union = areas[i] + areas[rest] - inter + 1e-9
            order = rest[inter / union <= iou_thr]

        return keep

    @staticmethod
    def _decode_onnx_output(out, conf: float, iou: float, classes, ratio: float, pad, names):
        """
        解析 onnx 模型原始输出为检测结果。

        支持两种常见导出布局：
            - YOLOv5 风格:  [1, anchors, 5 + num_classes]（含 obj 置信度）
            - YOLOv8/v11:   [1, 4 + num_classes, anchors]（无 obj，类别分数直接可信）
        框坐标以 letterbox 后图像像素为单位，解码时还原到原图。
        """
        import numpy as np

        out = np.asarray(out, dtype=np.float32)
        if out.ndim != 3:
            raise ValueError(f"Unsupported ONNX output shape: {out.shape}")

        n1, n2 = out.shape[1], out.shape[2]
        if n2 >= 5 and n2 <= 260 and n1 > n2:
            # YOLOv5 风格
            pred = out[0]
            boxes_xywh = pred[:, :4]
            obj = pred[:, 4]
            cls_scores = obj[:, None] * pred[:, 5:]
        elif n1 >= 5 and n1 <= 260 and n2 >= n1:
            # YOLOv8/v11 风格（channels-first）
            pred = np.transpose(out[0])
            boxes_xywh = pred[:, :4]
            cls_scores = pred[:, 4:]
        else:
            raise ValueError(f"Unsupported ONNX output layout: {out.shape}")

        if cls_scores.shape[1] == 0:
            return []

        class_ids = np.argmax(cls_scores, axis=1)
        scores = cls_scores[np.arange(cls_scores.shape[0]), class_ids]

        mask = scores >= conf
        if not mask.any():
            return []
        ids = class_ids[mask]
        scs = scores[mask]
        boxes = boxes_xywh[mask]

        if classes:
            allowed = {int(c) for c in classes}
            keep_idx = [i for i in range(len(ids)) if int(ids[i]) in allowed]
            if not keep_idx:
                return []
            ids, scs, boxes = ids[keep_idx], scs[keep_idx], boxes[keep_idx]

        cx, cy, bw, bh = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
        x1 = (cx - bw / 2.0 - pad[0]) / ratio
        y1 = (cy - bh / 2.0 - pad[1]) / ratio
        x2 = (cx + bw / 2.0 - pad[0]) / ratio
        y2 = (cy + bh / 2.0 - pad[1]) / ratio
        xyxy = np.stack([x1, y1, x2, y2], axis=1)

        keep = YOLODetector._nms(xyxy, scs, iou)

        dets: list[YOLODetection] = []
        for i in keep:
            cid = int(ids[i])
            if isinstance(names, dict):
                cname = names.get(cid, str(cid))
            elif cid < len(names):
                cname = names[cid]
            else:
                cname = str(cid)
            dets.append(
                YOLODetection(cid, str(cname), float(scs[i]), [float(v) for v in xyxy[i]])
            )
        dets.sort(key=lambda d: d.confidence, reverse=True)
        return dets


@dataclass
class YOLOVideoResult:
    """视频分析结果：逐帧检测汇总。frames_analyzed 为实际检测的帧数。"""

    success: bool
    video_size: list[int] = field(default_factory=list)  # [w, h]
    total_frames: int = 0
    fps: float = 0.0
    duration_sec: float = 0.0
    frames_analyzed: int = 0
    object_summary: dict[str, int] = field(default_factory=dict)  # 类别 -> 累计出现次数
    detections: list[dict[str, Any]] = field(default_factory=list)  # 每类置信度最高的代表框
    latency_ms: float = 0.0
    engine: str = ""
    model: str = ""
    error: str = ""


def get_yolo_detector() -> YOLODetector:
    global _yolo_instance
    if _yolo_instance is None:
        _yolo_instance = YOLODetector()
    return _yolo_instance