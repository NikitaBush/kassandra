"""Тесты расчёта месяца (DECISIONS.md, раздел 3) на демо-декабре 2026: Пн/Ср/Пт 17:00, 500 ₽.

    python tests/test_billing.py

Каждый тест — отдельная секция во временной БД (своё chat_id), поэтому тесты не мешают друг другу.
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="kassandra_test_")
os.environ["DB_PATH"] = str(Path(_tmp) / "test.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8")

import billing  # noqa: E402
import db  # noqa: E402
import section  # noqa: E402

COACH = 100
MONTH = "2026-12"
_chat = [-1000]


def make_section(mode: str = "per_session", price: str = "500", kids: str = "Лёша:Пн,Ср; Маша; Петя; Ваня"):
    _chat[0] -= 1
    sid, _ = section.setup(_chat[0], COACH, section.parse_setup(f"Футбол 2016; Пн Ср Пт 17:00; {price}; {mode}"))
    section.set_kids(sid, COACH, section.parse_kids(kids, section.schedule(sid)))
    ids = {m["name"]: m["id"] for m in section.members(sid)}
    return sid, ids


def absence(member_id, day, warned=1, counted=None, coach_status=None):
    db.run("INSERT INTO absences (member_id, day, warned, counted, coach_status) VALUES (?, ?, ?, ?, ?)",
           (member_id, day, warned, counted, coach_status))


def amounts(sid) -> dict:
    lines, problems = billing.calc_month(sid, MONTH)
    assert not problems, problems
    return {ln["name"]: ln["amount_kop"] for ln in lines}


def line(sid, name):
    lines, _ = billing.calc_month(sid, MONTH)
    return next(ln for ln in lines if ln["name"] == name)


# ---------------- тесты ----------------

def test_demo_december():
    sid, ids = make_section()
    absence(ids["Лёша"], "2026-12-02", warned=1)               # Ср 2 дек, предупредили
    lesha = line(sid, "Лёша")
    assert lesha["sessions"] == 9 and lesha["skips"] == 1, lesha
    assert lesha["breakdown"]["skips"] == [{"day": "2026-12-02", "warned": True}]
    assert amounts(sid) == {"Лёша": 400000, "Маша": 650000, "Петя": 650000, "Ваня": 650000}
    assert line(sid, "Маша")["sessions"] == 13


def test_cancellation_reduces_sessions_for_all():
    sid, ids = make_section()
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-14')", (sid,))   # Пн
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-11')", (sid,))   # Пт — у Лёши нет
    a = amounts(sid)
    assert a == {"Лёша": 400000, "Маша": 550000, "Петя": 550000, "Ваня": 550000}, a
    assert line(sid, "Лёша")["breakdown"]["cancellations"] == ["2026-12-14"]


def test_absence_on_canceled_day_not_counted():
    sid, ids = make_section()
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-09')", (sid,))
    absence(ids["Маша"], "2026-12-09", warned=1)
    m = line(sid, "Маша")
    assert m["sessions"] == 12 and m["skips"] == 0 and m["amount_kop"] == 600000, m


def test_unwarned_not_deducted_until_coach_counts():
    sid, ids = make_section()
    absence(ids["Маша"], "2026-12-04", warned=0)                 # counted = NULL
    m = line(sid, "Маша")
    assert m["amount_kop"] == 650000 and m["skips"] == 0
    assert m["breakdown"]["not_counted"] == [{"day": "2026-12-04", "why": "без предупреждения"}]
    db.run("UPDATE absences SET counted = 1 WHERE member_id = ?", (ids["Маша"],))
    assert line(sid, "Маша")["amount_kop"] == 600000
    db.run("UPDATE absences SET counted = 0 WHERE member_id = ?", (ids["Маша"],))
    assert line(sid, "Маша")["amount_kop"] == 650000


def test_coach_present_cancels_absence():
    sid, ids = make_section()
    absence(ids["Петя"], "2026-12-07", warned=1, coach_status="present")
    p = line(sid, "Петя")
    assert p["amount_kop"] == 650000 and p["skips"] == 0
    assert p["breakdown"]["not_counted"] == [{"day": "2026-12-07", "why": "тренер отметил: был"}]


def test_skip_warned_off():
    sid, ids = make_section()
    db.run("UPDATE sections SET skip_warned = 0 WHERE id = ?", (sid,))
    absence(ids["Лёша"], "2026-12-02", warned=1)
    assert line(sid, "Лёша")["amount_kop"] == 450000


def test_absence_outside_child_days_ignored():
    sid, ids = make_section()
    absence(ids["Лёша"], "2026-12-04", warned=1)                 # Пт — не его день
    absence(ids["Лёша"], "2026-12-05", warned=1)                 # Сб — нет занятий
    absence(ids["Лёша"], "2027-01-11", warned=1)                 # другой месяц
    assert line(sid, "Лёша")["amount_kop"] == 450000


def test_own_price():
    sid, ids = make_section()
    db.run("UPDATE members SET price_kop = 40000 WHERE id = ?", (ids["Ваня"],))
    assert amounts(sid)["Ваня"] == 13 * 40000


def test_monthly():
    sid, ids = make_section(mode="monthly", price="4000")
    absence(ids["Маша"], "2026-12-02", warned=1)
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-14')", (sid,))
    a = amounts(sid)
    assert a == {"Лёша": 400000, "Маша": 400000, "Петя": 400000, "Ваня": 400000}, a
    assert line(sid, "Маша")["skips"] == 0


def test_other_months():
    sid, _ = make_section()
    lines, _ = billing.calc_month(sid, "2027-02")                 # Пн 1,8,15,22 · Ср 3,10,17,24 · Пт 5,12,19,26
    assert {ln["name"]: ln["sessions"] for ln in lines} == {"Лёша": 8, "Маша": 12, "Петя": 12, "Ваня": 12}


def test_bounds_check():
    ok = {"sessions": 9, "skips": 1, "price_kop": 50000, "amount_kop": 400000}
    assert billing.check_line(ok, "per_session") is None
    assert billing.check_line({**ok, "skips": 10}, "per_session")
    assert billing.check_line({**ok, "skips": -1}, "per_session")
    assert billing.check_line({**ok, "amount_kop": 500000}, "per_session")
    assert billing.check_line({**ok, "amount_kop": -1}, "per_session")


def test_bill_draft_recalc_and_freeze():
    sid, ids = make_section()
    bill, frozen, _ = billing.prepare_bill(sid, MONTH, COACH)
    assert not frozen and bill["status"] == "draft"
    assert billing.bill_total(bill["id"]) == 2_400_000

    absence(ids["Лёша"], "2026-12-02", warned=1)                 # draft пересчитывается
    bill2, frozen, _ = billing.prepare_bill(sid, MONTH, COACH)
    assert bill2["id"] == bill["id"] and not frozen
    assert billing.bill_total(bill["id"]) == 2_350_000
    assert db.one("SELECT count(*) n FROM bill_lines WHERE bill_id = ?", (bill["id"],))["n"] == 4

    version = billing.bill_version(bill["id"])
    assert billing.approve(bill["id"], COACH, "badver") == "changed"
    assert billing.approve(bill["id"], 999, version) == "forbidden"
    assert billing.approve(bill["id"], COACH, version) == "approved"
    assert billing.approve(bill["id"], COACH, version) == "already"
    row = db.one("SELECT * FROM bills WHERE id = ?", (bill["id"],))
    assert row["status"] == "approved" and row["approved_by"] == COACH and row["approved_at"]

    absence(ids["Маша"], "2026-12-04", warned=1)                 # после ✅ счёт не меняется
    bill3, frozen, _ = billing.prepare_bill(sid, MONTH, COACH)
    assert frozen and bill3["id"] == bill["id"]
    assert billing.bill_total(bill["id"]) == 2_350_000
    assert billing.recalc(bill["id"], COACH) == "frozen"
    try:                                                         # и сама БД не даёт менять строки
        db.run("UPDATE bill_lines SET amount_kop = 1 WHERE bill_id = ?", (bill["id"],))
        raise AssertionError("триггер не сработал")
    except sqlite3.IntegrityError:
        pass

    actions = [r["action"] for r in db.q("SELECT action FROM audit_log WHERE section_id = ?", (sid,))]
    assert actions.count("bill_calculated") == 2 and "bill_approved" in actions, actions


def test_render():
    sid, ids = make_section()
    absence(ids["Лёша"], "2026-12-02", warned=1)
    bill, _, _ = billing.prepare_bill(sid, MONTH, COACH)
    text = billing.render(bill["id"])
    assert "<pre>" in text and "4 000 ₽" in text and "23 500 ₽" in text
    assert "Ср 2 дек" in text
    print(text)


if __name__ == "__main__":
    db.init()
    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"✓ {name}")
        except Exception as e:
            failed += 1
            print(f"✗ {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} прошло")
    sys.exit(1 if failed else 0)
