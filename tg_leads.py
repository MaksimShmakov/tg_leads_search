"""
tg_leads — поиск тёплых лидов в Telegram для фриланса по автоматизации.

Режимы:

  python tg_leads.py discover
      Ищет публичные чаты/каналы по DISCOVERY_KEYWORDS → chats.csv.
      Отбираешь живые, вступаешь.

  python tg_leads.py watch
      Читает чаты, где ТЫ состоишь, и ловит два типа сообщений:
        HOT  — человек обжёгся о прошлого спеца (доделать/пропал/кинул)
        WARM — человек просто ищет услугу (нужен бот / связать с CRM)
      Сортирует HOT вперёд, под каждым кладёт готовый черновик ответа.
      Пишет leads.csv (данные) и leads.md (удобно читать и копировать).

Скрипт только читает публичное и НИЧЕГО не отправляет. Отвечаешь ты, руками.

Установка:  pip install telethon
            pip install anthropic   # только если включишь AI-черновики
Доступ:     заполни config.py (см. my.telegram.org)
"""

import csv
import sys
import time
from datetime import datetime, timedelta, timezone

from telethon.sync import TelegramClient
from telethon.tl.functions.contacts import SearchRequest
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel, Chat

import config as cfg
import drafts


def _sleep(s):
    time.sleep(s)


def _safe(call, *args, **kwargs):
    while True:
        try:
            return call(*args, **kwargs)
        except FloodWaitError as e:
            wait = e.seconds + 2
            print(f"  FloodWait: жду {wait} сек…")
            _sleep(wait)


# ── DISCOVER ─────────────────────────────────────────────────────────────
def discover(client):
    seen = {}
    for kw in cfg.DISCOVERY_KEYWORDS:
        print(f"Ищу сообщества: {kw}")
        res = _safe(client, SearchRequest(q=kw, limit=cfg.DISCOVERY_LIMIT_PER_KEYWORD))
        for chat in res.chats:
            is_group = getattr(chat, "megagroup", False)
            is_channel = getattr(chat, "broadcast", False)
            if not (is_group or is_channel):
                continue
            if chat.id in seen:
                if kw not in seen[chat.id]["keywords"]:
                    seen[chat.id]["keywords"] += f"; {kw}"
                continue
            username = getattr(chat, "username", None)
            seen[chat.id] = {
                "type": "чат" if is_group else "канал",
                "title": getattr(chat, "title", ""),
                "username": f"@{username}" if username else "",
                "link": f"https://t.me/{username}" if username else "(приватный)",
                "subscribers": getattr(chat, "participants_count", "") or "",
                "last_activity": "",
                "keywords": kw,
                "_entity": chat,
            }
        _sleep(cfg.PAUSE)

    if cfg.DEEP_ENRICH:
        print("\nУглублённый сбор (подписчики + активность)…")
        for i, row in enumerate(seen.values(), 1):
            ent = row["_entity"]
            try:
                if isinstance(ent, Channel):
                    full = _safe(client, GetFullChannelRequest(ent))
                    row["subscribers"] = full.full_chat.participants_count or row["subscribers"]
                msgs = _safe(client.get_messages, ent, limit=1)
                if msgs:
                    row["last_activity"] = msgs[0].date.strftime("%Y-%m-%d")
            except Exception as e:
                print(f"  пропуск {row['title']}: {e}")
            if i % 10 == 0:
                print(f"  обработано {i}…")
            _sleep(cfg.PAUSE)

    rows = sorted(
        seen.values(),
        key=lambda r: (r["type"] != "чат",
                       -(int(r["subscribers"]) if str(r["subscribers"]).isdigit() else 0)),
    )
    _write_csv("chats.csv",
               ["type", "title", "username", "link", "subscribers", "last_activity", "keywords"],
               rows)
    print(f"\nГотово: {len(rows)} сообществ → chats.csv")


# ── классификатор ────────────────────────────────────────────────────────
def classify(text):
    low = text.lower()
    p = next((k for k in cfg.PAIN_KEYWORDS if k in low), None)
    if p:
        return "hot", p
    i = next((k for k in cfg.INTENT_KEYWORDS if k in low), None)
    if i:
        return "warm", i
    return None, None


# ── WATCH ────────────────────────────────────────────────────────────────
def watch(client):
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg.WATCH_DAYS_BACK)
    leads = []

    print("Собираю список твоих групп…")
    dialogs = _safe(client.get_dialogs)
    groups = [d.entity for d in dialogs
              if isinstance(d.entity, (Chat, Channel))
              and getattr(d.entity, "megagroup", isinstance(d.entity, Chat))]
    print(f"Групп для сканирования: {len(groups)}\n")

    for ent in groups:
        title = getattr(ent, "title", "?")
        username = getattr(ent, "username", None)
        print(f"Читаю: {title}")
        try:
            for msg in client.iter_messages(ent, limit=cfg.WATCH_MSG_LIMIT):
                if not msg.text:
                    continue
                if msg.date < cutoff:
                    break
                category, matched = classify(msg.text)
                if not category:
                    continue

                if username:
                    msg_link = f"https://t.me/{username}/{msg.id}"
                else:
                    msg_link = f"https://t.me/c/{ent.id}/{msg.id}"

                sender = msg.sender
                if sender is not None:
                    su = getattr(sender, "username", None)
                    author = f"@{su}" if su else (getattr(sender, "first_name", "") or "—")
                else:
                    author = "—"

                leads.append({
                    "category": category,
                    "date": msg.date.strftime("%Y-%m-%d %H:%M"),
                    "chat": title,
                    "author": author,
                    "matched": matched,
                    "text": msg.text.replace("\n", " ")[:300],
                    "message_link": msg_link,
                })
        except Exception as e:
            print(f"  пропуск ({e})")
        _sleep(cfg.PAUSE)

    # дедуп
    uniq = {l["message_link"]: l for l in leads}
    rows = list(uniq.values())

    # черновики
    if cfg.GENERATE_DRAFTS:
        print("\nГотовлю черновики ответов…")
        for r in rows:
            r["draft"] = drafts.make_draft(r["category"], r["text"], r["chat"])

    # сортировка: HOT вперёд, внутри по свежести
    rows.sort(key=lambda r: r["date"], reverse=True)
    rows.sort(key=lambda r: 0 if r["category"] == "hot" else 1)

    _write_csv("leads.csv",
               ["category", "date", "chat", "author", "matched", "text", "message_link", "draft"],
               rows)
    _write_md("leads.md", rows)

    hot = sum(1 for r in rows if r["category"] == "hot")
    warm = len(rows) - hot
    print(f"\nГотово: {len(rows)} лидов (🔥 {hot} горячих, 🙋 {warm} обычных)")
    print("Открой leads.md — там под каждым лидом готовый черновик. Допиши первую строку и отправь руками.")


# ── запись ───────────────────────────────────────────────────────────────
def _write_csv(path, fields, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def _write_md(path, rows):
    hot = [r for r in rows if r["category"] == "hot"]
    warm = [r for r in rows if r["category"] == "warm"]

    def block(r):
        return (f"### {r['chat']} · {r['author']} · {r['date']}\n"
                f"> {r['text']}\n\n"
                f"🔗 {r['message_link']}\n\n"
                f"**Черновик** _(допиши первую строку под него и отправь сам)_:\n\n"
                f"{r.get('draft', '')}\n\n---\n")

    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# Лиды из Telegram\n\n🔥 {len(hot)} горячих · 🙋 {len(warm)} обычных\n\n")
        if hot:
            f.write("## 🔥 HOT — обжёгся о прошлого спеца (пиши первым)\n\n")
            for r in hot:
                f.write(block(r))
        if warm:
            f.write("\n## 🙋 WARM — ищет услугу\n\n")
            for r in warm:
                f.write(block(r))


# ── вход ─────────────────────────────────────────────────────────────────
def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("discover", "watch"):
        print("Использование:\n  python tg_leads.py discover   # найти чаты\n"
              "  python tg_leads.py watch      # поймать лиды в твоих чатах")
        return
    if not cfg.API_ID or not cfg.API_HASH:
        print("Сначала впиши API_ID и API_HASH в config.py (см. my.telegram.org).")
        return
    with TelegramClient(cfg.SESSION, cfg.API_ID, cfg.API_HASH) as client:
        (discover if sys.argv[1] == "discover" else watch)(client)


if __name__ == "__main__":
    main()
