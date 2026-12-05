"""Счёт в Telegram: /bill → таблица тренеру в личку → ✅ «Отправить родителям» / ✏️ «Пересчитать».

Расчёт и правила — в billing.py; здесь только сообщения и кнопки.
callback_data: 'b:<bill_id>:ok:<версия строк>', 'b:<bill_id>:re', 'b:<bill_id>:retry' (дослать ссылки).
"""
import logging
import threading
from datetime import date

import billing
import callbacks
import db
import fmt
import payments_ui
import tg

log = logging.getLogger(__name__)


def send_bill(sec, month: str | None, coach_id: int) -> str:
    """Готовит счёт и шлёт тренеру в личку. → короткий ответ для чата, где вызвали /bill."""
    month = billing.parse_month(month) if month else date.today().strftime("%Y-%m")
    bill, frozen, problems = billing.prepare_bill(sec["id"], month, coach_id)
    text = billing.render(bill["id"], problems)
    if frozen:
        text = "Счёт уже утверждён — показываю как есть, без пересчёта.\n\n" + text
    tg.send(coach_id, text, html=True, markup=billing.keyboard(bill["id"]))
    return f"Счёт за {fmt.month_title(month)} — у вас в личке."


@callbacks.on("b")
def on_bill_button(cq: dict, rest: str) -> None:
    parts = rest.split(":")
    bill_id, action = int(parts[0]), parts[1] if len(parts) > 1 else ""
    user_id = cq["from"]["id"]
    msg = cq.get("message") or {}
    if billing.get_bill(bill_id) is None:
        tg.answer_callback(cq["id"], "Счёт не найден")
        return

    if action == "re":
        outcome = billing.recalc(bill_id, user_id)
        if outcome == "forbidden":
            tg.answer_callback(cq["id"], "Пересчитать может только тренер секции", alert=True)
        elif outcome == "frozen":
            tg.answer_callback(cq["id"], "Счёт уже утверждён — строки не меняются", alert=True)
        else:
            tg.answer_callback(cq["id"], "Пересчитал")
            _show(msg, bill_id)
        return

    if action == "ok":
        version = parts[2] if len(parts) > 2 else ""
        outcome = billing.approve(bill_id, user_id, version)
        if outcome == "forbidden":
            tg.answer_callback(cq["id"], "Утвердить может только тренер секции", alert=True)
        elif outcome == "already":
            tg.answer_callback(cq["id"], "Счёт уже утверждён")
        elif outcome == "changed":
            tg.answer_callback(cq["id"], "Счёт пересчитали после этого сообщения — показываю актуальный", alert=True)
            _show(msg, bill_id)
        else:
            tg.answer_callback(cq["id"], "Счёт утверждён")
            _show(msg, bill_id, "✅ Утверждён — строки заморожены. Создаю ссылки на оплату и пишу родителям…")
            _in_background(payments_ui.dispatch_bill, bill_id, user_id)
        return
    if action == "retry":
        bill = billing.get_bill(bill_id)
        sec = db.one("SELECT owner_tg_id FROM sections WHERE id = ?", (bill["section_id"],))
        if sec["owner_tg_id"] != user_id:
            tg.answer_callback(cq["id"], "Только тренер секции", alert=True)
            return
        tg.answer_callback(cq["id"], "Досылаю")
        _in_background(payments_ui.dispatch_bill, bill_id, user_id, True)
        return
    tg.answer_callback(cq["id"], "Кнопка устарела")


def _show(msg: dict, bill_id: int, footer: str = "") -> None:
    text = billing.render(bill_id) + (f"\n\n{footer}" if footer else "")
    markup = billing.keyboard(bill_id)
    if msg.get("message_id"):
        try:
            tg.edit(msg["chat"]["id"], msg["message_id"], text, markup=markup, html=True)
            return
        except tg.TelegramError as e:
            if "not modified" in str(e):
                return
            log.warning("edit счёта: %s", e)
    tg.send(msg.get("chat", {}).get("id"), text, html=True, markup=markup)


def _in_background(fn, *args) -> None:
    """MCP отвечает секундами — polling Telegram не ждёт."""
    threading.Thread(target=fn, args=args, daemon=True, name=f"{fn.__name__}-{args[0]}").start()
