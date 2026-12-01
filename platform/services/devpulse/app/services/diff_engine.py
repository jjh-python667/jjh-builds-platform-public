import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps
from skimage.metrics import structural_similarity

BACKGROUND = "#1E242B"
RED = "#EF4444"
PIXEL_LIMIT = 8_000_000


class ImageTooLarge(ValueError):
    """The screenshot exceeds the decoded or aligned pixel budget."""


def load_rgb(source):
    with Image.open(source, formats=["PNG", "JPEG"]) as image:
        if image.width * image.height > PIXEL_LIMIT:
            raise ImageTooLarge("Image exceeds pixel limit")
        return ImageOps.exif_transpose(image).convert("RGB")


def gray(image):
    return cv2.GaussianBlur(cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY), (5, 5), 0)


def merge_boxes(boxes):
    merged = []
    for box in sorted(boxes):
        x, y, w, h = box
        index = 0
        while index < len(merged):
            a, b, c, d = merged[index]
            gap_x = max(a - (x + w), x - (a + c), 0)
            gap_y = max(b - (y + h), y - (b + d), 0)
            if gap_x**2 + gap_y**2 >= 12**2:
                index += 1
                continue
            right, bottom = max(x + w, a + c), max(y + h, b + d)
            x, y = min(x, a), min(y, b)
            w, h = right - x, bottom - y
            merged.pop(index)
            index = 0
        merged.append((x, y, w, h))
    return sorted(merged, key=lambda rect: (rect[1] // 30, rect[0], rect[1]))


def compare(before_source, after_source, output: Path):
    before, after = load_rgb(before_source), load_rgb(after_source)
    width = before.width
    aligned_height = max(1, round(after.height * width / after.width))
    height = max(before.height, aligned_height)
    if width * height > PIXEL_LIMIT:
        raise ImageTooLarge("Aligned image exceeds pixel limit")
    if after.width != width:
        after = after.resize((width, aligned_height), Image.Resampling.LANCZOS)
    before, after = (
        ImageOps.expand(image, (0, 0, 0, height - image.height), fill=BACKGROUND)
        for image in (before, after)
    )
    first, second = gray(before), gray(after)
    window = min(7, width, height)
    window -= 1 - window % 2
    padding = max(0, 3 - window)
    if padding:
        padded = [(0, padding), (0, padding)]
        score, similarity = structural_similarity(
            np.pad(first, padded, mode="edge"), np.pad(second, padded, mode="edge"),
            full=True, win_size=3, data_range=255,
        )
        similarity = similarity[:height, :width]
    else:
        score, similarity = structural_similarity(
            first, second, full=True, win_size=window, data_range=255
        )

    old_color = cv2.GaussianBlur(np.asarray(before), (5, 5), 0)
    new_color = cv2.GaussianBlur(np.asarray(after), (5, 5), 0)
    delta = cv2.absdiff(old_color, new_color).max(axis=2)
    combined = np.maximum(delta, np.rint(255 * np.clip(1 - similarity, 0, 1)).astype(np.uint8))
    threshold, _ = cv2.threshold(combined, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    mask = np.where((combined > max(8, threshold)) & (delta >= 5), 255, 0).astype(np.uint8)
    ratio = np.count_nonzero(mask) / mask.size
    expanded = cv2.dilate(mask, np.ones((15, 15), dtype=np.uint8))
    contours, _ = cv2.findContours(expanded, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = [cv2.boundingRect(contour) for contour in contours]
    regions = [
        {"id": index, "x": x, "y": y, "w": w, "h": h, "area": w * h}
        for index, (x, y, w, h) in enumerate(
            merge_boxes(box for box in boxes if box[2] * box[3] >= 120), start=1
        )
    ]

    font = ImageFont.load_default()
    draw = ImageDraw.Draw(after)
    for region in regions:
        x, y, w, h = (region[key] for key in ("x", "y", "w", "h"))
        draw.rectangle((x, y, x + w - 1, y + h - 1), outline=RED, width=2)
        label = f"#{region['id']}"
        left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
        draw.rectangle((x, y, x + right - left + 6, y + bottom - top + 4), fill=RED)
        draw.text((x + 3 - left, y + 2 - top), label, font=font, fill="white")

    report = Image.new("RGB", (width * 2 + 4, height + 80), BACKGROUND)
    report.paste(before, (0, 80))
    report.paste(after, (width + 4, 80))
    timestamp = datetime.now(UTC).isoformat(timespec="seconds")
    ImageDraw.Draw(report).multiline_text(
        (12, 14), f"DIFF RATIO {ratio:.2%}    REGIONS {len(regions)}    SSIM {score:.4f}\n"
        f"TIMESTAMP {timestamp}", fill="white", font=font, spacing=8,
    )
    result = {
        "ssim": score, "diff_ratio": ratio,
        "image_size": {"width": width, "height": height}, "regions": regions,
    }
    output.mkdir(parents=True, exist_ok=True)
    report.save(output / "battle_report.png")
    report_tmp = output / "report.json.tmp"
    report_tmp.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    report_tmp.replace(output / "report.json")
    return result


def main():
    parser = argparse.ArgumentParser(description="Compare two PNG/JPEG screenshots")
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    compare(args.before, args.after, args.out)


if __name__ == "__main__":
    main()
