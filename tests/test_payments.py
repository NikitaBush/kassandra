"""Тесты платежей без сети: MCP и Telegram — заглушки.

    python tests/test_payments.py

Демо-декабрь: Лёша 4 000 ₽ (1 пропуск), Маша 6 000 ₽ (1 пропуск), Петя и Ваня по 6 500 ₽ — итого 23 000 ₽.
Мама A — Лёша и Маша (телефон есть), B — Ваня (без телефона), у Пети родителя нет.
"""
import os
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
import payments  # noqa: E402
import payments_ui  # noqa: E402
import section  # noqa: E402
import tg  # noqa: E402

COACH, A, B = 100, 101, 102
_chat = [-1000]


class FakeMCP:
    instances = 0

    def __init__(self):
        FakeMCP.instances += 1
        self.prefix = f"yk{FakeMCP.instances}"
        self.created = []          # (amount_kop, description, receipt, save_payment_method)
        self.status = {}           # yk_id → (status, paid_kop, method_id)
        self.fail = None           # текст ошибки для следующего create_payment / create_refund
        self.refunds = []          # (yk_payment_id, amount_kop, description, receipt)
        self.methods = []          # payment_method_id каждого create_payment (None — по ссылке)

    def create_payment(self, amount_kop, description, receipt=None, save_payment_method=None, payment_method_id=None):
        if self.fail:
            err, self.fail = self.fail, None
            raise RuntimeError(err)
        self.created.append((amount_kop, description, receipt, save_payment_method))
        self.methods.append(payment_method_id)
        yk_id = self.yk(len(self.created))
        self.status[yk_id] = ("pending", 0, None)
        return yk_id, "pending", f"https://pay.example/{yk_id}"

    def yk(self, n: int) -> str:
        return f"{self.prefix}-{n}"

    def get_payment(self, yk_id):
        return self.status[yk_id][:3]

    def get_payment_info(self, yk_id):
        st = self.status[yk_id]
        return {"status": st[0], "paid_kop": st[1], "method_id": st[2], "card_last4": st[3] if len(st) > 3 else None}

    def create_refund(self, yk_payment_id, amount_kop, description, receipt=None):
        if self.fail:
            err, self.fail = self.fail, None
            raise RuntimeError(err)
        self.refunds.append((yk_payment_id, amount_kop, description, receipt))
        return f"rf-{self.prefix}-{len(self.refunds)}", "succeeded"

    def get_refunds(self, yk_payment_id):
        return [{"id": "x", "status": "succeeded", "amount_kop": a} for p, a, _, _ in self.refunds if p == yk_payment_id]


class FakeTG:
    def __init__(self):
        self.sent = []
        self.fail_for = set()
        self.next_id = 500

    def call(self, method, params=None, http_timeout=15):
        params = params or {}
        if params.get("chat_id") in self.fail_for:
            raise tg.TelegramError(f"{method}: 403 Forbidden")
        self.sent.append((method, params))
        self.next_id += 1
        return {"message_id": self.next_id}

    def to(self, chat_id, method="sendMessage"):
        return [p for m, p in self.sent if m == method and p.get("chat_id") == chat_id]


mcp = FakeMCP()
payments._client = lambda section_id: mcp
fake_tg = FakeTG()
tg.call = fake_tg.call


def setup_demo():
    """Секция, дети, родители, утверждённый счёт за декабрь. → (section_id, ids, bill_id)."""
    global mcp, fake_tg
    mcp = FakeMCP()
    payments._client = lambda section_id: mcp
    fake_tg = FakeTG()
    tg.call = fake_tg.call
    _chat[0] -= 1
    db.run("UPDATE payments SET status = 'canceled' WHERE status IN ('pending', 'waiting_for_capture')")  # изоляция
    sid, _ = section.setup(_chat[0], COACH, section.parse_setup("Футбол 2016; Пн Ср Пт 17:00; 500; per_session"))
    section.set_kids(sid, COACH, section.parse_kids("Лёша:Пн,Ср; Маша; Петя; Ваня", section.schedule(sid)))
    ids = {m["name"]: m["id"] for m in section.members(sid)}
    for kid, (uid, phone) in {"Лёша": (A, "79001112233"), "Маша": (A, "79001112233"), "Ваня": (B, None)}.items():
        db.run("INSERT INTO guardians (member_id, tg_id, name, phone) VALUES (?, ?, ?, ?)",
               (ids[kid], uid, "Анна" if uid == A else "Борис", phone))
    db.run("INSERT INTO absences (member_id, day, warned) VALUES (?, '2026-12-02', 1), (?, '2026-12-04', 1)",
           (ids["Лёша"], ids["Маша"]))
    bill, _, _ = billing.prepare_bill(sid, "2026-12", COACH)
    assert billing.approve(bill["id"], COACH, billing.bill_version(bill["id"])) == "approved"
    return sid, ids, bill["id"]


def pay_row(bill_id, member_id):
    return payments.active_payment("bill", bill_id, member_id)


# ---------------- тесты ----------------

def test_issue_bill():
    sid, ids, bill_id = setup_demo()
    links, problems = payments.issue_bill(bill_id, COACH)
    assert [c[0] for c in mcp.created] == [400000, 600000], mcp.created          # только у кого есть телефон
    assert mcp.created[0][1] == "Футбол 2016 · декабрь · Лёша"
    assert mcp.created[0][2]["customer"]["phone"] == "79001112233"
    assert mcp.created[0][2]["items"][0]["amount"]["value"] == "4000.00"
    assert mcp.created[0][3] == "required"                                         # карта сохранится
    p = pay_row(bill_id, ids["Лёша"])
    assert p["yk_id"] == mcp.yk(1) and p["url"].endswith(mcp.yk(1)) and p["status"] == "pending" and p["payer_tg_id"] == A
    assert links[ids["Петя"]].error == "no_parent" and links[ids["Ваня"]].error == "no_phone"
    assert len(problems) == 2 and any("Петя" in x and "/invite" in x for x in problems)
    assert billing.get_bill(bill_id)["status"] == "sent"


def test_issue_is_idempotent():
    sid, ids, bill_id = setup_demo()
    payments.issue_bill(bill_id, COACH)
    payments.issue_bill(bill_id, COACH)
    link = payments.ensure_link(bill_id, ids["Маша"])
    assert len(mcp.created) == 2 and not link.created and link.payment["yk_id"] == mcp.yk(2)
    assert db.one("SELECT count(*) n FROM payments")["n"] >= 2
    n = db.one("SELECT count(*) n FROM payments WHERE ref_id = ? AND member_id = ?", (bill_id, ids["Маша"]))["n"]
    assert n == 1


def test_create_failure_removes_row():
    sid, ids, bill_id = setup_demo()
    mcp.fail = "invalid_request: Receipt is missing"
    link = payments.ensure_link(bill_id, ids["Лёша"])
    assert link.error == "failed" and "Receipt is missing" in link.text
    assert pay_row(bill_id, ids["Лёша"]) is None
    assert payments.ensure_link(bill_id, ids["Лёша"]).created                     # следующая попытка — новая строка


def test_zero_amount_line_gets_no_payment():
    sid, ids, bill_id = setup_demo()
    db.run("UPDATE bills SET status = 'draft' WHERE id = ?", (bill_id,))
    db.run("UPDATE bill_lines SET amount_kop = 0 WHERE bill_id = ? AND member_id = ?", (bill_id, ids["Лёша"]))
    db.run("UPDATE bills SET status = 'approved' WHERE id = ?", (bill_id,))
    link = payments.ensure_link(bill_id, ids["Лёша"])
    assert link.error == "nothing" and pay_row(bill_id, ids["Лёша"]) is None and not mcp.created


def test_stale_row_without_yk_id_is_replaced():
    sid, ids, bill_id = setup_demo()
    db.run("INSERT INTO payments (kind, ref_id, member_id, amount_kop, created_at) "
           "VALUES ('bill', ?, ?, 400000, datetime('now', '-10 minutes'))", (bill_id, ids["Лёша"]))
    assert payments.ensure_link(bill_id, ids["Лёша"]).created
    db.run("INSERT INTO payments (kind, ref_id, member_id, amount_kop) VALUES ('bill', ?, ?, 600000)",
           (bill_id, ids["Маша"]))                                                 # свежая — идёт создание
    assert payments.ensure_link(bill_id, ids["Маша"]).error == "creating"


def test_poll_succeeded_saved_card_and_report():
    sid, ids, bill_id = setup_demo()
    payments.issue_bill(bill_id, COACH)
    assert payments.poll_once() == []
    mcp.status[mcp.yk(2)] = ("succeeded", 600000, "pm-777")
    events = payments.poll_once()
    assert [e[0] for e in events] == ["succeeded"]
    p = pay_row(bill_id, ids["Маша"])
    assert p["status"] == "succeeded" and p["paid_kop"] == 600000
    saved = db.one("SELECT * FROM saved_methods WHERE member_id = ?", (ids["Маша"],))
    assert saved["yk_method_id"] == "pm-777" and saved["payer_tg_id"] == A and saved["enabled"] == 1
    assert payments.poll_once() == []                                              # второй раз — тишина
    report = payments.report_text(bill_id)
    assert report.splitlines()[0] == "Футбол 2016 · декабрь: оплатили 1 из 4 · 6 000 из 23 000 ₽", report
    assert "✅ Маша — 6 000 ₽" in report and "⏳ Лёша — 4 000 ₽" in report


def test_poll_mismatch_and_canceled():
    sid, ids, bill_id = setup_demo()
    payments.issue_bill(bill_id, COACH)
    mcp.status[mcp.yk(1)] = ("succeeded", 100000, None)
    mcp.status[mcp.yk(2)] = ("canceled", 0, None)
    kinds = [e[0] for e in payments.poll_once()]
    assert kinds == ["succeeded", "mismatch", "canceled"], kinds
    assert db.one("SELECT status FROM payments WHERE yk_id = ?", (mcp.yk(2),))["status"] == "canceled"
    link = payments.ensure_link(bill_id, ids["Маша"])                              # canceled → новая ссылка
    assert link.created and link.payment["yk_id"] == mcp.yk(3)
    actions = [r["action"] for r in db.q("SELECT action FROM audit_log WHERE section_id = ?", (sid,))]
    assert {"payment_created", "payment_succeeded", "payment_canceled", "bill_sent"} <= set(actions)


def test_dispatch_letters_report_and_coach_summary():
    sid, ids, bill_id = setup_demo()
    payments_ui.dispatch_bill(bill_id, COACH)
    to_a = fake_tg.to(A)
    assert len(to_a) == 1, to_a                                                    # одно письмо на двоих детей
    buttons = [b[0] for b in to_a[0]["reply_markup"]["inline_keyboard"]]
    assert [b["text"] for b in buttons] == ["Оплатить: Лёша — 4 000 ₽", "Оплатить: Маша — 6 000 ₽"]
    assert buttons[0]["url"].endswith(mcp.yk(1))
    assert "пропуск Ср 2 дек" in to_a[0]["text"] and "пропуск Пт 4 дек" in to_a[0]["text"]
    to_b = fake_tg.to(B)
    assert any("ссылка пока не готова" in m["text"] for m in to_b)                # письмо без кнопки
    assert any(m.get("reply_markup", {}).get("keyboard") for m in to_b)           # и просьба о телефоне
    group = fake_tg.to(section.by_chat(_chat[0])["chat_id"])
    assert len(group) == 1 and "оплатили 0 из 4" in group[0]["text"]
    coach = fake_tg.to(COACH)[-1]
    assert "писем родителям 2" in coach["text"] and "ссылок на оплату 2" in coach["text"]
    assert coach["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"b:{bill_id}:retry"

    db.run("UPDATE guardians SET phone = '79005556677' WHERE tg_id = ?", (B,))     # Борис прислал телефон
    payments_ui.dispatch_bill(bill_id, COACH, retry=True)
    assert len(mcp.created) == 3 and len(fake_tg.to(A)) == 1                       # Анне второй раз не пишем
    assert fake_tg.to(B)[-1]["reply_markup"]["inline_keyboard"][0][0]["text"] == "Оплатить: Ваня — 6 500 ₽"
    assert len(fake_tg.to(section.by_chat(_chat[0])["chat_id"])) == 1                # отчёт не дублируется


def test_report_is_edited_not_reposted():
    sid, ids, bill_id = setup_demo()
    payments_ui.dispatch_bill(bill_id, COACH)
    chat = section.by_chat(_chat[0])["chat_id"]
    assert len(fake_tg.to(chat)) == 1
    mcp.status[mcp.yk(1)] = ("succeeded", 400000, None)
    for e in payments.poll_once():
        payments_ui.handle_event(*e)
    edits = fake_tg.to(chat, "editMessageText")
    assert len(fake_tg.to(chat)) == 1 and len(edits) == 1
    assert edits[0]["message_id"] == payments.report_message_id(bill_id)
    assert "оплатили 1 из 4 · 4 000 из 23 000 ₽" in edits[0]["text"]
    assert any("✅ Оплата получена: Лёша, декабрь — 4 000 ₽" in m["text"] for m in fake_tg.to(A))


def test_answer_bill():
    sid, ids, bill_id = setup_demo()
    sec = section.by_chat(_chat[0])
    q = {"topic": "amount", "month": "2026-12"}
    text, markup, need_phone = payments_ui.answer_bill(sec, A, [ids["Лёша"], ids["Маша"]], q, 2026)
    assert text.startswith("Счёт «Футбол 2016» за декабрь:") and "9 зан." in text and not need_phone
    assert len(markup["inline_keyboard"]) == 2 and len(mcp.created) == 2           # ссылки создались по запросу
    text2, markup2, _ = payments_ui.answer_bill(sec, A, [ids["Лёша"], ids["Маша"]], q, 2026)
    assert markup2 == markup and len(mcp.created) == 2                              # та же ссылка
    mcp.status[mcp.yk(1)] = ("succeeded", 400000, None)
    payments.poll_once()
    text3, markup3, _ = payments_ui.answer_bill(sec, A, [ids["Лёша"], ids["Маша"]], {**q, "topic": "paid"}, 2026)
    assert text3.startswith("Оплата за декабрь:") and "✅ оплачено" in text3 and "⏳ не оплачено" in text3
    assert len(markup3["inline_keyboard"]) == 1
    _, _, need_phone = payments_ui.answer_bill(sec, B, [ids["Ваня"]], q, 2026)
    assert need_phone
    text4, _, _ = payments_ui.answer_bill(sec, A, [ids["Лёша"]], {"topic": "amount", "month": "2027-01"}, 2026)
    assert "ещё не готов" in text4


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
            import traceback
            print(f"✗ {name}: {type(e).__name__}: {e}")
            traceback.print_exc(limit=3)
    print(f"\n{len(tests) - failed}/{len(tests)} прошло")
    sys.exit(1 if failed else 0)
