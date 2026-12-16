"""أداة الاستكشاف: تسجّل الدخول بحساب حقيقي وتطبع/تحفظ بنية الاستجابات الفعلية.

الاستخدام:
    python discover.py --url https://... --code <كود الطالب> --password <كلمة المرور>

المخرجات:
    samples/          كل استجابة JSON خام (لتحليل البنية الحقيقية)
    data/routes.json  المسارات التي نجحت (تُستخدم تلقائيًا بعد كده)
    تقرير على الشاشة بعدد الكورسات/الفصول/الدروس المكتشفة
"""
from __future__ import annotations

import argparse
import json
import sys

from answer_engine import AnswerEngine
from config import SAMPLES_DIR, load_settings, save_settings
from qureo import QureoClient, QureoError
from solver import GRADE_LABELS, Solver


def main() -> int:
    ap = argparse.ArgumentParser(description="QUREO discovery")
    ap.add_argument("--url", help="رابط المنصة (يُحفظ في الإعدادات)")
    ap.add_argument("--code", required=True, help="كود الطالب")
    ap.add_argument("--password", required=True, help="كلمة المرور")
    ap.add_argument("--grade", choices=["1", "2"], default="1")
    ap.add_argument("--solve", action="store_true", help="بعد الاستكشاف: نفّذ الحل فعليًا")
    args = ap.parse_args()

    settings = load_settings()
    if args.url:
        settings = save_settings({"base_url": args.url.rstrip("/")})

    try:
        client = QureoClient(settings=settings)
    except QureoError as exc:
        print(f"[!] {exc}")
        return 2

    print(f"[*] الرابط: {client.base_url}")
    try:
        account = client.login(args.code, args.password)
        print(f"[+] دخول ناجح: {account.get('route')}")
        info = account.get("user") or {}
        print(f"[+] الحساب: {info.get('name') or '(بدون اسم)'} · الصف: {info.get('grade') or '(غير معروف)'}")

        courses = client.get_courses()
        print(f"[+] كورسات: {len(courses)}")
        for c in courses:
            print(f"    - [{c['id']}] {c['title']}")

        for c in courses[:5]:
            try:
                chapters = client.get_chapters(c)
                print(f"    * {c['title']}: {len(chapters)} فصل")
                for ch in chapters[:3]:
                    try:
                        lessons = client.get_lessons(ch)
                        print(f"       - {ch['title']}: {len(lessons)} درس")
                        for ls in lessons[:3]:
                            acts = client.get_activities(ls)
                            print(f"          · {ls['title']}: {len(acts)} نشاط")
                    except QureoError as exc:
                        print(f"       ! {ch['title']}: {exc}")
            except QureoError as exc:
                print(f"    ! {c['title']}: {exc}")

        print(f"[i] الاستجابات محفوظة في: {SAMPLES_DIR}")
        print(f"[i] المسارات المثبتة في: data/routes.json / data/login_routes.json")

        if args.solve:
            print(f"\n[*] بدء الحل لصف {GRADE_LABELS.get(args.grade)} ...")
            engine = AnswerEngine()

            def emit(stage, message, percent=None, level="info", payload=None):
                if message:
                    print(f"    [{stage}] {message}")

            solver = Solver(client, engine, args.grade, emit=emit)
            stats = solver.run(args.code, args.password)
            print("\n[+] النتيجة:")
            print(json.dumps(stats, ensure_ascii=False, indent=2))
    except QureoError as exc:
        print(f"[!] {exc.kind}: {exc}")
        if getattr(exc, "detail", None):
            print(f"    detail: {exc.detail}")
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
