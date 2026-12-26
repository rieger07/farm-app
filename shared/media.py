"""Shared server-side image validation, compression, framing, quota, and HTTP header helpers."""

from __future__ import annotations

import io
import math
import sqlite3
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError, features

RAW_MAX_IMAGE_BYTES = 15 * 1024 * 1024
MERCHANT_MEDIA_QUOTA_BYTES = 50 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000

SLOT_SPECS: dict[str, dict[str, int | bool]] = {
    "sku": {
        "max_edge": 1200,
        "target_bytes": 350 * 1024,
        "max_bytes": 1024 * 1024,
        "preserve_alpha": False,
    },
    "hero": {
        "max_edge": 1920,
        "target_bytes": 800 * 1024,
        "max_bytes": 2 * 1024 * 1024,
        "preserve_alpha": False,
    },
    "gallery": {
        "max_edge": 1600,
        "target_bytes": 600 * 1024,
        "max_bytes": 1536 * 1024,
        "preserve_alpha": False,
    },
    "logo": {
        "max_edge": 512,
        "target_bytes": 250 * 1024,
        "max_bytes": 1024 * 1024,
        "preserve_alpha": True,
    },
}

_QUALITY_STEPS = (86, 78, 70, 62, 54, 46)
_DOWNSCALE_FACTOR = 0.85
_MAX_DOWNSCALE_STEPS = 10
_MIN_DOWNSCALE_EDGE = 32
_ALLOWED_PIL_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
_RESAMPLE = getattr(Image, "Resampling", Image).LANCZOS

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

__all__ = [
    "RAW_MAX_IMAGE_BYTES",
    "MERCHANT_MEDIA_QUOTA_BYTES",
    "MAX_IMAGE_PIXELS",
    "SLOT_SPECS",
    "detect_image_mime",
    "clamp_focal",
    "normalize_fit_mode",
    "process_uploaded_image",
    "get_merchant_media_usage_bytes",
    "check_merchant_media_quota",
    "build_media_response_headers",
    "etag_matches",
]


def detect_image_mime(data: bytes) -> str | None:
    """Return image MIME type from JPEG, PNG, or WebP magic bytes only."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None
    head = bytes(data[:12])
    if len(head) >= 3 and head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(head) >= 8 and head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def clamp_focal(value: object, default: float = 50.0) -> float:
    """Parse and clamp a focal-point percentage to the 0.0..100.0 range."""
    if value is None or isinstance(value, bool):
        return float(default)
    if isinstance(value, str) and not value.strip():
        return float(default)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(parsed):
        return float(default)
    if parsed < 0.0:
        return 0.0
    if parsed > 100.0:
        return 100.0
    return parsed


def normalize_fit_mode(value: str | None, default: str = "cover") -> str:
    """Normalize CSS object-fit mode to 'cover' or 'contain'."""
    fallback = default if default in ("cover", "contain") else "cover"
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in ("cover", "contain") else fallback


def _webp_supported() -> bool:
    return bool(features.check("webp"))


def _has_alpha(img: Image.Image) -> bool:
    return img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info


def _strip_metadata_and_prepare(img: Image.Image, preserve_alpha: bool) -> Image.Image:
    """Apply alpha policy and return a fresh pixel-only Image with no EXIF/GPS/XMP metadata."""
    alpha_present = _has_alpha(img)
    if preserve_alpha and alpha_present:
        rgba = img.convert("RGBA")
        return Image.frombytes("RGBA", rgba.size, rgba.tobytes())
    if alpha_present:
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        flattened = Image.alpha_composite(bg, rgba).convert("RGB")
        return Image.frombytes("RGB", flattened.size, flattened.tobytes())
    rgb = img.convert("RGB")
    return Image.frombytes("RGB", rgb.size, rgb.tobytes())


def _resize_to_max_edge(img: Image.Image, max_edge: int) -> Image.Image:
    longest = max(img.width, img.height)
    if longest <= max_edge:
        return img
    scale = max_edge / float(longest)
    new_w = max(1, min(max_edge, int(round(img.width * scale))))
    new_h = max(1, min(max_edge, int(round(img.height * scale))))
    return img.resize((new_w, new_h), _RESAMPLE)


def _encode_image(img: Image.Image, fmt: str, quality: int | None = None) -> bytes:
    buf = io.BytesIO()
    if fmt == "WEBP":
        img.save(buf, format="WEBP", quality=int(quality or 80), method=4)
    elif fmt == "JPEG":
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        rgb.save(buf, format="JPEG", quality=int(quality or 82), optimize=True)
    elif fmt == "PNG":
        img.save(buf, format="PNG", optimize=True)
    else:
        raise ValueError(f"Unsupported output image format: {fmt}")
    return buf.getvalue()


def _compress_iterative(
    img: Image.Image,
    fmt: str,
    target_bytes: int,
    max_bytes: int,
) -> bytes:
    """Compress via quality stepping then 0.85x downscaling until <= target_bytes (or <= max_bytes)."""
    best: bytes | None = None

    def _record(candidate: bytes) -> None:
        nonlocal best
        if best is None or len(candidate) < len(best):
            best = candidate

    if fmt == "PNG":
        working = img
        for step in range(_MAX_DOWNSCALE_STEPS + 1):
            encoded = _encode_image(working, "PNG")
            _record(encoded)
            if len(encoded) <= target_bytes:
                return encoded
            if step == _MAX_DOWNSCALE_STEPS or max(working.width, working.height) <= _MIN_DOWNSCALE_EDGE:
                break
            new_w = max(1, int(round(working.width * _DOWNSCALE_FACTOR)))
            new_h = max(1, int(round(working.height * _DOWNSCALE_FACTOR)))
            if new_w == working.width and new_h == working.height:
                break
            working = working.resize((new_w, new_h), _RESAMPLE)
    else:
        for quality in _QUALITY_STEPS:
            encoded = _encode_image(img, fmt, quality=quality)
            _record(encoded)
            if len(encoded) <= target_bytes:
                return encoded

        working = img
        lowest_q = _QUALITY_STEPS[-1]
        higher_qs = _QUALITY_STEPS[1:-1]
        for _ in range(_MAX_DOWNSCALE_STEPS):
            if max(working.width, working.height) <= _MIN_DOWNSCALE_EDGE:
                break
            new_w = max(1, int(round(working.width * _DOWNSCALE_FACTOR)))
            new_h = max(1, int(round(working.height * _DOWNSCALE_FACTOR)))
            if new_w == working.width and new_h == working.height:
                break
            working = working.resize((new_w, new_h), _RESAMPLE)

            low_encoded = _encode_image(working, fmt, quality=lowest_q)
            _record(low_encoded)
            if len(low_encoded) <= target_bytes:
                for quality in higher_qs:
                    cand = _encode_image(working, fmt, quality=quality)
                    _record(cand)
                    if len(cand) <= target_bytes:
                        return cand
                return low_encoded

    if best is not None and len(best) <= max_bytes:
        return best
    raise ValueError(
        f"Image could not be compressed under the {max_bytes // 1024} KB limit."
    )


def process_uploaded_image(raw_bytes: bytes, slot: str) -> tuple[str, bytes]:
    """Validate, transpose, strip metadata, resize, and compress an uploaded image for a slot."""
    slot_key = str(slot or "").strip().lower()
    spec = SLOT_SPECS.get(slot_key)
    if spec is None:
        raise ValueError(f"Unknown media slot: {slot!r}.")

    if not raw_bytes:
        raise ValueError("Uploaded image file is empty.")
    if len(raw_bytes) > RAW_MAX_IMAGE_BYTES:
        raise ValueError(
            f"Image exceeds maximum upload size ({RAW_MAX_IMAGE_BYTES // (1024 * 1024)} MB)."
        )
    if detect_image_mime(raw_bytes) is None:
        raise ValueError(
            "Unsupported image format. Please upload a JPEG, PNG, or WebP image."
        )

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                if (opened.format or "").upper() not in _ALLOWED_PIL_FORMATS:
                    raise ValueError(
                        "Unsupported image format. Please upload a JPEG, PNG, or WebP image."
                    )
                if (
                    opened.width <= 0
                    or opened.height <= 0
                    or (opened.width * opened.height) > MAX_IMAGE_PIXELS
                ):
                    raise ValueError(
                        f"Image dimensions exceed maximum allowed pixel count ({MAX_IMAGE_PIXELS:,})."
                    )
                transposed = ImageOps.exif_transpose(opened)
                if (
                    transposed.width <= 0
                    or transposed.height <= 0
                    or (transposed.width * transposed.height) > MAX_IMAGE_PIXELS
                ):
                    raise ValueError(
                        f"Image dimensions exceed maximum allowed pixel count ({MAX_IMAGE_PIXELS:,})."
                    )
                preserve_alpha = bool(spec["preserve_alpha"])
                clean = _strip_metadata_and_prepare(transposed, preserve_alpha=preserve_alpha)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError(
            f"Image dimensions exceed maximum allowed pixel count ({MAX_IMAGE_PIXELS:,})."
        ) from exc
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValueError("Uploaded file is not a valid JPEG, PNG, or WebP image.") from exc

    resized = _resize_to_max_edge(clean, int(spec["max_edge"]))

    if _webp_supported():
        out_fmt = "WEBP"
        content_type = "image/webp"
    elif bool(spec["preserve_alpha"]) and resized.mode == "RGBA":
        out_fmt = "PNG"
        content_type = "image/png"
    else:
        out_fmt = "JPEG"
        content_type = "image/jpeg"

    output_bytes = _compress_iterative(
        resized,
        fmt=out_fmt,
        target_bytes=int(spec["target_bytes"]),
        max_bytes=int(spec["max_bytes"]),
    )
    return content_type, output_bytes


def get_merchant_media_usage_bytes(conn: sqlite3.Connection, merchant_id: int) -> int:
    """Return total stored image bytes for a merchant across sku_photos and merchant_site_media."""
    mid = int(merchant_id)
    sku_row = conn.execute(
        """
        SELECT COALESCE(SUM(
            CASE WHEN byte_size > 0 THEN byte_size ELSE COALESCE(length(data), 0) END
        ), 0)
        FROM sku_photos
        WHERE merchant_id = ?
        """,
        (mid,),
    ).fetchone()
    site_row = conn.execute(
        """
        SELECT COALESCE(SUM(
            CASE WHEN byte_size > 0 THEN byte_size ELSE COALESCE(length(data), 0) END
        ), 0)
        FROM merchant_site_media
        WHERE merchant_id = ?
        """,
        (mid,),
    ).fetchone()
    sku_total = int(sku_row[0] or 0) if sku_row else 0
    site_total = int(site_row[0] or 0) if site_row else 0
    return sku_total + site_total


def check_merchant_media_quota(
    conn: sqlite3.Connection,
    merchant_id: int,
    incoming_bytes: int,
    replacing_bytes: int = 0,
) -> None:
    """Raise ValueError if adding incoming_bytes (minus replacing_bytes) exceeds merchant quota."""
    current = get_merchant_media_usage_bytes(conn, merchant_id)
    projected = max(0, current - max(0, int(replacing_bytes))) + max(0, int(incoming_bytes))
    if projected > MERCHANT_MEDIA_QUOTA_BYTES:
        limit_mb = MERCHANT_MEDIA_QUOTA_BYTES // (1024 * 1024)
        raise ValueError(
            f"Merchant media storage quota exceeded ({limit_mb} MB limit)."
        )


def build_media_response_headers(etag: str, cache_control: str) -> dict[str, str]:
    """Build hardened HTTP response headers for serving stored image blobs."""
    headers: dict[str, str] = {
        "Cache-Control": str(cache_control),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'",
    }
    cleaned_etag = str(etag or "").strip()
    if cleaned_etag:
        if (cleaned_etag.startswith('"') and cleaned_etag.endswith('"')) or (
            cleaned_etag.startswith('W/"') and cleaned_etag.endswith('"')
        ):
            headers["ETag"] = cleaned_etag
        else:
            headers["ETag"] = f'"{cleaned_etag}"'
    return headers


def _strip_etag_token(value: str) -> str:
    text = value.strip()
    if text.startswith("W/"):
        text = text[2:].strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    return text


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return True if an If-None-Match header matches etag (quoted, W/ weak, list, or '*')."""
    if not if_none_match or not etag:
        return False
    target = _strip_etag_token(etag)
    if not target:
        return False
    for raw_token in if_none_match.split(","):
        token = raw_token.strip()
        if not token:
            continue
        if token == "*":
            return True
        if _strip_etag_token(token) == target:
            return True
    return False
