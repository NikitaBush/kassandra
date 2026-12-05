"""MCP-клиент ЮKassa: JSON-RPC 2.0 поверх Streamable HTTP.

- Клиент на секцию: токен берётся из переменной окружения, имя которой лежит в sections.mcp_token_env.
  Клиенты кэшируются по токену (две секции на одном магазине → один клиент).
- При подключении: initialize → notifications/initialized → tools/list → yk_tools.json.
- Аргументы инструментов строятся по их inputSchema.
- Деньги внутри проекта — копейки (int); в MCP — строка "123.00". Перевод — только здесь.

Запуск: python mcp_client.py --smoke — список инструментов и платёж на 1 ₽
        (--receipt-email / --receipt-phone — с чеком, --verbose — схемы аргументов).
"""
import json
import logging
import re
import sys
import threading
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import requests

import config

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"
TOOLS_FILE = Path(__file__).with_name("yk_tools.json")
REQUIRED_TOOLS = ("create_payment", "get_payment", "create_refund")
CONNECT_TIMEOUT, READ_TIMEOUT = 5, 30   # requests: (подключение, пауза между байтами ответа)
CALL_DEADLINE = 45                     # весь ответ (в т.ч. поток SSE) — не дольше, иначе обрываем
IDLE_RECONNECT = 300                   # простой дольше 5 мин — соединение могло умереть: переподключаемся заранее
DEFAULT_TOKEN_ENV = "YOOKASSA_MCP_TOKEN"
RETURN_URL = config.env("YK_RETURN_URL", "https://t.me/")


class McpError(Exception):
    """Ошибка MCP: JSON-RPC error или результат с isError. Текст — полный ответ сервера."""


class McpUnknownOutcome(McpError):
    """Запрос на запись (create_*) ушёл на сервер, а ответа нет: деньги могли списаться. Повторять нельзя."""


class _SessionExpired(requests.ConnectionError):
    """404 на нашу сессию: сервер запрос не выполнил — повтор безопасен."""


class _NoAnswer(McpError):
    """Поток SSE закрылся без ответа на наш id."""


class _DeadlineExceeded(requests.ReadTimeout):
    """Ответ не пришёл целиком за CALL_DEADLINE секунд."""


ERROR_LIMIT = 200


def short_error(e) -> str:
    """Текст ошибки для Telegram: не длиннее 200 символов. Полный — только в лог."""
    text = str(e)
    return text if len(text) <= ERROR_LIMIT else text[:ERROR_LIMIT - 1] + "…"


def _is_read(tool: str) -> bool:
    return tool.startswith("get_")


# ---------- деньги ----------

def kop_to_str(kop: int) -> str:
    if not isinstance(kop, int) or kop < 0:
        raise ValueError(f"Сумма в копейках должна быть целым >= 0, получено {kop!r}")
    return f"{kop // 100}.{kop % 100:02d}"


def str_to_kop(value) -> int:
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# ---------- клиент ----------

class McpClient:
    def __init__(self, url: str, token: str):
        self.url = url
        self._token = token
        self._lock = threading.RLock()
        self._id = 0
        self._http: requests.Session | None = None
        self._session_id: str | None = None
        self.tools: dict[str, dict] = {}
        self._clock = time.monotonic
        self._last_ok: float | None = None      # время последнего успешного обмена с сервером

    # --- транспорт ---

    def _headers(self) -> dict:
        h = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
            h["MCP-Protocol-Version"] = PROTOCOL_VERSION
        return h

    def _post(self, payload: dict, expect_id: int | None):
        """Один HTTP-запрос. Возвращает JSON-RPC ответ с нужным id (или None для уведомлений)."""
        deadline = self._clock() + CALL_DEADLINE
        resp = self._http.post(self.url, json=payload, headers=self._headers(),
                               timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), stream=True)
        try:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self._session_id = sid
            if resp.status_code == 404 and self._session_id:
                raise _SessionExpired("MCP: сессия истекла (404)")
            if resp.status_code >= 400:
                raise McpError(f"HTTP {resp.status_code} от MCP на {payload.get('method')}: {resp.text}")
            if expect_id is None:
                return None
            ctype = resp.headers.get("Content-Type", "")
            if "text/event-stream" in ctype:
                return self._read_sse(resp, expect_id, deadline, self._clock)
            msg = resp.json()
            for item in msg if isinstance(msg, list) else [msg]:
                if item.get("id") == expect_id:
                    return item
            raise McpError(f"В ответе MCP нет id={expect_id}: {msg}")
        finally:
            resp.close()

    @staticmethod
    def _read_sse(resp: requests.Response, expect_id: int, deadline: float | None = None,
                  clock=time.monotonic) -> dict:
        data_lines: list[str] = []
        for raw in resp.iter_lines(decode_unicode=False):
            if deadline is not None and clock() > deadline:
                raise _DeadlineExceeded(f"MCP: ответ не пришёл за {CALL_DEADLINE} с")
            line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line == "" and data_lines:
                event, data_lines = "\n".join(data_lines), []
                try:
                    msg = json.loads(event)
                except ValueError:
                    log.debug("SSE: не JSON: %s", event)
                    continue
                if isinstance(msg, dict) and msg.get("id") == expect_id:
                    return msg
        if data_lines:
            msg = json.loads("\n".join(data_lines))
            if msg.get("id") == expect_id:
                return msg
        raise _NoAnswer(f"Поток SSE закрылся без ответа на id={expect_id}")

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        rid = self._id
        payload = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        msg = self._post(payload, rid)
        if "error" in msg:
            raise McpError(f"MCP {method}: {json.dumps(msg['error'], ensure_ascii=False)}")
        return msg.get("result", {})

    def _notify(self, method: str) -> None:
        self._post({"jsonrpc": "2.0", "method": method}, None)

    # --- подключение ---

    def connect(self) -> None:
        with self._lock:
            if self._http:
                self._http.close()
            self._http = requests.Session()
            self._session_id = None
            init = self._rpc("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "kassandra", "version": "0.1"},
            })
            server = init.get("serverInfo", {})
            log.info("MCP подключён: %s %s, протокол %s", server.get("name"), server.get("version"),
                     init.get("protocolVersion"))
            self._notify("notifications/initialized")
            self._load_tools()
            self._last_ok = self._clock()

    def _load_tools(self) -> None:
        tools, cursor = [], None
        while True:
            res = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools += res.get("tools", [])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        self.tools = {t["name"]: t for t in tools}
        TOOLS_FILE.write_text(json.dumps(tools, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("MCP инструменты (%d): %s", len(tools), ", ".join(sorted(self.tools)))
        missing = [t for t in REQUIRED_TOOLS if t not in self.tools]
        if missing:
            log.error("В MCP нет нужных инструментов: %s. Есть: %s. Проверьте URL (%s) и токен.",
                      ", ".join(missing), ", ".join(sorted(self.tools)), self.url)

    # --- вызов инструмента ---

    def call_tool(self, name: str, arguments: dict):
        """tools/call с переподключением. Возвращает данные результата.
        Повтор: для чтения (get_*) — при любой сетевой ошибке; для записи (create_*) — только если запрос точно
        не дошёл до сервера (сбой при подключении, ConnectTimeout, 404 истёкшей сессии). Иначе — McpUnknownOutcome."""
        with self._lock:
            self._drop_if_idle()
            for attempt in (1, 2):
                sent = False
                try:
                    if self._http is None:
                        self.connect()
                    sent = True
                    result = self._rpc("tools/call", {"name": name, "arguments": arguments})
                    self._last_ok = self._clock()
                    break
                except _NoAnswer as e:
                    self._http = None
                    if not _is_read(name):
                        raise McpUnknownOutcome(f"MCP {name}: неизвестный исход — {e}") from None
                    raise
                except requests.RequestException as e:
                    self._http = None
                    not_delivered = not sent or isinstance(e, (requests.ConnectTimeout, _SessionExpired))
                    if not _is_read(name) and not not_delivered:
                        log.error("MCP %s: запрос ушёл, ответа нет (%s) — повторять нельзя", name, e)
                        raise McpUnknownOutcome(f"MCP {name}: неизвестный исход — запрос ушёл, "
                                                f"ответа нет ({type(e).__name__})") from None
                    if attempt == 2:
                        raise McpError(f"MCP {name}: сеть недоступна после повтора: {e}") from None
                    log.warning("MCP %s: сетевая ошибка (%s) — переподключаюсь и повторяю", name, e)
        if result.get("isError"):
            raise McpError(f"MCP {name} вернул ошибку: {_result_text(result)}")
        return _result_data(result)

    def _drop_if_idle(self) -> None:
        """Простой > IDLE_RECONNECT: старое соединение могло тихо умереть (NAT, балансировщик) —
        закрываем сессию заранее, call_tool переподключится (initialize) до вызова, а не после зависания."""
        if self._http is None or self._last_ok is None or self._clock() - self._last_ok <= IDLE_RECONNECT:
            return
        log.info("MCP: простой %d с — переподключаюсь до вызова", int(self._clock() - self._last_ok))
        try:
            self._http.close()
        except Exception as e:  # noqa: BLE001 — закрытие мёртвого соединения не должно мешать вызову
            log.debug("MCP: закрытие старой сессии: %s", e)
        self._http = None

    def schema(self, tool: str) -> dict:
        if not self.tools:
            self.connect()
        if tool not in self.tools:
            raise McpError(f"В MCP нет инструмента {tool}. Есть: {', '.join(sorted(self.tools))}")
        return self.tools[tool].get("inputSchema") or {}

    # --- платежи ---

    def create_payment(self, amount_kop: int, description: str, receipt: dict | None = None,
                       save_payment_method=None, payment_method_id: str | None = None):
        """→ (yk_id, status, url). url = None при списании сохранённой картой."""
        if amount_kop <= 0:
            raise ValueError("Сумма платежа должна быть > 0")
        values = {
            "amount": amount_kop,
            "description": description[:128],
            "capture": True,
            "receipt": receipt,
            "save_payment_method": save_payment_method,
            "payment_method_id": payment_method_id,
        }
        if not payment_method_id:
            values["confirmation"] = {"type": "redirect", "return_url": RETURN_URL}
        args = _fit(self.schema("create_payment"), values, "create_payment")
        data = self.call_tool("create_payment", args)
        yk_id = _find(data, "id") or _regex(data, r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
        status = _find(data, "status")
        url = _find(data, "confirmation_url") or _regex(data, r"https://\S+")
        if not yk_id:
            raise McpError(f"create_payment: в ответе нет id платежа: {_dump(data)}")
        return yk_id, status, url

    def get_payment(self, yk_id: str):
        """→ (status, paid_kop, payment_method_id)."""
        info = self.get_payment_info(yk_id)
        return info["status"], info["paid_kop"], info["method_id"]

    def get_payment_info(self, yk_id: str) -> dict:
        """→ {status, paid_kop, method_id, card_last4}. См. parse_payment_info."""
        return parse_payment_info(self.call_tool("get_payment", {_id_key(self.schema("get_payment")): yk_id}))

    # --- возвраты ---

    def create_refund(self, yk_payment_id: str, amount_kop: int, description: str, receipt: dict | None = None):
        """→ (yk_refund_id, status)."""
        if amount_kop <= 0:
            raise ValueError("Сумма возврата должна быть > 0")
        args = _fit(self.schema("create_refund"), {
            "payment_id": yk_payment_id, "amount": amount_kop, "description": description[:250], "receipt": receipt,
        }, "create_refund")
        data = self.call_tool("create_refund", args)
        refund_id = _find(data, "id") or _regex(data, r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
        if not refund_id:
            raise McpError(f"create_refund: в ответе нет id возврата: {_dump(data)}")
        return refund_id, _find(data, "status")

    def get_refunds(self, yk_payment_id: str) -> list[dict]:
        """Возвраты по платежу → [{id, status, amount_kop}]."""
        tool = "get_refunds" if "get_refunds" in self.tools or not self.tools else "get_refunds_list"
        data = self.call_tool(tool, {"payment_id": yk_payment_id})
        items = data.get("items") if isinstance(data, dict) else data
        if items is None and isinstance(data, dict):
            items = _find(data, "items") or []
        out = []
        for it in items if isinstance(items, list) else []:
            amount = it.get("amount")
            value = amount.get("value") if isinstance(amount, dict) else amount
            out.append({"id": it.get("id"), "status": it.get("status"),
                        "amount_kop": str_to_kop(value) if value is not None else 0})
        return out


# ---------- разбор схемы и результата ----------

def _fit(schema: dict, values: dict, tool: str) -> dict:
    """Кладёт значения в аргументы по inputSchema. Неизвестные схеме поля пропускаются."""
    props = schema.get("properties") or {}
    required = schema.get("required") or []
    # Обёртка вида {"params": {...}} — один объектный аргумент со своими полями.
    if "amount" not in props and len(props) == 1:
        (wrap, sub), = props.items()
        if sub.get("type") == "object" and "amount" in (sub.get("properties") or {}):
            return {wrap: _fit(sub, values, tool)}
    if not props:  # схема без полей — передаём в формате API ЮKassa
        props = {k: {} for k in values}
        props["amount"] = {"type": "object"}
    args = {}
    for name, value in values.items():
        if value is None or name not in props:
            continue
        if name == "amount":
            prop = props["amount"]
            if prop.get("type") == "object" or "properties" in prop:
                args["amount"] = {"value": kop_to_str(value), "currency": "RUB"}
            else:
                args["amount"] = kop_to_str(value) if prop.get("type", "string") == "string" else value / 100
                if "currency" in props:
                    args["currency"] = "RUB"
        else:
            args[name] = value
    missing = [r for r in required if r not in args]
    if missing:
        raise McpError(f"{tool}: нечем заполнить обязательные поля {missing}. "
                       f"Схема: {json.dumps(schema, ensure_ascii=False)}")
    return args


def parse_payment_info(data) -> dict:
    """Ответ get_payment → {status, paid_kop, method_id, card_last4}.
    MCP хакатона отдаёт урезанный платёж: {"id","status","amount","description","payment_method_id","created_at"} —
    без блока payment_method и поля saved. Поэтому method_id — payment_method_id верхнего уровня, а если есть
    блок payment_method — его id. Сохранена ли карта, решает вызывающий (просили ли save_payment_method)."""
    status = _find(data, "status")
    paid_kop = 0
    if status == "succeeded" or _find(data, "paid") is True:
        amount = _find(data, "amount")
        if isinstance(amount, dict):
            amount = amount.get("value")
        if amount is not None:
            paid_kop = str_to_kop(amount)
    pm = _find(data, "payment_method")
    pm = pm if isinstance(pm, dict) else {}
    card = pm.get("card") if isinstance(pm.get("card"), dict) else {}
    method_id = _find(data, "payment_method_id") or pm.get("id")
    return {"status": status, "paid_kop": paid_kop, "method_id": method_id if isinstance(method_id, str) else None,
            "card_last4": card.get("last4")}


def _id_key(schema: dict) -> str:
    props = schema.get("properties", {})
    key = next((k for k in ("payment_id", "id") if k in props), None)
    return key or next(iter(schema.get("required") or props or ["payment_id"]))


def _result_text(result: dict) -> str:
    parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
    return "\n".join(parts) or json.dumps(result, ensure_ascii=False)


def _result_data(result: dict):
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    text = _result_text(result)
    try:
        return json.loads(text)
    except ValueError:
        return text


def _find(obj, key):
    """Поиск ключа в ширину: сначала верхний уровень (id платежа, а не вложенный id карты)."""
    queue = [obj]
    while queue:
        cur = queue.pop(0)
        if isinstance(cur, dict):
            if key in cur:
                return cur[key]
            queue.extend(cur.values())
        elif isinstance(cur, list):
            queue.extend(cur)
    return None


def _regex(obj, pattern: str):
    m = re.search(pattern, obj if isinstance(obj, str) else _dump(obj))
    return m.group(0).rstrip(').,"\'') if m else None


def _dump(obj) -> str:
    return obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)


# ---------- кэш клиентов ----------

_clients: dict[str, McpClient] = {}
_clients_lock = threading.Lock()


def get_client(token_env: str = DEFAULT_TOKEN_ENV) -> McpClient:
    token = config.env(token_env or DEFAULT_TOKEN_ENV)
    if not token:
        raise McpError(f"Не задан MCP-токен в переменной {token_env} (см. .env.example)")
    with _clients_lock:
        client = _clients.get(token)
        if client is None:
            client = _clients[token] = McpClient(config.YOOKASSA_MCP_URL, token)
    return client


def probe(token_env: str) -> int:
    """Проверка токена магазина: initialize + tools/list новым клиентом. → число инструментов.
    Ошибка — McpError без значения токена в тексте."""
    token = config.env(token_env)
    if not token:
        raise McpError(f"переменной {token_env} нет в окружении бота")
    client = McpClient(config.YOOKASSA_MCP_URL, token)
    try:
        client.connect()
    except (McpError, requests.RequestException) as e:
        raise McpError(str(e).replace(token, "<TOKEN>")) from None
    finally:
        if client._http:
            client._http.close()
    missing = [t for t in REQUIRED_TOOLS if t not in client.tools]
    if missing:
        raise McpError(f"MCP ответил, но нет нужных инструментов: {', '.join(missing)}")
    return len(client.tools)


def for_section(section_id: int) -> McpClient:
    import db
    row = db.one("SELECT mcp_token_env FROM sections WHERE id = ?", (section_id,))
    if row is None:
        raise McpError(f"Секция {section_id} не найдена")
    return get_client(row["mcp_token_env"])


def create_payment(amount_kop: int, description: str, receipt=None, save_payment_method=None,
                   payment_method_id=None, token_env: str = DEFAULT_TOKEN_ENV):
    return get_client(token_env).create_payment(amount_kop, description, receipt,
                                                save_payment_method, payment_method_id)


def get_payment(yk_id: str, token_env: str = DEFAULT_TOKEN_ENV):
    return get_client(token_env).get_payment(yk_id)


# ---------- smoke ----------

def make_receipt(amount_kop: int, description: str, phone: str | None = None, email: str | None = None) -> dict:
    """Чек 54-ФЗ на одну услугу. Нужен, если в магазине включён «Режим проверки чеков».
    Ставку НДС и систему налогообложения можно переопределить в .env (YK_VAT_CODE, YK_TAX_SYSTEM_CODE)."""
    customer = {}
    if phone:
        customer["phone"] = re.sub(r"\D", "", phone)
    if email:
        customer["email"] = email
    if not customer:
        raise ValueError("Для чека нужен телефон или email плательщика")
    return {
        "customer": customer,
        "items": [{
            "description": description[:128],
            "amount": {"value": kop_to_str(amount_kop), "currency": "RUB"},
            "vat_code": int(config.env("YK_VAT_CODE", "1")),
            "quantity": 1,
            "measure": "piece",
            "payment_subject": "service",
            "payment_mode": "full_payment",
        }],
        "internet": True,
        "tax_system_code": int(config.env("YK_TAX_SYSTEM_CODE", "1")),
    }


def _arg(flag: str):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv[:-1] else None


def _smoke() -> int:
    client = get_client()
    client.connect()
    print(f"Инструменты ({len(client.tools)}), сохранены в {TOOLS_FILE.name}:")
    for name, tool in sorted(client.tools.items()):
        schema = tool.get("inputSchema") or {}
        print(f"  {name}({', '.join(schema.get('properties', {}))})  required={schema.get('required', [])}")
    if "--verbose" in sys.argv:
        for name in ("create_payment", "get_payment"):
            if name in client.tools:
                print(f"\nСхема {name}:\n{json.dumps(client.tools[name].get('inputSchema'), ensure_ascii=False, indent=2)}")
    description = "Кассандра · проверка 1 ₽"
    email, phone = _arg("--receipt-email"), _arg("--receipt-phone")
    receipt = make_receipt(100, description, phone=phone, email=email) if (email or phone) else None
    print(f"\ncreate_payment 1 ₽ {'с receipt' if receipt else 'без receipt'}...")
    try:
        yk_id, status, url = client.create_payment(100, description, receipt=receipt)
    except Exception as e:
        print(f"ОШИБКА create_payment:\n{e}")
        return 1
    print(f"id:     {yk_id}\nstatus: {status}\nurl:    {url}")
    try:
        print("get_payment →", client.get_payment(yk_id))
    except Exception as e:
        print(f"ОШИБКА get_payment:\n{e}")
        return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    if "--smoke" in sys.argv:
        try:
            sys.exit(_smoke())
        except Exception as e:
            print(f"ОШИБКА:\n{e}")
            sys.exit(1)
    print("Использование: python mcp_client.py --smoke [--verbose] [--receipt-email E | --receipt-phone 7900...]")
