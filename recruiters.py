"""Enrichissement « recruteurs » des offres déjà collectées.

Ne modifie jamais la recherche des offres. Ordre suivi pour chaque offre :

1. personne citée dans l'annonce (description lue par le pipeline, ou
   créatrice de l'annonce déclarée par l'ATS de l'employeur) ;
2. LinkedIn : jamais consulté. Son robots.txt interdit toute lecture
   automatique (« User-agent: * / Disallow: / ») et ses pages exigent une
   connexion : la tentative est abandonnée, on passe aux sources publiques ;
3. recherche Web ciblée (API Tavily, budget configurable) : chaque page de
   résultat est réellement téléchargée et lue (robots.txt respecté) ; un
   extrait de moteur de recherche seul n'est jamais retenu ;
4. site officiel Carrières (canal de repli quand aucune personne n'est
   vérifiée).

Règles : aucun nom, titre, profil ou e-mail n'est inventé ni complété. Un nom
n'est retenu que s'il figure en entier (au moins prénom + nom) sur la page
de preuve, à côté du nom de l'entreprise. Un e-mail n'est affiché que s'il
est publié tel quel dans l'annonce.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests

CACHE_FILE = Path("data/recruiters_cache.json")
USER_AGENT = "radar-stage/1.0 (+https://neyos10.github.io/radar-stage-france/)"
REQUEST_TIMEOUT = 15
TAVILY_URL = "https://api.tavily.com/search"

DEFAULT_SETTINGS = {
    # Tavily gratuit : 1000 crédits/mois, dont ~800 déjà consommés par
    # LinkedIn Posts (8) et Sites Maroc (5) par passage, 2 passages/jour. 2 recherches « basic »
    # par scan × 2 scans/jour ≈ 124 crédits/mois (total ≈ 930 / 1000).
    "max_searches_per_run": 2,
    "queries_per_company": 2,
    "max_pages_per_company": 4,
    "cache_days": 21,
    "page_delay_s": 1.0,
}

CONFIDENCE_LABELS = {"high": "élevée", "medium": "moyenne", "low": "faible"}

# Domaines jamais téléchargés : connexion obligatoire ou robots.txt fermé.
BLOCKED_DOMAINS = ("linkedin.com", "facebook.com", "instagram.com", "twitter.com",
                   "x.com", "tiktok.com", "glassdoor.", "indeed.")

_UPPER = "A-ZÀÂÄÇÉÈÊËÎÏÔÖÙÛÜŸ"
_LOWER = "a-zàâäçéèêëîïôöùûüÿñ"
_TOKEN = rf"[{_UPPER}][{_LOWER}]+(?:[-'’][{_UPPER}]?[{_LOWER}]+)?"
_SURNAME = rf"(?:{_TOKEN}|[{_UPPER}]{{2,}}(?:-[{_UPPER}]{{2,}})?)"
NAME = rf"(?P<name>{_TOKEN}(?:[ \t]+(?:(?:de|du|des|el|al|ben|ait|van|von|da|di|le|la)[ \t]+)?{_SURNAME}){{1,2}})"

RECRUITING_TERMS = (
    r"talent acquisition(?: (?:specialist|partner|manager|lead|officer))?",
    r"campus (?:recruiter|manager|relations)",
    r"charg[ée]e? (?:de|du) recrutement", r"responsable (?:du )?recrutement",
    r"recruteuse", r"recruteur", r"recruiter", r"recruitment (?:manager|partner|lead)",
    r"talent partner", r"people partner", r"hr business partner",
    r"responsable (?:des )?ressources humaines", r"directeur des ressources humaines",
    r"directrice des ressources humaines", r"human resources(?: manager| business partner)?",
    r"(?:chargée?|responsable|gestionnaire) RH", r"RH", r"HR(?: manager| partner)?",
)
DATA_MANAGER_TERMS = (
    r"data engineering manager", r"head of data", r"responsable data",
    r"chief data officer", r"directeur data", r"directrice data",
    r"data(?: & | and | )analytics manager", r"lead data engineer", r"data manager",
)
_RECRUITING_RE = re.compile(r"\b(?:" + "|".join(RECRUITING_TERMS) + r")\b", re.I)
_DATA_MANAGER_RE = re.compile(r"\b(?:" + "|".join(DATA_MANAGER_TERMS) + r")\b", re.I)
_TITLE_TERMS = "|".join(RECRUITING_TERMS + DATA_MANAGER_TERMS)

# « Prénom Nom, Talent Acquisition Manager » / « Prénom Nom – Chargée de recrutement »
# Seul l'intitulé est insensible à la casse : le nom exige des majuscules.
PERSON_TITLE_RE = re.compile(
    r"(?<![\w'’])" + NAME + r"[ \t]*(?:,|–|—|-|\||:|\()[ \t]*(?P<title>(?i:[^,.;|\n()<>]{0,50}?\b(?:"
    + _TITLE_TERMS + r")\b[^,.;|\n()<>]{0,45}))", re.M)
# « Contact : Prénom Nom » / « Votre interlocutrice : Mme Prénom Nom »
CONTACT_RE = re.compile(
    r"\b(?P<role>(?i:contact(?: RH)?|interlocut(?:eur|rice)|recruteu(?:r|se)|recruiter|"
    r"charg[ée]e? de recrutement|talent acquisition(?: specialist| partner)?|"
    r"hiring manager|responsable (?:du )?recrutement|personne à contacter))"
    r"[ \t]*(?i:RH[ \t]*)?[:\-–][ \t]*(?:(?i:M\.|Mme|Mr\.?|Mrs\.?|Ms\.?|Madame|Monsieur)[ \t]*)?" + NAME,
    re.M)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

NAME_STOPWORDS = {
    "talent", "acquisition", "ressources", "humaines", "human", "resources", "data",
    "manager", "recrutement", "stage", "stages", "campus", "groupe", "group", "maroc",
    "morocco", "france", "paris", "casablanca", "rabat", "tanger", "lyon", "candidature",
    "candidatures", "contact", "contactez", "offre", "emploi", "engineering", "business",
    "partner", "head", "chief", "officer", "team", "equipe", "service", "direction",
    "department", "departement", "intelligence", "artificielle", "analytics", "digital",
    "nous", "vous", "notre", "votre", "postuler", "careers", "carrieres", "recruiter",
    "recruitment", "linkedin", "email", "mail", "telephone", "people", "lead", "senior",
    "junior", "specialist", "responsable", "directeur", "directrice", "charge", "chargee",
}


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", text.lower())).strip()


LEGAL_SUFFIXES = {"sa", "sas", "sarl", "sasu", "inc", "ltd", "llc", "gmbh", "plc", "spa",
                  "group", "groupe", "maroc", "morocco", "france", "the"}


def company_key(company: str) -> str:
    tokens = [t for t in normalize(company).split() if t not in LEGAL_SUFFIXES]
    return " ".join(tokens) or normalize(company)


def recruiter_id(company: str, name: str, profile_url: str = "") -> str:
    base = f"{company_key(company)}|{normalize(name)}|{profile_url}"
    return hashlib.sha1(base.encode()).hexdigest()[:12]


def valid_full_name(name: str, company: str = "") -> bool:
    """Prénom + nom complets, sans initiale, ni mot de fonction, ni entreprise."""
    tokens = [t for t in re.split(r"\s+", name.strip()) if t]
    core = [t for t in tokens if t.lower() not in {"de", "du", "des", "el", "al", "ben", "ait",
                                                     "van", "von", "da", "di", "le", "la"}]
    if len(core) < 2 or len(tokens) > 4:
        return False
    company_tokens = set(company_key(company).split())
    for token in core:
        bare = normalize(token)
        if len(bare.replace(" ", "")) < 2 or token.endswith("."):
            return False
        if bare in NAME_STOPWORDS or bare in company_tokens:
            return False
    return True


def html_to_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", page)
    page = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article|header|footer)>", "\n", page)
    text = html.unescape(re.sub(r"<[^>]+>", " ", page))
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def classify_title(title: str) -> str | None:
    if _RECRUITING_RE.search(title):
        return "recruiting"
    if _DATA_MANAGER_RE.search(title):
        return "data_manager"
    return None


@dataclass
class EnrichmentStats:
    offers_seen: int = 0
    offers_with_people: int = 0
    people_from_offers: int = 0
    companies_searched: int = 0
    searches_used: int = 0
    pages_read: int = 0
    pages_skipped_robots: int = 0
    cache_hits: int = 0
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ------------------------------------------------------------------
# 1. Personne citée dans l'annonce
# ------------------------------------------------------------------

def people_from_description(description: str, company: str, offer_url: str,
                            verified_at: str) -> list[dict]:
    """Personnes nommées dans le texte de l'annonce, telles qu'écrites."""
    people: dict[str, dict] = {}
    text = description or ""
    for match in CONTACT_RE.finditer(text):
        name = " ".join(match.group("name").split())
        if not valid_full_name(name, company):
            continue
        role = " ".join(match.group("role").split())
        people.setdefault(normalize(name), person(
            name=name, title="", company=company, evidence_url=offer_url,
            source_type="annonce", verified_at=verified_at, confidence="high",
            justification=f"Citée dans l'annonce comme « {role} ».",
        ))
    for match in PERSON_TITLE_RE.finditer(text):
        name = " ".join(match.group("name").split())
        title = " ".join(match.group("title").split()).strip(" -–—:")
        if not valid_full_name(name, company) or classify_title(title) is None:
            continue
        people[normalize(name)] = person(
            name=name, title=title, company=company, evidence_url=offer_url,
            source_type="annonce", verified_at=verified_at, confidence="high",
            justification="Nommée avec sa fonction dans le texte de l'annonce.",
        )
    return list(people.values())


def published_emails(description: str) -> list[str]:
    """E-mails publiés tels quels dans l'annonce (jamais devinés)."""
    seen: list[str] = []
    for email in EMAIL_RE.findall(description or ""):
        email = email.strip(".")
        if email.lower() not in [e.lower() for e in seen]:
            seen.append(email)
    return seen[:2]


def person(*, name: str, title: str, company: str, evidence_url: str, source_type: str,
           verified_at: str, confidence: str, justification: str,
           profile_url: str = "") -> dict:
    return {
        "id": recruiter_id(company, name, profile_url),
        "name": name,
        "title": title,
        "company": company,
        "profile_url": profile_url,
        "evidence_url": evidence_url,
        "source_type": source_type,
        "verified_at": verified_at,
        "confidence": confidence,
        "justification": justification,
    }


# ------------------------------------------------------------------
# 3. Recherche Web ciblée + lecture des pages
# ------------------------------------------------------------------

def search_queries(company: str, country: str, city: str) -> list[str]:
    queries = [
        f"{company} talent acquisition {country}",
        f"{company} recrutement stage",
        f"{company} campus recruiter",
    ]
    if city:
        queries.append(f"{company} data engineering manager {city}")
    return queries


def tavily_search(api_key: str, query: str, session=None) -> list[dict]:
    session = session or requests
    resp = session.post(TAVILY_URL, json={
        "api_key": api_key, "query": query, "search_depth": "basic", "max_results": 8,
    }, timeout=30)
    resp.raise_for_status()
    return [{"url": item.get("url", ""), "title": item.get("title", "")}
            for item in resp.json().get("results", []) if item.get("url")]


class PageReader:
    """Téléchargement poli : robots.txt respecté, délai entre deux pages."""

    def __init__(self, session=None, delay_s: float = 1.0, sleep=time.sleep):
        self.session = session or requests.Session()
        self.delay_s = delay_s
        self.sleep = sleep
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self._last = 0.0

    def allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if parsed.scheme not in {"http", "https"} or any(d in host for d in BLOCKED_DOMAINS):
            return False
        if host not in self._robots:
            parser = robotparser.RobotFileParser()
            try:
                resp = self.session.get(f"{parsed.scheme}://{host}/robots.txt",
                                        headers={"User-Agent": USER_AGENT},
                                        timeout=REQUEST_TIMEOUT)
                if resp.status_code >= 500:
                    self._robots[host] = None          # prudence : non lu
                    return False
                parser.parse(resp.text.splitlines() if resp.status_code < 400 else [])
                self._robots[host] = parser
            except Exception:
                self._robots[host] = None
                return False
        parser = self._robots[host]
        return parser is not None and parser.can_fetch(USER_AGENT, url)

    def read(self, url: str) -> str | None:
        if not self.allowed(url):
            return None
        wait = self.delay_s - (time.monotonic() - self._last)
        if self._last and wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()
        resp = self.session.get(url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "") if hasattr(resp, "headers") else ""
        if content_type and "html" not in content_type and "text" not in content_type:
            return None
        return resp.text


def people_from_page(page_html: str, page_url: str, company: str,
                     verified_at: str) -> list[dict]:
    """Personnes nommées avec une fonction RH ou data, près du nom de
    l'entreprise, sur une page réellement téléchargée."""
    text = html_to_text(page_html)
    company_norm = company_key(company)
    if not company_norm or company_norm not in normalize(text):
        return []
    profile_links = {
        normalize(html_to_text(label)): urljoin(page_url, href)
        for href, label in re.findall(
            r"""<a[^>]+href=["'](https?://[^"']*linkedin\.com/in/[^"']+)["'][^>]*>(.*?)</a>""",
            page_html, re.I | re.S)
    }
    people: dict[str, dict] = {}
    for match in PERSON_TITLE_RE.finditer(text):
        name = " ".join(match.group("name").split())
        title = " ".join(match.group("title").split()).strip(" -–—:")
        if not valid_full_name(name, company):
            continue
        window = normalize(text[max(0, match.start() - 300): match.end() + 300])
        if company_norm not in window:
            continue
        kind = classify_title(title)
        if kind is None:
            continue
        confidence = "medium" if kind == "recruiting" else "low"
        justification = (
            "Fonction RH/recrutement de cette entreprise, sans lien confirmé avec cette offre."
            if kind == "recruiting" else
            "Manager data de l'entreprise, fonction RH non confirmée.")
        people.setdefault(normalize(name), person(
            name=name, title=title, company=company,
            profile_url=profile_links.get(normalize(name), ""),
            evidence_url=page_url, source_type="web", verified_at=verified_at,
            confidence=confidence, justification=justification,
        ))
    return list(people.values())


CAREER_PATH_RE = re.compile(r"(career|carriere|carrière|jobs|emploi|recrutement|join|talent|rejoindre)", re.I)


def is_official_career_url(url: str, company: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    tokens = [t for t in company_key(company).split() if len(t) >= 4]
    host_root = host.split(".")[0] if host else ""
    on_company_domain = any(t in host for t in tokens) or (
        host_root and host_root in company_key(company).replace(" ", ""))
    return bool(on_company_domain and CAREER_PATH_RE.search(url))


def search_company(company: str, country: str, city: str, *, api_key: str,
                   settings: dict, stats: EnrichmentStats, reader: PageReader,
                   search=tavily_search, now: datetime) -> dict:
    """Recherche Web d'une entreprise : personnes vérifiées + site carrières."""
    verified_at = now.isoformat(timespec="seconds")
    entry = {"checked_at": verified_at, "people": [], "career_site": None,
             "queries": [], "linkedin": "non consulté : robots.txt LinkedIn interdit la "
                                        "lecture automatique et les pages exigent une connexion"}
    pages_read = 0
    seen_urls: set[str] = set()
    for query in search_queries(company, country, city)[: settings["queries_per_company"]]:
        if stats.searches_used >= settings["max_searches_per_run"]:
            break
        stats.searches_used += 1
        entry["queries"].append(query)
        try:
            results = search(api_key, query)
        except Exception as exc:  # une recherche ratée ne bloque rien
            stats.errors.append(f"recherche « {query} » : {type(exc).__name__}")
            continue
        for result in results:
            url = result["url"]
            if url in seen_urls or pages_read >= settings["max_pages_per_company"]:
                continue
            seen_urls.add(url)
            if not reader.allowed(url):
                stats.pages_skipped_robots += 1
                continue
            try:
                page = reader.read(url)
            except Exception as exc:
                stats.errors.append(f"page {urlparse(url).netloc} : {type(exc).__name__}")
                continue
            if page is None:
                continue
            pages_read += 1
            stats.pages_read += 1
            if entry["career_site"] is None and is_official_career_url(url, company) \
                    and company_key(company) in normalize(html_to_text(page)):
                entry["career_site"] = {"label": "Site Carrières officiel", "url": url,
                                        "verified_at": verified_at}
            for found in people_from_page(page, url, company, verified_at):
                if found["id"] not in {p["id"] for p in entry["people"]}:
                    entry["people"].append(found)
    return entry


# ------------------------------------------------------------------
# Orchestration
# ------------------------------------------------------------------

def load_cache(path: Path = CACHE_FILE) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cache(cache: dict, path: Path = CACHE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True),
                    encoding="utf-8")


def offer_channel(offer: dict, description: str, company_entry: dict | None,
                  verified_at: str) -> dict:
    """Meilleur canal officiel quand aucun recruteur n'est vérifié."""
    emails = published_emails(description)
    if emails:
        return {"label": f"E-mail publié dans l'annonce : {emails[0]}",
                "url": f"mailto:{emails[0]}", "source_type": "annonce",
                "verified_at": verified_at}
    url = offer.get("url", "")
    match = re.match(r"^https://jobs\.smartrecruiters\.com/([^/?#]+)/", url)
    if match:
        return {"label": "Page Carrières de l'entreprise (SmartRecruiters)",
                "url": f"https://jobs.smartrecruiters.com/{match.group(1)}",
                "source_type": "site_carrieres", "verified_at": verified_at}
    if company_entry and company_entry.get("career_site"):
        site = company_entry["career_site"]
        return {"label": site["label"], "url": site["url"], "source_type": "site_carrieres",
                "verified_at": site.get("verified_at", verified_at)}
    match = re.match(r"^(https://www\.welcometothejungle\.com/(?:fr|en)/companies/[^/]+)/jobs/", url)
    if match:
        return {"label": "Page entreprise sur Welcome to the Jungle", "url": match.group(1),
                "source_type": "site_carrieres", "verified_at": verified_at}
    return {"label": "Candidater via l'annonce", "url": url, "source_type": "annonce",
            "verified_at": verified_at}


def _company_location(offer: dict, region_labels: dict) -> tuple[str, str]:
    regions = offer.get("regions") or []
    country = region_labels.get(regions[0], "") if regions else ""
    city = (offer.get("location") or "").split(",")[0].strip()
    if normalize(city) == normalize(country):
        city = ""
    return country, city


def enrich_offers(offers: list[dict], *, descriptions: dict[str, str],
                  hints: dict[str, list[dict]], settings: dict | None = None,
                  api_key: str = "", cache_path: Path = CACHE_FILE,
                  region_labels: dict | None = None, now: datetime | None = None,
                  search=tavily_search, reader: PageReader | None = None,
                  priority_ids: set[str] | None = None) -> EnrichmentStats:
    """Ajoute ``recruiters``, ``recruiter_channel`` et ``recruiters_checked_at``
    aux offres (modifiées en place). Ne lève jamais d'exception."""
    settings = {**DEFAULT_SETTINGS, **(settings or {})}
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    verified_at = now.isoformat(timespec="seconds")
    region_labels = region_labels or {}
    stats = EnrichmentStats()
    stats.notes.append("LinkedIn non consulté (robots.txt : lecture automatique interdite).")
    try:
        cache = load_cache(cache_path)
        companies = cache.setdefault("companies", {})
        fresh_after = now - timedelta(days=settings["cache_days"])
        reader = reader or PageReader(delay_s=settings["page_delay_s"])

        # 1. Personnes citées dans l'annonce (descriptions lues pendant ce run).
        for offer in offers:
            stats.offers_seen += 1
            description = descriptions.get(offer["id"], "")
            own: list[dict] = []
            if description:
                own = people_from_description(description, offer.get("company", ""),
                                              offer.get("url", ""), verified_at)
            for hint in hints.get(offer["id"], []):
                if valid_full_name(hint["name"], offer.get("company", "")):
                    own.append(person(
                        name=hint["name"], title=hint.get("title", ""),
                        company=offer.get("company", ""), evidence_url=hint["evidence_url"],
                        source_type=hint.get("source_type", "annonce"),
                        verified_at=verified_at, confidence="high",
                        justification=hint["justification"]))
            if description or hints.get(offer["id"]):
                offer["offer_recruiters"] = own
                stats.people_from_offers += len(own)
                if description:
                    offer["recruiter_channel"] = offer_channel(offer, description, None,
                                                               verified_at)

        # 3. Recherche Web par entreprise (budget, cache).
        if api_key and settings["max_searches_per_run"] > 0:
            demand: dict[str, dict] = {}
            for offer in offers:
                key = f"{company_key(offer.get('company', ''))}|{'|'.join(offer.get('regions') or [])}"
                if not company_key(offer.get("company", "")):
                    continue
                item = demand.setdefault(key, {"offer": offer, "count": 0, "priority": 0})
                item["count"] += 1
                if priority_ids and offer["id"] in priority_ids:
                    item["priority"] += 1
            ordered = sorted(demand.items(), key=lambda kv: (-kv[1]["priority"], -kv[1]["count"]))
            for key, item in ordered:
                if stats.searches_used >= settings["max_searches_per_run"]:
                    break
                cached = companies.get(key)
                checked = _parse(cached.get("checked_at")) if cached else None
                if checked and checked >= fresh_after:
                    stats.cache_hits += 1
                    continue
                country, city = _company_location(item["offer"], region_labels)
                try:
                    companies[key] = search_company(
                        item["offer"].get("company", ""), country, city, api_key=api_key,
                        settings=settings, stats=stats, reader=reader, search=search, now=now)
                    stats.companies_searched += 1
                except Exception as exc:
                    stats.errors.append(f"{item['offer'].get('company', '')} : {type(exc).__name__}")
        elif not api_key:
            stats.notes.append("Recherche Web non configurée (secret TAVILY_API_KEY absent).")

        # Assemblage par offre : personnes de l'annonce puis de l'entreprise.
        for offer in offers:
            key = f"{company_key(offer.get('company', ''))}|{'|'.join(offer.get('regions') or [])}"
            company_entry = companies.get(key)
            people = list(offer.get("offer_recruiters", []))
            for found in (company_entry or {}).get("people", []):
                if found["id"] not in {p["id"] for p in people}:
                    people.append(found)
            order = {"high": 0, "medium": 1, "low": 2}
            people.sort(key=lambda p: order.get(p.get("confidence"), 3))
            offer["recruiters"] = people
            if "recruiter_channel" not in offer or (
                    company_entry and company_entry.get("career_site")
                    and offer["recruiter_channel"].get("label") == "Candidater via l'annonce"):
                offer["recruiter_channel"] = offer_channel(
                    offer, descriptions.get(offer["id"], ""), company_entry, verified_at)
            offer["recruiters_checked_at"] = (
                (company_entry or {}).get("checked_at") or offer.get("recruiters_checked_at")
                or verified_at)
            if people:
                stats.offers_with_people += 1
        save_cache(cache, cache_path)
    except Exception as exc:  # l'enrichissement ne bloque jamais la collecte
        stats.errors.append(f"enrichissement interrompu : {type(exc).__name__}: {exc}")
        print(f"[WARN] recruteurs : {type(exc).__name__}: {exc}", file=sys.stderr)
    return stats


def _parse(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
