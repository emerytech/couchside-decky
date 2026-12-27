"""Synthetic Decky checks. No installed agent, real systemd calls or user tokens."""
import asyncio
import http.server
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plugin = load("plugin", "main.py")
agent = load("agent", "defaults/couchsided.py")
TOKEN = "fixture+/&?#=%"
FP = "ab" * 32
PING = dict(ok=True, app="couchside-agent", version="2.9.143", host="couchbox")
TLS = dict(tls_port=9443, tls_fp=FP)


class Pairing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config = root / "config.json"
        self.token = root / "token"
        self.token.write_text(TOKEN + "\n")
        self.requests = []
        self.payload = dict(PING, **TLS)
        self.code = 200

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(*args):
                pass

            def do_GET(req):
                self.requests.append((req.path, req.headers.get("Authorization")))
                req.send_response(self.code)
                if self.code == 302 and req.path in ("/api/ping", "/api/controller-health"):
                    req.send_header("Location", "/must-not-follow")
                req.end_headers()
                req.wfile.write(json.dumps(self.payload).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        self.config.write_text(json.dumps({"port": self.port}))
        setup = patch.multiple(plugin, CONFIG_FILE=self.config, TOKEN_FILE=self.token,
                               STATE_DIR=str(root / "mirror"), UNIT_DST=str(root / "unit"),
                               _hostname_short=lambda: "couchbox", _lan_ip=lambda: "10.2.3.4")
        setup.start()
        self.addCleanup(setup.stop)
        active = patch.object(plugin, "_run")
        self.active = active.start()
        self.addCleanup(active.stop)
        self.active.return_value.returncode = 0
        self.panel = plugin.Plugin()

    def read(self):
        return asyncio.run(self.panel.get_pairing())

    def unavailable(self):
        result = self.read()
        self.assertFalse(result["ok"])
        self.assertFalse({"pair_url", "token"} & set(result))
        self.assertNotIn(TOKEN, str(result))

    def test_live_custom_port_matches_agent_handoff(self):
        result = self.read()
        self.assertEqual(self.requests, [("/api/ping", None)])
        self.assertTrue(result["ok"])
        with patch.multiple(agent, TLS_ADVERT=dict(port=9443, fp=FP),
                            _pair_hostname=lambda: "couchbox.local", _pair_lan_ip=lambda: "10.2.3.4"):
            self.assertEqual(result["pair_url"], agent.build_pair_url(TOKEN, self.port))
        url = urlsplit(result["pair_url"])
        self.assertEqual(url.query, "")
        self.assertEqual(parse_qs(url.fragment)["token"], [TOKEN])
        self.payload["tls_fp"] = "CD" * 32
        self.assertTrue(self.read()["pair_url"].endswith("&fp=" + "cd" * 32))

    def test_no_plaintext_fallback_when_tls_is_expected(self):
        for bad in [{}, {"tls_spki": "spki"}, {"tls_port": 9443}, {"tls_fp": FP},
                    *(dict(TLS, tls_fp=v) for v in (None, True, "", "aa", "x" * 64, "a" * 65)),
                    *(dict(TLS, tls_port=v) for v in (None, True, "9443", 0, 65536, self.port))]:
            self.payload = dict(PING, **bad)
            self.unavailable()
        self.payload = dict(PING, version="2.9.88")
        self.unavailable()

    def test_explicit_opt_out_and_legacy(self):
        self.payload = dict(ok=True, app="couchpilot-agent", version="2.1.0")
        self.assertTrue(self.read()["ok"])
        self.payload = dict(PING, version="2.9.87")
        expected = self.read()["pair_url"]
        self.assertNotIn("&fp=", expected)
        self.assertNotIn("&tlsport=", expected)
        self.config.write_text(json.dumps({"port": self.port, "tls": {"enabled": True}}))
        self.unavailable()
        self.config.write_text(json.dumps({"port": self.port, "tls": {"enabled": False}}))
        self.payload = PING.copy()
        self.assertEqual(self.read()["pair_url"], expected)
        self.payload["tls_port"] = 9443
        self.unavailable()

    def test_invalid_service_and_config(self):
        del self.payload["host"]
        self.unavailable()
        self.payload = dict(PING, **TLS, app="rescue-agent")
        self.unavailable()
        for fields in (dict(app="unrelated"), dict(host="elsewhere"), dict(ok=1),
                       dict(config_ok=False), dict(version=None), dict(version="2.")):
            self.payload = {**PING, **TLS, **fields}
            self.unavailable()
        for self.payload in ([], {}, None, "x" * 4097):
            self.unavailable()
        self.requests.clear()
        for value in ("{", "[]", '{"port":false}', '{"port":"1234"}', '{"port":0}', '{"port":65536}'):
            self.config.write_text(value)
            self.unavailable()
        self.config.unlink()
        self.config.symlink_to(self.token)
        self.unavailable()
        self.assertFalse(self.requests)

    def test_offline_restart_and_no_redirect(self):
        self.assertTrue(self.read()["ok"])
        self.code = 302
        self.unavailable()
        self.assertEqual(self.requests, [("/api/ping", None)] * 2)
        with patch.object(plugin, "_local_ping", side_effect=ConnectionRefusedError):
            self.unavailable()
        self.active.return_value.returncode = 1
        self.unavailable()
        self.active.side_effect = subprocess.TimeoutExpired("systemctl", 1)
        self.unavailable()
        self.assertEqual(len(self.requests), 2)

    def test_invalid_local_values(self):
        with patch.object(plugin, "_hostname_short", return_value="invalid&host"):
            self.unavailable()
        with patch.object(plugin, "_lan_ip", return_value="8.8.8.8"):
            self.assertNotIn("&ip=", self.read()["pair_url"])
        for token in ("too", "invalid value", "a" * 257):
            self.token.write_text(token)
            self.unavailable()

    def test_public_status_never_authenticates_after_failed_ping(self):
        self.payload["host"] = "not-the-agent"
        with patch.object(plugin, "_controller_health") as health:
            result = asyncio.run(self.panel.status())
            health.assert_not_called()
        self.assertEqual(self.requests, [("/api/ping", None)])
        self.assertIsNone(result["agent_version"])
        self.assertEqual(result["port"], self.port)

    def test_no_service_health_redirect(self):
        self.code = 302
        with patch.object(plugin.os, "stat", return_value=object()):
            plugin._controller_health(self.port, True)
        self.assertEqual([path for path, _ in self.requests], ["/api/controller-health"])

    def test_delayed_reply_does_not_block_panel_or_queue_another_worker(self):
        release = threading.Event()

        def delay():
            release.wait(4)
            return {"ok": True, "pair_url": "stale"}

        async def exercise():
            with patch.object(plugin, "_pairing_snapshot", side_effect=delay) as delayed:
                first = asyncio.create_task(self.panel.get_pairing())
                try:
                    await asyncio.sleep(0.05)
                    self.assertFalse(first.done())
                    self.assertFalse((await self.panel.get_pairing())["ok"])
                    self.assertFalse((await asyncio.wait_for(first, timeout=3))["ok"])
                    self.assertFalse((await self.panel.get_pairing())["ok"])
                    delayed.assert_called_once()
                finally:
                    release.set()
                await self.panel._pairing_task
            self.assertNotEqual((await self.panel.get_pairing())["pair_url"], "stale")

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
