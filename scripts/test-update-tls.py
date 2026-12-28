"""Exercise updater TLS against a temporary HTTPS server on loopback."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as plugin


class ReleaseHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"tag_name":"v1.2.3"}' if self.path == "/latest" else b"asset")

    def log_message(self, *args):
        pass


class UpdateTLS(unittest.TestCase):
    def serve(self, cert_ip="127.0.0.1"):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key, cert = tmp / "key.pem", tmp / "cert.pem"
        result = subprocess.run([
            "openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-x509", "-days", "1", "-keyout", key, "-out", cert,
            "-subj", "/CN=fixture", "-addext", f"subjectAltName=IP:{cert_ip}",
            "-addext", "basicConstraints=critical,CA:FALSE",
        ], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server = self.enterContext(HTTPServer(("127.0.0.1", 0), ReleaseHandler))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.enterContext(patch("urllib.request.getproxies", return_value={}))
        self.url = f"https://127.0.0.1:{server.server_port}"
        self.output = tmp / "asset"
        self.enterContext(patch.object(plugin, "RELEASE_API", self.url + "/latest"))
        return str(cert)

    def test_metadata_and_asset_use_first_loadable_bundle(self):
        cert = self.serve()
        broken = self.output.parent / "broken.pem"
        broken.write_text("invalid PEM")
        bundles = (cert + ".missing", str(broken), cert)
        with patch.object(plugin, "_SYSTEM_CA_BUNDLES", bundles):
            self.assertEqual(plugin._fetch_latest_release(), ("1.2.3", {}))
            self.assertEqual(plugin._http_get(self.url + "/asset", self.output), 5)
            self.assertEqual(self.output.read_bytes(), b"asset")

    def assert_rejected(self, bundles):
        with patch.object(plugin, "_SYSTEM_CA_BUNDLES", bundles):
            for path, out in (("/latest", None), ("/asset", self.output)):
                with self.subTest(path=path):
                    with self.assertRaises(URLError) as error:
                        plugin._http_get(self.url + path, out)
                    self.assertIsInstance(error.exception.reason, ssl.SSLCertVerificationError)
                    self.assertFalse(self.output.exists())

    def test_default_trust_rejects_unknown_issuer(self):
        self.serve()
        self.assert_rejected(())

    def test_trusted_certificate_for_another_host_is_rejected(self):
        cert = self.serve(cert_ip="127.0.0.2")
        self.assert_rejected((cert,))


if __name__ == "__main__":
    unittest.main()
