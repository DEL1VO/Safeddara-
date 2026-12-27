"""Бот ресторана «Чаман»: Telegram-бот + сайт (миниапп) + хранение данных в закрытом репозитории GitHub."""
import asyncio, base64, hashlib, hmac, json, logging, os, re, secrets, time
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import ClientSession, ClientTimeout, web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, WebAppInfo)

# ---------- настройки из переменных Bothost ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")          # ключ доступа к закрытому репозиторию
DATA_REPO = os.getenv("DATA_REPO", "")                # "логин/название-репозитория"
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")      # пароль для самого первого запуска
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))}  # необязательно
PORT = int(os.getenv("PORT", "3000"))
_domain = os.getenv("WEBAPP_URL") or os.getenv("DOMAIN", "")
WEBAPP_URL = ("https://" + re.sub(r"^https?://", "", _domain).strip("/")) if _domain else ""
INDEX = Path(__file__).with_name("index.html")

log = logging.getLogger("chaman")


# ---------- перевод ----------
GOOGLE_KEY = os.getenv("GOOGLE_TRANSLATE_KEY", "")   # необязательно: официальный API Google

# Национальные названия: шаблон в русском/таджикском тексте, по-таджикски, по-английски.
# Добавляйте свои строки сюда.
NAMES = [
    (r"[кқ][уӯ]рутоб\w*", "Қурутоб", "Qurutob"),
    (r"шакароб\w*", "Шакароб", "Shakarob"),
    (r"манту\w*", "Манту", "Manti"),
    (r"самб[уӯ]с\w*", "Самбӯса", "Sambusa"),
    (r"ла[гғ]мон\w*", "Лағмон", "Lagman"),
    (r"чак[- ]?чак\w*", "Чакчак", "Chak-chak"),
]
# Эти слова переводятся по смыслу: шурбо / шурпа = суп
SOUP = r"(?:суп[\s-]+)?(?:ш[уӯ]рбо|шурп[аыуе])(?![а-яё])"


def prepare(text, lang):
    """Подставляет нужное написание названий до машинного перевода."""
    for pattern, tg, en in NAMES:
        text = re.sub(r"(?<!\w)" + pattern, tg if lang == "tg" else en, text, flags=re.I)
    return re.sub(r"(?<!\w)" + SOUP, "шӯрбо" if lang == "tg" else "суп", text, flags=re.I)


async def machine(http, text, lang):
    if GOOGLE_KEY:
        async with http.post("https://translation.googleapis.com/language/translate/v2",
                             params={"key": GOOGLE_KEY},
                             json={"q": text, "source": "ru", "target": lang, "format": "text"}) as r:
            r.raise_for_status()
            return (await r.json())["data"]["translations"][0]["translatedText"]
    async with http.get("https://translate.googleapis.com/translate_a/single",
                        params={"client": "gtx", "sl": "ru", "tl": lang, "dt": "t", "q": text}) as r:
        r.raise_for_status()
        return "".join(x[0] for x in (await r.json(content_type=None))[0])


async def translate(http, text, lang):
    """Перевод или None, если сервис недоступен (повторим при следующем сохранении)."""
    ready = prepare(text, lang)
    if not re.search("[а-яёӣӯқғҳҷ]", ready, re.I):
        return ready[:1].upper() + ready[1:]
    try:
        out = (await machine(http, ready, lang)).strip()
        return out[:1].upper() + out[1:] if out else None
    except Exception as e:
        log.warning("перевод не удался: %s", type(e).__name__)
        return None


UNITS = {"г": ("г", "g"), "гр": ("г", "g"), "кг": ("кг", "kg"), "мл": ("мл", "ml"), "л": ("л", "l"),
         "шт": ("дона", "pc"), "порция": ("порсия", "portion"), "порции": ("порсия", "portions"),
         "порций": ("порсия", "portions"), "количество": ("Миқдор", "Quantity"),
         "вес": ("Вазн", "Weight"), "объём": ("Ҳаҷм", "Volume"), "объем": ("Ҳаҷм", "Volume")}


def measure(text, i):
    return re.sub(r"[А-Яа-яЁё]+", lambda m: UNITS.get(m[0].lower(), (m[0], m[0]))[i], text)


async def add_translations(db, old):
    cache = {}
    for d in old.get("dishes", []):
        for field, values in d.get("tr", {}).items():
            if not (field == "n" and d.get("man")):
                cache[values[0]] = values
    for values in old.get("catTr", []):
        if values:
            cache[values[0]] = values
    limit = asyncio.Semaphore(4)

    async with ClientSession(timeout=ClientTimeout(total=8)) as http:
        async def three(text):
            if not text:
                return ["", "", ""]
            known = cache.get(text, [text, None, None])
            async def one(i, lang):
                if known[i]:
                    return known[i]
                async with limit:
                    return await translate(http, text, lang)
            return [text, *await asyncio.gather(one(1, "tg"), one(2, "en"))]

        async def dish(d):
            name, about = await asyncio.gather(three(d.get("n", "")), three(d.get("c", "")))
            for i, lang in ((1, "tg"), (2, "en")):
                manual = str((d.get("man") or {}).get(lang, "")).strip()
                if manual:
                    name[i] = manual
            w = d.get("w", "")
            d["tr"] = {"n": name, "c": about, "w": [w, measure(w, 0), measure(w, 1)]}

        await asyncio.gather(*(dish(d) for d in db["dishes"]))
        db["catTr"] = list(await asyncio.gather(
            *(three(c) if c is not None else asyncio.sleep(0) for c in db["cats"])))


# ---------- хранилище: файлы в репозитории GitHub ----------
class GitHub:
    def __init__(self):
        self.http: ClientSession | None = None

    async def _req(self, method, path, raw=False, **kw):
        if self.http is None:
            self.http = ClientSession(headers={
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "chaman-bot"})
        accept = "application/vnd.github.raw+json" if raw else "application/vnd.github+json"
        url = f"https://api.github.com/repos/{DATA_REPO}/contents/{path}"
        async with self.http.request(method, url, headers={"Accept": accept}, **kw) as r:
            if r.status == 404 and method == "GET":
                return None
            if r.status >= 300:
                raise RuntimeError(f"GitHub {r.status}: {(await r.text())[:200]}")
            return await r.read() if raw else await r.json()

    async def read(self, path):
        return await self._req("GET", path, raw=True)

    async def sha(self, path):
        info = await self._req("GET", path)
        return info["sha"] if isinstance(info, dict) else None

    async def write(self, path, content: bytes):
        body = {"message": f"update {path}", "content": base64.b64encode(content).decode()}
        sha = await self.sha(path)
        if sha:
            body["sha"] = sha
        await self._req("PUT", path, json=body)

    async def delete(self, path):
        sha = await self.sha(path)
        if sha:
            await self._req("DELETE", path, json={"message": f"delete {path}", "sha": sha})


class Store:
    def __init__(self, gh):
        self.gh = gh
        self.lock = asyncio.Lock()
        self.data = {"rev": 0, "db": {"cats": [], "dishes": [], "banners": {}}}
        self.auth = {}
        self.images = {}

    async def load(self):
        raw = await self.gh.read("data.json")
        if raw:
            self.data = json.loads(raw)
        raw = await self.gh.read("auth.json")
        if raw:
            self.auth = json.loads(raw)
        else:
            if len(ADMIN_PASSWORD) < 6:
                raise SystemExit("Задайте ADMIN_PASSWORD (не короче 6 символов)")
            await self.set_password(ADMIN_PASSWORD, [])

    async def _dump(self, path, obj):
        await self.gh.write(path, json.dumps(obj, ensure_ascii=False, indent=1).encode())

    # пароль хранится только в виде хеша
    @staticmethod
    def _hash(password, salt):
        return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()

    def check_password(self, password):
        return bool(password) and hmac.compare_digest(
            self._hash(password, self.auth["salt"]), self.auth["hash"])

    async def set_password(self, password, admins):
        salt = secrets.token_hex(16)
        auth = {"salt": salt, "hash": self._hash(password, salt), "admins": admins}
        await self._dump("auth.json", auth)
        self.auth = auth

    async def add_admin(self, user_id):
        async with self.lock:
            if user_id not in self.auth["admins"]:
                auth = {**self.auth, "admins": self.auth["admins"] + [user_id]}
                await self._dump("auth.json", auth)
                self.auth = auth

    async def save(self, db):
        """Фото из data:-ссылок кладём отдельными файлами, в data.json остаются только адреса."""
        async def put(value):
            m = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)", value or "")
            if not m:
                if re.fullmatch(r"/img/[0-9a-f]{24}\.(jpeg|png|webp)", value or ""):
                    return value
                raise ValueError("неверное фото")
            blob = base64.b64decode(m[2])
            name = f"{hashlib.sha256(blob).hexdigest()[:24]}.{m[1]}"
            if name not in self.images and await self.gh.sha(f"img/{name}") is None:
                await self.gh.write(f"img/{name}", blob)
            self.images[name] = blob
            return f"/img/{name}"

        for dish in db["dishes"]:
            dish["img"] = await put(dish["img"])
        for key in list(db["banners"]):
            db["banners"][key] = await put(db["banners"][key])
        await add_translations(db, self.data["db"])
        data = {"rev": self.data["rev"] + 1, "db": db}
        await self._dump("data.json", data)
        self.data = data

    async def translate_missing(self):
        """Переводит то, что было добавлено раньше или не перевелось из-за сбоя."""
        async with self.lock:
            db = self.data["db"]
            todo = any("tr" not in d or any(None in v for v in d["tr"].values()) for d in db["dishes"])
            todo = todo or len(db.get("catTr", [])) != len(db["cats"]) or any(v and None in v for v in db.get("catTr", []))
            if todo:
                await self.save(json.loads(json.dumps(db)))

    async def clear(self):
        async with self.lock:
            old = self.data["db"]
            names = {d["img"] for d in old.get("dishes", [])} | set(old.get("banners", {}).values())
            data = {"rev": self.data["rev"] + 1, "db": {"cats": [], "dishes": [], "banners": {}}}
            await self._dump("data.json", data)
            self.data = data
            for name in names:
                try:
                    await self.gh.delete(name.lstrip("/"))
                except Exception:
                    log.exception("не удалось удалить %s", name)
            self.images.clear()


store = Store(GitHub())


# ---------- защита ----------
fails: dict[str, list[float]] = {}


def blocked(who):
    fails[who] = [t for t in fails.get(who, []) if time.time() - t < 600]
    return len(fails[who]) >= 5


def try_password(who, password):
    if blocked(who):
        return False
    if store.check_password(password):
        fails.pop(who, None)
        return True
    fails[who].append(time.time())
    return False


def _sign(text):
    # ключ зависит от хеша пароля: после смены пароля старые входы перестают действовать
    key = (BOT_TOKEN + store.auth["hash"]).encode()
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def make_token(user_id=0):
    body = f"{int(time.time()) + 12 * 3600}.{user_id}"
    return f"{body}.{_sign(body)}"


def token_user(request):
    """id пользователя Telegram (0 для входа из браузера) или ошибка 401."""
    parts = request.headers.get("Authorization", "").removeprefix("Bearer ").split(".")
    if (len(parts) == 3 and parts[0].isdigit() and int(parts[0]) > time.time()
            and hmac.compare_digest(parts[2], _sign(f"{parts[0]}.{parts[1]}"))):
        return int(parts[1])
    raise web.HTTPUnauthorized()


def telegram_user(init_data):
    """Проверка подписи Telegram Mini App."""
    fields = dict(parse_qsl(init_data))
    got = fields.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), got):
        return None
    if time.time() - int(fields.get("auth_date", 0)) > 86400:
        return None
    return json.loads(fields.get("user", "{}")).get("id")


# ---------- сайт и API ----------
async def index(request):
    return web.FileResponse(INDEX, headers={"Cache-Control": "no-cache"})


async def get_data(request):
    return web.json_response(store.data, headers={"Cache-Control": "no-store"})


async def post_data(request):
    token_user(request)
    body = await request.json()
    async with store.lock:
        if body.get("rev") != store.data["rev"]:
            raise web.HTTPConflict()
        db = body.get("db")
        if not (isinstance(db, dict) and isinstance(db.get("dishes"), list)
                and isinstance(db.get("banners"), dict) and isinstance(db.get("cats"), list)):
            raise web.HTTPBadRequest()
        try:
            await store.save(db)
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest()
    return web.json_response(store.data)


async def api_login(request):
    body = await request.json()
    who = request.headers.get("X-Forwarded-For", request.remote or "?").split(",")[-1].strip()
    if not try_password(who, str(body.get("password", ""))):
        raise web.HTTPTooManyRequests() if blocked(who) else web.HTTPForbidden()
    return web.json_response({"token": make_token()})


async def api_telegram(request):
    body = await request.json()
    user_id = telegram_user(str(body.get("initData", "")))
    if not user_id or user_id not in store.auth["admins"]:
        raise web.HTTPForbidden()
    return web.json_response({"token": make_token(user_id)})


async def api_send_qr(request):
    user_id = token_user(request)
    if not user_id:
        raise web.HTTPBadRequest()
    png = base64.b64decode((await request.json())["png"].split(",", 1)[1])
    await request.app["bot"].send_document(user_id, BufferedInputFile(png, "qr-menu.png"))
    return web.json_response({"ok": True})


async def image(request):
    name = request.match_info["name"]
    if not re.fullmatch(r"[0-9a-f]{24}\.(jpeg|png|webp)", name):
        raise web.HTTPNotFound()
    if name not in store.images:
        blob = await store.gh.read(f"img/{name}")
        if blob is None:
            raise web.HTTPNotFound()
        store.images[name] = blob
    return web.Response(body=store.images[name], content_type="image/" + name.split(".")[1],
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


def make_app(bot):
    app = web.Application(client_max_size=40 * 1024 * 1024)
    app["bot"] = bot
    app.add_routes([web.get("/", index), web.get("/api/data", get_data), web.post("/api/data", post_data),
                    web.post("/api/login", api_login), web.post("/api/telegram", api_telegram),
                    web.post("/api/qr", api_send_qr), web.get("/img/{name}", image)])
    return app


# ---------- бот ----------
TEXTS = {   # русский текст: (тоҷикӣ, English)
    "🍽 Меню": ("🍽 Меню", "🍽 Menu"), "⚙️ Админ": ("⚙️ Админ", "⚙️ Admin"),
    "🔑 Изменить пароль": ("🔑 Иваз кардани рамз", "🔑 Change password"),
    "🔐 Панель админ": ("🔐 Панели админ", "🔐 Admin panel"),
    "🗑 Очистить данные": ("🗑 Тоза кардани маълумот", "🗑 Clear data"),
    "Ресторан «Чаман», Safeddara. Выберите действие:": ("Тарабхонаи «Чаман», Safeddara. Амалро интихоб кунед:", "Chaman restaurant, Safeddara. Choose an action:"),
    "Отменено. Нажмите /start": ("Бекор шуд. /start-ро пахш кунед", "Cancelled. Press /start"),
    "Включите домен в Bothost и перезапустите бота": ("Доменро дар Bothost фаъол карда, ботро аз нав оғоз кунед", "Enable the domain in Bothost and restart the bot"),
    "Введите код администратора:": ("Рамзи администраторро ворид кунед:", "Enter the administrator code:"),
    "Очистить все добавленные блюда, категории, фото и ссылки?": ("Ҳамаи хӯрокҳо, категорияҳо, аксҳо ва пайвандҳои иловашуда тоза шаванд?", "Delete all added dishes, categories, photos and links?"),
    "✅ Да": ("✅ Ҳа", "✅ Yes"), "❌ Нет": ("❌ Не", "❌ No"),
    "Введите код администратора для очистки:": ("Барои тоза кардан рамзи администраторро ворид кунед:", "Enter the administrator code to clear:"),
    "Данные не тронуты.": ("Маълумот бетағйир монд.", "Nothing was changed."),
    "Введите текущий пароль (/cancel для отмены):": ("Рамзи ҷориро ворид кунед (/cancel барои бекор кардан):", "Enter the current password (/cancel to cancel):"),
    "Слишком много попыток, подождите 10 минут.": ("Кӯшиш аз ҳад зиёд, 10 дақиқа интизор шавед.", "Too many attempts, wait 10 minutes."),
    "Неверный пароль. Попробуйте ещё раз или /cancel": ("Рамз нодуруст. Боз кӯшиш кунед ё /cancel", "Wrong password. Try again or /cancel"),
    "Добро пожаловать, админ!": ("Хуш омадед, админ!", "Welcome, admin!"),
    "Очищаю…": ("Тоза мекунам…", "Clearing…"), "Данные очищены.": ("Маълумот тоза шуд.", "Data cleared."),
    "Введите новый пароль (не короче 6 символов):": ("Рамзи навро ворид кунед (на камтар аз 6 аломат):", "Enter a new password (at least 6 characters):"),
    "Пароль должен быть от 6 символов, без пробелов по краям и не начинаться с /": ("Рамз бояд на камтар аз 6 аломат бошад, бе фосила дар канорҳо ва бо / оғоз нашавад", "Password: 6+ characters, no leading or trailing spaces, must not start with /"),
    "Повторите новый пароль:": ("Рамзи навро такрор кунед:", "Repeat the new password:"),
    "Пароли не совпали. Введите новый пароль ещё раз:": ("Рамзҳо мувофиқ нестанд. Рамзи навро боз ворид кунед:", "Passwords do not match. Enter the new password again:"),
    "Пароль изменён. Он действует и в боте, и в браузере.": ("Рамз иваз шуд. Он дар бот ва браузер амал мекунад.", "Password changed. It works in the bot and the browser."),
    "Не получилось. Проверьте логи в Bothost и попробуйте ещё раз.": ("Нашуд. Логҳоро дар Bothost санҷед ва боз кӯшиш кунед.", "Something went wrong. Check the Bothost logs and try again."),
}
LANGS = ("ru", "tg", "en")
chosen: dict[int, int] = {}   # выбор языка; после перезапуска берётся из Telegram
current_lang = ContextVar("lang", default=0)


def tr(text):
    i = current_lang.get()
    return TEXTS.get(text, (text, text))[i - 1] if i else text


async def set_lang(handler, event, data):
    user = data.get("event_from_user")
    if user:
        code = (user.language_code or "ru")[:2]
        current_lang.set(chosen.get(user.id, LANGS.index(code) if code in LANGS else 0))
    return await handler(event, data)


router = Router()
router.message.outer_middleware(set_lang)
router.callback_query.outer_middleware(set_lang)
router.message.filter(F.chat.type == "private")


class Ask(StatesGroup):
    admin_code = State()
    clear_code = State()
    old_password = State()
    new_password = State()
    repeat_password = State()


def button(text, data=None, url=None):
    text = tr(text)
    if url:
        return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))
    return InlineKeyboardButton(text=text, callback_data=data)


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


def allowed(user_id):
    return not ADMIN_IDS or user_id in ADMIN_IDS


def menu_button():
    return button("🍽 Меню", url=WEBAPP_URL + "/?tab=menu") if WEBAPP_URL else button("🍽 Меню", "nourl")


def admin_keyboard():
    first = button("⚙️ Админ", url=WEBAPP_URL + "/?admin=1") if WEBAPP_URL else button("⚙️ Админ", "nourl")
    return keyboard([first], [button("🔑 Изменить пароль", "password")], [menu_button()])


async def forget(message: Message):
    """Убираем из чата сообщение с паролем."""
    try:
        await message.delete()
    except Exception:
        pass


WELCOME = Path(__file__).with_name("welcome.jpg")
GREETING = ("Добро пожаловать, {name}, в ресторан «Чаман»!",
            "{name}, ба тарабхонаи «Чаман» хуш омадед!",
            "Welcome to Chaman restaurant, {name}!")


def is_admin(user_id):
    """ADMIN_IDS, а если они не заданы, то те, кто уже вводил пароль."""
    return user_id in (ADMIN_IDS or store.auth.get("admins", []))


def language_row():
    return [button(n, f"lang_{i}") for i, n in enumerate(("🇷🇺 RU", "🇹🇯 TJ", "🇬🇧 EN"))]


async def admin_panel(message: Message):
    await message.answer(tr("Ресторан «Чаман», Safeddara. Выберите действие:"), reply_markup=keyboard(
        [button("🔐 Панель админ", "admin")], [menu_button()], [button("🗑 Очистить данные", "clear")],
        language_row()))


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    user = message.from_user
    if is_admin(user.id):
        return await admin_panel(message)
    text = GREETING[current_lang.get()].format(name=user.first_name)
    markup = keyboard([menu_button()], language_row())
    if WELCOME.exists():
        await message.answer_photo(FSInputFile(WELCOME), caption=text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)


@router.message(Command("admin"))
async def admin_command(message: Message, state: FSMContext):
    await state.clear()
    if allowed(message.from_user.id):
        await admin_panel(message)


@router.callback_query(F.data.startswith("lang_"))
async def choose_language(call: CallbackQuery, state: FSMContext):
    chosen[call.from_user.id] = i = int(call.data[-1])
    current_lang.set(i)
    await call.answer()
    await start(call.message.model_copy(update={"from_user": call.from_user}).as_(call.bot), state)


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(tr("Отменено. Нажмите /start"))


@router.callback_query(F.data == "nourl")
async def no_url(call: CallbackQuery):
    await call.answer(tr("Включите домен в Bothost и перезапустите бота"), show_alert=True)


@router.callback_query(F.data.in_({"admin", "clear", "password", "clear_yes", "clear_no"}))
async def actions(call: CallbackQuery, state: FSMContext):
    await call.answer()
    if not allowed(call.from_user.id):
        return
    await state.clear()
    if call.data == "admin":
        await state.set_state(Ask.admin_code)
        await call.message.answer(tr("Введите код администратора:"))
    elif call.data == "clear":
        await call.message.answer(
            tr("Очистить все добавленные блюда, категории, фото и ссылки?"),
            reply_markup=keyboard([button("✅ Да", "clear_yes"), button("❌ Нет", "clear_no")]))
    elif call.data == "clear_yes":
        await state.set_state(Ask.clear_code)
        await call.message.edit_text(tr("Введите код администратора для очистки:"))
    elif call.data == "clear_no":
        await call.message.edit_text(tr("Данные не тронуты."))
    elif call.data == "password":
        await state.set_state(Ask.old_password)
        await call.message.answer(tr("Введите текущий пароль (/cancel для отмены):"))


async def check_code(message: Message):
    who = f"tg{message.from_user.id}"
    ok = try_password(who, message.text or "")
    await forget(message)
    if not ok:
        await message.answer(tr("Слишком много попыток, подождите 10 минут.") if blocked(who)
                             else tr("Неверный пароль. Попробуйте ещё раз или /cancel"))
    return ok


@router.message(Ask.admin_code)
async def admin_code(message: Message, state: FSMContext):
    if await check_code(message):
        await store.add_admin(message.from_user.id)
        await state.clear()
        await message.answer(tr("Добро пожаловать, админ!"), reply_markup=admin_keyboard())


@router.message(Ask.clear_code)
async def clear_code(message: Message, state: FSMContext):
    if await check_code(message):
        await state.clear()
        await message.answer(tr("Очищаю…"))
        await store.clear()
        await message.answer(tr("Данные очищены."))


@router.message(Ask.old_password)
async def old_password(message: Message, state: FSMContext):
    if await check_code(message):
        await state.set_state(Ask.new_password)
        await message.answer(tr("Введите новый пароль (не короче 6 символов):"))


@router.message(Ask.new_password)
async def new_password(message: Message, state: FSMContext):
    text = message.text or ""
    await forget(message)
    if len(text) < 6 or text != text.strip() or text.startswith("/"):
        return await message.answer(tr("Пароль должен быть от 6 символов, без пробелов по краям и не начинаться с /"))
    await state.update_data(new=text)
    await state.set_state(Ask.repeat_password)
    await message.answer(tr("Повторите новый пароль:"))


@router.message(Ask.repeat_password)
async def repeat_password(message: Message, state: FSMContext):
    new = (await state.get_data()).get("new")
    text = message.text or ""
    await forget(message)
    if text != new:
        await state.set_state(Ask.new_password)
        return await message.answer(tr("Пароли не совпали. Введите новый пароль ещё раз:"))
    async with store.lock:
        await store.set_password(new, [message.from_user.id])
    await state.clear()
    await message.answer(tr("Пароль изменён. Он действует и в боте, и в браузере."), reply_markup=admin_keyboard())


async def main():
    logging.basicConfig(level=logging.INFO)
    missing = [n for n in ("BOT_TOKEN", "GITHUB_TOKEN", "DATA_REPO") if not globals()[n]]
    if missing:
        raise SystemExit("Не заданы переменные: " + ", ".join(missing))
    await store.load()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    @dp.errors()
    async def on_error(event):
        log.error("ошибка", exc_info=event.exception)
        msg = event.update.message or getattr(event.update.callback_query, "message", None)
        if msg:
            await msg.answer(tr("Не получилось. Проверьте логи в Bothost и попробуйте ещё раз."))

    runner = web.AppRunner(make_app(bot))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Сайт: порт %s, адрес %s", PORT, WEBAPP_URL or "не задан")
    task = asyncio.create_task(store.translate_missing())  # ссылка держит задачу живой
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
