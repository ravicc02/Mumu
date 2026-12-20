from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse, parse_qs

from bs4 import BeautifulSoup
from playwright.async_api import BrowserContext, Page, Error as PlaywrightError, async_playwright

from ...db import Database, utc_now
from ..runtime.browser import chrome_executable
from ..platforms.chaoxing_courses import enrich_courses, read_memberships, require_courses, select_courses
from .quiz_adapter import extract_questions
from .readiness import assess_questions


LOGIN_URL = (
    "https://passport2.chaoxing.com/login"
    "?fid=0&newversion=true&refer=https%3A%2F%2Fi.chaoxing.com"
)
WORK_LIST_BASE = "https://mooc1.chaoxing.com/mooc2/work/list"
COURSE_LIST_DATA_URL = "http://mooc1-1.chaoxing.com/visit/courselistdata"
logger = logging.getLogger('mumu.collection')


async def inspect_assignment(database: Database, assignment_id: str) -> dict[str, Any]:
    from ..learning.browser import LearningBrowser

    assignment = database.get_assignment(assignment_id)
    account = database.get_account(assignment["account_id"])
    browser = LearningBrowser({**account, "_task_id": "inspect-" + assignment_id}, headless=True)
    try:
        await browser.open()
        await browser.page.goto(assignment["task_url"], wait_until="domcontentloaded", timeout=45000)
        await browser.page.wait_for_timeout(700)
        inspected = await _inspect_submission_page(browser.page)
        database.update_assignment_assessment(assignment_id, inspected["assessment"])
        return database.get_assignment(assignment_id)
    finally:
        await browser.close()

_login_jobs: dict[str, asyncio.Task[None]] = {}
_login_status: dict[str, dict[str, Any]] = {}


def login_status(account_id: str) -> dict[str, Any]:
    return _login_status.get(account_id, {"status": "idle"})


def login_in_progress(account_id: str) -> bool:
    task = _login_jobs.get(account_id)
    return task is not None and not task.done()


def start_login(
    database: Database,
    account_id: str,
    settings: Any,
) -> dict[str, Any]:
    existing = _login_jobs.get(account_id)
    if existing and not existing.done():
        return {"status": "running"}
    lease_owner = f"auth:{account_id}"
    acquired, _ = database.acquire_resource_leases(
        owner_id=lease_owner,
        owner_kind="auth",
        resource_keys=[f"auth-write:{account_id}"],
        ttl_seconds=360,
    )
    if not acquired:
        return {"status": "running"}
    database.update_account(
        account_id,
        status="authorizing",
        last_login_error=None,
    )
    _login_status[account_id] = {"status": "starting"}
    task = asyncio.create_task(_login_account(database, account_id, settings))
    _login_jobs[account_id] = task
    return {"status": "starting"}


async def _login_account(database: Database, account_id: str, settings: Any) -> None:
    account = database.get_account(account_id)
    _login_status[account_id] = {
        "status": "waiting",
        "message": "请在打开的浏览器中完成登录",
    }
    login_context: BrowserContext | None = None
    try:
        async with async_playwright() as playwright:
            login_context = await playwright.chromium.launch_persistent_context(
                account["profile_dir"],
                headless=False,
                executable_path=str(chrome_executable()),
                viewport={"width": 1360, "height": 900},
                args=["--start-maximized"],
            )
            page = (
                login_context.pages[0]
                if login_context.pages
                else await login_context.new_page()
            )
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            deadline = asyncio.get_running_loop().time() + 300
            authenticated = False
            while asyncio.get_running_loop().time() < deadline:
                if await _verify_authenticated(login_context):
                    authenticated = True
                    break
                await asyncio.sleep(1.5)
            if not authenticated:
                raise TimeoutError("登录等待超时")
            await asyncio.sleep(1)
            storage_state = await login_context.storage_state()
            await login_context.close()
            login_context = None
            await asyncio.sleep(0.8)

            verify_browser = await playwright.chromium.launch(
                headless=True,
                executable_path=str(chrome_executable()),
            )
            try:
                verify_context = await verify_browser.new_context(storage_state=storage_state)
                if not await _verify_authenticated(verify_context):
                    raise RuntimeError("登录状态未能持久化，请重新登录")
                from ..accounts.identity import finish_chaoxing_authorization
                authorized = await finish_chaoxing_authorization(database, account_id, await verify_context.new_page())
            finally:
                await verify_browser.close()

            _login_status[account_id] = {
                "status": "success",
                "account_id": authorized["id"],
                "message": "授权已更新" if authorized["id"] != account_id else "授权完成",
            }
            if authorized["id"] != account_id:
                account_dir = settings.account_root(account_id).resolve()
                if account_dir.parent == settings.accounts_root.resolve() and account_dir.is_dir():
                    shutil.rmtree(account_dir, ignore_errors=True)
    except Exception as error:
        database.update_account(
            account_id,
            status="login_error",
            last_login_error=str(error),
        )
        _login_status[account_id] = {
            "status": "error",
            "message": str(error),
        }
    finally:
        database.release_resource_leases(f"auth:{account_id}")
        if login_context is not None:
            try:
                await login_context.close()
            except Exception:
                pass
        _login_jobs.pop(account_id, None)


def _is_authenticated_url(url: str) -> bool:
    return "passport" not in url.lower() and "login" not in url.lower()


async def _restore_storage_state(context: BrowserContext, path: str) -> int:
    state_path = Path(path)
    if not state_path.exists():
        return 0
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    cookies = state.get("cookies") or []
    if cookies:
        await context.add_cookies(cookies)
    return len(cookies)


async def _verify_authenticated(context: BrowserContext) -> bool:
    try:
        response = await context.request.get(
            "https://i.chaoxing.com/base?ws=1",
            timeout=15000,
            fail_on_status_code=False,
        )
        if "passport" in response.url.lower():
            return False
        text = await response.text()
        return "frame_content" in text or "我的课程" in text
    except Exception:
        return False


async def _fetch_text(context: BrowserContext, url: str) -> tuple[str, str]:
    response = await context.request.get(
        url,
        timeout=45000,
        fail_on_status_code=False,
    )
    text = await response.text()
    if not response.ok:
        raise RuntimeError(f"请求失败 {response.status}: {url}")
    parsed = urlparse(response.url)
    if "passport" in (parsed.hostname or "").lower() or "passport" in parsed.path.lower():
        raise RuntimeError("学习通登录态已失效")
    return response.url, text


async def _fetch_rendered_page(
    page: Page,
    url: str,
    wait_ms: int = 800,
) -> tuple[str, str]:
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(wait_ms)
    if "passport" in page.url.lower():
        raise RuntimeError("学习通登录态已失效")
    return page.url, await page.content()


async def _fetch_student_course_list(page: Page, url: str) -> tuple[str, str]:
    final_url, html = await _fetch_rendered_page(page, url, 1000)
    student_tab = page.locator('.course-tab .tab-item[coursetype="1"]')
    if await student_tab.count() and await student_tab.first.is_visible():
        current = await student_tab.first.evaluate("element => element.classList.contains('current')")
        if not current:
            # The portal may default to teaching, even for an authenticated student.
            async with page.expect_response(
                lambda response: urlparse(response.url).path.endswith('/visit/courselistdata')
                and response.request.method == 'POST', timeout=30000
            ) as requested:
                await student_tab.first.click()
            response = await requested.value
            if not response.ok:
                raise RuntimeError(f'切换“我学的课”失败（HTTP {response.status}），未将教师列表当作学生课程')
            try:
                await response.body()
            except PlaywrightError as error:
                raise RuntimeError('学生课程列表读取中断，请重试') from error
            await page.wait_for_function("""() => new Promise(resolve =>
                requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))""")
            if not await student_tab.first.evaluate("element => element.classList.contains('current')"):
                raise RuntimeError('未能确认当前为“我学的课”，请在平台核对课程入口')
            return page.url, await page.content()
    return final_url, html


async def _fetch_page_html(
    context: BrowserContext,
    page: Page,
    url: str,
    wait_ms: int = 800,
) -> tuple[str, str]:
    """优先直接请求页面 HTML，失败时回退真实渲染。

    课程页与作业列表页由服务端渲染，解析只依赖 BeautifulSoup，
    不需要等待脚本执行；回退保证页面结构变化时行为不变。
    """
    try:
        return await _fetch_text(context, url)
    except RuntimeError as error:
        if "登录态已失效" in str(error):
            raise
        logger.info(
            "HTTP page fetch failed, falling back to rendering",
            extra={
                "diagnostic_code": "collection.http_fallback",
                "diagnostic_data": {"url": url[:120], "error": str(error)[:200]},
            },
        )
    except Exception as error:
        logger.info(
            "HTTP page fetch error, falling back to rendering",
            extra={
                "diagnostic_code": "collection.http_fallback",
                "diagnostic_data": {"url": url[:120], "error": str(error)[:200]},
            },
        )
    return await _fetch_rendered_page(page, url, wait_ms)


async def _fetch_student_course_list_from_portal(
    page: Page,
    restored_cookies: int,
) -> tuple[str, str]:
    base_url, base_html = await _fetch_rendered_page(
        page,
        "https://i.chaoxing.com/base?ws=1",
        1800,
    )
    document = BeautifulSoup(base_html, "html.parser")
    frame = document.select_one("iframe#frame_content") or document.select_one(
        "iframe[src*='/visit/interaction']"
    )
    if not frame or not frame.get("src"):
        raise RuntimeError(
            "学习通登录态已失效，请重新登录"
            f"（最终地址：{base_url}，恢复 Cookie：{restored_cookies}，"
            f"页面长度：{len(base_html)}）"
        )
    course_list_url = _normalize_course_list_url(
        urljoin(base_url, frame.get("src"))
    )
    return await _fetch_student_course_list(page, course_list_url)


async def _fetch_course_list_html(
    context: BrowserContext,
    page: Page,
    restored_cookies: int,
) -> tuple[str, str]:
    """优先用课程列表接口，失败时回退门户页渲染。"""
    try:
        response = await context.request.post(
            COURSE_LIST_DATA_URL,
            form={
                "courseType": "1",
                "courseFolderId": "0",
                "courseFolderSize": "0",
            },
            timeout=45000,
            fail_on_status_code=False,
        )
        text = await response.text()
        if (
            response.ok
            and "course-name" in text
            and "passport" not in response.url.lower()
        ):
            return response.url, text
        logger.info(
            "Course list endpoint unusable, falling back to portal",
            extra={
                "diagnostic_code": "collection.course_list_fallback",
                "diagnostic_data": {"status": response.status, "length": len(text)},
            },
        )
    except Exception as error:
        logger.info(
            "Course list endpoint error, falling back to portal",
            extra={
                "diagnostic_code": "collection.course_list_fallback",
                "diagnostic_data": {"error": str(error)[:200]},
            },
        )
    return await _fetch_student_course_list_from_portal(page, restored_cookies)


async def _inspect_submission_page(page: Page) -> dict[str, Any]:
    controls = await page.locator(
        "button, a, input[type='button'], input[type='submit'], [role='button']"
    ).evaluate_all(
        """
        (elements) => elements
          .filter((element) => {
            const style = getComputedStyle(element);
            const rect = element.getBoundingClientRect();
            return style.display !== 'none'
              && style.visibility !== 'hidden'
              && rect.width > 0
              && rect.height > 0
              && !element.disabled;
          })
          .map((element) => (
            element.innerText
            || element.value
            || element.getAttribute('aria-label')
            || ''
          ).trim())
        """
    )
    text = _clean(await page.locator("body").inner_text())
    deadline_match = re.search(
        r"作答时间[:：]?\s*(\d{2}-\d{2}\s+\d{2}:\d{2}\s*至\s*\d{2}-\d{2}\s+\d{2}:\d{2})",
        text,
    )
    extracted = await extract_questions(page)
    return {
        "assessment": assess_questions(extracted),
        "finalTaskUrl": page.url,
        "deadlineText": deadline_match.group(1) if deadline_match else "",
        "submittable": (
            "/work/preview" not in page.url
            and any("提交" in item for item in controls)
        ),
    }


def _clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _semester_for(start_date: str) -> str:
    if not start_date:
        return ""
    parsed = datetime.strptime(start_date, "%Y-%m-%d")
    if parsed.month >= 8:
        return f"{parsed.year}-{parsed.year + 1}-1"
    if parsed.month >= 2:
        return f"{parsed.year - 1}-{parsed.year}-2"
    return f"{parsed.year - 1}-{parsed.year}-1"


def _parse_courses(html: str, base_url: str) -> list[dict[str, Any]]:
    document = BeautifulSoup(html, "html.parser")
    courses: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name_element in document.select("#courseList .course-name"):
        card = name_element.find_parent(class_="course")
        if card is None:
            card = name_element.find_parent(id=re.compile(r"^c_"))
        card_text = _clean(card.get_text(" ", strip=True) if card else "")
        date_match = re.search(r"开课时间：(\d{4}-\d{2}-\d{2})", card_text)
        link = card.select_one("a[href*='stucoursemiddle']") if card else None
        source = link.get("href") if link else ""
        url = urljoin(base_url, source) if source else ""
        if not url:
            continue
        query = parse_qs(urlparse(url).query)
        key = f"{query.get('courseid', [''])[0]}_{query.get('clazzid', [''])[0]}"
        if key in seen:
            continue
        seen.add(key)
        courses.append(
            {
                "courseId": query.get("courseid", [""])[0],
                "classId": query.get("clazzid", [""])[0],
                "cpi": query.get("cpi", [""])[0],
                "courseName": name_element.get("title")
                or _clean(name_element.get_text()),
                "startDate": date_match.group(1) if date_match else "",
                "ended": "课程已结束" in card_text,
                "retired": "已退课" in card_text,
                "url": url,
            }
        )
    return courses


async def select_student_courses(context, student_courses, year, *, allow_fallback, include_unknown_year=False):
    membership = await read_memberships(context.request) if student_courses else []
    courses = enrich_courses(student_courses, membership or [], today=datetime.now().date())
    selection = select_courses(courses, year, allow_fallback=allow_fallback, include_unknown_year=include_unknown_year)
    require_courses(courses, selection, year, membership_verified=membership is not None)
    return replace(selection, membership_verified=membership is not None)


def _hidden_value(document: BeautifulSoup, element_id: str) -> str:
    element = document.select_one(f"#{element_id}")
    return str(element.get("value", "")) if element else ""


def _build_work_url(
    document: BeautifulSoup,
    response_url: str,
    course: dict[str, Any],
) -> str:
    query = parse_qs(urlparse(response_url).query)
    course_id = _hidden_value(document, "courseid") or query.get("courseid", [""])[0]
    class_id = _hidden_value(document, "clazzid") or query.get("clazzid", [""])[0]
    cpi = _hidden_value(document, "cpi") or query.get("cpi", [""])[0]
    timestamp = _hidden_value(document, "t") or query.get("t", [""])[0]
    student_enc = _hidden_value(document, "enc") or query.get("enc", [""])[0]
    work_enc = _hidden_value(document, "workEnc")
    if not all((course_id, class_id, cpi, timestamp, student_enc, work_enc)):
        raise RuntimeError("课程页缺少作业列表参数")
    return (
        f"{WORK_LIST_BASE}?courseId={course_id}&classId={class_id}"
        f"&cpi={cpi}&ut=s&t={timestamp}&stuenc={student_enc}&enc={work_enc}"
    )


def _normalize_course_list_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.hostname != "kb.chaoxing.com":
        return url
    session_key = parse_qs(parsed.query).get("s", [""])[0]
    if not session_key:
        return url
    return (
        "https://mooc1-2.chaoxing.com/visit/interaction?s="
        + session_key
    )


def _parse_assignments(document: BeautifulSoup) -> list[dict[str, Any]]:
    assignments = []
    for row in document.select("li"):
        status_element = row.select_one(".status")
        status = _clean(status_element.get_text() if status_element else "")
        if status not in {"未交", "未完成", "已完成", "待互评"}:
            continue
        title_element = row.select_one("p.overHidden2")
        task_url = row.get("data", "")
        query = parse_qs(urlparse(task_url).query)
        title = _clean(
            title_element.get_text() if title_element else row.get("aria-label", "")
        ).split(";")[0]
        assignments.append(
            {
                "title": title,
                "status": "unfinished" if status in {"未交", "未完成"} else status,
                "statusRaw": status,
                "timeText": _clean(
                    row.select_one(".time").get_text()
                    if row.select_one(".time")
                    else ""
                ),
                "taskUrl": task_url,
                "workId": query.get("workId", [""])[0],
            }
        )
    return assignments


def _inspect_submission(document: BeautifulSoup, final_url: str) -> dict[str, Any]:
    control_texts = [
        _clean(element.get_text() or element.get("value", ""))
        for element in document.select(
            "button, a, input[type='button'], input[type='submit'], [role='button']"
        )
    ]
    has_submit = any("提交" in text for text in control_texts)
    has_start = any(
        term in text
        for text in control_texts
        for term in ("开始答题", "继续答题", "作答")
    )
    text = _clean(document.get_text(" ", strip=True))
    deadline_match = re.search(
        r"作答时间[:：]?\s*(\d{2}-\d{2}\s+\d{2}:\d{2}\s*至\s*\d{2}-\d{2}\s+\d{2}:\d{2})",
        text,
    )
    return {
        "finalTaskUrl": final_url,
        "deadlineText": deadline_match.group(1) if deadline_match else "",
        "submittable": "/work/preview" not in final_url and (has_submit or has_start),
    }


async def collect_assignments(
    database: Database,
    account_id: str,
    academic_year: int,
    run_id: str | None = None,
    progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    *,
    allow_fallback: bool = True,
) -> dict[str, Any]:
    account = database.get_account(account_id)
    if account["status"] != "ready":
        raise RuntimeError("账号尚未授权，请先通过“刷新 Cookie”完成学习通登录")
    state_file = Path(account["storage_state_path"])
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, executable_path=str(chrome_executable()))
        try:
            try:
                context = await browser.new_context(
                    storage_state=str(state_file),
                    viewport={"width": 1440, "height": 1000},
                )
            except (OSError, ValueError) as error:
                raise RuntimeError("学习通授权快照缺失或无法读取，请刷新 Cookie") from error
            page = await context.new_page()
            restored_cookies = len(await context.cookies())
            course_list_url, course_html = await _fetch_course_list_html(
                context,
                page,
                restored_cookies,
            )
            student_courses = _parse_courses(course_html, course_list_url)
            selection = await select_student_courses(context, student_courses, academic_year, allow_fallback=allow_fallback)
            courses = selection.courses
            logger.info('Student course list filtered', extra={'diagnostic_code':'collection.student_courses', 'diagnostic_data':{
                'account_id':account_id, 'run_id':run_id, 'academic_year':academic_year, 'student_courses':len(student_courses),
                'matched_courses':len(courses), 'ended_courses':sum(bool(item['ended']) for item in student_courses),
                'missing_start_date':sum(not item['startDate'] for item in student_courses)}})
            selected_classes = [(course['courseId'], course['classId']) for course in courses]
            cache_years = database.seed_assignment_course_years(
                account_id, {course['academicYear'] for course in courses},
                selected_classes + list(selection.unavailable)) if run_id else set()

            collected: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            processed_courses = 0
            if progress is not None:
                await progress({
                    "progress": 10,
                    "current_course": "",
                    "total_courses": len(courses),
                    "processed_courses": 0,
                    "failed_courses": 0,
                })
            for index, course in enumerate(courses):
                if progress is not None:
                    await progress({
                        "progress": min(95, 10 + int(index / len(courses) * 85)),
                        "current_course": course["courseName"],
                        "total_courses": len(courses),
                        "processed_courses": processed_courses,
                        "failed_courses": len(errors),
                    })
                try:
                    course_response_url, course_page_html = await _fetch_page_html(
                        context,
                        page,
                        course["url"],
                        800,
                    )
                    course_document = BeautifulSoup(course_page_html, "html.parser")
                    work_url = _build_work_url(
                        course_document, course_response_url, course
                    )
                    _, work_html = await _fetch_page_html(
                        context,
                        page,
                        work_url,
                        1000,
                    )
                    work_document = BeautifulSoup(work_html, "html.parser")
                    for assignment in _parse_assignments(work_document):
                        assignment.update(
                            {
                                "accountId": account_id,
                                "platform": "chaoxing",
                                "academicYear": course["academicYear"],
                                "semester": _semester_for(course["startDate"]),
                                "courseName": course["courseName"],
                                "courseId": course["courseId"],
                                "classId": course["classId"],
                            }
                        )
                        if assignment["statusRaw"] in {"未交", "未完成"}:
                            final_url, _ = await _fetch_rendered_page(
                                page,
                                assignment["taskUrl"],
                                800,
                            )
                            assignment.update(await _inspect_submission_page(page))
                        else:
                            assignment.update(
                                {
                                    "finalTaskUrl": assignment["taskUrl"],
                                    "deadlineText": "",
                                    "submittable": False,
                                }
                            )
                        from .availability import assignment_expired
                        if assignment_expired(assignment):
                            assignment["submittable"] = False
                        assignment_id = database.upsert_assignment(
                            account_id,
                            "chaoxing",
                            assignment,
                            None,
                            run_id=run_id,
                        )
                        assignment["id"] = assignment_id
                        collected.append(assignment)
                    processed_courses += 1
                except Exception as error:
                    errors.append({
                        "course_id": course.get("courseId", ""),
                        "class_id": course.get("classId", ""),
                        "course_name": course.get("courseName", ""),
                        "error": str(error),
                    })
                    continue
            database.update_account(
                account_id,
                status="ready",
                last_login_at=utc_now(),
                last_login_error=None,
            )
            if progress is not None:
                await progress({
                    "progress": 95,
                    "current_course": "",
                    "total_courses": len(courses),
                    "processed_courses": processed_courses,
                    "failed_courses": len(errors),
                })
            return {
                "assignments": collected,
                "fallback": selection.fallback,
                "scope_complete": selection.membership_verified and not selection.fallback,
                "selected_classes": selected_classes,
                "unavailable_classes": selection.unavailable,
                "cache_years": cache_years,
                "total_courses": len(courses),
                "processed_courses": processed_courses,
                "failed_courses": len(errors),
                "failed_course_ids": [
                    item["course_id"]
                    for item in errors
                    if item.get("course_id")
                ],
                "errors": errors,
            }
        except Exception as error:
            message = str(error)
            if "登录态已失效" in message or "Cookie" in message:
                database.update_account(
                    account_id,
                    status="login_error",
                    last_login_error="学习通登录态已失效，请重新登录",
                )
            raise
        finally:
            await browser.close()


async def refresh_session(
    database: Database,
    account_id: str,
) -> dict[str, Any]:
    account = database.get_account(account_id)
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            account["profile_dir"],
            headless=True,
            executable_path=str(chrome_executable()),
            viewport={"width": 1440, "height": 1000},
        )
        try:
            await _restore_storage_state(context, account["storage_state_path"])
            if not await _verify_authenticated(context):
                database.update_account(
                    account_id,
                    status="login_error",
                    last_login_error="Cookie 已失效，请重新授权登录",
                )
                return {
                    "ok": False,
                    "status": "login_error",
                    "message": "Cookie 已失效，请重新授权登录",
                }
            from ..accounts.identity import save_identity
            await save_identity(database,account_id,await context.new_page())
            await context.storage_state(path=account["storage_state_path"])
            database.update_account(
                account_id,
                status="ready",
                last_login_at=utc_now(),
                last_login_error=None,
            )
            return {
                "ok": True,
                "status": "ready",
                "message": "Cookie 已验证并刷新",
            }
        finally:
            await context.close()
