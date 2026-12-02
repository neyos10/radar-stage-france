"""Vérification de l'ouverture des candidatures (applicationStatus).

Distinct du suivi personnel « Déjà postulé » (navigateur). Une offre n'est
déclarée fermée que sur une preuve explicite :

- date limite dépassée (JobPosting.validThrough ou date écrite dans la
  description) ;
- phrase de fermeture explicite sur la page de l'annonce (« Cette offre n'est
  plus disponible », « Applications closed »…), même avec HTTP 200 ;
- statut inactif fourni par l'API de l'ATS (SmartRecruiters) ;
- HTTP 404 / 410, ou page « offre non trouvée », confirmés par une seconde
  requête ;
- redirection vers une page qui indique la suppression de l'offre.

403, 429, CAPTCHA, connexion exigée, timeout, erreur serveur ou page chargée
en JavaScript ne prouvent rien : statut « unknown », dernière vérification
fiable conservée, nouvel essai programmé avec temporisation. L'absence d'un
bouton « Postuler » n'est jamais interprétée. Aucune action n'est faite sur
les pages : pas de clic sur « Postuler », pas de formulaire, pas de connexion.
"""

from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests

import recruiters

OPEN, CLOSED, UNKNOWN = "open", "closed", "unknown"
# Pages d'annonce lues pendant ce run (identifiant d'offre → HTML) : la
# recherche de recruteurs y lit les contacts cités, sans nouvelle requête.
READ_PAGES: dict[str, str] = {}
REQUEST_TIMEOUT = 15

DEFAULT_SETTINGS = {
    "max_checks_per_run": 120,     # pages ou appels API par scan
    "max_checks_per_host": 40,     # limite par domaine et par scan
    "delay_s": 1.0,                # délai minimal entre deux requêtes d'un domaine
    "recheck_open_hours": 24,      # revalidation d'une offre ouverte
    "retry_base_hours": 12,        # premier nouvel essai après un échec
    "retry_max_hours": 72,
    "archive_days": 120,           # conservation des offres fermées (historique)
}

COUNTRY_TZ = {"france": "Europe/Paris", "maroc": "Africa/Casablanca",
              "belgique": "Europe/Brussels", "luxembourg": "Europe/Luxembourg"}

# Sources dont la présence au scan courant atteste que l'offre est listée
# comme active par la source elle-même (flux officiel, API ou recherche).
LIVE_LISTING = {
    "LinkedIn": "listée comme active par la recherche LinkedIn",
    "Indeed": "listée comme active par la recherche Indeed",
    "France Travail": "listée comme active par l'API France Travail",
    "Welcome to the Jungle": "présente dans le sitemap des offres en ligne de Welcome to the Jungle",
    "SmartRecruiters": "listée comme active par l'API SmartRecruiters de l'employeur",
}

# Pages jamais lisibles par le radar : aucune requête, statut inconnu.
UNREADABLE_HOSTS = {
    "linkedin.com": "LinkedIn interdit la lecture automatique (robots.txt) et exige une connexion",
    "indeed.com": "Indeed exige une connexion pour afficher l'annonce (HTTP 401 mesuré)",
    "welcometothejungle.com": "Welcome to the Jungle refuse ses pages d'offre aux robots (HTTP 403 mesuré)",
    "emploi.ma": "Emploi.ma oppose un anti-bot",
}

# Phrases complètes uniquement : un mot isolé (« pourvue ») figure dans les
# pieds de page d'annonces ouvertes (France Travail, mesuré le 29/11/2026).
CLOSURE_PATTERNS = [
    r"cette (?:offre|annonce) n est plus (?:disponible|en ligne|active|valable)",
    r"l offre que vous recherchez a ete pourvue",
    r"n est plus en ligne \(?offre cloturee\)?",
    r"(?:offre|annonce) (?:cloturee|expiree|archivee|desactivee)",
    r"cette offre a expire",
    r"(?:les )?candidatures (?:sont |ont ete )?(?:fermees|closes|cloturees)",
    r"nous n acceptons plus (?:de |les )?candidatures",
    r"n accepte plus (?:de |les )?candidatures",
    r"(?:ce |le )poste (?:est |a ete )?(?:deja )?pourvu\b",
    r"\bthis job (?:has )?expired\b", r"\bjob (?:has )?expired\b",
    r"\bapplications? (?:are |is |have )?(?:now )?closed\b",
    r"\bno longer accepting applications\b",
    r"\bthis (?:job|position|posting|vacancy) is no longer (?:available|open|active|accepting)",
    r"\b(?:the )?position has been filled\b",
    r"\bjob (?:posting )?(?:is )?closed\b",
]
CLOSURE_RE = re.compile("|".join(CLOSURE_PATTERNS))
# Page « offre introuvable » servie avec HTTP 200 (Stagiaires.ma) : même
# valeur qu'un 404, à confirmer par une seconde requête.
NOT_FOUND_RE = re.compile(r"\b(?:offre|annonce|page) (?:non trouvee|introuvable|inexistante)\b|"
                          r"\b(?:job|page) not found\b")
BLOCKED_RE = re.compile(r"\bcaptcha\b|verify you are (?:a )?human|unusual traffic|"
                        r"access denied|acces refuse|connectez vous pour|sign in to (?:view|continue)|"
                        r"log in to (?:view|continue)|connexion requise|please enable javascript|"
                        r"activez javascript")

MONTHS = {
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6, "juillet": 7,
    "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
    "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "janv": 1, "fevr": 2, "avr": 4, "juil": 7, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
}
# Mots qui désignent la fin des candidatures (jamais une date de début).
DEADLINE_KEYWORDS = (
    r"date limite(?: de (?:candidature|depot|reception)s?)?|deadline|application deadline|"
    r"cloture des candidatures|fin des candidatures|candidatures? (?:ouvertes? )?jusqu au|"
    r"candidatures? avant le|postuler avant le|postulez avant le|a postuler avant le|"
    r"candidater avant le|envoyez votre candidature avant le|au plus tard le|"
    r"apply by|applications? close(?:s)?(?: on)?|closing date|apply before"
)
_MONTH_NAMES = "|".join(sorted(MONTHS, key=len, reverse=True))
DEADLINE_RE = re.compile(
    r"(?:" + DEADLINE_KEYWORDS + r")\s*:?\s*(?:le\s+)?(?:(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\s+)?"
    r"(?:(?P<d1>\d{1,2})[/.-](?P<m1>\d{1,2})[/.-](?P<y1>\d{2,4})"
    r"|(?P<y2>\d{4})-(?P<m2>\d{2})-(?P<d2>\d{2})"
    r"|(?P<d3>\d{1,2})(?:er)?\s+(?P<mon3>" + _MONTH_NAMES + r")\.?(?:\s+(?P<y3>\d{4}))?"
    r"|(?P<mon4>" + _MONTH_NAMES + r")\.?\s+(?P<d4>\d{1,2})(?:st|nd|rd|th)?,?(?:\s+(?P<y4>\d{4}))?)"
)


@dataclass
class CheckResult:
    status: str
    reason: str
    source_url: str = ""
    deadline: datetime | None = None
    deadline_assumption: str = ""
    reliable: bool = True          # False : échec technique, à réessayer
    page_html: str = ""            # page lue (réutilisée pour les recruteurs, jamais stockée)


@dataclass
class VerificationStats:
    candidates: int = 0
    checked_pages: int = 0
    open: int = 0
    closed: int = 0
    unknown: int = 0
    newly_closed: int = 0
    skipped_budget: int = 0
    by_reason: dict = field(default_factory=dict)


# ------------------------------------------------------------------ dates

def _tz(region_id: str) -> ZoneInfo:
    return ZoneInfo(COUNTRY_TZ.get(region_id, "Europe/Paris"))


def end_of_day(day: date, region_id: str) -> tuple[datetime, str]:
    zone = COUNTRY_TZ.get(region_id, "Europe/Paris")
    moment = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=ZoneInfo(zone))
    return moment.astimezone(timezone.utc), (
        f"date limite sans heure : ouverte jusqu'à la fin du {day.strftime('%d/%m/%Y')}, "
        f"fuseau {zone} (pays de l'offre)")


def parse_deadline_value(value: str, region_id: str) -> tuple[datetime | None, str]:
    """validThrough ISO : heure exacte si fournie, sinon fin de journée.
    00:00:00 exact = date seule publiée par le site (valeur par défaut)."""
    text = str(value or "").strip()
    if not text:
        return None, ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, ""
    has_time = bool(re.search(r"\d{1,2}:\d{2}", text))
    if not has_time or (parsed.hour, parsed.minute, parsed.second) == (0, 0, 0):
        return end_of_day(parsed.date(), region_id)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_tz(region_id))
        return parsed.astimezone(timezone.utc), f"heure sans fuseau : fuseau {COUNTRY_TZ.get(region_id, 'Europe/Paris')}"
    return parsed.astimezone(timezone.utc), ""


def deadline_from_text(text: str, reference: datetime, region_id: str) -> tuple[datetime | None, str, str]:
    """(fin de la date limite en UTC, extrait, hypothèse) écrite dans le texte."""
    raw_text = re.sub(r"\s+", " ", text or "")
    best: tuple[datetime, str, str] | None = None
    # Minuscules sans accents, ponctuation des dates conservée (/ . -).
    source = _fold(raw_text)
    for match in DEADLINE_RE.finditer(source):
        groups = match.groupdict()
        assumption = ""
        try:
            if groups["d1"]:
                year = int(groups["y1"])
                year = year + 2000 if year < 100 else year
                day = date(year, int(groups["m1"]), int(groups["d1"]))
            elif groups["y2"]:
                day = date(int(groups["y2"]), int(groups["m2"]), int(groups["d2"]))
            else:
                mon = groups["mon3"] or groups["mon4"]
                dd = groups["d3"] or groups["d4"]
                yy = groups["y3"] or groups["y4"]
                month = MONTHS[mon]
                if yy:
                    year = int(yy)
                else:
                    year = reference.year
                    if date(year, month, int(dd)) < reference.date() - timedelta(days=31):
                        year += 1
                    assumption = f"année non écrite : {year} déduite de la date de publication"
                day = date(year, month, int(dd))
        except (ValueError, KeyError):
            continue
        moment, eod = end_of_day(day, region_id)
        hypothesis = "; ".join(part for part in (eod, assumption) if part)
        if best is None or moment < best[0]:
            best = (moment, match.group(0).strip(), hypothesis)
    if best is None:
        return None, "", ""
    return best


def _fold(text: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = text.replace("’", " ").replace("'", " ")
    return re.sub(r"\s+", " ", text)


def _page_text(page: str) -> str:
    # Le <title> compte : Stagiaires.ma sert « Offre non trouvée » en titre
    # d'une page HTTP 200 (mesuré le 29/11/2026).
    title = " ".join(re.findall(r"<title[^>]*>(.*?)</title>", page or "", re.S | re.I))
    text = f"{recruiters.html_to_text(title)}\n{recruiters.html_to_text(page)}"
    return re.sub(r"[^a-z0-9()]+", " ", _fold(text)).strip()


# ------------------------------------------------------------------ pages

def jobposting_info(page: str) -> dict | None:
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


OFFICIAL_LINK_RE = re.compile(
    r"""<a[^>]+href=["'](https?://[^"']+)["'][^>]*>([^<]{0,120}(?:site (?:officiel|carri[eè]res?)|"""
    r"""annonce (?:officielle|originale|d'origine)|offre (?:originale|d'origine)|"""
    r"""voir l'offre sur le site|site de l'entreprise|company website|original (?:job )?posting)[^<]{0,60})</a>""",
    re.I)
AGGREGATORS = ("postule.ma", "stagiaires.ma", "francetravail.fr", "dreamjob.ma", "rekrute.com",
               "indeed.", "linkedin.com", "welcometothejungle.com", "emploi.ma")


def official_link(page: str, page_url: str) -> str:
    """Lien vers l'annonce officielle de l'entreprise, si la page en donne un."""
    host = urlparse(page_url).netloc.lower()
    posting = jobposting_info(page) or {}
    candidates = []
    for key in ("url", "sameAs"):
        value = posting.get(key)
        if isinstance(value, str):
            candidates.append(value)
    candidates += [href for href, _label in OFFICIAL_LINK_RE.findall(page)]
    for url in candidates:
        url = urljoin(page_url, url)
        other = urlparse(url).netloc.lower()
        if other and other != host and not any(a in other for a in AGGREGATORS):
            return url
    return ""


def classify_page(status_code: int, page: str, final_url: str, redirected: bool,
                  offer: dict, now: datetime, region_id: str) -> CheckResult:
    """Lecture d'une réponse déjà obtenue. ``reliable=False`` si non probante."""
    if status_code in (404, 410):
        return CheckResult(CLOSED, f"HTTP {status_code} sur le lien direct", final_url)
    if status_code in (401, 403, 407, 429) or status_code >= 500:
        label = {401: "connexion exigée", 403: "accès refusé", 407: "proxy", 429: "limite de requêtes"}
        return CheckResult(UNKNOWN, f"HTTP {status_code} ({label.get(status_code, 'erreur serveur')}) : "
                                    "ne prouve pas la fermeture", final_url, reliable=False)
    if status_code >= 400:
        return CheckResult(UNKNOWN, f"HTTP {status_code} : non probant", final_url, reliable=False)
    text = _page_text(page)
    posting = jobposting_info(page)
    closure = CLOSURE_RE.search(text)
    if closure:
        how = "après redirection" if redirected else "malgré HTTP 200"
        return CheckResult(CLOSED, f"mention explicite « {closure.group(0)} » {how}", final_url)
    if posting:
        deadline, assumption = parse_deadline_value(posting.get("validThrough", ""), region_id)
        if deadline and deadline < now:
            return CheckResult(CLOSED, f"date limite dépassée (validThrough {posting.get('validThrough')})",
                               final_url, deadline, assumption)
    if NOT_FOUND_RE.search(text) and not posting:
        return CheckResult(CLOSED, "page « offre non trouvée » sur le lien direct", final_url)
    if BLOCKED_RE.search(text) and not posting:
        return CheckResult(UNKNOWN, "CAPTCHA, connexion ou JavaScript exigé : page non lisible",
                           final_url, reliable=False)
    reference = recruiters._parse(offer.get("published_at") or offer.get("first_seen")) or now
    text_deadline, excerpt, hypothesis = deadline_from_text(recruiters.html_to_text(page), reference, region_id)
    if text_deadline and text_deadline < now:
        return CheckResult(CLOSED, f"date limite dépassée dans la description (« {excerpt} »)",
                           final_url, text_deadline, hypothesis)
    deadline, assumption = (parse_deadline_value(posting.get("validThrough", ""), region_id)
                            if posting else (None, ""))
    if text_deadline and (deadline is None or text_deadline < deadline):
        deadline, assumption = text_deadline, hypothesis
    title_words = [w for w in recruiters.normalize(offer.get("title", "")).split() if len(w) > 3][:4]
    title_seen = bool(title_words) and all(w in text for w in title_words)
    if posting or title_seen:
        return CheckResult(OPEN, "page de l'annonce accessible, aucune mention de fermeture"
                                 + (", date limite non dépassée" if deadline else ""),
                           final_url, deadline, assumption)
    if redirected:
        return CheckResult(UNKNOWN, "redirection vers une page générique sans mention de fermeture",
                           final_url, reliable=False)
    return CheckResult(UNKNOWN, "contenu chargé en JavaScript ou illisible : statut non vérifiable",
                       final_url, reliable=False)


class Fetcher:
    """Requêtes polies : robots.txt, délai par domaine, budgets."""

    def __init__(self, session=None, settings: dict | None = None, sleep=time.sleep):
        self.session = session or requests.Session()
        self.settings = {**DEFAULT_SETTINGS, **(settings or {})}
        self.sleep = sleep
        self.robots = recruiters.PageReader(session=self.session, delay_s=0, sleep=sleep)
        self.per_host: dict[str, int] = {}
        self.last_at: dict[str, float] = {}
        self.total = 0

    def budget_left(self, url: str) -> bool:
        host = urlparse(url).netloc.lower()
        return (self.total < self.settings["max_checks_per_run"]
                and self.per_host.get(host, 0) < self.settings["max_checks_per_host"])

    def get(self, url: str):
        host = urlparse(url).netloc.lower()
        wait = self.settings["delay_s"] - (time.monotonic() - self.last_at.get(host, 0))
        if host in self.last_at and wait > 0:
            self.sleep(wait)
        self.last_at[host] = time.monotonic()
        self.per_host[host] = self.per_host.get(host, 0) + 1
        self.total += 1
        return self.session.get(url, headers={"User-Agent": recruiters.USER_AGENT},
                                timeout=REQUEST_TIMEOUT, allow_redirects=True)


def unreadable_reason(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return next((reason for domain, reason in UNREADABLE_HOSTS.items() if domain in host), "")


SMARTRECRUITERS_RE = re.compile(r"^https://jobs\.smartrecruiters\.com/([^/?#]+)/(\d+)")


def check_url(url: str, offer: dict, fetcher: Fetcher, now: datetime, region_id: str) -> CheckResult:
    reason = unreadable_reason(url)
    if reason:
        return CheckResult(UNKNOWN, f"non vérifiable : {reason}", url, reliable=False)
    match = SMARTRECRUITERS_RE.match(url)
    target = (f"https://api.smartrecruiters.com/v1/companies/{match.group(1)}/postings/{match.group(2)}"
              if match else url)
    if not match and not fetcher.robots.allowed(target):
        return CheckResult(UNKNOWN, "non vérifiable : robots.txt du site l'interdit", url, reliable=False)
    try:
        response = fetcher.get(target)
    except requests.Timeout:
        return CheckResult(UNKNOWN, "délai dépassé : ne prouve pas la fermeture", url, reliable=False)
    except requests.RequestException as exc:
        return CheckResult(UNKNOWN, f"erreur réseau ({type(exc).__name__}) : ne prouve pas la fermeture",
                           url, reliable=False)
    if match:
        if response.status_code in (404, 410):
            result = CheckResult(CLOSED, f"API SmartRecruiters : annonce introuvable (HTTP {response.status_code})", target)
        elif response.status_code != 200:
            result = classify_page(response.status_code, "", target, False, offer, now, region_id)
        else:
            try:
                payload = response.json()
            except ValueError:
                return CheckResult(UNKNOWN, "réponse API illisible", target, reliable=False)
            if payload.get("active") is False:
                return CheckResult(CLOSED, "API SmartRecruiters : annonce inactive (active=false)", target)
            return CheckResult(OPEN, "API SmartRecruiters : annonce active", target)
    else:
        result = classify_page(response.status_code, response.text or "", response.url or url,
                               bool(getattr(response, "history", None)), offer, now, region_id)
        if response.status_code == 200:
            result.page_html = (response.text or "")[:400000]
        if result.status == OPEN and fetcher.budget_left(url):
            official = official_link(response.text or "", response.url or url)
            if official and fetcher.robots.allowed(official):
                official_result = check_url(official, offer, fetcher, now, region_id)
                if official_result.reliable:
                    official_result.reason = f"annonce officielle de l'entreprise : {official_result.reason}"
                    return official_result
    # 404/410 ou page introuvable : confirmés par une seconde requête.
    if result.status == CLOSED and ("HTTP 4" in result.reason or "non trouvée" in result.reason
                                    or "introuvable" in result.reason):
        try:
            again = fetcher.get(target)
        except requests.RequestException:
            return CheckResult(UNKNOWN, "fermeture non confirmée (seconde requête en échec)", url, reliable=False)
        confirm = (again.status_code in (404, 410) if match else
                   classify_page(again.status_code, again.text or "", again.url or url,
                                 bool(getattr(again, "history", None)), offer, now, region_id).status == CLOSED)
        if not confirm:
            return CheckResult(UNKNOWN, "fermeture non confirmée à la seconde requête", url, reliable=False)
        result.reason += " (confirmé par une seconde requête)"
    return result


# ------------------------------------------------------------------ store

def _iso(moment: datetime | None) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds") if moment else ""


def record(offer: dict, result: CheckResult, now: datetime, settings: dict) -> None:
    previous = offer.get("applicationStatus")
    if result.deadline:
        offer["applicationDeadline"] = _iso(result.deadline)
        offer["applicationDeadlineAssumption"] = result.deadline_assumption
    offer["applicationStatusCheckedAt"] = _iso(now)
    if result.reliable:
        offer["applicationStatus"] = result.status
        offer["applicationStatusReason"] = result.reason
        offer["applicationStatusSourceUrl"] = result.source_url
        offer["applicationCheckFailures"] = 0
        offer["applicationLastReliableCheck"] = {
            "status": result.status, "reason": result.reason,
            "source_url": result.source_url, "checked_at": _iso(now)}
        if result.status == CLOSED:
            closed_at = result.deadline if (result.deadline and result.deadline < now) else now
            offer.setdefault("closedAt", _iso(closed_at))
            offer["applicationNextCheckAt"] = ""
        else:
            offer["applicationNextCheckAt"] = _iso(now + timedelta(hours=settings["recheck_open_hours"]))
    else:
        failures = int(offer.get("applicationCheckFailures") or 0) + 1
        delay = min(settings["retry_base_hours"] * 2 ** (failures - 1), settings["retry_max_hours"])
        offer["applicationStatus"] = UNKNOWN
        offer["applicationStatusReason"] = result.reason
        offer["applicationStatusSourceUrl"] = result.source_url
        offer["applicationCheckFailures"] = failures
        offer["applicationNextCheckAt"] = _iso(now + timedelta(hours=delay))
    if previous != CLOSED and offer.get("applicationStatus") == CLOSED:
        offer["_newly_closed"] = True


def _due(offer: dict, now: datetime) -> bool:
    nxt = recruiters._parse(offer.get("applicationNextCheckAt"))
    return nxt is None or nxt <= now


def verify_offers(offers: list[dict], *, run_iso: str, descriptions: dict[str, str] | None = None,
                  settings: dict | None = None, session=None, now: datetime | None = None,
                  sleep=time.sleep, priority_ids: set[str] | None = None) -> VerificationStats:
    """Met à jour applicationStatus des offres (modifiées en place)."""
    settings = {**DEFAULT_SETTINGS, **(settings or {})}
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    descriptions = descriptions or {}
    stats = VerificationStats()
    fetcher = Fetcher(session=session, settings=settings, sleep=sleep)
    ordered = sorted(offers, key=lambda o: (
        0 if priority_ids and o["id"] in priority_ids else 1,
        o.get("applicationStatusCheckedAt") or ""))
    for offer in ordered:
        stats.candidates += 1
        if offer.get("applicationStatus") == CLOSED:
            stats.closed += 1
            continue
        region_id = (offer.get("regions") or ["france"])[0]
        try:
            _verify_one(offer, run_iso, descriptions, settings, fetcher, now, region_id, stats)
        except Exception as exc:  # un échec ne bloque jamais le scan
            record(offer, CheckResult(UNKNOWN, f"vérification interrompue ({type(exc).__name__})",
                                      offer.get("url", ""), reliable=False), now, settings)
            print(f"[WARN] candidatures {offer.get('url', '')[:80]} : {type(exc).__name__}", file=sys.stderr)
        status = offer.get("applicationStatus", UNKNOWN)
        setattr(stats, status, getattr(stats, status) + 1)
        if offer.pop("_newly_closed", False):
            stats.newly_closed += 1
        key = (offer.get("applicationStatusReason") or "").split(" : ")[0].split(" (")[0][:60]
        stats.by_reason[key] = stats.by_reason.get(key, 0) + 1
    return stats


def _verify_one(offer, run_iso, descriptions, settings, fetcher, now, region_id, stats) -> None:
    # Date limite déjà connue (JobPosting lu par la source) ou écrite dans la
    # description lue pendant ce run : aucune requête nécessaire.
    known = offer.get("applicationDeadline") or offer.get("deadline")
    if known and not offer.get("applicationDeadline"):
        deadline, assumption = parse_deadline_value(known, region_id)
        if deadline:
            offer["applicationDeadline"] = _iso(deadline)
            offer["applicationDeadlineAssumption"] = assumption
    description = descriptions.get(offer["id"], "")
    if description:
        reference = recruiters._parse(offer.get("published_at") or offer.get("first_seen")) or now
        text_deadline, excerpt, hypothesis = deadline_from_text(description, reference, region_id)
        current = recruiters._parse(offer.get("applicationDeadline"))
        if text_deadline and (current is None or text_deadline < current):
            offer["applicationDeadline"] = _iso(text_deadline)
            offer["applicationDeadlineAssumption"] = hypothesis
            offer["applicationDeadlineExcerpt"] = excerpt
    deadline = recruiters._parse(offer.get("applicationDeadline"))
    if deadline and deadline < now:
        excerpt = offer.get("applicationDeadlineExcerpt")
        record(offer, CheckResult(
            CLOSED, f"date limite dépassée ({excerpt or 'date publiée par l’annonce'})",
            offer.get("url", ""), deadline, offer.get("applicationDeadlineAssumption", "")),
            now, settings)
        return

    # Listée comme active par la source au scan courant.
    if offer.get("last_seen_run") == run_iso and offer.get("source") in LIVE_LISTING:
        record(offer, CheckResult(OPEN, f"{LIVE_LISTING[offer['source']]} au scan du "
                                        f"{now.strftime('%d/%m/%Y %H:%M')} UTC",
                                  offer.get("url", ""), deadline,
                                  offer.get("applicationDeadlineAssumption", "")), now, settings)
        return

    url = offer.get("url", "")
    reason = unreadable_reason(url)
    if reason:
        last = offer.get("applicationLastReliableCheck") or {}
        suffix = (f" ; dernière vérification fiable le {last['checked_at'][:10]} : "
                  f"{last.get('reason', '')}" if last.get("checked_at") else "")
        offer["applicationStatus"] = UNKNOWN
        offer["applicationStatusReason"] = f"non vérifiable : {reason}{suffix}"
        offer["applicationStatusSourceUrl"] = url
        offer["applicationStatusCheckedAt"] = _iso(now)
        return
    if not _due(offer, now):
        return
    if not fetcher.budget_left(url):
        stats.skipped_budget += 1
        offer.setdefault("applicationStatus", UNKNOWN)
        offer.setdefault("applicationStatusReason", "vérification programmée au prochain scan (budget atteint)")
        return
    stats.checked_pages += 1
    result = check_url(url, offer, fetcher, now, region_id)
    if result.page_html:
        READ_PAGES[offer["id"]] = result.page_html
    record(offer, result, now, settings)
