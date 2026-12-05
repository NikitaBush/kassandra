"""Родитель: ссылка-приглашение → подтверждение → guardians → телефон для чеков (54-ФЗ).

Привязка только по ссылке от тренера: иначе родитель мог бы отметить чужого ребёнка.
"""
import logging
import re

import callbacks
import db
import tg

log = logging.getLogger(__name__)

PHONE_KEYBOARD = {
    "keyboard": [[{"text": "📱 Поделиться номером", "request_contact": True}]],
    "resize_keyboard": True,
    "one_time_keyboard": True,
}
NO_KEYBOARD = {"remove_keyboard": True}
PHONE_TEXT = ("Пришлите, пожалуйста, номер телефона кнопкой ниже (или напишите его сообщением).\n"
              "Номер нужен только для электронного чека об оплате по закону 54-ФЗ.")


def _invite(code: str):
    return db.one(
        "SELECT i.code, m.id AS member_id, m.name AS kid, s.id AS section_id, s.title "
        "FROM invites i JOIN members m ON m.id = i.member_id JOIN sections s ON s.id = m.section_id "
        "WHERE i.code = ? AND m.active = 1", (code,))


def _full_name(user: dict) -> str:
    return " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or user.get("username") or ""


def _has_phone(tg_id: int) -> bool:
    return db.one("SELECT 1 FROM guardians WHERE tg_id = ? AND phone IS NOT NULL", (tg_id,)) is not None


def start_invite(message: dict, code: str) -> None:
    """/start i<code> в личке."""
    chat_id, user = message["chat"]["id"], message["from"]
    inv = _invite(code)
    if inv is None:
        tg.send(chat_id, "Ссылка-приглашение не найдена или устарела. Попросите тренера прислать новую.")
        return
    linked = db.one("SELECT 1 FROM guardians WHERE member_id = ? AND tg_id = ?", (inv["member_id"], user["id"]))
    if linked:
        tg.send(chat_id, f"Вы уже привязаны: {inv['kid']}, секция «{inv['title']}».")
        _ask_phone_if_missing(chat_id, user["id"])
        return
    tg.send(chat_id, f"Вы — родитель ребёнка {inv['kid']} в секции «{inv['title']}»?", markup={
        "inline_keyboard": [[{"text": "Да", "callback_data": f"i:{code}:y"},
                             {"text": "Нет", "callback_data": f"i:{code}:n"}]]})


@callbacks.on("i")
def on_invite_button(cq: dict, rest: str) -> None:
    code, _, answer = rest.rpartition(":")
    user = cq["from"]
    msg = cq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id", user["id"])
    inv = _invite(code)
    if inv is None:
        tg.answer_callback(cq["id"], "Приглашение устарело", alert=True)
        return
    if answer != "y":
        tg.answer_callback(cq["id"])
        _edit(msg, "Хорошо, не привязываю. Если ошиблись — откройте ссылку ещё раз.")
        return
    others = db.q("SELECT name FROM guardians WHERE member_id = ? AND tg_id <> ? ORDER BY linked_at",
                  (inv["member_id"], user["id"]))
    sec = db.one("SELECT * FROM sections WHERE id = ?", (inv["section_id"],))
    # У ребёнка уже есть родитель — второй по той же ссылке только после ✅ тренера.
    # Тренер сам себе (и демо-секция, где пользователь — тренер) подтверждать не должен.
    if others and user["id"] != sec["owner_tg_id"]:
        _request_coach(cq, msg, inv, sec, user, [o["name"] or "без имени" for o in others])
        return
    if not link(inv, user, user["id"]):  # повторное нажатие — без второго сообщения
        tg.answer_callback(cq["id"], "Уже привязано")
        return
    tg.answer_callback(cq["id"], "Готово")
    _edit(msg, linked_text(inv))
    _ask_phone_if_missing(chat_id, user["id"])


def link(inv, user: dict, actor_tg_id: int) -> bool:
    """guardians += (ребёнок, человек); телефон — из его других привязок. → True, если добавили."""
    with db.transaction():
        phone = db.one("SELECT phone FROM guardians WHERE tg_id = ? AND phone IS NOT NULL", (user["id"],))
        added = db.run(
            "INSERT OR IGNORE INTO guardians (member_id, tg_id, name, phone) VALUES (?, ?, ?, ?)",
            (inv["member_id"], user["id"], _full_name(user), phone["phone"] if phone else None))
        if added:
            db.audit("guardian_linked", inv["section_id"], actor_tg_id,
                     {"member_id": inv["member_id"], "invite": inv["code"], "tg_id": user["id"]})
    return bool(added)


def linked_text(inv) -> str:
    return (f"✓ Привязал: {inv['kid']}, секция «{inv['title']}».\n"
            f"Сюда буду присылать счета и ссылки на оплату.")


def _who(user: dict) -> str:
    name = _full_name(user) or f"id {user['id']}"
    return f"{name} (@{user['username']})" if user.get("username") else name


def _request_coach(cq: dict, msg: dict, inv, sec, user: dict, others: list[str]) -> None:
    import actions  # здесь, а не наверху: actions импортирует onboarding
    text = (f"🔐 {_who(user)} хочет привязаться к ребёнку {inv['kid']}. "
            f"Уже привязан: {', '.join(others)}. Привязать?")
    payload = {"code": inv["code"], "member_id": inv["member_id"], "user": {
        k: user.get(k) for k in ("id", "first_name", "last_name", "username")}, "text": text}
    existing = db.one("SELECT id, status FROM proposals WHERE section_id = ? AND kind = 'guardian' "
                      "AND json_extract(ref, '$.member_id') = ? AND json_extract(ref, '$.user.id') = ? "
                      "ORDER BY id DESC LIMIT 1", (sec["id"], inv["member_id"], user["id"]))
    if existing is not None and existing["status"] == "proposed":
        tg.answer_callback(cq["id"], "Запрос уже у тренера")
        return
    if existing is not None and existing["status"] == "rejected":
        tg.answer_callback(cq["id"])
        _edit(msg, "Тренер не подтвердил привязку")
        return
    pid = actions._new_proposal(sec["id"], "guardian", payload)
    db.audit("guardian_requested", sec["id"], user["id"], {"member_id": inv["member_id"], "proposal_id": pid})
    tg.answer_callback(cq["id"])
    if actions._dm_owner(sec, text, actions._coach_buttons(pid)):
        _edit(msg, "Отправил запрос тренеру — привяжу после подтверждения")
    else:
        _edit(msg, "Отправил запрос тренеру — привяжу после подтверждения. "
                   "Если долго нет ответа, напомните тренеру открыть бота.")


def _ask_phone_if_missing(chat_id: int, tg_id: int) -> None:
    if not _has_phone(tg_id):
        tg.send(chat_id, PHONE_TEXT, markup=PHONE_KEYBOARD)


def handle_contact(message: dict) -> None:
    """Сообщение с контактом в личке: принимаем только собственный номер отправителя."""
    if message["chat"].get("type") != "private":
        return
    chat_id, user, contact = message["chat"]["id"], message["from"], message["contact"]
    if contact.get("user_id") != user["id"]:
        tg.send(chat_id, "Нужен ваш собственный номер — нажмите кнопку «Поделиться номером».",
                markup=PHONE_KEYBOARD)
        return
    raw = re.sub(r"\D", "", contact.get("phone_number", ""))
    phone = normalize_phone(raw) or (raw if 10 <= len(raw) <= 15 else None)  # иностранный — как есть, E.164
    if phone is None:
        tg.send(chat_id, "Не получилось прочитать номер, попробуйте ещё раз.", markup=PHONE_KEYBOARD)
        return
    if _save_phone(user["id"], phone, "contact"):
        if not _demo_keyboard_after_phone(chat_id, user["id"]):
            tg.send(chat_id, "Спасибо, номер сохранён. Чеки об оплате придут на него.", markup=NO_KEYBOARD)
    else:
        tg.send(chat_id, "Сначала откройте ссылку-приглашение от тренера.", markup=NO_KEYBOARD)


# Похоже на телефон: только цифры, пробелы, +, -, скобки; от 10 символов.
_PHONE_LIKE = re.compile(r"^\+?[\d\s\-()]{10,20}$")


def normalize_phone(text: str) -> str | None:
    """'8 919 123-45-67', '+7 (919) 123 45 67', '79191234567' → '79191234567'. Иначе None."""
    digits = re.sub(r"\D", "", text)
    if len(digits) != 11 or digits[0] not in "78":
        return None
    return "7" + digits[1:]


def handle_phone_text(message: dict) -> bool:
    """Номер текстом в личке — запасной способ, если у родителя ещё нет телефона.
    True — сообщение было про телефон и обработано."""
    text = (message.get("text") or "").strip()
    user_id, chat_id = message["from"]["id"], message["chat"]["id"]
    if not _PHONE_LIKE.match(text):
        return False
    is_guardian = db.one("SELECT 1 FROM guardians WHERE tg_id = ?", (user_id,)) is not None
    if not is_guardian or _has_phone(user_id):
        return False
    phone = normalize_phone(text)
    if phone is None:
        tg.send(chat_id, "Не похоже на российский номер: нужно 11 цифр, например +7 919 123-45-67. "
                         "Или нажмите кнопку «Поделиться номером».", markup=PHONE_KEYBOARD)
        return True
    _save_phone(user_id, phone, "text")
    if not _demo_keyboard_after_phone(chat_id, user_id):
        tg.send(chat_id, "Номер сохранён", markup=NO_KEYBOARD)
    return True


def _demo_keyboard_after_phone(chat_id: int, tg_id: int) -> bool:
    """В демо после телефона — не убираем клавиатуру, а ставим клавиатуру сценария. → True, если это демо."""
    import demo  # здесь: demo тянет seed_demo/billing, обычному онбордингу не нужен
    if chat_id != tg_id or not demo.owns_demo(tg_id):
        return False
    tg.send(chat_id, "Номер сохранён.\n" + demo.KEYBOARD_TEXT, markup=demo.keyboard())
    return True


def _save_phone(tg_id: int, phone: str, via: str) -> int:
    """Телефон во все строки guardians родителя. → число обновлённых строк. Номер в журнал не пишем."""
    with db.transaction():
        changed = db.run("UPDATE guardians SET phone = ? WHERE tg_id = ?", (phone, tg_id))
        if changed:
            for r in db.q("SELECT DISTINCT m.section_id FROM guardians g JOIN members m ON m.id = g.member_id "
                          "WHERE g.tg_id = ?", (tg_id,)):
                db.audit("guardian_phone_saved", r["section_id"], tg_id, {"rows": changed, "via": via})
    return changed


def _edit(msg: dict, text: str) -> None:
    if msg.get("message_id"):
        try:
            tg.edit(msg["chat"]["id"], msg["message_id"], text)
        except tg.TelegramError as e:
            log.warning("Не удалось отредактировать сообщение: %s", e)
