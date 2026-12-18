"""
SEO, GEO (KI-Suche) und AEO (direkte Antworten) an einer Stelle.

* Context-Processor context(): Canonical, Robots, Vorschaubild und Standardtexte für jede Seite.
* page(): Titel, Beschreibung, Brotkrumen und strukturierte Daten (schema.org) einer einzelnen Seite;
  das Ergebnis kommt in den Template-Kontext und überschreibt die Standardwerte.
* /robots.txt, /sitemap.xml und /llms.txt.

Alle Adressen zeigen auf CANONICAL_URL (https://rsl-tv.de), egal über welchen Host die Seite aufgerufen
wird. So gelten rsl-tv.onrender.com und rsl-tv.de für Suchmaschinen nicht als doppelte Inhalte.
"""
import json
from urllib.parse import urlencode
from xml.sax.saxutils import escape

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe

from . import broadcast_api as rsl_api

BASE = settings.CANONICAL_URL.rstrip("/")
ORG_ID, SITE_ID, CHANNEL_ID = BASE + "/#organisation", BASE + "/#website", BASE + "/#sender"
DEFAULT_TITLE = "RSL TV – kostenlos Live-TV, Mediathek und Nachrichten"
DEFAULT_DESCRIPTION = ("RSL TV ist der Fernsehsender von Joel Digitals: 24 Stunden Live-Programm, Mediathek und "
                       "Nachrichten – kostenlos und ohne Anmeldung im Browser.")

# Nur diese Parameter ergeben eine eigene Seite; alle anderen (tv, return, tag, utm_…) fallen im Canonical weg.
CANONICAL_PARAMS = ("seite", "reihe", "category")
NOINDEX_PREFIXES = (
    "/werbung/konto/", "/werbung/erfolg/", "/werbemanager/", "/login/", "/register/", "/logout/", "/upload/",
    "/tv-admin/", "/program/", "/regie/", "/replay/", "/rundown/", "/szenen/", "/live-studio/", "/weiterschauen/",
    "/mediathek-1/", "/mediathek/suche/", "/mediathek/admin/",
)
# Reine Technik- und Verwaltungsadressen. Öffentliche Seiten mit noindex stehen bewusst nicht hier,
# sonst könnten Suchmaschinen das noindex gar nicht lesen.
ROBOTS_DISALLOW = ("/admin/", "/api/", "/functions/", "/mediathek/api/", "/mediathek/admin/", "/werbemanager/",
                   "/tv-admin/", "/upload/", "/regie/", "/replay/", "/rundown/", "/szenen/", "/setup-ffmpeg/")

# Feste Seiten: Pfad → (Titel, Beschreibung)
PAGES = {
    "/": (DEFAULT_TITLE, DEFAULT_DESCRIPTION),
    "/programm/": ("TV-Programm heute und der nächsten Tage – RSL TV",
                   "Das RSL-Fernsehprogramm: Was läuft jetzt, was kommt heute Abend und in den nächsten Tagen? "
                   "Alle Sendungen mit Uhrzeit."),
    "/live/": ("RSL TV Live-Stream – kostenlos online sehen",
               "RSL TV im kostenlosen Live-Stream: 24 Stunden Programm direkt im Browser, ohne Abo und ohne Anmeldung."),
    "/serien/": ("Serien bei RSL TV", "Alle RSL-Serien mit Staffeln und Folgen – kostenlos online ansehen."),
    "/werbung/": ("TV-Werbung buchen bei RSL – Spots und L-Werbung",
                  "Werbespot oder L-Werbung bei RSL TV buchen: gemessene Reichweite, Zielregion frei wählbar, "
                  "Zahlung auf Rechnung. So funktioniert es."),
    "/ueber-uns/": ("Über RSL TV – der Sender von Joel Digitals",
                    "Was ist RSL TV, was kostet es und wo kann man es sehen? Antworten auf die wichtigsten Fragen zum Sender."),
    "/kontakt/": ("Kontakt – RSL TV",
                  "So erreichst du RSL TV: Fragen zum Programm, Werbeanfragen und Live-Kooperationen."),
    "/impressum/": ("Impressum – RSL TV", "Impressum und Anbieterkennzeichnung von RSL TV (Joel Digitals)."),
    "/datenschutz/": ("Datenschutz – RSL TV", "Datenschutzerklärung von RSL TV."),
    "/quellen/": ("Quellen – RSL TV",
                  "Quellenangaben von RSL: Nachrichten, Videos, Bilder, Musik und Daten aus Programm und Mediathek."),
}

# Sichtbar auf „Über uns“, als FAQPage ausgezeichnet und Teil von llms.txt.
FAQ_RSL = [
    ("Was ist RSL TV?",
     "RSL TV ist ein digitaler Fernsehsender von Joel Digitals. Er sendet rund um die Uhr über das Internet – mit Dokus, "
     "Filmen, Serien, Musik, Nachrichten und Live-Sendungen."),
    ("Was kostet RSL TV?",
     "Nichts. Live-Programm und Mediathek sind kostenlos, ohne Abo und ohne Anmeldung. "
     "Im Programm und in der Mediathek läuft Werbung."),
    ("Wo kann ich RSL TV sehen?",
     "Direkt im Browser auf rsl-tv.de – auf Handy, Tablet und Computer. Auf dem Smart-TV geht es auch per IPTV."),
    ("Wie kann ich eine verpasste Sendung nachholen?",
     "In der Mediathek unter „Sendung verpasst“. Dort stehen Sendungen, sobald sie im Programm gelaufen sind."),
    ("Wo finde ich die RSL Nachrichten?",
     "In der Mediathek unter „Nachrichten“. Jede Ausgabe bleibt nach der Ausstrahlung 14 Tage verfügbar – "
     "zum Ansehen und zum Nachlesen."),
    ("Wie kann ich bei RSL TV werben?",
     "Über das Werbekonto auf rsl-tv.de. Dort lassen sich Werbespots und L-Werbung buchen. Die voraussichtliche "
     "Reichweite und der Preis stehen vor der Buchung fest, bezahlt wird auf Rechnung."),
]
# Dieselben Fragen stehen sichtbar auf /werbung/ (tv/templates/tv/werbung.html).
FAQ_WERBUNG = [
    ("Kann ich auch ohne Konto buchen?",
     "Nein. Buchungen, Rechnungen und Ausstrahlungen verwalten Sie ausschließlich im Werbekonto – "
     "so haben Sie jederzeit den Überblick."),
    ("Wie bezahle ich?", "Auf Rechnung. Sie erhalten sie per E-Mail und finden sie jederzeit im Werbekonto."),
    ("Kann ich meine Werbung stoppen?", "Ja, im Werbekonto können Sie Buchungen pausieren oder zurückziehen."),
]


# ── Bausteine ────────────────────────────────────────────────────────────────

def absolute(url):
    if not url:
        return ""
    return url if url.startswith(("http://", "https://")) else BASE + url


def clip(text, length=158):
    """Beschreibung auf Suchergebnis-Länge kürzen, an einer Wortgrenze."""
    text = " ".join(strip_tags(text or "").split())
    if len(text) <= length:
        return text
    return text[:length - 1].rsplit(" ", 1)[0].rstrip(" ,;:–-") + "…"


def _clean(value):
    """Leere Angaben entfernen – strukturierte Daten sollen nichts behaupten, was fehlt."""
    if isinstance(value, dict):
        return {k: c for k, v in value.items() if (c := _clean(v)) not in (None, "", [], {})}
    if isinstance(value, (list, tuple)):
        return [c for v in value if (c := _clean(v)) not in (None, "", [], {})]
    return value


def to_json(data):
    """JSON für <script>: <, > und & maskiert, damit Titel aus der API nie aus dem Skript ausbrechen."""
    raw = json.dumps(_clean(data), ensure_ascii=False, default=str, separators=(",", ":"))
    return mark_safe(raw.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e"))


def _iso(dt):
    return dt.isoformat() if dt else None


def _minutes(value):
    return f"PT{int(value)}M" if value else None


def breadcrumbs(*crumbs):
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": name, "item": absolute(url)}
        for i, (name, url) in enumerate(crumbs, 1)]}


def page(title, description="", *, path=None, image="", ld=(), crumbs=(), type="website", noindex=False):
    """Meta-Daten einer Seite für den Template-Kontext."""
    ctx = {"seo_title": title, "seo_description": clip(description) or DEFAULT_DESCRIPTION, "seo_type": type}
    if path:
        ctx["seo_canonical"] = absolute(path)
    if image:
        ctx["seo_image"] = absolute(image)
    if noindex:
        ctx["seo_robots"] = "noindex, follow"
    blocks = [{"@context": "https://schema.org", **b} for b in ld if b]
    if crumbs:
        blocks.append(breadcrumbs(("Mediathek", reverse("mediathek:home")), *crumbs))
    ctx["seo_ld"] = [to_json(b) for b in blocks]
    return ctx


# ── Strukturierte Daten ──────────────────────────────────────────────────────

def _publisher():
    return {"@type": "Organization", "@id": ORG_ID, "name": "RSL TV",
            "logo": {"@type": "ImageObject", "url": absolute(static("tv/img/logo-nobg.png"))}}


def organization_ld():
    youtube = settings.RSL_CONFIG.get("YOUTUBE_CHANNEL") or ""
    return {"@graph": [
        {"@type": "Organization", "@id": ORG_ID, "name": "RSL TV", "alternateName": "RSL", "url": BASE + "/",
         "logo": absolute(static("tv/img/logo-nobg.png")), "description": DEFAULT_DESCRIPTION,
         "email": "rsl@joeldigitals.de", "parentOrganization": {"@type": "Organization", "name": "Joel Digitals"},
         "sameAs": [youtube] if youtube.startswith("https://") else []},
        {"@type": "WebSite", "@id": SITE_ID, "name": "RSL TV", "url": BASE + "/", "inLanguage": "de-DE",
         "publisher": {"@id": ORG_ID},
         "potentialAction": {"@type": "SearchAction", "query-input": "required name=search_term_string", "target": {
             "@type": "EntryPoint", "urlTemplate": BASE + reverse("mediathek:search") + "?q={search_term_string}"}}},
        {"@type": "BroadcastService", "@id": CHANNEL_ID, "name": "RSL TV", "broadcastDisplayName": "RSL TV",
         "url": BASE + "/", "inLanguage": "de-DE", "broadcaster": {"@id": ORG_ID}},
    ]}


def faq_ld(faq):
    return {"@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faq]}


def video_ld(name, description, thumbnail, url, *, uploaded=None, minutes=0, seconds=0, embed="", file=""):
    """VideoObject – nur mit Vorschaubild und Datum, beides verlangt Google."""
    if not thumbnail or not uploaded:
        return None
    return {"@type": "VideoObject", "name": name, "description": clip(description, 400) or name,
            "thumbnailUrl": [absolute(thumbnail)], "uploadDate": _iso(uploaded),
            "duration": f"PT{int(seconds)}S" if seconds else _minutes(minutes), "embedUrl": embed, "contentUrl": file,
            "url": absolute(url), "inLanguage": "de-DE", "isAccessibleForFree": True, "publisher": _publisher()}


def series_ld(title, description, image, url, *, episodes=0, seasons=0, year=None, items=()):
    """items: (Titel, Pfad, Folgennummer)"""
    return {"@type": "TVSeries", "name": title, "description": clip(description, 400), "image": absolute(image),
            "url": absolute(url), "numberOfEpisodes": episodes or None, "numberOfSeasons": seasons or None,
            "startDate": str(year) if year else None,
            "episode": [{"@type": "TVEpisode", "name": name, "url": absolute(path), "episodeNumber": number}
                        for name, path, number in list(items)[:100]]}


def episode_ld(name, description, image, url, *, number=None, season=None, series="", series_url="", minutes=0):
    return {"@type": "TVEpisode", "name": name, "description": clip(description, 400), "image": absolute(image),
            "url": absolute(url), "episodeNumber": number, "duration": _minutes(minutes),
            "partOfSeason": {"@type": "TVSeason", "seasonNumber": season} if season else None,
            "partOfSeries": {"@type": "TVSeries", "name": series, "url": absolute(series_url)} if series else None}


def list_ld(name, items):
    """items: (Titel, Pfad)"""
    return {"@type": "ItemList", "name": name, "itemListElement": [
        {"@type": "ListItem", "position": i, "name": title, "url": absolute(path)}
        for i, (title, path) in enumerate(list(items)[:50], 1)]}


def schedule_ld(day):
    """Ein Programmtag als Liste von Ausstrahlungen."""
    if not day:
        return None
    channel = {"@type": "BroadcastService", "@id": CHANNEL_ID, "name": "RSL TV"}
    return {"@type": "ItemList", "name": f"RSL TV Programm am {day['date']:%d.%m.%Y}", "itemListElement": [
        {"@type": "ListItem", "position": i, "item": {
            "@type": "BroadcastEvent", "name": s["title"], "startDate": _iso(s["start"]), "endDate": _iso(s["end"]),
            "image": s["thumbnail"], "publishedOn": channel}}
        for i, s in enumerate(day["shows"][:60], 1)]}


# ── Detailseiten der Mediathek ───────────────────────────────────────────────

def edition_page(edition):
    """Nachrichten-Ausgabe."""
    url = reverse("mediathek:edition_detail", args=[edition["id"]])
    heads = [s["headline"] for s in edition["stories"] if s["headline"]]
    when = edition["created_at"]
    label = f"{edition['title']} vom {when:%d.%m.%Y, %H:%M} Uhr" if when else edition["title"]
    description = "Themen dieser Ausgabe: " + "; ".join(heads) if heads else edition["intro_text"]
    image = next((s["image_url"] for s in edition["stories"] if s["image_url"]), "")
    article = {"@type": "NewsArticle", "headline": clip(label, 110), "description": clip(description, 400),
               "datePublished": _iso(when), "image": [absolute(image)], "inLanguage": "de-DE",
               "mainEntityOfPage": absolute(url), "isAccessibleForFree": True, "keywords": heads,
               "author": {"@type": "Organization", "name": "RSL TV", "url": BASE + "/"}, "publisher": _publisher(),
               "citation": [s["source_url"] for s in edition["stories"]]}
    return page(f"{label} – RSL TV", description, path=url, image=image, type="article", ld=[article],
                crumbs=[("Nachrichten", reverse("mediathek:news_list")), (label, url)])


def program_page(program, series=None, uploaded=None):
    """Sendung oder Serienfolge aus dem Bestand. uploaded = erste bekannte Ausstrahlung."""
    url = reverse("mediathek:program_player", args=[program["id"]])
    length = f" ({program['duration_display']})" if program["duration_display"] else ""
    description = program["description"] or (
        f"{program['title']}{length} kostenlos und ohne Anmeldung in der RSL Mediathek ansehen.")
    crumbs, episode = [], None
    if series:
        series_url = reverse("mediathek:api_series_detail", args=[series["slug"]])
        crumbs = [("Serien", reverse("mediathek:series_list")), (series["title"], series_url)]
        episode = episode_ld(program["short_title"], program["description"], program["thumbnail"], url,
                             number=program["episode_number"], season=program["season_number"],
                             series=series["title"], series_url=series_url, minutes=program["duration_minutes"])
    video = video_ld(program["title"], description, program["thumbnail"], url, uploaded=uploaded,
                     minutes=program["duration_minutes"], embed=program["player_url"])
    return page(f"{program['title']} – RSL Mediathek", description, path=url, image=program["thumbnail"],
                type="video.other", ld=[episode, video], crumbs=[*crumbs, (program["short_title"], url)])


def library_canonical(item):
    """Gibt es die Sendung auch dauerhaft im Bestand, ist deren Seite die maßgebliche (Wiederholungen!)."""
    program = rsl_api.get_program((item["program"] or {}).get("id"))
    if rsl_api.is_watchable(program) and program["player_url"]:
        return reverse("mediathek:program_player", args=[program["id"]])
    return reverse("mediathek:library_player", args=[item["id"]])


def library_page(item):
    """Einzelne Ausstrahlung („Sendung verpasst“)."""
    program, path = item["program"] or {}, library_canonical(item)
    description = program.get("description") or (
        f"{item['title']} – gelaufen bei RSL TV, jetzt kostenlos in der Mediathek.")
    video = video_ld(item["title"], description, item["thumbnail"], path, uploaded=item["aired_at"],
                     minutes=program.get("duration_minutes"), embed=item["embed_url"])
    return page(f"{item['title']} – RSL Mediathek", description, path=path, image=item["thumbnail"],
                type="video.other", ld=[video],
                crumbs=[("Sendung verpasst", reverse("mediathek:library_list")), (item["title"], path)])


# ── Standardwerte für jede Seite (Context-Processor) ─────────────────────────

def context(request):
    path = request.path
    title, description = PAGES.get(path, ("", DEFAULT_DESCRIPTION))
    params = {k: request.GET[k] for k in CANONICAL_PARAMS if request.GET.get(k)}
    if params.get("seite") == "1":
        del params["seite"]
    ld = []
    if path in ("/", "/ueber-uns/"):
        ld.append(organization_ld())
    if path == "/ueber-uns/":
        ld.append(faq_ld(FAQ_RSL))
    elif path == "/werbung/":
        ld.append(faq_ld(FAQ_WERBUNG))
    return {
        "seo_title": title,
        "seo_description": description,
        "seo_canonical": BASE + path + (f"?{urlencode(params)}" if params else ""),
        "seo_robots": ("noindex, follow" if path.startswith(NOINDEX_PREFIXES)
                       else "index, follow, max-image-preview:large, max-snippet:-1, max-video-preview:-1"),
        "seo_type": "website",
        "seo_image": absolute(static("tv/img/og-rsl-tv.png")),
        "seo_ld": [to_json({"@context": "https://schema.org", **b}) for b in ld],
    }


# ── robots.txt, sitemap.xml, llms.txt ────────────────────────────────────────

def robots_txt(request):
    lines = ["# RSL TV – Suchmaschinen und KI-Assistenten sind willkommen.",
             f"# Überblick für KI-Systeme: {BASE}/llms.txt", "", "User-agent: *",
             *(f"Disallow: {p}" for p in ROBOTS_DISALLOW), "Allow: /", "", f"Sitemap: {BASE}/sitemap.xml", ""]
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


def _sitemap_entries():
    """(Pfad, letzte Änderung) aller indexierbaren Seiten; leere Übersichten bleiben draußen."""
    from mediathek import archive
    from mediathek.models import Category, Episode, Playlist, Season, Series, Video
    from tv.models import Episode as TvEpisode, Season as TvSeason, Series as TvSeries

    tv_series = list(TvSeries.objects.filter(is_active=True))
    for path in PAGES:
        if path != "/serien/" or tv_series:
            yield path, None
    for name in ("home", "series_list", "library_list", "live_overview"):
        yield reverse(f"mediathek:{name}"), None

    # Inhalte aus der Broadcast-API
    news = rsl_api.get_news()
    if news:
        yield reverse("mediathek:news_list"), news[0]["created_at"]
    for n in news:
        yield reverse("mediathek:edition_detail", args=[n["id"]]), n["created_at"]
    for s in rsl_api.get_api_series():
        yield reverse("mediathek:api_series_detail", args=[s["slug"]]), None
    for c in rsl_api.get_categories():
        yield reverse("mediathek:api_category", args=[c["slug"]]), None
    for p in rsl_api.get_programs():
        if rsl_api.is_watchable(p) and p["player_url"]:
            yield reverse("mediathek:program_player", args=[p["id"]]), None
    if archive.available():
        watchable = {p["id"] for p in rsl_api.get_programs() if rsl_api.is_watchable(p) and p["player_url"]}
        for item in archive.as_items(archive.sendungen()[:3000]):
            if item["embed_url"] and (item["program"] or {}).get("id") not in watchable:
                yield reverse("mediathek:library_player", args=[item["id"]]), item["aired_at"]

    # Eigene Videos, Serien und Playlists der Mediathek
    videos = list(Video.objects.filter(is_active=True).order_by("-published_at")[:5000])
    if videos:
        yield reverse("mediathek:video_list"), videos[0].published_at
    for v in videos:
        yield reverse("mediathek:video_player", args=[v.slug]), v.published_at
    for c in Category.objects.filter(is_active=True, video__is_active=True).distinct():
        yield reverse("mediathek:category_detail", args=[c.slug]), None
    for s in Series.objects.filter(is_active=True):
        yield reverse("mediathek:series_detail", args=[s.slug]), None
    for s in Season.objects.filter(is_active=True, series__is_active=True).select_related("series"):
        yield reverse("mediathek:season_detail", args=[s.series.slug, s.season_number]), None
    for e in Episode.objects.filter(is_active=True, season__is_active=True, season__series__is_active=True).exclude(
            source_url="").select_related("season__series"):
        yield reverse("mediathek:episode_player",
                      args=[e.season.series.slug, e.season.season_number, e.episode_number]), None
    playlists = list(Playlist.objects.filter(is_active=True, items__video__is_active=True).distinct())
    if playlists:
        yield reverse("mediathek:playlist_list"), None
    for p in playlists:
        yield reverse("mediathek:playlist_detail", args=[p.slug]), None

    # Serien-System des Senders (/serien/)
    for s in tv_series:
        yield reverse("series_detail", args=[s.slug]), s.updated_at
    for s in TvSeason.objects.filter(is_active=True, series__is_active=True).select_related("series"):
        yield reverse("season_detail", args=[s.series.slug, s.season_number]), None
    for e in TvEpisode.objects.filter(is_active=True, season__is_active=True,
                                      season__series__is_active=True).select_related("season__series"):
        yield reverse("episode_player", args=[e.season.series.slug, e.season.season_number, e.episode_number]), None


def sitemap_xml(request):
    body = cache.get("seo:sitemap")
    if body is None:
        rows = []
        for path, changed in _sitemap_entries():
            lastmod = f"<lastmod>{changed.isoformat(timespec='seconds')}</lastmod>" if changed else ""
            rows.append(f"<url><loc>{escape(BASE + path)}</loc>{lastmod}</url>")
        body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + "\n".join(rows) + "\n</urlset>\n")
        cache.set("seo:sitemap", body, 900)
    return HttpResponse(body, content_type="application/xml; charset=utf-8")


def _md(text):
    """Text aus der API als reine Zeile – ohne Zeilenumbrüche und Markdown-Klammern."""
    return " ".join((text or "").split()).replace("[", "(").replace("]", ")")


def _md_link(title, path, note=""):
    return f"- [{_md(title)}]({BASE}{path})" + (f": {_md(note)}" if note else "")


def llms_txt(request):
    """Kurzer, maschinenlesbarer Überblick für KI-Assistenten (llmstxt.org)."""
    current, upcoming = rsl_api.get_now_and_next(8)
    lines = ["# RSL TV", "", f"> {DEFAULT_DESCRIPTION}", "",
             "Sprache: Deutsch. Alle Uhrzeiten in deutscher Zeit (Europe/Berlin).", "", "## Wichtige Seiten", "",
             _md_link("Live-TV", "/", "Live-Stream und was gerade läuft"),
             _md_link("Programm", "/programm/", "alle Sendungen der nächsten Tage mit Uhrzeit"),
             _md_link("Mediathek", reverse("mediathek:home"), "Serien, Sendungen und Nachrichten auf Abruf"),
             _md_link("Sendung verpasst", reverse("mediathek:library_list"), "bereits gelaufene Sendungen"),
             _md_link("Nachrichten", reverse("mediathek:news_list"), "Ausgaben der letzten 14 Tage zum Ansehen und Nachlesen"),
             _md_link("Werbung buchen", "/werbung/", "Werbeformen, Preise und Ablauf"),
             _md_link("Über RSL TV", "/ueber-uns/"), _md_link("Kontakt", "/kontakt/"), _md_link("Quellen", "/quellen/"),
             "", "## Häufige Fragen", ""]
    for question, answer in FAQ_RSL:
        lines += [f"### {question}", "", answer, ""]
    if current or upcoming:
        lines += [f"## Programm (Stand {timezone.localtime():%d.%m.%Y, %H:%M} Uhr)", ""]
        if current:
            until = f" (bis {current['end']:%H:%M} Uhr)" if current["end"] else ""
            lines.append(f"- Jetzt: {_md(current['title'])}{until}")
        lines += [f"- {s['start']:%d.%m., %H:%M} Uhr: {_md(s['title'])}" for s in upcoming] + [""]
    news = [n for n in rsl_api.get_news() if n["created_at"]][:10]
    if news:
        lines += ["## Neueste Nachrichten-Ausgaben", ""]
        lines += [_md_link(f"{n['title']}, {n['created_at']:%d.%m.%Y %H:%M} Uhr",
                           reverse("mediathek:edition_detail", args=[n["id"]])) for n in news] + [""]
    series = rsl_api.get_api_series()
    if series:
        lines += ["## Serien in der Mediathek", ""]
        lines += [_md_link(s["title"], reverse("mediathek:api_series_detail", args=[s["slug"]]),
                           f"{s['count']} Folge{'' if s['count'] == 1 else 'n'}") for s in series] + [""]
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")
