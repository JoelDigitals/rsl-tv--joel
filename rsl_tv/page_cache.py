"""
Fertiges HTML für die öffentlichen Seiten – damit Startseite, Programm und Mediathek sofort laden.

* Die Hintergrund-Aktualisierung (broadcast_api.ensure_refresher) baut die wichtigsten Seiten jede
  Minute neu (PREBUILD) und legt sie als fertiges HTML in den Cache.
* Alle anderen öffentlichen Seiten werden beim ersten Aufruf gebaut und 60 Sekunden aus dem Cache geliefert.
* Nur für Besucher ohne Sitzung (nicht angemeldet, keine Meldungen) und nur, wenn die Seite kein
  CSRF-Formular enthält und keine Cookies setzt – persönliche Inhalte landen so nie im Cache.
"""
import logging
import secrets
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse

logger = logging.getLogger(__name__)

PAGE_TTL = 60           # bei Bedarf gebaute Seiten
PREBUILT_TTL = 150      # vorgebaute Seiten (werden alle 60 s erneuert, Puffer für langsame Durchläufe)
PREBUILD = [
    "/", "/programm/",
    "/mediathek/", "/mediathek/programm/", "/mediathek/nachrichten/", "/mediathek/sendungen/",
    "/mediathek/serien/", "/mediathek/live/", "/mediathek/videos/",
    "/mediathek/?tv=1", "/mediathek/programm/?tv=1", "/mediathek/nachrichten/?tv=1",
]
CACHEABLE_EXACT = {"/", "/programm/"}
CACHEABLE_PREFIXES = ("/mediathek/", "/serien/")
EXCLUDED_PREFIXES = ("/mediathek/api/", "/mediathek/admin/")
_SKIP_HEADERS = {"set-cookie", "content-length"}
# Nur die eigene Vorab-Erzeugung darf den Cache überschreiben (Kennung je Prozess, nie nach außen).
_BUILD_TOKEN = secrets.token_hex(16)


def _key(path):
    return "page:" + path


def _cacheable_request(request):
    if request.method != "GET":
        return False
    path = request.path
    if path not in CACHEABLE_EXACT and not path.startswith(CACHEABLE_PREFIXES):
        return False
    if path.startswith(EXCLUDED_PREFIXES):
        return False
    cookies = request.COOKIES
    return not (cookies.get(settings.SESSION_COOKIE_NAME) or cookies.get("messages"))


def _cacheable_response(response):
    if response.status_code != 200 or response.streaming or response.cookies:
        return False
    if "text/html" not in response.get("Content-Type", ""):
        return False
    return b"csrfmiddlewaretoken" not in response.content


class PageCacheMiddleware:
    """Liefert fertiges HTML aus dem Cache und startet die minütliche Aktualisierung."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from rsl_tv import broadcast_api
        broadcast_api.ensure_refresher()

        building = request.META.get("HTTP_X_RSL_PREBUILD") == _BUILD_TOKEN
        cacheable = _cacheable_request(request)
        key = _key(request.get_full_path())
        if cacheable and not building:
            hit = cache.get(key)
            if hit:
                response = HttpResponse(hit["body"], status=200)
                for name, value in hit["headers"]:
                    response[name] = value
                response["X-RSL-Cache"] = "HIT"
                return response

        response = self.get_response(request)
        if cacheable and _cacheable_response(response):
            headers = [(k, v) for k, v in response.items() if k.lower() not in _SKIP_HEADERS]
            cache.set(key, {"body": response.content, "headers": headers}, PREBUILT_TTL if building else PAGE_TTL)
            response["X-RSL-Cache"] = "MISS"
        return response


def _host():
    host = urlparse(getattr(settings, "SITE_URL", "") or "").hostname
    allowed = [h for h in settings.ALLOWED_HOSTS if h and not h.startswith(".") and h != "*"]
    return host if host and (host in allowed or "*" in settings.ALLOWED_HOSTS) else (allowed[0] if allowed else "localhost")


def prebuild(paths=None):
    """Baut die wichtigsten Seiten neu (läuft im Hintergrund-Thread, jede Minute)."""
    from django.test import Client
    client = Client(HTTP_HOST=_host(), raise_request_exception=False)
    built = 0
    for path in paths or PREBUILD:
        try:
            r = client.get(path, secure=True, HTTP_X_RSL_PREBUILD=_BUILD_TOKEN)
            built += r.status_code == 200
        except Exception:
            logger.exception("Seite %s konnte nicht vorgebaut werden", path)
    return built
