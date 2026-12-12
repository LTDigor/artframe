import base64
import io
import json
import threading
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe import local_gen  # noqa: E402


class TestBuildCommand(unittest.TestCase):
    def test_turbo_settings_are_exact(self):
        p = local_gen.MODEL_PROFILES["qwen-image-2.1-turbo"]
        cmd = local_gen.build_sd_command("/opt/sd", "/m", p, "a wise tree", "/tmp/o.png", 42)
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
        p = local_gen.MODEL_PROFILES["qwen-image-2.1-turbo"]
        cmd = local_gen.build_sd_command("/opt/sd", "/m", p, "x", "/tmp/o.png", 1)
        joined = " ".join(cmd)
        self.assertIn("/m/qwen-image-2.1-turbo-Q4_K_M.gguf", joined)
        self.assertIn("/m/qwen3vl-8b-q4_k_xl.gguf", joined)
        self.assertIn("/m/qwen-image-2.1-vae.safetensors", joined)
        self.assertIn("--diffusion-model", cmd)
        self.assertIn("--llm", cmd)
        self.assertIn("--vae", cmd)


class TestModelProfiles(unittest.TestCase):
    def test_default_is_qwen(self):
        self.assertEqual(local_gen.local_model_name({}), "qwen-image-2.1-turbo")

    def test_unknown_local_model_rejected(self):
        with self.assertRaises(RuntimeError):
            local_gen.local_model_name({"local_model": "midjourney"})

    def test_model_dir_from_map(self):
        cfg = {"local_model": "sdxl-lightning-4step",
               "local_model_dirs": {"sdxl-lightning-4step": "/m/sdxl"}}
        self.assertEqual(local_gen.resolve_model_dir(cfg), "/m/sdxl")

    def test_model_dir_legacy_for_qwen(self):
        self.assertEqual(local_gen.resolve_model_dir({"local_model_dir": "/m/qwen"}),
                         "/m/qwen")

    def test_model_dir_missing_raises(self):
        with self.assertRaises(RuntimeError):
            local_gen.resolve_model_dir({"local_model": "sdxl-lightning-4step"})

    def test_gen_wh_profile_default_and_override(self):
        p = local_gen.MODEL_PROFILES["sdxl-lightning-4step"]
        self.assertEqual(local_gen.gen_wh({}, p), (p["gen_w"], p["gen_h"]))
        self.assertEqual(local_gen.gen_wh({"gen_w": 1024, "gen_h": 768}, p), (1024, 768))
        self.assertEqual(local_gen.gen_wh({"gen_w": "abc"}, p), (p["gen_w"], p["gen_h"]))

    def test_qwen_command_keeps_exact_params(self):
        p = local_gen.MODEL_PROFILES["qwen-image-2.1-turbo"]
        cmd = " ".join(local_gen.build_sd_command("/bin/sd-cli", "/m", p, "cat", "/o.png", 7))
        for expect in ("--sigmas qwen-image-2.1-turbo", "--steps 8", "--cfg-scale 1.0",
                       "--sampling-method euler", "qwen-image-2.1-turbo-Q4_K_M.gguf",
                       "qwen3vl-8b-q4_k_xl.gguf", "qwen-image-2.1-vae.safetensors",
                       "--width 960 --height 640"):
            self.assertIn(expect, cmd)

    def test_sdxl_command(self):
        p = local_gen.MODEL_PROFILES["sdxl-lightning-4step"]
        cmd = local_gen.build_sd_command("/bin/sd-cli", "/m", p, "cat", "/o.png", 7)
        joined = " ".join(cmd)
        self.assertIn("-m /m/sdxl_lightning_4step.safetensors", joined)
        self.assertIn("--steps 4", joined)
        self.assertIn("--cfg-scale 1", joined)   # cfg=0 в sd.cpp = безусловная генерация!
        self.assertIn("--sampling-method euler", joined)
        self.assertIn("--scheduler sgm_uniform", joined)
        self.assertEqual(cmd[-6:], ["--seed", "7", "-p", "cat", "-o", "/o.png"])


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


class TestResidentServer(unittest.TestCase):
    """Резидентный режим: сервер поднимается один раз, картинки идут через HTTP."""

    def setUp(self):
        self.saved = {k: getattr(local_gen, k) for k in
                      ("SERVER_PORTS", "_port_free", "SD_LOG", "subprocess")}
        self.td = tempfile.mkdtemp(prefix="artframe_sd_")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.td]))
        local_gen.SD_LOG = os.path.join(self.td, "sd-server.log")

        def restore():
            for k, v in self.saved.items():
                setattr(local_gen, k, v)
            local_gen._proc, local_gen._port = None, 0
        self.addCleanup(restore)
        local_gen._proc, local_gen._port = None, 0

    def test_sd_server_bin_derived_from_cli_path(self):
        srv = os.path.join(self.td, "sd-server")
        with open(srv, "w"):
            pass
        self.assertEqual(
            local_gen.sd_server_bin({"local_sd_bin": os.path.join(self.td, "sd-cli")}), srv)

    def test_sd_server_bin_explicit_wins(self):
        self.assertEqual(local_gen.sd_server_bin(
            {"local_sd_server_bin": "/opt/sd-server", "local_sd_bin": "/x/sd-cli"}),
            "/opt/sd-server")

    def test_sd_server_bin_falls_back_to_cli(self):
        cfg = {"local_sd_bin": "/nonexistent/dir/sd-cli"}
        self.assertEqual(local_gen.sd_server_bin(cfg), "/nonexistent/dir/sd-cli")

    def test_build_server_command(self):
        p = local_gen.MODEL_PROFILES["qwen-image-2.1-turbo"]
        cmd = local_gen.build_server_command("/opt/sd-server", "/m", 8765, p)
        pairs = dict(zip(cmd, cmd[1:]))
        self.assertEqual(pairs["--listen-port"], "8765")
        self.assertEqual(pairs["--listen-ip"], "127.0.0.1")
        self.assertEqual(pairs["--weight-residency-ttl"], "-1")  # веса не выгружаем
        self.assertEqual(pairs["--sigmas"], "qwen-image-2.1-turbo")
        self.assertEqual(pairs["--steps"], "8")
        self.assertEqual(pairs["--cfg-scale"], "1.0")
        self.assertNotIn("-p", cmd)
        self.assertNotIn("-o", cmd)

    def test_one_shot_command_unchanged(self):
        p = local_gen.MODEL_PROFILES["qwen-image-2.1-turbo"]
        cmd = local_gen.build_sd_command("/opt/sd", "/m", p, "tree", "/tmp/o.png", 7)
        pairs = dict(zip(cmd, cmd[1:]))
        self.assertEqual((pairs["-p"], pairs["-o"], pairs["--seed"]),
                         ("tree", "/tmp/o.png", "7"))

    def test_run_local_dispatch(self):
        seen = []
        real = (local_gen.run_local_cli, local_gen.run_local_server)
        local_gen.run_local_cli = lambda cfg, p, s: seen.append("cli") or b"cli"
        local_gen.run_local_server = lambda cfg, p, s: seen.append("server") or b"srv"
        try:
            os.environ.pop("ARTFRAME_FAKE_LOCAL_SOURCE", None)
            self.assertEqual(local_gen.run_local({}, "p", 1), b"srv")  # дефолт — сервер
            self.assertEqual(local_gen.run_local({"local_mode": "cli"}, "p", 1), b"cli")
            with self.assertRaises(RuntimeError):
                local_gen.run_local({"local_mode": "что-то"}, "p", 1)
        finally:
            local_gen.run_local_cli, local_gen.run_local_server = real

    def test_server_started_once_and_reused(self):
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (8, 8), (1, 2, 3)).save(buf, "PNG")
        png_b64 = base64.b64encode(buf.getvalue()).decode()

        class Handler(BaseHTTPRequestHandler):
            seen = []

            def log_message(self, format, *a):  # тишина в тестах
                pass

            def do_GET(self):
                Handler.seen.append(("GET", self.path))
                body = b'{"models": []}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                Handler.seen.append(("POST", self.path, json.loads(self.rfile.read(n))))
                body = json.dumps({"images": [png_b64]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)

        procs = []

        class FakePopen:
            def __init__(self, cmd, **kw):
                self.cmd, self.kw = cmd, kw
                self.pid = 2 ** 20  # заведомо мёртвый pid: killpg упадёт в OSError
                self.dead = False
                procs.append(self)

            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                self.dead = True

            def kill(self):
                self.dead = True

        class FakeSubprocess:
            Popen = FakePopen
            STDOUT = subprocess.STDOUT
            DEVNULL = subprocess.DEVNULL
            PIPE = subprocess.PIPE

        local_gen.subprocess = FakeSubprocess
        local_gen.SERVER_PORTS = (port,)
        local_gen._port_free = lambda p: True
        Handler.seen = []

        srv_bin = os.path.join(self.td, "sd-server")  # fake Popen его не запустит
        with open(srv_bin, "w"):
            pass
        cfg = {"local_sd_bin": "/nonexistent/sd-cli", "local_sd_server_bin": srv_bin,
               "local_model_dir": self.td}
        os.environ.pop("ARTFRAME_FAKE_LOCAL_SOURCE", None)
        d1 = local_gen.run_local(cfg, "первый промпт", 11)
        d2 = local_gen.run_local(cfg, "второй промпт", 22)
        self.assertEqual(d1, buf.getvalue())
        self.assertEqual(d2, buf.getvalue())
        self.assertEqual(len(procs), 1, "сервер должен подняться ровно один раз")
        posts = [x for x in Handler.seen if x[0] == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0][1], "/sdapi/v1/txt2img")
        self.assertEqual(posts[0][2]["prompt"], "первый промпт")
        self.assertEqual(posts[0][2]["steps"], 8)
        self.assertEqual(posts[0][2]["seed"], 11)
        self.assertEqual([x[1] for x in Handler.seen if x[0] == "GET"],
                         ["/sdapi/v1/sd-models"], "readiness проверяется при старте")
        info = local_gen.server_info()
        self.assertTrue(info["running"])
        self.assertEqual(info["images"], 2)
        local_gen.stop_server()
        self.assertTrue(procs[0].dead)
        self.assertFalse(local_gen.is_server_running())

    def test_http_failure_kills_server_and_raises(self):
        srv_bin = os.path.join(self.td, "sd-server")
        with open(srv_bin, "w"):
            pass

        class Dead:
            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

            pid = 2 ** 20

        local_gen._proc, local_gen._port = Dead(), 1  # порт, где никто не слушает
        with self.assertRaises(RuntimeError) as cm:
            local_gen.run_local_server({"local_sd_server_bin": srv_bin}, "p", 1)
        self.assertIn("sd-server failed", str(cm.exception))
        self.assertIsNone(local_gen._proc, "сбойный сервер обязан быть снят")


if __name__ == "__main__":
    unittest.main()
