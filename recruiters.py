"""Enrichissement « recruteurs » des offres déjà collectées.

Ne modifie jamais la recherche des offres. Pour chaque entreprise et pays :

1. personne citée dans l'annonce (description ou page d'annonce lue par le
   pipeline, créatrice de l'annonce déclarée par l'ATS de l'employeur) ;
2. LinkedIn : jamais consulté. Son robots.txt interdit toute lecture
   automatique (« User-agent: * / Disallow: / ») et ses pages exigent une
   connexion : on passe aux sources publiques ;
3. recherche Web ciblée (API Tavily, budget partagé calculé) : chaque page de
   résultat est réellement téléchargée et lue (robots.txt respecté) ; un
   extrait de moteur de recherche n'est jamais une preuve ;
4. site officiel Carrières (canal de repli quand aucune personne n'est
   vérifiée).

Extraction : données structurées (JSON-LD / microdonnées Person), blocs HTML
(cartes d'équipe, listes, tableaux, nom et poste sur deux lignes, poste avant
le nom), puis motifs en ligne. Chaque candidat écarté est tracé avec sa
raison. Aucun nom, titre, profil ou e-mail n'est inventé ni complété ; un
contact trouvé sur le Web est un contact de l'entreprise, jamais présenté
comme le recruteur attitré d'une offre.
"""

from __future__ import annotations

import calendar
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

try:                                    # dépendance de python-jobspy
    from bs4 import BeautifulSoup
except ImportError:                     # pragma: no cover - extraction en ligne seule
    BeautifulSoup = None

CACHE_FILE = Path("data/recruiters_cache.json")
USER_AGENT = "radar-stage/1.0 (+https://neyos10.github.io/radar-stage-france/)"
REQUEST_TIMEOUT = 15
TAVILY_URL = "https://api.tavily.com/search"
TAVILY_USAGE_URL = "https://api.tavily.com/usage"

# Tous les réglages au même endroit ; data/config.json → recruiter_search les
# remplace un à un.
DEFAULT_SETTINGS = {
    "enabled": True,
    # Budget Tavily partagé (compte gratuit : 1000 crédits/mois). Le nombre de
    # recherches par scan est calculé à partir de la consommation réelle du
    # compte (API /usage), en réservant la part des autres utilisateurs du
    # même compte (LinkedIn Posts 8 + Sites Maroc 5 crédits par passage).
    "tavily_monthly_credits": 1000,
    "tavily_reserve_credits": 50,
    "tavily_other_credits_per_run": 13,
    "runs_per_day": 2,
    "max_searches_per_run": 6,          # plafond dur
    "fallback_searches_per_run": 2,     # si la consommation n'est pas lisible
    "queries_per_company": 2,           # requêtes tournantes d'un passage à l'autre
    "max_pages_per_company": 6,
    "page_delay_s": 1.0,
    "ttl_found_days": 21,
    "ttl_empty_days": 5,
    "retry_hours": [12, 24, 48],
    "exclude_domains": [
        # illisibles : connexion exigée ou HTTP 403 mesurés
        "linkedin.com", "welcometothejungle.com", "rekrute.com", "indeed.com", "glassdoor.com",
        "glassdoor.fr",
        # courtiers en données personnelles : jamais une preuve
        "rocketreach.co", "recruitercontacts.com", "contactout.com", "signalhire.com",
        "lusha.com", "zoominfo.com", "apollo.io", "theorg.com", "aeroleads.com", "reveliolabs.com",
        # sans contenu exploitable (mesuré le 02/12/2026)
        "tavily.com", "ambitionbox.com",
    ],
}

CONFIDENCE_LABELS = {"high": "élevée", "medium": "moyenne", "low": "faible"}
STATUS_LABELS = {
    "pending": "Recherche en attente",
    "found": "Recruteur vérifié trouvé",
    "none": "Recherche effectuée sans contact vérifiable",
    "blocked": "Sources bloquées",
    "error": "Erreur de recherche",
}
COMPANY_ASSOCIATION = "Contact de l'entreprise ; rattachement à cette offre non confirmé"

# Domaines jamais téléchargés : connexion obligatoire, robots.txt fermé,
# ou courtiers en données personnelles.
BLOCKED_DOMAINS = ("linkedin.com", "facebook.com", "instagram.com", "twitter.com",
                   "x.com", "tiktok.com", "glassdoor.", "indeed.", "rocketreach.co",
                   "recruitercontacts.com", "contactout.com", "signalhire.com", "lusha.com",
                   "zoominfo.com", "apollo.io", "theorg.com", "aeroleads.com", "reveliolabs.com")

_UPPER = "A-ZÀÂÄÇÉÈÊËÎÏÔÖÙÛÜŸ"
_LOWER = "a-zàâäçéèêëîïôöùûüÿñ"
_TOKEN = rf"[{_UPPER}][{_LOWER}]+(?:[-'’][{_UPPER}]?[{_LOWER}]+)?"
_SURNAME = rf"(?:{_TOKEN}|[{_UPPER}]{{2,}}(?:-[{_UPPER}]{{2,}})?)"
_PARTICLES = "de|du|des|el|al|ben|ait|van|von|da|di|le|la|bel|bou"
NAME = rf"(?P<name>{_TOKEN}(?:[ \t]+(?:(?:{_PARTICLES})[ \t]+)?{_SURNAME}){{1,2}})"
FULL_NAME_RE = re.compile(rf"^(?:(?:M\.|Mme|Mr\.?|Mrs\.?|Ms\.?|Dr\.?)\s+)?{NAME}$")

RECRUITING_TERMS = (
    r"talent acquisition(?: (?:specialist|partner|manager|lead|officer|consultant))?",
    r"campus (?:recruiter|manager|relations|recruitment)", r"relations? (?:[eé]coles|universit[eé]s?)",
    r"relations entreprises?[- ][eé]coles", r"university relations", r"early careers?",
    r"graduate recruit(?:er|ment)", r"charg[ée]e?s? (?:de|du) recrutements?", r"responsable (?:du |des )?recrutements?",
    r"recruteuse", r"recruteur", r"recruiter", r"recruitment (?:manager|partner|lead|officer|specialist)",
    r"talent partner", r"sourcing (?:specialist|manager)", r"talent sourcer",
)
HR_TERMS = (
    r"people partner", r"hr business partner", r"hrbp", r"responsable (?:des )?ressources humaines",
    r"directeur des ressources humaines", r"directrice des ressources humaines", r"\bdrh\b",
    r"human resources(?: manager| business partner| director)?", r"ressources humaines",
    r"(?:charg[ée]e?|responsable|gestionnaire|directeur|directrice) rh", r"\brh\b", r"\bhr\b(?: manager| partner| director)?",
    r"people (?:&|and) culture", r"talent manager", r"marque employeur", r"employer branding",
)
DATA_MANAGER_TERMS = (
    r"data engineering manager", r"head of data", r"responsable data", r"chief data officer",
    r"directeur data", r"directrice data", r"data(?: & | and | )analytics manager",
    r"lead data engineer", r"data manager", r"head of analytics", r"responsable bi",
)
_RECRUITING_RE = re.compile(r"(?i)\b(?:" + "|".join(RECRUITING_TERMS) + r")\b")
_HR_RE = re.compile(r"(?i)(?:" + "|".join(HR_TERMS) + r")")
_DATA_MANAGER_RE = re.compile(r"(?i)\b(?:" + "|".join(DATA_MANAGER_TERMS) + r")\b")
_TITLE_TERMS = "|".join(RECRUITING_TERMS + HR_TERMS + DATA_MANAGER_TERMS)

# « Prénom Nom, Talent Acquisition Manager » / « Prénom Nom – Chargée de recrutement »
PERSON_TITLE_RE = re.compile(
    r"(?<![\w'’])" + NAME + r"[ \t]*(?:,|–|—|-|\||:|\()[ \t]*(?P<title>(?i:[^,.;|\n()<>]{0,50}?(?:"
    + _TITLE_TERMS + r")[^,.;|\n()<>]{0,45}))", re.M)
# « Chargée de recrutement : Prénom Nom » (poste avant le nom)
TITLE_PERSON_RE = re.compile(
    r"(?P<title>(?i:(?:" + "|".join(RECRUITING_TERMS + HR_TERMS) + r")[^,.;:|\n()<>]{0,40}))"
    r"[ \t]*(?:,|:|–|—|-)[ \t]*(?:(?:M\.|Mme|Madame|Monsieur)[ \t]+)?" + NAME + r"(?![\w'’])", re.M)
# « Contact : Prénom Nom » / « Votre interlocutrice : Mme Prénom Nom »
CONTACT_RE = re.compile(
    r"\b(?P<role>(?i:contact(?: RH)?|interlocut(?:eur|rice)|recruteu(?:r|se)|recruiter|"
    r"charg[ée]e? de recrutement|talent acquisition(?: specialist| partner)?|"
    r"hiring manager|responsable (?:du )?recrutement|personne à contacter))"
    r"[ \t]*(?i:RH[ \t]*)?[:\-–][ \t]*(?:(?i:M\.|Mme|Mr\.?|Mrs\.?|Ms\.?|Madame|Monsieur)[ \t]*)?" + NAME,
    re.M)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
OTHER_ORG_RE = re.compile(r"(?i)\b(?:chez|at|@|pour|for)\s+(?P<org>[A-ZÀ-Ý0-9][\w&.'’-]*(?:\s+[A-ZÀ-Ý0-9][\w&.'’-]*){0,3})")

NAME_STOPWORDS = {
    "talent", "acquisition", "ressources", "humaines", "human", "resources", "data", "manager",
    "recrutement", "stage", "stages", "campus", "groupe", "group", "maroc", "morocco", "france",
    "paris", "casablanca", "rabat", "tanger", "lyon", "marrakech", "candidature", "candidatures",
    "contact", "contactez", "offre", "offres", "emploi", "emplois", "engineering", "business",
    "partner", "head", "chief", "officer", "team", "equipe", "service", "services", "direction",
    "department", "departement", "intelligence", "artificielle", "analytics", "digital", "nous",
    "vous", "notre", "votre", "nos", "vos", "postuler", "careers", "carrieres", "carriere",
    "recruiter", "recruitment", "linkedin", "email", "mail", "telephone", "people", "lead",
    "senior", "junior", "specialist", "responsable", "directeur", "directrice", "charge",
    "chargee", "bac", "libre", "job", "jobs", "description", "recherche", "rapide", "rechercher",
    "concours", "entreprise", "entreprises", "solutions", "technologies", "technology", "accueil",
    "plus", "voir", "lire", "suite", "article", "articles", "actualite", "actualites", "news",
    "home", "menu", "page", "acces", "rejoindre", "join", "us", "our", "the", "and", "et",
    "about", "decouvrez", "trouver", "apply", "mentions", "legales", "politique", "cookies",
    "donnees", "personnelles", "privacy", "terms", "conditions", "newsletter", "inscription",
    "connexion", "login", "sign", "compte", "tous", "toutes", "nouveau", "nouvelle", "dernieres",
    "derniers", "publie", "publiee", "date", "lieu", "ville", "pays", "region", "type", "contrat",
    "cdi", "cdd", "alternance", "temps", "plein", "partiel", "salaire", "experience", "niveau",
    "formation", "diplome", "competences", "profil", "missions", "avantages", "poste",
    "intitule", "reference", "secteur", "activite", "taille", "site", "web", "facebook",
    "twitter", "instagram", "youtube", "partager", "share", "imprimer", "retour", "suivant",
    "precedent", "chez", "rencontre", "rencontrez", "forum", "salon", "evenement", "events",
    "online", "global", "international", "national", "europe", "afrique", "africa", "north",
    "south", "nord", "sud", "east", "west", "ouest", "est", "centre", "center", "consulting",
    "conseil", "bank", "banque", "assurance", "insurance", "school", "ecole", "universite",
    "university", "institut", "institute", "monsieur", "madame", "mme", "mr", "dr", "projet",
    "projets", "programme", "program", "graduate", "internship", "intern", "stagiaire",
    "stagiaires", "pfe", "recrute", "recrutent", "hiring", "process", "processus", "entretien",
    "interview", "conseils", "guide", "avis", "salaires", "benefits", "pay", "faq", "blog",
}
_PARTICLE_SET = set(_PARTICLES.split("|"))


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


def name_rejection(name: str, company: str = "") -> str:
    """Raison du rejet d'un nom candidat, ou « » s'il est complet et plausible."""
    tokens = [t for t in re.split(r"\s+", name.strip()) if t]
    core = [t for t in tokens if t.lower() not in _PARTICLE_SET]
    if len(core) < 2:
        return "nom incomplet (un seul mot)"
    if len(tokens) > 4 or len(name) > 40:
        return "trop long pour un nom de personne"
    company_tokens = set(company_key(company).split())
    for token in core:
        bare = normalize(token)
        if len(bare.replace(" ", "")) < 2 or token.endswith("."):
            return "nom partiel (initiale)"
        if any(ch.isdigit() for ch in token):
            return "contient des chiffres"
        if bare in NAME_STOPWORDS:
            return f"mot courant pris pour un nom (« {token} »)"
        if bare in company_tokens:
            return "reprend le nom de l'entreprise"
    return ""


def valid_full_name(name: str, company: str = "") -> bool:
    """Prénom + nom complets, sans initiale, ni mot de fonction, ni entreprise."""
    return not name_rejection(name, company)


def html_to_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", page or "")
    page = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article|header|footer|td|dd|dt)>", "\n", page)
    text = html.unescape(re.sub(r"<[^>]+>", " ", page))
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def classify_title(title: str) -> str | None:
    if _RECRUITING_RE.search(title or ""):
        return "recruiting"
    if _HR_RE.search(title or ""):
        return "hr"
    if _DATA_MANAGER_RE.search(title or ""):
        return "data_manager"
    return None


@dataclass
class EnrichmentStats:
    offers_seen: int = 0
    offers_with_people: int = 0
    people_from_offers: int = 0
    companies_searched: int = 0
    companies_pending: int = 0
    searches_used: int = 0
    searches_allowed: int = 0
    budget_detail: str = ""
    pages_read: int = 0
    pages_blocked: int = 0
    pages_skipped_robots: int = 0
    candidates_rejected: int = 0
    contacts_found: int = 0
    cache_hits: int = 0
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    traces: list[dict] = field(default_factory=list)


def person(*, name: str, title: str, company: str, evidence_url: str, source_type: str,
           verified_at: str, confidence: str, justification: str,
           profile_url: str = "", excerpt: str = "", entity: str = "",
           association: str = "offre") -> dict:
    return {
        "id": recruiter_id(company, name, profile_url),
        "name": name,
        "title": title,
        "company": company,
        "entity": entity,
        "profile_url": profile_url,
        "evidence_url": evidence_url,
        "excerpt": excerpt[:240],
        "source_type": source_type,
        "verified_at": verified_at,
        "confidence": confidence,
        "justification": justification,
        "association": association,
    }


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
            excerpt=match.group(0).strip(),
        ))
    for regex in (PERSON_TITLE_RE, TITLE_PERSON_RE):
        for match in regex.finditer(text):
            name = " ".join(match.group("name").split())
            title = " ".join(match.group("title").split()).strip(" -–—:")
            if not valid_full_name(name, company) or classify_title(title) is None:
                continue
            people[normalize(name)] = person(
                name=name, title=title, company=company, evidence_url=offer_url,
                source_type="annonce", verified_at=verified_at, confidence="high",
                justification="Nommée avec sa fonction dans le texte de l'annonce.",
                excerpt=match.group(0).strip(),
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


# ------------------------------------------------------------------
# 3. Lecture des pages : extraction structurée
# ------------------------------------------------------------------

COUNTRY_WORDS = {
    "maroc": ("maroc", "morocco", "casablanca", "rabat", "tanger", "marrakech", "fes", "agadir"),
    "france": ("france", "paris", "lyon", "toulouse", "nantes", "lille", "bordeaux", "marseille"),
}


def _country_of(text: str) -> str:
    folded = normalize(text)
    for country, words in COUNTRY_WORDS.items():
        if any(f" {w} " in f" {folded} " for w in words):
            return country
    return ""


def _profile_link(element, page_url: str, name: str) -> str:
    if element is None:
        return ""
    for anchor in element.find_all("a", href=True):
        href = urljoin(page_url, anchor["href"])
        label = normalize(anchor.get_text(" ", strip=True))
        if re.search(r"linkedin\.com/in/|/team/|/equipe/|/people/|/profil", href, re.I) and (
                not label or normalize(name) in label or label in {"linkedin", "profil", "profile"}):
            return href
    return ""


def _structured_people(page: str) -> list[tuple[str, str, str, str]]:
    """(nom, poste, organisation, lien) des données structurées Person."""
    found = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
                continue
            if not isinstance(item, dict):
                continue
            stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
            if item.get("@type") == "Person" and item.get("name") and item.get("jobTitle"):
                org = item.get("worksFor") or {}
                org_name = org.get("name", "") if isinstance(org, dict) else str(org)
                link = item.get("url") or (item.get("sameAs") if isinstance(item.get("sameAs"), str) else "")
                found.append((str(item["name"]), str(item["jobTitle"]), org_name, link or ""))
    if BeautifulSoup is not None:
        soup = BeautifulSoup(page, "html.parser")
        for node in soup.select('[itemtype*="schema.org/Person"]'):
            name = node.select_one('[itemprop="name"]')
            title = node.select_one('[itemprop="jobTitle"]')
            if name and title:
                link = node.select_one('[itemprop="url"], [itemprop="sameAs"]')
                found.append((name.get_text(" ", strip=True), title.get_text(" ", strip=True), "",
                              link.get("href", "") if link else ""))
    return found


def _block_candidates(page: str, page_url: str) -> list[dict]:
    """Cartes, listes, tableaux : un seul nom + une fonction dans le même bloc."""
    if BeautifulSoup is None:
        return []
    soup = BeautifulSoup(page, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "form"]):
        tag.decompose()
    elements = soup.find_all(["li", "article", "tr", "figure", "section", "div", "p", "td",
                              "dd", "blockquote", "span"])
    depth = {id(el): len(list(el.parents)) for el in elements}
    consumed: set[int] = set()
    candidates = []
    for element in sorted(elements, key=lambda el: -depth[id(el)]):
        if id(element) in consumed:
            continue
        lines = [" ".join(s.split()) for s in element.stripped_strings]
        lines = [line for line in lines if line]
        if not 2 <= len(lines) <= 8 or sum(len(line) for line in lines) > 420:
            continue
        # Une ligne qui porte une fonction n'est jamais un nom (« Talent
        # Acquisition Partner » a la forme de trois mots capitalisés).
        names = list(dict.fromkeys(
            m.group("name") for line in lines for m in [FULL_NAME_RE.match(line)]
            if m and classify_title(line) is None))
        roles = [line for line in lines if len(line) <= 110 and classify_title(line)]
        if not names or not roles:
            continue
        excerpt = " · ".join(lines)[:240]
        if len(names) > 1:
            candidates.append({"name": " / ".join(names), "title": roles[0], "excerpt": excerpt,
                               "profile_url": "", "ambiguous": True, "how": "bloc HTML"})
        else:
            candidates.append({"name": names[0], "title": roles[0], "excerpt": excerpt,
                               "profile_url": _profile_link(element, page_url, names[0]),
                               "ambiguous": False, "how": "bloc HTML"})
        consumed.add(id(element))
        consumed.update(id(parent) for parent in element.parents)
    return candidates


def _inline_candidates(text: str) -> list[dict]:
    found = []
    for regex, how in ((PERSON_TITLE_RE, "nom puis poste"), (TITLE_PERSON_RE, "poste puis nom")):
        for match in regex.finditer(text):
            found.append({"name": " ".join(match.group("name").split()),
                          "title": " ".join(match.group("title").split()).strip(" -–—:"),
                          "excerpt": match.group(0).strip()[:240], "profile_url": "",
                          "ambiguous": False, "how": how})
    return found


def extract_people(page_html: str, page_url: str, company: str, verified_at: str,
                   country: str = "", official: bool = False) -> tuple[list[dict], list[dict]]:
    """(contacts retenus, candidats rejetés avec raison) d'une page lue."""
    text = html_to_text(page_html)
    page_norm = f" {normalize(text)} "
    key = company_key(company)
    accepted: dict[str, dict] = {}
    rejected: list[dict] = []
    raw = [{"name": n, "title": t, "excerpt": f"{n} — {t}", "profile_url": link, "ambiguous": False,
            "how": "données structurées", "org": org} for n, t, org, link in _structured_people(page_html)]
    raw += _block_candidates(page_html, page_url) + _inline_candidates(text)
    # Lien de profil dont le texte est exactement le nom de la personne.
    named_links = {
        normalize(html_to_text(label)): urljoin(page_url, href)
        for href, label in re.findall(
            r"""<a[^>]+href=["'](https?://[^"']*(?:linkedin\.com/in/|/team/|/equipe/|/people/)[^"']*)["'][^>]*>(.*?)</a>""",
            page_html or "", re.I | re.S)
    }
    for candidate in raw:
        if not candidate.get("profile_url"):
            candidate["profile_url"] = named_links.get(normalize(candidate["name"]), "")

    def reject(candidate, reason):
        rejected.append({"name": candidate["name"], "title": candidate.get("title", ""),
                         "reason": reason, "url": page_url, "how": candidate["how"]})

    for candidate in raw:
        name, title = candidate["name"].strip(), candidate.get("title", "").strip()
        if candidate.get("ambiguous"):
            reject(candidate, "plusieurs personnes dans le même bloc : poste non attribuable")
            continue
        reason = name_rejection(name, company)
        if reason:
            reject(candidate, reason)
            continue
        kind = classify_title(title)
        if kind is None:
            reject(candidate, "aucune fonction RH, recrutement ou data")
            continue
        if not key or f" {key} " not in page_norm:
            reject(candidate, "entreprise absente de la page")
            continue
        org = candidate.get("org") or ""
        other = OTHER_ORG_RE.search(title)
        org_text = org or (other.group("org") if other else "")
        if org_text and key not in normalize(org_text) and normalize(org_text) not in key:
            reject(candidate, f"rattachée à une autre organisation (« {org_text} »)")
            continue
        window = candidate["excerpt"]
        declared = bool(org and (key in normalize(org) or normalize(org) in key))
        if not official and not declared and key not in normalize(f"{window} {title}"):
            position = page_norm.find(normalize(name))
            nearby = page_norm[max(0, position - 400): position + 400] if position >= 0 else ""
            if f" {key} " not in f" {nearby} ":
                reject(candidate, "entreprise non associée à la personne dans la page")
                continue
        entity = _country_of(f"{window} {title}") or _country_of(text[:4000])
        if kind == "recruiting":
            confidence = "high" if (official or (country and entity == country)) else "medium"
            justification = ("Recrutement de l'entité confirmé par une page officielle."
                             if official else "Fonction recrutement pour cette entreprise"
                             + (" et ce pays." if confidence == "high" else "."))
        elif kind == "hr":
            confidence = "medium"
            justification = "Fonction RH de l'entreprise, sans lien confirmé avec les stages."
        else:
            confidence = "low"
            justification = "Manager data de l'entreprise, fonction RH non confirmée."
        found = person(
            name=name, title=title, company=company, profile_url=candidate.get("profile_url", ""),
            evidence_url=page_url, source_type="site_officiel" if official else "web",
            verified_at=verified_at, confidence=confidence,
            justification=justification, excerpt=candidate["excerpt"],
            entity=entity, association="entreprise")
        previous = accepted.get(normalize(name))
        order = {"high": 0, "medium": 1, "low": 2}
        if previous is None or order[confidence] < order[previous["confidence"]]:
            accepted[normalize(name)] = found
    return list(accepted.values()), rejected


def people_from_page(page_html: str, page_url: str, company: str, verified_at: str) -> list[dict]:
    """Compatibilité : contacts retenus seulement."""
    return extract_people(page_html, page_url, company, verified_at)[0]


# ------------------------------------------------------------------
# Recherche Web, budget, lecture polie
# ------------------------------------------------------------------

QUERY_TEMPLATES = (
    "{company} recrutement stage {country}",
    "{company} talent acquisition {country}",
    "{company} campus recruiter",
    "{company} recrutement data",
    "{company} responsable recrutement",
    "{company} data engineering manager {country}",
)


def search_queries(company: str, country: str, city: str = "") -> list[str]:
    return [" ".join(t.format(company=company, country=country).split()) for t in QUERY_TEMPLATES]


def tavily_search(api_key: str, query: str, session=None, exclude_domains=None) -> list[dict]:
    session = session or requests
    payload = {"api_key": api_key, "query": query, "search_depth": "basic", "max_results": 8}
    if exclude_domains:
        payload["exclude_domains"] = list(exclude_domains)
    resp = session.post(TAVILY_URL, json=payload, timeout=30)
    resp.raise_for_status()
    return [{"url": item.get("url", ""), "title": item.get("title", "")}
            for item in resp.json().get("results", []) if item.get("url")]


def tavily_usage(api_key: str, session=None) -> dict | None:
    try:
        resp = (session or requests).get(TAVILY_USAGE_URL, headers={"Authorization": f"Bearer {api_key}"},
                                          timeout=20)
        resp.raise_for_status()
        account = resp.json().get("account") or {}
        return {"used": int(account.get("plan_usage") or 0), "limit": int(account.get("plan_limit") or 0)}
    except Exception:
        return None


def searches_budget(settings: dict, usage: dict | None, now: datetime) -> tuple[int, str]:
    """Recherches autorisées ce scan, d'après la consommation réelle du compte
    Tavily partagé (LinkedIn Posts et Sites Maroc compris)."""
    cap = int(settings["max_searches_per_run"])
    if usage is None:
        allowed = min(cap, int(settings["fallback_searches_per_run"]))
        return allowed, f"consommation Tavily illisible : {allowed} recherches (valeur de repli)"
    limit = usage["limit"] or int(settings["tavily_monthly_credits"])
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1
    runs_left = max(1, days_left * int(settings["runs_per_day"]))
    other = int(settings["tavily_other_credits_per_run"]) * runs_left
    available = limit - usage["used"] - int(settings["tavily_reserve_credits"]) - other
    allowed = max(0, min(cap, available // runs_left))
    return allowed, (f"{usage['used']}/{limit} crédits utilisés ce mois ; {runs_left} passages restants × "
                     f"{settings['tavily_other_credits_per_run']} pour les autres sources ; réserve "
                     f"{settings['tavily_reserve_credits']} → {allowed} recherches ce scan")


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

    def fetch(self, url: str) -> tuple[str, str | None]:
        """(statut lisible, HTML ou None) : « ok », « HTTP 403 », « robots »…"""
        if not self.allowed(url):
            return "refusée (robots.txt ou domaine exclu)", None
        wait = self.delay_s - (time.monotonic() - self._last)
        if self._last and wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()
        try:
            resp = self.session.get(url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
        except requests.Timeout:
            return "délai dépassé", None
        except requests.RequestException as exc:
            return f"erreur réseau ({type(exc).__name__})", None
        if resp.status_code != 200:
            return f"HTTP {resp.status_code}", None
        content_type = resp.headers.get("Content-Type", "") if hasattr(resp, "headers") else ""
        if content_type and "html" not in content_type and "text" not in content_type:
            return "pas une page HTML", None
        return "ok", resp.text

    def read(self, url: str) -> str | None:
        status, page = self.fetch(url)
        if status.startswith("HTTP") or status.startswith("erreur") or status == "délai dépassé":
            raise RuntimeError(status)
        return page


CAREER_PATH_RE = re.compile(r"(career|carriere|carrière|jobs|emploi|recrutement|join|talent|rejoindre)", re.I)


def _on_company_domain(url: str, company: str) -> bool:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    tokens = [t for t in company_key(company).split() if len(t) >= 3]
    host_root = host.split(".")[0] if host else ""
    return bool(host and (any(t in host for t in tokens)
                          or (host_root and host_root in company_key(company).replace(" ", ""))))


def is_official_career_url(url: str, company: str) -> bool:
    return _on_company_domain(url, company) and bool(CAREER_PATH_RE.search(url))


def search_company(company: str, country: str, city: str, *, api_key: str,
                   settings: dict, stats: EnrichmentStats, reader: PageReader,
                   search=tavily_search, now: datetime, previous: dict | None = None,
                   searches_allowed: int | None = None) -> dict:
    """Recherche d'une entreprise ; renvoie l'entrée de cache avec sa trace."""
    previous = previous or {}
    verified_at = now.isoformat(timespec="seconds")
    allowed = settings["max_searches_per_run"] if searches_allowed is None else searches_allowed
    templates = search_queries(company, country, city)
    start = int(previous.get("query_index", 0)) % len(templates)
    queries = [templates[(start + i) % len(templates)] for i in range(settings["queries_per_company"])]
    trace = {"company": company, "country": country, "queries": [], "pages": [],
             "accepted": [], "rejected": []}
    people: list[dict] = []
    career_site = previous.get("career_site")
    pages_ok = pages_blocked = searches_ok = 0
    seen_urls: set[str] = set()
    for query in queries:
        if stats.searches_used >= allowed:
            trace["queries"].append({"query": query, "status": "non lancée (budget du scan atteint)"})
            continue
        stats.searches_used += 1
        try:
            results = search(api_key, query, exclude_domains=settings.get("exclude_domains"))
            searches_ok += 1
            trace["queries"].append({"query": query, "status": f"{len(results)} résultats"})
        except TypeError:
            results = search(api_key, query)       # moteur de test sans exclude_domains
            searches_ok += 1
            trace["queries"].append({"query": query, "status": f"{len(results)} résultats"})
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            label = f"HTTP {code}" if code else type(exc).__name__
            trace["queries"].append({"query": query, "status": f"échec ({label})"})
            stats.errors.append(f"recherche « {query} » : {label}")
            continue
        for result in results:
            url = result["url"]
            if url in seen_urls:
                continue
            seen_urls.add(url)
            if len([p for p in trace["pages"] if p["status"] == "ok"]) >= settings["max_pages_per_company"]:
                trace["pages"].append({"url": url, "status": "non lue (plafond de pages)"})
                continue
            status, page = reader.fetch(url)
            trace["pages"].append({"url": url, "status": status})
            if page is None:
                if status.startswith("refusée"):
                    stats.pages_skipped_robots += 1
                else:
                    pages_blocked += 1
                    stats.pages_blocked += 1
                continue
            pages_ok += 1
            stats.pages_read += 1
            official = _on_company_domain(url, company)
            if career_site is None and is_official_career_url(url, company) \
                    and company_key(company) in normalize(html_to_text(page)):
                career_site = {"label": "Site Carrières officiel", "url": url, "verified_at": verified_at}
            accepted, rejected = extract_people(page, url, company, verified_at,
                                                country=normalize(country), official=official)
            trace["rejected"].extend(rejected)
            stats.candidates_rejected += len(rejected)
            for found in accepted:
                if found["id"] not in {p["id"] for p in people}:
                    people.append(found)
                    trace["accepted"].append({"name": found["name"], "title": found["title"],
                                              "url": url, "confidence": found["confidence"],
                                              "excerpt": found["excerpt"]})
    attempts = int(previous.get("attempts", 0)) + 1
    retry = settings["retry_hours"]
    entry = {
        "company": company, "country": country,
        "last_attempt_at": verified_at,
        "query_index": (start + len(queries)) % len(templates),
        "queries": queries, "career_site": career_site,
        "linkedin": "non consulté : robots.txt LinkedIn interdit la lecture automatique",
        "trace": trace,
    }
    if searches_ok == 0:
        # Erreur technique : jamais un résultat négatif ; derniers contacts gardés.
        entry.update(status="error", attempts=attempts, people=previous.get("people", []),
                     checked_at=previous.get("checked_at", ""),
                     next_check_at=(now + timedelta(hours=retry[min(attempts, len(retry)) - 1])).isoformat(timespec="seconds"))
    elif pages_ok == 0 and pages_blocked + stats.pages_skipped_robots > 0 and not people:
        entry.update(status="blocked", attempts=attempts, people=previous.get("people", []),
                     checked_at=previous.get("checked_at", ""),
                     next_check_at=(now + timedelta(hours=retry[min(attempts, len(retry)) - 1])).isoformat(timespec="seconds"))
    elif people:
        entry.update(status="found", attempts=0, people=people, checked_at=verified_at,
                     next_check_at=(now + timedelta(days=settings["ttl_found_days"])).isoformat(timespec="seconds"))
    else:
        entry.update(status="empty", attempts=0, people=previous.get("people", []) if previous.get("status") == "found" else [],
                     checked_at=verified_at,
                     next_check_at=(now + timedelta(days=settings["ttl_empty_days"])).isoformat(timespec="seconds"))
    stats.traces.append(trace)
    return entry


# ------------------------------------------------------------------
# Orchestration
# ------------------------------------------------------------------

def load_cache(path: Path | None = None) -> dict:
    try:
        data = json.loads(Path(path or CACHE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cache(cache: dict, path: Path | None = None) -> None:
    path = Path(path or CACHE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    slim = json.loads(json.dumps(cache))
    for entry in slim.get("companies", {}).values():
        trace = entry.get("trace") or {}
        trace["rejected"] = trace.get("rejected", [])[:20]   # cache compact
    path.write_text(json.dumps(slim, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def migrate_entry(entry: dict, settings: dict) -> dict:
    """Entrées d'avant les statuts : vide → revérifiée après ttl_empty_days."""
    if "status" in entry:
        return entry
    checked = _parse(entry.get("checked_at")) or datetime(1970, 1, 1, tzinfo=timezone.utc)
    status = "found" if entry.get("people") else "empty"
    ttl = timedelta(days=settings["ttl_found_days"] if status == "found" else settings["ttl_empty_days"])
    return {**entry, "status": status, "attempts": 0, "last_attempt_at": entry.get("checked_at", ""),
            "next_check_at": (checked + ttl).isoformat(timespec="seconds")}


def manual_linkedin_searches(company: str, country: str) -> list[dict]:
    """Liens de recherche LinkedIn ouverts par l'utilisateur lui-même, connecté
    dans son navigateur : le radar ne lit jamais LinkedIn."""
    from urllib.parse import quote
    out = []
    for label, words in (("Talent Acquisition", f"{company} talent acquisition {country}"),
                         ("Recrutement stages", f"{company} recrutement stage {country}")):
        out.append({"label": label, "url": "https://www.linkedin.com/search/results/people/?keywords="
                    + quote(" ".join(words.split()))})
    return out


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


def _offer_company_key(offer: dict) -> str:
    return f"{company_key(offer.get('company', ''))}|{'|'.join(offer.get('regions') or [])}"


def enrich_offers(offers: list[dict], *, descriptions: dict[str, str],
                  hints: dict[str, list[dict]], settings: dict | None = None,
                  api_key: str = "", cache_path: Path | None = None,
                  region_labels: dict | None = None, now: datetime | None = None,
                  search=tavily_search, reader: PageReader | None = None,
                  priority_ids: set[str] | None = None,
                  searches_allowed: int | None = None, budget_detail: str = "") -> EnrichmentStats:
    """Ajoute ``recruiters``, ``recruiter_status``, ``recruiter_channel`` aux
    offres (modifiées en place). Ne lève jamais d'exception."""
    settings = {**DEFAULT_SETTINGS, **(settings or {})}
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    verified_at = now.isoformat(timespec="seconds")
    region_labels = region_labels or {}
    stats = EnrichmentStats()
    stats.notes.append("LinkedIn non consulté (robots.txt : lecture automatique interdite).")
    allowed = settings["max_searches_per_run"] if searches_allowed is None else searches_allowed
    stats.searches_allowed = allowed
    stats.budget_detail = budget_detail
    try:
        cache = load_cache(cache_path)
        companies = {k: migrate_entry(v, settings) for k, v in cache.get("companies", {}).items()}
        cache["companies"] = companies
        reader = reader or PageReader(delay_s=settings["page_delay_s"])

        # 1. Personnes citées dans l'annonce (textes lus pendant ce run).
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
                        verified_at=verified_at,
                        # Auteur d'annonce ≠ recruteur : rôle exact conservé.
                        confidence=hint.get("confidence", "medium"),
                        justification=hint["justification"],
                        association=hint.get("association", "auteur")))
            if description or hints.get(offer["id"]):
                offer["offer_recruiters"] = own
                stats.people_from_offers += len(own)
                if description:
                    offer["recruiter_channel"] = offer_channel(offer, description, None, verified_at)

        # 3. File d'attente des entreprises : meilleures offres d'abord, puis
        # rotation (jamais recherchées, puis échues).
        demand: dict[str, dict] = {}
        for offer in offers:
            if not company_key(offer.get("company", "")):
                continue
            key = _offer_company_key(offer)
            item = demand.setdefault(key, {"offer": offer, "count": 0, "best": 0, "new": 0})
            item["count"] += 1
            item["best"] = max(item["best"], int((offer.get("match") or {}).get("score", 0)))
            if priority_ids and offer["id"] in priority_ids:
                item["new"] += 1

        def due(key: str) -> bool:
            entry = companies.get(key)
            nxt = _parse(entry.get("next_check_at")) if entry else None
            return entry is None or nxt is None or nxt <= now

        queue = sorted((k for k in demand if due(k)),
                       key=lambda k: (-demand[k]["best"], k in companies, -demand[k]["new"], -demand[k]["count"]))
        stats.cache_hits = sum(1 for k in demand if not due(k))
        if not settings.get("enabled", True):
            stats.notes.append("Recherche Web désactivée (config).")
        elif not api_key:
            stats.notes.append("Recherche Web non configurée (secret TAVILY_API_KEY absent).")
        else:
            for key in queue:
                if stats.searches_used >= allowed:
                    break
                country, city = _company_location(demand[key]["offer"], region_labels)
                try:
                    companies[key] = search_company(
                        demand[key]["offer"].get("company", ""), country, city, api_key=api_key,
                        settings=settings, stats=stats, reader=reader, search=search, now=now,
                        previous=companies.get(key), searches_allowed=allowed)
                    stats.companies_searched += 1
                except Exception as exc:
                    stats.errors.append(f"{demand[key]['offer'].get('company', '')} : {type(exc).__name__}")
        stats.companies_pending = sum(1 for k in demand if k not in companies or companies[k].get("status") is None)

        # Assemblage par offre : personnes de l'annonce puis de l'entreprise.
        order = {"high": 0, "medium": 1, "low": 2}
        for offer in offers:
            key = _offer_company_key(offer)
            entry = companies.get(key)
            people = list(offer.get("offer_recruiters", []))
            for found in (entry or {}).get("people", []):
                if found["id"] not in {p["id"] for p in people}:
                    people.append({**found, "association": "entreprise"})
            people.sort(key=lambda p: (0 if p.get("association", "offre") == "offre" else 1,
                                       order.get(p.get("confidence"), 3)))
            offer["recruiters"] = people
            if people:
                status = "found"
            elif entry is None:
                status = "pending"
            else:
                status = {"found": "found", "empty": "none", "blocked": "blocked",
                          "error": "error"}.get(entry.get("status"), "pending")
                if status == "found":
                    status = "none"
            offer["recruiter_status"] = status
            offer["recruiter_status_label"] = STATUS_LABELS[status]
            country, _city = _company_location(offer, region_labels)
            offer["recruiter_manual_searches"] = manual_linkedin_searches(offer.get("company", ""), country)
            # Date de vérification seulement si une vérification a eu lieu.
            checked = (entry or {}).get("checked_at", "")
            if offer.get("offer_recruiters"):
                checked = checked or verified_at
            offer["recruiters_checked_at"] = checked
            offer["recruiter_last_attempt_at"] = (entry or {}).get("last_attempt_at", "")
            offer["recruiter_next_check_at"] = (entry or {}).get("next_check_at", "")
            if "recruiter_channel" not in offer or (
                    entry and entry.get("career_site")
                    and offer["recruiter_channel"].get("label") == "Candidater via l'annonce"):
                offer["recruiter_channel"] = offer_channel(
                    offer, descriptions.get(offer["id"], ""), entry, verified_at)
            if people:
                stats.offers_with_people += 1
        stats.contacts_found = sum(len(e.get("people", [])) for e in companies.values()) \
            + sum(len(o.get("offer_recruiters", [])) for o in offers)
        cache["updated_at"] = verified_at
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


def _main(argv: list[str]) -> int:
    """Trace réelle : python recruiters.py "Entreprise" "Pays" [ville]."""
    import os
    if len(argv) < 2:
        print("usage : python recruiters.py \"Entreprise\" \"Pays\" [ville]", file=sys.stderr)
        return 2
    api_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not api_key:
        print("TAVILY_API_KEY absent", file=sys.stderr)
        return 2
    settings = {**DEFAULT_SETTINGS}
    stats = EnrichmentStats()
    entry = search_company(argv[0], argv[1], argv[2] if len(argv) > 2 else "", api_key=api_key,
                           settings=settings, stats=stats, reader=PageReader(delay_s=1.0),
                           now=datetime.now(timezone.utc))
    print(json.dumps({"status": entry["status"], "trace": entry["trace"]}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
