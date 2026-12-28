"""Outside access through the VPS (app/outside_auth.py): tokens signed with a key
pair made here, served from a local JWKS server, checked alone and in the page."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import outside_auth  # noqa: E402
import printserver_admin as admin  # noqa: E402

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm
except ImportError:  # pragma: no cover
    jwt = None

GATEWAY = "192.168.1.40"
ISSUER = "https://id.example.test"
AUDIENCE = "vps-oauth2-proxy"
GROUP = "printserver"


@unittest.skipIf(jwt is None, "python3-jwt and python3-cryptography are not installed")
class OutsideAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        new = lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048)  # noqa: E731
        cls.key, cls.other, spare = new(), new(), new()
        keys = []
        for kid, k in (("k0", spare), ("k1", cls.key)):
            jwk = json.loads(RSAAlgorithm.to_jwk(k.public_key()))
            jwk.update(kid=kid, alg="RS256", use="sig")
            keys.append(jwk)
        body = json.dumps({"keys": keys}).encode()

        class Jwks(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.jwks = ThreadingHTTPServer(("127.0.0.1", 0), Jwks)
        threading.Thread(target=cls.jwks.serve_forever, daemon=True).start()
        cls.jwks_url = "http://127.0.0.1:%d/jwks.json" % cls.jwks.server_address[1]
        cls.tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.jwks.shutdown()
        cls.jwks.server_close()
        cls.tmp.cleanup()

    def conf(self, **settings):
        values = {"GATEWAY_IP": GATEWAY, "ISSUER": ISSUER, "AUDIENCE": AUDIENCE, "GROUP": GROUP, "JWKS_URL": self.jwks_url}
        values.update(settings)
        path = os.path.join(self.tmp.name, "outside-%d.conf" % time.monotonic_ns())
        with open(path, "w") as f:
            f.write("".join("%s=%s\n" % (k, v) for k, v in values.items() if v is not None))
        return path

    def cfg(self, **settings):
        return outside_auth.load(self.conf(**settings))

    def token(self, key=None, kid="k1", iss=ISSUER, aud=AUDIENCE, exp=None, groups=(GROUP, "other"), sub="user-1"):
        now = int(time.time())
        claims = {"iss": iss, "aud": aud, "iat": now, "exp": exp if exp is not None else now + 600,
                  "email": "marcus@example.test", "name": "Marcus"}
        if groups is not None:
            claims["groups"] = groups if isinstance(groups, str) else list(groups)
        if sub is not None:
            claims["sub"] = sub
        return jwt.encode(claims, key or self.key, algorithm="RS256", headers={"kid": kid})

    @staticmethod
    def bearer(t):
        return {"Authorization": "Bearer " + t}

    def test_no_file_means_not_published(self):
        self.assertIsNone(outside_auth.load(os.path.join(self.tmp.name, "missing.conf")))
        self.assertIsNone(outside_auth.info(None))

    def test_bad_settings_stop_start_up(self):
        for settings, message in (({"AUDIENCE": None}, "AUDIENCE is missing"),
                                  ({"GATEWAY_IP": "gateway"}, "not an IP address"),
                                  ({"ISSUER": "http://id.example.test"}, "must be https")):
            with self.assertRaisesRegex(ValueError, message):
                self.cfg(**settings)

    def test_the_gateways_address_however_it_is_written(self):
        path = os.path.join(self.tmp.name, "written.conf")
        for written, seen in (("FD00:0::0:1", "fd00::1"), ("::ffff:192.168.1.40", "192.168.1.40")):
            with open(path, "w") as f:
                f.write("GATEWAY_IP=%s\nISSUER=https://id.test\nAUDIENCE=a\nGROUP=g\n" % written)
            self.assertEqual(outside_auth.check(outside_auth.load(path), seen, {})[0], 401)
        os.remove(path)

    def test_settings_shown_read_only(self):
        self.assertEqual(outside_auth.info(self.cfg()), {"gateway_ip": GATEWAY, "group": GROUP, "issuer": ISSUER})

    def test_rest_of_the_lan_is_not_checked(self):
        cfg = self.cfg()
        self.assertIsNone(outside_auth.check(cfg, "192.168.1.77", {}))
        self.assertIsNone(outside_auth.check(cfg, "127.0.0.1", {"X-Forwarded-For": "192.168.1.77"}))
        self.assertIsNone(outside_auth.check(None, GATEWAY, {}))

    def test_from_the_gateway_without_a_good_token_401(self):
        cfg = self.cfg()
        self.assertEqual(outside_auth.check(cfg, GATEWAY, {})[0], 401)
        self.assertEqual(outside_auth.check(cfg, "::ffff:" + GATEWAY, {})[0], 401)
        self.assertEqual(outside_auth.check(cfg, "127.0.0.1", {"X-Forwarded-For": GATEWAY})[0], 401)
        self.assertEqual(outside_auth.check(cfg, GATEWAY, self.bearer("x.y.z"))[0], 401)

    def test_a_forged_forwarded_for_does_not_help(self):
        cfg = self.cfg()
        self.assertEqual(outside_auth.check(cfg, "127.0.0.1", {"X-Forwarded-For": "10.0.0.9, " + GATEWAY})[0], 401)
        self.assertIsNone(outside_auth.check(cfg, "192.168.1.77", {"X-Forwarded-For": GATEWAY}))

    def test_bad_tokens_401(self):
        cfg = self.cfg()
        for kwargs in ({"key": self.other}, {"key": self.other, "kid": "unknown"}, {"iss": "https://evil.example.test"},
                       {"aud": "someone-else"}, {"exp": int(time.time()) - 120}, {"sub": None}):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                self.assertEqual(outside_auth.check(cfg, GATEWAY, self.bearer(self.token(**kwargs))),
                                 (401, "Pocket ID sign-in is not valid"))

    def test_not_in_the_group_403(self):
        cfg = self.cfg()
        for groups in (("other",), GROUP, (), None):
            self.assertEqual(outside_auth.check(cfg, GATEWAY, self.bearer(self.token(groups=groups)))[0], 403)

    def test_a_good_token_goes_on_with_the_user(self):
        cfg = self.cfg()
        self.assertEqual(outside_auth.check(cfg, "127.0.0.1", {"X-Forwarded-For": GATEWAY, **self.bearer(self.token())}),
                         {"user": {"sub": "user-1", "email": "marcus@example.test", "name": "Marcus"}})
        self.assertIn("user", outside_auth.check(cfg, GATEWAY, self.bearer(self.token(exp=int(time.time()) - 5))))

    def test_pocket_id_unreachable_503(self):
        cfg = self.cfg(JWKS_URL="http://127.0.0.1:1/jwks.json")
        self.assertEqual(outside_auth.check(cfg, GATEWAY, self.bearer(self.token()))[0], 503)

    def test_the_page_checks_before_anything_else(self):
        """Behind Caddy: from 127.0.0.1, the visitor's address in X-Forwarded-For."""
        saved = admin.Handler.outside
        admin.Handler.outside = self.cfg()
        server = ThreadingHTTPServer(("127.0.0.1", 0), admin.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % server.server_address[1]

        def get(path, headers, data=None):
            req = urllib.request.Request(base + path, headers=headers, data=data)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.headers
        try:
            via = {"X-Forwarded-For": GATEWAY}
            for path in ("/", "/health", "/api/state", "/app.js"):
                code, headers = get(path, via)
                self.assertEqual(code, 401, path)
                self.assertEqual(headers["WWW-Authenticate"], "Bearer")
            self.assertEqual(get("/api/login", via, data=b'{"password":"x"}')[0], 401)
            self.assertEqual(get("/health", {**via, **self.bearer(self.token(groups=("other",)))})[0], 403)
            self.assertEqual(get("/health", {**via, **self.bearer(self.token())})[0], 200)
            self.assertEqual(get("/health", {"X-Forwarded-For": "192.168.1.77"})[0], 200)
        finally:
            server.shutdown()
            server.server_close()
            admin.Handler.outside = saved


if __name__ == "__main__":
    unittest.main()
