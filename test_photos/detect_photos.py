"""Пуска AI модела върху всички снимки в папката, в която се намира този файл.

Резултатите (снимки с оранжеви рамки) отиват в подпапка results.
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from vision.detector import detect

FOLDER = Path(__file__).resolve().parent
RESULTS = FOLDER / "results"
RESULTS.mkdir(exist_ok=True)

photos = sorted(p for p in FOLDER.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"})
if not photos:
    print("Няма снимки (.jpg, .png, .webp) в папката.")

for path in photos:
    found = detect(path)
    image = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    w, h = image.size
    draw = ImageDraw.Draw(image)
    for d in found:
        x1, y1, x2, y2 = d["bbox"]
        draw.rectangle([x1 * w, y1 * h, x2 * w, y2 * h], outline="#E85D04", width=max(3, w // 250))
        draw.text((x1 * w + 6, y1 * h + 6), f"{d['confidence']:.0%}", fill="#E85D04", font_size=max(16, w // 40))
    image.save(RESULTS / f"{path.stem}.jpg", quality=90)
    percents = ", ".join(f"{d['confidence']:.0%}" for d in found)
    print(f"{path.name}: намерени {len(found)} {percents}")
