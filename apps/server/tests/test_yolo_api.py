"""YOLO 检测功能测试（离线可运行，不下载模型权重）。"""

import os

# 固定为 onnx 引擎 + 不存在的模型路径，避免触发网络下载
os.environ["YOLO_ENABLED"] = "true"
os.environ["YOLO_ENGINE"] = "onnx"
os.environ["YOLO_MODEL"] = "non_existent_model.onnx"

import numpy as np
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

pytest_plugins = ["pytest_asyncio"]

from app.api.yolo import router
from app.services.yolo.service import _COCO_NAMES, YOLODetector

app = FastAPI()
app.include_router(router)


# ---------- 全局状态隔离 ----------


@pytest.fixture(autouse=True)
def _isolate_yolo_detector(monkeypatch):
    """每个用例都从「单例未构造」开始，消除跨用例状态污染。

    get_yolo_detector() 返回的是模块级全局 _yolo_instance，且永不清空。
    一旦某个用例触发 _ensure_loaded() 而模型文件不存在，_load() 会把
    _engine 降级为 "none" 并写入 _load_error；之后再查 /yolo/status 拿到的
    就是加载失败后的状态，而不是构造时的配置值。

    pytest-randomly 会随机化用例顺序，所以这里必须在每个用例前重置，
    不能依赖执行顺序（也不能靠排序插件写死顺序）。
    """
    from app.services.yolo import service as yolo_service

    monkeypatch.setattr(yolo_service, "_yolo_instance", None)


# ---------- 单元测试：NMS ----------


def test_nms_basic():
    boxes = np.array([[0, 0, 10, 10], [1, 1, 11, 11], [50, 50, 60, 60]])
    scores = np.array([0.9, 0.8, 0.7])
    keep = YOLODetector._nms(boxes, scores, iou_thr=0.5)
    assert 0 in keep          # 最高分框保留
    assert 1 not in keep      # 与 0 高度重叠，被抑制
    assert 2 in keep          # 远距离框保留


def test_nms_empty():
    keep = YOLODetector._nms(np.zeros((0, 4)), np.zeros(0), iou_thr=0.5)
    assert list(keep) == []


# ---------- 单元测试：onnx 输出解码 ----------


def test_decode_v8_style():
    """YOLOv8/v11 风格输出 [1, 4+80, anchors]（channels-first）。"""
    n_cls = 80
    out = np.zeros((1, 4 + n_cls, 300), dtype=np.float32)
    out[0, 0, 0] = 320.0    # cx
    out[0, 1, 0] = 320.0    # cy
    out[0, 2, 0] = 100.0    # w
    out[0, 3, 0] = 200.0    # h
    out[0, 4 + 0, 0] = 0.9  # person

    dets = YOLODetector._decode_onnx_output(
        out, conf=0.5, iou=0.45, classes=None, ratio=1.0, pad=(0, 0), names=_COCO_NAMES
    )
    assert len(dets) == 1
    d = dets[0]
    assert d.class_name == "person"
    assert d.class_id == 0
    x1, y1, x2, y2 = d.bbox  # 320±50 x, 320±100 y（ratio=1 pad=0）
    assert abs(x1 - 270.0) < 1e-3
    assert abs(y1 - 220.0) < 1e-3
    assert abs(x2 - 370.0) < 1e-3
    assert abs(y2 - 420.0) < 1e-3


def test_decode_v5_style():
    """YOLOv5 风格输出 [1, anchors, 5+classes]（含 obj 置信度）。"""
    out = np.zeros((1, 8, 6), dtype=np.float32)  # 4 + 1 class coords + obj + 1 class
    out[0, 0, :4] = [50.0, 60.0, 20.0, 30.0]     # cx, cy, w, h
    out[0, 0, 4] = 0.9                            # obj
    out[0, 0, 5] = 0.9                            # person

    dets = YOLODetector._decode_onnx_output(
        out, conf=0.5, iou=0.45, classes=None, ratio=1.0, pad=(0, 0), names=_COCO_NAMES
    )
    assert len(dets) == 1
    d = dets[0]
    assert d.class_id == 0
    assert abs(d.confidence - 0.81) < 1e-4  # obj * cls
    x1, y1, x2, y2 = d.bbox  # 50±10 x, 60±15 y
    assert abs(x1 - 40.0) < 1e-3
    assert abs(y1 - 45.0) < 1e-3
    assert abs(x2 - 60.0) < 1e-3
    assert abs(y2 - 75.0) < 1e-3


def test_decode_class_filter():
    """类别过滤：只保留指定的类别。"""
    n_cls = 80
    out = np.zeros((1, 4 + n_cls, 300), dtype=np.float32)
    # anchor 0: person(0) 高置信
    out[0, 0, 0] = 320.0
    out[0, 1, 0] = 320.0
    out[0, 2, 0] = 100.0
    out[0, 3, 0] = 200.0
    out[0, 4 + 0, 0] = 0.9  # person(0)
    # anchor 1: cat(15) 高置信
    out[0, 0, 1] = 100.0
    out[0, 1, 1] = 100.0
    out[0, 2, 1] = 40.0
    out[0, 3, 1] = 40.0
    out[0, 4 + 15, 1] = 0.85  # cat(15)

    dets = YOLODetector._decode_onnx_output(
        out, conf=0.5, iou=0.45, classes=[0], ratio=1.0, pad=(0, 0), names=_COCO_NAMES
    )
    assert len(dets) == 1
    assert dets[0].class_name == "person"


def test_decode_below_conf():
    n_cls = 80
    out = np.zeros((1, 4 + n_cls, 300), dtype=np.float32)
    out[0, 0, 0] = 320.0
    out[0, 1, 0] = 320.0
    out[0, 2, 0] = 100.0
    out[0, 3, 0] = 200.0
    out[0, 4 + 0, 0] = 0.3  # 低于 conf=0.5
    dets = YOLODetector._decode_onnx_output(
        out, conf=0.5, iou=0.45, classes=None, ratio=1.0, pad=(0, 0), names=_COCO_NAMES
    )
    assert dets == []


# ---------- API 层测试 ----------


@pytest.mark.asyncio
async def test_status_endpoint(monkeypatch):
    """未触发加载时的 status 反映构造配置，而不是加载失败后的降级值。

    契约：engine 来自 YOLO_ENGINE（onnx），loaded=False，无 load_error。
    这里显式声明前置状态——本用例不应依赖其它用例有没有把单例改脏。
    """
    from app.services.yolo import service as yolo_service

    monkeypatch.setattr(yolo_service, "_yolo_instance", None)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.get("/yolo/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["engine"] == "onnx"
        assert data["loaded"] is False
        assert data["error"] == ""  # 从未触发加载 → 无 load_error
        assert data["onnxruntime_available"] is True


@pytest.mark.asyncio
async def test_detect_missing_image_param():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post("/yolo/detect", json={})
        assert resp.status_code == 400


@pytest.mark.asyncio
async def test_detect_model_missing():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post("/yolo/detect", json={"image_base64": "aGVsbG8="})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        # onnx 模型文件不存在 → 加载失败，返回明确错误
        assert "onnx" in data["error"].lower() or "model" in data["error"].lower()
# ---------- 视频端点测试 ----------


@pytest.mark.asyncio
async def test_detect_video_rejects_bad_extension():
    """不支持的视频格式应返回明确错误，且不进入模型推理。"""
    transport = ASGITransport(app=app)
    files = {"file": ("clip.txt", b"this is not a video", "text/plain")}
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post("/yolo/detect-video", files=files)
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is False
    assert "不支持的视频格式" in data["error"]
    assert data["frames_analyzed"] == 0


@pytest.mark.asyncio
async def test_detect_video_rejects_missing_file():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post("/yolo/detect-video")
    assert resp.status_code == 422  # FastAPI 缺必填 multipart 文件


@pytest.mark.asyncio
async def test_detect_video_parses_classes_arg():
    """逗号分隔 classes 字符串应解析为 类别ID/名称 混合列表。"""
    from app.api.yolo import _parse_classes_arg

    assert _parse_classes_arg("person,car,0,3") == ["person", "car", 0, 3]
    assert _parse_classes_arg("0,2") == [0, 2]
    assert _parse_classes_arg("") is None
    assert _parse_classes_arg(None) is None
    assert _parse_classes_arg("  person ,  car  ") == ["person", "car"]


@pytest.mark.asyncio
async def test_detect_video_model_missing_fails_gracefully():
    """
    模型缺失/引擎不可用时视频端点应返回 success=False 而非 500。
    用合法扩展名的最小假视频文件（推理失败也在 API 层被捕获）。
    """
    transport = ASGITransport(app=app)
    files = {"file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42fake", "video/mp4")}
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post("/yolo/detect-video", files=files)
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is False
    # onnx 模型不存在 / 视频无法解码 / 推理失败 → 返回明确 error，不抛 500
    assert data["error"]