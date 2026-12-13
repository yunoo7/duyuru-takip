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
OFFSET_FILE = Path(".telegram_offset.json")

MAX_SEEN_ENTRIES = 1000
MAX_SEEN_DAYS = 90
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
IGNORED_SCHEMES = {"", "javascript", "mailto", "tel"}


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
        cfg = {"sources": DEFAULT_SOURCES, "keywords": DEFAULT_KEYWORDS}
        save_config(cfg)
        return cfg

    data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    sources = data.get("sources") if isinstance(data.get("sources"), list) else DEFAULT_SOURCES
    keywords = data.get("keywords") if isinstance(data.get("keywords"), list) else DEFAULT_KEYWORDS
    return {"sources": sources, "keywords": keywords}


def save_config(config: dict) -> None:
    CONFIG_FILE.write_text(
        json.dumps(config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_offset() -> int | None:
    if not OFFSET_FILE.exists():
        return None
    try:
        data = json.loads(OFFSET_FILE.read_text(encoding="utf-8"))
        val = data.get("offset")
        return int(val) if val is not None else None
    except Exception:
        return None


def save_offset(offset: int | None) -> None:
    OFFSET_FILE.write_text(
        json.dumps({"offset": offset}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": str(chat_id),
        "text": text[:4096],
        "disable_web_page_preview": True,
    }
    resp = requests.post(api_url, json=payload, timeout=20)
    resp.raise_for_status()


def handle_commands(token: str, chat_id: str, config: dict) -> bool:
    """Bekleyen Telegram komutlarını işler. Config değişirse True döner."""
    api_url = f"https://api.telegram.org/bot{token}/getUpdates"
    params = {"timeout": 0}
    offset = load_offset()
    if offset is not None:
        params["offset"] = offset

    resp = requests.get(api_url, params=params, timeout=20)
    resp.raise_for_status()
    updates = resp.json().get("result", [])

    if not updates:
        return False

    config_changed = False
    max_update_id = None

    for upd in updates:
        update_id = upd.get("update_id")
        if isinstance(update_id, int):
            max_update_id = update_id if max_update_id is None else max(max_update_id, update_id)

        msg = upd.get("message") or upd.get("edited_message") or {}
        msg_chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()

        if msg_chat_id != str(chat_id) or not text.startswith("/"):
            continue

        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/kaynaklar":
            if not config["sources"]:
                reply = "Kayıtlı kaynak bulunmuyor."
            else:
                lines = ["Kayıtlı Kaynaklar:"]
                for idx, src in enumerate(config["sources"], start=1):
                    lines.append(f"{idx}. {src['name']} -> {src['url']}")
                reply = "\n".join(lines)
            send_telegram_message(token, chat_id, reply)

        elif cmd == "/kaynak_ekle":
            if "|" not in arg:
                send_telegram_message(
                    token,
                    chat_id,
                    "Kullanım: /kaynak_ekle Kaynak Adı | https://ornek.gov.tr/duyurular",
                )
                continue
            name_part, url_part = [p.strip() for p in arg.split("|", maxsplit=1)]
            if not name_part or not url_part.startswith(("http://", "https://")):
                send_telegram_message(
                    token,
                    chat_id,
                    "Geçersiz kaynak adı veya URL. Örnek:\n/kaynak_ekle SHGM Duyurular | https://shgm.saglik.gov.tr/...",
                )
                continue

            exists = any(
                normalize_tr(s["url"]) == normalize_tr(url_part)
                or normalize_tr(s["name"]) == normalize_tr(name_part)
                for s in config["sources"]
            )
            if exists:
                send_telegram_message(token, chat_id, "Bu kaynak zaten listede kayıtlı.")
            else:
                config["sources"].append({"name": name_part, "url": url_part})
                config_changed = True
                send_telegram_message(token, chat_id, f"Kaynak eklendi: {name_part}")

        elif cmd == "/kaynak_sil":
            if not arg:
                send_telegram_message(token, chat_id, "Kullanım: /kaynak_sil Kaynak Adı veya URL")
                continue
            target = normalize_tr(arg)
            remaining = [
                s
                for s in config["sources"]
                if normalize_tr(s["name"]) != target and normalize_tr(s["url"]) != target
            ]
            if len(remaining) == len(config["sources"]):
                send_telegram_message(token, chat_id, f"Eşleşen kaynak bulunamadı: {arg}")
            else:
                config["sources"] = remaining
                config_changed = True
                send_telegram_message(token, chat_id, f"Kaynak silindi: {arg}")

        elif cmd == "/kelimeler":
            if not config["keywords"]:
                reply = "Kayıtlı anahtar kelime bulunmuyor."
            else:
                reply = "Kayıtlı Anahtar Kelimeler:\n- " + "\n- ".join(config["keywords"])
            send_telegram_message(token, chat_id, reply)

        elif cmd == "/kelime_ekle":
            if not arg:
                send_telegram_message(token, chat_id, "Kullanım: /kelime_ekle sağlık personeli")
                continue
            cleaned_kw = " ".join(arg.split())
            exists = any(normalize_tr(k) == normalize_tr(cleaned_kw) for k in config["keywords"])
            if exists:
                send_telegram_message(token, chat_id, f"Kelime zaten mevcut: {cleaned_kw}")
            else:
                config["keywords"].append(cleaned_kw)
                config_changed = True
                send_telegram_message(token, chat_id, f"Anahtar kelime eklendi: {cleaned_kw}")

        elif cmd == "/kelime_sil":
            if not arg:
                send_telegram_message(token, chat_id, "Kullanım: /kelime_sil kelime")
                continue
            target = normalize_tr(arg)
            remaining = [k for k in config["keywords"] if normalize_tr(k) != target]
            if len(remaining) == len(config["keywords"]):
                send_telegram_message(token, chat_id, f"Kelime bulunamadı: {arg}")
            else:
                config["keywords"] = remaining
                config_changed = True
                send_telegram_message(token, chat_id, f"Anahtar kelime silindi: {arg}")

        elif cmd == "/yardim":
            help_text = (
                "Komutlar:\n"
                "/kaynaklar — Kaynakları listeler\n"
                "/kaynak_ekle Ad | URL — Kaynak ekler\n"
                "/kaynak_sil Ad veya URL — Kaynak siler\n"
                "/kelimeler — Kelimeleri listeler\n"
                "/kelime_ekle kelime — Kelime ekler\n"
                "/kelime_sil kelime — Kelime siler"
            )
            send_telegram_message(token, chat_id, help_text)

    if max_update_id is not None:
        save_offset(max_update_id + 1)

    if config_changed:
        save_config(config)

    return config_changed


def load_seen() -> dict[str, dict]:
    if not STATE_FILE.exists():
        return {}
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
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
    handle_commands(bot_token, chat_id, config)

    seen_map = load_seen()
    is_first_run = len(seen_map) == 0
    new_matches = []
    failed_sources = []

    for source in config["sources"]:
        try:
            candidates = fetch_candidates(source)
        except Exception as exc:
            print(f"[HATA] {source['name']} okunamadı: {exc}")
            failed_sources.append(source["name"])
            continue

        for item in candidates:
            item_id = make_id(source["name"], item["title"], item["url"])
            if item_id in seen_map:
                continue

            seen_map[item_id] = {
                "title": item["title"],
                "source": source["name"],
                "url": item["url"],
                "seen_at": now_iso(),
            }

            matched_kw = matches_keywords(item["title"], config["keywords"])
            if not is_first_run and matched_kw:
                new_matches.append({
                    "source": source["name"],
                    "title": item["title"],
                    "url": item["url"],
                    "keyword": matched_kw,
                })

    seen_map = prune_seen(seen_map)
    save_seen(seen_map)

    if is_first_run:
        send_telegram_message(
            bot_token,
            chat_id,
            "Duyuru takip botu başlatıldı ve mevcut duyurular kaydedildi. Alımlarla ilgili yeni duyuru çıktığında haber vereceğim.",
        )
        return

    for match in new_matches:
        msg = (
            f"Yeni Duyuru Tespit Edildi!\n"
            f"Kaynak: {match['source']}\n"
            f"Başlık: {match['title']}\n"
            f"Kelime: {match['keyword']}\n"
            f"Bağlantı: {match['url']}"
        )
        send_telegram_message(bot_token, chat_id, msg)
        time.sleep(0.4)

    if failed_sources:
        print(f"[UYARI] Erişilemeyen kaynaklar: {', '.join(failed_sources)}")


if __name__ == "__main__":
    main()
