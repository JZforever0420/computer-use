"""Windows OCR adapter. Run WinRT waits on a dedicated MTA, separate from UIA."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor


def _create_engine():
    from winrt.runtime import MTA, init_apartment
    from winrt.windows.media.ocr import OcrEngine

    init_apartment(MTA)
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("No compatible Windows OCR language pack installed")
    return engine


def _groups(words):
    """Join Han characters within a label, split adjacent controls by their gap."""
    text, rect = "", None
    for word in words:
        b = word.bounding_rect
        x, y, r, bottom = b.x, b.y, b.x + b.width, b.y + b.height
        if rect and x - rect[2] > max(5, 0.75 * b.height):
            yield text, rect
            text, rect = "", None
        if rect:
            if text[-1:].isascii() and word.text[:1].isascii():
                text += " "
            rect = min(rect[0], x), min(rect[1], y), max(rect[2], r), max(rect[3], bottom)
        else:
            rect = x, y, r, bottom
        text += word.text
    if rect:
        yield text, rect


class WindowsOCR:
    def __init__(self):
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr")
        try:
            self.engine = self.worker.submit(_create_engine).result()
        except Exception:
            self.worker.shutdown()
            raise

    def __call__(self, image):
        return self.worker.submit(self._read, image).result()

    def _read(self, image):
        from winrt.windows.graphics.imaging import (
            BitmapAlphaMode,
            BitmapPixelFormat,
            SoftwareBitmap,
        )
        from winrt.windows.storage.streams import Buffer

        buf = Buffer(image.width * image.height)
        buf.length = buf.capacity
        memoryview(buf)[:] = image.convert("L").tobytes()
        bitmap = SoftwareBitmap(BitmapPixelFormat.GRAY8, *image.size, BitmapAlphaMode.IGNORE)
        try:
            bitmap.copy_from_buffer(buf)
            result = self.engine.recognize_async(bitmap).get()
            # The native engine provides word rectangles, but no confidence.
            return [
                ([(x, y), (r, b)], text, None)
                for line in result.lines
                for text, (x, y, r, b) in _groups(line.words)
            ], None
        finally:
            bitmap.close()
