# -*- coding: utf-8 -*-
"""下载后图片自动转 WebP。

规则：
- 已是 .webp 的文件保持不动（含动态 WebP）。
- 动图（多帧 GIF / APNG / 多帧图片）保持原样，不转换。
- 其余静态图片（jpg/png/bmp/tiff/单帧 gif 等 Pillow 可读格式）转为同名
  .webp，成功后删除原文件。
- 读取或转换失败时保留原文件，不影响下载结果。
"""

import io
import os

from PIL import Image

WEBP_QUALITY = 90
# libwebp 编码强度：method 4 对 5800 万像素大图要 ~22s，method 2 仅 ~3s，
# 输出体积只大约 4%；method 0/1 在超大图上会报 encoding error 6，故用 2。
WEBP_METHOD = 2


def is_animated_image(im) -> bool:
    """判断已打开的 PIL.Image 是否为动图/多帧图。"""
    try:
        if getattr(im, "is_animated", False):
            return True
        return getattr(im, "n_frames", 1) > 1
    except Exception:
        # 帧数无法判断时按动图保守处理，避免把动图压成单帧
        return True


def _encode_webp(data: bytes, quality: int, method: int):
    """把图片字节编码为 WebP 字节；动图或任何失败返回 None。"""
    try:
        with Image.open(io.BytesIO(data)) as im:
            if is_animated_image(im):
                return None
            im.load()
            if im.mode in ("RGB", "RGBA"):
                src = im
            elif im.mode == "P" and "transparency" in im.info:
                src = im.convert("RGBA")
            elif im.mode == "LA":
                src = im.convert("RGBA")
            else:
                src = im.convert("RGB")
            kw = {"format": "WEBP", "quality": int(quality), "method": int(method)}
            icc = im.info.get("icc_profile")
            if icc:
                kw["icc_profile"] = icc
            buf = io.BytesIO()
            src.save(buf, **kw)
            return buf.getvalue()
    except Exception:
        return None


def to_webp_bytes(data: bytes, quality: int = WEBP_QUALITY,
                  method: int = WEBP_METHOD):
    """内存中的图片字节直转 WebP：成功返回 webp 字节，动图/失败返回 None。

    供下载器在写盘前调用，省去“先落原图再读回转码”的磁盘往返。
    """
    if not data:
        return None
    return _encode_webp(data, quality, method)


def convert_to_webp(path: str, quality: int = WEBP_QUALITY,
                    method: int = WEBP_METHOD) -> str:
    """把 path 指向的静态图片转为同名 .webp；返回最终文件路径。

    已是 .webp、动图、转换失败或文件不存在时原样返回 path。
    """
    if not path or not os.path.isfile(path):
        return path
    if os.path.splitext(path)[1].lower() == ".webp":
        return path
    out = os.path.splitext(path)[0] + ".webp"
    tmp = out + ".part"
    try:
        with open(path, "rb") as f:
            raw = f.read()
        webp = _encode_webp(raw, quality, method)
        if not webp:
            return path
        with open(tmp, "wb") as f:
            f.write(webp)
        os.replace(tmp, out)
        try:
            os.remove(path)
        except OSError:
            pass
        return out
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return path
