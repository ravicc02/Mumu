import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.config import Settings
from app.db import Database
from app.services.assignments.chaoxing import select_student_courses
from app.services.learning.store import LearningStore
from app.services.platforms.chaoxing_courses import enrich_courses, select_courses


def course(class_id, *, start='', ended=False, retired=False):
    return {'courseId': '10', 'classId': class_id, 'courseName': 'Fixture',
            'url': 'https://example.test/course', 'startDate': start, 'ended': ended, 'retired': retired}


class ChaoxingCourseSelectionTests(unittest.IsolatedAsyncioTestCase):
    def test_prefer_year_then_fallback_to_every_available_class(self):
        source = [course('1', start='2026-02-01'), course('2'), course('3'), course('4', ended=True),
                  course('5'), course('6', retired=True), course('7')]
        membership = [{'course_id': '10', 'class_id': '3', 'begin_at': '2025-06-01T00:00:00'},
                      {'course_id': '10', 'class_id': '5', 'is_retired': True},
                      {'course_id': '10', 'class_id': '7', 'end_at': '2026-11-27'}]
        courses = enrich_courses(source, membership, today=date(2026, 11, 28))
        exact = select_courses(courses, 2026, allow_fallback=True)
        self.assertEqual([item['classId'] for item in exact.courses], ['1'])
        self.assertFalse(exact.fallback)
        learning = select_courses(courses, 2026, allow_fallback=True, include_unknown_year=True)
        self.assertEqual([item['classId'] for item in learning.courses], ['1', '2', '5'])
        fallback = select_courses(courses, 2027, allow_fallback=True, include_unknown_year=True)
        self.assertTrue(fallback.fallback)
        self.assertEqual([(item['classId'], item['academicYear']) for item in fallback.courses],
                         [('1', 2026), ('2', 0), ('3', 2025), ('5', 0)])
        self.assertEqual(fallback.unavailable, (('10', '4'), ('10', '6'), ('10', '7')))
        self.assertEqual(select_courses(courses, 0, allow_fallback=True).courses, fallback.courses)
        self.assertEqual(select_courses(courses, 2027, allow_fallback=False).courses, [])

    def test_year_filter_includes_unknown_year_courses_alongside_exact_matches(self):
        source = [
            {**course('current', start='2026-02-01'), 'academicYear': 2026},
            {**course('unknown'), 'academicYear': 0},
            {**course('other-year', start='2025-02-01'), 'academicYear': 2025},
            {**course('ended-unknown', ended=True), 'academicYear': 0},
        ]

        selection = select_courses(source, 2026, allow_fallback=True, include_unknown_year=True)

        self.assertEqual([item['classId'] for item in selection.courses], ['current', 'unknown'])
        self.assertFalse(selection.fallback)
        strict = select_courses(source, 2026, allow_fallback=False)
        self.assertEqual([item['classId'] for item in strict.courses], ['current'])
        self.assertFalse(strict.fallback)

    async def test_unverified_membership_rejects_broadening(self):
        response = SimpleNamespace(ok=False, status=503)
        context = SimpleNamespace(request=SimpleNamespace(get=AsyncMock(return_value=response)))
        with self.assertRaisesRegex(RuntimeError, '无法读取课程日期'):
            await select_student_courses(context, [course('1')], 2026, allow_fallback=True)
        with self.assertRaisesRegex(RuntimeError, '无法读取课程日期'):
            await select_student_courses(context, [course('1', start='2026-01-01'), course('2')],
                                         2026, allow_fallback=True, include_unknown_year=True)
        exact = await select_student_courses(context, [course('1', start='2026-01-01')], 2026, allow_fallback=True)
        self.assertFalse(exact.fallback)
        self.assertFalse(exact.membership_verified)

    def test_learning_cache_survives_reload_and_drops_fallback_after_exact_match(self):
        with tempfile.TemporaryDirectory() as data_root:
            settings = Settings(data_root=Path(data_root))
            settings.ensure_directories()
            database = Database(settings)
            database.initialize()
            account_id = database.create_account('fixture', 'chaoxing', settings)['id']
            store = LearningStore(database)
            store.initialize()
            available = [{**course('1'), 'academicYear': 2025}, {**course('2'), 'academicYear': 0}]
            first = store.upsert_courses(account_id, available, 2026, fallback=True)
            by_class = {row['class_id']: row for row in first}
            self.assertEqual(set(by_class), {'1', '2'})
            self.assertEqual(LearningStore(database).courses(account_id, 2026), first)
            self.assertEqual({row['class_id'] for row in store.courses(account_id, 2025)}, {'1', '2'})
            store.upsert_courses(account_id, [*available, {**course('3'), 'academicYear': 2026}], 0)
            self.assertEqual({row['class_id'] for row in store.courses(account_id, 2026)}, {'2', '3'})
            second = store.upsert_courses(account_id, [{**course('2'), 'academicYear': 2026}], 2026,
                                          unavailable=(('10', '1'),))
            self.assertEqual(second[0]['id'], by_class['2']['id'])
            self.assertEqual(second[0]['academic_year'], 2026)
            self.assertEqual(store.courses(account_id, 2025), [])
            with self.assertRaisesRegex(RuntimeError, '已不在可用列表'):
                store.create_run(by_class['1']['id'])

    def test_verified_all_unavailable_clears_fallback_view(self):
        with tempfile.TemporaryDirectory() as data_root:
            settings = Settings(data_root=Path(data_root))
            settings.ensure_directories()
            database = Database(settings)
            database.initialize()
            account_id = database.create_account('fixture', 'chaoxing', settings)['id']
            store = LearningStore(database)
            store.initialize()
            store.upsert_courses(account_id, [{**course('1'), 'academicYear': 2025}], 2026, fallback=True)
            self.assertEqual(store.upsert_courses(account_id, [], 2026, fallback=True, unavailable=(('10', '1'),)), [])
            self.assertEqual(store.courses(account_id, 0), [])

    def test_recollection_deactivates_unknown_year_course_missing_from_verified_scan(self):
        with tempfile.TemporaryDirectory() as data_root:
            settings = Settings(data_root=Path(data_root))
            settings.ensure_directories()
            database = Database(settings)
            database.initialize()
            account_id = database.create_account('fixture', 'chaoxing', settings)['id']
            store = LearningStore(database)
            store.initialize()
            initial = store.upsert_courses(account_id, [
                {**course('1'), 'academicYear': 2026},
                {**course('2'), 'academicYear': 0},
            ], 2026)
            unknown = next(row for row in initial if row['class_id'] == '2')

            refreshed = store.upsert_courses(account_id, [
                {**course('1'), 'academicYear': 2026},
            ], 2026)

            self.assertEqual([row['class_id'] for row in refreshed], ['1'])
            self.assertEqual(store.course(unknown['id'])['active'], 0)
