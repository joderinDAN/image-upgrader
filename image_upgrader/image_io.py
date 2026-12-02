"""One bounded decoding policy for scans, downloads, comparison and previews."""
from __future__ import annotations

import ctypes
import os
import struct
import zlib
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from PIL import Image, ImageOps


MAX_PIXELS = 300_000_000
THUMBNAIL_SIZE = (2048, 2048)
# Keep Pillow's own protection as well as the stricter application check below.
# Do not change this value around individual opens: workers decode concurrently.
Image.MAX_IMAGE_PIXELS = MAX_PIXELS
_decode_lock = RLock()


class ImageDecodeError(OSError):
    """A malformed image, including Pillow's SyntaxError-based PNG errors."""


def image_decode_error(path, error, image_format=None):
    detail = str(error).strip()[:240]
    kind = "PNG" if image_format == "PNG" or "PNG" in detail or Path(path).suffix.lower() == ".png" else "图片"
    return ImageDecodeError(
        f"图片文件无法完整解码：{path}；{kind} 数据结构损坏、数据不完整或文件尚未写入完成。"
        f"请等待复制完成，或重新复制/下载该图片后重新扫描；原文件已保留。读取详情：{detail}")


def available_memory():
    if os.name != "nt":
        return None

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in (
                "total_physical", "available_physical", "total_page", "available_page",
                "total_virtual", "available_virtual", "extended")]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return status.available_physical
    return None


def check_memory(image):
    pixels = image.width * image.height
    if pixels <= 16_777_216:
        return
    # Pillow uses four-byte storage for RGB; alpha/palette resampling can need
    # another full-size buffer. Leave room for small results and the rest of Qt.
    bytes_per_pixel = 8 if image.mode in ("RGBA", "LA", "P") else 4
    needed = pixels * bytes_per_pixel + 384 * 1024 * 1024
    free = available_memory()
    if free is not None and needed > free:
        raise ValueError(f"大图解码内存不足：预计需约 {needed / 1024**3:.1f} GiB 可用内存，"
                         f"当前约 {free / 1024**3:.1f} GiB；请关闭其他程序后重试，原图已保留")


@contextmanager
def open_checked(path):
    # Only one full-size decoder runs at a time, including GUI previews and the
    # feature worker. Returned thumbnails can be used without holding the lock.
    with _decode_lock:
        image_format = None
        try:
            with Image.open(path) as image:
                image_format = image.format
                if image.width * image.height > MAX_PIXELS:
                    raise ValueError(f"图片超过 {MAX_PIXELS:,} 像素的安全上限"
                                     f"（{image.width}×{image.height}）；原图已保留")
                if image.format not in ("JPEG", "PNG", "WEBP"):
                    raise ValueError("图片格式不受支持")
                if getattr(image, "is_animated", False) or getattr(image, "n_frames", 1) != 1:
                    raise ValueError("动图不在支持范围内")
                yield image
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise ValueError(f"图片超过 {MAX_PIXELS:,} 像素的安全上限；原图已保留") from exc
        except MemoryError as exc:
            raise ValueError("大图解码内存不足，请关闭其他程序后重试；原图已保留") from exc
        except ImageDecodeError:
            raise
        except (SyntaxError, EOFError, struct.error, zlib.error) as exc:
            # PNG's chunk reader raises SyntaxError, which is not an OSError.
            # Normalise decoder errors so per-file isolation also covers scans,
            # previews and the local feature worker. Never enable truncated mode.
            raise image_decode_error(path, exc, image_format) from exc
        except OSError as exc:
            if exc.errno is not None:
                # Keep filesystem errors (permissions, missing files, ENOSPC)
                # distinct so existing retry/pause rules retain their meaning.
                raise
            raise image_decode_error(path, exc, image_format) from exc


def decode(image, size=THUMBNAIL_SIZE):
    # JPEG can decode at reduced resolution while still reading the image data.
    # PNG/WebP may require a full buffer, so check memory before calling load().
    image.draft("RGB", size)
    check_memory(image)
    image.load()


def normalized_image(path, size=THUMBNAIL_SIZE):
    with open_checked(path) as source:
        original_size = source.size
        decode(source, size)
        orientation = source.getexif().get(274)
        if orientation in (5, 6, 7, 8):
            original_size = original_size[::-1]
        # Convert palette/1-bit images before filtering so they use LANCZOS
        # rather than Pillow's forced nearest-neighbour resampling.
        if source.mode in ("P", "1"):
            source = source.convert("RGBA" if source.mode == "P" else "L")
        try:
            source.thumbnail(size, Image.Resampling.LANCZOS, reducing_gap=3.0)
            with ImageOps.exif_transpose(source) as oriented:
                with oriented.convert("RGBA") as rgba:
                    with Image.new("RGBA", rgba.size, "white") as white:
                        white.alpha_composite(rgba)
                        result = white.convert("RGB")
            # Rounding a very wide thumbnail must not change the ratio test.
            result.info["original_size"] = original_size
            return result
        finally:
            source.close()


def original_ratio(image):
    width, height = image.info.get("original_size", image.size)
    return width / height
