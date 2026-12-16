"""موقع QUREO تجريبي (واجهة ويب حقيقية) — لاختبار «وضع المتصفح الحقيقي».

هذا موقع فعلي على HTTP: صفحة دخول بنموذج، وبعدها كورسات → فصول → دروس →
أنشطة → سؤال + إجابة + تصحيح. كل البيانات بتتحمّل بطلبات JSON حقيقية
(/api/auth/login, /api/courses, ...) — يعني محرك المتصفح بيلتقطها زي ما هيلتقط
منصة QUREO الحقيقية بالظبط.

تشغيل:
    python mock_web.py --port 8098
الحسابات:  S1001 / 1234  (أولى ثانوي)   |   S2001 / 1234  (ثانية ثانوي)
"""
from __future__ import annotations

import argparse
import secrets

from flask import Flask, jsonify, request, session

app = Flask(__name__)
app.secret_key = "mock-web-secret"

STUDENTS = {
    "S1001": {"id": "st-1001", "name": "طالب أولى ثانوي", "grade": 10, "password": "1234"},
    "S2001": {"id": "st-2001", "name": "طالب ثانية ثانوي", "grade": 11, "password": "1234"},
}

COURSES = [
    {"id": "c-101", "name": "مقدمة في البرمجة", "grade": 10},
    {"id": "c-102", "name": "التفكير المنطقي", "grade": 10},
    {"id": "c-201", "name": "JavaScript المتقدم", "grade": 11},
    {"id": "c-202", "name": "Python للمرحلة الثانية", "grade": 11},
]

CHAPTERS = {c["id"]: [{"id": f"{c['id']}-ch{n}", "name": f"الفصل {n}"} for n in (1, 2)] for c in COURSES}
LESSONS = {}
ACTIVITIES = {}
STATE = {"submissions": []}

_q = [
    ("ما ناتج 3 + 4 ؟ اكتب الرقم فقط", "7"),
    ("اكتب كلمة print بلغة Python", "print"),
    ("ما ناتج 10 - 5 ؟ اكتب الرقم فقط", "5"),
    ("اكتب اسم الدالة اللي بتطبع في JavaScript", "console.log"),
]
qi = 0
for c in COURSES:
    for ch in CHAPTERS[c["id"]]:
        lessons = [{"id": f"{ch['id']}-l{n}", "name": f"الدرس {n}"} for n in (1, 2)]
        LESSONS[ch["id"]] = lessons
        for ls in lessons:
            acts = []
            for a in (1, 2):
                q, ans = _q[qi % len(_q)]
                qi += 1
                aid = f"{ls['id']}-a{a}"
                ACT = {"id": aid, "name": f"نشاط {a}", "question": q, "expected": ans,
                       "lesson": ls["id"]}
                ACTIVITIES[aid] = ACT
                acts.append({"id": aid, "name": ACT["name"]})
            ls["activities"] = acts

LOGIN_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>QUREO — تسجيل الدخول</title>
<style>body{font-family:system-ui;background:#0b1220;color:#e6edf7;display:grid;place-items:center;height:100vh;margin:0}
.card{background:#121c30;padding:32px;border-radius:16px;width:340px}
input{width:100%;padding:10px;margin:6px 0 14px;border-radius:8px;border:1px solid #2b3a55;background:#0d1526;color:#fff}
button{width:100%;padding:12px;border:0;border-radius:8px;background:#0ea5e9;color:#fff;font-weight:700;cursor:pointer}
.err{color:#f87171;min-height:18px;font-size:13px}</style></head><body>
<div class="card"><h2>منصة QUREO</h2>
<label>كود الطالب</label><input id="student_code" name="student_code" type="text" placeholder="Student code">
<label>كلمة المرور</label><input id="password" name="password" type="password" placeholder="Password">
<div class="err" id="err"></div>
<button id="loginBtn" type="button">تسجيل الدخول</button></div>
<script>
document.getElementById('loginBtn').onclick = async () => {
  const code = document.getElementById('student_code').value.trim();
  const password = document.getElementById('password').value;
  const r = await fetch('/api/auth/login', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({student_code: code, password})});
  const d = await r.json();
  if (d.ok) location.href = '/app'; else document.getElementById('err').textContent = 'بيانات غير صحيحة';
};
</script></body></html>"""

APP_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>كورساتي</title>
<style>body{font-family:system-ui;background:#0b1220;color:#e6edf7;padding:24px;margin:0}
.card{background:#121c30;padding:16px;border-radius:12px;margin:10px 0;cursor:pointer}
.card:hover{outline:1px solid #0ea5e9}</style></head><body>
<h2>كورسات الطالب</h2><div id="list">جاري التحميل...</div>
<script>
fetch('/api/courses').then(r=>r.json()).then(d=>{
  document.getElementById('list').innerHTML = d.courses.map(c =>
    `<div class="card" onclick="location.href='/course/${c.id}'">${c.name}</div>`).join('');
});
</script></body></html>"""

COURSE_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>الفصول</title>
<style>body{font-family:system-ui;background:#0b1220;color:#e6edf7;padding:24px;margin:0}
.card{background:#121c30;padding:14px;border-radius:12px;margin:8px 0;cursor:pointer}</style></head><body>
<h2 id="t">الفصول</h2><div id="list"></div>
<script>
const cid = location.pathname.split('/').pop();
fetch(`/api/courses/${cid}/chapters`).then(r=>r.json()).then(d=>{
  document.getElementById('list').innerHTML = d.chapters.map(c =>
    `<div class="card" onclick="location.href='/chapter/${c.id}'">${c.name}</div>`).join('');
});
</script></body></html>"""

CHAPTER_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>الدروس</title>
<style>body{font-family:system-ui;background:#0b1220;color:#e6edf7;padding:24px;margin:0}
.card{background:#121c30;padding:14px;border-radius:12px;margin:8px 0;cursor:pointer}</style></head><body>
<h2>الدروس</h2><div id="list"></div>
<script>
const chid = location.pathname.split('/').pop();
fetch(`/api/chapters/${chid}/lessons`).then(r=>r.json()).then(d=>{
  document.getElementById('list').innerHTML = d.lessons.map(l =>
    `<div class="card" onclick="location.href='/lesson/${l.id}'">${l.name}</div>`).join('');
});
</script></body></html>"""

LESSON_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>الأنشطة</title>
<style>body{font-family:system-ui;background:#0b1220;color:#e6edf7;padding:24px;margin:0}
.card{background:#121c30;padding:14px;border-radius:12px;margin:8px 0;cursor:pointer}</style></head><body>
<h2>الأنشطة</h2><div id="list"></div>
<script>
const lid = location.pathname.split('/').pop();
fetch(`/api/lessons/${lid}/activities`).then(r=>r.json()).then(d=>{
  document.getElementById('list').innerHTML = d.activities.map(a =>
    `<div class="card" onclick="location.href='/activity/${a.id}'">${a.name}</div>`).join('');
});
</script></body></html>"""

ACTIVITY_HTML = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>نشاط</title>
<style>body{font-family:system-ui;background:#0b1220;color:#e6edf7;padding:24px;margin:0}
textarea{width:100%;height:120px;background:#0d1526;color:#fff;border:1px solid #2b3a55;border-radius:8px;padding:10px}
button{padding:10px 18px;border:0;border-radius:8px;background:#0ea5e9;color:#fff;font-weight:700;margin-top:10px}
.ok{color:#34d399}.bad{color:#f87171}</style></head><body>
<h2 id="qn">جاري التحميل...</h2><textarea id="answer" placeholder="اكتب الحل هنا"></textarea>
<button id="send">تحقق</button><div id="fb"></div>
<script>
const aid = location.pathname.split('/').pop();
fetch(`/api/activities/${aid}`).then(r=>r.json()).then(d=>{ document.getElementById('qn').textContent = d.question; });
document.getElementById('send').onclick = async () => {
  const answer = document.getElementById('answer').value;
  const r = await fetch(`/api/activities/${aid}/submit`, {method:'POST',
      headers:{'Content-Type':'application/json'}, body: JSON.stringify({answer})});
  const d = await r.json();
  document.getElementById('fb').textContent = d.correct ? 'إجابة صحيحة' : 'إجابة غلط';
  document.getElementById('fb').className = d.correct ? 'ok' : 'bad';
};
</script></body></html>"""


def _auth():
    return session.get("student")


@app.get("/login")
def login_page():
    return LOGIN_HTML


@app.post("/api/auth/login")
def api_login():
    data = request.get_json(silent=True) or {}
    code = (data.get("student_code") or data.get("code") or "").strip()
    pw = data.get("password") or ""
    st = STUDENTS.get(code)
    if not st or st["password"] != pw:
        return jsonify(ok=False, error="invalid_credentials"), 401
    session["student"] = {"id": st["id"], "name": st["name"], "grade": st["grade"], "code": code}
    session["token"] = secrets.token_hex(16)
    return jsonify(ok=True, token=session["token"],
                   user={k: st[k] for k in ("id", "name", "grade")})


@app.get("/app")
def app_page():
    if not _auth():
        return "<script>location.href='/login'</script>"
    return APP_HTML


@app.get("/course/<cid>")
def course_page(cid):
    if not _auth():
        return "<script>location.href='/login'</script>"
    return COURSE_HTML


@app.get("/chapter/<cid>")
def chapter_page(cid):
    if not _auth():
        return "<script>location.href='/login'</script>"
    return CHAPTER_HTML


@app.get("/lesson/<lid>")
def lesson_page(lid):
    if not _auth():
        return "<script>location.href='/login'</script>"
    return LESSON_HTML


@app.get("/activity/<aid>")
def activity_page(aid):
    if not _auth():
        return "<script>location.href='/login'</script>"
    return ACTIVITY_HTML


@app.get("/api/courses")
def api_courses():
    st = _auth()
    if not st:
        return jsonify(error="unauthorized"), 401
    return jsonify(courses=[c for c in COURSES if c["grade"] == st["grade"]],
                   grade=st["grade"], student=st)


@app.get("/api/courses/<cid>/chapters")
def api_chapters(cid):
    if not _auth():
        return jsonify(error="unauthorized"), 401
    return jsonify(chapters=CHAPTERS.get(cid, []))


@app.get("/api/chapters/<chid>/lessons")
def api_lessons(chid):
    if not _auth():
        return jsonify(error="unauthorized"), 401
    return jsonify(lessons=LESSONS.get(chid, []))


@app.get("/api/lessons/<lid>/activities")
def api_activities(lid):
    if not _auth():
        return jsonify(error="unauthorized"), 401
    for lessons in LESSONS.values():
        for ls in lessons:
            if ls["id"] == lid:
                return jsonify(activities=ls["activities"])
    return jsonify(activities=[])


@app.get("/api/activities/<aid>")
def api_activity(aid):
    if not _auth():
        return jsonify(error="unauthorized"), 401
    act = ACTIVITIES.get(aid)
    if not act:
        return jsonify(error="not_found"), 404
    return jsonify(id=act["id"], question=act["question"], lesson=act["lesson"])


@app.post("/api/activities/<aid>/submit")
def api_submit(aid):
    if not _auth():
        return jsonify(error="unauthorized"), 401
    act = ACTIVITIES.get(aid)
    if not act:
        return jsonify(error="not_found"), 404
    answer = ((request.get_json(silent=True) or {}).get("answer") or "").strip()
    correct = answer.lower() == act["expected"].lower()
    STATE["submissions"].append({"activity": aid, "answer": answer, "correct": correct,
                                 "student": _auth()["code"]})
    return jsonify(correct=correct, activity=aid, progress=100 if correct else 0)


@app.get("/api/__state")
def state():
    return jsonify(STATE)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8098)
    args = ap.parse_args()
    app.run(host="127.0.0.1", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
