import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

SOURCES = [
    {
        "name": "ÖSYM Duyurular",
        "url": "https://osym.gov.tr/Duyurular/Index",
    },
    {
        "name": "Sağlık Bakanlığı YHGM Duyurular",
        "url": "https://yhgm.saglik.gov.tr/TR,10084/duyurular.html",
    },
]

KEYWORDS = [
    "sağlık bakanlığı",
    "hemşire",
    "sözleşmeli sağlık",
    "tercih kılavuzu",
    "kpss",
    "atama",
]

STATE_FILE = Path("seen_announcements.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def load_seen() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return set(data)


def save_seen(seen_ids: set[str]) -> None:
    STATE_FILE.write_text(
        json.dumps(sorted(seen_ids), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def make_id(source_name: str, title: str, link: str) -> str:
    raw = f"{source_name}|{title.strip()}|{link.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def matches_keywords(text: str) -> bool:
    lowered = text.lower()
    return any(kw in lowered for kw in KEYWORDS)


def fetch_candidates(source: dict) -> list[dict]:
    resp = requests.get(source["url"], headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    for a_tag in soup.find_all("a", href=True):
        title = " ".join(a_tag.get_text(" ", strip=True).split())
        href = a_tag["href"].strip()
        if len(title) < 12:
            continue
        full_url = urljoin(source["url"], href)
        items.append({"title": title, "url": full_url})
    return items


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": False,
    }
    resp = requests.post(api_url, json=payload, timeout=20)
    resp.raise_for_status()


def main() -> None:
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]

    seen_ids = load_seen()
    is_first_run = len(seen_ids) == 0
    new_matches = []

    for source in SOURCES:
        try:
            candidates = fetch_candidates(source)
        except Exception as exc:
            print(f"[HATA] {source['name']} okunamadı: {exc}")
            continue

        for item in candidates:
            item_id = make_id(source["name"], item["title"], item["url"])
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)

            if not is_first_run and matches_keywords(item["title"]):
                new_matches.append({
                    "source": source["name"],
                    "title": item["title"],
                    "url": item["url"],
                })

    save_seen(seen_ids)

    if is_first_run:
        send_telegram_message(
            bot_token,
            chat_id,
            "Duyuru takip botu başlatıldı ve mevcut duyurular kaydedildi. Yeni eşleşen duyurularda haber vereceğim.",
        )
        return

    for match in new_matches:
        msg = (
            f"Yeni Duyuru Tespit Edildi!\n"
            f"Kaynak: {match['source']}\n"
            f"Başlık: {match['title']}\n"
            f"Bağlantı: {match['url']}"
        )
        send_telegram_message(bot_token, chat_id, msg)


if __name__ == "__main__":
    main()
