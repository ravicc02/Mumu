from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app import main
from app.config import Settings
from app.db import Database
from app.services.assignments.automation_groups import (
    create_group,
    public_group,
    record_discovery,
    scan_due,
)
from app.services.assignments.readiness import assess_questions


class AssignmentAutomationGroupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = Settings(
            data_root=Path(self.temporary.name),
            openai_api_key="fixture",
        )
        self.settings.ensure_directories()
        self.database = Database(self.settings)
        self.database.initialize()
        self.account = self.database.create_account("fixture", "chaoxing", self.settings)
        self.database.update_account(self.account["id"], status="ready")
        self.overrides = [
            patch.object(main, "database", self.database),
            patch.object(main, "effective_settings", return_value=self.settings),
        ]
        for override in self.overrides:
            override.start()

    async def asyncTearDown(self):
        for override in reversed(self.overrides):
            override.stop()
        self.temporary.cleanup()

    def assignment(self, title, assessment, *, course="fixture-course", run_id=None):
        identifier = self.database.upsert_assignment(
            self.account["id"],
            "chaoxing",
            {
                "academicYear": 2026,
                "semester": "2026-2027-1",
                "courseName": course,
                "courseId": course,
                "classId": "class",
                "workId": title,
                "title": title,
                "status": "unfinished",
                "submittable": True,
                "taskUrl": "https://fixture.test/work/" + title,
                "assessment": assessment,
            },
            self.settings,
            run_id=run_id,
        )
        return self.database.get_assignment(identifier)

    def group(self, **changes):
        values = {
            "name": "fixture group",
            "account_ids": [self.account["id"]],
            "course_filters": [],
            "windows": [{"days": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "23:59"}],
            "auto_submit": True,
            "enabled": True,
        }
        values.update(changes)
        return create_group(self.database, values)

    async def test_group_api_supports_crud_and_course_union(self):
        self.assignment("choice", assess_questions({
            "question_count": 1,
            "units": [{"unit_id": "q1", "question_no": 1, "kind": "single", "text": "选择", "options": [{"key": "A"}], "filled": False}],
        }))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            created = await client.post("/api/assignment-auto-groups", json={
                "name": "计算机科学",
                "account_ids": [self.account["id"]],
                "course_filters": ["fixture-course"],
                "windows": [{"days": [1, 2, 3, 4, 5], "start": "08:00", "end": "18:00"}],
                "auto_submit": True,
            })
            self.assertEqual(created.status_code, 200, created.text)
            identifier = created.json()["id"]
            courses = await client.post("/api/assignment-auto-groups/courses", json={"account_ids": [self.account["id"]]})
            self.assertEqual(courses.status_code, 200, courses.text)
            self.assertEqual(courses.json()["courses"][0]["name"], "fixture-course")
            updated = await client.patch(
                f"/api/assignment-auto-groups/{identifier}",
                json={"enabled": False, "name": "计算机科学 2"},
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertFalse(updated.json()["enabled"])
            self.assertEqual((await client.get("/api/assignment-auto-groups")).json()[0]["name"], "计算机科学 2")
            deleted = await client.delete(f"/api/assignment-auto-groups/{identifier}")
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertFalse((await client.get("/api/assignment-auto-groups")).json())

    async def test_group_scan_interval_starts_at_completion(self):
        group = self.group()
        started_at = datetime(2026, 11, 29, 5, 0, tzinfo=timezone.utc)
        finished_at = started_at + timedelta(seconds=85)
        with patch("app.services.assignments.automation_groups.utc_now", return_value=started_at.isoformat()) as clock, patch.object(main, "dispatch_assignment_group_items", AsyncMock()):
            async def collect(*args, **kwargs):
                clock.return_value = finished_at.isoformat()
                return {"status": "success"}

            with patch.object(main, "perform_collection", side_effect=collect):
                await main.scan_assignment_auto_group(group["id"])
        scanned = public_group(self.database, group["id"])
        self.assertEqual(scanned["last_scan_at"], finished_at.isoformat())
        self.assertFalse(scan_due(scanned, finished_at + timedelta(seconds=59)))
        self.assertTrue(scan_due(scanned, finished_at + timedelta(seconds=60)))

    async def test_group_scan_records_conflicting_collection_and_backs_off(self):
        group = self.group()
        lock = asyncio.Lock()
        async with lock:
            with patch.dict(main.concurrency._COLLECTION_LOCKS[main.concurrency.KIND_ASSIGNMENT_COLLECTION], {self.account["id"]: lock}), patch.object(main, "dispatch_assignment_group_items", AsyncMock()):
                scanned = await main.scan_assignment_auto_group(group["id"])
        self.assertEqual(scanned["last_status"], "failed")
        self.assertIn("该账号正在采集", scanned["last_error"])
        self.assertEqual(self.database.list_collection_runs(self.account["id"]), [])
        finished_at = datetime.fromisoformat(scanned["last_scan_at"])
        self.assertFalse(scan_due(scanned, finished_at + timedelta(seconds=59)))

    async def test_scheduled_groups_share_recent_exact_collection_and_manual_scan_refreshes(self):
        group = self.group()
        other = self.group(name="second group")
        awaitable_collect = AsyncMock()

        async def collect(database, account_id, year, *, run_id, **kwargs):
            item = self.assignment("verified", {}, run_id=run_id)
            return {"assignments": [item], "total_courses": 1, "processed_courses": 1,
                    "failed_courses": 0, "errors": [], "fallback": False, "scope_complete": True}

        awaitable_collect.side_effect = collect
        adapter = SimpleNamespace(collect_assignments=awaitable_collect)
        account_id = self.account["id"]
        with (
            patch.object(main, "current_academic_year", return_value=2026),
            patch.object(main.platform_registry, "get", return_value=adapter),
            patch.object(main, "dispatch_assignment_group_items", AsyncMock()),
            patch.object(main, "record_assignment_auto_group_discovery", wraps=record_discovery) as discovery,
        ):
            self.assertEqual((await main.scan_assignment_auto_group(group["id"]))["last_status"], "completed")
            run, = self.database.list_collection_runs(account_id)
            stale = self.assignment("outside the verified scope", {})
            self.assertEqual((await main.scan_assignment_auto_group(other["id"]))["last_status"], "completed")
            self.assertEqual(self.database.list_collection_runs(account_id), [run])
            discovered = discovery.call_args.args[2]
            self.assertEqual([item["title"] for item in discovered], ["verified"])
            self.assertNotIn(stale["id"], {item["id"] for item in discovered})
            awaitable_collect.assert_awaited_once()

            await main.scan_assignment_auto_group(other["id"], manual=True)
            self.assertEqual(awaitable_collect.await_count, 2)
            recent = self.database.list_collection_runs(account_id)[0]
            expired = (datetime.now(timezone.utc) - timedelta(seconds=301)).isoformat()
            with self.database.connect() as connection:
                connection.execute("UPDATE collection_runs SET finished_at=? WHERE id=?", (expired, recent["id"]))
            await main.scan_assignment_auto_group(group["id"])
            self.assertEqual(awaitable_collect.await_count, 3)

    async def test_first_complete_scan_baselines_and_new_direct_assignment_queues(self):
        group = self.group()
        old = self.assignment("old", assess_questions({
            "question_count": 1,
            "units": [{"unit_id": "q1", "question_no": 1, "kind": "multiple", "text": "选择", "options": [{"key": "A"}], "filled": False}],
        }))
        record_discovery(self.database, group, [old], complete=True)
        self.assertFalse(main.pending_assignment_auto_group_items(self.database))

        newer = self.assignment("new", assess_questions({
            "question_count": 1,
            "units": [{"unit_id": "q1", "question_no": 1, "kind": "fill", "text": "填空", "fields": [{"index": 0}], "filled": False}],
        }))
        material = self.assignment("material", assess_questions({
            "question_count": 1,
            "units": [{"unit_id": "q1", "question_no": 1, "kind": "long", "text": "提交实验报告和压缩包", "fields": [{"index": 0}], "filled": False, "file_inputs": 1}],
        }))
        record_discovery(self.database, group, [newer, material], complete=True)
        pending = main.pending_assignment_auto_group_items(self.database)
        self.assertEqual([item["assignment_id"] for item in pending], [newer["id"]])

    async def test_dispatch_uses_the_group_auto_submit_value(self):
        group = self.group(auto_submit=True)
        old = self.assignment("old", assess_questions({
            "question_count": 1,
            "units": [{"unit_id": "q1", "question_no": 1, "kind": "single", "text": "选择", "options": [{"key": "A"}], "filled": False}],
        }))
        record_discovery(self.database, group, [old], complete=True)
        new = self.assignment("new", assess_questions({
            "question_count": 1,
            "units": [{"unit_id": "q1", "question_no": 1, "kind": "single", "text": "选择", "options": [{"key": "A"}], "filled": False}],
        }))
        record_discovery(self.database, group, [new], complete=True)
        fake_job = {"id": "job-one", "assignment_id": new["id"], "trigger": "auto_group", "status": "queued", "auto_submit": 1}
        with patch.object(main, "enqueue_assignment", AsyncMock(return_value=fake_job)) as enqueue:
            await main.dispatch_assignment_group_items()
        call = enqueue.await_args
        self.assertEqual(call.args[0].assignment_id, new["id"])
        self.assertTrue(call.args[0].auto_submit)
        self.assertEqual(call.kwargs["trigger"], "auto_group")
        self.assertEqual(main.pending_assignment_auto_group_items(self.database), [])

    async def test_new_inspection_can_release_old_type_only_rejection(self):
        group = self.group()
        record_discovery(self.database, group, [], complete=True)
        item = self.assignment('short-answer', {'execution_state': 'direct_fill', 'automation_supported': False})
        record_discovery(self.database, group, [item], complete=True)
        with self.database.connect() as connection:
            connection.execute("UPDATE assignment_auto_group_items SET reason='仅自动处理选择题和填空题' WHERE assignment_id=?", (item['id'],))
        self.database.update_assignment_assessment(item['id'], assess_questions({'units': [{'kind': 'long', 'text': '简述进程与线程的区别。', 'fields': [{}]}]}))
        record_discovery(self.database, group, [self.database.get_assignment(item['id'])], complete=True)
        self.assertEqual([row['assignment_id'] for row in main.pending_assignment_auto_group_items(self.database)], [item['id']])

    async def test_manual_scan_records_completion_and_dispatches_group_queue(self):
        group = self.group()
        with patch.object(
            main,
            "perform_collection",
            AsyncMock(return_value={"status": "success"}),
        ), patch.object(
            main,
            "dispatch_assignment_group_items",
            AsyncMock(),
        ) as dispatch, patch.object(
            main.preview_manager,
            "is_interactive",
            AsyncMock(return_value=False),
        ), patch.object(
            main,
            "learning_service",
            SimpleNamespace(active=lambda _: False),
        ):
            result = await main.scan_assignment_auto_group(group["id"], manual=True)
        self.assertEqual(result["last_status"], "completed")
        self.assertTrue(result["baseline_ready"])
        dispatch.assert_awaited_once()

    async def test_scan_window_and_forced_review_defaults(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from app.services.assignments.automation_groups import window_open

        china = ZoneInfo("Asia/Shanghai")
        self.assertTrue(window_open([{"days": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "23:59"}], datetime(2026, 11, 16, 12, 0, tzinfo=china)))
        self.assertTrue(window_open([{"days": [1, 2, 3, 4, 5, 6, 7], "start": "22:00", "end": "02:00"}], datetime(2026, 11, 16, 23, 0, tzinfo=china)))
        from app.preferences import load_preferences
        self.database.set_setting("preferences", {
            "assignments": {"auto_submit": False, "educoder_auto_evaluate": False},
            "learning": {"auto_submit_quiz": False},
        })
        preferences = load_preferences(self.database)
        self.assertTrue(preferences.assignments.educoder_auto_evaluate)
        self.assertTrue(preferences.learning.auto_submit_quiz)

    def interrupted_job(
        self,
        assignment_id,
        *,
        error="浏览器页面失败：浏览器页面读取或截图超时。最后页面：about:blank",
        progress=1,
        submission_status="submission_unknown",
    ):
        job = self.database.create_job(
            self.account["id"],
            assignment_id,
            True,
            True,
            trigger="auto_group",
        )
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE jobs SET status='interrupted',phase='interrupted',error=?,"
                "progress=?,completed_units=0,submission_status=? WHERE id=?",
                (error, progress, submission_status, job["id"]),
            )
        return self.database.get_job(job["id"])

    def queue_item(self, group, assignment_id, job_id):
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE assignment_auto_group_items SET state='queued',job_id=? "
                "WHERE group_id=? AND assignment_id=?",
                (job_id, group["id"], assignment_id),
            )

    def item_row(self, group, assignment_id):
        with self.database.connect() as connection:
            return connection.execute(
                "SELECT state,reason,job_id FROM assignment_auto_group_items "
                "WHERE group_id=? AND assignment_id=?",
                (group["id"], assignment_id),
            ).fetchone()

    def direct_assignment(self, title):
        return self.assignment(title, assess_questions({
            "question_count": 1,
            "units": [{"unit_id": "q1", "question_no": 1, "kind": "single", "text": "选择", "options": [{"key": "A"}], "filled": False}],
        }))

    def test_group_counts_follow_execution_and_manual_retry(self):
        group = self.group()
        assignment = self.direct_assignment('judgment-quiz')
        record_discovery(self.database, group, [assignment], complete=True)
        job = self.interrupted_job(assignment['id'], progress=94)
        self.queue_item(group, assignment['id'], job['id'])

        def counts():
            view = public_group(self.database, group['id'])
            return view['queued_count'], view['review_count'], view['failed_count']

        self.assertEqual(counts(), (0, 0, 1))
        retry = self.database.create_job(
            self.account['id'], assignment['id'], True, True,
            parent_job_id=job['id'], attempt=2,
        )
        self.assertEqual(counts(), (1, 0, 0))
        self.database.transition_job(retry['id'], 'running')
        self.database.transition_job(retry['id'], 'needs_intervention', submission_status='filled_pending_review')
        self.assertEqual(counts(), (0, 1, 0))
        self.database.transition_job(retry['id'], 'completed', submission_status='submitted_verified')
        self.assertEqual(counts(), (0, 0, 0))
        self.assertEqual(self.item_row(group, assignment['id'])['job_id'], job['id'])

    async def test_infrastructure_failure_is_requeued_automatically(self):
        group = self.group()
        assignment = self.direct_assignment("retry")
        record_discovery(self.database, group, [assignment], complete=True)
        failed = self.interrupted_job(assignment["id"])
        self.queue_item(group, assignment["id"], failed["id"])
        fake_job = {"id": "job-retry", "assignment_id": assignment["id"], "trigger": "auto_group", "status": "queued", "auto_submit": 1}
        with patch.object(main, "enqueue_assignment", AsyncMock(return_value=fake_job)) as enqueue:
            await main.dispatch_assignment_group_items()
        enqueue.assert_awaited_once()
        row = self.item_row(group, assignment["id"])
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["job_id"], "job-retry")

    async def test_retry_stops_after_three_attempts(self):
        group = self.group()
        assignment = self.direct_assignment("three-attempts")
        record_discovery(self.database, group, [assignment], complete=True)
        failed = [self.interrupted_job(assignment["id"]) for _ in range(3)]
        self.queue_item(group, assignment["id"], failed[-1]["id"])
        with patch.object(main, "enqueue_assignment", AsyncMock()) as enqueue:
            await main.dispatch_assignment_group_items()
        enqueue.assert_not_awaited()
        row = self.item_row(group, assignment["id"])
        self.assertEqual(row["state"], "failed")
        self.assertIn("3 次", row["reason"])

    async def test_filled_task_is_not_retried_automatically(self):
        group = self.group()
        assignment = self.direct_assignment("filled")
        record_discovery(self.database, group, [assignment], complete=True)
        failed = self.interrupted_job(
            assignment["id"],
            progress=50,
            submission_status="filled_verified",
        )
        self.queue_item(group, assignment["id"], failed["id"])
        with patch.object(main, "enqueue_assignment", AsyncMock()) as enqueue:
            await main.dispatch_assignment_group_items()
        enqueue.assert_not_awaited()
        self.assertEqual(self.item_row(group, assignment["id"])["state"], "queued")

    def test_early_infrastructure_failure_can_retry(self):
        assignment = self.direct_assignment("early-failure")
        self.interrupted_job(assignment["id"])
        main.ensure_assignment_execution_allowed(assignment["id"])

    def test_filled_unknown_submission_still_requires_review(self):
        from fastapi import HTTPException

        assignment = self.direct_assignment("filled-unknown")
        self.interrupted_job(
            assignment["id"],
            progress=50,
            submission_status="submission_unknown",
        )
        with self.assertRaises(HTTPException):
            main.ensure_assignment_execution_allowed(assignment["id"])
