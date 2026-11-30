import asyncio, json, logging, os, random, re
from urllib.parse import urlparse, parse_qs, urlencode
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, BufferedInputFile
from curl_cffi.requests import AsyncSession
from supabase import create_client

with open("/opt/sniper_bot/.env") as f:
    for line in f:
        if "=" in line:
            k, v = line.strip().split("=", 1)
            os.environ[k] = v.strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
bot = Bot(token=os.environ["BOT_TOKEN"])
dp = Dispatcher(storage=MemoryStorage())
supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])

class AddSearch(StatesGroup):
    waiting_url = State()
    waiting_title = State()

def main_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Добавить поиск")],
            [KeyboardButton(text="📋 Мои поиски"), KeyboardButton(text="❌ Удалить поиск")]
        ],
        resize_keyboard=True,
        is_persistent=True
    )

def build_vinted_url(url):
    p = parse_qs(urlparse(url).query)
    api = {"page": "1", "per_page": "15", "order": "newest_first"}
    m = {"search_text": "search_text", "catalog[]": "catalog_ids", "brand_ids[]": "brand_ids", "size_ids[]": "size_ids", "price_from": "price_from", "price_to": "price_to", "currency": "currency"}
    for bk, ak in m.items():
        if bk in p:
            api[ak] = ",".join(p[bk])
    return f"https://vinted.pl?{urlencode(api)}"

def build_kufar_api(url):
    parsed = urlparse(url)
    p = parse_qs(parsed.query)
    api = {"lang": "ru", "size": "20", "sort": "lst.d"}
    path = parsed.path.lower()
    if "muzhskaya-odezhda" in path: api["cat"] = "17010"
    elif "zhenskaya-odezhda" in path: api["cat"] = "17020"
    elif "obuv" in path: api["cat"] = "17030"
    elif "mobilnye-telefony" in path: api["cat"] = "15010"
    elif "kompyutery" in path or "noutbuki" in path: api["cat"] = "15020"
    elif "avtozapchasti" in path: api["cat"] = "2010"
    if "/r~minsk" in path: api["rgn"] = "7"
    if "/mt~apple" in path: api["mt"] = "apple"
    for k, v in p.items():
        if k not in ("sort", "size", "cursor", "r_recognize_suggester", "utm_suggestionType"):
            api[k] = ",".join(v)
    return f"https://kufar.by?{urlencode(api)}"

async def fetch_kufar(session, url):
    api_url = build_kufar_api(url)
    headers = {
        "User-Agent": "okhttp/4.11.0",
        "Accept": "application/json",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "X-App-Name": "Kufar",
        "X-Platform": "android"
    }
    try:
        async with AsyncSession() as ms:
            r = await ms.get(api_url, headers=headers, timeout=15)
        if r.status_code != 200 or not r.text.strip().startswith("{"):
            return []
        ads = r.json().get("ads", [])
        res = []
        for ad in ads:
            if not isinstance(ad, dict) or ad.get("company_ad"):
                continue
            paid = ad.get("paid_services") or {}
            if isinstance(paid, dict) and (paid.get("halva") or paid.get("poleposition")):
                continue
            aid = str(ad.get("ad_id"))
            pb = str(ad.get("price_byn", "0"))
            p_str = f"{int(pb)/100:.2f} BYN" if pb.isdigit() and int(pb) > 0 else "Договорная"
            extra = next((str(pr["vl"]) for pr in (ad.get("ad_parameters") or []) if isinstance(pr, dict) and pr.get("p") in ("size", "clothing_size", "shoes_size", "mobile_phone_memory", "condition") and pr.get("vl")), "")
            photo = next((f"https://kufar.by{img['path']}" for img in (ad.get("images") or []) if isinstance(img, dict) and img.get("path")), None)
            res.append({"id": aid, "title": ad.get("subject", "Без названия"), "price": p_str, "extra": extra, "url": ad.get("ad_link", f"https://kufar.by{aid}"), "photo": photo})
        return res
    except Exception as e:
        logging.error(f"Kufar err: {e}")
        return []

async def fetch_vinted(session, url):
    try:
        if "vinted.pl" not in str(session.cookies):
            await session.get("https://vinted.pl", timeout=15)
            await asyncio.sleep(1)
        r = await session.get(build_vinted_url(url), headers={"Accept": "application/json", "Referer": url}, timeout=15)
        if r.status_code != 200 or not r.text.strip().startswith("{"):
            return []
        return [{"id": str(it.get("id")), "title": it.get("title", "Без названия"), "price": f"{(it.get('price') or {}).get('amount', '?')} {(it.get('price') or {}).get('currency_code', 'PLN')}", "extra": it.get("size_title") or "", "url": it.get("url", f"https://vinted.plitems/{it.get('id')}"), "photo": it.get("photo", {}).get("url") if it.get("photo") else None} for it in r.json().get("items", [])]
    except Exception as e:
        logging.error(f"Vinted err: {e}")
        return []

@dp.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    supabase.table("parser_users").upsert({"user_id": m.from_user.id, "username": m.from_user.username or "", "plan_type": "vip", "max_links": 30, "is_active": True}).execute()
    await m.answer("👋 Снайпер-бот готов! Используй кнопки ниже:", reply_markup=main_kb())

@dp.message(F.text == "➕ Добавить поиск")
async def add_start(m: Message, state: FSMContext):
    await state.set_state(AddSearch.waiting_url)
    await m.answer("🔗 Отправь ссылку с Kufar.by или Vinted.pl (обязательно выбери на сайте сортировку «Сначала новые»):")

@dp.message(AddSearch.waiting_url)
async def add_url(m: Message, state: FSMContext):
    url = (m.text or "").strip()
    if not url.startswith("http") or ("kufar.by" not in url and "vinted." not in url):
        await m.answer("❌ Нужна ссылка с kufar.by или vinted.pl:")
        return
    await state.update_data(url=url, platform="kufar" if "kufar.by" in url else "vinted")
    await state.set_state(AddSearch.waiting_title)
    await m.answer("✏️ Напиши название поиска (например: iPhone Минск или Stone Island):")

@dp.message(AddSearch.waiting_title)
async def add_title(m: Message, state: FSMContext):
    title = (m.text or "").strip()[:50]
    data = await state.get_data()
    await m.answer("⏳ Проверяю ссылку...")
    async with AsyncSession(impersonate="chrome124") as s:
        items = await (fetch_kufar(s, data["url"]) if data["platform"] == "kufar" else fetch_vinted(s, data["url"]))
    if not items:
        await state.clear()
        await m.answer("⚠️ По этой ссылке не нашлось объявлений. Проверь ссылку и попробуй снова.", reply_markup=main_kb())
        return
    seen = ",".join(x["id"] for x in items[:30])
    supabase.table("parser_links").insert({"user_id": m.from_user.id, "platform": data["platform"], "title": title, "original_url": data["url"], "last_item_id": seen, "is_active": True}).execute()
    await state.clear()
    first = next(iter(items))
    await m.answer(
        f"✅ Поиск «{title}» добавлен!\n"
        f"Актуальный верхний лот сейчас:\n📌 {first['title']} — {first['price']}\n\n"
        f"Теперь буду присылать только новые объявления!",
        reply_markup=main_kb()
    )

@dp.message(F.text == "📋 Мои поиски")
async def my_list(m: Message):
    links = supabase.table("parser_links").select("*").eq("user_id", m.from_user.id).eq("is_active", True).execute().data or []
    if not links:
        await m.answer("Активных поисков нет.", reply_markup=main_kb())
        return
    await m.answer("📋 Активные поиски:\n\n" + "\n\n".join([f"{i}. {l['title']} ({l['platform']})\n{l['original_url']}" for i, l in enumerate(links, 1)]), disable_web_page_preview=True, reply_markup=main_kb())

@dp.message(F.text == "❌ Удалить поиск")
async def del_menu(m: Message):
    links = supabase.table("parser_links").select("*").eq("user_id", m.from_user.id).eq("is_active", True).execute().data or []
    if not links:
        await m.answer("Удалять нечего.", reply_markup=main_kb())
        return
    await m.answer("Выбери поиск для удаления:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🗑 {l['title']}", callback_data=f"del_{l['id']}")] for l in links]))

@dp.callback_query(F.data.startswith("del_"))
async def del_cb(c: CallbackQuery):
    lid = int(c.data.removeprefix("del_"))
    supabase.table("parser_links").delete().eq("id", lid).execute()
    await c.message.edit_text("✅ Поиск удалён!")
    await c.answer("Удалено")

async def parser_loop():
    await asyncio.sleep(5)
    async with AsyncSession(impersonate="chrome124") as s:
        while True:
            try:
                for l in (supabase.table("parser_links").select("*").eq("is_active", True).execute().data or []):
                    items = await (fetch_kufar(s, l["original_url"]) if l["platform"] == "kufar" else fetch_vinted(s, l["original_url"]))
                    if not items:
                        continue
                    seen = set((l["last_item_id"] or "").split(",")) if l["last_item_id"] else set()
                    if not seen:
                        supabase.table("parser_links").update({"last_item_id": ",".join(x["id"] for x in items[:30])}).eq("id", l["id"]).execute()
                        continue
                    new_items = [x for x in items if x["id"] not in seen][:3]
                    if new_items:
                        for it in reversed(new_items):
                            ex = f"ℹ️ {it['extra']}\n" if it.get("extra") else ""
cap = f"🔥 Новый лот | {l['title']}\n\n📌 {it['title']}\n💰 {it['price']}\n{ex}🔗 {it['url']}"
sent = False
if it["photo"]:
try:
ir = await s.get(it["photo"], timeout=10)
if ir.status_code == 200 and len(ir.content) > 1000:
await bot.send_photo(l["user_id"], BufferedInputFile(ir.content, "lot.jpg"), caption=cap)
sent = True
except Exception:
pass
if not sent:
try:
await bot.send_message(l["user_id"], cap)
except Exception as e:
logging.error(f"Send err: {e}")
await asyncio.sleep(1.5)
upd = list(dict.fromkeys([x["id"] for x in items[:30]] + list(seen)))[:100]
supabase.table("parser_links").update({"last_item_id": ",".join(upd)}).eq("id", l["id"]).execute()
await asyncio.sleep(random.uniform(1.0, 2.0))
except Exception as e:
logging.error(f"Loop err: {e}")
await asyncio.sleep(30)
async def main():
asyncio.create_task(parser_loop())
await dp.start_polling(bot)
if name == "main":
asyncio.run(main())
