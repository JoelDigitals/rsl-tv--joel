"""
RSL Broadcast-API – öffentliche Lese-API (v1) des RSL Studios.

Alle Abfragen laufen serverseitig, werden kurz gecacht und liefern bei
Fehlern leere Daten statt einer Exception. Die Mediathek funktioniert damit
auch dann, wenn die API einmal nicht erreichbar ist – lokale Serien und
Videos werden immer angezeigt.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta

import requests
from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from django.utils.text import slugify

logger = logging.getLogger(__name__)

# Eigener Server (sslip.io). Überschreibbar per Umgebungsvariable BROADCAST_API_URL.
API_URL = os.environ.get(
    "BROADCAST_API_URL",
    "https://api.85-215-240-180.sslip.io/functions/v1/broadcast-api",
)
# Öffentliche Player-Seite (/embed, /mediathek?ausgabe=…, /studio-live/<id>).
# Überschreibbar per Umgebungsvariable BROADCAST_PLAYER_URL.
PLAYER_URL = os.environ.get("BROADCAST_PLAYER_URL", "https://tv.85-215-240-180.sslip.io").rstrip("/")
LIVE_EMBED_URL = PLAYER_URL + "/embed"
# Die API liefert in embed_url teils noch die alte Lovable-Adresse – die funktioniert nicht mehr.
_OLD_PLAYER_RE = re.compile(r"https?://[a-z0-9-]+\.lovable\.app", re.I)
TIMEOUT = 8
MAX_LIMIT = 100
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

# Cache-Dauer je Ressource (Sekunden)
CACHE_TTL = {
    "broadcast": 20,
    "studios": 30,
    "studio": 30,
    "schedule": 120,
    "news": 300,
    "library": 300,
    "programs": 600,
    "edition": 600,
    "branding": 3600,
}


def _fetch(resource, limit=MAX_LIMIT, offset=0, id=None):
    params = {"resource": resource, "limit": limit, "offset": offset}
    if id:
        params["id"] = id
    try:
        r = requests.get(API_URL, params=params, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json().get("data")
    except (requests.RequestException, ValueError) as e:
        logger.warning("Broadcast-API %s fehlgeschlagen: %s", resource, e)
        return None


# Daten bleiben bis zu 6 Stunden im Cache. Ist ein Eintrag älter als seine TTL, wird neu geladen –
# schlägt das fehl, gibt es die alten Daten statt einer leeren Seite.
STALE_TTL = 6 * 3600


def _cached(key, ttl, loader, empty):
    entry = cache.get(key)
    now = time.time()
    if isinstance(entry, dict) and "t" in entry:
        # Die Hintergrund-Aktualisierung hält diese Listen frisch – nie auf die API warten.
        if now - entry["t"] < ttl or (key in _REFRESHED_KEYS and refresher_alive()):
            return entry["v"]
    else:
        entry = None
    data = loader()
    if data is None:
        fallback = entry["v"] if entry else empty
        # Nach einem Fehler erst in 30 Sekunden wieder versuchen, damit Seiten nicht bei jedem Aufruf hängen.
        cache.set(key, {"t": now - ttl + 30, "v": fallback}, STALE_TTL if entry else 60)
        return fallback
    cache.set(key, {"t": now, "v": data}, STALE_TTL)
    return data


def _fetch_all(resource, max_items=1000):
    """Holt alle Seiten einer Listen-Ressource (limit max. 100)."""
    items, offset = [], 0
    while offset < max_items:
        page = _fetch(resource, limit=MAX_LIMIT, offset=offset)
        if page is None:
            return None if not items else items
        items.extend(page)
        if len(page) < MAX_LIMIT:
            break
        offset += MAX_LIMIT
    return items


def _list(resource):
    return _cached(f"rslapi:{resource}", CACHE_TTL[resource], lambda: _fetch_all(resource), [])


# ─────────────────────────────────────────────────────────────────────────────
# Hintergrund-Aktualisierung: lädt Programm, Nachrichten usw. regelmäßig vor und
# baut danach die wichtigsten Seiten als fertiges HTML (rsl_tv/page_cache.py).
# Läuft je Server-Prozess einmal und wird beim ersten Seitenaufruf gestartet.
# ─────────────────────────────────────────────────────────────────────────────

REFRESH_EVERY = {"broadcast": 20, "studios": 20, "schedule": 60, "news": 60, "library": 60, "programs": 60}
_REFRESHED_KEYS = {f"rslapi:{r}" for r in REFRESH_EVERY}
PREBUILD_EVERY = 60
_refresher = {"thread": None, "beat": 0.0}
_refresher_lock = threading.Lock()


def refresher_alive():
    t = _refresher["thread"]
    return bool(t and t.is_alive() and time.time() - _refresher["beat"] < 180)


def _refresh(resource):
    data = _fetch(resource, limit=1) if resource == "broadcast" else _fetch_all(resource)
    if data is not None:
        cache.set(f"rslapi:{resource}", {"t": time.time(), "v": data}, STALE_TTL)


def _refresh_loop():
    from django.db import close_old_connections
    last, last_build = {}, 0.0
    while True:
        _refresher["beat"] = time.time()
        try:
            for resource, every in REFRESH_EVERY.items():
                if time.time() - last.get(resource, 0) >= every:
                    _refresh(resource)
                    last[resource] = time.time()
            if time.time() - last_build >= PREBUILD_EVERY:
                from rsl_tv import page_cache
                page_cache.prebuild()
                last_build = time.time()
        except Exception:  # Der Thread darf nie sterben – beim nächsten Durchlauf erneut versuchen.
            logger.exception("Hintergrund-Aktualisierung fehlgeschlagen")
        finally:
            close_old_connections()
        time.sleep(5)


def ensure_refresher():
    """Startet die Hintergrund-Aktualisierung in diesem Prozess (idempotent)."""
    if refresher_alive() or os.environ.get("RSL_DISABLE_REFRESH") == "1":
        return
    with _refresher_lock:
        if refresher_alive():
            return
        _refresher["beat"] = time.time()
        t = threading.Thread(target=_refresh_loop, name="rsl-refresh", daemon=True)
        _refresher["thread"] = t
        t.start()


# ─────────────────────────────────────────────────────────────────────────────
# Hilfsfunktionen
# ─────────────────────────────────────────────────────────────────────────────

def parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return timezone.localtime(dt) if timezone.is_aware(dt) else dt
    except ValueError:
        return None


def youtube_id(url):
    if not url:
        return None
    m = re.search(r"(?:v=|youtu\.be/|embed/|shorts/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def fix_embed(url):
    """Schreibt alte lovable.app-Player-Links auf den eigenen Player-Server um."""
    return _OLD_PLAYER_RE.sub(PLAYER_URL, url or "")


def _fix_embeds_deep(value):
    if isinstance(value, str):
        return fix_embed(value) if "lovable.app" in value else value
    if isinstance(value, list):
        return [_fix_embeds_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: _fix_embeds_deep(v) for k, v in value.items()}
    return value


def is_uuid(value):
    return bool(value and UUID_RE.match(value))


def _fmt_duration(seconds):
    if not seconds:
        return ""
    seconds = int(round(seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h} Std. {m} Min."
    if m:
        return f"{m} Min."
    return f"{s} Sek."


def _program_title(p):
    """Kürzt 'Serie – Folge 12: Titel' auf 'Titel', wenn die Serie bekannt ist."""
    title = (p.get("title") or "").strip()
    series = (p.get("series_title") or "").strip()
    if series and title.startswith(series):
        rest = title[len(series):].lstrip(" –-:")
        rest = re.sub(r"^(Staffel \d+\s*[–-]\s*)?", "", rest)
        rest = re.sub(r"^Folge \d+:\s*", "", rest)
        return rest or title
    return title


def _normalize_program(p):
    if not p:
        return None
    yt = youtube_id(p.get("video_url"))
    thumb = p.get("thumbnail_url") or (f"https://i.ytimg.com/vi/{yt}/hqdefault.jpg" if yt else "")
    minutes = p.get("duration_minutes") or 0
    return {
        "id": p.get("id"),
        "title": p.get("title") or "Ohne Titel",
        "short_title": _program_title(p),
        "description": p.get("description") or "",
        "thumbnail": thumb,
        "video_url": p.get("video_url") or "",
        "video_type": p.get("video_type") or "",
        "youtube_id": yt,
        # Eigener Mediathek-Player (Spulen, Vollbild, Werbepausen alle 30 Minuten)
        "player_url": f"{PLAYER_URL}/mediathek?sendung={p.get('id')}&embed=1" if p.get("id") and p.get("video_url") else "",
        "duration_minutes": minutes,
        "duration_display": f"{minutes} Min." if minutes else "",
        "category": p.get("category") or "",
        "series_title": p.get("series_title") or "",
        "series_slug": slugify(p.get("series_title") or ""),
        "season_number": p.get("season_number"),
        "episode_number": p.get("episode_number"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Öffentliche Funktionen
# ─────────────────────────────────────────────────────────────────────────────

def get_programs():
    return [p for p in (_normalize_program(x) for x in _list("programs")) if p]


def is_ai_show(p):
    """KI-Sendungen (Nachrichten, Quiz, Jahresrückblick) gibt es nicht als Einzelvideo,
    sondern erst nach der Ausstrahlung als Aufzeichnung (Nachrichten bzw. „Sendung verpasst?“)."""
    return (p.get("video_type") or "").startswith("ai_")


def is_watchable(p):
    """Programm darf in der Mediathek als Einzelsendung verlinkt werden."""
    return bool(p) and not is_ai_show(p)


def get_program(program_id):
    return next((p for p in get_programs() if p["id"] == program_id), None)


def latest_airing(program_id):
    """Neueste bereits ausgestrahlte Aufzeichnung eines Programms (oder None)."""
    return next((i for i in get_library() if (i["program"] or {}).get("id") == program_id), None)


def get_api_series():
    """Gruppiert Programme mit series_title zu Serien (sortiert nach Folge)."""
    groups = OrderedDict()
    for p in get_programs():
        if not p["series_title"] or is_ai_show(p):
            continue
        g = groups.setdefault(p["series_slug"], {
            "slug": p["series_slug"],
            "title": p["series_title"],
            "category": p["category"],
            "episodes": [],
        })
        g["episodes"].append(p)
    result = []
    for g in groups.values():
        g["episodes"].sort(key=lambda e: (e["season_number"] or 0, e["episode_number"] or 0))
        g["thumbnail"] = next((e["thumbnail"] for e in g["episodes"] if e["thumbnail"]), "")
        g["description"] = next((e["description"] for e in g["episodes"] if e["description"]), "")
        g["count"] = len(g["episodes"])
        seasons = OrderedDict()
        for e in g["episodes"]:
            seasons.setdefault(e["season_number"] or 1, []).append(e)
        g["seasons"] = [{"number": n, "episodes": eps} for n, eps in seasons.items()]
        result.append(g)
    result.sort(key=lambda g: g["title"].lower())
    return result


def get_api_series_by_slug(slug):
    return next((s for s in get_api_series() if s["slug"] == slug), None)


def get_single_programs():
    """Programme ohne Serie (z. B. Musik, Story Times) – ohne KI-Nachrichten."""
    return [p for p in get_programs() if not p["series_title"] and is_watchable(p)]


def get_categories():
    cats = OrderedDict()
    for p in get_programs():
        if p["category"] and is_watchable(p):
            cats[slugify(p["category"])] = p["category"]
    return [{"slug": k, "name": v} for k, v in sorted(cats.items(), key=lambda x: x[1].lower())]


def get_library():
    """Ausgestrahlte Sendungen zum Nachschauen (neueste zuerst)."""
    items = []
    now = timezone.now()
    for x in _list("library"):
        end = parse_dt(x.get("end_time"))
        if end and end > now:
            continue  # erst nach der Ausstrahlung in der Mediathek
        prog = _normalize_program(x.get("programs")) or {}
        title = x.get("display_title_override") or prog.get("title") or "Sendung"
        items.append({
            "id": x.get("id"),
            "title": title,
            "short_title": x.get("display_title_override") or prog.get("short_title") or title,
            "series_title": prog.get("series_title", ""),
            "thumbnail": prog.get("thumbnail", ""),
            "duration_display": prog.get("duration_display", ""),
            "program": prog,
            "aired_at": parse_dt(x.get("start_time")),
            "embed_url": fix_embed(x.get("embed_url")),
        })
    items.sort(key=lambda i: i["aired_at"] or timezone.now(), reverse=True)
    return items


def get_library_item(item_id):
    return next((i for i in get_library() if i["id"] == item_id), None)


def _news_slots():
    """Sendeplätze je Programm aus dem Programmplan: {program_id: [(start, end), …]}."""
    slots = {}
    for x in _list("schedule"):
        start, end = parse_dt(x.get("start_time")), parse_dt(x.get("end_time"))
        if x.get("program_id") and start and end:
            slots.setdefault(x["program_id"], []).append((start, end))
    for v in slots.values():
        v.sort()
    return slots


def news_available_at(program_id, created, slots=None):
    """Ende der Ausstrahlung, für die eine Ausgabe erstellt wurde (z. B. 12:10 bzw. 20:15 Uhr).

    Der Programmplan enthält nur kommende Sendeplätze; für ältere Ausgaben wird die
    Uhrzeit des Sendeplatzes auf den Erstellungstag übertragen. Ohne Sendeplatz: sofort.
    """
    if not created:
        return None
    own = (slots if slots is not None else _news_slots()).get(program_id) or []
    upcoming = next((end for start, end in own if end > created), None)
    if upcoming and upcoming - created < timedelta(days=1):
        return upcoming
    if not own:
        return created
    tz = timezone.get_current_timezone()
    _, slot_end = own[0]
    local_end = timezone.localtime(slot_end, tz)
    local_created = timezone.localtime(created, tz)
    candidate = local_created.replace(hour=local_end.hour, minute=local_end.minute, second=0, microsecond=0)
    if candidate < local_created:
        candidate += timedelta(days=1)
    return candidate


def get_news(include_pending=False):
    """Nachrichten-Ausgaben der letzten 14 Tage – erst nach ihrer Ausstrahlung."""
    items = []
    now = timezone.now()
    slots = _news_slots()
    for x in _list("news"):
        prog = x.get("programs") or {}
        created = parse_dt(x.get("created_at"))
        available_at = news_available_at(x.get("program_id"), created, slots)
        if not include_pending and available_at and available_at > now:
            continue
        items.append({
            "id": x.get("id"),
            "title": prog.get("title") or "RSL Nachrichten",
            "thumbnail": prog.get("thumbnail_url") or "",
            "created_at": created,
            "available_at": available_at,
            "duration_display": _fmt_duration(x.get("audio_duration_seconds")),
            "embed_url": fix_embed(x.get("embed_url")),
        })
    items.sort(key=lambda i: i["created_at"] or timezone.now(), reverse=True)
    return items


def get_edition(edition_id):
    if not is_uuid(edition_id):
        return None
    pending = next((n for n in get_news(include_pending=True) if n["id"] == edition_id), None)
    if pending and pending["available_at"] and pending["available_at"] > timezone.now():
        return None  # noch nicht ausgestrahlt
    data = _cached(f"rslapi:edition:{edition_id}", CACHE_TTL["edition"],
                   lambda: _fetch("edition", id=edition_id), {})
    if not data:
        return None
    meta = pending or {}
    stories = []
    for it in data.get("items") or []:
        text = (it.get("text") or "").strip()
        stories.append({
            "kind": it.get("kind") or "report",
            "headline": it.get("headline") or "",
            "paragraphs": [p.strip() for p in text.split("\n\n") if p.strip()],
            "image_url": it.get("image_url") or "",
            "source_url": it.get("source_url") or "",
            "weather": it.get("weather"),
            "start_seconds": it.get("start_seconds"),
        })
    return {
        "id": data.get("id"),
        "title": meta.get("title") or "RSL Nachrichten",
        "created_at": parse_dt(data.get("created_at")),
        "intro_text": data.get("intro_text") or "",
        "outro_text": data.get("outro_text") or "",
        "stories": stories,
        "audio_url": data.get("audio_url") or "",
        "duration_display": _fmt_duration(data.get("audio_duration_seconds")),
        "embed_url": fix_embed(data.get("embed_url")),
    }


def get_schedule():
    items = []
    now = timezone.now()
    for x in _list("schedule"):
        prog = _normalize_program(x.get("programs")) or {}
        start, end = parse_dt(x.get("start_time")), parse_dt(x.get("end_time"))
        if not start:
            continue
        items.append({
            "id": x.get("id"),
            "title": x.get("display_title_override") or prog.get("title") or "Sendung",
            "short_title": x.get("display_title_override") or prog.get("short_title") or "Sendung",
            "series_title": prog.get("series_title", ""),
            "category": prog.get("category", ""),
            "thumbnail": prog.get("thumbnail", ""),
            "program_id": x.get("program_id"),
            "is_repeat": bool(x.get("is_repeat")),
            "start": start,
            "end": end,
            "is_now": bool(end and start <= now < end),
            "is_past": bool(end and end <= now),
        })
    items.sort(key=lambda i: i["start"])
    return items


def get_schedule_by_day():
    days = OrderedDict()
    for item in get_schedule():
        days.setdefault(item["start"].date(), []).append(item)
    return [{"date": d, "shows": shows} for d, shows in days.items()]


def get_now_and_next(count=5):
    sched = [s for s in get_schedule() if not s["is_past"]]
    current = next((s for s in sched if s["is_now"]), None)
    upcoming = [s for s in sched if not s["is_now"]][:count]
    return current, upcoming


def get_broadcast():
    data = _cached("rslapi:broadcast", CACHE_TTL["broadcast"], lambda: _fetch("broadcast", limit=1), [])
    return data[0] if data else {}


def get_studios():
    studios = []
    for s in _list("studios"):
        studios.append({
            "id": s.get("id"),
            "name": s.get("name") or "Studio",
            "description": s.get("description") or "",
            "is_active": bool(s.get("is_active")),
            "output_target": s.get("output_target") or "",
            "live_started_at": parse_dt(s.get("live_started_at")),
            "scheduled_start_at": parse_dt(s.get("scheduled_start_at")),
            "scheduled_title": s.get("scheduled_title") or "",
            "embed_url": fix_embed(s.get("embed_url")) or f"{PLAYER_URL}/studio-live/{s.get('id')}",
        })
    return studios


def get_studio(studio_id):
    return next((s for s in get_studios() if s["id"] == studio_id), None)


def get_branding():
    data = _cached("rslapi:branding", CACHE_TTL["branding"], lambda: _fetch("branding", limit=1), [])
    return data[0] if data else {}


# ─────────────────────────────────────────────────────────────────────────────
# Öffentlicher JSON-Endpunkt ( eigener Server )
# ─────────────────────────────────────────────────────────────────────────────

_PROXY_RESOURCES = {
    "broadcast", "studios", "studio", "schedule", "news",
    "library", "programs", "edition", "branding",
}


def broadcast_api_proxy(request):
    """Stellt die Broadcast-API unter der eigenen Domain bereit –
    identisches Antwortformat wie die Broadcast-API ({"data": ...}),
    alte lovable.app-Player-Links werden auf PLAYER_URL umgeschrieben.
    Beispiele:
      /api/broadcast-api/?resource=programs
      /api/broadcast-api/?resource=edition&id=<uuid>
    """
    params = {}
    for key in ("resource", "limit", "offset", "id"):
        value = request.GET.get(key)
        if value:
            params[key] = value

    resource = params.get("resource", "")
    if resource not in _PROXY_RESOURCES:
        return JsonResponse(
            {"error": "Unbekannte resource"}, status=400
        )

    raw = json.dumps(params, sort_keys=True)
    key = "rslapi:proxy:" + hashlib.sha256(raw.encode()).hexdigest()
    data = cache.get(key)
    if data is None:
        try:
            r = requests.get(API_URL, params=params, timeout=TIMEOUT)
            r.raise_for_status()
            data = _fix_embeds_deep(r.json())
        except (requests.RequestException, ValueError) as e:
            logger.warning("Broadcast-API-Proxy %s fehlgeschlagen: %s", resource, e)
            data = {"data": []}
        cache.set(key, data, 20)

    return JsonResponse(data, safe=False)


def search(query):
    q = (query or "").lower().strip()
    if not q:
        return [], []
    programs = [p for p in get_programs() if is_watchable(p) and (
        q in p["title"].lower() or q in p["description"].lower()
        or q in p["series_title"].lower() or q in p["category"].lower())]
    series = [s for s in get_api_series() if q in s["title"].lower()]
    return series, programs
