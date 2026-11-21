"""官网交互验证：滚动联动、状态说明、系统识别、下载反馈、登录页状态与窄屏，使用本机站点与模拟的 GitHub 响应。

先启动站点（python website/run_site.py --port 8890）。默认地址 http://127.0.0.1:8890，可用 MUMU_SITE_URL 覆盖。
"""
import json
import os
from io import BytesIO
from pathlib import Path
from PIL import Image
from playwright.sync_api import sync_playwright

URL = os.environ.get('MUMU_SITE_URL', 'http://127.0.0.1:8890')
OUT = Path(os.environ['MUMU_UI_OUT']) if os.environ.get('MUMU_UI_OUT') else None
CH, ST = 'c' * 43, 's' * 32
BASE = 'https://github.com/ravicc02/Mumu/releases/download/v9.9.9/'
RELEASE = {'tag_name': 'v9.9.9', 'published_at': '2026-11-21T00:00:00Z', 'assets': [
    {'name': name, 'size': size, 'browser_download_url': BASE + name} for name, size in (
        ('Mumu-9.9.9-windows-x64-setup.exe', 157286400), ('Mumu-9.9.9-linux-x64.AppImage', 241172480),
        ('Mumu-9.9.9-linux-amd64.deb', 200000000), ('SHA256SUMS.txt', 300), ('SHA256SUMS-linux-x64.txt', 300))]}
WINDOWS = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36'
LINUX = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130 Safari/537.36'


def shot(page, name):
    if OUT:
        OUT.mkdir(parents=True, exist_ok=True)
        page.wait_for_timeout(400)
        Image.open(BytesIO(page.screenshot())).save(OUT / f'{name}.png')


def new_page(browser, agent=WINDOWS, width=1440, height=900, scheme='light', release=True):
    context = browser.new_context(user_agent=agent, viewport={'width': width, 'height': height}, color_scheme=scheme, accept_downloads=True)
    page = context.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' and not any(code in m.text for code in ('404', '503', '401')) else None)
    if release:
        page.route('https://api.github.com/**', lambda r: r.fulfill(json=RELEASE))
    else:
        page.route('https://api.github.com/**', lambda r: r.fulfill(status=503, json={}))
    page.route(BASE + '**', lambda r: r.fulfill(body=b'x', headers={'Content-Disposition': 'attachment; filename=' + r.request.url.rsplit('/', 1)[1]}))
    return page, errors


def no_overflow(page, label):
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), label + ' 横向溢出'


def home_checks(browser):
    page, errors = new_page(browser)
    page.goto(URL)
    page.locator('.feature').first.wait_for()
    assert page.locator('[data-cta-label]').first.inner_text() == '下载 Windows 版'
    page.evaluate('scrollTo(0, document.querySelector("#platforms").offsetTop - 200)')
    page.wait_for_timeout(500)
    assert page.locator('.site-nav a[aria-current=location]').inner_text() == '平台'
    page.evaluate('scrollTo(0, document.querySelector("#features").offsetTop + 300)')
    page.wait_for_timeout(500)
    assert page.locator('.site-nav a[aria-current=location]').inner_text() == '功能'
    shot(page, 'home-features')
    toggle = page.locator('[data-marquee-toggle]')
    toggle.click()
    assert page.locator('[data-marquee]').get_attribute('data-paused') == '' and toggle.get_attribute('aria-pressed') == 'true'
    assert page.locator('a[href*="login"]').count() == 0, '官网不展示登录入口'
    no_overflow(page, 'home')
    assert not errors, errors
    page.close()
    for width, scheme in ((390, 'light'), (1440, 'dark')):
        page, errors = new_page(browser, width=width, height=844 if width == 390 else 900, scheme=scheme)
        page.goto(URL)
        page.locator('.feature').first.wait_for()
        no_overflow(page, f'home {width}')
        page.evaluate('scrollTo(0, document.querySelector("#features").offsetTop - 60)')
        shot(page, f'home-{width}-{scheme}')
        assert not errors, errors
        page.close()


def download_checks(browser):
    for agent, first, label in ((WINDOWS, 'windows', '下载安装包'), (LINUX, 'linux', 'AppImage')):
        page, errors = new_page(browser, agent=agent)
        page.goto(URL + '/download')
        page.wait_for_function('document.querySelector("[data-release-line]").textContent.includes("v9.9.9")')
        left = page.evaluate('[...document.querySelectorAll(".dl-card")].sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left)[0].dataset.os')
        assert left == first, (agent, left)
        main = page.locator(f'.dl-card[data-os={first}] .button--primary')
        assert main.count() == 1 and label in main.inner_text()
        assert '150 MB' in page.locator('[data-asset=windows]').inner_text()
        assert page.locator('[data-checksum=windows]').get_attribute('href').endswith('SHA256SUMS.txt')
        shot(page, f'download-{first}')
        with page.expect_download() as info:
            main.click()
        assert info.value.suggested_filename.startswith('Mumu-9.9.9')
        assert '已开始下载' in main.inner_text()
        no_overflow(page, 'download')
        assert not errors, errors
        page.close()
    page, _ = new_page(browser, release=False)
    page.goto(URL + '/download')
    page.wait_for_function('document.querySelector("[data-release-line]").textContent.includes("无法读取")')
    assert page.locator('[data-asset=windows]').get_attribute('href').endswith('/releases/latest')
    page.close()
    page, _ = new_page(browser, width=390, height=844, scheme='dark')
    page.goto(URL + '/download')
    no_overflow(page, 'download mobile')
    shot(page, 'download-mobile-dark')
    page.close()


def login_checks(browser):
    page, _ = new_page(browser)
    page.goto(URL + '/login')
    assert page.get_by_text('请从 Mumu 应用登录').is_visible() and not page.locator('form').is_visible()
    shot(page, 'login-invalid')
    page.close()
    page, errors = new_page(browser)
    posted = []

    def login_route(route):
        body = json.loads(route.request.post_data)
        posted.append(body)
        if body['password'] == 'wrong-password':
            route.fulfill(status=401, json={'error': '邮箱或密码不正确', 'code': 'credentials'})
        else:
            route.fulfill(json={'redirect': f"http://127.0.0.1:{body['port']}/callback?code=abc&state={body['state']}", 'email': body['email']})

    page.route('**/api/auth/login', login_route)
    page.route('http://127.0.0.1:53412/**', lambda r: r.fulfill(status=200, content_type='text/html', body='<h1>ok</h1>'))
    page.goto(f'{URL}/login?port=53412&state={ST}&challenge={CH}')
    assert page.evaluate('location.search') == '', '参数应在读取后移出地址栏'
    assert page.evaluate('document.activeElement.id') == 'email', '进入后焦点在邮箱'
    page.fill('#email', 'bad')
    page.locator('#password').focus()
    assert page.locator('#email-error').is_visible(), '失焦时校验邮箱'
    page.fill('#email', 'student@example.com')
    assert not page.locator('#email-error').is_visible(), '输入时清除该字段错误'
    page.fill('#password', 'wrong-password')
    page.keyboard.press('Enter')
    page.locator('[data-form-error]').wait_for()
    assert '不正确' in page.locator('[data-form-error]').inner_text()
    shot(page, 'login-error')
    page.fill('#password', 'right-password')
    page.keyboard.press('Enter')
    page.wait_for_url('http://127.0.0.1:53412/callback*')
    assert [item['port'] for item in posted] == [53412, 53412] and posted[-1]['challenge'] == CH
    assert not errors, errors
    page.close()
    page, _ = new_page(browser, width=390, height=844)
    page.goto(f'{URL}/login?port=53412&state={ST}&challenge={CH}')
    page.get_by_role('button', name='注册').click()
    assert page.locator('#password-hint').is_visible()
    no_overflow(page, 'login mobile')
    shot(page, 'login-mobile')
    page.close()


with sync_playwright() as p:
    browser = p.chromium.launch(channel='chrome', headless=True)
    home_checks(browser)
    download_checks(browser)
    login_checks(browser)
    page, _ = new_page(browser)
    sizes = {}
    for path in ('/', '/download', '/login'):
        page.goto(URL + path)
        sizes[path] = len(page.evaluate('document.body.innerText').replace('\n', ''))
    print(json.dumps({'passed': True, 'visible_characters': sizes}, ensure_ascii=False))
    browser.close()
