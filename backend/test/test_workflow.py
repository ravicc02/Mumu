from __future__ import annotations

import asyncio
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.config import Settings
from app.db import Database
from app.events import EventHub
from app.services.tasks import runner as runner
from app.services.tasks.state import annotate_queues, available_job_actions
from app.services.assignments.quiz_adapter import QuizAnswer, QuizAnswerSheet


def fixture(root):
    settings = Settings(data_root=Path(root), openai_base_url="https://example.test/v1", openai_api_key="test-key", openai_model="test-model")
    settings.ensure_directories()
    db = Database(settings)
    db.initialize()
    account = db.create_account("test", "chaoxing", settings)
    db.update_account(account["id"], status="ready")
    assignment = db.upsert_assignment(account["id"], "chaoxing", {
        "title": "workflow test", "taskUrl": "https://example.test/work?workId=one",
        "workId": "one", "courseId": "course", "classId": "class", "submittable": True,
    }, settings)
    job = db.create_job(account["id"], assignment, False, True)
    return settings, db, account, job


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_holds_the_result_of_an_inflight_operation(self):
        control = runner.JobControl()
        started, finished = asyncio.Event(), asyncio.Event()
        async def operation():
            started.set()
            await finished.wait()
            return 7
        task = asyncio.create_task(control.run(operation))
        await started.wait()
        control.resume_event.clear()
        control.paused_event.set()
        finished.set()
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), .03)
        control.paused_event.clear()
        control.resume_event.set()
        self.assertEqual(await task, 7)

    async def test_stop_cancels_inflight_generation(self):
        control = runner.JobControl()
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def operation():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        task = asyncio.create_task(control.run(operation))
        await started.wait()
        control.stop_requested = True
        control.stop_event.set()
        control.resume_event.set()
        with self.assertRaises(runner.JobStopped):
            await task
        self.assertTrue(cancelled.is_set())

    async def test_paused_queued_job_does_not_hold_the_account_lock(self):
        control, lock = runner.JobControl(), asyncio.Lock()
        await lock.acquire()
        task = asyncio.create_task(runner._acquire_account_lock(lock, control))
        control.resume_event.clear()
        control.paused_event.set()
        lock.release()
        await asyncio.wait_for(lock.acquire(), .1)
        self.assertFalse(task.done())
        lock.release()
        control.paused_event.clear()
        control.resume_event.set()
        await asyncio.wait_for(task, .1)
        self.assertTrue(lock.locked())
        lock.release()

    async def test_stop_while_waiting_does_not_leak_an_account_lock(self):
        control, lock = runner.JobControl(), asyncio.Lock()
        await lock.acquire()
        task = asyncio.create_task(runner._acquire_account_lock(lock, control))
        control.stop_requested = True
        control.stop_event.set()
        lock.release()
        with self.assertRaises(runner.JobStopped):
            await task
        self.assertFalse(lock.locked())

    async def test_structured_fill_pauses_between_units(self):
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "running")
            job = {**job, "task_url": "https://example.test/mooc2/work/task", "interactive": False}
            control = runner.JobControl()
            first, second = asyncio.Event(), asyncio.Event()
            session = type("Session", (), {"navigate_to": AsyncMock(), "get_current_page": AsyncMock(return_value=object())})()
            units = [{"unit_id": str(i), "kind": "long", "type": "简答", "text": "简述算法的特征", "fields": [{}]} for i in (1, 2)]
            sheet = QuizAnswerSheet(answers=[QuizAnswer(unit_id=str(i), values=[f"answer-{i}"]) for i in (1, 2)])
            written = []
            async def fill(page, answer_sheet):
                answer = answer_sheet.answers[0]
                written.append(answer.unit_id)
                if answer.unit_id == "2": second.set()
                return [{"unit_id": answer.unit_id, "field_values": answer.values}]
            async def emit(kind, message, data=None):
                if kind == "quiz_unit_filled" and data["filled_count"] == 1:
                    control.resume_event.clear(); control.paused_event.set(); first.set()
            with patch.object(runner, "extract_questions", AsyncMock(return_value={"question_count": 2, "unit_count": 2, "units": units})), patch.object(runner, "generate_answers", AsyncMock(return_value=sheet)), patch.object(runner, "fill_answers", fill), patch.object(runner.asyncio, "sleep", AsyncMock()):
                task = asyncio.create_task(runner._run_structured_chaoxing_quiz(db, job, session, object(), emit, control))
                await asyncio.wait_for(first.wait(), 1)
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(second.wait(), .03)
                self.assertEqual(written, ["1"])
                control.paused_event.clear(); control.resume_event.set()
                result = await task
            self.assertEqual(result["filled_count"], 2)
            self.assertEqual(db.get_job(job["id"])["completed_units"], 2)


class StateTests(unittest.TestCase):
    def test_history_and_queue_order_use_timezones_instead_of_timestamp_text(self):
        with tempfile.TemporaryDirectory() as root:
            _, db, account, first = fixture(root)
            db.transition_job(first["id"], "stopped")
            db.update_job(first["id"], created_at="2026-11-11T17:00:00+08:00")
            second = db.create_job(account["id"], first["assignment_id"], False, parent_job_id=first["id"], attempt=2)
            db.update_job(second["id"], created_at="2026-11-11T10:00:00+00:00")
            self.assertEqual(db.list_jobs()[0]["id"], second["id"])
            self.assertEqual(db.next_attempt_for_assignment(first["assignment_id"]), (second["id"], 3))
            queue = annotate_queues([
                {"id": "later", "account_id": "a", "status": "queued", "created_at": "2026-11-11T10:00:00Z"},
                {"id": "earlier", "account_id": "a", "status": "queued", "created_at": "2026-11-11T17:00:00+08:00"},
            ])
            self.assertEqual(queue[0]["queue_position"], 2)
            self.assertEqual(queue[1]["queue_position"], 1)
            self.assertTrue(all(item["blocked_by_job_id"] is None for item in queue))

    def test_stop_and_complete_cannot_both_win(self):
        with tempfile.TemporaryDirectory() as root:
            _, db, _, job = fixture(root)
            db.transition_job(job["id"], "running")
            barrier = Barrier(2)
            def transition(status):
                barrier.wait()
                try:
                    db.transition_job(job["id"], status, **({"submission_status": "submitted_verified"} if status == "completed" else {}))
                    return True
                except ValueError:
                    return False
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(transition, ["stopping", "completed"]))
            self.assertEqual(sum(results), 1)

    def test_actions_differ_for_review_incomplete_and_unknown_submission(self):
        base = {"status": "needs_intervention", "submission_status": "filled_pending_review", "interactive": True}
        review = available_job_actions(base, controlled=False, browser=True, retained=True)
        self.assertNotIn("continue", review)
        self.assertIn("confirm_submitted", review)
        incomplete = available_job_actions({**base, "status": "incomplete"}, controlled=False, browser=True, retained=True)
        self.assertIn("continue", incomplete)
        unknown = available_job_actions({**base, "status": "incomplete", "submission_status": "submission_unknown"}, controlled=False, browser=True, retained=True)
        self.assertNotIn("continue", unknown)
        self.assertNotIn("retry", unknown)
        self.assertIn("confirm_not_submitted", unknown)

    def test_infrastructure_failure_before_answering_can_retry_without_manual_review(self):
        base = {
            "status": "interrupted",
            "submission_status": "submission_unknown",
            "interactive": True,
            "error": "浏览器页面失败：读取或截图超时，最后页面 about:blank",
        }
        retryable = available_job_actions(
            {**base, "progress": 1, "completed_units": 0}, controlled=False, browser=False, retained=False
        )
        self.assertIn("retry", retryable)
        self.assertIn("confirm_not_submitted", retryable)
        # 已写入部分答案的任务仍然要求人工核对，不自动重提。
        written = available_job_actions(
            {**base, "progress": 5, "completed_units": 2}, controlled=False, browser=False, retained=False
        )
        self.assertNotIn("retry", written)
        # 进入提交阶段后的未知结果不属于基础设施失败，同样不得自动重试。
        submitted = available_job_actions(
            {**base, "error": "提交动作已执行，但无法确认题目页面状态", "progress": 1, "completed_units": 0},
            controlled=False, browser=False, retained=False,
        )
        self.assertNotIn("retry", submitted)
        annotated = annotate_queues([{
            "id": "j1", "account_id": "a1", "assignment_id": "as1", "status": "interrupted",
            "created_at": "2026-01-01", "submission_status": "submission_unknown",
            "error": base["error"], "progress": 1, "completed_units": 0,
            "actions": ["retry", "confirm_not_submitted"],
        }])[0]
        self.assertIn("retry", annotated["actions"])

    def test_retained_browser_does_not_block_another_task_of_the_same_account(self):
        jobs = [
            {"id": "next", "account_id": "one", "status": "queued", "created_at": "2026-01-02", "assignment_title": "next"},
            {"id": "review", "account_id": "one", "status": "needs_intervention", "browser_retained": 1, "created_at": "2026-01-01", "assignment_title": "pending review"},
        ]
        queued = annotate_queues(jobs)[0]
        self.assertIsNone(queued["blocked_by_job_id"])
        self.assertIn("独立任务浏览器", queued["waiting_reason"])

    def test_submission_evidence_must_match_the_assignment(self):
        self.assertTrue(runner._same_assignment("https://a.chaoxing.com/work?workId=one&classId=c", "https://b.chaoxing.com/result?workId=one&classId=c"))
        self.assertFalse(runner._same_assignment("https://a.chaoxing.com/work?workId=one", "https://a.chaoxing.com/result?workId=other"))
        self.assertFalse(runner._same_assignment("https://a.chaoxing.com/work?workId=one&classId=c", "https://a.chaoxing.com/result?workId=one&classId=d"))
        self.assertFalse(runner._same_assignment("https://example.test/work", "https://example.test/unrelated"))

    def test_history_review_cannot_overwrite_a_new_active_task_or_downgrade_completed(self):
        with tempfile.TemporaryDirectory() as root:
            _, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            newer = db.create_job(account["id"], job["assignment_id"], False, parent_job_id=job["id"], attempt=2)
            with self.assertRaisesRegex(RuntimeError, "新任务"):
                db.update_submission_status(job["id"], "submitted_verified")
            db.transition_job(newer["id"], "stopped")
            completed = db.update_submission_status(job["id"], "submitted_verified")
            self.assertEqual(completed["status"], "completed")
            with self.assertRaisesRegex(RuntimeError, "不能修改"):
                db.update_submission_status(job["id"], "not_submitted")


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def test_websocket_replays_only_new_events_and_releases_idle_subscription(self):
        from app import main
        with tempfile.TemporaryDirectory() as root:
            _, db, _, job = fixture(root)
            first = db.add_event(job["id"], "queued", "first")
            second = db.add_event(job["id"], "status", "second")
            hub = EventHub()
            disconnected, sent = asyncio.Event(), asyncio.Event()
            payloads = []
            class Socket:
                async def accept(self): pass
                async def receive(self):
                    await disconnected.wait()
                    return {"type": "websocket.disconnect"}
                async def send_json(self, payload):
                    payloads.append(payload)
                    sent.set()
            with patch.object(main, "database", db), patch.object(main, "event_hub", hub):
                task = asyncio.create_task(main.job_websocket(Socket(), job["id"], after_id=first["id"]))
                await asyncio.wait_for(sent.wait(), 1)
                self.assertEqual([event["id"] for event in payloads], [second["id"]])
                disconnected.set()
                await asyncio.wait_for(task, 1)
                self.assertFalse(hub._subscribers)
                payloads.clear()
                await asyncio.wait_for(main.job_websocket(Socket(), job["id"], after_id=second["id"]), 1)
                self.assertFalse(payloads)
                self.assertFalse(hub._subscribers)

    async def test_slow_subscriber_is_bounded_and_receives_a_resync_marker(self):
        hub = EventHub()
        queue = hub.subscribe("job")
        for number in range(300):
            await hub.publish("job", {"id": number, "kind": "step"})
        self.assertLessEqual(queue.qsize(), 256)
        events = []
        while not queue.empty(): events.append(queue.get_nowait())
        self.assertTrue(any(event["kind"] == "resync_required" for event in events))
        self.assertEqual(events[-1]["id"], 299)


class RetainedWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await runner.close_preserved_sessions()

    async def test_manual_continue_keeps_the_same_browser_then_review_releases_it(self):
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "running")
            db.transition_job(job["id"], "incomplete", submission_status="partial_pending_review", browser_retained=1)
            lock = asyncio.Lock()
            await lock.acquire()
            session = type("Session", (), {"kill": AsyncMock(), "get_current_page_url": AsyncMock(return_value=job["task_url"])})()
            preserved = runner.PreservedSession(session, None, lock)
            runner._intervention_sessions[job["id"]] = preserved
            runner._job_sessions[job["id"]] = session
            hub = EventHub()
            with patch.object(runner, "start_job") as start:
                continued = await runner.continue_job_intervention(db, hub, settings, job["id"])
            self.assertEqual(continued["status"], "running")
            self.assertIs(start.call_args.kwargs["reused_session"], preserved)
            captured = {}

            class History:
                def final_result(self): return "全部题目已经填写，等待审核"
                def is_successful(self): return True
                def model_dump(self, **kwargs): return {"result": "filled"}

            class Agent:
                def __init__(self, **kwargs): captured.update(kwargs)
                async def run(self, max_steps, on_step_start):
                    await on_step_start(self)
                    return History()

            with patch.object(runner, "Agent", Agent), patch.object(runner, "_build_agent_llm", return_value=object()), patch.object(runner, "save_assignment_draft", AsyncMock(return_value={"saved": True})), patch.object(runner, "_capture_screenshot", AsyncMock(return_value=(b"png", job["task_url"]))), patch.object(runner, "_launch_chrome", AsyncMock(side_effect=AssertionError("must reuse browser"))) as launch, patch.object(runner, "_run_structured_chaoxing_quiz", AsyncMock()) as structured, patch.object(runner, "send_completion_notification", AsyncMock(return_value={})):
                await runner.run_job(db, hub, settings, job["id"], reused_session=preserved)
                launch.assert_not_awaited()
                structured.assert_not_awaited()
                self.assertFalse(captured["directly_open_url"])
                self.assertIn("不要重新打开作业", captured["task"])
                self.assertEqual(db.get_job(job["id"])["status"], "needs_intervention")
                self.assertTrue(lock.locked())
                reviewed = await runner.review_job_submission(db, hub, job["id"], "filled_verified")
                self.assertEqual(reviewed["status"], "needs_intervention")
                self.assertTrue(lock.locked())
                completed = await runner.review_job_submission(db, hub, job["id"], "submitted_verified")
            self.assertEqual(completed["status"], "completed")
            self.assertFalse(lock.locked())
            self.assertFalse(db.has_active_job(account["id"]))
            session.kill.assert_awaited_once()

    async def test_retry_closes_only_its_own_preserved_browser(self):
        with tempfile.TemporaryDirectory() as root:
            _, db, account, job = fixture(root)
            db.transition_job(job["id"], "running")
            db.transition_job(job["id"], "incomplete", submission_status="partial_pending_review", browser_retained=1)
            lock = asyncio.Lock()
            await lock.acquire()
            session = type("Session", (), {"kill": AsyncMock()})()
            runner._intervention_sessions[job["id"]] = runner.PreservedSession(session, None, lock)
            runner._job_sessions[job["id"]] = session
            await runner.prepare_job_retry(db, job["id"])
            self.assertFalse(lock.locked())
            self.assertEqual(db.get_job(job["id"])["status"], "incomplete")
            self.assertEqual(db.get_job(job["id"])["browser_retained"], 0)
            retry = db.create_job(account["id"], job["assignment_id"], False, parent_job_id=job["id"], attempt=2)
            self.assertEqual(retry["attempt"], 2)
            self.assertTrue(db.has_active_job(account["id"]))


class ApiWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_task_and_retry_cannot_bypass_submission_review(self):
        import httpx
        from app import main
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "interrupted", submission_status="submission_unknown")
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), patch.object(main, "start_job") as start:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    for url, body in [("/api/jobs", {"assignment_id": job["assignment_id"]}), (f"/api/jobs/{job['id']}/retry", {})]:
                        response = await client.post(url, json=body)
                        self.assertEqual(response.status_code, 409, response.text)
                        self.assertIn("提交状态", response.json()["detail"])
                    db.update_submission_status(job["id"], "not_submitted")
                    newer = db.create_job(account["id"], job["assignment_id"], False, parent_job_id=job["id"], attempt=2)
                    db.transition_job(newer["id"], "stopped")
                    db.update_submission_status(job["id"], "submitted_verified")
                    for url, body in [("/api/jobs", {"assignment_id": job["assignment_id"]}), (f"/api/jobs/{newer['id']}/retry", {})]:
                        response = await client.post(url, json=body)
                        self.assertEqual(response.status_code, 409, response.text)
                        self.assertIn("完成并提交", response.json()["detail"])
                start.assert_not_called()

    async def test_assignment_collection_blocks_only_its_own_kind_while_learning_and_execution_run(self):
        import httpx
        from app import main
        from app.services.accounts import concurrency
        from app.services.learning.store import LearningStore
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            learning_store = LearningStore(db)
            learning_store.initialize()
            course, = learning_store.upsert_courses(account["id"], [{
                "courseId": "course", "classId": "class", "courseName": "Parallel test",
                "url": "https://mooc1.chaoxing.com/mycourse/studentstudy",
            }], 0)
            collecting = asyncio.Event()
            finish_collection = asyncio.Event()

            async def collect(*args, **kwargs):
                collecting.set()
                await finish_collection.wait()
                return {"assignments": [], "total_courses": 0, "processed_courses": 0,
                        "failed_courses": 0, "errors": []}

            adapter = SimpleNamespace(collect_assignments=AsyncMock(side_effect=collect))
            discovery = SimpleNamespace(courses=[], fallback=False, unavailable=[])
            learning_browser = SimpleNamespace(
                open=AsyncMock(), close=AsyncMock(),
                discover_courses=AsyncMock(return_value=discovery),
            )
            with (
                patch.object(main, "database", db),
                patch.object(main, "effective_settings", return_value=settings),
                patch.object(main.platform_registry, "get", return_value=adapter),
                patch.object(main.learning_service, "browser_factory", return_value=learning_browser),
                patch.object(main.preview_manager, "screenshot", AsyncMock(return_value={"image": "test"})),
                patch.object(main, "start_job", side_effect=lambda *args: db.transition_job(args[-1], "running")) as start,
                patch.object(main.learning_service, "_launch_run", side_effect=lambda run_id:
                    learning_store.update(run_id, status="running")) as start_learning,
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    collection = asyncio.create_task(client.post(f"/api/accounts/{account['id']}/collect"))
                    try:
                        await asyncio.wait_for(collecting.wait(), 5)
                        original_run, = db.list_collection_runs(account["id"])
                        # 账号预览/交互浏览器属原先受保护的范围，采集进行中仍返回 409（本次未放宽）。
                        preview = await client.get(f"/api/accounts/{account['id']}/preview")
                        self.assertEqual(preview.status_code, 409, preview.text)
                        # 账号级操作（登录、删除、数据维护）仍被同一账号的采集挡住。
                        login = await client.post(f"/api/accounts/{account['id']}/login")
                        self.assertEqual(login.status_code, 409, login.text)
                        self.assertIn("采集", login.json()["detail"])
                        # 同类采集重复会被拒绝。
                        duplicate = await client.post(f"/api/accounts/{account['id']}/collect")
                        self.assertEqual(duplicate.status_code, 409, duplicate.text)
                        self.assertIn("采集", duplicate.json()["detail"])
                        # 跨业务采集（网课）与作业采集并行，不再互相 409。
                        learning_collect = await client.post(f"/api/learning/accounts/{account['id']}/collect")
                        self.assertEqual(learning_collect.status_code, 200, learning_collect.text)
                        learning_browser.discover_courses.assert_awaited_once()
                        learning_browser.close.assert_awaited_once()
                        # 采集期间执行仍可入队并启动：执行入队从不检查采集锁（作业/网课执行各自开独立任务浏览器、走全局名额）。
                        started_jobs = []
                        for url, payload in [
                            ("/api/jobs", {"assignment_id": job["assignment_id"]}),
                            (f"/api/jobs/{job['id']}/retry", {}),
                        ]:
                            response = await client.post(url, json=payload)
                            self.assertEqual(response.status_code, 200, response.text)
                            created = response.json()
                            start.assert_called_with(db, main.event_hub, settings, created["id"])
                            self.assertEqual(db.get_job(created["id"])["status"], "running")
                            started_jobs.append(created["id"])
                            if url == "/api/jobs":
                                db.transition_job(created["id"], "stopped")
                                db.release_resource_leases(created["id"])
                        response = await client.post("/api/learning/runs", json={"course_id": course["id"]})
                        self.assertEqual(response.status_code, 200, response.text)
                        run_id = response.json()["id"]
                        await main.orchestrator.dispatch()
                        start_learning.assert_called_once_with(run_id)
                        self.assertEqual(learning_store.run(run_id)["status"], "running")
                        self.assertEqual(db.get_job(started_jobs[-1])["status"], "running")
                        self.assertEqual(db.list_collection_runs(account["id"]), [original_run])
                        self.assertTrue(concurrency.collection_busy(
                            concurrency.KIND_ASSIGNMENT_COLLECTION, account["id"]))
                        self.assertFalse(concurrency.collection_busy(
                            concurrency.KIND_LEARNING_COLLECTION, account["id"]))
                    finally:
                        finish_collection.set()
                        result = await asyncio.wait_for(collection, 5)
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(db.get_collection_run(original_run["id"])["status"], "success")
                    self.assertEqual(learning_store.run(run_id)["status"], "running")
                    self.assertEqual(db.get_job(started_jobs[-1])["status"], "running")
                    adapter.collect_assignments.assert_awaited_once()

    async def test_assignment_and_learning_collection_can_run_during_an_active_job(self):
        import httpx
        from app import main
        from app.services.learning.store import LearningStore
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            LearningStore(db).initialize()
            db.transition_job(job["id"], "running")
            report = {"assignments": [], "total_courses": 0, "processed_courses": 0,
                      "failed_courses": 0, "errors": []}
            adapter = SimpleNamespace(collect_assignments=AsyncMock(return_value=report))
            browser = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), discover_courses=AsyncMock(
                return_value=SimpleNamespace(courses=[], fallback=False, unavailable=[])))
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), patch.object(main.platform_registry, "get", return_value=adapter), patch.object(main.learning_service, "browser_factory", return_value=browser):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    for url in [
                        f"/api/accounts/{account['id']}/collect",
                        f"/api/learning/accounts/{account['id']}/collect",
                    ]:
                        with self.subTest(url=url):
                            response = await client.post(url)
                            self.assertEqual(response.status_code, 200, response.text)
                adapter.collect_assignments.assert_awaited_once()
                browser.discover_courses.assert_awaited_once()
                browser.close.assert_awaited_once()
                self.assertEqual(db.get_job(job["id"])["status"], "running")

    async def test_same_account_assignment_and_learning_collections_run_concurrently(self):
        # 核心回归：同一学习通账号的作业采集与网课采集并行进行时都不报 409，
        # 各自走自己的采集锁与浏览器，互不接管；作业采集不占用账号预览浏览器。
        import httpx
        from app import main
        from app.services.accounts import concurrency
        from app.services.learning.store import LearningStore
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            LearningStore(db).initialize()
            assignment_started = asyncio.Event()
            release_assignment = asyncio.Event()
            learning_started = asyncio.Event()
            release_learning = asyncio.Event()

            async def collect(*args, **kwargs):
                assignment_started.set()
                await release_assignment.wait()
                return {"assignments": [], "total_courses": 0, "processed_courses": 0,
                        "failed_courses": 0, "errors": []}

            async def discover(year):
                learning_started.set()
                await release_learning.wait()
                return SimpleNamespace(courses=[], fallback=False, unavailable=[])

            adapter = SimpleNamespace(collect_assignments=AsyncMock(side_effect=collect))
            browser = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), discover_courses=AsyncMock(side_effect=discover))
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), \
                    patch.object(main.platform_registry, "get", return_value=adapter), \
                    patch.object(main.learning_service, "browser_factory", return_value=browser):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    assignment_task = asyncio.create_task(client.post(f"/api/accounts/{account['id']}/collect"))
                    await asyncio.wait_for(assignment_started.wait(), 5)
                    # 作业采集进行中，网课采集应能开始，而不是 409。
                    learning_task = asyncio.create_task(client.post(f"/api/learning/accounts/{account['id']}/collect"))
                    await asyncio.wait_for(learning_started.wait(), 5)
                    self.assertTrue(concurrency.collection_busy(concurrency.KIND_ASSIGNMENT_COLLECTION, account["id"]))
                    self.assertTrue(concurrency.collection_busy(concurrency.KIND_LEARNING_COLLECTION, account["id"]))
                    release_learning.set()
                    release_assignment.set()
                    learning_response = await asyncio.wait_for(learning_task, 5)
                    assignment_response = await asyncio.wait_for(assignment_task, 5)
                    self.assertEqual(learning_response.status_code, 200, learning_response.text)
                    self.assertEqual(assignment_response.status_code, 200, assignment_response.text)
                adapter.collect_assignments.assert_awaited_once()
                browser.discover_courses.assert_awaited_once()
                self.assertFalse(concurrency.collection_busy(concurrency.KIND_ASSIGNMENT_COLLECTION, account["id"]))
                self.assertFalse(concurrency.collection_busy(concurrency.KIND_LEARNING_COLLECTION, account["id"]))

    async def test_same_kind_assignment_collection_stays_deduplicated(self):
        # 同类采集仍受保护：第二个同账号作业采集在第一个进行中返回 409。
        import httpx
        from app import main
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            started, release = asyncio.Event(), asyncio.Event()

            async def collect(*args, **kwargs):
                started.set()
                await release.wait()
                return {"assignments": [], "total_courses": 0, "processed_courses": 0,
                        "failed_courses": 0, "errors": []}

            adapter = SimpleNamespace(collect_assignments=AsyncMock(side_effect=collect))
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), \
                    patch.object(main.platform_registry, "get", return_value=adapter):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    first = asyncio.create_task(client.post(f"/api/accounts/{account['id']}/collect"))
                    await asyncio.wait_for(started.wait(), 5)
                    second = await client.post(f"/api/accounts/{account['id']}/collect")
                    self.assertEqual(second.status_code, 409, second.text)
                    self.assertIn("采集", second.json()["detail"])
                    release.set()
                    first_response = await asyncio.wait_for(first, 5)
                    self.assertEqual(first_response.status_code, 200, first_response.text)
                adapter.collect_assignments.assert_awaited_once()

    async def test_learning_then_assignment_collection_runs_concurrently(self):
        # 反向顺序：先启动网课采集，再启动作业采集也应并行成功（不是只覆盖作业先发的情形）。
        import httpx
        from app import main
        from app.services.accounts import concurrency
        from app.services.learning.store import LearningStore
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            LearningStore(db).initialize()
            learning_started, release_learning = asyncio.Event(), asyncio.Event()
            assignment_started, release_assignment = asyncio.Event(), asyncio.Event()

            async def discover(year):
                learning_started.set()
                await release_learning.wait()
                return SimpleNamespace(courses=[], fallback=False, unavailable=[])

            async def collect(*args, **kwargs):
                assignment_started.set()
                await release_assignment.wait()
                return {"assignments": [], "total_courses": 0, "processed_courses": 0,
                        "failed_courses": 0, "errors": []}

            adapter = SimpleNamespace(collect_assignments=AsyncMock(side_effect=collect))
            browser = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), discover_courses=AsyncMock(side_effect=discover))
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), \
                    patch.object(main.platform_registry, "get", return_value=adapter), \
                    patch.object(main.learning_service, "browser_factory", return_value=browser):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    learning_task = asyncio.create_task(client.post(f"/api/learning/accounts/{account['id']}/collect"))
                    await asyncio.wait_for(learning_started.wait(), 5)
                    assignment_task = asyncio.create_task(client.post(f"/api/accounts/{account['id']}/collect"))
                    await asyncio.wait_for(assignment_started.wait(), 5)
                    self.assertTrue(concurrency.collection_busy(concurrency.KIND_LEARNING_COLLECTION, account["id"]))
                    self.assertTrue(concurrency.collection_busy(concurrency.KIND_ASSIGNMENT_COLLECTION, account["id"]))
                    release_assignment.set()
                    release_learning.set()
                    self.assertEqual((await asyncio.wait_for(assignment_task, 5)).status_code, 200)
                    self.assertEqual((await asyncio.wait_for(learning_task, 5)).status_code, 200)
                adapter.collect_assignments.assert_awaited_once()
                browser.discover_courses.assert_awaited_once()

    async def test_learning_collection_stays_deduplicated_and_independent_from_assignment_kind(self):
        # 同类防重（重复网课采集 409）与跨账号/跨类型不误伤：网课采集进行中，同账号的作业采集可并行、同账号的重复网课采集仍 409。
        import httpx
        from app import main
        from app.services.accounts import concurrency
        from app.services.learning.store import LearningStore
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            LearningStore(db).initialize()
            learning_started, release_learning = asyncio.Event(), asyncio.Event()
            assignment_started, release_assignment = asyncio.Event(), asyncio.Event()

            async def discover(year):
                learning_started.set()
                await release_learning.wait()
                return SimpleNamespace(courses=[], fallback=False, unavailable=[])

            async def collect(*args, **kwargs):
                assignment_started.set()
                await release_assignment.wait()
                return {"assignments": [], "total_courses": 0, "processed_courses": 0,
                        "failed_courses": 0, "errors": []}

            adapter = SimpleNamespace(collect_assignments=AsyncMock(side_effect=collect))
            browser = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), discover_courses=AsyncMock(side_effect=discover))
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), \
                    patch.object(main.platform_registry, "get", return_value=adapter), \
                    patch.object(main.learning_service, "browser_factory", return_value=browser):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    learning_task = asyncio.create_task(client.post(f"/api/learning/accounts/{account['id']}/collect"))
                    await asyncio.wait_for(learning_started.wait(), 5)
                    duplicate = await client.post(f"/api/learning/accounts/{account['id']}/collect")
                    self.assertEqual(duplicate.status_code, 409, duplicate.text)
                    self.assertIn("采集", duplicate.json()["detail"])
                    assignment_task = asyncio.create_task(client.post(f"/api/accounts/{account['id']}/collect"))
                    await asyncio.wait_for(assignment_started.wait(), 5)
                    release_assignment.set()
                    release_learning.set()
                    self.assertEqual((await asyncio.wait_for(assignment_task, 5)).status_code, 200)
                    self.assertEqual((await asyncio.wait_for(learning_task, 5)).status_code, 200)
                adapter.collect_assignments.assert_awaited_once()
                browser.discover_courses.assert_awaited_once()

    async def test_assignment_collection_does_not_block_another_account(self):
        # 跨账号独立：A 账号作业采集进行中，B 账号作业采集不受影响，可并行完成。
        import httpx
        from app import main
        from app.services.accounts import concurrency
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            other = db.create_account("second", "chaoxing", settings)
            db.update_account(other["id"], status="ready")
            started = {identifier: asyncio.Event() for identifier in (account["id"], other["id"])}
            release = {identifier: asyncio.Event() for identifier in (account["id"], other["id"])}

            async def collect(database, account_id, year, **kwargs):
                started[account_id].set()
                await release[account_id].wait()
                return {"assignments": [], "total_courses": 1, "processed_courses": 1,
                        "failed_courses": 0, "failed_course_ids": [], "errors": []}

            adapter = SimpleNamespace(collect_assignments=collect)
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), \
                    patch.object(main.platform_registry, "get", return_value=adapter):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    first = asyncio.create_task(client.post(f"/api/accounts/{account['id']}/collect?academic_year=2026"))
                    await asyncio.wait_for(started[account["id"]].wait(), 5)
                    self.assertTrue(concurrency.collection_busy(concurrency.KIND_ASSIGNMENT_COLLECTION, account["id"]))
                    self.assertFalse(concurrency.collection_busy(concurrency.KIND_ASSIGNMENT_COLLECTION, other["id"]))
                    second = asyncio.create_task(client.post(f"/api/accounts/{other['id']}/collect?academic_year=2026"))
                    await asyncio.wait_for(started[other["id"]].wait(), 5)
                    release[account["id"]].set()
                    release[other["id"]].set()
                    self.assertEqual((await asyncio.wait_for(first, 5)).status_code, 200)
                    self.assertEqual((await asyncio.wait_for(second, 5)).status_code, 200)

    async def test_educoder_course_collection_runs_during_an_active_assignment(self):
        import httpx
        from app import main
        from app.services.educoder import routes

        with tempfile.TemporaryDirectory() as root:
            settings = Settings(data_root=Path(root))
            db = Database(settings)
            db.initialize()
            account = db.create_account("fixture", "educoder", settings)
            account_id = account["id"]
            db.update_account(account_id, status="ready")
            assignment_id = db.upsert_assignment(account_id, "educoder", {
                "courseId": "course", "classId": "class", "workId": "work", "title": "fixture",
            }, settings)
            job = db.create_job(account_id, assignment_id, False)
            db.transition_job(job["id"], "running")
            with patch.object(main, "database", db), patch.object(routes, "discover_courses", AsyncMock(return_value=[])) as discover:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    response = await client.post(f"/api/accounts/{account_id}/courses/collect")
                    self.assertEqual(response.status_code, 200, response.text)
                discover.assert_awaited_once_with(db, account_id)
                self.assertEqual(db.get_job(job["id"])["status"], "running")

    async def test_assignment_collection_restores_snapshot_in_its_own_browser(self):
        from app.services.assignments import chaoxing
        with tempfile.TemporaryDirectory() as root:
            _, db, account, _ = fixture(root)
            state = Path(account["storage_state_path"])
            state.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
            page = object()
            context = SimpleNamespace(new_page=AsyncMock(return_value=page), cookies=AsyncMock(return_value=[]))
            browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
            chromium = SimpleNamespace(launch=AsyncMock(return_value=browser), launch_persistent_context=AsyncMock())
            playwright = AsyncMock()
            playwright.__aenter__.return_value = SimpleNamespace(chromium=chromium)
            fetch = AsyncMock(side_effect=RuntimeError("fixture collection failed"))
            with patch.object(chaoxing, "async_playwright", return_value=playwright), patch.object(chaoxing, "chrome_executable", return_value="chrome.exe"), patch.object(chaoxing, "_fetch_course_list_html", fetch):
                with self.assertRaisesRegex(RuntimeError, "fixture collection failed"):
                    await chaoxing.collect_assignments(db, account["id"], 2026)
                chromium.launch.assert_awaited_once_with(headless=True, executable_path="chrome.exe")
                chromium.launch_persistent_context.assert_not_called()
                browser.new_context.assert_awaited_once_with(storage_state=str(state), viewport={"width": 1440, "height": 1000})
                browser.close.assert_awaited_once()
                self.assertTrue(state.is_file())

    async def test_authorization_excludes_profile_preview_and_task_start(self):
        import httpx
        from app import main
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), patch.object(main.chaoxing, "login_in_progress", return_value=True), patch.object(main.preview_manager, "screenshot", AsyncMock()) as screenshot, patch.object(main, "start_job") as start:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    requests = [
                        ("GET", f"/api/accounts/{account['id']}/preview", None),
                        ("POST", f"/api/accounts/{account['id']}/open-browser", None),
                        ("POST", f"/api/accounts/{account['id']}/collect", None),
                        ("POST", "/api/jobs", {"assignment_id": job["assignment_id"]}),
                        ("POST", f"/api/jobs/{job['id']}/retry", {}),
                    ]
                    for method, url, body in requests:
                        with self.subTest(url=url):
                            response = await client.request(method, url, json=body)
                            self.assertEqual(response.status_code, 409, response.text)
                            self.assertIn("授权", response.json()["detail"])
                screenshot.assert_not_awaited()
                start.assert_not_called()

    async def test_login_releases_preview_before_opening_authorization_browser(self):
        import httpx
        from app import main
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, job = fixture(root)
            db.transition_job(job["id"], "stopped")
            order = []
            async def invalidate(account_id):
                order.append(("preview_closed", account_id))
            class Platform:
                def start_login(self, database, account_id, config):
                    order.append(("login_started", account_id))
                    return {"status": "waiting"}
            with patch.object(main, "database", db), patch.object(main.chaoxing, "login_in_progress", return_value=False), patch.object(main.preview_manager, "invalidate", side_effect=invalidate), patch.object(main.platform_registry, "get", return_value=Platform()):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    response = await client.post(f"/api/accounts/{account['id']}/login")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(order, [("preview_closed", account["id"]), ("login_started", account["id"])])

    async def test_create_pause_resume_stop_retry_and_duplicate_guard_via_http(self):
        import httpx
        from app import main
        with tempfile.TemporaryDirectory() as root:
            settings, db, account, original = fixture(root)
            db.transition_job(original["id"], "stopped")
            created = []
            def fake_start(database, hub, config, job_id):
                created.append(job_id)
                runner._job_controls[job_id] = runner.JobControl()
            with patch.object(main, "database", db), patch.object(main, "effective_settings", return_value=settings), patch.object(main, "start_job", fake_start):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workflow.test") as client:
                    response = await client.post("/api/jobs", json={"assignment_id": original["assignment_id"], "auto_submit": False, "interactive": True})
                    self.assertEqual(response.status_code, 200, response.text)
                    job = response.json()
                    self.assertIn("pause", job["actions"])
                    self.assertEqual(job["queue_position"], 1)
                    duplicate = await client.post("/api/jobs", json={"assignment_id": original["assignment_id"]})
                    self.assertEqual(duplicate.status_code, 409)
                    paused = await client.post(f"/api/jobs/{job['id']}/pause")
                    self.assertEqual(paused.json()["status"], "paused")
                    self.assertIn("resume", paused.json()["actions"])
                    resumed = await client.post(f"/api/jobs/{job['id']}/resume")
                    self.assertEqual(resumed.json()["status"], "queued")
                    stopped = await client.post(f"/api/jobs/{job['id']}/stop")
                    self.assertEqual(stopped.json()["status"], "stopping")
                    db.transition_job(job["id"], "stopped")
                    retry = await client.post(f"/api/jobs/{job['id']}/retry", json={"auto_submit": False})
                    self.assertEqual(retry.status_code, 200, retry.text)
                    self.assertEqual(retry.json()["attempt"], 3)
                    self.assertEqual(retry.json()["auto_submit"], 0)
            for job_id in created: runner._job_controls.pop(job_id, None)


if __name__ == "__main__":
    unittest.main()
