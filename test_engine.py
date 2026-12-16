"""اختبار منطق المحرك بدون الاتصال بالمنصة (عميل وهمي).

الهدف: إثبات أن مسار التنفيذ كامل (دخول → تحديد صف → كورسات → فصول → دروس →
أنشطة → أسئلة → تسليم → تعلّم) يشتغل ويسجّل النتائج صح.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from answer_engine import AnswerEngine  # noqa: E402
from solver import Solver, GradeUndetermined  # noqa: E402


class FakeClient:
    def __init__(self):
        self.submitted = []

    def login(self, code, password):
        assert code and password
        return {"ok": True, "user": {"name": "طالب تجريبي", "grade": "10"}}

    def get_courses(self):
        return [
            {"id": "c1", "title": "أساسيات البرمجة — الصف الأول الثانوي", "raw": {"grade": "10"}},
            {"id": "c2", "title": "مسار التانية", "raw": {"grade_name": "second secondary"}},
            {"id": "c3", "title": "كورس بدون إشارة صف", "raw": {"name": "كورس بدون إشارة صف"}},
        ]

    def get_course_detail(self, course):
        return {"id": course["id"], "chapters": []}, "fake"

    def get_chapters(self, course):
        return [
            {"id": f"{course['id']}-ch1", "title": "الفصل الأول", "raw": {}},
            {"id": f"{course['id']}-ch2", "title": "الفصل الثاني", "raw": {}},
        ]

    def get_lessons(self, chapter):
        return [{"id": f"{chapter['id']}-ls1", "title": "الدرس الأول", "raw": {}}]

    def get_activities(self, lesson):
        return [
            {"id": "a1", "title": "سؤال اختيار", "status": True, "raw": {}},
            {"id": "a2", "title": "سؤال اختيار جديد", "status": False, "raw": {}},
            {"id": "a3", "title": "سؤال نصي", "status": False, "raw": {}},
        ]

    def get_activity_detail(self, activity):
        if activity["id"] == "a2":
            return {"questions": [{
                "id": "q1", "prompt": "ما ناتج 2 + 2 ؟",
                "options": [
                    {"id": "o1", "text": "3", "is_correct": False},
                    {"id": "o2", "text": "4", "is_correct": True},
                ],
            }]}
        if activity["id"] == "a3":
            return {"questions": [{
                "id": "q2", "prompt": "اكتب كلمة print",
                "correct_answer": "print",
            }]}
        return {}

    def submit_answer(self, activity, payload):
        self.submitted.append((activity["id"], payload))
        return True, {"correct": True, "score": 10}

    def close(self):
        pass


def run():
    tmp = Path(tempfile.mkdtemp())
    engine = AnswerEngine(tmp / "answers.json")
    client = FakeClient()
    events = []

    def emit(stage, message, percent=None, level="info", payload=None):
        events.append((stage, message, level, payload))

    solver = Solver(client, engine, "1", emit=emit)
    stats = solver.run("12345", "secret")

    assert stats["courses_total"] == 3, stats
    assert stats["courses_matched"] == 1, stats            # كورس واحد بس للصف الأول
    assert stats["chapters"] == 2, stats
    assert stats["lessons"] == 2, stats
    assert stats["activities_total"] == 6, stats
    assert stats["activities_completed"] == 2, stats       # a1 في كل فصل
    assert stats["activities_solved"] == 4, stats
    assert stats["questions_solved"] == 4, stats
    assert stats["courses_solved"] == 1, stats
    assert len(client.submitted) == 4, client.submitted
    assert engine.stats()["by_activity"] >= 2

    # الصف التاني: الكورس الوحيد للصف الأول → لازم يرفع خطأ واضح مش يخمّن
    class FirstOnly(FakeClient):
        def get_courses(self):
            return [{"id": "c1", "title": "أولى ثانوي", "raw": {"grade": "10"}}]

    try:
        Solver(FirstOnly(), AnswerEngine(tmp / "a2.json"), "2",
               emit=lambda *a, **k: None).run("1", "1")
        raise AssertionError("كان لازم يرفع GradeUndetermined (مفيش كورسات للصف)")
    except GradeUndetermined as exc:
        assert "لا توجد كورسات" in str(exc), exc

    # كل الكورسات بدون أي إشارة صف → توقف واضح بدل التخمين
    class Unknown(FakeClient):
        def get_courses(self):
            return [{"id": "x1", "title": "كورس", "raw": {"name": "كورس"}}]

        def get_course_detail(self, course):
            return {"id": "x1", "chapters": []}, "fake"

    try:
        Solver(Unknown(), AnswerEngine(tmp / "a3.json"), "1",
               emit=lambda *a, **k: None).run("1", "1")
        raise AssertionError("كان لازم يرفع GradeUndetermined (تعذّر التحديد)")
    except GradeUndetermined as exc:
        assert "تعذّر تحديد الصف" in str(exc), exc

    # صف مش موجود خالص + كورس مجهول → توقف واضح
    print("OK — كل اختبارات المحرك نجحت")
    print(f"   كورسات: {stats['courses_total']} · مطابقة: {stats['courses_matched']} · "
          f"أنشطة محلولة: {stats['activities_solved']}/{stats['activities_total']}")


if __name__ == "__main__":
    run()
