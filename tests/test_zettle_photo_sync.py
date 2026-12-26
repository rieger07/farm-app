"""Tests for SSRF-safe Zettle image download and SKU photo sync."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from unittest import mock

import httpx
from PIL import Image

from inventory import sync, zettle
from inventory.db import get_connection, init_inventory_db
from inventory.merchants import create_merchant
from inventory.stock import list_stock
from shared.auth import create_user
from shared.media import MERCHANT_MEDIA_QUOTA_BYTES, RAW_MAX_IMAGE_BYTES


def _make_jpeg_bytes(
    width: int = 320,
    height: int = 240,
    color: tuple[int, int, int] = (40, 140, 80),
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    exif = Image.Exif()
    exif[271] = "CameraMaker"  # Make tag; should be stripped by Pillow pipeline
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90, exif=exif)
    return buf.getvalue()


def _make_png_bytes(
    width: int = 200,
    height: int = 200,
    color: tuple[int, int, int] = (180, 90, 30),
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class ZettleImageUrlSecurityTest(unittest.TestCase):
    def test_allowed_zettle_domains(self):
        valid_urls = [
            "https://image.izettle.com/productimage/o/abc123.jpg",
            "https://cdn.zettle.com/assets/photo.png",
            "https://izettle.com/img.webp",
            "https://zettle.com/img.jpg",
            "https://IMAGE.IZETTLE.COM./productimage/o/upper.jpg",
            "https://sub.cdn.izettle.com:443/path/to/image.jpg?w=800",
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                self.assertTrue(zettle.is_allowed_zettle_image_url(url))

    def test_disallowed_urls_rejected(self):
        invalid_urls = [
            "",
            "http://image.izettle.com/productimage/o/abc.jpg",
            "file:///etc/passwd",
            "ftp://image.izettle.com/abc.jpg",
            "https://evil.com/image.jpg",
            "https://izettle.com.evil.com/image.jpg",
            "https://zettle.com.evil.com/image.jpg",
            "https://notizettle.com/image.jpg",
            "https://127.0.0.1/image.jpg",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/image.jpg",
            "https://user:pass@image.izettle.com/image.jpg",
            "https://user@image.izettle.com/image.jpg",
            "https://@image.izettle.com/image.jpg",
            "https://image.izettle.com:8443/image.jpg",
            "https://image.izettle.com../image.jpg",
            "https://evil.com\\@image.izettle.com/image.jpg",
            "https://image.izettle.com/img.jpg\r\nX-Injected: 1",
            " https://image.izettle.com/img.jpg ",
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                self.assertFalse(zettle.is_allowed_zettle_image_url(url))
        self.assertFalse(zettle.is_allowed_zettle_image_url(None))  # type: ignore[arg-type]

    def test_download_blocks_disallowed_url_without_request(self):
        called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, content=b"should-not-run")

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(ValueError):
                zettle.download_zettle_image("https://evil.com/img.jpg", http=client)
        self.assertFalse(called)

    def test_download_follows_allowed_redirects_and_blocks_disallowed_redirect(self):
        img_bytes = _make_jpeg_bytes()
        visited: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            visited.append(url)
            if url == "https://image.izettle.com/hop1":
                return httpx.Response(
                    302, headers={"Location": "https://cdn.zettle.com/hop2"}
                )
            if url == "https://cdn.zettle.com/hop2":
                return httpx.Response(
                    302, headers={"Location": "/final/photo.jpg"}
                )
            if url == "https://cdn.zettle.com/final/photo.jpg":
                return httpx.Response(200, content=img_bytes)
            if url == "https://image.izettle.com/open-redirect":
                return httpx.Response(
                    302, headers={"Location": "https://evil.com/stolen"}
                )
            if url == "https://image.izettle.com/http-downgrade":
                return httpx.Response(
                    302, headers={"Location": "http://image.izettle.com/plain"}
                )
            if url.startswith("https://image.izettle.com/loop"):
                hop_num = int(url.rsplit("/", 1)[-1].replace("loop", ""))
                return httpx.Response(
                    302,
                    headers={"Location": f"https://image.izettle.com/loop{hop_num + 1}"},
                )
            return httpx.Response(404)

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            got = zettle.download_zettle_image(
                "https://image.izettle.com/hop1", http=client
            )
            self.assertEqual(got, img_bytes)

            with self.assertRaises(ValueError):
                zettle.download_zettle_image(
                    "https://image.izettle.com/open-redirect", http=client
                )
            self.assertNotIn("https://evil.com/stolen", visited)

            with self.assertRaises(ValueError):
                zettle.download_zettle_image(
                    "https://image.izettle.com/http-downgrade", http=client
                )
            self.assertNotIn("http://image.izettle.com/plain", visited)

            with self.assertRaises(ValueError):
                zettle.download_zettle_image(
                    "https://image.izettle.com/loop0", http=client
                )

    def test_download_rejects_non_200_and_oversized_payload(self):
        class OversizedStream(httpx.SyncByteStream):
            def __iter__(self):
                chunk = b"\xff" * (1024 * 1024)
                for _ in range((RAW_MAX_IMAGE_BYTES // len(chunk)) + 2):
                    yield chunk

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/missing.jpg"):
                return httpx.Response(404)
            if url.endswith("/huge-header.jpg"):
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(RAW_MAX_IMAGE_BYTES + 10)},
                    content=b"small",
                )
            if url.endswith("/huge-stream.jpg"):
                return httpx.Response(200, stream=OversizedStream())
            return httpx.Response(500)

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(zettle.ZettleError):
                zettle.download_zettle_image(
                    "https://image.izettle.com/missing.jpg", http=client
                )
            with self.assertRaises(ValueError):
                zettle.download_zettle_image(
                    "https://image.izettle.com/huge-header.jpg", http=client
                )
            with self.assertRaises(ValueError):
                zettle.download_zettle_image(
                    "https://image.izettle.com/huge-stream.jpg", http=client
                )

    def test_extract_zettle_image_url_precedence_and_lookup_keys(self):
        product = {
            "uuid": "p1",
            "presentation": {
                "imageUrl": "https://image.izettle.com/productimage/o/prod.jpg"
            },
            "imageLookupKeys": ["fallback_key.jpg"],
        }
        variant_with_img = {
            "uuid": "v1",
            "presentation": {
                "imageUrl": "https://image.izettle.com/productimage/o/var.jpg"
            },
        }
        self.assertEqual(
            sync.extract_zettle_image_url(product, variant_with_img),
            "https://image.izettle.com/productimage/o/var.jpg",
        )
        self.assertEqual(
            sync.extract_zettle_image_url(product, {"uuid": "v2"}),
            "https://image.izettle.com/productimage/o/prod.jpg",
        )
        lookup_only = {
            "uuid": "p2",
            "imageLookupKeys": ["../traversal", "bad/slash", "good_Key-01.png"],
        }
        self.assertEqual(
            sync.extract_zettle_image_url(lookup_only, {"uuid": "v3"}),
            "https://image.izettle.com/productimage/o/good_Key-01.png",
        )
        bad_only = {
            "uuid": "p3",
            "presentation": {"imageUrl": "https://evil.com/pwn.jpg"},
            "imageLookupKeys": ["../etc/passwd", "a?b=c"],
        }
        self.assertIsNone(sync.extract_zettle_image_url(bad_only, {"uuid": "v4"}))


class FakeZettleWithPhotos:
    def __init__(self, catalog: list[dict], images: dict[str, bytes | int]):
        self.catalog = catalog
        self.images = images
        self.image_requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(zettle.PRODUCTS_URL):
            return httpx.Response(200, json=self.catalog)
        if url.startswith(zettle.PURCHASES_URL):
            return httpx.Response(200, json={"purchases": [], "lastPurchaseHash": ""})
        if url in self.images:
            self.image_requests.append(url)
            val = self.images[url]
            if isinstance(val, int):
                return httpx.Response(val)
            return httpx.Response(200, content=val)
        return httpx.Response(404)


class ZettlePhotoSyncTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        os.environ["FARM_DB_PATH"] = os.path.join(self._dir.name, "photos.db")
        os.environ["ZETTLE_CLIENT_ID"] = "cid"
        os.environ["ZETTLE_CLIENT_SECRET"] = "secret"
        init_inventory_db()
        uid = create_user("photo-user", "password123", "Photo User")["id"]
        self.mid = create_merchant("Photo Farm", uid)
        sync.save_connection(
            self.mid,
            {"access_token": "tok-0", "refresh_token": "ref-0", "expires_in": 7200},
        )
        self.jpeg = _make_jpeg_bytes(400, 300, (50, 130, 60))
        self.png = _make_png_bytes(300, 300, (190, 80, 40))

    def tearDown(self):
        self._dir.cleanup()

    def _get_sku_photo_row(self, sku_id: int):
        conn = get_connection()
        try:
            return conn.execute(
                "SELECT sp.*, s.photo_version FROM sku_photos sp"
                " JOIN skus s ON s.id = sp.sku_id WHERE sp.sku_id = ?",
                (sku_id,),
            ).fetchone()
        finally:
            conn.close()

    def test_sync_catalog_auto_imports_missing_photos_and_skips_existing_or_override(self):
        url_var = "https://image.izettle.com/productimage/o/honey-var.jpg"
        url_lookup_key = "egg_carton-12.png"
        url_lookup = f"https://image.izettle.com/productimage/o/{url_lookup_key}"

        catalog = [
            {
                "uuid": "p1",
                "name": "Clover Honey",
                "category": {"name": "Honey"},
                "presentation": {
                    "imageUrl": "https://image.izettle.com/productimage/o/honey-prod.jpg"
                },
                "variants": [
                    {
                        "uuid": "v1",
                        "name": "Jar",
                        "sku": "H-1",
                        "price": {"amount": 900, "currencyId": "USD"},
                        "presentation": {"imageUrl": url_var},
                    }
                ],
            },
            {
                "uuid": "p2",
                "name": "Pasture Eggs",
                "category": {"name": "Eggs"},
                "imageLookupKeys": [url_lookup_key],
                "variants": [
                    {
                        "uuid": "v2",
                        "name": "Dozen",
                        "sku": "E-12",
                        "price": {"amount": 700, "currencyId": "USD"},
                    }
                ],
            },
        ]
        fake = FakeZettleWithPhotos(
            catalog,
            {url_var: self.jpeg, url_lookup: self.png},
        )
        with httpx.Client(transport=httpx.MockTransport(fake)) as http:
            api = zettle.ZettleClient("tok-0", http)
            count = sync.sync_catalog(self.mid, api)
            self.assertEqual(count, 2)
            self.assertEqual(len(fake.image_requests), 2)

            skus = {r["sku_code"]: r for r in list_stock(self.mid)}
            p1_photo = self._get_sku_photo_row(skus["H-1"]["id"])
            p2_photo = self._get_sku_photo_row(skus["E-12"]["id"])
            self.assertIsNotNone(p1_photo)
            self.assertIsNotNone(p2_photo)
            self.assertEqual(p1_photo["content_type"], "image/webp")
            self.assertEqual(p1_photo["local_override"], 0)
            self.assertEqual(p1_photo["focal_x"], 50.0)
            self.assertEqual(p1_photo["focal_y"], 50.0)
            self.assertEqual(p1_photo["fit_mode"], "cover")
            self.assertEqual(p1_photo["source_url"], url_var)
            self.assertEqual(p1_photo["byte_size"], len(p1_photo["data"]))
            self.assertTrue(p1_photo["photo_version"])
            self.assertEqual(p2_photo["source_url"], url_lookup)
            self.assertEqual(p2_photo["local_override"], 0)

            # Verify EXIF stripped on stored image
            with Image.open(io.BytesIO(p1_photo["data"])) as stored_img:
                self.assertEqual(stored_img.format, "WEBP")
                self.assertEqual(len(stored_img.getexif()), 0)

            # Second sync_catalog must NOT re-download existing photos even if URL changes
            new_url = "https://image.izettle.com/productimage/o/honey-var-v2.jpg"
            fake.catalog[0]["variants"][0]["presentation"]["imageUrl"] = new_url
            fake.images[new_url] = self.png
            fake.image_requests.clear()

            # Mark E-12 as local_override = 1 with custom bytes
            conn = get_connection()
            try:
                conn.execute(
                    "UPDATE sku_photos SET local_override = 1, source_url = '', data = ?"
                    " WHERE sku_id = ?",
                    (b"CUSTOM-LOCAL-PHOTO", skus["E-12"]["id"]),
                )
                conn.commit()
            finally:
                conn.close()

            sync.sync_catalog(self.mid, api)
            self.assertEqual(fake.image_requests, [])
            self.assertEqual(
                self._get_sku_photo_row(skus["E-12"]["id"])["data"],
                b"CUSTOM-LOCAL-PHOTO",
            )

    def test_sync_catalog_respects_budget_and_survives_fetch_and_quota_errors(self):
        catalog = []
        images: dict[str, bytes | int] = {}
        for i in range(5):
            url = f"https://image.izettle.com/productimage/o/item-{i}.jpg"
            catalog.append(
                {
                    "uuid": f"p-{i}",
                    "name": f"Item {i}",
                    "variants": [
                        {
                            "uuid": f"v-{i}",
                            "name": "",
                            "sku": f"SKU-{i}",
                            "price": {"amount": 500, "currencyId": "USD"},
                            "presentation": {"imageUrl": url},
                        }
                    ],
                }
            )
            images[url] = 500 if i == 0 else self.jpeg

        fake = FakeZettleWithPhotos(catalog, images)
        with httpx.Client(transport=httpx.MockTransport(fake)) as http:
            api = zettle.ZettleClient("tok-0", http)
            # Budget max_photo_downloads=3: item-0 fails (500), item-1 & item-2 succeed, item-3 & item-4 wait.
            count = sync.sync_catalog(
                self.mid, api, max_photo_downloads=3, photo_time_budget_s=10.0
            )
            self.assertEqual(count, 5)
            self.assertEqual(len(fake.image_requests), 3)

            conn = get_connection()
            try:
                stored_count = conn.execute(
                    "SELECT COUNT(*) FROM sku_photos WHERE merchant_id = ?",
                    (self.mid,),
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(stored_count, 2)

            # Time budget exhausted immediately -> 0 additional downloads
            fake.image_requests.clear()
            with mock.patch("inventory.sync.time.monotonic", side_effect=[100.0, 105.0]):
                sync.sync_catalog(
                    self.mid, api, max_photo_downloads=10, photo_time_budget_s=1.0
                )
            self.assertEqual(fake.image_requests, [])

            # Quota exceeded must not crash sync_catalog
            conn = get_connection()
            try:
                conn.execute(
                    "UPDATE sku_photos SET byte_size = ? WHERE merchant_id = ?",
                    (MERCHANT_MEDIA_QUOTA_BYTES, self.mid),
                )
                conn.commit()
            finally:
                conn.close()
            count_after_quota = sync.sync_catalog(
                self.mid, api, max_photo_downloads=2, photo_time_budget_s=10.0
            )
            self.assertEqual(count_after_quota, 5)

    def test_sync_missing_zettle_photos_counts_stale_refresh_and_preserves_override(self):
        u_missing = "https://image.izettle.com/productimage/o/missing.jpg"
        u_override = "https://image.izettle.com/productimage/o/override.jpg"
        u_stale_old = "https://image.izettle.com/productimage/o/stale-old.jpg"
        u_stale_new = "https://image.izettle.com/productimage/o/stale-new.jpg"
        u_uptodate = "https://image.izettle.com/productimage/o/uptodate.jpg"
        u_broken = "https://image.izettle.com/productimage/o/broken.jpg"
        u_extra = "https://image.izettle.com/productimage/o/extra.jpg"

        catalog = [
            {
                "uuid": "p-missing",
                "name": "Missing",
                "variants": [
                    {
                        "uuid": "v1",
                        "sku": "S-MISS",
                        "price": {"amount": 500, "currencyId": "USD"},
                        "presentation": {"imageUrl": u_missing},
                    }
                ],
            },
            {
                "uuid": "p-override",
                "name": "Override",
                "variants": [
                    {
                        "uuid": "v2",
                        "sku": "S-OVR",
                        "price": {"amount": 500, "currencyId": "USD"},
                        "presentation": {"imageUrl": u_override},
                    }
                ],
            },
            {
                "uuid": "p-stale",
                "name": "Stale",
                "variants": [
                    {
                        "uuid": "v3",
                        "sku": "S-STALE",
                        "price": {"amount": 500, "currencyId": "USD"},
                        "presentation": {"imageUrl": u_stale_new},
                    }
                ],
            },
            {
                "uuid": "p-uptodate",
                "name": "UpToDate",
                "variants": [
                    {
                        "uuid": "v4",
                        "sku": "S-OK",
                        "price": {"amount": 500, "currencyId": "USD"},
                        "presentation": {"imageUrl": u_uptodate},
                    }
                ],
            },
            {
                "uuid": "p-broken",
                "name": "Broken",
                "variants": [
                    {
                        "uuid": "v5",
                        "sku": "S-FAIL",
                        "price": {"amount": 500, "currencyId": "USD"},
                        "presentation": {"imageUrl": u_broken},
                    }
                ],
            },
            {
                "uuid": "p-extra",
                "name": "Extra",
                "variants": [
                    {
                        "uuid": "v6",
                        "sku": "S-EXTRA",
                        "price": {"amount": 500, "currencyId": "USD"},
                        "presentation": {"imageUrl": u_extra},
                    }
                ],
            },
            {
                "uuid": "p-nophoto",
                "name": "NoPhoto",
                "variants": [
                    {
                        "uuid": "v7",
                        "sku": "S-NONE",
                        "price": {"amount": 500, "currencyId": "USD"},
                    }
                ],
            },
        ]
        images: dict[str, bytes | int] = {
            u_missing: self.jpeg,
            u_override: self.png,
            u_stale_new: self.png,
            u_uptodate: self.jpeg,
            u_broken: 404,
            u_extra: self.jpeg,
        }
        fake = FakeZettleWithPhotos(catalog, images)
        with httpx.Client(transport=httpx.MockTransport(fake)) as http:
            # First create SKUs without auto-downloading photos
            api = zettle.ZettleClient("tok-0", http)
            sync.sync_catalog(self.mid, api, max_photo_downloads=0)
            skus = {r["sku_code"]: r for r in list_stock(self.mid)}

            # Seed existing photo states
            conn = get_connection()
            try:
                # Local override: must never be overwritten
                conn.execute(
                    "INSERT INTO sku_photos"
                    " (sku_id, merchant_id, content_type, data, updated_at,"
                    "  focal_x, focal_y, fit_mode, local_override, source_url, byte_size)"
                    " VALUES (?, ?, 'image/webp', ?, '2026-01-01T00:00:00',"
                    "  25, 75, 'contain', 1, '', ?)",
                    (skus["S-OVR"]["id"], self.mid, b"KEEP-ME", len(b"KEEP-ME")),
                )
                conn.execute(
                    "UPDATE skus SET photo_version = 'ovr12345' WHERE id = ?",
                    (skus["S-OVR"]["id"],),
                )
                # Stale synced photo (local_override=0, older source_url)
                conn.execute(
                    "INSERT INTO sku_photos"
                    " (sku_id, merchant_id, content_type, data, updated_at,"
                    "  focal_x, focal_y, fit_mode, local_override, source_url, byte_size)"
                    " VALUES (?, ?, 'image/webp', ?, '2026-01-01T00:00:00',"
                    "  50, 50, 'cover', 0, ?, ?)",
                    (skus["S-STALE"]["id"], self.mid, b"OLD-BYTES", u_stale_old, 9),
                )
                # Already up-to-date synced photo (local_override=0, same source_url, non-empty)
                conn.execute(
                    "INSERT INTO sku_photos"
                    " (sku_id, merchant_id, content_type, data, updated_at,"
                    "  focal_x, focal_y, fit_mode, local_override, source_url, byte_size)"
                    " VALUES (?, ?, 'image/webp', ?, '2026-01-01T00:00:00',"
                    "  50, 50, 'cover', 0, ?, ?)",
                    (skus["S-OK"]["id"], self.mid, b"CURRENT", u_uptodate, 7),
                )
                conn.commit()
            finally:
                conn.close()

            # Candidates in SKU order: S-MISS, S-STALE, S-FAIL, S-EXTRA (4 total).
            # Skipped: S-OVR, S-OK, S-NONE (3 total).
            # With max_downloads=3: S-MISS (imported), S-STALE (imported), S-FAIL (failed), S-EXTRA (remaining).
            res = sync.sync_missing_zettle_photos(
                self.mid, max_downloads=3, time_budget_s=20.0, http=http
            )
            self.assertEqual(
                res,
                {"imported": 2, "skipped": 3, "failed": 1, "remaining": 1},
            )

            # Verify local_override row untouched
            ovr = self._get_sku_photo_row(skus["S-OVR"]["id"])
            self.assertEqual(ovr["data"], b"KEEP-ME")
            self.assertEqual(ovr["local_override"], 1)
            self.assertEqual(ovr["focal_x"], 25.0)
            self.assertEqual(ovr["focal_y"], 75.0)
            self.assertEqual(ovr["fit_mode"], "contain")
            self.assertEqual(ovr["photo_version"], "ovr12345")

            # Verify stale row refreshed
            stale = self._get_sku_photo_row(skus["S-STALE"]["id"])
            self.assertEqual(stale["source_url"], u_stale_new)
            self.assertEqual(stale["local_override"], 0)
            self.assertEqual(stale["content_type"], "image/webp")
            self.assertNotEqual(stale["data"], b"OLD-BYTES")

            # Verify missing row imported
            miss = self._get_sku_photo_row(skus["S-MISS"]["id"])
            self.assertIsNotNone(miss)
            self.assertEqual(miss["source_url"], u_missing)
            self.assertEqual(miss["local_override"], 0)

            # Second pass picks up S-EXTRA (and retries S-FAIL)
            res2 = sync.sync_missing_zettle_photos(
                self.mid, max_downloads=10, time_budget_s=20.0, http=http
            )
            self.assertEqual(
                res2,
                {"imported": 1, "skipped": 5, "failed": 1, "remaining": 0},
            )
            extra = self._get_sku_photo_row(skus["S-EXTRA"]["id"])
            self.assertIsNotNone(extra)
            self.assertEqual(extra["source_url"], u_extra)

            # Empty data with local_override=0 is repaired by manual re-sync
            conn = get_connection()
            try:
                conn.execute(
                    "UPDATE sku_photos SET data = X'', byte_size = 0 WHERE sku_id = ?",
                    (skus["S-EXTRA"]["id"],),
                )
                conn.commit()
            finally:
                conn.close()

            res3 = sync.sync_missing_zettle_photos(
                self.mid, max_downloads=10, time_budget_s=20.0, http=http
            )
            self.assertEqual(
                res3,
                {"imported": 1, "skipped": 5, "failed": 1, "remaining": 0},
            )
            repaired = self._get_sku_photo_row(skus["S-EXTRA"]["id"])
            self.assertGreater(len(repaired["data"]), 0)
            self.assertEqual(repaired["byte_size"], len(repaired["data"]))

    def test_sync_works_with_patched_download_zettle_image_signature(self):
        url = "https://image.izettle.com/productimage/o/patched.jpg"
        catalog = [
            {
                "uuid": "p-patch",
                "name": "Patched",
                "variants": [
                    {
                        "uuid": "v-patch",
                        "sku": "S-PATCH",
                        "price": {"amount": 400, "currencyId": "USD"},
                        "presentation": {"imageUrl": url},
                    }
                ],
            }
        ]
        fake = FakeZettleWithPhotos(catalog, {})

        def stub_download(target_url: str, *, timeout: float = 8.0) -> bytes:
            self.assertEqual(target_url, url)
            self.assertGreater(timeout, 0.0)
            return self.jpeg

        with httpx.Client(transport=httpx.MockTransport(fake)) as http:
            api = zettle.ZettleClient("tok-0", http)
            with mock.patch("inventory.zettle.download_zettle_image", side_effect=stub_download):
                count = sync.sync_catalog(self.mid, api)
            self.assertEqual(count, 1)
            sku = list_stock(self.mid)[0]
            photo = self._get_sku_photo_row(sku["id"])
            self.assertIsNotNone(photo)
            self.assertEqual(photo["content_type"], "image/webp")
            self.assertEqual(photo["local_override"], 0)


if __name__ == "__main__":
    unittest.main()
