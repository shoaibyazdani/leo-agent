"""Screen grab backends. Each returns a PIL image already at the target size.

- ScreenCaptureKit (macOS 14+): SCScreenshotManager with an SCContentFilter
  that can exclude apps by bundle id. The GPU scales to the target size, so a
  5K display costs about the same as a 1280 px one.
- mss: portable fallback (CGWindowListCreateImage on macOS). Scales on CPU.
"""

from __future__ import annotations

import sys
import threading
import time

from ...computer.types import DisplayGeometry
from .frame_gate import downscale, fit_size


class CaptureError(RuntimeError):
    pass


def _cgimage_to_pil(cgimage):
    import Quartz as Q
    from PIL import Image

    w = Q.CGImageGetWidth(cgimage)
    h = Q.CGImageGetHeight(cgimage)
    bpr = Q.CGImageGetBytesPerRow(cgimage)
    data = Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(cgimage))
    img = Image.frombuffer("RGBA", (w, h), bytes(data), "raw", "BGRA", bpr, 1)
    return img.convert("RGB")


def _wait(fn, timeout: float = 5.0):
    """Call an ObjC API that takes a completion handler; block for its result."""
    done = threading.Event()
    box: dict = {}

    def handler(*args):
        box["args"] = args
        done.set()

    fn(handler)
    if not done.wait(timeout):
        raise CaptureError("ScreenCaptureKit timed out")
    return box["args"]


class SCKBackend:
    name = "screencapturekit"

    def __init__(
        self, exclude_bundle_ids: list[str] | None = None, shows_cursor: bool = True
    ):
        import ScreenCaptureKit  # noqa: F401  (import check)

        self.exclude = set(exclude_bundle_ids or [])
        self.shows_cursor = shows_cursor
        self._filter = None
        self._filter_display: int | None = None
        self._filter_at = 0.0

    def _content(self):
        import ScreenCaptureKit as SCK

        content, error = _wait(
            lambda h: (
                SCK.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                    False, True, h
                )
            )
        )
        if content is None:
            raise CaptureError(
                f"no shareable content (Screen Recording permission?): {error}"
            )
        return content

    def _get_filter(self, display: DisplayGeometry):
        import ScreenCaptureKit as SCK

        now = time.monotonic()
        if (
            self._filter is not None
            and self._filter_display == display.display_id
            and now - self._filter_at < 5.0
        ):
            return self._filter
        content = self._content()
        sc_display = next(
            (d for d in content.displays() if int(d.displayID()) == display.display_id),
            None,
        )
        if sc_display is None:
            raise CaptureError(f"display {display.display_id} not shareable")
        apps = [
            a for a in content.applications() if a.bundleIdentifier() in self.exclude
        ]
        self._filter = SCK.SCContentFilter.alloc().initWithDisplay_excludingApplications_exceptingWindows_(
            sc_display, apps, []
        )
        self._filter_display = display.display_id
        self._filter_at = now
        return self._filter

    def grab(self, display: DisplayGeometry, max_edge: int):
        import ScreenCaptureKit as SCK

        filt = self._get_filter(display)
        w, h = fit_size(
            int(display.width_pt * display.scale),
            int(display.height_pt * display.scale),
            max_edge,
        )
        cfg = SCK.SCStreamConfiguration.alloc().init()
        cfg.setWidth_(w)
        cfg.setHeight_(h)
        cfg.setShowsCursor_(self.shows_cursor)
        cfg.setScalesToFit_(True)
        image, error = _wait(
            lambda hnd: (
                SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
                    filt, cfg, hnd
                )
            )
        )
        if image is None:
            raise CaptureError(f"capture failed: {error}")
        return _cgimage_to_pil(image)


class MSSBackend:
    name = "mss"

    def __init__(self) -> None:
        import mss

        # mss objects are thread-affine on Windows (capture runs on the
        # Capturer thread), so create one per grab instead of sharing it.
        self._mss = mss.MSS

    def grab(self, display: DisplayGeometry, max_edge: int):
        from PIL import Image

        if sys.platform == "darwin":
            return self._grab_screencapture(display, max_edge)
        region = {
            "left": int(display.x),
            "top": int(display.y),
            "width": int(display.width_pt),
            "height": int(display.height_pt),
        }
        with self._mss() as sct:
            shot = sct.grab(region)
        # ScreenShot.bgra copies the whole buffer. Pillow can read raw directly
        # and still give us an independent RGB image.
        pixels = getattr(shot, "raw", None)
        if pixels is None:
            pixels = shot.bgra
        img = Image.frombytes("RGB", shot.size, pixels, "raw", "BGRX")
        return downscale(img, max_edge)

    @staticmethod
    def _grab_screencapture(display: DisplayGeometry, max_edge: int):
        """Grab one display with /usr/sbin/screencapture on macOS.

        The in-process Quartz API (CGWindowListCreateImage) blocks about 30
        seconds per grab on an Intel Mac running macOS 26, while the system
        tool answers in about 0.3 s. Fixed argv, no shell, bounded time.
        """
        import subprocess
        import tempfile
        from pathlib import Path

        # The fixed system path only: a PATH lookup would be a weaker
        # guarantee than the one this backend claims. Checked before the
        # optional Pillow import, so a missing tool is always a CaptureError.
        tool = Path("/usr/sbin/screencapture")
        if not tool.exists():
            raise CaptureError(f"screen capture tool missing: {tool}")

        from PIL import Image

        rect = (
            f"{int(display.x)},{int(display.y)},"
            f"{max(1, int(display.width_pt))},{max(1, int(display.height_pt))}"
        )
        with tempfile.TemporaryDirectory(prefix="leo-shot-") as tmp:
            path = Path(tmp) / "grab.png"
            try:
                done = subprocess.run(
                    [str(tool), "-x", "-R", rect, str(path)],
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise CaptureError(
                    "screencapture timed out after 15 s; no frame captured"
                ) from exc
            except OSError as exc:
                raise CaptureError(f"screencapture could not run: {exc}") from exc
            if done.returncode != 0 or not path.exists():
                raise CaptureError(
                    f"screencapture failed ({done.returncode}): "
                    f"{done.stderr.decode('utf-8', 'replace').strip()[:200]}"
                )
            with Image.open(path) as raw:
                img = raw.convert("RGB")
        return downscale(img, max_edge)


def make_backend(prefer: str = "auto", exclude_bundle_ids: list[str] | None = None):
    errors = []
    if sys.platform == "win32":
        if exclude_bundle_ids:
            raise CaptureError(
                "--exclude-app requires macOS. Windows captures the entire selected display."
            )
        if prefer in ("sck", "screencapturekit"):
            raise CaptureError(
                "sck is macOS-only; use --capture-backend mss on Windows"
            )
        if prefer == "auto":
            prefer = "mss"
    if prefer in ("auto", "sck", "screencapturekit"):
        try:
            return SCKBackend(exclude_bundle_ids)
        except Exception as exc:  # pyobjc missing or macOS < 14
            errors.append(f"sck: {exc}")
    if prefer in ("auto", "mss"):
        try:
            return MSSBackend()
        except Exception as exc:
            errors.append(f"mss: {exc}")
    raise CaptureError("; ".join(errors) or f"unknown capture backend {prefer}")
