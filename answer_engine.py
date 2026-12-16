"""محرك الإجابات.

الأولوية داخل المحرك:
1) إجابة صريحة موجودة في بيانات السؤال نفسه (حقل is_correct / correct / answer)
   — هذه بيانات حقيقية من المنصة، وليست تخمينًا.
2) بنك إجابات محفوظ (data/answers.json) بمفتاح activity_id أو بصمة السؤال.
3) مقارنة نصية تقريبية مع البنك (تسامح مع فروق المسافات/التشكيل).
4) لا شيء → السؤال يُعلَّم "needs_answer" ولا يُخمَّن.

كل إجابة صحيحة تُتعلَّم تلقائيًا من رد المنصة بعد التسليم (learn_from_response).
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

from config import ANSWERS_FILE, load_json, save_json

ARABIC_DIACRITICS = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670\u06D6-\u06ED]")


def normalize_text(s: str) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = ARABIC_DIACRITICS.sub("", s)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي").replace("ة", "ه")
    s = re.sub(r"\s+", " ", s)
    return s.strip().lower()


def fingerprint(question: dict) -> str:
    prompt = normalize_text(question.get("prompt", ""))
    options = [normalize_text(o.get("text", "")) for o in question.get("options", [])]
    raw = prompt + "||" + "|".join(sorted(options))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


# ---------------------------------------------------------------------------
# استخراج بنية السؤال من كيان النشاط/السؤال الخام
# ---------------------------------------------------------------------------
OPTION_TEXT_KEYS = ["text", "label", "title", "content", "value", "body", "name", "choice"]
CORRECT_KEYS = ["is_correct", "isCorrect", "correct", "is_true", "isTrue", "is_right", "isRight"]


def _pick(d: dict, keys) -> object:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in low and low[k.lower()] not in (None, ""):
            return low[k.lower()]
    return None


def _collect_questions(node, out: list[dict], depth: int = 0) -> None:
    """يجمع كل السؤال-شبيه داخل كيان النشاط."""
    if depth > 6 or node is None:
        return
    if isinstance(node, list):
        for x in node:
            _collect_questions(x, out, depth + 1)
        return
    if not isinstance(node, dict):
        return
    has_prompt = _pick(node, ["prompt", "question", "question_text", "questionText", "stem", "body", "text"])
    has_options = _pick(node, ["options", "choices", "answers", "alternatives"])
    if has_prompt or has_options:
        out.append(node)
    for k, v in node.items():
        if isinstance(v, (dict, list)) and str(k).lower() not in ("options", "choices", "answers", "alternatives"):
            _collect_questions(v, out, depth + 1)


def parse_question(node: dict) -> dict:
    """يحوّل سؤالًا خامًا إلى شكل موحّد."""
    prompt = _pick(node, ["prompt", "question", "question_text", "questionText", "stem", "body", "text"]) or ""
    if isinstance(prompt, dict):
        prompt = _pick(prompt, ["text", "content", "value", "body"]) or json.dumps(prompt, ensure_ascii=False)
    options_raw = _pick(node, ["options", "choices", "alternatives", "answers"]) or []
    options: list[dict] = []
    if isinstance(options_raw, list):
        for i, o in enumerate(options_raw):
            if isinstance(o, dict):
                text = _pick(o, OPTION_TEXT_KEYS) or ""
                oid = _pick(o, ["id", "option_id", "optionId", "value", "key", "index"])
                correct = _pick(o, CORRECT_KEYS)
                options.append({
                    "index": i,
                    "id": "" if oid is None else str(oid),
                    "text": str(text),
                    "correct": bool(correct) if correct is not None else None,
                    "raw": o,
                })
            else:
                options.append({"index": i, "id": str(i), "text": str(o), "correct": None, "raw": o})

    qid = _pick(node, ["id", "_id", "question_id", "questionId", "uuid"])
    correct_value = _pick(node, ["correct_answer", "correctAnswer", "answer", "solution", "expected"])
    qtype = str(_pick(node, ["type", "question_type", "questionType", "kind"]) or "").lower()

    if not qtype:
        if options:
            qtype = "choice"
        elif correct_value is not None:
            qtype = "text"
        else:
            qtype = "unknown"

    return {
        "id": "" if qid is None else str(qid),
        "prompt": str(prompt),
        "options": options,
        "type": qtype,
        "explicit_correct": correct_value,
        "raw": node,
    }


class AnswerEngine:
    def __init__(self, answers_path: Path | None = None):
        self.path = answers_path or ANSWERS_FILE
        self.bank = load_json(self.path, {"by_activity": {}, "by_fingerprint": {}})
        self.bank.setdefault("by_activity", {})
        self.bank.setdefault("by_fingerprint", {})

    # ---------------- قراءة ----------------
    def questions_of(self, activity_raw: dict) -> list[dict]:
        found: list[dict] = []
        _collect_questions(activity_raw, found)
        # إزالة التكرار
        seen, out = set(), []
        for q in found:
            f = fingerprint(parse_question(q))
            if f in seen:
                continue
            seen.add(f)
            out.append(parse_question(q))
        return out

    def solve(self, question: dict, activity_id: str = "") -> dict | None:
        """يرجّع {value, source, confidence} أو None لو مفيش إجابة موثوقة."""
        # 1) إجابة صريحة من المنصة
        explicit = question.get("explicit_correct")
        if explicit not in (None, ""):
            return {"value": explicit, "source": "platform_payload", "confidence": 1.0, "kind": "explicit"}

        # 2) خيار معلَّم كصحيح في البيانات
        for o in question.get("options", []):
            if o.get("correct") is True:
                return {"value": o.get("id") or o.get("index"), "source": "platform_flag",
                        "confidence": 1.0, "kind": "choice", "option_index": o["index"]}

        # 3) بنك الإجابات — بالمُعرّف (بشرط تطابق نص السؤال، عشان نشاط فيه
        #    أكثر من سؤال ما ياخدش إجابة سؤال تاني)
        if activity_id and activity_id in self.bank["by_activity"]:
            entry = self.bank["by_activity"][activity_id]
            same = (not entry.get("prompt")
                    or normalize_text(entry["prompt"]) == normalize_text(question.get("prompt", "")))
            if same:
                return {"value": entry.get("value"), "source": "bank_activity",
                        "confidence": 0.99, "kind": entry.get("kind", "raw")}

        # 4) بنك الإجابات — ببصمة السؤال
        fp = fingerprint(question)
        if fp in self.bank["by_fingerprint"]:
            entry = self.bank["by_fingerprint"][fp]
            return {"value": entry.get("value"), "source": "bank_fingerprint",
                    "confidence": 0.97, "kind": entry.get("kind", "raw")}

        # 5) تشابه نصي مع البنك
        prompt = normalize_text(question.get("prompt", ""))
        if prompt:
            best, best_score = None, 0.0
            cur_opts = sorted(normalize_text(o.get("text", "")) for o in question.get("options", []))
            for _key, entry in self.bank["by_fingerprint"].items():
                other = normalize_text(entry.get("prompt", ""))
                if not other:
                    continue
                score = SequenceMatcher(None, prompt, other).ratio()
                if score < 0.94:
                    continue
                # لازم الخيارات كمان تتشابه — وإلا ده سؤال مختلف بنص شبهه
                old_opts = sorted(normalize_text(x) for x in (entry.get("options") or []))
                if cur_opts or old_opts:
                    if len(cur_opts) != len(old_opts):
                        continue
                    opt_score = SequenceMatcher(None, "|".join(cur_opts), "|".join(old_opts)).ratio()
                    if opt_score < 0.8:
                        continue
                if score > best_score:
                    best, best_score = entry, score
            if best is not None and best_score >= 0.94:
                return {"value": best.get("value"), "source": "bank_similar",
                        "confidence": round(best_score, 3), "kind": best.get("kind", "raw")}

        return None

    # ---------------- بناء الطلب ----------------
    def build_payloads(self, activity: dict, question: dict, answer: dict) -> list[dict]:
        """عدة أشكال محتملة للتسليم، تُجرَّب بالترتيب حتى ينجح واحد (لا تخمين أعمى:
        كل شكل مبني على بيانات السؤال الفعلية)."""
        aid = activity.get("id") or ""
        qid = question.get("id") or ""
        value = answer.get("value")
        base = {"activity_id": aid, "question_id": qid}
        payloads: list[dict] = []

        if question.get("options"):
            chosen = value
            # لو القيمة نص الخيار، حوّلها إلى مُعرّفه
            if isinstance(value, str):
                for o in question["options"]:
                    if normalize_text(o.get("text", "")) == normalize_text(value):
                        chosen = o.get("id") or o.get("index")
                        break
            payloads += [
                {**base, "answer": chosen},
                {**base, "answer_id": chosen},
                {**base, "answers": [{"question_id": qid, "answer": chosen}]},
                {**base, "responses": [{"question_id": qid, "value": chosen}]},
            ]
        else:
            payloads += [
                {**base, "answer": value},
                {**base, "value": value},
                {**base, "answers": [{"question_id": qid, "answer": value}]},
                {**base, "responses": [{"question_id": qid, "value": value}]},
            ]
        return payloads

    # ---------------- تعلّم ----------------
    @staticmethod
    def response_is_correct(body) -> bool | None:
        """يحاول استخراج (صحيح/خطأ) من رد المنصة. None = غير معروف."""
        if not isinstance(body, (dict, list)):
            return None
        stack = [body]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for k, v in node.items():
                    kl = str(k).lower()
                    if kl in ("correct", "is_correct", "iscorrect", "passed", "is_passed",
                              "ispassed", "success", "ok", "valid"):
                        if isinstance(v, bool):
                            return v
                    if kl in ("score", "points") and isinstance(v, (int, float)):
                        return v > 0
                    if isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(node, list):
                stack.extend(node)
        return None

    def learn(self, question: dict, answer: dict, activity_id: str = "") -> None:
        entry = {
            "value": answer.get("value"),
            "kind": answer.get("kind", "raw"),
            "prompt": question.get("prompt", "")[:500],
            "options": [o.get("text", "") for o in question.get("options", [])],
            "source": answer.get("source", ""),
        }
        if activity_id:
            self.bank["by_activity"][activity_id] = entry
        self.bank["by_fingerprint"][fingerprint(question)] = entry
        save_json(self.path, self.bank)

    def stats(self) -> dict:
        return {
            "by_activity": len(self.bank["by_activity"]),
            "by_fingerprint": len(self.bank["by_fingerprint"]),
        }
