"""Реестр провайдеров, лимит ответа, SVG, rate-limit (402/429 + Retry-After)."""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from artframe import config, generate  # noqa: E402


class TestRegistry(unittest.TestCase):
    def test_builtin_providers(self):
        self.assertEqual(set(generate.REGISTRY), {"pollinations", "local"})
        self.assertEqual(generate.PROVIDERS[0], "auto")
        self.assertIn("pollinations", generate.PROVIDERS)
        self.assertIn("local", generate.PROVIDERS)

    def test_unknown_provider_rejected_by_load_cfg(self):
        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("ARTFRAME_HOME")
            old_cfg = generate.CFG_PATH
            os.environ["ARTFRAME_HOME"] = td
            generate.CFG_PATH = os.path.join(td, "config.json")
            try:
                config.ensure()
                config.update(lambda cfg: cfg.update(provider="crawler"))
                with self.assertRaises(ValueError) as cm:
                    generate.load_cfg()
                self.assertIn("crawler", str(cm.exception))
            finally:
                generate.CFG_PATH = old_cfg
                if old_home is None:
                    os.environ.pop("ARTFRAME_HOME", None)
                else:
                    os.environ["ARTFRAME_HOME"] = old_home


class TestReadCapped(unittest.TestCase):
    def test_under_cap(self):
        old = generate.MAX_RESPONSE_BYTES
        generate.MAX_RESPONSE_BYTES = 100
        try:
            self.assertEqual(generate.read_capped(io.BytesIO(b"x" * 50)), b"x" * 50)
        finally:
            generate.MAX_RESPONSE_BYTES = old

    def test_over_cap_raises(self):
        old = generate.MAX_RESPONSE_BYTES
        generate.MAX_RESPONSE_BYTES = 10
        try:
            with self.assertRaises(RuntimeError):
                generate.read_capped(io.BytesIO(b"x" * 100))
        finally:
            generate.MAX_RESPONSE_BYTES = old


class TestValidate(unittest.TestCase):
    def test_svg_rejected(self):
        with self.assertRaises(RuntimeError):
            generate.validate(b"x" * 4096, "image/svg+xml")

    def test_png_accepted(self):
        data = b"x" * 4096
        self.assertEqual(generate.validate(data, "image/png"), data)

    def test_html_rejected(self):
        with self.assertRaises(RuntimeError):
            generate.validate(b"<html></html>" * 500, "text/html")


def http_error(code, body: bytes = b"", headers=None):
    hdrs = headers if headers is not None else {}
    return urllib.error.HTTPError(
        "https://x", code, "err", hdrs,  # noqa: S106 - тест
        io.BytesIO(body))


class TestRateLimit(unittest.TestCase):
    def test_retry_after_from_body(self):
        body = json.dumps({"error": {"message": "Free limit reached: 1 image every "
                                                "45 seconds per IP. Retry after 43s"}}).encode()
        err = http_error(402, body)
        self.assertEqual(generate.retry_after_seconds(err), 43.0)

    def test_retry_after_from_header(self):
        err = http_error(429, b"", headers={"Retry-After": "17"})
        self.assertEqual(generate.retry_after_seconds(err), 17.0)

    def test_retry_after_capped(self):
        err = http_error(429, b"", headers={"Retry-After": "99999"})
        self.assertLessEqual(generate.retry_after_seconds(err), generate.RETRY_AFTER_CAP)

    def test_retry_after_fallback(self):
        err = http_error(402, b"garbage")
        self.assertGreaterEqual(generate.retry_after_seconds(err), 1.0)

    def test_fetch_raises_rate_limited_on_402(self):
        body = json.dumps({"error": {"message": "Retry after 43s"}}).encode()

        def fake_urlopen(req, timeout=None):
            raise http_error(402, body)

        old = generate.urllib.request.urlopen
        old_fake = os.environ.pop("ARTFRAME_FAKE_SOURCE", None)
        generate.urllib.request.urlopen = fake_urlopen
        try:
            with self.assertRaises(generate.RateLimited) as cm:
                generate.fetch("cat", "")
            self.assertEqual(cm.exception.retry_after, 43.0)
        finally:
            generate.urllib.request.urlopen = old
            if old_fake is not None:
                os.environ["ARTFRAME_FAKE_SOURCE"] = old_fake


if __name__ == "__main__":
    unittest.main()
