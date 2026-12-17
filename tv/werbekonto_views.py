"""
Werbekonto für Kunden auf der RSL-TV-Website (/werbung/konto/).

Gleiches Konto wie im Studio-AD-Manager: registrieren, anmelden, eigenen Spot hochladen,
Buchungen anlegen und nur die eigenen Buchungen sehen, pausieren, zurückziehen und auswerten.
Alle Spot-Daten kommen mit dem Token des Kunden aus dem Studio (Zugriffsregeln dort per RLS).

Neu auf der Website selbst (eigene Tabellen, siehe tv/models_werbung.py):
* L-Werbung buchen – das Studio legt sie erst an, wenn der Werbemanager die Buchung freigibt.
* Zahlung auf Rechnung – jede Buchung bekommt eine Rechnung aus dem eigenen Nummernkreis.
* Reichweite – gemessene Tageszuschauer im Zielgebiet (Studio) × Einblendungen = Werbekontakte.
"""
import logging
from datetime import date, timedelta
from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from rsl_tv import ad_manager_api as ads
from rsl_tv import advertiser_api as acct

from .models_werbung import LWerbungBuchung, Rechnung, WerbeEinstellungen, Werbekunde

log = logging.getLogger('RSL.werbekonto')

PAGE = 'werbung'
STATUS = {
    'pending': ('Wird geprüft', 'warning'),
    'approved': ('Freigegeben', 'success'),
    'rejected': ('Abgelehnt', 'danger'),
    'aired': ('Gesendet', 'secondary'),
    'withdrawn': ('Zurückgezogen', 'secondary'),
}
BILLING_FIELDS = ('firma', 'ansprechpartner', 'strasse', 'plz', 'ort', 'land', 'ust_id')
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_TYPES = ('image/png', 'image/jpeg', 'image/webp', 'image/gif')


def _render(request, template, **ctx):
    ctx.setdefault('page', PAGE)
    ctx.setdefault('konto', acct.current(request.session))
    return render(request, f'tv/werbekonto/{template}', ctx)


def advertiser_required(view):
    """Angemeldet + Werbekunden-Rolle; sonst Login bzw. Konto aktivieren."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        konto = acct.current(request.session)
        if not konto:
            return redirect(f"/werbung/konto/login/?next={request.path}")
        try:
            if not acct.is_advertiser(konto):
                return redirect('werbekonto_aktivieren')
        except acct.AdvertiserError as e:
            messages.error(request, e.message)
            return redirect('werbung')
        request.werbekonto = konto
        return view(request, *args, **kwargs)
    return wrapper


def _safe_next(value):
    return value if value and value.startswith('/') and not value.startswith('//') else '/werbung/konto/'


def login_view(request):
    if acct.current(request.session):
        return redirect(_safe_next(request.GET.get('next')))
    if request.method == 'POST':
        try:
            acct.login(request.session, request.POST.get('email', '').strip(), request.POST.get('password', ''))
            messages.success(request, 'Willkommen zurück!')
            return redirect(_safe_next(request.POST.get('next')))
        except acct.AdvertiserError as e:
            messages.error(request, e.message)
    return _render(request, 'login.html', next=request.GET.get('next', ''), email=request.POST.get('email', ''))


def register_view(request):
    if acct.current(request.session):
        return redirect('werbekonto')
    form = {k: request.POST.get(k, '').strip() for k in ('company_name', 'contact_name', 'phone', 'email')}
    if request.method == 'POST':
        password = request.POST.get('password', '')
        errors = []
        if len(form['company_name']) < 2:
            errors.append('Bitte die Firma angeben.')
        if len(password) < 8:
            errors.append('Das Passwort muss mindestens 8 Zeichen haben.')
        if password != request.POST.get('password2', ''):
            errors.append('Die Passwörter stimmen nicht überein.')
        if not request.POST.get('terms'):
            errors.append('Bitte die Hinweise zur Prüfung und zu den Rechten bestätigen.')
        if not errors:
            try:
                logged_in = acct.signup(request.session, form['email'], password, form['company_name'], form['contact_name'],
                                        form['phone'], redirect_to=request.build_absolute_uri('/werbung/konto/login/'))
                if logged_in:
                    messages.success(request, 'Werbekonto angelegt – willkommen!')
                    return redirect('werbekonto')
                return _render(request, 'confirm.html', email=form['email'])
            except acct.AdvertiserError as e:
                errors.append(e.message)
        for err in errors:
            messages.error(request, err)
    return _render(request, 'register.html', form=form)


def logout_view(request):
    acct.logout(request.session)
    messages.info(request, 'Abgemeldet.')
    return redirect('werbung')


def activate_view(request):
    konto = acct.current(request.session)
    if not konto:
        return redirect('werbekonto_login')
    if request.method == 'POST':
        company = request.POST.get('company_name', '').strip()
        if len(company) < 2:
            messages.error(request, 'Bitte die Firma angeben.')
        else:
            try:
                acct.claim_account(konto, company)
                messages.success(request, 'Werbekonto aktiviert.')
                return redirect('werbekonto')
            except acct.AdvertiserError as e:
                messages.error(request, e.message)
    return _render(request, 'activate.html')


# ─────────────────────────────────────────────────────────────────────────────
# Hilfsfunktionen: Rechnungsadresse, Reichweite, Preis
# ─────────────────────────────────────────────────────────────────────────────

def _parse_date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _days(start, end):
    s, e = _parse_date(start), _parse_date(end)
    return (e - s).days + 1 if s and e and e >= s else 0


def _billing_defaults(konto, profile):
    kunde = Werbekunde.objects.filter(user_id=konto['user_id']).first()
    if kunde:
        return {k: getattr(kunde, k) for k in BILLING_FIELDS}
    return {'firma': profile.get('company_name', ''), 'ansprechpartner': profile.get('contact_name') or '',
            'strasse': '', 'plz': '', 'ort': '', 'land': 'Deutschland', 'ust_id': ''}


def _billing_from_post(request):
    data = {k: request.POST.get(f'billing_{k}', '').strip() for k in BILLING_FIELDS}
    data['land'] = data['land'] or 'Deutschland'
    errors = []
    if len(data['firma']) < 2:
        errors.append('Bitte die Firma für die Rechnung angeben.')
    if len(data['strasse']) < 3:
        errors.append('Bitte Straße und Hausnummer für die Rechnung angeben.')
    if len(data['plz']) < 4:
        errors.append('Bitte die Postleitzahl für die Rechnung angeben.')
    if len(data['ort']) < 2:
        errors.append('Bitte den Ort für die Rechnung angeben.')
    return data, errors


def _save_kunde(konto, billing):
    kunde, _ = Werbekunde.objects.update_or_create(
        user_id=konto['user_id'], defaults={**billing, 'email': konto.get('email') or ''})
    return kunde


def _brutto(netto):
    cfg = WerbeEinstellungen.get()
    netto = Decimal(str(netto or 0))
    if cfg.kleinunternehmer:
        return netto
    return (netto * (1 + Decimal(cfg.ust_satz) / 100)).quantize(Decimal('0.01'))


def _offer(kind, *, targets, start, end, plays_per_day, seconds, slot='', premium=False):
    """Reichweite und Preis wie im Studio. Für L-Werbung zusätzlich der Preisfaktor aus den Einstellungen."""
    cfg = WerbeEinstellungen.get()
    targets = [t for t in targets if t in dict(acct.REGION_CHOICES)]
    premium = bool(premium) and not targets
    reach = acct.daily_viewers(targets)
    viewers = int(reach.get('daily_viewers') or 0)
    q = acct.quote(daily_viewers=viewers, plays_per_day=plays_per_day, days=_days(start, end),
                   spot_seconds=seconds, primetime=(slot == 'Primetime 20:15'), premium=premium)
    netto = Decimal(str(q['price_eur']))
    if kind == 'l_werbung':
        netto = (netto * cfg.l_preisfaktor / 100).quantize(Decimal('0.01'))
    return {
        'days': _days(start, end), 'plays': q['plays'], 'contacts': q['contacts'], 'daily_viewers': viewers,
        'days_measured': reach.get('days_measured'), 'premium': premium,
        'netto': netto, 'brutto': _brutto(netto), 'kleinunternehmer': cfg.kleinunternehmer,
        'minimum_applied': q['minimum_applied'],
    }


def _send_invoice_mail(rechnung):
    from .mail import send_rechnung
    try:
        if send_rechnung(rechnung):
            rechnung.mail_gesendet = True
            rechnung.save(update_fields=['mail_gesendet'])
    except Exception:  # Die Buchung ist trotzdem gültig – Mail notfalls später aus dem Werbemanager.
        log.exception("Rechnung %s konnte nicht verschickt werden", rechnung.nummer)


def _cancel_invoices(ref, owner_id):
    Rechnung.objects.filter(buchung_ref=ref, owner_id=owner_id, status='offen').update(status='storniert')


# ─────────────────────────────────────────────────────────────────────────────
# Übersicht
# ─────────────────────────────────────────────────────────────────────────────

@advertiser_required
def dashboard(request):
    konto = request.werbekonto
    bookings, profile, error = [], {}, None
    try:
        profile = acct.profile(konto)
        bookings = acct.my_bookings(konto)
    except acct.AdvertiserError as e:
        error = e.message
    share = acct.pricing()['view_share']
    for b in bookings:
        b['status_label'], b['status_color'] = STATUS.get(b.get('status'), (b.get('status'), 'secondary'))
        if b.get('status') == 'approved' and b.get('spot_active') is False:
            b['status_label'], b['status_color'] = 'Pausiert', 'secondary'
        b['price_eur'] = b['price_cents'] / 100 if b.get('price_cents') is not None else None
        b['start'] = _parse_date(b.get('start_date'))
        b['end'] = _parse_date(b.get('end_date'))
        plays = (b.get('plays_per_day') or 0) * _days(b.get('start_date'), b.get('end_date'))
        b['planned_plays'] = plays
        b['planned_contacts'] = round((b.get('estimated_daily_reach') or 0) * share * plays) if b.get('estimated_daily_reach') is not None else None
        if b.get('status') == 'rejected':
            _cancel_invoices(b['id'], konto['user_id'])

    show = request.GET.get('statistik')
    stats = None
    if show and any(b['id'] == show and b.get('spot_id') for b in bookings):
        try:
            stats = acct.booking_stats(konto, show)
            peak = max([d['plays'] for d in stats.get('by_day', [])] or [1])
            for d in stats.get('by_day', []):
                d['pct'] = round(d['plays'] / peak * 100)
                d['date'] = _parse_date(d['day'])
            # Gemessene Werbekontakte, falls das Studio sie mitliefert – sonst aus Ausstrahlungen geschätzt.
            measured = next((stats.get(k) for k in ('views', 'contacts', 'viewers', 'reach') if stats.get(k) is not None), None)
            booking = next(b for b in bookings if b['id'] == show)
            stats['contacts'] = measured
            stats['contacts_estimated'] = None if measured is not None else round(
                (booking.get('estimated_daily_reach') or 0) * share * (stats.get('total') or 0))
        except acct.AdvertiserError as e:
            messages.error(request, e.message)

    l_bookings = list(LWerbungBuchung.objects.filter(owner_id=konto['user_id']))
    for b in l_bookings:
        b.status_label, b.status_color = STATUS.get(b.status, (b.status, 'secondary'))
    invoices = list(Rechnung.objects.filter(owner_id=konto['user_id']))
    invoice_by_ref = {r.buchung_ref: r for r in invoices if r.status != 'storniert'}
    for b in bookings:
        b['rechnung'] = invoice_by_ref.get(b['id'])
    for b in l_bookings:
        b.rechnung = invoice_by_ref.get(str(b.pk))

    counts = {
        'total': len(bookings) + len(l_bookings),
        'pending': sum(1 for b in bookings if b.get('status') == 'pending') + sum(1 for b in l_bookings if b.status == 'pending'),
        'approved': sum(1 for b in bookings if b.get('status') == 'approved') + sum(1 for b in l_bookings if b.status == 'approved'),
        'open_invoices': sum(1 for r in invoices if r.status == 'offen'),
        'contacts': sum(b['planned_contacts'] or 0 for b in bookings if b.get('status') in ('pending', 'approved', 'aired'))
                    + sum(b.kontakte for b in l_bookings if b.status in ('pending', 'approved')),
    }
    return _render(request, 'dashboard.html', bookings=bookings, l_bookings=l_bookings, invoices=invoices,
                   profile=profile, error=error, counts=counts, stats=stats, stats_for=show)


@advertiser_required
def angebot(request):
    """JSON für die Live-Vorschau im Buchungsformular: Ausstrahlungen, Reichweite, Preis."""
    kind = 'l_werbung' if request.GET.get('typ') == 'l' else 'spot'
    cfg = WerbeEinstellungen.get()
    o = _offer(kind, targets=request.GET.getlist('target_regions'), start=request.GET.get('start_date'),
               end=request.GET.get('end_date'), plays_per_day=_int(request.GET.get('plays_per_day'), 0),
               seconds=cfg.l_dauer_sekunden if kind == 'l_werbung' else _int(request.GET.get('spot_duration_seconds'), 30),
               slot=request.GET.get('desired_slot', ''), premium=request.GET.get('is_premium') == '1')
    return JsonResponse({**o, 'netto': float(o['netto']), 'brutto': float(o['brutto'])})


# ─────────────────────────────────────────────────────────────────────────────
# Werbespot buchen (Studio) + Rechnung
# ─────────────────────────────────────────────────────────────────────────────

def _find_new_booking_id(konto, title):
    """Die Studio-Function gibt keine ID zurück – die neueste eigene Buchung mit diesem Titel ist sie."""
    try:
        for b in acct.my_bookings(konto):
            if b.get('ad_title') == title:
                return b.get('id')
    except acct.AdvertiserError:
        pass
    return None


@advertiser_required
def new_booking(request):
    konto = request.werbekonto
    try:
        profile = acct.profile(konto)
    except acct.AdvertiserError:
        profile = {}
    today = date.today()
    defaults = {
        'company_name': profile.get('company_name', ''), 'contact_name': profile.get('contact_name') or '',
        'contact_email': konto.get('email') or '', 'contact_phone': profile.get('phone') or '',
        'ad_title': '', 'ad_description': '', 'spot_video_url': '', 'spot_duration_seconds': '20',
        'start_date': (today + timedelta(days=3)).isoformat(), 'end_date': (today + timedelta(days=30)).isoformat(),
        'desired_slot': 'Ganztägig', 'plays_per_day': '4', 'budget_eur': '',
    }
    form = {k: request.POST.get(k, v) for k, v in defaults.items()} if request.method == 'POST' else defaults
    targets = request.POST.getlist('target_regions') if request.method == 'POST' else []
    billing = _billing_defaults(konto, profile)

    if request.method == 'POST':
        billing, errors = _billing_from_post(request)
        video = request.FILES.get('spot_file')
        if video and not errors:
            info = acct.inspect_mp4(video)
            errors += acct.creative_errors(info, video.size)
            if not errors:
                try:
                    form['spot_video_url'] = acct.upload_spot(konto, video)
                    if info['duration']:
                        form['spot_duration_seconds'] = str(round(info['duration']))
                except acct.AdvertiserError as e:
                    errors.append(f"Upload fehlgeschlagen: {e.message}")
        if not form['spot_video_url'].startswith('https://'):
            errors.append('Bitte eine Spot-Datei hochladen oder einen Link (https://…) angeben.')
        if _days(form['start_date'], form['end_date']) < 1:
            errors.append('Das Ende muss am oder nach dem Start liegen.')
        if not request.POST.get('consent'):
            errors.append('Bitte der Datenverarbeitung zustimmen.')
        if not request.POST.get('invoice_ok'):
            errors.append('Bitte die Zahlung auf Rechnung bestätigen.')
        if not errors:
            labels = dict(acct.REGION_CHOICES)
            valid_targets = [t for t in targets if t in labels]
            payload = {
                'company_name': form['company_name'], 'contact_name': form['contact_name'],
                'contact_email': form['contact_email'], 'contact_phone': form['contact_phone'],
                'ad_title': form['ad_title'], 'ad_description': form['ad_description'],
                'spot_video_url': form['spot_video_url'], 'spot_duration_seconds': _int(form['spot_duration_seconds'], 30),
                'start_date': form['start_date'], 'end_date': form['end_date'],
                'desired_slot': form['desired_slot'] if form['desired_slot'] in acct.SLOTS else 'Ganztägig',
                'plays_per_day': _int(form['plays_per_day'], 4), 'consent': True,
                'budget_eur': float(form['budget_eur'].replace(',', '.')) if form['budget_eur'].strip() else None,
                'target_regions': valid_targets, 'target_labels': [labels[t] for t in valid_targets],
                'is_premium': bool(request.POST.get('is_premium')) and not valid_targets,
            }
            try:
                result = acct.create_booking(konto, payload)
            except acct.AdvertiserError as e:
                errors.append(e.message)
            else:
                kunde = _save_kunde(konto, billing)
                price = result.get('price_eur')
                ref = _find_new_booking_id(konto, payload['ad_title']) or result.get('token', '')
                region_text = ', '.join(payload['target_labels']) or 'bundesweit (DE · AT · CH)'
                rechnung = Rechnung.erstellen(
                    kunde=kunde, owner_id=konto['user_id'], email=form['contact_email'],
                    buchung_typ='spot', buchung_ref=ref,
                    leistung=f"Werbespot „{payload['ad_title']}“",
                    leistung_details=(f"{payload['plays_per_day']} Ausstrahlungen pro Tag · {payload['desired_slot']} · "
                                      f"{payload['spot_duration_seconds']} Sek. · Zielgebiet: {region_text}"
                                      + (f" · ca. {result['contacts']:,} Werbekontakte".replace(',', '.') if result.get('contacts') else '')),
                    netto=price if isinstance(price, (int, float)) else 0,
                    zeitraum_von=_parse_date(payload['start_date']), zeitraum_bis=_parse_date(payload['end_date']),
                )
                _send_invoice_mail(rechnung)
                messages.success(request, f'Buchung eingereicht – Rechnung {rechnung.nummer} über '
                                 + f'{rechnung.brutto:.2f} €'.replace('.', ',')
                                 + ' ist erstellt. Wir prüfen den Spot und geben ihn frei; bei Ablehnung wird die Rechnung storniert.')
                return redirect('werbekonto')
        for err in errors:
            messages.error(request, err)
    return _render(request, 'booking_form.html', form=form, targets=targets, billing=billing,
                   regions=acct.REGION_CHOICES, slots=acct.SLOTS, min_date=today.isoformat())


# ─────────────────────────────────────────────────────────────────────────────
# L-Werbung buchen (Website) + Rechnung
# ─────────────────────────────────────────────────────────────────────────────

def _upload_image(konto, f, label):
    if f.content_type not in IMAGE_TYPES:
        raise acct.AdvertiserError(f"{label}: Bitte ein Bild als PNG, JPG, WebP oder GIF hochladen.")
    if f.size > MAX_IMAGE_BYTES:
        raise acct.AdvertiserError(f"{label}: Das Bild ist größer als 10 MB.")
    if not ads.is_configured():
        raise acct.AdvertiserError("Bild-Uploads sind gerade nicht möglich – bitte einen Link (https://…) angeben.")
    try:
        return ads.upload_file(f)
    except ads.AdManagerError as e:
        raise acct.AdvertiserError(f"{label}: {e.message}")


@advertiser_required
def new_l_booking(request):
    konto = request.werbekonto
    try:
        profile = acct.profile(konto)
    except acct.AdvertiserError:
        profile = {}
    today = date.today()
    defaults = {
        'contact_name': profile.get('contact_name') or '', 'contact_email': konto.get('email') or '',
        'contact_phone': profile.get('phone') or '', 'titel': '', 'headline': '', 'subline': '',
        'media_url': '', 'bottom_media_url': '', 'background_color': '#0a1220',
        'start_date': (today + timedelta(days=3)).isoformat(), 'end_date': (today + timedelta(days=30)).isoformat(),
        'plays_per_day': '8',
    }
    form = {k: request.POST.get(k, v).strip() for k, v in defaults.items()} if request.method == 'POST' else defaults
    targets = request.POST.getlist('target_regions') if request.method == 'POST' else []
    billing = _billing_defaults(konto, profile)

    if request.method == 'POST':
        billing, errors = _billing_from_post(request)
        if len(form['titel']) < 2:
            errors.append('Bitte einen Titel angeben.')
        for field, url_field, label in (('media_file', 'media_url', 'Motiv links'), ('bottom_media_file', 'bottom_media_url', 'Motiv unten')):
            f = request.FILES.get(field)
            if f and not errors:
                try:
                    form[url_field] = _upload_image(konto, f, label)
                except acct.AdvertiserError as e:
                    errors.append(e.message)
            elif form[url_field] and not form[url_field].startswith('https://'):
                errors.append(f'{label}: Bitte einen gültigen Link (https://…) angeben.')
        if not form['media_url'] and not errors:
            errors.append('Bitte das Motiv links (480 × 1080) hochladen oder einen Link angeben.')
        days = _days(form['start_date'], form['end_date'])
        if days < 1:
            errors.append('Das Ende muss am oder nach dem Start liegen.')
        elif _parse_date(form['start_date']) < today:
            errors.append('Der Start darf nicht in der Vergangenheit liegen.')
        if not request.POST.get('consent'):
            errors.append('Bitte der Datenverarbeitung zustimmen.')
        if not request.POST.get('invoice_ok'):
            errors.append('Bitte die Zahlung auf Rechnung bestätigen.')
        if not errors:
            labels = dict(acct.REGION_CHOICES)
            valid_targets = [t for t in targets if t in labels]
            plays = min(max(_int(form['plays_per_day'], 8), 1), 48)
            offer = _offer('l_werbung', targets=valid_targets, start=form['start_date'], end=form['end_date'],
                           plays_per_day=plays, seconds=WerbeEinstellungen.get().l_dauer_sekunden,
                           premium=bool(request.POST.get('is_premium')))
            kunde = _save_kunde(konto, billing)
            buchung = LWerbungBuchung.objects.create(
                owner_id=konto['user_id'], email=form['contact_email'] or konto.get('email') or '',
                firma=billing['firma'], ansprechpartner=form['contact_name'], telefon=form['contact_phone'],
                titel=form['titel'], headline=form['headline'][:120], subline=form['subline'][:200],
                media_url=form['media_url'], bottom_media_url=form['bottom_media_url'],
                background_color=form['background_color'][:9] or '#0a1220',
                start_date=_parse_date(form['start_date']), end_date=_parse_date(form['end_date']),
                target_regions=valid_targets, target_labels=[labels[t] for t in valid_targets],
                is_premium=offer['premium'], plays_per_day=plays,
                taegliche_zuschauer=offer['daily_viewers'], kontakte=offer['contacts'], preis_netto=offer['netto'],
            )
            region_text = ', '.join(buchung.target_labels) or 'bundesweit (DE · AT · CH)'
            rechnung = Rechnung.erstellen(
                kunde=kunde, owner_id=konto['user_id'], email=buchung.email,
                buchung_typ='l_werbung', buchung_ref=buchung.pk,
                leistung=f"L-Werbung „{buchung.titel}“",
                leistung_details=(f"{plays} Einblendungen pro Tag · Zielgebiet: {region_text}"
                                  + (" · Premium" if buchung.is_premium else "")
                                  + (f" · ca. {buchung.kontakte:,} Werbekontakte".replace(',', '.') if buchung.kontakte else '')),
                netto=buchung.preis_netto, zeitraum_von=buchung.start_date, zeitraum_bis=buchung.end_date,
            )
            _send_invoice_mail(rechnung)
            _notify_admin_l_booking(buchung)
            messages.success(request, f'L-Werbung eingereicht – Rechnung {rechnung.nummer} über '
                             + f'{rechnung.brutto:.2f} €'.replace('.', ',')
                             + ' ist erstellt. Wir prüfen die Motive und schalten sie frei.')
            return redirect('werbekonto')
        for err in errors:
            messages.error(request, err)
    return _render(request, 'l_booking_form.html', form=form, targets=targets, billing=billing,
                   regions=acct.REGION_CHOICES, min_date=today.isoformat(), uploads=ads.is_configured())


def _notify_admin_l_booking(buchung):
    from django.conf import settings
    from .mail import send_mailjet
    admin = getattr(settings, 'ADMIN_EMAIL', '')
    if not admin:
        return
    try:
        send_mailjet(admin, 'RSL Werbemanager', f'Neue L-Werbung: {buchung.firma} – {buchung.titel}',
                     f"<p>{buchung.firma} hat die L-Werbung <strong>{buchung.titel}</strong> gebucht "
                     f"({buchung.start_date:%d.%m.%Y} – {buchung.end_date:%d.%m.%Y}).</p>"
                     f"<p>Bitte im Werbemanager unter „Kundenbuchungen“ prüfen und freigeben.</p>")
    except Exception:
        log.exception("Admin-Mail zur L-Werbung %s fehlgeschlagen", buchung.pk)


@advertiser_required
@require_POST
def withdraw_l(request, pk):
    buchung = get_object_or_404(LWerbungBuchung, pk=pk, owner_id=request.werbekonto['user_id'])
    if buchung.status != 'pending':
        messages.error(request, 'Nur Buchungen in Prüfung können zurückgezogen werden.')
    else:
        buchung.status = 'withdrawn'
        buchung.save(update_fields=['status', 'updated_at'])
        _cancel_invoices(str(buchung.pk), buchung.owner_id)
        messages.success(request, 'L-Werbung zurückgezogen, die Rechnung ist storniert.')
    return redirect('werbekonto')


# ─────────────────────────────────────────────────────────────────────────────
# Rechnung ansehen / drucken
# ─────────────────────────────────────────────────────────────────────────────

@advertiser_required
def rechnung_view(request, nummer):
    rechnung = Rechnung.objects.filter(nummer=nummer, owner_id=request.werbekonto['user_id']).first()
    if not rechnung:
        raise Http404
    return render(request, 'tv/werbekonto/rechnung.html',
                  {'r': rechnung, 'cfg': WerbeEinstellungen.get(), 'back': '/werbung/konto/'})


# ─────────────────────────────────────────────────────────────────────────────
# Spot pausieren / zurückziehen
# ─────────────────────────────────────────────────────────────────────────────

@advertiser_required
@require_POST
def pause(request, booking_id):
    try:
        acct.set_paused(request.werbekonto, booking_id, request.POST.get('paused') == '1')
        messages.success(request, 'Spot pausiert.' if request.POST.get('paused') == '1' else 'Spot läuft wieder.')
    except acct.AdvertiserError as e:
        messages.error(request, e.message)
    return redirect('werbekonto')


@advertiser_required
@require_POST
def withdraw(request, booking_id):
    try:
        acct.withdraw(request.werbekonto, booking_id)
        _cancel_invoices(booking_id, request.werbekonto['user_id'])
        messages.success(request, 'Anfrage zurückgezogen, die Rechnung ist storniert.')
    except acct.AdvertiserError as e:
        messages.error(request, e.message)
    return redirect('werbekonto')
