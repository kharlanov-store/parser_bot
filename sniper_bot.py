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
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="➕ Добавить поиск")], [KeyboardButton(text="📋 Мои поиски"), KeyboardButton(text="❌ Удалить поиск")]], resize_keyboard=True)

def build_vinted_url(url):
    p = parse_qs(urlparse(url).query)
    api = {"page": "1", "per_page": "15", "order": "newest_first"}
    m = {"search_text": "search_text", "catalog[]": "catalog_ids", "brand_ids[]": "brand_ids", "size_ids[]": "size_ids", "price_from": "price_from", "price_to": "price_to", "currency": "currency"}
    for bk, ak in m.items():
        if bk in p: api[ak] = ",".join(p[bk])
    return f"https://vinted.pl?{urlencode(api)}"

async def fetch_kufar(session, url):
    headers = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124.0.0.0 Mobile Safari/537.36", "Accept-Language": "ru-RU,ru;q=0.9"}
    try:
        r = await session.get(url, headers=headers, timeout=15)
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', r.text)
        if not m: return []
        data = json.loads(m.group(1))
        listing = data.get("props", {}).get("initialState", {}).get("listing", {})
        ads = listing.get("ads", []) if isinstance(listing, dict) else []
        res = []
        for ad in ads:
            if not isinstance(ad, dict) or ad.get("company_ad"): continue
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
        if r.status_code != 200 or not r.text.strip().startswith("{"): return []
        return [{"id": str(it.get("id")), "title": it.get("title", "Без названия"), "price": f"{(it.get('price') or {}).get('amount', '?')} {(it.get('price') or {}).get('currency_code', 'PLN')}", "extra": it.get("size_title") or "", "url": it.get("url", f"https://vinted.plitems/{it.get('id')}"), "photo": it.get("photo", {}).get("url") if it.get("photo") else None} for it in r.json().get("items", [])]
    except Exception as e:
        logging.error(f"Vinted err: {e}")
        return []

@dp.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    supabase.table("parser_users").upsert({"user_id": m.from_user.id, "username": m.from_user.username or "", "plan_type": "vip", "max_links": 30, "is_active": True}).execute()
    await m.answer("👋 Снайпер-бот Kufar и Vinted запущен!\nПроверка каждые 30 секунд 24/7.", reply_markup=main_kb())

@dp.message(F.text == "➕ Добавить поиск")
async def add_start(m: Message, state: FSMContext):
    await state.set_state(AddSearch.waiting_url)
    await m.answer("🔗 Отправь ссылку с Kufar.by или Vinted.pl (обязательно с сортировкой «Сначала новые»):")

@dp.message(AddSearch.waiting_url)
async def add_url(m: Message, state: FSMContext):
    url = (m.text or "").strip()
    if not url.startswith("http") or ("kufar.by" not in url and "vinted." not in url):
        await m.answer("❌ Нужна ссылка с kufar.by или vinted.pl:")
        return
    await state.update_data(url=url, platform="kufar" if "kufar.by" in url else "vinted")
    await state.set_state(AddSearch.waiting_title)
    await m.answer("✏️ Напиши название поиска:")

@dp.message(AddSearch.waiting_title)
async def add_title(m: Message, state: FSMContext):
    title = (m.text or "").strip()[:50]
    data = await state.get_data()
    await m.answer("⏳ Запоминаю текущие лоты, чтобы не спамить старыми...")
    async with AsyncSession(impersonate="chrome124") as s:
        items = await (fetch_kufar(s, data["url"]) if data["platform"] == "kufar" else fetch_vinted(s, data["url"]))
    seen = ",".join(x["id"] for x in items[:20]) if items else None
    supabase.table("parser_links").insert({"user_id": m.from_user.id, "platform": data["platform"], "title": title, "original_url": data["url"], "last_item_id": seen, "is_active": True}).execute()
    await state.clear()
    await m.answer(f"✅ Поиск «{title}» добавлен! Зафиксировано лотов: {len(items)}.", reply_markup=main_kb())

@dp.message(F.text == "📋 Мои поиски")
async def my_list(m: Message):
    links = supabase.table("parser_links").select("*").eq("user_id", m.from_user.id).eq("is_active", True).execute().data or []
    if not links:
        await m.answer("Активных поисков пока нет.", reply_markup=main_kb())
        return
    await m.answer("📋 Активные поиски:\n\n" + "\n\n".join([f"{i}. {l['title']} ({l['platform']})\n{l['original_url']}" for i, l in enumerate(links, 1)]), disable_web_page_preview=True)

@dp.message(F.text == "❌ Удалить поиск")
async def del_menu(m: Message):
    links = supabase.table("parser_links").select("*").eq("user_id", m.from_user.id).eq("is_active", True).execute().data or []
    if not links:
        await m.answer("Удалять нечего.", reply_markup=main_kb())
        return
    await m.answer("Выбери поиск для удаления:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🗑 {l['title']}", callback_data=f"del_{l['id']}")] for l in links]))

@dp.callback_query(F.data.startswith("del_"))
async def del_cb(c: CallbackQuery):
    supabase.table("parser_links").delete().eq("id", int(c.data.split("_"))).execute()
    await c.message.edit_text("✅ Поиск удалён!")
    await c.answer()

async def parser_loop():
    await asyncio.sleep(5)
    async with AsyncSession(impersonate="chrome124") as s:
        while True:
            try:
                for l in (supabase.table("parser_links").select("*").eq("is_active", True).execute().data or []):
                    items = await (fetch_kufar(s, l["original_url"]) if l["platform"] == "kufar" else fetch_vinted(s, l["original_url"]))
                    if not items: continue
                    seen = set((l["last_item_id"] or "").split(",")) if l["last_item_id"] else set()
                    if not seen:
                        supabase.table("parser_links").update({"last_item_id": ",".join(x["id"] for x in items[:20])}).eq("id", l["id"]).execute()
                        continue
                    new_items = [x for x in items if x["id"] not in seen][:5]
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
                                except Exception: pass
                            if not sent:
                                try: await bot.send_message(l["user_id"], cap)
                                except Exception as e: logging.error(f"Send err: {e}")
                            await asyncio.sleep(1.5)
                        upd = list(dict.fromkeys([x["id"] for x in items[:20]] + list(seen)))[:35]
                        supabase.table("parser_links").update({"last_item_id": ",".join(upd)}).eq("id", l["id"]).execute()
                    await asyncio.sleep(random.uniform(1.0, 2.0))
            except Exception as e: logging.error(f"Loop err: {e}")
            await asyncio.sleep(30)

async def main():
    asyncio.create_task(parser_loop())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
