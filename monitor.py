"""Мониторинг аномальных цен и настоящих скидок на комплектующие на Shop.by."""
import json, os, re, time, datetime
from statistics import median
from urllib.parse import urljoin, urlsplit, parse_qs
import requests
from bs4 import BeautifulSoup

BASE = "https://shop.by"
CATEGORIES = [  # что отслеживать: адрес после shop.by
    "/pamyat/ddr_5/",                  # только DDR5
    "/videokarty/radeon_rx_9070tx/",  # только RX 9070 XT
]
URGENT = 0.50    # цена не выше 50% от медианы других продавцов
WARN = 0.80      # дешевле других на 20% и больше
DISCOUNT = 0.70  # на 30% дешевле обычной цены за последние 30 дней
DELAY = 3        # пауза между запросами, секунды
PAGES_PER_RUN, CARDS_PER_RUN, MAX_MINUTES = 400, 200, 45
STATE = "state.json"

session = requests.Session()
session.headers["User-Agent"] = "Mozilla/5.0 (compatible; personal-price-monitor)"


class Blocked(Exception):
    pass


def fetch(url):
    time.sleep(DELAY)
    r = session.get(url, timeout=30)
    if r.status_code in (403, 429):
        raise Blocked(f"Shop.by ограничил доступ (код {r.status_code})")
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text


def to_price(text):
    m = re.search(r"\d[\d\s]*,\d\d", text)
    return float(re.sub(r"\s", "", m.group()).replace(",", ".")) if m else None


def parse_list(html):
    soup = BeautifulSoup(html, "lxml")
    items = []
    for box in soup.select(".ModelList__ModelBlockItem"):
        link = box.select_one(".ModelList__InfoModelName a")
        block = box.select_one(".ModelList__PriceBlock")
        price = to_price(block.get_text(" ")) if block else None
        if link and price:
            n = re.search(r"(\d+)\s+предлож", block.get_text(" "))
            items.append((urljoin(BASE, link["href"].split("#")[0]),
                          link.get_text(" ", strip=True), price, int(n.group(1)) if n else 1))
    pages = [int(p) for a in soup.select("a.Paging__PageLink")
             for p in re.findall(r"page_id=(\d+)", a.get("href", ""))]
    return items, max(pages, default=1)


def parse_card(html, card_url):
    offers = []
    for row in BeautifulSoup(html, "lxml").select(".ShopItemList__ItemBlockRow"):
        tag = row.select_one(".ShopItemList__ItemPriceBlock .PriceBlock__PriceFirst")
        price = to_price(tag.get_text(" ")) if tag else None
        if not price:
            continue
        a = row.select_one(".ShopItemList__ShopLink")
        raw = a.get("data-link", "") if a else ""
        link = parse_qs(urlsplit(raw).query).get("url", [raw if raw.startswith("http") else card_url])[0]
        named = row.select_one("[data-shop]")
        shop = named["data-shop"] if named else urlsplit(link).netloc.removeprefix("www.")
        offers.append((price, shop, link))
    return offers


def find_anomalies(offers):
    if len(offers) < 3:
        return []
    found = []
    for i, (price, shop, link) in enumerate(offers):
        ref = median(o[0] for j, o in enumerate(offers) if j != i)
        if price <= ref * WARN:
            found.append((price, ref, shop, link))
    return found


def notify(text):
    token, chat = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
    if not token or not chat:
        print(text, "\n")
        return True
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": text}, timeout=30)
        return r.ok
    except requests.RequestException:
        return False  # не помечаем как отправленное


def alert_once(rec, key, text):
    if key not in rec["sent"] and notify(text):
        rec["sent"] = (rec["sent"] + [key])[-20:]


def handle_item(state, url, name, price, count, today):
    rec = state["items"].setdefault(url, {"days": {}, "sent": [], "last": None, "checked": False})
    old = [v for d, v in rec["days"].items() if d != today]
    if len(old) >= 7 and price <= median(old) * DISCOUNT:
        alert_once(rec, f"sale:{price}",
                   f"🔥 Настоящая скидка\n{name}\n{price:.2f} BYN, обычно около {median(old):.2f}\n{url}")
    dropped = rec["last"] and price <= rec["last"] * WARN
    if dropped and count < 3:
        alert_once(rec, f"drop:{price}",
                   f"⚠️ Резкое падение, сравнить почти не с чем\n{name}\n{price:.2f} BYN, было {rec['last']:.2f}\n{url}")
    if count >= 3:
        if dropped:
            state["urgent"][url] = name
        elif not rec["checked"]:
            state["todo"][url] = name
    rec["last"] = price
    rec["days"][today] = min(price, rec["days"].get(today, price))
    rec["days"] = dict(sorted(rec["days"].items())[-31:])


def handle_card(state, url, name):
    rec = state["items"][url]
    for price, ref, shop, link in find_anomalies(parse_card(fetch(url), url)):
        head = "🚨 АНОМАЛЬНАЯ ЦЕНА" if price <= ref * URGENT else "⚠️ Заметно дешевле других"
        alert_once(rec, f"{shop}:{price}",
                   f"{head}\n{name}\n{shop}: {price:.2f} BYN\nУ остальных медиана {ref:.2f} "
                   f"(−{(1 - price / ref) * 100:.0f}%)\nМагазин: {link}\nShop.by: {url}")
    rec["checked"] = True


def load():
    state = {"items": {}, "queue": [], "urgent": {}, "todo": {}}
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            state.update(json.load(f))
    return state


def save(state):
    with open(STATE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(STATE + ".tmp", STATE)


def run():
    state, start = load(), time.time()
    today = datetime.date.today().isoformat()
    in_time = lambda share: time.time() - start < MAX_MINUTES * 60 * share
    cards = 0
    if state.get("categories") != CATEGORIES:  # список изменили: старые очереди не нужны
        state.update(categories=CATEGORIES, queue=[], urgent={}, todo={})

    def check_cards(bucket, limit, share):
        nonlocal cards
        while state[bucket] and cards < limit and in_time(share):
            url = next(iter(state[bucket]))
            try:
                handle_card(state, url, state[bucket][url])
            except requests.RequestException as e:
                print("Ошибка карточки", url, e)
            state[bucket].pop(url)
            cards += 1

    try:
        check_cards("urgent", CARDS_PER_RUN, 1)
        pages = 0
        if not state["queue"]:
            state["queue"] = [[c, 1] for c in CATEGORIES]
        while state["queue"] and pages < PAGES_PER_RUN and in_time(0.7):
            path, page = state["queue"].pop(0)
            pages += 1
            try:
                items, last = parse_list(fetch(BASE + path + (f"?page_id={page}" if page > 1 else "")))
            except requests.RequestException as e:
                print("Ошибка списка", path, page, e)
                continue
            if page == 1:
                if not items:
                    notify(f"Монитор не нашёл товаров в {path}: проверьте адрес или разметку.")
                state["queue"] = [[path, p] for p in range(2, last + 1)] + state["queue"]
            for item in items:
                handle_item(state, *item, today)
            check_cards("urgent", CARDS_PER_RUN, 1)  # аномалии проверяем сразу
        check_cards("todo", CARDS_PER_RUN, 1)
        print(f"Страниц: {pages}, карточек: {cards}, товаров в базе: {len(state['items'])}, "
              f"ждут первой проверки: {len(state['todo'])}")
    except Blocked as e:
        notify(str(e))
    finally:
        save(state)


if __name__ == "__main__":
    run()
