#!/usr/bin/env python3
"""Робот Логова: собирает новости из RSS-лент в news.json и шлёт push о срочном через ntfy.

Работает на GitHub Actions по расписанию. Только стандартная библиотека Python.
"""
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NEWS = os.path.join(ROOT, "news.json")
STATE = os.path.join(ROOT, "robot", "state.json")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
SITE = "https://void-spc.github.io/Logovo/"
UA = "Mozilla/5.0 (Logovo news robot; +https://github.com/Void-SPC/Logovo)"
TALLINN = timezone(timedelta(hours=2))


def gnews(q, lang="ru", country="EE"):
    return ("https://news.google.com/rss/search?q=" + urllib.parse.quote(q)
            + f"&hl={lang}&gl={country}&ceid={country}:{lang}")


# раздел -> список лент; у каждой ленты можно задать фильтр по категории или словам
FEEDS = {
    "err": [{"url": "https://rus.err.ee/rss"}],
    "world_extra": [{"url": "https://feeds.bbci.co.uk/russian/rss.xml", "source": "BBC"}],
    "tech": [{"url": "https://3dnews.ru/news/rss/", "source": "3DNews"}],
    "tartu": [
        {"url": gnews("Тартуский университет"), "gnews": True},
        {"url": gnews('"Tartu Ülikool"', "et"), "gnews": True},
        {"url": "https://novaator.err.ee/rss", "source": "Novaator", "need": r"tartu|TÜ "},
    ],
    "brawl": [{"url": gnews('"Brawl Stars"'), "gnews": True}],
}

LIMITS = {"estonia": 8, "world": 8, "tech": 8, "tartu": 5, "brawl": 5}
MAX_AGE_H = {"estonia": 36, "world": 36, "tech": 36, "tartu": 24 * 14, "brawl": 24 * 7}

# мусор: сплетни, гороскопы, шоу и т.п.
JUNK = re.compile(
    r"гороскоп|звезд[аы] шоу|певиц|актрис|телеведущ|свадьб|развел|развод|беременн|"
    r"слух[иа]? о|реалити|блогерш|инстаграм|модел[ьи] |скандал в сети|лайфхак|рецепт|"
    r"знак[иа] зодиака|копатыч|смешарик|вирусн[оы]е видео|мем[ыа]? ",
    re.I)

# признаки срочного (только Эстония и мир, по заголовку)
URGENT = re.compile(
    r"воздушн\w* тревог|ракетн\w* (угроз|опасн)|угроз\w* с воздуха|эвакуац|"
    r"чрезвычайн\w* (ситуац|положен)|штормов\w* предупрежд|оранжев\w* (уровень|предупрежд)|"
    r"красн\w* (уровень|предупрежд)|теракт|землетрясени|цунами|ураган|наводнени|"
    r"массов\w* отключени\w* (электр|связ)|блэкаут|нападени\w* на (эстони|нато|балти)|"
    r"введен\w* военн\w* положени|мобилизац\w* в эстони|отравлен\w* (вод|воздух)|"
    r"химическ\w* (выброс|авари)|радиац|ядерн\w* (удар|авари|угроз)|"
    r"не выходить из дома|закрыт\w* (все )?школ|отмен\w* (занятий|уроков)",
    re.I)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read()


def clean(text, limit=230):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace("·", ",")
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:—-")
        text = cut + "…"
    return text


def parse(feed):
    try:
        root = ET.fromstring(fetch(feed["url"]))
    except Exception as e:  # лента недоступна, пропускаем
        print("feed error", feed["url"], e, file=sys.stderr)
        return []
    out = []
    for it in root.iter("item"):
        title = clean(it.findtext("title"), 140)
        link = (it.findtext("link") or "").strip()
        if not title or not link.startswith("http"):
            continue
        link = link.replace("http://", "https://", 1)
        desc = it.findtext("description") or ""
        cats = [c.text or "" for c in it.findall("category")]
        src = feed.get("source", "ERR")
        if feed.get("gnews"):
            s = it.find("source")
            src = (s.text if s is not None and s.text else "Google Новости").strip()
            if title.endswith(" - " + src):
                title = title[: -len(src) - 3].strip()
            desc = ""  # у Google News в описании только ссылки
        try:
            when = parsedate_to_datetime(it.findtext("pubDate"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except Exception:
            when = datetime.now(timezone.utc)
        need = feed.get("need")
        if need and not re.search(need, title + " " + desc, re.I):
            continue
        out.append({"title": title, "text": clean(desc), "source": src, "url": link,
                    "cats": cats, "when": when})
    return out


def pick(items, section, now):
    seen, res = set(), []
    max_age = timedelta(hours=MAX_AGE_H[section])
    for n in sorted(items, key=lambda x: x["when"], reverse=True):
        if now - n["when"] > max_age:
            continue
        if JUNK.search(n["title"] + " " + n["text"]):
            continue
        key = re.sub(r"\W+", "", n["title"].lower())[:60]
        if key in seen:
            continue
        seen.add(key)
        res.append(n)
        if len(res) >= LIMITS[section]:
            break
    return res


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def notify(title, body, url):
    if not NTFY_TOPIC:
        return
    req = urllib.request.Request(
        "https://ntfy.sh/" + NTFY_TOPIC,
        data=body.encode("utf-8"),
        headers={
            # заголовки HTTP должны быть ASCII, поэтому кодируем по RFC 2047
            "Title": "=?UTF-8?B?" + __import__("base64").b64encode(title.encode()).decode() + "?=",
            "Priority": "high",
            "Tags": "rotating_light",
            "Click": url,
            "User-Agent": UA,
        },
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=20).read()
        print("notified:", title)
    except Exception as e:
        print("ntfy error", e, file=sys.stderr)


def main():
    now = datetime.now(timezone.utc)
    err = [n for f in FEEDS["err"] for n in parse(f)]
    world_err = [n for n in err if any("рубеж" in c.lower() for c in n["cats"])]
    estonia = [n for n in err if n not in world_err]
    world = world_err + [n for f in FEEDS["world_extra"] for n in parse(f)]

    sections = {
        "estonia": pick(estonia, "estonia", now),
        "world": pick(world, "world", now),
        "tech": pick([n for f in FEEDS["tech"] for n in parse(f)], "tech", now),
        "tartu": pick([n for f in FEEDS["tartu"] for n in parse(f)], "tartu", now),
        "brawl": pick([n for f in FEEDS["brawl"] for n in parse(f)], "brawl", now),
    }

    if not any(sections.values()):
        print("no news fetched, keeping old file")
        return

    state = load(STATE, {"notified": []})
    old = load(NEWS, {})

    # срочное: свежее (до 6 часов), из Эстонии или мира
    urgent = None
    for n in sections["estonia"] + sections["world"]:
        if now - n["when"] <= timedelta(hours=6) and URGENT.search(n["title"]):
            n["hot"] = True
            if urgent is None:
                urgent = n
    if urgent is None and old.get("urgent"):
        # держим старое срочное ещё 6 часов после его появления
        try:
            t = datetime.fromisoformat(old["urgent"].get("at"))
            if now - t <= timedelta(hours=6):
                urgent = dict(old["urgent"])
        except Exception:
            pass

    def out(n):
        d = {"title": n["title"], "text": n["text"], "source": n["source"], "url": n["url"]}
        if n.get("hot"):
            d["hot"] = True
        return d

    local = now.astimezone(TALLINN)
    data = {
        "updatedAt": local.isoformat(timespec="seconds"),
        "edition": "Лента обновлена",
        "urgent": None,
        "sections": {k: [out(n) for n in v] for k, v in sections.items()},
    }
    if urgent:
        if "when" in urgent:
            data["urgent"] = {**out(urgent), "at": urgent["when"].isoformat()}
        else:
            data["urgent"] = urgent

    # уведомление только один раз на каждую срочную новость
    if data["urgent"] and data["urgent"]["url"] not in state["notified"]:
        u = data["urgent"]
        body = u["title"] + (". " + u["text"] if u["text"] else "") + "\nОткрой Логово."
        notify("Срочно", body, SITE)
        state["notified"] = (state["notified"] + [u["url"]])[-50:]

    # пишем файл, только если новости изменились (время обновления не считаем)
    strip = lambda d: {k: v for k, v in d.items() if k != "updatedAt"}
    if strip(data) != strip(old):
        with open(NEWS, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print("news.json updated")
    else:
        print("no changes")
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
