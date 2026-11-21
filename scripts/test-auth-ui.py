"""登录门的隔离 UI 验证：桌面登录通道与全部 API 均由演示响应接管，不连接真实账号。

先启动前端预览（npm run desktop:web）。默认地址 http://127.0.0.1:5174，可用 MUMU_UI_URL 覆盖。
"""
import json
import os
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse
from PIL import Image
from playwright.sync_api import sync_playwright

URL = os.environ.get('MUMU_UI_URL', 'http://127.0.0.1:5174')
OUT = Path(os.environ.get('MUMU_UI_OUT', '')) if os.environ.get('MUMU_UI_OUT') else None
ACCOUNT = {'id': 'demo', 'name': '演示账号', 'platform': 'chaoxing', 'status': 'ready', 'user_id': 'demo', 'capabilities': {'assignments': True, 'learning': True, 'attendance': True}}
BRIDGE = """
(() => {
  const listeners = [];
  const auth = { status: 'signed-out', user: null, error: '', persistent: true };
  const emit = () => listeners.forEach(listener => listener({ ...auth }));
  window.__auth = { set(value) { Object.assign(auth, value); emit(); }, calls: [] };
  const ready = async () => ({ status: 'ready', backendReady: true, items: [] });
  window.desktopApi = { platform: 'win32', checkDependencies: ready, bootstrapState: ready, auth: {
    state: async () => ({ ...auth }),
    login: async () => { __auth.calls.push('login'); auth.status = 'waiting'; emit(); return { ...auth }; },
    cancel: async () => { __auth.calls.push('cancel'); auth.status = 'signed-out'; emit(); return { ...auth }; },
    guest: async () => { __auth.calls.push('guest'); auth.status = 'guest'; emit(); return { ...auth }; },
    logout: async () => { __auth.calls.push('logout'); auth.status = 'signed-out'; auth.user = null; emit(); return { ...auth }; },
    onChange: listener => { listeners.push(listener); return () => listeners.splice(listeners.indexOf(listener), 1); },
  } };
})();
"""


def respond(route):
    path = urlparse(route.request.url).path
    if route.request.method != 'GET':
        route.fulfill(json={})
        return
    data = []
    if path == '/api/health': data = {'ok': True, 'ai_configured': True, 'data_root': 'C:/demo/.mumu'}
    elif path == '/api/settings': data = {'data_root': 'C:/demo/.mumu', 'version': '0.11.0'}
    elif path == '/api/onboarding': data = {'completed': True}
    elif path == '/api/accounts': data = [ACCOUNT]
    elif path == '/api/platforms': data = [{'name': 'chaoxing', 'label': '学习通', 'capabilities': ACCOUNT['capabilities']}]
    elif path == '/api/preferences': data = {'system': {}, 'assignments': {}, 'learning': {}}
    elif path == '/api/model-config': data = {'providers': [], 'reasoning_effort': 'high'}
    elif '/attendance/' in path: data = [] if any(x in path for x in ['groups', 'batches']) else {}
    route.fulfill(json=data)


def shot(page, name):
    if OUT:
        OUT.mkdir(parents=True, exist_ok=True)
        page.wait_for_timeout(500)
        Image.open(BytesIO(page.screenshot())).save(OUT / f'{name}.png')


def inert(page):
    return page.locator('.app-shell').evaluate('(el) => el.hasAttribute("inert")')


with sync_playwright() as p:
    browser = p.chromium.launch(channel='chrome', headless=True)
    for theme in ('light', 'dark'):
        page = browser.new_page(viewport={'width': 1440, 'height': 900})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('console', lambda m: errors.append(m.text) if m.type == 'error' and 'Failed to load resource' not in m.text else None)
        page.route('**/api/**', respond)
        page.route('https://api.github.com/**', lambda r: r.fulfill(status=503, json={}))
        page.add_init_script(BRIDGE)
        page.add_init_script(f"localStorage.setItem('studio:account',JSON.stringify('demo'));localStorage.setItem('mumu:auto-check-updates','false');localStorage.setItem('studio:appearance',JSON.stringify({{theme:'{theme}'}}));")
        page.goto(URL)
        gate = page.get_by_role('dialog', name='Mumu', exact=True)
        gate.wait_for(timeout=30000)
        assert inert(page), '登录门打开时工作区必须不可操作'
        assert page.get_by_role('button', name='登录', exact=True).is_visible()
        assert page.get_by_role('button', name='游客登录', exact=True).is_visible()
        assert page.evaluate('document.activeElement.textContent.trim()') == '登录', '焦点应落在“登录”'
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        shot(page, f'auth-gate-{theme}')

        # 登录：发起后进入等待，回调后门关闭并显示账号
        page.get_by_role('button', name='登录', exact=True).click()
        page.get_by_role('button', name='等待浏览器授权').wait_for()
        assert page.evaluate('__auth.calls') == ['login']
        assert page.get_by_role('button', name='取消').is_visible()
        shot(page, f'auth-gate-waiting-{theme}')
        page.get_by_role('button', name='取消').click()
        page.get_by_role('button', name='游客登录', exact=True).wait_for()
        page.get_by_role('button', name='登录', exact=True).click()
        page.get_by_role('button', name='等待浏览器授权').wait_for()
        page.evaluate("__auth.set({status:'signed-in',user:{id:'u1',email:'student@example.com'}})")
        gate.wait_for(state='detached')
        assert not inert(page)
        page.get_by_role('button', name='打开设置').click()
        page.locator('.web-account').wait_for()
        assert 'student@example.com' in page.locator('.web-account').inner_text()
        assert page.get_by_role('button', name='退出登录').is_visible()
        shot(page, f'settings-account-signed-in-{theme}')
        page.get_by_role('button', name='退出登录').click()
        gate.wait_for()

        # 游客：进入后工作区可用，设置里仍可登录
        page.get_by_role('button', name='游客登录', exact=True).click()
        gate.wait_for(state='detached')
        assert not inert(page) and page.evaluate('__auth.calls').count('guest') == 1
        page.get_by_role('button', name='打开设置').click()
        page.locator('.web-account').wait_for()
        assert '游客' in page.locator('.web-account').inner_text()
        shot(page, f'settings-account-guest-{theme}')
        page.get_by_role('button', name='登录', exact=True).click()
        gate.wait_for()
        assert page.evaluate('__auth.calls').count('login') == 3

        # 桌面进程报告的错误显示在门里
        page.evaluate("__auth.set({status:'signed-out',error:'登录超时，请重新发起。'})")
        assert gate.get_by_role('alert').inner_text().strip() == '登录超时，请重新发起。'
        assert not errors, errors
        page.close()

    # 浏览器预览没有桌面通道：不展示登录门
    page = browser.new_page(viewport={'width': 1440, 'height': 900})
    page.route('**/api/**', respond)
    page.route('https://api.github.com/**', lambda r: r.fulfill(status=503, json={}))
    page.add_init_script("localStorage.setItem('studio:account',JSON.stringify('demo'));localStorage.setItem('mumu:auto-check-updates','false');")
    page.goto(URL)
    page.locator('.app-shell').wait_for(state='visible', timeout=30000)
    assert page.get_by_role('dialog', name='Mumu', exact=True).count() == 0
    print(json.dumps({'passed': True, 'themes': ['light', 'dark']}, ensure_ascii=False))
    browser.close()
