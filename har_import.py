"""استيراد ملف HAR من المتصفح → تثبيت مسارات المنصة الحقيقية بدون أي تخمين.

الفكرة:
  تفتح منصة QUREO في المتصفح، تدخل بحسابك، تلف على الكورسات والفصول والدرس،
  وتصدّر HAR (F12 → Network → زر التصدير). الملف ده فيه كل الطلبات الحقيقية:
  مسار الدخول، أسماء الحقول، التوكن/الكوكيز، ومسارات الكورسات والفصول والدروس
  والأنشطة والتسليم — بالإضافة لشكل الاستجابات الفعلي.

  الأداة دي تقرأ الملف، تصنّف كل مسار، تحفظ عيّنات الاستجابات في samples/،
  وتثبت المسارات في data/routes.json + data/login_routes.json + data/session.json.
  بعد كده المحرك بيشتغل على مسارات حقيقية مؤكدة، مش مرشّحات.

الاستخدام من سطر الأوامر:
    python har_import.py --har qureo.har --apply
    python har_import.py --har qureo.har --report report.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from config import (LOGIN_ROUTES_FILE, ROUTES_FILE, SAMPLES_DIR, SESSION_FILE,
                    load_json, load_settings, save_json, save_settings)
from qureo import extract_entities

AUTH_HEADER_NAMES = {
    "authorization", "x-auth-token", "x-access-token", "x-token", "auth-token",
    "x-api-key", "x-csrf-token", "x-xsrf-token", "token",
}
SUBMIT_WORDS = ("submit", "answer", "attempt", "solution", "check", "solve", "grade", "evaluate")
LOGIN_WORDS = ("login", "signin", "sign-in", "auth", "session", "token")
PASSWORD_KEY_HINTS = ("pass", "pwd", "secret")

# مفاتيح المسارات المتوقعة في المحرك
ROUTE_KEYS = ("courses", "course_detail", "chapter_detail", "lesson_detail", "activity_detail", "submit")

MAX_SAMPLES = 60
MAX_BODY = 400_000


# ---------------------------------------------------------------------------
# أدوات
# ---------------------------------------------------------------------------
def _is_ident(seg: str) -> bool:
    if not seg:
        return False
    if seg.isdigit():
        return True
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", seg):
        return True
    # مُعرّفات نصية طويلة (uuid بدون شرط، أو كود طالب)
    if re.fullmatch(r"[0-9a-zA-Z_-]{16,}", seg) and not seg.lower() in ("courses", "chapters", "lessons", "activities"):
        return True
    return False


COLLECTIONS = {
    "courses", "course", "chapters", "chapter", "sections", "units", "lessons", "lesson",
    "activities", "activity", "exercises", "exercise", "tasks", "questions", "question",
    "students", "student", "classes", "class", "grades", "grade", "subjects", "subject",
    "attempts", "answers", "results", "enrollments", "curriculum", "modules", "steps",
}


def path_template(path: str) -> str:
    """ /api/courses/1234/chapters → /api/courses/{id}/chapters

    أي مقطع بعد اسم مجموعة (courses/chapters/lessons…) يُعتبر مُعرّفًا،
    حتى لو شكلُه مش رقم (زي c-101 أو s_ab12)."""
    clean = path.split("?")[0].split("#")[0]
    parts = [p for p in clean.split("/")]
    out: list[str] = []
    for i, seg in enumerate(parts):
        if not seg:
            out.append(seg)
            continue
        prev = parts[i - 1].lower() if i > 0 else ""
        if (prev in COLLECTIONS and seg.lower() not in COLLECTIONS) or _is_ident(seg):
            out.append("{id}")
        else:
            out.append(seg)
    return "/".join(out) or "/"


def _url_parts(url: str) -> tuple[str, str]:
    m = re.match(r"^(https?://[^/]+)(/.*)?$", url or "")
    if not m:
        return "", "/"
    return m.group(1).lower(), (m.group(2) or "/")


def _json_of(text: Any) -> Any:
    if not isinstance(text, str) or not text.strip():
        return None
    t = text.lstrip()
    if not (t.startswith("{") or t.startswith("[")):
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def _parse_body(post_data: dict | None) -> tuple[dict, str]:
    """يرجّع (حقول, شكل الترميز: json|form)."""
    if not isinstance(post_data, dict):
        return {}, "json"
    text = post_data.get("text") or ""
    mime = (post_data.get("mimeType") or "").lower()
    obj = _json_of(text)
    if isinstance(obj, dict):
        return obj, "json"
    if "json" not in mime and ("=" in text or "&" in text):
        from urllib.parse import parse_qsl
        try:
            fields = dict(parse_qsl(text, keep_blank_values=True))
        except Exception:
            fields = {}
        if fields:
            return fields, "form"
    return {}, "json"


def _looks_like_login(fields: dict, path: str) -> bool:
    keys = [str(k).lower() for k in fields]
    has_pass = any(any(h in k for h in PASSWORD_KEY_HINTS) for k in keys)
    has_user = any(k in fields for k in keys if any(
        w in k for w in ("code", "user", "email", "login", "student", "account", "identifier")))
    return has_pass and has_user and len(fields) <= 8 and any(w in path.lower() for w in LOGIN_WORDS + ("/",))


KEY_TO_KIND = {
    "courses": "course", "enrollments": "course", "curriculum": "course", "subjects": "course",
    "chapters": "chapter", "sections": "chapter", "units": "chapter", "modules": "chapter",
    "lessons": "lesson",
    "activities": "activity", "exercises": "activity", "tasks": "activity",
    "questions": "question", "items": "question",
}


def best_list(payload) -> tuple[str, list, str]:
    """يرجّع (نوع الكيان, العناصر, المسار الكامل) لأوضح قائمة داخل الاستجابة.

    يعتمد على *اسم المفتاح* اللي جواه القائمة (chapters / lessons / activities …)
    بدل التخمين من محتوى العنصر — أدق بكتير."""
    best: tuple[int, str, list, str] = (0, "", [], "")
    for path, node in _walk(payload):
        if not isinstance(node, list) or not node:
            continue
        dicts = [x for x in node if isinstance(x, dict)]
        if not dicts:
            continue
        key = path.split(".")[-1].split("[")[0].lower()
        kind = KEY_TO_KIND.get(key)
        if not kind:
            continue
        score = len(dicts) * 2 + (3 if key in ("courses", "chapters", "lessons", "activities") else 0)
        if score > best[0]:
            best = (score, kind, dicts, path)
    return best[1], best[2], best[3]


def _walk(obj, path="$"):
    yield path, obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:200]):
            yield from _walk(v, f"{path}[{i}]")


def _classify(kind: str, path: str) -> str | None:
    low = path.lower()
    if kind == "course":
        return "course_detail" if "{id}" in path else "courses"
    if kind == "chapter":
        return "course_detail"
    if kind == "lesson":
        return "chapter_detail"
    if kind == "activity":
        return "lesson_detail"
    if kind == "question":
        return "activity_detail"
    return None


# ---------------------------------------------------------------------------
# التحليل
# ---------------------------------------------------------------------------
def analyze(har: dict) -> dict:
    entries = ((har or {}).get("log") or {}).get("entries") or []
    hosts: Counter = Counter()
    report = {
        "entries": len(entries),
        "base_url": "",
        "login": None,
        "routes": {k: [] for k in ROUTE_KEYS},
        "auth_headers": {},
        "cookies": [],
        "detected": [],
        "samples_saved": 0,
        "notes": [],
    }
    samples: list[tuple[str, int, Any, str]] = []

    for entry in entries:
        req = entry.get("request") or {}
        resp = entry.get("response") or {}
        method = (req.get("method") or "GET").upper()
        origin, path = _url_parts(req.get("url") or "")
        if origin:
            hosts[origin] += 1
        status = int(resp.get("status") or 0)
        body = _json_of(((resp.get("content") or {}).get("text")))

        # الهيدرز الحاملة للتوثيق
        for h in req.get("headers") or []:
            name = str(h.get("name") or "")
            if name.lower() in AUTH_HEADER_NAMES and h.get("value"):
                report["auth_headers"][name] = str(h["value"])
        for c in req.get("cookies") or []:
            if c.get("name"):
                report["cookies"].append({"name": c["name"], "value": c.get("value", "")})

        fields, encode = _parse_body(req.get("postData"))

        # الدخول
        if method == "POST" and _looks_like_login(fields, path):
            score = 0
            txt = json.dumps(body, ensure_ascii=False).lower() if body is not None else ""
            if any(w in txt for w in ("token", "access", "user", "student", "id")):
                score += 3
            if status == 200:
                score += 2
            cand = {
                "method": "POST",
                "path": path_template(path),
                "fields": {str(k): ("{code}" if any(
                    w in str(k).lower() for w in ("code", "user", "login", "email", "student", "account", "identifier")
                ) else "{pass}") for k in fields},
                "encode": encode,
                "_score": score,
                "_raw_path": path,
            }
            if not report["login"] or cand["_score"] > report["login"]["_score"]:
                report["login"] = cand

        # التسليم
        low = path.lower()
        if method in ("POST", "PUT", "PATCH") and any(w in low for w in SUBMIT_WORDS) and body is not None:
            tmpl = path_template(path)
            if tmpl not in report["routes"]["submit"]:
                report["routes"]["submit"].append(tmpl)
            report["detected"].append({"path": tmpl, "method": method, "kind": "submit",
                                       "status": status, "items": 0})

        # تصنيف الاستجابات (اسم المفتاح + منطق المحرك الفعلي كتحقق ثانٍ)
        if body is not None and status < 400:
            hit = False
            kind, items, dpath = best_list(body)
            if kind and items:
                tmpl = path_template(path)
                key = _classify(kind, tmpl)
                if key:
                    if tmpl not in report["routes"][key]:
                        report["routes"][key].append(tmpl)
                    report["detected"].append({"path": tmpl, "method": method, "kind": kind,
                                               "route": key, "status": status, "items": len(items)})
                    hit = True
                    if key == "courses":
                        # تأكيد إن المحرك نفسه هيستخرج نفس الكورسات من الاستجابة
                        confirm = extract_entities(body, "course")
                        report["detected"][-1]["engine_extract"] = len(confirm)
            if (not hit and any(w in low for w in ("activit", "exercis", "question", "task"))
                    and not any(w in low for w in SUBMIT_WORDS)):
                tmpl = path_template(path)
                if tmpl not in report["routes"]["activity_detail"]:
                    report["routes"]["activity_detail"].append(tmpl)
                report["detected"].append({"path": tmpl, "method": method, "kind": "activity_detail",
                                           "status": status, "items": 0})
            # عيّنة للتحليل
            if hit and len(samples) < MAX_SAMPLES:
                samples.append((f"har_{path_template(path)}", status, body, origin + path))

    if report["login"]:
        report["login"].pop("_score", None)

    if hosts:
        if report["login"]:
            lo = hosts.most_common(1)[0][0]
            for o, _n in hosts.most_common():
                if LOGIN_WORDS[0] in o:
                    lo = o
                    break
            report["base_url"] = lo
        else:
            report["base_url"] = hosts.most_common(1)[0][0]

    # عيّنات
    for name, status, body, url in samples:
        try:
            safe = re.sub(r"[^A-Za-z0-9_.{}-]+", "_", name)[:70]
            out = SAMPLES_DIR / f"har__{safe}.json"
            out.write_text(json.dumps({"url": url, "status": status,
                                       "saved_at": "har-import", "body": body},
                                      ensure_ascii=False)[:MAX_BODY], "utf-8")
            report["samples_saved"] += 1
        except Exception:
            pass

    if not report["routes"]["courses"]:
        report["notes"].append(
            "مفيش استجابة كورسات في الملف — افتح صفحة الكورسات في المتصفح وانت مسجّل، وصدّر HAR تاني.")
    if not report["login"]:
        report["notes"].append(
            "مفيش طلب دخول في الملف — اعمل خروج ودخول تاني وانت بتسجّل الشبكة.")
    return report


def apply(report: dict, *, set_base: bool = True, set_session: bool = True) -> dict:
    """يثبّت نتائج التحليل في ملفات الإعداد."""
    out = {"base_url": None, "login_routes": 0, "routes": {}, "session": False}

    if set_base and report.get("base_url"):
        save_settings({"base_url": report["base_url"]})
        out["base_url"] = report["base_url"]

    if report.get("login"):
        lg = {"method": report["login"]["method"], "path": report["login"]["path"],
              "fields": report["login"]["fields"], "encode": report["login"].get("encode", "json")}
        save_json(LOGIN_ROUTES_FILE, [lg])
        out["login_routes"] = 1

    routes = load_json(ROUTES_FILE, {}) or {}
    for key, paths in (report.get("routes") or {}).items():
        if not paths:
            continue
        merged = list(dict.fromkeys(list(paths) + list(routes.get(key) or [])))
        routes[key] = merged
        out["routes"][key] = len(paths)
    save_json(ROUTES_FILE, routes)

    if set_session and (report.get("auth_headers") or report.get("cookies")):
        save_json(SESSION_FILE, {"headers": report.get("auth_headers") or {},
                                 "cookies": report.get("cookies") or []})
        out["session"] = True
    return out


# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="QUREO HAR import")
    ap.add_argument("--har", required=True, help="ملف HAR المصدَّر من المتصفح")
    ap.add_argument("--apply", action="store_true", help="تثبيت النتائج في الإعدادات")
    ap.add_argument("--report", help="حفظ التقرير في ملف JSON")
    args = ap.parse_args()

    raw = Path(args.har).read_text("utf-8", errors="replace")
    try:
        har = json.loads(raw)
    except Exception as exc:
        print(f"[!] الملف مش HAR صالح: {exc}")
        return 2

    report = analyze(har)
    print(f"[*] مدخلات: {report['entries']} طلب · الرابط: {report.get('base_url') or '(غير معروف)'}")
    if report["login"]:
        lg = report["login"]
        print(f"[+] الدخول: {lg['method']} {lg['path']} ({lg.get('encode')}) حقول={list(lg['fields'])}")
    else:
        print("[!] مفيش مسار دخول متعرّف عليه")
    for key in ROUTE_KEYS:
        paths = report["routes"].get(key) or []
        if paths:
            print(f"[+] {key}: {', '.join(paths)}")
    print(f"[*] عيّنات محفوظة: {report['samples_saved']}")
    for n in report["notes"]:
        print(f"[!] {n}")

    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
        print(f"[*] التقرير: {args.report}")

    if args.apply:
        applied = apply(report)
        print(f"[✓] تم التثبيت: {json.dumps(applied, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
