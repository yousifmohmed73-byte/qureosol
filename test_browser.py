"""اختبار شامل لوضع المتصفح الحقيقي + الحل عبر الـ API المكتشف.

ما يثبته هذا الاختبار فعليًا (بدون أي شبكة خارجية):
1) المتصفح الحقيقي يفتح صفحة الدخول ويدخل بالكود/الباسورد.
2) الالتقاط يسجّل مسارات API الحقيقية (courses/chapters/lessons/activities).
3) الجلسة المحفوظة (كوكيز) تُستخدم في العميل السريع بدون إعادة دخول.
4) المحرك يحل الأنشطة فعليًا والتسليم يتحقق منه السيرفر (correct=True).

تشغيل:  python tests/test_browser.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from answer_engine import AnswerEngine, fingerprint, parse_question  # noqa: E402
from browser_engine import find_chrome, record_login  # noqa: E402
from config import ANSWERS_FILE, ROUTES_FILE, SESSION_FILE, load_json, load_settings, save_json  # noqa: E402
from qureo import QureoClient  # noqa: E402
from solver import Solver  # noqa: E402

QUESTIONS = {
    "ما ناتج 3 + 4 ؟ اكتب الرقم فقط": "7",
    "اكتب كلمة print بلغة Python": "print",
    "ما ناتج 10 - 5 ؟ اكتب الرقم فقط": "5",
    "اكتب اسم الدالة اللي بتطبع في JavaScript": "console.log",
}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_http(url: str, timeout: float = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def seed_answers() -> int:
    bank = {"_note": "seed", "by_activity": {}, "by_fingerprint": {}}
    for text, ans in QUESTIONS.items():
        fp = fingerprint(parse_question({"question": text}))
        bank["by_fingerprint"][fp] = {"value": ans, "kind": "text"}
    save_json(ANSWERS_FILE, bank)
    return len(bank["by_fingerprint"])


def main() -> int:
    chrome = find_chrome()
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen([sys.executable, "mock_web.py", "--port", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    results: list[tuple[str, bool, str]] = []
    try:
        if not wait_http(base + "/login"):
            print("FAIL: mock site did not start")
            return 1
        print(f"[ok] mock site up on {base} | chrome: {chrome}")

        for f in (ROUTES_FILE, SESSION_FILE):
            if f.exists():
                f.unlink()

        print("[..] browser login + capture")
        report = record_login(base + "/login", "S1001", "1234", headless=True, crawl=True)
        ok_login = bool(report.get("ok")) and bool(report.get("login", {}).get("url", "").endswith("/app"))
        results.append(("browser login", ok_login, json.dumps(report.get("login"), ensure_ascii=False)))
        print(f"[{'ok' if ok_login else 'FAIL'}] login -> {report.get('login')}")

        routes = load_json(ROUTES_FILE, {}) or {}
        needed = ["courses", "course_detail", "chapter_detail", "lesson_detail"]
        ok_routes = all(routes.get(k) for k in needed)
        results.append(("route capture", ok_routes, json.dumps(routes, ensure_ascii=False)))
        print(f"[{'ok' if ok_routes else 'FAIL'}] routes: {json.dumps(routes, ensure_ascii=False)}")

        sess = load_json(SESSION_FILE, {}) or {}
        ok_session = bool(sess.get("cookies")) and sess.get("source") == "browser"
        results.append(("session saved", ok_session, f"cookies={len(sess.get('cookies') or [])}"))
        print(f"[{'ok' if ok_session else 'FAIL'}] session cookies={len(sess.get('cookies') or [])}")

        n = seed_answers()
        print(f"[ok] seeded {n} answers")

        settings = load_settings()
        settings["base_url"] = base
        client = QureoClient(base, settings=settings)
        logs: list[str] = []

        def emit(stage, message, percent=None, level="info", payload=None):
            logs.append(f"{stage}: {message}")
            print(f"   {stage} | {message}")

        solver = Solver(client, AnswerEngine(), "1", emit)
        stats = solver.run("S1001", "1234")
        print(json.dumps(stats, ensure_ascii=False, indent=2))

        ok_solve = stats["activities_solved"] > 0 and stats["courses_solved"] > 0
        results.append(("api solving", ok_solve,
                        f"solved={stats['activities_solved']} courses={stats['courses_solved']}"))

        state = json.loads(urllib.request.urlopen(base + "/api/__state", timeout=5).read().decode())
        subs = state.get("submissions") or []
        ok_correct = len(subs) > 0 and all(s["correct"] for s in subs)
        results.append(("submissions verified", ok_correct,
                        f"{sum(1 for s in subs if s['correct'])}/{len(subs)} correct"))
        print(f"[{'ok' if ok_correct else 'FAIL'}] server-verified submissions: "
              f"{sum(1 for s in subs if s['correct'])}/{len(subs)}")
    finally:
        proc.terminate()

    print("\n=== SUMMARY ===")
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'} | {name} | {detail[:160]}")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
