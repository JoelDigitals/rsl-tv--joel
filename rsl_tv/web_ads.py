"""
Werbespots für Player der Mediathek, die nicht über den Studio-Player laufen
(eigene Videos, Serienfolgen, YouTube-Ersatz für alte Archivsendungen).

Es gelten dieselben Regeln wie im Studio-Player (eligibleArchiveSpots): aktiver Werbespot ohne feste
Sendung, im Buchungszeitraum, Ausspielgrenze und Sperrzeit eingehalten. Regional gebuchte Spots bleiben
hier außen vor, weil die Website die Region des Zuschauers nicht kennt – sie laufen im Studio-Player.
"""
import logging
from datetime import timedelta

from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from . import advertiser_api, broadcast_api

logger = logging.getLogger(__name__)

CACHE_KEY = "studio:web_ads"
CACHE_SECONDS = 60
DEFAULT_SECONDS = 30
COLUMNS = ("id,title,video_url,duration_seconds,ai_generated,starts_at,expires_at,target_regions,"
           "max_plays,play_count,weight,last_played_at,cooldown_minutes")


def _load():
    rows = cache.get(CACHE_KEY)
    if rows is None:
        try:
            rows = advertiser_api._call("GET", "/rest/v1/ad_spots", timeout=5, params={
                "select": COLUMNS, "is_active": "eq.true", "spot_type": "eq.werbespot", "program_id": "is.null"}) or []
        except advertiser_api.AdvertiserError as e:
            logger.warning("Werbespots konnten nicht geladen werden: %s", e.message)
            rows = []
        cache.set(CACHE_KEY, rows, CACHE_SECONDS)
    return rows


def eligible(rows, now=None):
    now = now or timezone.now()
    out = []
    for s in rows:
        starts, expires = broadcast_api.parse_dt(s.get("starts_at")), broadcast_api.parse_dt(s.get("expires_at"))
        last = broadcast_api.parse_dt(s.get("last_played_at"))
        weight = float(s.get("weight") or 0)
        if not (s.get("video_url") or "").startswith("https://") or weight <= 0 or s.get("target_regions"):
            continue
        if (starts and starts > now) or (expires and expires <= now):
            continue
        if s.get("max_plays") is not None and (s.get("play_count") or 0) >= s["max_plays"]:
            continue
        if last and last + timedelta(minutes=s.get("cooldown_minutes") or 0) > now:
            continue
        if broadcast_api.youtube_id(s["video_url"]):
            continue  # nur Videodateien; YouTube-Spots spielt der Studio-Player
        out.append({"id": s["id"], "title": s.get("title") or "Werbung", "src": s["video_url"], "weight": weight,
                    "seconds": s.get("duration_seconds") or DEFAULT_SECONDS, "ai": bool(s.get("ai_generated"))})
    return out


@require_GET
def spots_view(request):
    response = JsonResponse({"spots": eligible(_load())})
    response["Cache-Control"] = "public, max-age=60"
    return response
