"""在本地 Vite 全入口验证可逆操作与恢复路径，所有 API 均为隔离响应。"""
import os
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import expect, sync_playwright

OUT = os.environ.get('MUMU_UI_OUT')
ACCOUNT = dict(id='demo', name='演示账号', status='ready', platform='chaoxing',
               capabilities=dict(assignments=True, learning=True, attendance=True))
ASSIGNMENTS = [dict(id=str(i), account_id='demo', title=title, course_name='计算机网络',
                    status='unfinished', submittable=True, processable=True, processing_status='ready',
                    assessment=dict(policy_version=3, execution_state='direct_fill',
                                    automation_supported=True, answer_state='empty'))
               for i, title in enumerate(['第一章练习', '第二章实验', '课程设计' + 'X' * 160])]
responses = {
    '/api/health': dict(ok=True, ai_configured=False, data_root='C:/demo'),
    '/api/settings': dict(data_root='C:/demo'),
    '/api/preferences': dict(system={}, assignments={}, learning={}),
    '/api/onboarding': dict(completed=False),
    '/api/model-config': dict(providers=[], reasoning_effort='high'),
    '/api/accounts': [], '/api/platforms': [dict(name='chaoxing', label='学习通', capabilities=ACCOUNT['capabilities'])],
    '/api/assignments': ASSIGNMENTS,
    '/api/learning/courses': [dict(id='class', name='操作系统', account_id='demo', platform='chaoxing')],
    '/api/learning/runs/run-1/events': [],
    '/api/learning/runs/run-1/artifacts': [],
}
errors, writes, failures = [], [], set()


def respond(route):
    path = urlparse(route.request.url).path
    if route.request.method != 'GET':
        writes.append(path)
        return route.fulfill(json={})
    if path in failures:
        return route.fulfill(status=503, json={'detail': '演示故障'})
    if path == '/api/assignments' and 'account_id=second' in route.request.url:
        return route.fulfill(json=[dict(ASSIGNMENTS[0], id='other', account_id='second', title='第二账号练习')])
    route.fulfill(json=responses.get(path, []))


def shot(name):
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), name
    if OUT:
        page.screenshot(path=Path(OUT) / (name + '.png'), animations='disabled')


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(channel='chrome')
    page = browser.new_page(viewport=dict(width=1060, height=720), reduced_motion='reduce')
    page.set_default_timeout(8000)
    page.route('**/api/**', respond)
    page.route('https://**', lambda r: r.abort())
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' and '503' not in m.text else None)
    page.add_init_script("localStorage.setItem('mumu:auto-check-updates','false')")
    page.goto('http://127.0.0.1:5174')

    def button(label):
        return page.get_by_role('button', name=label, exact=True)

    def navigate(label):
        page.get_by_role('navigation', name='主导航').get_by_role('button', name=label, exact=True).click()

    button('稍后配置').click()
    with page.expect_response(lambda response: response.url.endswith('/api/onboarding') and response.request.method == 'PUT'):
        button('跳过，进入工作区').click()
    expect(page.locator('.startup-experience')).to_have_count(0)
    expect(button('选择平台')).to_be_visible()
    assert writes == ['/api/onboarding'], writes
    writes.clear()
    shot('welcome')
    button('选择平台').click()
    expect(button('授权账号')).to_be_visible()
    responses['/api/onboarding'] = dict(completed=True)
    responses['/api/accounts'] = [ACCOUNT]
    page.reload()
    expect(button('选择作业')).to_be_visible()
    search = page.get_by_label('搜索公司任务')
    search.fill('不存在')
    expect(page.get_by_text('没有匹配的任务')).to_be_visible()
    navigate('平台')
    page.get_by_label('搜索平台账号').fill('不存在')
    button('清除筛选').click()
    navigate('面板')
    expect(search).to_have_value('不存在')
    search.press('Escape')
    button('选择作业').click()
    first = page.get_by_label('选择作业：第一章练习')
    first.press('Space')
    expect(page.get_by_label('全选当前列表')).to_have_attribute('aria-checked', 'mixed')
    assert page.locator('.selection-toolbar .choice-box').evaluate('''box => {
        const mixed = getComputedStyle(box);
        const selected = getComputedStyle(document.querySelector('.assignment-row.selected .choice-box'));
        return mixed.backgroundColor === selected.backgroundColor && mixed.color !== mixed.backgroundColor;
    }''')
    page.get_by_label('选择作业：第二章实验').press('Space')
    query = page.get_by_label('搜索作业', exact=True)
    query.fill('第一章')
    expect(button('批量执行')).to_be_disabled()
    shot('selection')
    button('移出隐藏项').click()
    expect(button('批量执行')).to_be_enabled()
    button('撤销清除').click()
    expect(button('批量执行')).to_be_disabled()
    button('清除作业搜索').click()
    expect(query).to_be_focused()
    button('清除选择').click()
    expect(first).not_to_be_checked()
    button('撤销清除').click()
    expect(first).to_be_checked()
    button('画面与日志').click()
    page.locator('.inspector-bar').wait_for()
    shot('inspector')
    assert page.locator('.assignment-board').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    board = page.locator('.assignment-board')
    board.evaluate('e=>e.scrollTop=100')
    page.wait_for_function("document.querySelector('.assignment-board').scrollTop === 100")
    navigate('面板')
    expect(search).to_be_visible()
    navigate('作业')
    expect(board).to_be_visible()
    assert board.evaluate('e=>e.scrollTop') == 100
    button('收起画面与日志').click()
    failures.add('/api/learning/courses')
    responses['/api/learning/runs'] = [dict(id='run-1', account_id='demo', account_name='演示账号',
                                            course_id='class', course_name='操作系统', platform='chaoxing',
                                            status='running', progress=20, actions=['pause'])]
    navigate('网课')
    button('重新加载').wait_for()
    failures.clear()
    courses = responses['/api/learning/courses']
    responses['/api/learning/courses'] = []
    button('重新加载').click()
    button('查看所有年份').click()
    expect(page.get_by_text('点击“采集课程”更新列表。')).to_be_visible()
    expect(page.get_by_text('通过课程链接加入', exact=False)).to_have_count(0)
    responses['/api/learning/courses'] = courses
    page.get_by_label('网课采集范围').select_option(index=1)
    expect(page.locator('.learning-course-select')).to_be_visible()
    page.get_by_label('搜索网课').fill('未匹配')
    expect(page.get_by_text('没有匹配的课程')).to_be_visible()
    page.get_by_label('搜索网课').press('Escape')
    expect(page.locator('.learning-course-select')).to_be_visible()
    button('查看任务：操作系统').click()
    expect(page.locator('.learning-progress')).to_contain_text('20%')
    shot('course')
    assert not writes, writes
    failures.add('/api/attendance/qr-groups')
    navigate('签到')
    expect(page.get_by_text('扫码链接未能更新', exact=False)).to_be_visible()
    failures.clear()
    button('重新加载').click()
    expect(page.get_by_text('还没有扫码链接')).to_be_visible()
    button('打开签到域名设置').click()
    expect(page.locator('.application-settings-dialog')).to_be_visible()
    page.get_by_label('搜索设置').fill('zzzz')
    page.keyboard.press('Escape')
    expect(page.get_by_label('搜索设置')).to_have_value('')
    page.locator('.application-settings-sidebar').get_by_role('button', name='系统', exact=True).click()
    page.get_by_role('radio', name='亮色').click()
    page.keyboard.press('ArrowRight')
    expect(page.get_by_role('radio', name='暗色')).to_be_checked()
    page.evaluate('''() => {
        const save = Storage.prototype.setItem;
        Storage.prototype.setItem = function(key, value) {
            if (key === 'studio:appearance') throw new Error('denied');
            save.call(this, key, value);
        };
    }''')
    page.get_by_role('radio', name='亮色').click()
    expect(page.get_by_text('已恢复原设置', exact=False)).to_be_visible()
    expect(page.get_by_role('radio', name='暗色')).to_be_checked()
    page.keyboard.press('Escape')
    expect(button('打开签到域名设置')).to_be_focused()
    page.set_viewport_size(dict(width=1440, height=900))
    navigate('作业')
    expect(first).to_be_checked()
    shot('dark')
    failures.add('/api/health')
    expect(button('立即重试')).to_be_visible(timeout=10000)
    expect(button('批量执行')).to_be_disabled()
    failures.clear()
    button('立即重试').click()
    expect(button('批量执行')).to_be_enabled()
    expect(page.get_by_text('同步已恢复')).to_be_visible()
    responses['/api/accounts'].append(dict(ACCOUNT, id='second', name='第二账号'))
    second = page.locator('[data-account-id="second"] .account-select')
    second.wait_for(timeout=10000)
    pending = []
    page.route('**/api/jobs', lambda route: pending.append(route) if route.request.method == 'POST' else respond(route))
    page.locator('.assignment-start').first.click()
    expect(button('创建中…')).to_be_disabled()
    second.click()
    expect(page.get_by_label('选择作业：第二账号练习')).to_be_visible()
    expect(page.locator('.assignment-start')).to_be_enabled()
    assert len(pending) == 1
    pending[0].fulfill(status=503, json={'detail': '演示故障'})
    expect(page.locator('.error-strip')).to_contain_text('演示账号')
    expect(page.get_by_text('正在创建任务', exact=False)).not_to_be_visible()
    assert not errors, errors
    assert not writes, writes
    browser.close()
    print('PASS: onboarding, navigation, selection undo, partial failure, offline recovery, focus and theme rollback')
