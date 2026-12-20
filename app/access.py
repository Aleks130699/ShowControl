"""Разграничение доступа к веб-пульту.

С этого же компьютера (127.0.0.1 и собственные адреса в сети) права всегда полные и без пароля.
Из сети есть три роли: «редактор» (правит шоу, но не настройки программы; только с паролем), «управление» (GO, стоп, громкость, движение по сценарию, но без правки шоу и настроек)
и «просмотр» (только смотреть). Каждую можно выключить или закрыть паролем.
Если открыть без роли: берётся самая высокая роль без пароля. Явно выбрать роль можно в адресе: ?role=view&pw=...
Роль запоминается в cookie, поэтому обычные запросы страницы адрес с ролью не повторяют."""
import hashlib
import hmac
import secrets
import time

ROLES = {"view": 1, "control": 2, "edit": 3, "full": 4}      # full только с этого компьютера
NAMES = {"edit": "Редактор", "control": "Управление", "view": "Просмотр"}
CONTROL_OPS = {"go", "fire", "select", "stop_all", "stop_voice", "master", "script_go", "midi_btn", "stopwatch"}   # что можно роли «управление»
COOKIE = "sc_auth"


def clean(cfg):
    """Настройки доступа в нормальном виде: {"control": {"on", "pw"}, "view": {"on", "pw"}}."""
    cfg = cfg if isinstance(cfg, dict) else {}
    out = {}
    for role in ("edit", "control", "view"):
        c = cfg.get(role) if isinstance(cfg.get(role), dict) else {}
        out[role] = {"on": bool(c.get("on", role != "edit")), "pw": str(c.get("pw") or "")[:64]}
    return out


class Access:
    def __init__(self, settings, ips, save):
        self.st, self._ips, self._save = settings, ips, save
        self._cache = (0.0, set())
        if not self.st.get("secret"):
            self.st["secret"] = secrets.token_hex(16)
            save()

    # ---- кто пришёл
    def is_local(self, remote):
        r = (remote or "").replace("::ffff:", "")
        if r.startswith("127.") or r == "::1" or r == "localhost":
            return True
        if time.monotonic() - self._cache[0] > 30:
            self._cache = (time.monotonic(), set(self._ips()))
        return r in self._cache[1]

    def cfg(self):
        return clean(self.st.get("access"))

    # ---- пароль и cookie
    def _sig(self, role, pw):
        return hmac.new(self.st["secret"].encode(), f"{role}\0{pw}".encode(), hashlib.sha256).hexdigest()[:32]

    def token(self, role):
        return f"{role}.{self._sig(role, self.cfg()[role]['pw'])}"          # смена пароля отзывает старые cookie

    def _from_cookie(self, value):
        role, _, sig = (value or "").partition(".")
        c = self.cfg().get(role)
        if c and c["on"] and (c["pw"] or role != "edit") and hmac.compare_digest(sig, self._sig(role, c["pw"])):
            return role
        return None

    def login_ok(self, role, pw):
        c = self.cfg().get(role)
        if not c or not c["on"] or (role == "edit" and not c["pw"]):      # редактор без пароля не бывает
            return False
        return not c["pw"] or hmac.compare_digest(str(pw or ""), c["pw"])

    # ---- итог: (роль или None, cookie, которую надо выставить)
    def resolve(self, request):
        if self.is_local(request.remote):
            return ("view" if request.query.get("role") == "view" else "full"), None
        role, pw = request.query.get("role"), request.query.get("pw")
        if role is None and pw:                       # ?pw=... без роли: подходит та, чей пароль совпал
            role = next((r for r in ("edit", "control", "view") if self.login_ok(r, pw) and self.cfg()[r]["pw"]), None)
        if role in ("edit", "control", "view") and self.login_ok(role, pw):
            return role, self.token(role)
        got = self._from_cookie(request.cookies.get(COOKIE))
        if got:
            return got, None
        for role in ("control", "view"):               # роль без пароля открыта всем в сети
            c = self.cfg()[role]
            if c["on"] and not c["pw"]:
                return role, None
        return None, None

    def public(self, request):
        role, _ = self.resolve(request)
        cfg = self.cfg()
        return {"role": role, "local": self.is_local(request.remote),
                "roles": {r: {"on": cfg[r]["on"], "pw": bool(cfg[r]["pw"]), "name": NAMES[r]} for r in cfg}}
