"""Pure-Pillow image helpers: downscale, JPEG encode and change gating.

Pillow is imported lazily: it is only needed when a live capture actually runs,
so the operator imports (and its tests run) without it. Install the optional
extra ``leo-agent-os[computer]`` for live capture.
"""

from __future__ import annotations

import io

THUMB = (96, 60)


def fit_size(width: int, height: int, max_edge: int) -> tuple[int, int]:
    """Size with the long edge capped at max_edge, aspect kept, never upscaled."""
    long_edge = max(width, height)
    if long_edge <= max_edge:
        return width, height
    s = max_edge / long_edge
    return max(1, round(width * s)), max(1, round(height * s))


def downscale(img, max_edge: int):
    from PIL import Image

    size = fit_size(img.width, img.height, max_edge)
    if size == img.size:
        return img
    return img.resize(size, Image.Resampling.BILINEAR)


def encode_jpeg(img, quality: int = 70) -> bytes:
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def thumbnail(img):
    from PIL import Image

    return img.convert("L").resize(THUMB, Image.Resampling.BILINEAR)


def diff_score(a, b) -> float:
    """Mean absolute difference of two gray thumbnails, 0..255. None -> 255."""
    from PIL import ImageChops, ImageStat

    if a is None:
        return 255.0
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


class ChangeGate:
    """Keep a frame when it differs enough from the last kept frame, or when
    `heartbeat_s` has passed so the model never works from a stale view."""

    def __init__(self, threshold: float = 1.5, heartbeat_s: float = 2.0):
        self.threshold = threshold
        self.heartbeat_s = heartbeat_s
        self.last_thumb = None
        self.last_kept_t: float | None = None

    def check(self, img, t: float) -> tuple[bool, bool, float]:
        """Return (keep, changed, score)."""
        th = thumbnail(img)
        score = diff_score(self.last_thumb, th)
        changed = score >= self.threshold
        heartbeat = (
            self.last_kept_t is None or (t - self.last_kept_t) >= self.heartbeat_s
        )
        keep = changed or heartbeat
        if keep:
            self.last_thumb = th
            self.last_kept_t = t
        return keep, changed, score
