"""Automated unit tests for CIDM core modules (engine, updater, server, grabber)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import engine
import grabber
import server
import updater


class TestEngine(unittest.TestCase):
    def test_single_worker_uses_bound_session_and_handles_no_content_length(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            task = engine.DownloadTask(
                url="https://example.com/stream.bin",
                save_dir=tmpdir,
                filename="stream.bin",
                threads=1,
            )
            task._file = open(task.path, "wb")
            task.segments = [{"start": 0, "end": -1, "pos": 0}]

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.reason = "OK"
            mock_resp.headers = {}  # Chunked transfer, no Content-Length
            mock_resp.iter_content.return_value = [b"abc", b"defg"]

            mock_session = MagicMock()
            mock_session.get.return_value = mock_resp

            try:
                with patch("engine.create_bound_session", return_value=mock_session):
                    task._single_worker()
            finally:
                task._close_file()

            mock_session.get.assert_called_once()
            mock_session.close.assert_called_once()
            self.assertTrue(task._single_done)
            self.assertEqual(task.file_size, 7)
            self.assertEqual(task.downloaded, 7)
            self.assertEqual(task.error, "")

    def test_cancel_closes_active_responses(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            task = engine.DownloadTask("https://example.com/a.zip", tmpdir, "a.zip")
            mock_resp = MagicMock()
            task._active_responses.add(mock_resp)
            task.status = engine.Status.DOWNLOADING
            task.cancel()
            mock_resp.close.assert_called_once()
            self.assertEqual(task.status, engine.Status.CANCELLED)

    def test_hls_decrypt_pkcs7_validation(self):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        with tempfile.TemporaryDirectory() as tmpdir:
            task = engine.HlsDownloadTask("https://example.com/index.m3u8", tmpdir, "v.mp4")
            key = b"0123456789abcdef"
            iv = b"\x00" * 16
            task._keys["https://example.com/key"] = key

            plain = b"hello world!!"
            padded = plain + b"\x03\x03\x03"
            enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
            ct = enc.update(padded) + enc.finalize()
            out = task._decrypt(ct, {"key": {"uri": "https://example.com/key", "iv": "0x" + iv.hex()}, "seq": 0})
            self.assertEqual(out, plain)

            bad_padded = b"123456789012345\x03"
            enc2 = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
            ct2 = enc2.update(bad_padded) + enc2.finalize()
            out2 = task._decrypt(ct2, {"key": {"uri": "https://example.com/key", "iv": "0x" + iv.hex()}, "seq": 0})
            self.assertEqual(out2, bad_padded)

    def test_normalize_and_sanitize(self):
        self.assertIn(
            "drive.usercontent.google.com/download?id=abc123",
            engine.normalize_download_url("https://drive.google.com/file/d/abc123/view"),
        )
        self.assertEqual(engine.sanitize_filename('bad<>:"|?*name.zip'), "bad_______name.zip")

    def test_torrent_probe_and_not_media(self):
        self.assertFalse(engine.is_media_url("https://tracker.example.org/download/ubuntu.torrent"))

        head_resp = MagicMock()
        head_resp.status_code = 200
        head_resp.headers = {"Content-Type": "application/x-bittorrent"}
        head_resp.url = "https://tracker.example.org/get?id=42"

        range_resp = MagicMock()
        range_resp.status_code = 416
        range_resp.headers = {}
        range_resp.url = "https://tracker.example.org/get?id=42"

        plain_resp = MagicMock()
        plain_resp.status_code = 200
        plain_resp.headers = {
            "Content-Type": "application/x-bittorrent",
            "Content-Length": "12345",
        }
        plain_resp.url = "https://tracker.example.org/get?id=42"

        with patch("engine.requests.head", return_value=head_resp), patch(
            "engine.requests.get", side_effect=[range_resp, plain_resp]
        ):
            res = engine.probe_url("https://tracker.example.org/get?id=42")

        self.assertEqual(res.file_size, 12345)
        self.assertFalse(res.supports_ranges)
        self.assertTrue(res.filename.endswith(".torrent"))


class TestUpdater(unittest.TestCase):
    def test_version_comparison(self):
        self.assertTrue(updater.is_newer_version("v1.0.4", "1.0.3"))
        self.assertTrue(updater.is_newer_version("v1.0.3", "1.0.3-beta.1"))
        self.assertFalse(updater.is_newer_version("v1.0.3-rc1", "1.0.3"))
        self.assertFalse(updater.is_newer_version("v1.0.3", "1.0.3"))

    def test_download_worker_sha256(self):
        payload = b"hello cidm update binary"
        expected_sha = hashlib.sha256(payload).hexdigest()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"content-length": str(len(payload))}
        mock_resp.iter_content.return_value = [payload]
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        worker = updater.UpdateDownloadWorker(
            asset_url="https://github.com/example/repo/releases/download/v1.0.4/CIDM_Setup.exe",
            target_filename="CIDM_Setup.exe",
            expected_size=len(payload),
            expected_sha256=expected_sha,
        )
        completed, failed = [], []
        worker.completed.connect(completed.append)
        worker.failed.connect(failed.append)

        with patch("updater.requests.get", return_value=mock_resp):
            worker.run()

        self.assertEqual(failed, [])
        self.assertEqual(len(completed), 1)
        os.remove(completed[0])

    def test_safe_extract_zip_blocks_zip_slip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../../evil.txt", "pwned")
        buf.seek(0)
        with tempfile.TemporaryDirectory() as tmpdir:
            with zipfile.ZipFile(buf, "r") as zf:
                with self.assertRaises(ValueError):
                    updater._safe_extract_zip(zf, tmpdir)


class TestBridgeServer(unittest.TestCase):
    def test_ping_auth_and_add_download(self):
        from PySide6.QtCore import Qt

        signals = server.BridgeSignals()
        received = []
        signals.download_requested.connect(received.append, Qt.ConnectionType.DirectConnection)

        srv = server.BridgeServer(signals, ports=[0], token="test-secret-token")
        srv.start()
        try:
            base = f"http://{srv.host}:{srv.port}"
            with urllib.request.urlopen(f"{base}/ping", timeout=2) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read())["app"], "CIDM")

            # Unauthorized request without token -> 401
            req_bad = urllib.request.Request(
                f"{base}/add-download",
                data=json.dumps({"url": "https://example.com/file.zip"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad, timeout=2)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # Authorized request -> 200
            req_ok = urllib.request.Request(
                f"{base}/add-download",
                data=json.dumps({"url": "https://example.com/file.zip", "filename": "file.zip"}).encode(),
                headers={"Content-Type": "application/json", "X-CIDM-Token": "test-secret-token"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=2) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["url"], "https://example.com/file.zip")
        finally:
            srv.stop()


class TestGrabber(unittest.TestCase):
    def test_link_extractor_and_domain_check(self):
        html = '<a href="/docs/guide.pdf">Guide</a><img src="https://cdn.example.com/pic.png">'
        p = grabber._LinkExtractor("https://www.example.com/index.html")
        p.feed(html)
        p.close()
        self.assertIn("https://www.example.com/docs/guide.pdf", p.page_links)
        self.assertIn("https://cdn.example.com/pic.png", p.media_links)

        sg = grabber.SiteGrabber("https://www.example.com")
        self.assertTrue(sg._is_same_domain("https://sub.example.com/page"))
        self.assertFalse(sg._is_same_domain("https://other.org/page"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
