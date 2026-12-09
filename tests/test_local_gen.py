import io
import os
import sys
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import local_gen  # noqa: E402


class TestBuildCommand(unittest.TestCase):
    def test_turbo_settings_are_exact(self):
        cmd = local_gen.build_sd_command("/opt/sd", "/m", "a wise tree", "/tmp/o.png", 42)
        self.assertEqual(cmd[0], "/opt/sd")
        pairs = dict(zip(cmd, cmd[1:]))  # соседние пары --flag value
        self.assertEqual(pairs["--steps"], "8")
        self.assertEqual(pairs["--cfg-scale"], "1.0")
        self.assertEqual(pairs["--sigmas"], "qwen-image-2.1-turbo")
        self.assertEqual(pairs["--sampling-method"], "euler")
        self.assertEqual(pairs["--width"], "960")
        self.assertEqual(pairs["--height"], "640")
        self.assertEqual(pairs["--seed"], "42")
        self.assertEqual(pairs["-p"], "a wise tree")
        self.assertEqual(pairs["-o"], "/tmp/o.png")

    def test_model_paths_from_dir(self):
        cmd = local_gen.build_sd_command("/opt/sd", "/m", "x", "/tmp/o.png", 1)
        joined = " ".join(cmd)
        self.assertIn("/m/qwen-image-2.1-turbo-Q4_K_M.gguf", joined)
        self.assertIn("/m/qwen3vl-8b-q4_k_xl.gguf", joined)
        self.assertIn("/m/qwen-image-2.1-vae.safetensors", joined)
        self.assertIn("--diffusion-model", cmd)
        self.assertIn("--llm", cmd)
        self.assertIn("--vae", cmd)


class TestRunLocal(unittest.TestCase):
    def test_fake_source_returns_bytes(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "fake.png")
            buf = io.BytesIO()
            Image.new("RGB", (64, 64), (9, 9, 9)).save(buf, "PNG")
            with open(src, "wb") as f:
                f.write(buf.getvalue())
            os.environ["ARTFRAME_FAKE_LOCAL_SOURCE"] = src
            self.addCleanup(os.environ.pop, "ARTFRAME_FAKE_LOCAL_SOURCE", None)
            data = local_gen.run_local({}, "prompt", 1)
            self.assertEqual(data, buf.getvalue())

    def test_missing_binary_raises_runtime_error(self):
        os.environ.pop("ARTFRAME_FAKE_LOCAL_SOURCE", None)
        cfg = {"local_sd_bin": "/nonexistent/sd-cli", "local_model_dir": "/nonexistent"}
        with self.assertRaises(RuntimeError) as cm:
            local_gen.run_local(cfg, "prompt", 1)
        self.assertIn("not found", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
