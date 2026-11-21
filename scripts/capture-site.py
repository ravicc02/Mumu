"""为官网截取应用界面：所有 API 由演示响应接管，不连接真实账号，也不写入任何数据。

用法：先启动前端预览（npm run desktop:web，127.0.0.1:5180），再运行 python scripts/capture-site.py。
"""
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse
from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'website/public/assets/img'
OUT.mkdir(parents=True, exist_ok=True)
ACCOUNT = {'id': 'demo', 'name': '演示账号', 'platform': 'chaoxing', 'status': 'ready', 'user_id': 'demo', 'capabilities': {'assignments': True, 'learning': True, 'attendance': True}}
ASSIGNMENTS = [
    {'id': f'a{i}', 'account_id': 'demo', 'title': title, 'course': course, 'course_name': course, 'status': 'unfinished', 'submittable': True, 'question_count': count, 'processable': True, 'processing_status': 'ready',
     'assessment': {'policy_version': 3, 'execution_state': 'direct_fill', 'automation_supported': True, 'answer_state': 'empty'}}
    for i, (title, course, count) in enumerate([
        ('第三章 单元测验：进程与线程', '操作系统原理', 20), ('实验报告：TCP 三次握手抓包分析', '计算机网络', 5),
        ('第五章 作业：二叉树遍历', '数据结构', 12), ('期中练习：关系代数与 SQL', '数据库系统', 18)])
]
COURSES = [{'id': f'c{i}', 'account_id': 'demo', 'platform': 'chaoxing', 'name': name, 'semester': '2026 秋季', 'class_id': 'demo'}
           for i, name in enumerate(['操作系统基础', '计算机网络', '数据结构与算法', '大学英语 III'])]


def save(page, name, clip=None):
    raw = page.screenshot(clip=clip) if clip else page.screenshot()
    Image.open(BytesIO(raw)).convert('RGB').save(OUT / f'{name}.webp', 'WEBP', quality=88, method=6)


with sync_playwright() as p:
    browser = p.chromium.launch(channel='chrome', headless=True)
    errors, writes = [], []

    def respond(route):
        path = urlparse(route.request.url).path
        if route.request.method != 'GET':
            writes.append(path)
            route.fulfill(json={})
            return
        data = []
        if path == '/api/health': data = {'ok': True, 'ai_configured': True, 'data_root': 'C:/demo/.mumu'}
        elif path == '/api/settings': data = {'data_root': 'C:/demo/.mumu', 'version': '0.11.0'}
        elif path == '/api/onboarding': data = {'completed': True}
        elif path == '/api/accounts': data = [ACCOUNT]
        elif path == '/api/platforms': data = [{'name': 'chaoxing', 'label': '学习通', 'capabilities': ACCOUNT['capabilities']}]
        elif path == '/api/connectors/weixin': data = {'configured': True, 'preferences': {}, 'status': 'online'}
        elif path == '/api/preferences': data = {'system': {}, 'assignments': {}, 'learning': {}}
        elif path == '/api/assignments': data = ASSIGNMENTS
        elif path == '/api/learning/courses': data = COURSES
        elif path == '/api/model-config': data = {'providers': [{'id': 'demo', 'name': '演示服务商', 'models': ['demo-model'], 'api_key_configured': True}], 'reasoning_effort': 'high'}
        elif '/attendance/' in path: data = [] if any(x in path for x in ['groups', 'batches']) else {}
        elif path.endswith('/preview'): data = {'status': 'idle'}
        route.fulfill(json=data)

    for theme in ('light', 'dark'):
        suffix = '' if theme == 'light' else '-dark'
        page = browser.new_page(viewport={'width': 1440, 'height': 900}, device_scale_factor=1)
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route('**/api/**', respond)
        page.route('https://api.github.com/**', lambda r: r.fulfill(status=503, json={}))
        page.add_init_script("localStorage.setItem('studio:account',JSON.stringify('demo'));localStorage.setItem('mumu:auto-check-updates','false');"
                             f"localStorage.setItem('studio:appearance',JSON.stringify({{theme:'{theme}'}}));")
        page.goto('http://127.0.0.1:5180')
        page.wait_for_load_state('networkidle')
        page.locator('.app-shell').wait_for(state='visible', timeout=20000)
        nav = page.get_by_role('navigation', name='主导航')
        for name, selector, image in [('作业', '.assignment-board', 'shot-assignments'), ('网课', '.learning-workspace', 'shot-learning'), ('签到', '.attendance-workspace', 'shot-attendance')]:
            nav.get_by_role('button', name=name, exact=True).click()
            page.locator(selector).wait_for()
            page.wait_for_timeout(500)
            save(page, image + suffix)
        page.close()
    assert not writes, writes
    assert not errors, errors
    print('captured', sorted(path.name for path in OUT.glob('shot-*.webp')))
    browser.close()
