import io
import os
import random
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from PIL import Image

from shared.db import get_connection, list_migrations, migrate
import shared.media as media


def _make_png_bytes(
    width: int,
    height: int,
    *,
    mode: str = "RGB",
    color=(120, 180, 90),
) -> bytes:
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_ihdr_bomb_png(width: int, height: int) -> bytes:
    """Create a tiny valid-header PNG whose IHDR claims huge width x height."""
    base = bytearray(_make_png_bytes(1, 1))
    # PNG layout: 8-byte signature + 4-byte length + 4-byte 'IHDR' + 13-byte data + 4-byte CRC
    assert base[12:16] == b"IHDR"
    ihdr_data = bytearray(base[16:29])
    struct.pack_into(">II", ihdr_data, 0, width, height)
    base[16:29] = ihdr_data
    crc = zlib.crc32(b"IHDR" + bytes(ihdr_data)) & 0xFFFFFFFF
    struct.pack_into(">I", base, 29, crc)
    return bytes(base)


def _make_noisy_image_bytes(width: int, height: int, *, fmt: str = "PNG") -> bytes:
    rng = random.Random(42)
    raw = rng.randbytes(width * height * 3)
    img = Image.frombytes("RGB", (width, height), raw)
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=95)
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


class MediaProcessingTest(unittest.TestCase):
    def test_detect_image_mime_accepts_only_jpeg_png_webp(self):
        jpg_buf = io.BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(jpg_buf, format="JPEG")
        png_bytes = _make_png_bytes(8, 8)
        webp_buf = io.BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(webp_buf, format="WEBP")

        self.assertEqual(media.detect_image_mime(jpg_buf.getvalue()), "image/jpeg")
        self.assertEqual(media.detect_image_mime(png_bytes), "image/png")
        self.assertEqual(media.detect_image_mime(webp_buf.getvalue()), "image/webp")

        self.assertIsNone(media.detect_image_mime(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"))
        self.assertIsNone(media.detect_image_mime(b"<!DOCTYPE html><html><body>hi</body></html>"))
        self.assertIsNone(media.detect_image_mime(b"GIF89a\x01\x00\x01\x00"))
        self.assertIsNone(media.detect_image_mime(b""))
        self.assertIsNone(media.detect_image_mime(b"plain text bytes"))

    def test_clamp_focal_and_normalize_fit_mode(self):
        self.assertEqual(media.clamp_focal(None), 50.0)
        self.assertEqual(media.clamp_focal(""), 50.0)
        self.assertEqual(media.clamp_focal("bad", default=25.0), 25.0)
        self.assertEqual(media.clamp_focal(True, default=50.0), 50.0)
        self.assertEqual(media.clamp_focal(float("nan"), default=40.0), 40.0)
        self.assertEqual(media.clamp_focal(float("inf"), default=40.0), 40.0)
        self.assertEqual(media.clamp_focal(-12.5), 0.0)
        self.assertEqual(media.clamp_focal(150), 100.0)
        self.assertAlmostEqual(media.clamp_focal("37.5"), 37.5)

        self.assertEqual(media.normalize_fit_mode("contain"), "contain")
        self.assertEqual(media.normalize_fit_mode("  COVER  "), "cover")
        self.assertEqual(media.normalize_fit_mode("fill"), "cover")
        self.assertEqual(media.normalize_fit_mode(None, default="contain"), "contain")
        self.assertEqual(media.normalize_fit_mode("invalid", default="bogus"), "cover")

    def test_exif_and_gps_metadata_stripped(self):
        img = Image.new("RGB", (64, 48), (80, 140, 200))
        exif = img.getexif()
        exif[0x010F] = "SecretCameraMake"
        exif[0x0110] = "SecretCameraModel"
        exif[0x013B] = "FarmerGPSPrivate"
        exif[0x8825] = {1: "N", 3: "W"}  # Real GPSInfo sub-IFD
        buf = io.BytesIO()
        img.save(buf, format="JPEG", exif=exif.tobytes())
        raw_jpeg = buf.getvalue()
        self.assertIn(b"SecretCameraMake", raw_jpeg)
        with Image.open(io.BytesIO(raw_jpeg)) as check_in:
            self.assertEqual(check_in.getexif().get_ifd(0x8825), {1: "N", 3: "W"})

        content_type, out_bytes = media.process_uploaded_image(raw_jpeg, "sku")
        self.assertEqual(content_type, "image/webp")
        self.assertNotIn(b"SecretCameraMake", out_bytes)
        self.assertNotIn(b"SecretCameraModel", out_bytes)
        self.assertNotIn(b"FarmerGPSPrivate", out_bytes)
        with Image.open(io.BytesIO(out_bytes)) as out_img:
            self.assertEqual(len(out_img.getexif()), 0)
            self.assertEqual(out_img.getexif().get_ifd(0x8825), {})

    def test_exif_orientation_transposed_and_cleared(self):
        # 40x20 image with top-left red and rest blue; Orientation=6 rotates 90 deg CW -> 20x40
        # Top-left (0, 0) moves to top-right (19, 0).
        img = Image.new("RGB", (40, 20), (0, 0, 255))
        for x in range(10):
            for y in range(10):
                img.putpixel((x, y), (255, 0, 0))
        exif = img.getexif()
        exif[0x0112] = 6  # Rotate 90 CW
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=95, exif=exif.tobytes())

        content_type, out_bytes = media.process_uploaded_image(buf.getvalue(), "sku")
        self.assertEqual(content_type, "image/webp")
        with Image.open(io.BytesIO(out_bytes)) as out_img:
            self.assertEqual(out_img.size, (20, 40))
            self.assertEqual(len(out_img.getexif()), 0)
            rgb = out_img.convert("RGB")
            tr_r, _tr_g, tr_b = rgb.getpixel((17, 2))
            bl_r, _bl_g, bl_b = rgb.getpixel((2, 37))
            self.assertGreater(tr_r, 180)
            self.assertLess(tr_b, 80)
            self.assertLess(bl_r, 80)
            self.assertGreater(bl_b, 180)

    def test_transparent_logo_preserves_alpha_while_sku_flattens_to_white(self):
        img = Image.new("RGBA", (60, 60), (0, 0, 0, 0))
        for x in range(20, 40):
            for y in range(20, 40):
                img.putpixel((x, y), (20, 120, 40, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw_png = buf.getvalue()

        logo_ct, logo_bytes = media.process_uploaded_image(raw_png, "logo")
        self.assertEqual(logo_ct, "image/webp")
        with Image.open(io.BytesIO(logo_bytes)) as logo_out:
            self.assertEqual(logo_out.mode, "RGBA")
            self.assertEqual(logo_out.getpixel((2, 2))[3], 0)
            self.assertGreater(logo_out.getpixel((30, 30))[3], 240)

        sku_ct, sku_bytes = media.process_uploaded_image(raw_png, "sku")
        self.assertEqual(sku_ct, "image/webp")
        with Image.open(io.BytesIO(sku_bytes)) as sku_out:
            self.assertEqual(sku_out.mode, "RGB")
            r, g, b = sku_out.getpixel((2, 2))
            self.assertGreaterEqual(r, 245)
            self.assertGreaterEqual(g, 245)
            self.assertGreaterEqual(b, 245)

        # Palette PNG with transparency index
        pal_img = Image.new("P", (40, 40), 0)
        pal_img.putpalette([0, 0, 0, 200, 30, 30] + [0, 0, 0] * 254)
        for x in range(10, 30):
            for y in range(10, 30):
                pal_img.putpixel((x, y), 1)
        pal_buf = io.BytesIO()
        pal_img.save(pal_buf, format="PNG", transparency=0)
        pal_raw = pal_buf.getvalue()

        pal_logo_ct, pal_logo_bytes = media.process_uploaded_image(pal_raw, "logo")
        self.assertEqual(pal_logo_ct, "image/webp")
        with Image.open(io.BytesIO(pal_logo_bytes)) as pal_logo_out:
            self.assertEqual(pal_logo_out.mode, "RGBA")
            self.assertEqual(pal_logo_out.getpixel((2, 2))[3], 0)

        pal_sku_ct, pal_sku_bytes = media.process_uploaded_image(pal_raw, "sku")
        self.assertEqual(pal_sku_ct, "image/webp")
        with Image.open(io.BytesIO(pal_sku_bytes)) as pal_sku_out:
            self.assertEqual(pal_sku_out.mode, "RGB")
            pr, pg, pb = pal_sku_out.getpixel((2, 2))
            self.assertGreaterEqual(pr, 245)
            self.assertGreaterEqual(pg, 245)
            self.assertGreaterEqual(pb, 245)

    def test_webp_unavailable_fallback_uses_png_for_alpha_logo_and_jpeg_for_opaque(self):
        alpha_png = _make_png_bytes(40, 40, mode="RGBA", color=(0, 0, 0, 0))
        opaque_png = _make_png_bytes(40, 40, mode="RGB", color=(100, 120, 140))

        with patch.object(media, "_webp_supported", return_value=False):
            logo_ct, logo_bytes = media.process_uploaded_image(alpha_png, "logo")
            sku_ct, sku_bytes = media.process_uploaded_image(opaque_png, "sku")

        self.assertEqual(logo_ct, "image/png")
        self.assertEqual(media.detect_image_mime(logo_bytes), "image/png")
        self.assertEqual(sku_ct, "image/jpeg")
        self.assertEqual(media.detect_image_mime(sku_bytes), "image/jpeg")

    def test_iterative_compression_hits_slot_edge_and_target_bytes(self):
        noisy = _make_noisy_image_bytes(1600, 1200, fmt="PNG")
        self.assertGreater(len(noisy), media.SLOT_SPECS["sku"]["target_bytes"])

        ct, out_bytes = media.process_uploaded_image(noisy, "sku")
        self.assertEqual(ct, "image/webp")
        self.assertLessEqual(len(out_bytes), media.SLOT_SPECS["sku"]["target_bytes"])
        with Image.open(io.BytesIO(out_bytes)) as out_img:
            self.assertLessEqual(max(out_img.size), media.SLOT_SPECS["sku"]["max_edge"])

        logo_ct, logo_bytes = media.process_uploaded_image(noisy, "logo")
        self.assertEqual(logo_ct, "image/webp")
        self.assertLessEqual(len(logo_bytes), media.SLOT_SPECS["logo"]["target_bytes"])
        with Image.open(io.BytesIO(logo_bytes)) as logo_img:
            self.assertLessEqual(max(logo_img.size), media.SLOT_SPECS["logo"]["max_edge"])

    def test_rejects_oversized_empty_invalid_slot_and_non_images(self):
        oversized = b"\xff\xd8\xff" + (b"\x00" * media.RAW_MAX_IMAGE_BYTES)
        with self.assertRaises(ValueError):
            media.process_uploaded_image(oversized, "sku")

        with self.assertRaises(ValueError):
            media.process_uploaded_image(b"", "sku")

        with self.assertRaises(ValueError):
            media.process_uploaded_image(_make_png_bytes(10, 10), "unknown_slot")

        for payload in (
            b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            b"<html><body><h1>Not an image</h1></body></html>",
            b"GIF89a\x01\x00\x01\x00\x00\xff\x00,",
            b"\xff\xd8\xff\xe0corrupted-jpeg-payload",
        ):
            with self.assertRaises(ValueError):
                media.process_uploaded_image(payload, "sku")

    def test_decompression_bomb_guard_rejects_over_pixel_limit(self):
        # 8000 x 6000 = 48,000,000 pixels (between 1x and 2x MAX_IMAGE_PIXELS)
        mid_bomb = _make_ihdr_bomb_png(8000, 6000)
        with self.assertRaises(ValueError):
            media.process_uploaded_image(mid_bomb, "hero")

        # 10000 x 10000 = 100,000,000 pixels (> 2x MAX_IMAGE_PIXELS)
        huge_bomb = _make_ihdr_bomb_png(10000, 10000)
        with self.assertRaises(ValueError):
            media.process_uploaded_image(huge_bomb, "hero")

    def test_media_response_headers_and_etag_matches(self):
        headers = media.build_media_response_headers("abc123", "public, max-age=300")
        self.assertEqual(headers["Cache-Control"], "public, max-age=300")
        self.assertEqual(headers["ETag"], '"abc123"')
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'")

        quoted_headers = media.build_media_response_headers('"v2"', "private, no-cache")
        self.assertEqual(quoted_headers["ETag"], '"v2"')

        no_etag_headers = media.build_media_response_headers("", "private, no-cache")
        self.assertNotIn("ETag", no_etag_headers)

        self.assertTrue(media.etag_matches('"abc123"', '"abc123"'))
        self.assertTrue(media.etag_matches('"abc123"', "abc123"))
        self.assertTrue(media.etag_matches('W/"abc123"', '"abc123"'))
        self.assertTrue(media.etag_matches('"abc123"', 'W/"abc123"'))
        self.assertTrue(media.etag_matches('"other", W/"abc123", "third"', '"abc123"'))
        self.assertTrue(media.etag_matches("*", '"abc123"'))
        self.assertFalse(media.etag_matches('"other"', '"abc123"'))
        self.assertFalse(media.etag_matches(None, '"abc123"'))
        self.assertFalse(media.etag_matches("", '"abc123"'))
        self.assertFalse(media.etag_matches('"abc123"', ""))

    def test_merchant_media_quota_enforcement_and_replacement(self):
        tmp = tempfile.TemporaryDirectory()
        prev_db = os.environ.get("FARM_DB_PATH")
        os.environ["FARM_DB_PATH"] = os.path.join(tmp.name, "quota.db")
        try:
            migrate()
            conn = get_connection()
            try:
                now = "2026-12-26T00:00:00"
                conn.execute(
                    "INSERT INTO merchants (id, name, created_at) VALUES (1, 'Oak Farm', ?)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO merchants (id, name, created_at) VALUES (2, 'Pine Farm', ?)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO skus (id, merchant_id, zettle_product_uuid, name, updated_at)"
                    " VALUES (10, 1, 'prod-10', 'Eggs', ?)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO skus (id, merchant_id, zettle_product_uuid, name, updated_at)"
                    " VALUES (20, 2, 'prod-20', 'Milk', ?)",
                    (now,),
                )
                # Populate sku_photos with byte_size = 30 MB and merchant_site_media with byte_size = 0 (fallback length(data))
                conn.execute(
                    "INSERT INTO sku_photos (sku_id, merchant_id, content_type, data, updated_at, byte_size)"
                    " VALUES (10, 1, 'image/webp', ?, ?, ?)",
                    (b"x" * 100, now, 30 * 1024 * 1024),
                )
                conn.execute(
                    "INSERT INTO merchant_site_media (merchant_id, slot, content_type, data, version, updated_at, byte_size)"
                    " VALUES (1, 'hero', 'image/webp', ?, 'v1', ?, 0)",
                    (b"y" * 1024, now),
                )
                # Other merchant's large usage must not affect merchant 1
                conn.execute(
                    "INSERT INTO sku_photos (sku_id, merchant_id, content_type, data, updated_at, byte_size)"
                    " VALUES (20, 2, 'image/webp', ?, ?, ?)",
                    (b"z" * 100, now, 49 * 1024 * 1024),
                )
                conn.commit()

                expected_usage = 30 * 1024 * 1024 + 1024
                self.assertEqual(media.get_merchant_media_usage_bytes(conn, 1), expected_usage)

                remaining = media.MERCHANT_MEDIA_QUOTA_BYTES - expected_usage
                # Exactly at quota succeeds
                media.check_merchant_media_quota(conn, 1, remaining)
                # One byte over fails
                with self.assertRaises(ValueError):
                    media.check_merchant_media_quota(conn, 1, remaining + 1)
                # Replacing existing 2048 bytes makes remaining + 2048 fit
                media.check_merchant_media_quota(conn, 1, remaining + 2048, replacing_bytes=2048)
            finally:
                conn.close()
        finally:
            if prev_db is None:
                os.environ.pop("FARM_DB_PATH", None)
            else:
                os.environ["FARM_DB_PATH"] = prev_db
            tmp.cleanup()

    def test_migration_0026_idempotent_and_backfills_byte_size(self):
        tmp = tempfile.TemporaryDirectory()
        prev_db = os.environ.get("FARM_DB_PATH")
        os.environ["FARM_DB_PATH"] = os.path.join(tmp.name, "mig26.db")
        try:
            migrations = list_migrations()
            conn = get_connection(isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations ("
                    " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
                )
                # Apply migrations 1..25 only
                for version, name, mod in migrations:
                    if version >= 26:
                        continue
                    conn.execute("BEGIN IMMEDIATE")
                    mod.upgrade(conn)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                        (version, name, "2026-12-26T00:00:00"),
                    )
                    conn.execute("COMMIT")

                # Seed pre-0026 rows in sku_photos and merchant_site_media
                now = "2026-12-26T00:00:00"
                conn.execute("INSERT INTO merchants (id, name, created_at) VALUES (1, 'Valley Farm', ?)", (now,))
                conn.execute(
                    "INSERT INTO skus (id, merchant_id, zettle_product_uuid, name, updated_at)"
                    " VALUES (101, 1, 'prod-101', 'Honey', ?)",
                    (now,),
                )
                sku_blob = b"a" * 4321
                site_blob = b"b" * 9876
                conn.execute(
                    "INSERT INTO sku_photos (sku_id, merchant_id, content_type, data, updated_at)"
                    " VALUES (101, 1, 'image/jpeg', ?, ?)",
                    (sku_blob, now),
                )
                conn.execute(
                    "INSERT INTO merchant_site_media (merchant_id, slot, content_type, data, version, updated_at)"
                    " VALUES (1, 'hero', 'image/png', ?, 'v1', ?)",
                    (site_blob, now),
                )
            finally:
                conn.close()

            applied = migrate()
            self.assertIn(26, applied)

            conn2 = get_connection()
            try:
                sku_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(sku_photos)").fetchall()}
                self.assertTrue(
                    {"focal_x", "focal_y", "fit_mode", "local_override", "source_url", "byte_size"}.issubset(sku_cols)
                )
                site_cols = {r["name"] for r in conn2.execute("PRAGMA table_info(merchant_site_media)").fetchall()}
                self.assertTrue(
                    {"focal_x", "focal_y", "fit_mode", "alt_text", "byte_size"}.issubset(site_cols)
                )

                sku_row = conn2.execute(
                    "SELECT focal_x, focal_y, fit_mode, local_override, source_url, byte_size"
                    " FROM sku_photos WHERE sku_id = 101"
                ).fetchone()
                self.assertEqual(sku_row["focal_x"], 50.0)
                self.assertEqual(sku_row["focal_y"], 50.0)
                self.assertEqual(sku_row["fit_mode"], "cover")
                self.assertEqual(sku_row["local_override"], 1)
                self.assertEqual(sku_row["source_url"], "")
                self.assertEqual(sku_row["byte_size"], len(sku_blob))

                site_row = conn2.execute(
                    "SELECT focal_x, focal_y, fit_mode, alt_text, byte_size"
                    " FROM merchant_site_media WHERE merchant_id = 1"
                ).fetchone()
                self.assertEqual(site_row["focal_x"], 50.0)
                self.assertEqual(site_row["focal_y"], 50.0)
                self.assertEqual(site_row["fit_mode"], "cover")
                self.assertEqual(site_row["alt_text"], "")
                self.assertEqual(site_row["byte_size"], len(site_blob))

                # Re-running migration 0026 upgrade directly must be idempotent
                mod26 = dict((v, m) for v, _, m in migrations)[26]
                mod26.upgrade(conn2)
                conn2.commit()
                sku_row_after = conn2.execute(
                    "SELECT byte_size FROM sku_photos WHERE sku_id = 101"
                ).fetchone()
                self.assertEqual(sku_row_after["byte_size"], len(sku_blob))
            finally:
                conn2.close()
        finally:
            if prev_db is None:
                os.environ.pop("FARM_DB_PATH", None)
            else:
                os.environ["FARM_DB_PATH"] = prev_db
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
