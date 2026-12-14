from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup

CONFIG_FILE = Path("config.json")
STATE_FILE = Path("seen_announcements.json")

MAX_SEEN_ENTRIES = 5000
MAX_SEEN_DAYS = 90
REFRESH_DAYS = 30
TR_TZ = timezone(timedelta(hours=3))

DEFAULT_SOURCES = [
    {
        "name": "ÖSYM Duyurular",
        "url": "https://osym.gov.tr/Duyurular/Index",
    },
    {
        "name": "Sağlık Bakanlığı YHGM Duyurular",
        "url": "https://yhgm.saglik.gov.tr/TR,10084/duyurular.html",
    },
]

DEFAULT_KEYWORDS = [
    "sağlık bakanlığı",
    "personel",
    "sözleşmeli",
    "hemşire",
    "tabip",
    "sağlık personeli",
    "tercih kılavuzu",
    "kpss",
    "atama",
    "alım",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}
IGNORED_SCHEMES = {"javascript", "mailto", "tel"}


def normalize_tr(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower().strip()


def now_tr() -> datetime:
    return datetime.now(TR_TZ)


def now_iso() -> str:
    return now_tr().isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=TR_TZ)
        return dt.astimezone(TR_TZ)
    except ValueError:
        return None


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {"sources": DEFAULT_SOURCES, "keywords": DEFAULT_KEYWORDS}

    data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    sources = data.get("sources") if isinstance(data.get("sources"), list) else DEFAULT_SOURCES
    keywords = data.get("keywords") if isinstance(data.get("keywords"), list) else DEFAULT_KEYWORDS
    return {"sources": sources, "keywords": keywords}


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": str(chat_id),
        "text": text[:4096],
        "disable_web_page_preview": True,
    }
    resp = requests.post(api_url, json=payload, timeout=20)
    resp.raise_for_status()


def load_seen() -> dict[str, dict]:
    if not STATE_FILE.exists():
        return {}
    raw = STATE_FILE.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    fallback_ts = now_iso()

    if isinstance(data, list):
        return {
            item_id: {
                "title": None,
                "source": None,
                "url": None,
                "seen_at": fallback_ts,
            }
            for item_id in data
            if isinstance(item_id, str)
        }

    if isinstance(data, dict):
        normalized = {}
        for item_id, meta in data.items():
            if not isinstance(item_id, str) or not isinstance(meta, dict):
                continue
            seen_at = meta.get("seen_at")
            if not parse_iso(seen_at):
                seen_at = fallback_ts
            normalized[item_id] = {
                "title": meta.get("title"),
                "source": meta.get("source"),
                "url": meta.get("url"),
                "seen_at": seen_at,
            }
        return normalized

    return {}


def prune_seen(
    seen_map: dict[str, dict],
    max_entries: int = MAX_SEEN_ENTRIES,
    max_days: int = MAX_SEEN_DAYS,
) -> dict[str, dict]:
    cutoff = now_tr() - timedelta(days=max_days)
    kept: dict[str, dict] = {}

    for item_id, meta in seen_map.items():
        seen_dt = parse_iso(meta.get("seen_at"))
        if seen_dt is None or seen_dt >= cutoff:
            kept[item_id] = meta

    if len(kept) > max_entries:
        sorted_items = sorted(
            kept.items(),
            key=lambda kv: parse_iso(kv[1].get("seen_at")) or datetime.min.replace(tzinfo=TR_TZ),
        )
        excess = len(kept) - max_entries
        for item_id, _ in sorted_items[:excess]:
            kept.pop(item_id, None)

    return kept


def save_seen(seen_map: dict[str, dict]) -> None:
    ordered = {k: seen_map[k] for k in sorted(seen_map.keys())}
    STATE_FILE.write_text(
        json.dumps(ordered, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def make_id(source_name: str, title: str, link: str) -> str:
    raw = f"{source_name}|{title.strip()}|{link.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def matches_keywords(text: str, keywords: list[str]) -> str | None:
    lowered = normalize_tr(text)
    for kw in keywords:
        if normalize_tr(kw) in lowered:
            return kw
    return None


def is_valid_href(href: str) -> bool:
    cleaned = href.strip()
    if not cleaned or cleaned.startswith("#"):
        return False
    scheme = urlparse(cleaned).scheme.lower()
    return scheme not in IGNORED_SCHEMES


def fetch_candidates(source: dict) -> list[dict]:
    resp = requests.get(source["url"], headers=HEADERS, timeout=25)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"

    soup = BeautifulSoup(resp.text, "html.parser")
    seen_in_page = set()
    items = []

    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if not is_valid_href(href):
            continue

        title = " ".join(a_tag.get_text(" ", strip=True).split())
        if len(title) < 12:
            continue

        full_url = urljoin(source["url"], href)
        pair_key = (title, full_url)
        if pair_key in seen_in_page:
            continue
        seen_in_page.add(pair_key)

        items.append({"title": title, "url": full_url})

    return items


def main() -> None:
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]

    config = load_config()
    seen_map = load_seen()
    is_first_run = len(seen_map) == 0
    # İlk kez okunan kaynağın mevcut duyuruları bildirim gönderilmeden kaydedilir.
    known_sources = {meta.get("source") for meta in seen_map.values()}
    has_legacy_state = None in known_sources
    refresh_before = now_tr() - timedelta(days=REFRESH_DAYS)
    new_matches = []
    failed_sources = []
    ok_count = 0

    for source in config["sources"]:
        try:
            candidates = fetch_candidates(source)
            if not candidates:
                raise ValueError("sayfada hiç bağlantı bulunamadı")
        except Exception as exc:
            print(f"[HATA] {source['name']} okunamadı: {exc}")
            failed_sources.append(source["name"])
            continue

        ok_count += 1
        is_new_source = source["name"] not in known_sources and not has_legacy_state

        for item in candidates:
            item_id = make_id(source["name"], item["title"], item["url"])
            if item_id in seen_map:
                # Hâlâ sayfada duran duyuru silinip tekrar "yeni" sayılmasın.
                seen_dt = parse_iso(seen_map[item_id].get("seen_at"))
                if seen_dt is None or seen_dt < refresh_before:
                    seen_map[item_id]["seen_at"] = now_iso()
                continue

            seen_map[item_id] = {
                "title": item["title"],
                "source": source["name"],
                "url": item["url"],
                "seen_at": now_iso(),
            }

            matched_kw = matches_keywords(item["title"], config["keywords"])
            if not is_new_source and matched_kw:
                new_matches.append({
                    "id": item_id,
                    "source": source["name"],
                    "title": item["title"],
                    "url": item["url"],
                    "keyword": matched_kw,
                })

    for match in new_matches:
        msg = (
            f"Yeni Duyuru Tespit Edildi!\n"
            f"Kaynak: {match['source']}\n"
            f"Başlık: {match['title']}\n"
            f"Kelime: {match['keyword']}\n"
            f"Bağlantı: {match['url']}"
        )
        try:
            send_telegram_message(bot_token, chat_id, msg)
        except requests.RequestException as exc:
            # Gönderilemeyen duyuru kaydedilmez, sonraki çalışmada tekrar denenir.
            # Hata metni bot token'ını içerebildiği için yalnızca türü yazılır.
            print(f"[HATA] Telegram gönderilemedi: {type(exc).__name__}")
            seen_map.pop(match["id"], None)
        time.sleep(1)

    save_seen(prune_seen(seen_map))

    if is_first_run and ok_count:
        send_telegram_message(
            bot_token,
            chat_id,
            "Duyuru takip botu başlatıldı ve mevcut duyurular kaydedildi. Alımlarla ilgili yeni duyuru çıktığında haber vereceğim.",
        )

    if failed_sources:
        print(f"::warning::Erişilemeyen kaynaklar: {', '.join(failed_sources)}")


if __name__ == "__main__":
    main()
