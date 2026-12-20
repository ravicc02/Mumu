from dataclasses import dataclass
from datetime import date
import logging

from playwright.async_api import Error as PlaywrightError

from ..attendance.contracts import parse_courses


@dataclass(frozen=True)
class CourseSelection:
    courses: list[dict]
    fallback: bool = False
    unavailable: tuple[tuple[str, str], ...] = ()
    membership_verified: bool = False


def select_courses(courses, year, *, allow_fallback, include_unknown_year=False):
    available = [item for item in courses if not item['ended'] and not item.get('retired')]
    unavailable = tuple((item['courseId'], item['classId']) for item in courses if item['ended'] or item.get('retired'))
    if not year:
        return CourseSelection(available, unavailable=unavailable)
    matches = [item for item in available if item['academicYear'] == year]
    if not matches and allow_fallback:
        return CourseSelection(available, fallback=True, unavailable=unavailable)
    if include_unknown_year:
        matches.extend(item for item in available if item['academicYear'] == 0)
    return CourseSelection(matches, unavailable=unavailable)


def course_date(value):
    candidate = (value or '').strip().split('T', 1)[0].split(' ', 1)[0]
    if len(candidate) == 10:
        try:
            return date.fromisoformat(candidate)
        except ValueError:
            pass
    return None


def enrich_courses(courses, membership, *, today):
    by_class = {(item['course_id'], item['class_id']): item for item in membership}
    result = []
    for course in courses:
        member = by_class.get((course['courseId'], course['classId']), {})
        start = course_date(course['startDate']) or course_date(member.get('begin_at'))
        end = course_date(member.get('end_at'))
        # The membership flag can be set for a class with accessible student chapters.
        # Use the student course card for explicit withdrawal status.
        result.append({**course, 'startDate': start.isoformat() if start else '',
                       'academicYear': start.year if start else 0,
                       'ended': course['ended'] or bool(end and end < today)})
    return result


async def read_memberships(request):
    try:
        response = await request.get('https://mooc1-api.chaoxing.com/mycourse/backclazzdata',
                                     params={'view': 'json', 'getTchClazzType': '1', 'mcode': ''},
                                     timeout=10000, max_redirects=0)
        if not response.ok:
            raise ValueError(f'HTTP {response.status}')
        return parse_courses(await response.json())
    except (PlaywrightError, ValueError, TypeError, KeyError, AttributeError):
        logging.getLogger('mumu.collection').warning(
            'Unable to verify Chaoxing course membership', extra={'diagnostic_code': 'collection.course_membership_unavailable'})
        return None


def require_courses(courses, selection, year, *, membership_verified):
    if not courses:
        raise RuntimeError('该账号“我学的课”暂无可读取的课程')
    needs_membership = not year or selection.fallback or any(item['academicYear'] == 0 for item in selection.courses)
    if needs_membership and not membership_verified:
        raise RuntimeError('暂时无法读取课程日期，已保留上次采集结果，请稍后重试')
    if not selection.courses and year and not selection.fallback:
        raise RuntimeError(f'已读取学生课程 {len(courses)} 门，没有符合条件的 {year} 年开课且未结束、未退课的课程')
