"""登录验收的浏览器端：打开应用发起的登录地址，填写表单并提交，输出回调页面的文字。

用法：python scripts/accept_login_browser.py <登录地址> <login|register> <邮箱> <密码>
"""
import sys
from playwright.sync_api import sync_playwright

url, mode, email, password = sys.argv[1:5]
with sync_playwright() as p:
    browser = p.chromium.launch(channel='chrome', headless=True)
    page = browser.new_page()
    page.goto(url)
    page.locator('form[data-state=form]').wait_for()
    page.locator(f'[data-mode={mode}]').click()
    page.fill('#email', email)
    page.fill('#password', password)
    page.locator('[data-submit]').click()
    try:
        page.wait_for_url('http://127.0.0.1:*/callback*', timeout=15000)
        print('callback:', page.inner_text('body').replace('\n', ' '))
    except Exception:
        print('form-error:', page.locator('[data-form-error], .field-error:not([hidden])').first.inner_text())
    browser.close()
