"""
Werbekonto & Werbemanager – Daten, die nur die Website hält:

* WerbeEinstellungen – Preise der L-Werbung, Reichweite je Ausstrahlung, Rechnungsdaten (ein Datensatz).
* Nummernkreis      – fortlaufende Rechnungsnummern ohne Lücken und Doppelungen (pro Jahr neu).
* Werbekunde        – Rechnungsadresse je Studio-Konto, damit sie beim nächsten Mal vorausgefüllt ist.
* LWerbungBuchung   – L-Werbung, die ein Kunde bucht; nach Freigabe legt der Werbemanager sie im Studio an.
* Rechnung          – Rechnung zu einer Spot- oder L-Werbung-Buchung (Zahlung auf Rechnung).

Die Werbespot-Buchungen selbst liegen weiter im Studio (ad_bookings); die Rechnung verweist nur auf deren ID.
"""
import os
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import models, transaction
from django.utils import timezone

CENT = Decimal('0.01')


def _round(value):
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


class WerbeEinstellungen(models.Model):
    """Ein einziger Datensatz (pk=1) – im Werbemanager unter „Einstellungen“ pflegbar."""
    l_preisfaktor = models.PositiveIntegerField(
        "L-Werbung: Preis in % eines gleich langen Spots", default=100,
        help_text="Die L-Werbung wird wie ein Spot über Reichweite und Einblendungen berechnet (Preisliste des Studios), "
                  "dann mit diesem Faktor multipliziert. 100 = gleicher Preis.")
    l_dauer_sekunden = models.PositiveIntegerField("L-Werbung: Dauer einer Einblendung (Sek.)", default=20)
    ust_satz = models.DecimalField("Umsatzsteuer (%)", max_digits=4, decimal_places=1, default=Decimal('19.0'))
    zahlungsziel_tage = models.PositiveIntegerField("Zahlungsziel (Tage)", default=14)
    rechnung_praefix = models.CharField("Präfix der Rechnungsnummer", max_length=20, default='RSL-RE')
    absender = models.TextField("Absender auf der Rechnung", default='RSL TV – Joel Digitals')
    kontoinhaber = models.CharField(max_length=120, blank=True, default='Joel Digitals')
    iban = models.CharField("IBAN", max_length=40, blank=True)
    bic = models.CharField("BIC", max_length=20, blank=True)
    bank = models.CharField(max_length=120, blank=True)
    steuernummer = models.CharField(max_length=40, blank=True)
    ust_id = models.CharField("USt-IdNr.", max_length=40, blank=True)
    kleinunternehmer = models.BooleanField(
        "Kleinunternehmer (§ 19 UStG)", default=False,
        help_text="Dann wird keine Umsatzsteuer berechnet und ein Hinweis auf die Rechnung gedruckt.")

    class Meta:
        verbose_name = "Werbe-Einstellungen"
        verbose_name_plural = "Werbe-Einstellungen"

    def __str__(self):
        return "Werbe-Einstellungen"

    @classmethod
    def get(cls):
        # IBAN/BIC beim ersten Mal aus der Umgebung (.env) übernehmen, danach im Werbemanager pflegen.
        obj, _ = cls.objects.get_or_create(pk=1, defaults={
            'iban': os.environ.get('IBAN', '').strip(), 'bic': os.environ.get('BIC', '').strip()})
        return obj


class Nummernkreis(models.Model):
    """Fortlaufende Nummern je Kreis und Jahr: RSL-RE-2026-00001, RSL-RE-2026-00002, …"""
    name = models.CharField(max_length=30)
    jahr = models.PositiveIntegerField()
    letzte_nummer = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Nummernkreis"
        verbose_name_plural = "Nummernkreise"
        constraints = [models.UniqueConstraint(fields=['name', 'jahr'], name='nummernkreis_name_jahr')]

    def __str__(self):
        return f"{self.name} {self.jahr}: {self.letzte_nummer}"

    @classmethod
    def naechste(cls, name, praefix, jahr=None):
        """Vergibt die nächste Nummer. Sperrt die Zeile, damit parallele Buchungen nie dieselbe Nummer bekommen."""
        jahr = jahr or timezone.localdate().year
        with transaction.atomic():
            cls.objects.get_or_create(name=name, jahr=jahr)
            kreis = cls.objects.select_for_update().get(name=name, jahr=jahr)
            kreis.letzte_nummer += 1
            kreis.save(update_fields=['letzte_nummer'])
            return f"{praefix}-{jahr}-{kreis.letzte_nummer:05d}"


class Werbekunde(models.Model):
    """Rechnungsadresse zu einem Studio-Werbekonto (user_id aus dem Studio)."""
    user_id = models.CharField(max_length=64, unique=True)
    email = models.EmailField(blank=True)
    firma = models.CharField(max_length=200)
    ansprechpartner = models.CharField(max_length=200, blank=True)
    strasse = models.CharField("Straße und Hausnummer", max_length=200)
    plz = models.CharField("PLZ", max_length=12)
    ort = models.CharField(max_length=120)
    land = models.CharField(max_length=80, default='Deutschland')
    ust_id = models.CharField("USt-IdNr.", max_length=40, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Werbekunde"
        verbose_name_plural = "Werbekunden"

    def __str__(self):
        return self.firma


class LWerbungBuchung(models.Model):
    STATUS = [
        ('pending', 'Wird geprüft'),
        ('approved', 'Freigegeben'),
        ('rejected', 'Abgelehnt'),
        ('withdrawn', 'Zurückgezogen'),
    ]
    owner_id = models.CharField(max_length=64, db_index=True)
    email = models.EmailField()
    firma = models.CharField(max_length=200)
    ansprechpartner = models.CharField(max_length=200, blank=True)
    telefon = models.CharField(max_length=60, blank=True)
    titel = models.CharField(max_length=200)
    headline = models.CharField("Überschrift", max_length=120, blank=True)
    subline = models.CharField("Unterzeile", max_length=200, blank=True)
    media_url = models.URLField("Motiv links", max_length=600)
    bottom_media_url = models.URLField("Motiv unten", max_length=600, blank=True)
    background_color = models.CharField(max_length=9, default='#0a1220')
    start_date = models.DateField()
    end_date = models.DateField()
    target_regions = models.JSONField(default=list, blank=True)
    target_labels = models.JSONField(default=list, blank=True)
    is_premium = models.BooleanField(default=False)
    plays_per_day = models.PositiveIntegerField("Einblendungen pro Tag", default=8)
    taegliche_zuschauer = models.PositiveIntegerField("Ø Zuschauer pro Tag im Zielgebiet", default=0)
    kontakte = models.PositiveIntegerField("Geschätzte Werbekontakte", default=0)
    preis_netto = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    status = models.CharField(max_length=12, choices=STATUS, default='pending', db_index=True)
    admin_note = models.TextField("Hinweis an den Kunden", blank=True)
    l_ad_id = models.CharField("ID der L-Werbung im Studio", max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "L-Werbung-Buchung"
        verbose_name_plural = "L-Werbung-Buchungen"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.firma} – {self.titel}"

    @property
    def tage(self):
        return max((self.end_date - self.start_date).days + 1, 0)


class Rechnung(models.Model):
    STATUS = [
        ('offen', 'Offen'),
        ('bezahlt', 'Bezahlt'),
        ('storniert', 'Storniert'),
    ]
    TYP = [('spot', 'Werbespot'), ('l_werbung', 'L-Werbung')]

    nummer = models.CharField(max_length=40, unique=True)
    owner_id = models.CharField(max_length=64, db_index=True)
    email = models.EmailField()
    firma = models.CharField(max_length=200)
    ansprechpartner = models.CharField(max_length=200, blank=True)
    strasse = models.CharField(max_length=200)
    plz = models.CharField(max_length=12)
    ort = models.CharField(max_length=120)
    land = models.CharField(max_length=80, default='Deutschland')
    ust_id = models.CharField(max_length=40, blank=True)

    buchung_typ = models.CharField(max_length=12, choices=TYP)
    buchung_ref = models.CharField("Buchungs-ID", max_length=64, blank=True, db_index=True)
    leistung = models.CharField(max_length=300)
    leistung_details = models.TextField(blank=True)
    zeitraum_von = models.DateField(null=True, blank=True)
    zeitraum_bis = models.DateField(null=True, blank=True)

    netto = models.DecimalField(max_digits=10, decimal_places=2)
    ust_satz = models.DecimalField(max_digits=4, decimal_places=1, default=Decimal('19.0'))
    kleinunternehmer = models.BooleanField(default=False)

    status = models.CharField(max_length=10, choices=STATUS, default='offen', db_index=True)
    rechnungsdatum = models.DateField(default=timezone.localdate)
    faellig_am = models.DateField()
    bezahlt_am = models.DateField(null=True, blank=True)
    mail_gesendet = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Rechnung"
        verbose_name_plural = "Rechnungen"
        ordering = ['-created_at']

    def __str__(self):
        return self.nummer

    @property
    def ust_betrag(self):
        if self.kleinunternehmer:
            return Decimal('0.00')
        return _round(Decimal(self.netto) * Decimal(self.ust_satz) / 100)

    @property
    def brutto(self):
        return _round(Decimal(self.netto) + self.ust_betrag)

    @property
    def ueberfaellig(self):
        return self.status == 'offen' and self.faellig_am < timezone.localdate()

    @classmethod
    def erstellen(cls, *, kunde, owner_id, email, buchung_typ, buchung_ref, leistung, netto,
                  leistung_details='', zeitraum_von=None, zeitraum_bis=None):
        """Legt eine Rechnung mit der nächsten freien Nummer an (Zahlung auf Rechnung)."""
        cfg = WerbeEinstellungen.get()
        heute = timezone.localdate()
        return cls.objects.create(
            nummer=Nummernkreis.naechste('rechnung', cfg.rechnung_praefix, heute.year),
            owner_id=owner_id, email=email or kunde.email,
            firma=kunde.firma, ansprechpartner=kunde.ansprechpartner, strasse=kunde.strasse,
            plz=kunde.plz, ort=kunde.ort, land=kunde.land, ust_id=kunde.ust_id,
            buchung_typ=buchung_typ, buchung_ref=str(buchung_ref or ''),
            leistung=leistung[:300], leistung_details=leistung_details,
            zeitraum_von=zeitraum_von, zeitraum_bis=zeitraum_bis,
            netto=_round(netto), ust_satz=cfg.ust_satz, kleinunternehmer=cfg.kleinunternehmer,
            rechnungsdatum=heute, faellig_am=heute + timedelta(days=cfg.zahlungsziel_tage),
        )
