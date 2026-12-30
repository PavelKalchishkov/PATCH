from functools import lru_cache
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps

MODEL = Path(__file__).parent / "weights" / "rdd.onnx"
SIZE = 640


@lru_cache(maxsize=1)
def _session():
    return ort.InferenceSession(str(MODEL), providers=["CPUExecutionProvider"])


def _iou(box, others):
    x1, y1 = np.maximum(box[:2], others[:, :2]).T
    x2, y2 = np.minimum(box[2:], others[:, 2:]).T
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    area = lambda b: (b[..., 2] - b[..., 0]) * (b[..., 3] - b[..., 1])
    return inter / (area(box) + area(others) - inter + 1e-9)


def detect(file, conf=0.25, iou=0.45):
    """Връща [{'confidence': 0.87, 'bbox': [x1, y1, x2, y2]}], координати 0..1."""
    image = ImageOps.exif_transpose(Image.open(file)).convert("RGB")
    w, h = image.size
    scale = min(SIZE / w, SIZE / h)
    nw, nh = round(w * scale), round(h * scale)
    left, top = (SIZE - nw) // 2, (SIZE - nh) // 2
    canvas = Image.new("RGB", (SIZE, SIZE), (114, 114, 114))
    canvas.paste(image.resize((nw, nh), Image.BILINEAR), (left, top))
    x = np.asarray(canvas, dtype=np.float32).transpose(2, 0, 1)[None] / 255

    session = _session()
    # изход (1, 5, N): cx, cy, ширина, височина, увереност
    out = session.run(None, {session.get_inputs()[0].name: x})[0][0].T
    out = out[out[:, 4] >= conf]
    out = out[out[:, 4].argsort()[::-1]]
    centre, half = out[:, :2], out[:, 2:4] / 2
    boxes = np.hstack([centre - half, centre + half])
    boxes = (boxes - [left, top, left, top]) / [nw, nh, nw, nh]
    boxes = boxes.clip(0, 1)

    keep, order = [], np.arange(len(out))
    while order.size:
        i, order = order[0], order[1:]
        keep.append(i)
        order = order[_iou(boxes[i], boxes[order]) <= iou]
    return [{"confidence": round(float(out[i, 4]), 3),
             "bbox": [round(float(v), 4) for v in boxes[i]]} for i in keep]