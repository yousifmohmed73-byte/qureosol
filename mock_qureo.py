"""منصة QUREO التجريبية (Mock) — سيرفر HTTP حقيقي لاختبار المحرك من أول لآخر.

الغرض: تثبيت إن مسار التنفيذ الكامل شغّال فعلًا على HTTP حقيقي:
    دخول → جلسة → كورسات → فصول → دروس → أنشطة → أسئلة → تسليم → تحقق → تقدّم

التشغيل:
    python mock_qureo.py --port 8099
ثم في الموقع: إعدادات الاتصال → الرابط = http://127.0.0.1:8099
وحساب تجريبي:  الكود S1001 (أولى ثانوي) / S2001 (ثانية ثانوي) / كلمة المرور 1234

الحالة (كم نشاط اتسلم فعلًا):  GET /api/__state
"""
from __future__ import annotations

import argparse
import hashlib
import json

from flask import Flask, jsonify, request

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False

TOKENS: dict[str, dict] = {}
STATE: dict[str, dict] = {}

STUDENTS = {
    "S1001": {"id": "st-1001", "name": "طالب أولى ثانوي", "grade": 10, "password": "1234"},
    "S2001": {"id": "st-2001", "name": "طالب ثانية ثانوي", "grade": 11, "password": "1234"},
}

COURSES = [
    {"id": "c-101", "name": "مقدمة في البرمجة", "grade": 10, "subject": "Programming"},
    {"id": "c-102", "name": "التفكير المنطقي", "grade": 10, "subject": "Logic"},
    {"id": "c-201", "name": "JavaScript المتقدم", "grade": 11, "subject": "Programming"},
    {"id": "c-202", "name": "Python للمرحلة الثانية", "grade": 11, "subject": "Programming"},
    {"id": "c-900", "name": "ورشة عامة", "grade": None, "subject": "General"},
]


def catalogue() -> dict:
    """يبني شجرة المحتوى مرة واحدة (كورسات → فصول → دروس → أنشطة → أسئلة)."""
    tree: dict = {"courses": {}, "chapters": {}, "lessons": {}, "activities": {}, "questions": {}}
    for ci, course in enumerate(COURSES):
        cid = course["id"]
        chapters = []
        for ch in range(1, 3):
            chid = f"{cid}-ch{ch}"
            lessons = []
            for ls in range(1, 3):
                lid = f"{chid}-ls{ls}"
                acts = []
                for a in range(1, 3):
                    aid = f"{lid}-a{a}"
                    qid = f"{aid}-q1"
                    seed = int(hashlib.md5(aid.encode()).hexdigest()[:6], 16)
                    if seed % 2 == 0:
                        # سؤال اختيار من متعدد
                        correct = (seed % 4)
                        options = [{"id": f"{qid}-o{i}", "text": str(seed % 97 + i)} for i in range(4)]
                        q = {"id": qid, "type": "choice", "prompt": f"ما ناتج {seed % 13} + {seed % 7} في النشاط {aid}؟",
                             "options": options, "_correct": options[correct]["id"]}
                    else:
                        # سؤال كتابة كود
                        q = {"id": qid, "type": "text", "prompt": f"اكتب الأمر الطباعي الصحيح في النشاط {aid}",
                             "_correct": "print"}
                    expose = (seed % 5) != 0     # ~80% من الأسئلة بياناتها بتوضّح الإجابة
                    tree["questions"][qid] = q
                    act = {"id": aid, "title": f"نشاط {a} — {lid}", "lesson": lid,
                           "chapter": chid, "course": cid,
                           "question_id": qid, "expose": expose}
                    tree["activities"][aid] = act
                    acts.append({"id": aid, "title": act["title"], "type": "exercise",
                                 "status": "completed" if (ch == 2 and ls == 2 and a == 2 and ci == 0)
                                 else "pending"})
                tree["lessons"][lid] = {"id": lid, "title": f"درس {ls}", "chapter": chid,
                                        "activities": acts}
                lessons.append({"id": lid, "title": f"درس {ls}"})
            tree["chapters"][chid] = {"id": chid, "title": f"الفصل {ch}", "course": cid,
                                      "lessons": lessons}
            chapters.append({"id": chid, "title": f"الفصل {ch}"})
        tree["courses"][cid] = {"id": cid, "title": course["name"], "grade": course["grade"],
                                "chapters": chapters}
    return tree


TREE = catalogue()


def _auth():
    hdr = request.headers.get("Authorization") or ""
    tok = hdr.replace("Bearer ", "").strip()
    return TOKENS.get(tok)


def _need_auth():
    if not _auth():
        return jsonify({"error": "unauthorized", "message": "session expired"}), 401
    return None


@app.post("/api/login")
def login():
    body = request.get_json(silent=True) or request.form.to_dict() or {}
    code = str(body.get("student_code") or body.get("code") or body.get("username") or "").strip()
    pwd = str(body.get("password") or body.get("pass") or "")
    stu = STUDENTS.get(code)
    if not stu or stu["password"] != pwd:
        return jsonify({"error": "invalid_credentials"}), 401
    token = hashlib.sha256(f"{code}:{pwd}".encode()).hexdigest()[:32]
    TOKENS[token] = stu
    return jsonify({
        "ok": True, "token": token, "access_token": token,
        "student": {"id": stu["id"], "name": stu["name"], "grade": stu["grade"]},
    })


@app.get("/api/me")
def me():
    err = _need_auth()
    if err:
        return err
    stu = _auth()
    return jsonify({"student": {"id": stu["id"], "name": stu["name"], "grade": stu["grade"],
                                "student_code": stu.get("code", "")},
                    "user": {"id": stu["id"], "name": stu["name"]}})


@app.get("/api/student/courses")
def courses():
    err = _need_auth()
    if err:
        return err
    stu = _auth()
    items = [{"id": c["id"], "name": c["title"], "grade": c["grade"],
              "chapters_count": len(c["chapters"]), "progress": 0}
             for c in TREE["courses"].values()
             if c["grade"] is None or c["grade"] == stu["grade"] or True]
    return jsonify({"courses": items, "total": len(items)})


@app.get("/api/courses/<cid>")
def course_detail(cid):
    err = _need_auth()
    if err:
        return err
    c = TREE["courses"].get(cid)
    if not c:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"course": {"id": c["id"], "title": c["title"], "grade": c["grade"],
                               "chapters": c["chapters"]}})


@app.get("/api/chapters/<cid>")
def chapter_detail(cid):
    err = _need_auth()
    if err:
        return err
    c = TREE["chapters"].get(cid)
    if not c:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"chapter": {"id": c["id"], "title": c["title"], "lessons": c["lessons"]}})


@app.get("/api/lessons/<lid>")
def lesson_detail(lid):
    err = _need_auth()
    if err:
        return err
    ls = TREE["lessons"].get(lid)
    if not ls:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"lesson": {"id": ls["id"], "title": ls["title"], "activities": ls["activities"]}})


@app.get("/api/activities/<aid>")
def activity_detail(aid):
    err = _need_auth()
    if err:
        return err
    act = TREE["activities"].get(aid)
    if not act:
        return jsonify({"error": "not_found"}), 404
    q = dict(TREE["questions"][act["question_id"]])
    correct = q.pop("_correct")
    if act["expose"]:
        if q["type"] == "choice":
            for o in q["options"]:
                o["is_correct"] = (o["id"] == correct)
        else:
            q["correct_answer"] = correct
    return jsonify({"activity": {"id": aid, "title": act["title"], "questions": [q]}})


@app.post("/api/exercises/<aid>/submit")
def submit(aid):
    err = _need_auth()
    if err:
        return err
    act = TREE["activities"].get(aid)
    if not act:
        return jsonify({"error": "not_found"}), 404
    body = request.get_json(silent=True) or {}
    q = TREE["questions"][act["question_id"]]
    correct = q["_correct"]
    given = body.get("answer")
    if isinstance(given, dict):
        given = given.get("value") or given.get("id")
    ok = str(given) == str(correct)
    if not ok and q["type"] == "choice":
        for o in q["options"]:
            if str(o["text"]).strip() == str(given).strip():
                ok = (o["id"] == correct)
    STATE.setdefault(aid, {"submits": 0, "correct": 0})
    STATE[aid]["submits"] += 1
    if ok:
        STATE[aid]["correct"] += 1
    return jsonify({"ok": True, "correct": ok, "score": 10 if ok else 0,
                    "passed": ok, "activity_id": aid})


@app.get("/api/__state")
def state():
    return jsonify({"activities": len(TREE["activities"]),
                    "solved": len([k for k, v in STATE.items() if v["correct"] > 0]),
                    "detail": STATE})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8099)
    args = ap.parse_args()
    print(f"QUREO mock on http://127.0.0.1:{args.port}")
    print("حسابات: S1001 (أولى) / S2001 (ثانية) — كلمة المرور 1234")
    app.run(host="127.0.0.1", port=args.port, debug=False, threaded=True)
