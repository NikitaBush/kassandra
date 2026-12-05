"""Ограничения частоты в памяти процесса (по tg_id). После перезапуска бота счётчики обнуляются."""
import threading
import time
from collections import defaultdict, deque


class Window:
    """Не больше limit событий за seconds секунд на ключ (скользящее окно)."""

    def __init__(self, limit: int, seconds: float, clock=time.monotonic):
        self.limit, self.seconds, self.clock = limit, seconds, clock
        self._hits: dict = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key) -> bool:
        """True — можно (событие засчитано); False — лимит исчерпан."""
        now = self.clock()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] >= self.seconds:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def retry_in(self, key) -> int:
        """Через сколько секунд освободится место (0 — уже свободно)."""
        with self._lock:
            q = self._hits.get(key)
            if not q or len(q) < self.limit:
                return 0
            return max(1, int(self.seconds - (self.clock() - q[0]) + 0.999))


class Slots:
    """Не больше одного дела на ключ и не больше total на весь бот. Без ожидания: занято — False."""

    def __init__(self, total: int):
        self._global = threading.BoundedSemaphore(total)
        self._busy: set = set()
        self._lock = threading.Lock()

    def acquire(self, key) -> bool:
        with self._lock:
            if key in self._busy or not self._global.acquire(blocking=False):
                return False
            self._busy.add(key)
            return True

    def release(self, key) -> None:
        with self._lock:
            if key in self._busy:
                self._busy.discard(key)
                self._global.release()


ASK_SLOTS = Slots(total=2)          # /ask: 1 одновременно на пользователя, 2 процесса claude на весь бот
ASK_HOURLY = Window(10, 3600)       # /ask: 10 в час на пользователя
PARSE_MINUTE = Window(6, 60)        # разбор LLM: 6 сообщений в минуту от пользователя
DEMO_RESET = Window(1, 30)          # /demo: не чаще раза в 30 секунд
