#!/usr/bin/env python3
"""Бот для группы Telegram: раз в 2 часа публикует один случайный товар из каталога
motomir39.ru (разделы из ALLOWED_SECTIONS, без запчастей): фото, описание и цену.
Товары не повторяются, пока не будут показаны все; потом круг начинается заново.

Запуск:
    python bot.py             # работать постоянно (пост раз в POST_INTERVAL)
    python bot.py --once      # опубликовать один случайный товар прямо сейчас и выйти
    python bot.py --check     # показать каталог и пару случайных товаров (Telegram не нужен)
    python bot.py --chat-id   # показать id чатов, где бот уже получал сообщения
"""

import argparse
import html
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

BASE_URL = "https://motomir39.ru"
POST_INTERVAL = 2 * 60 * 60          # секунд между постами (2 часа)
RETRY_INTERVAL = 5 * 60              # если пост не удался — повторить через 5 минут
CATALOG_MAX_AGE = 24 * 60 * 60       # список товаров каталога обновляется раз в сутки
PAGE_DELAY = 3                       # пауза между запросами страниц каталога (сайт не любит частые)
HTTP_TIMEOUT = 20
MAX_TRIES_PER_POST = 15              # сколько случайных товаров перебрать, если попадаются запчасти
# Вкладки каталога (первый уровень, как в хлебных крошках), которые публикуем.
# Запчасти (zapchasti_*) не публикуем. «Сейф Мото» пока не найден на сайте — добавьте
# сюда его slug (часть URL вида /catalog/<slug>/), когда скажете, где он.
ALLOWED_SECTIONS = {
    "mototekhnika",
    "aksessuary_dlya_kvadro",
    "aksessuary_dlya_moto",
    "ekipirovka",
    "masla_i_smazki",
    "cfmoto",
}
DESCRIPTION_LIMIT = 500              # максимум символов описания в подписи
CAPTION_LIMIT = 1024                 # лимит Telegram на подпись к фото
SITE_ENCODING = "windows-1251"       # сайт отдаёт страницы в cp1251
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; motomir-group-bot/1.0)"}

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"      # что уже показано в текущем круге и время последнего поста
CATALOG_FILE = BASE_DIR / "catalog.json"  # кэш ссылок на товары каталога

log = logging.getLogger("motomir-bot")


@dataclass
class Product:
    url: str
    name: str
    price: str
    description: str
    image: Optional[str]
    section: str = ""  # slug вкладки каталога, например "mototekhnika"
    crumbs: str = ""   # адреса всех ссылок хлебных крошек (для поиска запчастей)


# ---------- сайт ----------

def fetch_soup(session: requests.Session, url: str, retries: int = 4) -> BeautifulSoup:
    """Страница сайта; при 503/сетевых ошибках несколько повторов с паузой."""
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            return BeautifulSoup(resp.content, "html.parser", from_encoding=SITE_ENCODING)
        except requests.RequestException:
            if attempt == retries:
                raise
            time.sleep(10 * attempt)
    raise AssertionError("unreachable")


def parse_list(soup: BeautifulSoup) -> List[str]:
    """Ссылки на товары со страницы списка, в порядке сайта (новые сверху)."""
    urls: List[str] = []
    for card in soup.select("div.item.product"):
        link = card.select_one("a.name") or card.select_one("a.picture")
        if not link or not link.get("href"):
            continue
        url = urljoin(BASE_URL, link["href"])
        if url not in urls:
            urls.append(url)
    return urls


def _last_page(soup: BeautifulSoup) -> int:
    pages = [int(m) for a in soup.select("a[href*='PAGEN_1=']")
             for m in re.findall(r"PAGEN_1=(\d+)", a["href"])]
    return max(pages, default=1)


def crawl_catalog(session: requests.Session) -> List[str]:
    """Ссылки на все товары разрешённых вкладок (со всех страниц пагинации)."""
    urls: List[str] = []
    for section in sorted(ALLOWED_SECTIONS):
        base = f"{BASE_URL}/catalog/{section}/"
        first = fetch_soup(session, base)
        found = parse_list(first)
        for page in range(2, _last_page(first) + 1):
            time.sleep(PAGE_DELAY)
            found += parse_list(fetch_soup(session, f"{base}?PAGEN_1={page}"))
        log.info("Каталог: %s — %d товаров", section, len(found))
        urls += [u for u in found if u not in urls]
        time.sleep(PAGE_DELAY)
    return urls


def get_catalog(session: requests.Session) -> List[str]:
    """Кэш каталога из catalog.json; раз в сутки перечитывается с сайта."""
    cached = None
    if CATALOG_FILE.exists():
        cached = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
        if time.time() - cached.get("updated", 0) < CATALOG_MAX_AGE and cached.get("urls"):
            return cached["urls"]
    try:
        urls = crawl_catalog(session)
    except requests.RequestException:
        if cached and cached.get("urls"):
            log.warning("Не удалось обновить каталог, использую старый список")
            return cached["urls"]
        raise
    if not urls:
        raise RuntimeError("В каталоге не найдено ни одного товара — проверьте селекторы")
    CATALOG_FILE.write_text(json.dumps({"updated": time.time(), "urls": urls},
                                       ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("Каталог обновлён: всего %d товаров", len(urls))
    return urls


def _content(soup: BeautifulSoup, selector: str) -> str:
    tag = soup.select_one(selector)
    if tag is None:
        return ""
    return (tag.get("content") or tag.get("href") or "").strip()


def _format_price(raw: str) -> str:
    if raw.isdigit():
        return f"{int(raw):,}".replace(",", " ") + " ₽"
    return raw or "уточняйте"


def _description(soup: BeautifulSoup) -> str:
    tag = soup.select_one("div.changeDescription")
    if tag is None:
        return ""
    lines = [re.sub(r"\s+", " ", line).strip() for line in tag.get_text("\n").splitlines()]
    return "\n".join(line for line in lines if line)


def _breadcrumb_hrefs(soup: BeautifulSoup) -> List[str]:
    return [a["href"] for a in soup.select("#breadcrumbs a[href]")]


def _section(hrefs: List[str]) -> str:
    """Вкладка каталога из хлебных крошек: «Главная • Каталог • МОТОТЕХНИКА • ...»."""
    for href in hrefs:
        m = re.match(r"^/catalog/([^/]+)/$", href)
        if m:
            return m.group(1)
    return ""


def is_publishable(p: Product) -> bool:
    """Вкладка из ALLOWED_SECTIONS и товар не запчасть (запчасти — в любой вкладке)."""
    return p.section in ALLOWED_SECTIONS and "zapchast" not in p.crumbs


def parse_product(soup: BeautifulSoup, url: str) -> Product:
    name = (_content(soup, 'meta[itemprop="name"]')
            or _content(soup, 'meta[property="og:title"]')
            or url)
    image = (_content(soup, 'meta[property="og:image"]')
             or _content(soup, '[itemprop="image"]'))
    hrefs = _breadcrumb_hrefs(soup)
    return Product(
        url=url,
        name=name.strip(),
        price=_format_price(_content(soup, 'meta[itemprop="price"]')),
        description=_description(soup),
        # у товаров без фото сайт подставляет заглушку empty.png — считаем, что фото нет
        image=urljoin(BASE_URL, image) if image and "empty.png" not in image else None,
        section=_section(hrefs),
        crumbs=" ".join(hrefs),
    )


# ---------- подпись ----------

def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:") + "…"


def build_caption(p: Product) -> str:
    head = f"<b>{html.escape(p.name)}</b>"
    footer = f"\n\n💰 <b>Цена:</b> {html.escape(p.price)}"
    link = f'\n🔗 <a href="{html.escape(p.url, quote=True)}">Открыть на сайте</a>'
    room = CAPTION_LIMIT - len(head) - len(footer) - len(link) - 4
    desc = ""
    if p.description and room > 50:
        desc = html.escape(_shorten(p.description, min(DESCRIPTION_LIMIT, room)))
    caption = head + (f"\n\n{desc}" if desc else "") + footer + link
    if len(caption) > CAPTION_LIMIT:  # на всякий случай: без описания
        caption = head + footer + link
    return caption


# ---------- Telegram ----------

class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token: str, session: requests.Session):
        self.api = f"https://api.telegram.org/bot{token}"
        self.session = session

    def call(self, method: str, payload: dict, retries: int = 3):
        for attempt in range(1, retries + 1):
            resp = self.session.post(f"{self.api}/{method}", json=payload, timeout=60)
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if data.get("ok"):
                return data["result"]
            retry_after = (data.get("parameters") or {}).get("retry_after")
            if resp.status_code == 429 and retry_after and attempt < retries:
                log.warning("Telegram просит подождать %s с", retry_after)
                time.sleep(retry_after + 1)
                continue
            raise TelegramError(f"{method}: {resp.status_code} {data.get('description')}")

    def upload_photo(self, chat_id: int, image: bytes, caption: str, reply_markup: dict) -> None:
        """Отправляет фото файлом: Telegram не всегда может сам скачать картинку с сайта."""
        data = {
            "chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML",
            "reply_markup": json.dumps(reply_markup),
        }
        resp = self.session.post(f"{self.api}/sendPhoto", data=data,
                                 files={"photo": ("photo.jpg", image)}, timeout=60)
        try:
            result = resp.json()
        except ValueError:
            result = {}
        if not result.get("ok"):
            raise TelegramError(f"sendPhoto(file): {resp.status_code} {result.get('description')}")


def publish(tg: Telegram, chat_id: int, p: Product, session: requests.Session) -> None:
    caption = build_caption(p)
    keyboard = {"inline_keyboard": [[{"text": "🛒 Открыть товар", "url": p.url}]]}
    if p.image:
        try:
            resp = session.get(p.image, headers=HEADERS, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            tg.upload_photo(chat_id, resp.content, caption, keyboard)
            return
        except Exception as e:
            log.warning("Фото не отправилось файлом (%s), отправляю текстом", e)
    tg.call("sendMessage", {
        "chat_id": chat_id, "text": caption, "parse_mode": "HTML",
        "reply_markup": keyboard,
    })


# ---------- состояние ----------

def load_state() -> dict:
    """{"shown": [ссылки, показанные/пропущенные в текущем круге], "last_post": unix-время}."""
    if not STATE_FILE.exists():
        return {"shown": [], "last_post": 0}
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    state.setdefault("shown", [])
    state.setdefault("last_post", 0)
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ---------- основной цикл ----------

def post_random(session: requests.Session, tg: Telegram, chat_id: int) -> bool:
    """Публикует один случайный ещё не показанный товар. True — пост отправлен."""
    catalog = get_catalog(session)
    state = load_state()
    shown = set(state["shown"])
    candidates = [u for u in catalog if u not in shown]
    if not candidates:
        log.info("Показаны все %d товаров — начинаю новый круг", len(catalog))
        state["shown"], candidates = [], list(catalog)
    random.shuffle(candidates)

    for url in candidates[:MAX_TRIES_PER_POST]:
        product = parse_product(fetch_soup(session, url), url)
        state["shown"].append(url)  # и опубликованные, и пропущенные больше в этом круге не берём
        if not is_publishable(product) or not product.image:
            why = f"раздел {product.section!r}" if product.image else "нет фото"
            log.info("Пропускаю (%s): %s", why, product.name)
            save_state(state)
            time.sleep(PAGE_DELAY)
            continue
        publish(tg, chat_id, product, session)
        state["last_post"] = time.time()
        save_state(state)
        log.info("Опубликовано: %s", product.name)
        return True
    log.warning("Не нашёл подходящего товара среди %d случайных", MAX_TRIES_PER_POST)
    return False


def check(session: requests.Session) -> None:
    """Режим проверки: показать, что бот видит на сайте (без Telegram)."""
    catalog = get_catalog(session)
    print(f"Товаров в каталоге (разделы {', '.join(sorted(ALLOWED_SECTIONS))}): {len(catalog)}\n")
    for url in random.sample(catalog, min(3, len(catalog))):
        p = parse_product(fetch_soup(session, url), url)
        print(f"Название : {p.name}")
        print(f"Раздел   : {p.section} ({'публикуем' if is_publishable(p) else 'пропускаем'})")
        print(f"Цена     : {p.price}")
        print(f"Фото     : {p.image}")
        print(f"Ссылка   : {p.url}")
        print("-" * 60)
        time.sleep(PAGE_DELAY)


def print_chat_ids(tg: Telegram) -> None:
    seen = set()
    for update in tg.call("getUpdates", {}):
        msg = (update.get("message") or update.get("my_chat_member")
               or update.get("channel_post") or {})
        chat = msg.get("chat")
        if chat and chat["id"] not in seen:
            seen.add(chat["id"])
            print(f"id={chat['id']}  тип={chat.get('type')}  название={chat.get('title', '-')}")
    if not seen:
        print("Пока пусто. Добавьте бота в группу и напишите там любое сообщение "
              "(например /start@имя_бота), затем запустите команду снова.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="опубликовать один случайный товар сейчас и выйти")
    parser.add_argument("--check", action="store_true", help="показать каталог и случайные товары")
    parser.add_argument("--chat-id", action="store_true", help="показать id чатов")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv(BASE_DIR / ".env")
    session = requests.Session()

    if args.check:
        check(session)
        return

    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        sys.exit("Не задан BOT_TOKEN в файле .env")
    tg = Telegram(token, session)

    if args.chat_id:
        print_chat_ids(tg)
        return

    chat_id_raw = os.getenv("CHAT_ID", "").strip()
    if not chat_id_raw:
        sys.exit("Не задан CHAT_ID в файле .env (см. команду --chat-id)")
    chat_id = int(chat_id_raw)

    if args.once:
        post_random(session, tg, chat_id)
        return

    log.info("Бот запущен. Случайный товар раз в %d мин", POST_INTERVAL // 60)
    retry_at = 0.0
    while True:
        # Время следующего поста считается от последнего поста (сохраняется в state.json),
        # поэтому перезапуск бота не приводит к лишним постам.
        due = max(load_state()["last_post"] + POST_INTERVAL, retry_at)
        if time.time() < due:
            time.sleep(min(60.0, due - time.time()))
            continue
        try:
            if post_random(session, tg, chat_id):
                retry_at = 0.0
                continue
        except Exception:
            log.exception("Не удалось опубликовать товар")
        retry_at = time.time() + RETRY_INTERVAL
        log.info("Повторю через %d мин", RETRY_INTERVAL // 60)


if __name__ == "__main__":
    main()
