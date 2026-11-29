"""官网与应用登录授权服务。

登录页只接受由 Mumu 应用发起的请求：应用在本机回环地址监听，并把端口、state 与 PKCE 质询
带到 /login。网页验证邮箱与密码后，服务端自行拼出 http://127.0.0.1:<端口>/callback，
不接受任何由请求提供的回调地址。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from .accounts import AccountError, AccountStore, RateLimiter, check_flow, check_password, normalize_email

ROOT = Path(__file__).resolve().parents[1]
PAGES = {"/": "index.html", "/download": "download.html", "/login": "login.html"}
# 公开来源只来自部署配置（MUMU_SITE_ORIGIN），不写进源码。
META_MARKER = "<!--site-meta-->"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "connect-src 'self' https://api.github.com; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def client_ip(request: Request, trust_proxy: bool) -> str:
    if trust_proxy and request.headers.get("x-real-ip"):
        return request.headers["x-real-ip"].strip()[:64]
    return request.client.host if request.client else "unknown"


def public_origin(value: str | None) -> str:
    """校验部署配置的公开来源：https，或本机开发用的 http；留空表示不生成绝对地址。"""
    if not value:
        return ""
    parts = urlsplit(value)
    local = parts.hostname in {"127.0.0.1", "localhost"}
    if parts.scheme not in ("https", "http") or (parts.scheme == "http" and not local) or not parts.hostname             or parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise RuntimeError("MUMU_SITE_ORIGIN 必须是无路径的 https 来源")
    return f"{parts.scheme}://{parts.netloc}"


def create_app(data_path: str | Path | None = None, public_dir: str | Path | None = None, clock=time.time, trust_proxy: bool | None = None, origin: str | None = None) -> FastAPI:
    site_origin = public_origin(os.environ.get("MUMU_SITE_ORIGIN") if origin is None else origin)
    public = Path(public_dir or ROOT / "public")
    store = AccountStore(data_path or os.environ.get("MUMU_SITE_DB") or ROOT / "data" / "site.sqlite3", clock=clock)
    trust = os.environ.get("MUMU_SITE_TRUST_PROXY") == "1" if trust_proxy is None else trust_proxy
    ip_limit, email_limit = RateLimiter(30, 600, clock), RateLimiter(8, 600, clock)
    app = FastAPI(title="Mumu site", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    # 闭源业务模块不拥有独立账号体系；配置明确启用后复用官网会话。
    if os.environ.get("MUMU_HOSTED_ENABLED") == "1":
        from hosted.app import install, install_authorization
        hosted_store, identity, desktop = install(
            app, store, os.environ.get("MUMU_HOSTED_DB") or store.path.with_name("hosted.sqlite3"),
            clock=clock, origin=site_origin)
        key = os.environ.get("MUMU_HOSTED_ENCRYPTION_KEY")
        if key:
            install_authorization(app, hosted_store, identity, desktop, key, os.environ.get("MUMU_CHROME_PATH"))

    @app.middleware("http")
    async def secure(request: Request, call_next):
        if request.method == "POST" and request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
                return JSONResponse({"error": "请求来源无效"}, status_code=403)
            if request.headers.get("content-length", "0") != "0" and "application/json" not in request.headers.get("content-type", ""):
                return JSONResponse({"error": "请求格式无效"}, status_code=415)
        response = await call_next(request)
        policy = CSP.replace("img-src 'self' data:", "img-src 'self' data: blob:") if request.url.path.startswith("/authorize/") else CSP
        response.headers.update({
            "Content-Security-Policy": policy, "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer", "Permissions-Policy": "geolocation=(), camera=(), microphone=()"})
        if request.url.path.startswith("/api/") or request.url.path == "/login":
            response.headers["Cache-Control"] = "no-store"
        if request.url.path == "/login":
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.exception_handler(AccountError)
    async def account_error(_request: Request, error: AccountError):
        return JSONResponse({"error": error.message, "code": error.code}, status_code=error.status)

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            raise AccountError("请求格式无效", 400, "body") from None
        if not isinstance(data, dict):
            raise AccountError("请求格式无效", 400, "body")
        return data

    def throttle(request: Request, email: str = "") -> None:
        wait = max(ip_limit.check(client_ip(request, trust)), email_limit.check(email) if email else 0)
        if wait:
            raise AccountError(f"尝试过于频繁，请 {int(wait)} 秒后再试", 429, "rate")

    def finish(user: dict, data: dict) -> dict:
        port, state, challenge = check_flow(data.get("port"), data.get("state"), data.get("challenge"))
        code = store.issue_code(user["id"], challenge)
        return {"redirect": f"http://127.0.0.1:{port}/callback?code={quote(code)}&state={quote(state)}", "email": user["email"]}

    @app.post("/api/auth/login")
    async def login(request: Request):
        data = await body(request)
        email, password = normalize_email(data.get("email")), data.get("password")
        check_flow(data.get("port"), data.get("state"), data.get("challenge"))
        throttle(request, email)
        user = store.authenticate(email, password if isinstance(password, str) else "")
        email_limit.reset(email)
        return finish(user, data)

    @app.post("/api/auth/register")
    async def register(request: Request):
        data = await body(request)
        email, password = normalize_email(data.get("email")), check_password(data.get("password"))
        check_flow(data.get("port"), data.get("state"), data.get("challenge"))
        throttle(request, email)
        return finish(store.register(email, password), data)

    @app.post("/api/auth/token")
    async def token(request: Request):
        data = await body(request)
        throttle(request)
        return store.exchange(data.get("code"), data.get("verifier"))

    def bearer(request: Request) -> str:
        header = request.headers.get("authorization", "")
        return header[7:].strip() if header.lower().startswith("bearer ") else ""

    @app.get("/api/auth/me")
    async def me(request: Request):
        user = store.session_user(bearer(request))
        if not user:
            raise AccountError("登录已失效", 401, "session")
        return {"user": {"id": user["id"], "email": user["email"]}, "expires_at": user["expires_at"]}

    @app.post("/api/auth/logout")
    async def logout(request: Request):
        store.revoke(bearer(request))
        return {"ok": True}

    def meta(route: str) -> str:
        if not site_origin or route == "/login":
            return ""
        return (f'<link rel="canonical" href="{site_origin}{route}">\n  <meta property="og:url" content="{site_origin}{route}">\n'
                f'  <meta property="og:image" content="{site_origin}/assets/img/og.png">')

    def page(route: str, name: str):
        async def handler():
            html = (public / name).read_text(encoding="utf-8")
            if META_MARKER not in html:
                return FileResponse(public / name)
            return Response(html.replace(META_MARKER, meta(route)), media_type="text/html; charset=utf-8")
        return handler

    for route, name in PAGES.items():
        app.add_api_route(route, page(route, name), methods=["GET"], include_in_schema=False)

    @app.get("/robots.txt")
    async def robots():
        lines = ["User-agent: *", "Disallow: /login", "Disallow: /api/"]
        if os.environ.get("MUMU_HOSTED_ENABLED") == "1":
            lines.append("Disallow: /authorize/")
        if site_origin:
            lines.append(f"Sitemap: {site_origin}/sitemap.xml")
        return PlainTextResponse("\n".join(lines) + "\n")

    @app.get("/sitemap.xml")
    async def sitemap():
        if not site_origin:
            raise HTTPException(404, "未配置公开来源")
        urls = "".join(f"<url><loc>{site_origin}{path}</loc></url>" for path in ("/", "/download"))
        return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>', media_type="application/xml")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return FileResponse(public / "assets" / "favicon.svg", media_type="image/svg+xml")

    app.mount("/assets", StaticFiles(directory=public / "assets"), name="assets")

    @app.exception_handler(404)
    async def not_found(request: Request, _error):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "接口不存在"}, status_code=404)
        return FileResponse(public / "404.html", status_code=404)

    return app
