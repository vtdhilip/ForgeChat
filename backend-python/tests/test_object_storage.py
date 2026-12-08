import io
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from botocore.exceptions import ClientError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings
from app.routers.media import get_media
from app.routers.messages import persist_outbound_media
from app.routers.uploads import serve_upload, upload_file
from app.util import storage


class TestObjectStorage(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_bucket_creates_missing_s3_bucket(self):
        mock_s3 = MagicMock()
        mock_s3.head_bucket.side_effect = ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}},
            "HeadBucket",
        )
        with patch.object(settings, "OBJECT_STORAGE_ENABLED", True), \
             patch.object(settings, "OBJECT_STORAGE_BUCKET", "test-bucket"), \
             patch("app.util.storage.get_s3_client", return_value=mock_s3):
            await storage.ensure_bucket()

        mock_s3.create_bucket.assert_called_once_with(Bucket="test-bucket")

    async def test_put_and_get_object_s3_and_range(self):
        mock_s3 = MagicMock()
        mock_s3.get_object.return_value = {
            "Body": io.BytesIO(b"hello"),
            "ContentRange": "bytes 0-4/11",
            "ContentLength": 5,
        }
        with patch.object(settings, "OBJECT_STORAGE_ENABLED", True), \
             patch.object(settings, "OBJECT_STORAGE_BUCKET", "test-bucket"), \
             patch("app.util.storage.get_s3_client", return_value=mock_s3):
            backend = await storage.put_object("library/a.png", b"hello world", "image/png")
            data, content_range, total = await storage.get_object_bytes(
                "library/a.png",
                byte_range="bytes=0-4",
            )

        self.assertEqual(backend, "s3")
        mock_s3.put_object.assert_called_once()
        self.assertEqual(data, b"hello")
        self.assertEqual(content_range, "bytes 0-4/11")
        self.assertEqual(total, 11)

    async def test_get_object_bytes_postgres_hint_fallback(self):
        with patch.object(settings, "OBJECT_STORAGE_ENABLED", True), \
             patch("app.util.storage.pg_storage.get_object_buffer", new=AsyncMock(return_value=b"0123456789")):
            data, content_range, total = await storage.get_object_bytes(
                "library/legacy.bin",
                byte_range="bytes=2-5",
                backend_hint="postgres",
            )

        self.assertEqual(data, b"2345")
        self.assertEqual(content_range, "bytes 2-5/10")
        self.assertEqual(total, 10)

    async def test_persist_outbound_media_uses_s3_prefix(self):
        with patch.object(settings, "OBJECT_STORAGE_ENABLED", True), \
             patch("app.routers.messages.storage.ensure_bucket", new=AsyncMock()), \
             patch("app.routers.messages.storage.put_object", new=AsyncMock(return_value="s3")) as mock_put:
            path, size = await persist_outbound_media("9199", "local-99", b"imgbytes", "png", "image/png")

        self.assertTrue(path.startswith("s3://chat-media/9199/"))
        self.assertTrue(path.endswith("/local-99.png"))
        self.assertEqual(size, 8)
        mock_put.assert_awaited_once()

    async def test_get_media_serves_s3_range_206(self):
        fake_row = {
            "message_id": "m1",
            "message_type": "audio",
            "media_storage_path": "s3://chat-media/9199/202612/m1.ogg",
            "media_mime_type": "audio/ogg",
            "media_status": "stored",
            "media_filename": "voice.ogg",
            "message_body": None,
            "wa_number": "9199",
            "contact_number": "9188",
        }
        fake_req = MagicMock()
        fake_req.headers = {"Range": "bytes=0-3"}

        with patch("app.routers.media.db.fetchrow", new=AsyncMock(return_value=fake_row)), \
             patch("app.routers.media.assert_contact_access", new=AsyncMock()), \
             patch("app.routers.media.storage.get_object_bytes", new=AsyncMock(return_value=(b"OggS", "bytes 0-3/100", 100))):
            resp = await get_media("m1", fake_req, tenant_ctx={"user": {"id": 1}, "org_id": "org1"})

        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.body, b"OggS")
        self.assertEqual(resp.headers["content-range"], "bytes 0-3/100")

    async def test_uploads_post_and_get_via_s3(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 16
        fake_file = MagicMock()
        fake_file.filename = "avatar.png"
        fake_file.read = AsyncMock(return_value=png_bytes)

        with patch.object(settings, "OBJECT_STORAGE_ENABLED", True), \
             patch("app.routers.uploads.storage.ensure_bucket", new=AsyncMock()), \
             patch("app.routers.uploads.storage.put_object", new=AsyncMock(return_value="s3")) as mock_put:
            res = await upload_file(file=fake_file, user={"id": 1})

        url = res["url"]
        self.assertTrue(url.startswith("/uploads/bda-") and url.endswith(".png"))
        uploaded_key = url.lstrip("/")
        mock_put.assert_awaited_once_with(uploaded_key, png_bytes, "image/png")

        with patch.object(settings, "OBJECT_STORAGE_ENABLED", True), \
             patch("app.routers.uploads.storage.get_object_bytes", new=AsyncMock(return_value=(png_bytes, None, len(png_bytes)))):
            resp = await serve_upload(os.path.basename(url))

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.body, png_bytes)
        self.assertEqual(resp.media_type, "image/png")


if __name__ == "__main__":
    unittest.main()
