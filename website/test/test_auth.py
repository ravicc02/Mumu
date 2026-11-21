import base64
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from server.app import create_app  # noqa: E402

VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
STATE = "s" * 32


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class AuthFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        public = base / "public"
        (public / "assets").mkdir(parents=True)
        (public / "assets" / "favicon.svg").write_text("<svg/>")
        for name in ("index.html", "download.html", "login.html", "404.html"):
            (public / name).write_text(f"<html>{name}</html>")
        self.clock = Clock()
        self.app = create_app(base / "site.sqlite3", public, clock=self.clock, trust_proxy=False)
        self.client = TestClient(self.app, base_url="http://site.test")

    def tearDown(self):
        self.tmp.cleanup()

    def flow(self, **extra):
        return {"port": 53412, "state": STATE, "challenge": CHALLENGE, **extra}

    def register(self, email="User@Example.com", password="correct horse"):
        return self.client.post("/api/auth/register", json=self.flow(email=email, password=password))

    def code_from(self, response):
        redirect = urlsplit(response.json()["redirect"])
        self.assertEqual((redirect.scheme, redirect.hostname, redirect.port, redirect.path), ("http", "127.0.0.1", 53412, "/callback"))
        query = parse_qs(redirect.query)
        self.assertEqual(query["state"], [STATE])
        return query["code"][0]

    def test_register_login_and_exchange(self):
        created = self.register()
        self.assertEqual(created.status_code, 200, created.text)
        login = self.client.post("/api/auth/login", json=self.flow(email="user@example.com", password="correct horse"))
        self.assertEqual(login.status_code, 200, login.text)
        token = self.client.post("/api/auth/token", json={"code": self.code_from(login), "verifier": VERIFIER})
        self.assertEqual(token.status_code, 200, token.text)
        self.assertEqual(token.json()["user"]["email"], "user@example.com")
        me = self.client.get("/api/auth/me", headers={"Authorization": "Bearer " + token.json()["token"]})
        self.assertEqual(me.json()["user"]["email"], "user@example.com")

    def test_code_is_single_use_and_bound_to_verifier(self):
        code = self.code_from(self.register())
        wrong = self.client.post("/api/auth/token", json={"code": code, "verifier": "x" * 64})
        self.assertEqual(wrong.status_code, 400)
        again = self.client.post("/api/auth/token", json={"code": code, "verifier": VERIFIER})
        self.assertEqual(again.status_code, 400, "一次错误尝试也应作废授权码")
        code = self.code_from(self.client.post("/api/auth/login", json=self.flow(email="user@example.com", password="correct horse")))
        self.assertEqual(self.client.post("/api/auth/token", json={"code": code, "verifier": VERIFIER}).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/token", json={"code": code, "verifier": VERIFIER}).status_code, 400)

    def test_code_expires(self):
        code = self.code_from(self.register())
        self.clock.now += 121
        self.assertEqual(self.client.post("/api/auth/token", json={"code": code, "verifier": VERIFIER}).status_code, 400)

    def test_wrong_password_and_unknown_user_share_message(self):
        self.register()
        wrong = self.client.post("/api/auth/login", json=self.flow(email="user@example.com", password="nope-nope-nope"))
        unknown = self.client.post("/api/auth/login", json=self.flow(email="none@example.com", password="nope-nope-nope"))
        self.assertEqual((wrong.status_code, unknown.status_code), (401, 401))
        self.assertEqual(wrong.json()["error"], unknown.json()["error"])

    def test_duplicate_email_and_weak_password(self):
        self.assertEqual(self.register().status_code, 200)
        self.assertEqual(self.register(email="USER@example.com").status_code, 409)
        self.assertEqual(self.register(email="b@example.com", password="short").status_code, 422)
        self.assertEqual(self.register(email="not-an-email").status_code, 422)

    def test_rejects_unsafe_flow_parameters(self):
        for bad in ({"port": 80}, {"port": "abc"}, {"port": 70000}, {"state": "short"}, {"challenge": "x"}, {"redirect": "https://evil.test"}):
            payload = {**self.flow(email="a@example.com", password="correct horse"), **bad}
            response = self.client.post("/api/auth/register", json=payload)
            if "redirect" in bad:
                self.assertIn("127.0.0.1", response.json()["redirect"], "请求提供的回调地址必须被忽略")
            else:
                self.assertEqual(response.status_code, 422, bad)

    def test_cross_origin_post_is_rejected(self):
        response = self.client.post("/api/auth/login", json=self.flow(email="a@example.com", password="x" * 9), headers={"Origin": "https://evil.test"})
        self.assertEqual(response.status_code, 403)
        form = self.client.post("/api/auth/login", content="a=b", headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(form.status_code, 415)

    def test_login_attempts_are_rate_limited(self):
        self.register()
        statuses = [self.client.post("/api/auth/login", json=self.flow(email="user@example.com", password="wrong-wrong")).status_code for _ in range(10)]
        self.assertIn(429, statuses)
        self.assertEqual(statuses[0], 401)

    def test_logout_revokes_session(self):
        code = self.code_from(self.register())
        token = self.client.post("/api/auth/token", json={"code": code, "verifier": VERIFIER}).json()["token"]
        headers = {"Authorization": "Bearer " + token}
        self.assertEqual(self.client.post("/api/auth/logout", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 401)

    def test_session_expires(self):
        code = self.code_from(self.register())
        token = self.client.post("/api/auth/token", json={"code": code, "verifier": VERIFIER}).json()["token"]
        self.clock.now += 31 * 24 * 3600
        self.assertEqual(self.client.get("/api/auth/me", headers={"Authorization": "Bearer " + token}).status_code, 401)

    def test_database_stores_only_digests(self):
        code = self.code_from(self.register())
        token = self.client.post("/api/auth/token", json={"code": code, "verifier": VERIFIER}).json()["token"]
        with self.app.state.store.connect() as db:
            dump = "".join(str(tuple(row)) for table in ("users", "auth_codes", "sessions") for row in db.execute(f"SELECT * FROM {table}"))
        for secret in ("correct horse", code, token):
            self.assertNotIn(secret, dump)


class SitePagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        public = Path(self.tmp.name) / "public"
        (public / "assets").mkdir(parents=True)
        (public / "assets" / "favicon.svg").write_text("<svg/>")
        for name in ("index.html", "download.html", "login.html", "404.html"):
            (public / name).write_text(f"<html>{name}</html>")
        self.client = TestClient(create_app(Path(self.tmp.name) / "s.sqlite3", public), base_url="http://site.test")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pages_and_headers(self):
        for path, name in (("/", "index.html"), ("/download", "download.html"), ("/login", "login.html")):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn(name, response.text)
            self.assertEqual(response.headers["x-frame-options"], "DENY")
        login = self.client.get("/login")
        self.assertIn("noindex", login.headers["x-robots-tag"])
        self.assertEqual(login.headers["cache-control"], "no-store")

    def test_login_is_hidden_from_crawlers(self):
        self.assertIn("Disallow: /login", self.client.get("/robots.txt").text)

    def test_no_absolute_address_without_a_configured_origin(self):
        self.assertNotIn("Sitemap:", self.client.get("/robots.txt").text)
        self.assertEqual(self.client.get("/sitemap.xml").status_code, 404)
        self.assertNotIn("canonical", self.client.get("/").text)

    def test_configured_origin_feeds_meta_robots_and_sitemap_but_never_the_login_page(self):
        public = Path(self.tmp.name) / "public"
        (public / "index.html").write_text("<head><!--site-meta--></head>index.html")
        (public / "login.html").write_text("<head><!--site-meta--></head>login.html")
        client = TestClient(create_app(Path(self.tmp.name) / "o.sqlite3", public, origin="https://example.org"), base_url="http://site.test")
        home = client.get("/").text
        self.assertIn('<link rel="canonical" href="https://example.org/">', home)
        self.assertIn("https://example.org/assets/img/og.png", home)
        self.assertNotIn("canonical", client.get("/login").text)
        self.assertIn("Sitemap: https://example.org/sitemap.xml", client.get("/robots.txt").text)
        self.assertIn("<loc>https://example.org/download</loc>", client.get("/sitemap.xml").text)
        self.assertNotIn("/login", client.get("/sitemap.xml").text)

    def test_origin_must_be_a_bare_https_origin(self):
        for bad in ("http://example.org", "https://example.org/path", "https://user@example.org", "ftp://example.org"):
            with self.assertRaises(RuntimeError, msg=bad):
                create_app(Path(self.tmp.name) / "b.sqlite3", Path(self.tmp.name) / "public", origin=bad)
        create_app(Path(self.tmp.name) / "l.sqlite3", Path(self.tmp.name) / "public", origin="http://127.0.0.1:8890")

    def test_unknown_path_returns_404_page(self):
        response = self.client.get("/nope")
        self.assertEqual(response.status_code, 404)
        self.assertIn("404.html", response.text)
        self.assertEqual(self.client.get("/api/nope").status_code, 404)


if __name__ == "__main__":
    unittest.main()
