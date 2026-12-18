"""
Coming-soon-Seite für die neue Domain (rsl-tv.de) bis zum Start.

* Gilt nur für die Hosts in COMING_SOON_HOSTS; rsl-tv.onrender.com und alle anderen laufen normal.
* Ab COMING_SOON_UNTIL (Europe/Berlin) schaltet sich die Sperre von selbst ab – kein Deploy nötig.
* Steht vor dem Seiten-Cache, damit dort nie die Coming-soon-Seite für andere Hosts landet.
"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from django.shortcuts import render

BERLIN = ZoneInfo("Europe/Berlin")
HOSTS = {h.strip().lower() for h in os.environ.get("COMING_SOON_HOSTS", "rsl-tv.de,www.rsl-tv.de").split(",") if h.strip()}
LAUNCH = datetime.fromisoformat(os.environ.get("COMING_SOON_UNTIL", "2026-12-21T00:00:00")).replace(tzinfo=BERLIN)


def active(host, now=None):
    host = (host or "").split(":")[0].lower()
    return host in HOSTS and (now or datetime.now(BERLIN)) < LAUNCH


class ComingSoonMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if active(request.META.get("HTTP_HOST")) and not request.path.startswith(("/static/", "/robots.txt")):
            response = render(request, "coming_soon/index.html", {"launch": LAUNCH})
            response["Cache-Control"] = "no-store"
            return response
        return self.get_response(request)
