"""سطر أوامر للمحرك — حل بدون واجهة الويب (مفيد للاختبار والتشغيل السريع).

أمثلة:
    python cli.py probe --url http://127.0.0.1:8099 --code S1001 --password 1234
    python cli.py solve --url http://127.0.0.1:8099 --grade 1 --code S1001 --password 1234
"""
from __future__ import annotations

import argparse
import json
import sys

from answer_engine import AnswerEngine
from config import load_settings, save_settings
from qureo import QureoClient, QureoError
from solver import GRADE_LABELS, Solver


def _client(args) -> QureoClient:
    settings = load_settings()
    if args.url:
        settings = save_settings({**settings, "base_url": args.url.rstrip("/")})
    if args.delay is not None:
        settings = {**settings, "delay_between_requests": args.delay}
    return QureoClient(settings=settings)


def cmd_probe(args) -> int:
    c = _client(args)
    print(f"[*] {c.base_url}")
    acc = c.login(args.code, args.password)
    print(f"[+] دخول ناجح عبر {acc.get('route')}")
    print(f"[+] الحساب: {json.dumps(acc.get('user'), ensure_ascii=False)}")
    courses = c.get_courses()
    print(f"[+] كورسات: {len(courses)}")
    for course in courses:
        print(f"    - [{course['id']}] {course['title']}")
    if args.deep:
        for course in courses:
            try:
                chapters = c.get_chapters(course)
            except QureoError as exc:
                print(f"    ! {course['title']}: {exc}")
                continue
            print(f"    * {course['title']}: {len(chapters)} فصل")
    return 0


def cmd_solve(args) -> int:
    c = _client(args)
    engine = AnswerEngine()

    def emit(stage, message, percent=None, level="info", payload=None):
        if level == "item":
            return
        pct = f"{percent:3d}% " if percent is not None else "     "
        print(f"{pct}[{stage}] {message}")

    solver = Solver(c, engine, args.grade, emit=emit)
    try:
        stats = solver.run(args.code, args.password)
    except QureoError as exc:
        print(f"[!] {exc.kind}: {exc}")
        if getattr(exc, "detail", None):
            print(f"    {exc.detail[:500]}")
        return 2
    print("\n=== النتيجة ===")
    print(json.dumps({k: v for k, v in stats.items() if k != "errors"},
                     ensure_ascii=False, indent=2))
    if stats.get("errors"):
        print(f"أخطاء: {len(stats['errors'])}")
    return 0 if stats.get("activities_solved") else 3


def main() -> int:
    ap = argparse.ArgumentParser(description="QUREO SOLVER CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", help="رابط المنصة")
    common.add_argument("--code", required=True, help="كود الطالب")
    common.add_argument("--password", required=True, help="كلمة المرور")
    common.add_argument("--delay", type=float, default=None, help="فاصل بين الطلبات")

    p = sub.add_parser("probe", parents=[common])
    p.add_argument("--deep", action="store_true")
    p.set_defaults(fn=cmd_probe)

    s = sub.add_parser("solve", parents=[common])
    s.add_argument("--grade", choices=["1", "2"], required=True,
                   help=f"1={GRADE_LABELS['1']} · 2={GRADE_LABELS['2']}")
    s.set_defaults(fn=cmd_solve)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
