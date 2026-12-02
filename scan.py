#!/usr/bin/env python3
"""
Radar Stage France — agrégateur multi-sources, multi-domaines et multi-régions.

Usage actuel (branche perso-data-france-maroc) : domaine data_ia seul, régions
France et Maroc. Les autres domaines/régions restent dans les catalogues JSON
avec ``enabled: false`` ; la version multi-domaine est le tag v-multi-domaine.

Sources :
  1. LinkedIn (offres publiques, sans compte)   — via JobSpy
  2. Indeed (régions configurées)                — via JobSpy
  3. APEC France (recherche publique de stages)  — sans compte
  4. Adzuna France (agrégateur officiel)         — si secret fourni
  5. The Muse (API officielle, filtre stage)     — clé optionnelle
  6. France Travail (API officielle française)   — si secrets fournis
  7. LinkedIn Posts (X-ray via moteur public)    — jamais LinkedIn direct

Glassdoor, Google Jobs et Jooble ont été retirés du code (pas seulement
désactivés) : sur plusieurs runs de production consécutifs, ils ont produit
0 offre acceptée dans 100 % des cas (Glassdoor bloqué en 403 par son
anti-bot, Google Jobs répondant vide sans erreur, Jooble sans aucun filtre
de type de contrat — 137/139 de ses résultats n'étaient réellement pas des
stages) tout en consommant du temps de scan. Voir l'historique Git si l'un
d'eux redevient exploitable un jour.

Chaque source est optionnelle et tolérante aux pannes : si un site bloque
(403/429) ou si une clé manque, on continue avec les autres. Un circuit
breaker évite de marteler une source bloquée pendant le run courant ; elle
est retentée automatiquement au cron suivant.

Diagnostics : chaque source produit un SourceStatus (statut, nombre brut,
acceptés, rejetés avec raisons, durée, erreur HTTP) affiché dans les logs,
sauvegardé dans data/source_status.json et rendu sur le dashboard.

Sorties :
  - Email HTML si nouvelles offres (SMTP)
  - docs/index.html : LE dashboard (GitHub Pages) avec toutes les offres
  - data/offers.json : store complet persistant des offres actives/récentes
  - data/seen_offers.json : mémoire des offres déjà vues (delta detection)
  - data/source_status.json : diagnostic détaillé du dernier scan
"""

import gzip
import hashlib
import html
import json
import logging
import math
import os
import re
import smtplib
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path

import requests

from radar_xray import (
    DuckDuckGoHtmlProvider,
    DuckDuckGoLiteProvider,
    ExaProvider,
    FallbackXRayProvider,
    LINKEDIN_POST_HOSTS,
    TavilyProvider,
    XRayBlockedError,
    XRayProviderError,
    XRayTimeoutError,
    is_relevant_internship_post,
)

# ============================================================
# CONFIG
# ============================================================

CONFIG_FILE = Path("data/config.json")
DOMAINS_FILE = Path("data/domains.json")
REGIONS_FILE = Path("data/regions.json")
SEEN_FILE = Path("data/seen_offers.json")
STATUS_FILE = Path("data/source_status.json")
OFFERS_FILE = Path("data/offers.json")
DOCS_INDEX = Path("docs/index.html")
LINKEDIN_POSTS_ROTATION_FILE = Path("data/linkedin_posts_rotation.json")


def load_json(path: Path) -> dict:
    """Charge un fichier de configuration JSON et valide son type racine."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} doit contenir un objet JSON")
    return data


def load_domains(path: Path = DOMAINS_FILE) -> dict:
    """Catalogue métier externalisé, sans valeur métier de secours en code."""
    domains = load_json(path)
    required = {"label", "group", "queries", "positive", "negative", "enabled"}
    for domain_id, domain in domains.items():
        missing = required - set(domain)
        if missing:
            raise ValueError(f"Domaine {domain_id}: champs manquants {sorted(missing)}")
        for field_name in ("queries", "positive", "negative"):
            values = domain[field_name]
            if not isinstance(values, list) or not values or not all(
                    isinstance(value, str) and value.strip() for value in values):
                raise ValueError(f"Domaine {domain_id}: {field_name} invalide")
            if len({value.casefold() for value in values}) != len(values):
                raise ValueError(f"Domaine {domain_id}: doublon dans {field_name}")
        # Optionnels : négatifs pénalisés dans le titre seulement (« recrutement »
        # apparaît dans presque toutes les descriptions) et expressions qui
        # neutralisent un négatif (« marketing analytics » ≠ « marketing »).
        for field_name in ("negative_title_only", "negative_exceptions"):
            values = domain.get(field_name, [])
            if not isinstance(values, list) or not all(
                    isinstance(value, str) and value.strip() for value in values):
                raise ValueError(f"Domaine {domain_id}: {field_name} invalide")
        min_hits = domain.get("description_only_min_positives", 1)
        if isinstance(min_hits, bool) or not isinstance(min_hits, int) or min_hits < 1:
            raise ValueError(
                f"Domaine {domain_id}: description_only_min_positives doit être un entier positif")
        priority = domain.get("priority", 1)
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 1:
            raise ValueError(f"Domaine {domain_id}: priority doit être un entier positif")
    return domains


def load_config(path: Path = CONFIG_FILE) -> dict:
    config = load_json(path)
    required = {"app_name", "tagline", "highlight_companies",
                "highlight_label", "days_window"}
    missing = required - set(config)
    if missing:
        raise ValueError(f"Configuration: champs manquants {sorted(missing)}")
    if int(config["days_window"]) <= 0:
        raise ValueError("days_window doit être strictement positif")
    highlight_regions = config.get("highlight_regions")
    if highlight_regions is not None and (
            not isinstance(highlight_regions, list)
            or not all(isinstance(value, str) for value in highlight_regions)):
        raise ValueError("highlight_regions doit être une liste d'identifiants de région")
    disabled = config.get("disabled_sources", {})
    if not isinstance(disabled, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in disabled.items()):
        raise ValueError("disabled_sources doit associer un nom de source à une raison")
    return config


def load_regions(path: Path = REGIONS_FILE) -> dict:
    """Catalogue géographique et paramètres natifs de chaque connecteur."""
    regions = load_json(path)
    required = {
        "label", "linkedin_location", "country_indeed",
        "apec_available", "france_travail_available", "enabled",
    }
    for region_id, region in regions.items():
        missing = required - set(region)
        if missing:
            raise ValueError(f"Région {region_id}: champs manquants {sorted(missing)}")
        for field_name in ("label", "linkedin_location", "country_indeed"):
            if not isinstance(region[field_name], str) or not region[field_name].strip():
                raise ValueError(f"Région {region_id}: {field_name} invalide")
        for field_name in ("apec_available", "france_travail_available", "enabled"):
            if not isinstance(region[field_name], bool):
                raise ValueError(f"Région {region_id}: {field_name} doit être booléen")
        extra = region.get("linkedin_extra_queries", [])
        if not isinstance(extra, list) or not all(
                isinstance(value, str) and value.strip() for value in extra):
            raise ValueError(f"Région {region_id}: linkedin_extra_queries invalide")
        local = region.get("local_sources", [])
        if not isinstance(local, list) or not all(isinstance(value, str) for value in local):
            raise ValueError(f"Région {region_id}: local_sources invalide")
    if "france" not in regions:
        raise ValueError("Le catalogue des régions doit contenir 'france'")
    return regions


APP_CONFIG = load_config()
DOMAINS = load_domains()
REGIONS = load_regions()
DEFAULT_REGION_ID = "france"

SOURCE_NAMES = [
    "LinkedIn", "Indeed", "APEC", "Adzuna", "The Muse",
    "France Travail", "LinkedIn Posts", "Dreamjob", "Stagiaires.ma", "Sites Maroc",
    "Postule.ma", "Welcome to the Jungle", "SmartRecruiters",
]


def active_source_names(config: dict | None = None) -> list[str]:
    """Sources interrogées et affichées. ``disabled_sources`` (config) retire
    une source sans supprimer son code : ni appel réseau, ni puce au dashboard.
    """
    config = config or APP_CONFIG
    disabled = config.get("disabled_sources", {})
    return [name for name in SOURCE_NAMES if name not in disabled]

# Mots qui doivent apparaître dans le titre pour garder l'offre
# (filtre anti-bruit : les scrapers remontent parfois des CDI)
TITLE_MUST_MATCH = re.compile(
    r"\b(stages?|stagiaires?|interns?|internships?|pfa|pfe"
    r"|projet\s+de\s+fin\s+d['’]?\s*[ée]tudes?)\b",
    re.I,
)

# Fenêtre de collecte glissante en UTC. Le scan tourne toutes les
# SCAN_INTERVAL_HOURS heures ; la fenêtre couvre trois intervalles pour
# qu'un run retardé ou manqué par GitHub ne laisse pas de trou (les
# doublons du chevauchement sont fusionnés par identifiant stable). La
# configuration en jours reste utilisée par l'interface et la rétention.
MAX_OFFER_AGE_DAYS = int(APP_CONFIG["days_window"])
SCAN_INTERVAL_HOURS = 12
SCAN_CRON = "17 */12 * * *"
SCAN_CRON_MINUTE = 17
SCAN_CRON_HOURS_UTC = (0, 12)
OFFER_WINDOW_HOURS = 36

# Calibration multi-label. Le seuil 2 conserve la dominance du titre (+3)
# face à un seul signal négatif de description (-1) et permet aux intitulés
# composés explicitement catalogués de survivre à un voisin métier (-4).
TITLE_POSITIVE_WEIGHT = 3
DESCRIPTION_POSITIVE_WEIGHT = 1
TITLE_NEGATIVE_WEIGHT = -4
DESCRIPTION_NEGATIVE_WEIGHT = -1
DOMAIN_SCORE_THRESHOLD = 2
# Sans aucun mot positif dans le titre, combien de mots positifs distincts la
# description seule doit citer. Défaut historique : 2 (= le seuil). Un domaine
# peut le relever via ``description_only_min_positives`` : data_ia exige 3,
# car « SQL + Power BI » dans une offre d'assistant ne doit pas suffire depuis
# que ces outils génériques sont des signaux positifs.
DESCRIPTION_ONLY_MIN_POSITIVES = 2

# Réseau / robustesse
REQUEST_TIMEOUT = 20          # secondes, pour tous les appels requests
MAX_CONSECUTIVE_BLOCKS = 2    # 403/429 consécutifs avant d'arrêter la source (run courant)
MAX_PARALLEL_SOURCES = 4      # parallélisme borné entre sources indépendantes
APEC_DETAIL_MAX_CALLS = 1000  # plafond technique, jamais un quota métier
MAX_LINKEDIN_QUERIES = 1000   # plafond anti-boucle ; couvre le catalogue entier
# Descriptions LinkedIn de la seule requête prioritaire. Mesuré le 25/11/2026 :
# une requête coûte ~50 s sans description et ~145 s avec (une page par
# offre) ; 3 requêtes enrichies portaient le run France+Maroc à 14 min 35.
MAX_LINKEDIN_DESCRIPTION_QUERIES = 1

# Plafonds purement techniques de JobSpy. Ils déclenchent sa pagination interne
# jusqu'à la fin réelle des résultats ; LinkedIn plafonne lui-même à 1000. Ces
# valeurs ne sont jamais réduites par le nombre de domaines ou de régions.
JOBSPY_RESULTS_WANTED = {"linkedin": 1000, "indeed": 1000}
JOBSPY_PAGE_SIZES = {"linkedin": 25, "indeed": 100}

# Le garde-fou combinatoire reste uniquement informatif : il ne réduit plus le
# volume. Les limites effectives sont celles des connecteurs et les plafonds de
# pagination élevés ci-dessus.
SCAN_COMBINATION_BUDGET = 6
SCAN_FIXED_ESTIMATE_S = 45
SCAN_SECONDS_PER_EFFECTIVE_COMBINATION = 35

# Pagination explicite des API non-JobSpy. Arrêt à la fin réelle, ou après deux
# pages successives sans nouveau résultat ; MAX_SOURCE_PAGES est la seule
# protection contre une boucle distante défectueuse.
MAX_SOURCE_PAGES = 100
MAX_STALE_PAGES = 2
APEC_PAGE_SIZE = 100
ADZUNA_PAGE_SIZE = 50
FRANCE_TRAVAIL_PAGE_SIZE = 150
# LinkedIn Posts (X-ray) : un moteur de recherche public, jamais LinkedIn
# directement. Budget calibré sur le quota gratuit Tavily (1000 crédits/mois,
# 1 crédit par recherche) : 2 créneaux/jour × 4 requêtes × régions actives
# (2 : France + Maroc) = 16 crédits/jour ≈ 480/mois ; le plafond de 4 régions
# resterait sous 1000/mois. Hors créneau, la source est simplement
# différée — jamais un crédit dépensé. Pagination limitée : ni Tavily ni
# Exa ne paginent au-delà d'une page.
# Mesuré le 26/11/2026 : en France le moteur n'indexe quasiment aucun post
# LinkedIn de recruteur (0 sur 6 formulations, basic comme advanced) ; au
# Maroc, la recherche « advanced » en trouve. La source n'est donc activée
# que pour les régions qui la listent dans ``local_sources`` (Maroc).
# Budget : 4 requêtes × 2 crédits (advanced) × 2 passages = 16 crédits/jour.
LINKEDIN_POSTS_QUERY_BUDGET = 4
LINKEDIN_POSTS_MAX_PAGES = 1
# Les sources Tavily tournent au plus une fois toutes les 11 h, quel que soit
# l'horaire du run. Mesuré du 26 au 28/11/2026 : GitHub n'a déclenché que 3
# runs planifiés sur 32, à des heures décalées, et aucun n'est tombé sur les
# anciens créneaux fixes (6 h et 18 h UTC) — les sources Tavily n'avaient
# donc jamais tourné. Avec un cron limité à 6 h–21 h UTC, 11 h d'écart
# donnent au plus 2 passages par jour : ~780 crédits/mois sur 1000.
TAVILY_MIN_INTERVAL_HOURS = 11

# Une source à couverture rotative n'interroge qu'un sous-ensemble du
# catalogue par run : l'absence d'une offre au run suivant ne prouve jamais
# sa disparition (la requête qui l'avait trouvée n'a pas été rejouée). Ces
# sources ne confirment donc jamais une absence ; leurs offres expirent par
# la fenêtre de fraîcheur, pas par non-réobservation.
ROTATING_COVERAGE_SOURCES = {"LinkedIn Posts", "Sites Maroc"}

# Une offre confirmée absente reste archivée brièvement avant purge. Cette
# marge protège l'historique pendant un blocage prolongé tout en gardant le
# dashboard limité à ``days_window``.
OFFER_RETENTION_GRACE_DAYS = 7
OFFER_RETENTION_DAYS = MAX_OFFER_AGE_DAYS + OFFER_RETENTION_GRACE_DAYS


@dataclass(frozen=True)
class ScanBudget:
    domain_count: int
    region_count: int
    combination_count: int
    scale: float
    results_wanted: dict[str, int]
    estimated_duration_s: int

    @property
    def is_high(self) -> bool:
        return self.combination_count > SCAN_COMBINATION_BUDGET


def calculate_scan_budget(domain_count: int, region_count: int) -> ScanBudget:
    """Calcule un budget déterministe, testable sans aucun appel réseau."""
    if domain_count <= 0 or region_count <= 0:
        raise ValueError("Le budget exige au moins un domaine et une région")
    combinations = domain_count * region_count
    scale = 1.0
    wanted = dict(JOBSPY_RESULTS_WANTED)
    effective_combinations = combinations
    estimated = int(round(
        SCAN_FIXED_ESTIMATE_S
        + SCAN_SECONDS_PER_EFFECTIVE_COMBINATION * effective_combinations
    ))
    return ScanBudget(domain_count, region_count, combinations, scale, wanted, estimated)

# Raisons de rejet (diagnostic)
REASON_NO_TITLE = "titre manquant"
REASON_NOT_INTERNSHIP = "pas un stage"
REASON_TOO_OLD = f"plus de {OFFER_WINDOW_HOURS} heures"
REASON_NO_DOMAIN = "aucun domaine"
REASON_DUPLICATE = "doublon"
REASON_UNVERIFIABLE_RECENT_DATE = "date non vérifiable sur les dernières 24 heures"

# ============================================================
# STATUT PAR SOURCE
# ============================================================

@dataclass
class SourceStatus:
    """Diagnostic d'une source pour un run.

    status : success | empty | blocked | error | disabled_missing_credentials |
             not_applicable_region | deferred
    """
    source: str
    region_id: str = DEFAULT_REGION_ID
    region_label: str = "France"
    status: str = "empty"
    raw_count: int = 0
    accepted_count: int = 0
    rejected_count: int = 0
    reject_reasons: dict = field(default_factory=dict)
    unknown_date_count: int = 0
    too_old_count: int = 0
    duplicate_count: int = 0
    pages_fetched: int = 0
    duration_s: float = 0.0
    http_error: str = ""
    note: str = ""
    # Rendement par requête (JobSpy) : {requête: {"raw": n, "accepted": m}}.
    # Sert à mesurer puis élaguer les requêtes qui n'apportent rien.
    query_yield: dict = field(default_factory=dict)

    def add_reject(self, reason: str | None) -> None:
        reason = reason or "raison inconnue"
        self.rejected_count += 1
        self.reject_reasons[reason] = self.reject_reasons.get(reason, 0) + 1
        if reason.startswith("plus de "):
            self.too_old_count += 1
        elif reason == REASON_DUPLICATE:
            self.duplicate_count += 1

    def finalize(self) -> None:
        if self.status in ("blocked", "error", "disabled_missing_credentials",
                           "not_applicable_region", "deferred"):
            return
        self.status = "success" if self.accepted_count else "empty"


BLOCK_CODE_RE = re.compile(r"\b(403|429)\b")


# Les exceptions requests incluent l'URL complète, donc les identifiants
# passés en paramètres (Adzuna app_id/app_key, The Muse api_key). Sans ce
# masquage, une erreur 503 Adzuna a écrit la clé en clair dans
# data/source_status.json, fichier commité à chaque run.
SECRET_PARAM_RE = re.compile(
    r"((?:app_id|app_key|api_key|apikey|key|token|access_token|client_id|client_secret)=)[^&\s'\"]+",
    re.I,
)


def safe_error(exc: Exception | str) -> str:
    """Texte d'erreur sans aucun identifiant passé en paramètre d'URL."""
    return SECRET_PARAM_RE.sub(r"\1***", str(exc))


def block_code(exc: Exception) -> str | None:
    """Extrait un code HTTP de blocage (403/429) du message d'une exception."""
    match = BLOCK_CODE_RE.search(str(exc))
    return match.group(1) if match else None


def status_label(st: SourceStatus, final_count: int | None = None) -> str:
    """Libellé lisible pour les logs et le dashboard. Ne montre jamais un
    simple « 0 » pour une source qui n'a pas été appelée."""
    count = st.accepted_count if final_count is None else final_count
    if st.status == "disabled_missing_credentials":
        return "Non configuré — identifiants manquants"
    if st.status == "not_applicable_region":
        return f"Non applicable à {st.region_label}"
    if st.status == "deferred":
        return f"Différé — {st.note or 'prochain créneau planifié'}"
    if st.status == "blocked":
        detail = st.note or st.http_error or "HTTP 403/429"
        return f"Bloqué temporairement — {detail[:160]}"
    if st.status == "error":
        return f"Erreur — {(st.note or st.http_error or 'voir logs')[:90]}"
    if count == 0:
        if st.raw_count:
            return f"0 accepté / {st.raw_count} reçus"
        return "Aucune offre reçue"
    return f"{count} offre{'s' if count > 1 else ''}"


def chip_hint(st: SourceStatus, final_count: int) -> str:
    """Version courte du statut pour les puces de filtre du dashboard."""
    if final_count:
        return f"({final_count})"
    if st.status == "disabled_missing_credentials":
        return "non configuré"
    if st.status == "not_applicable_region":
        return "non applicable"
    if st.status == "blocked":
        code = st.http_error.replace("HTTP ", "") if st.http_error else "403/429"
        return f"bloqué {code}"
    if st.status == "deferred":
        return "différé"
    if st.status == "error":
        return "erreur"
    if st.raw_count:
        return f"0 accepté / {st.raw_count} reçus"
    return "(0)"


def register_offer(status: SourceStatus, offers: dict,
                   offer: dict | None, reason: str | None) -> None:
    """Comptabilise une offre évaluée : acceptée, rejetée ou doublon."""
    if offer is None:
        status.add_reject(reason)
    elif offer["id"] in offers:
        merge_offer_metadata(offers[offer["id"]], offer)
        status.add_reject(REASON_DUPLICATE)
    else:
        offers[offer["id"]] = offer
        status.accepted_count += 1
        if not offer.get("date_known", bool(offer.get("date"))):
            status.unknown_date_count += 1


def log_collection_summary(status: SourceStatus) -> None:
    """Bilan homogène demandé pour chaque source et chaque région."""
    print(
        f"[COLLECTE] {status.source} · {status.region_label} : "
        f"récupérées={status.raw_count} "
        f"conservées_24h={status.accepted_count} "
        f"trop_anciennes={status.too_old_count} "
        f"doublons={status.duplicate_count} "
        f"dates_inconnues={status.unknown_date_count} "
        f"pages={status.pages_fetched}"
    )


# ============================================================
# HELPERS
# ============================================================

def enabled_domain_ids(domains: dict | None = None) -> list[str]:
    """Domaines actifs, avec surcharge explicite pour les benchmarks.

    ``RADAR_DOMAINS=a,b`` n'altère jamais le catalogue versionné et permet de
    comparer plusieurs configurations sur un run isolé.
    """
    domains = domains or DOMAINS
    override = os.environ.get("RADAR_DOMAINS", "").strip()
    if override:
        requested = [value.strip() for value in override.split(",") if value.strip()]
        unknown = [domain_id for domain_id in requested if domain_id not in domains]
        if unknown:
            raise ValueError(f"Domaines inconnus dans RADAR_DOMAINS: {unknown}")
        active = list(dict.fromkeys(requested))
    else:
        active = [domain_id for domain_id, domain in domains.items() if domain["enabled"]]
    if not active:
        raise ValueError("Au moins un domaine doit être actif")
    return active


def enabled_region_ids(regions: dict | None = None) -> list[str]:
    """Régions actives, surchargeables par ``RADAR_REGIONS`` en benchmark."""
    regions = regions or REGIONS
    override = os.environ.get("RADAR_REGIONS", "").strip()
    if override:
        requested = [value.strip() for value in override.split(",") if value.strip()]
        unknown = [region_id for region_id in requested if region_id not in regions]
        if unknown:
            raise ValueError(f"Régions inconnues dans RADAR_REGIONS: {unknown}")
        active = list(dict.fromkeys(requested))
    else:
        active = [region_id for region_id, region in regions.items() if region["enabled"]]
    if not active:
        raise ValueError("Au moins une région doit être active")
    return active


def active_regions(regions: dict | None = None,
                   active_ids: list[str] | None = None) -> dict:
    regions = regions or REGIONS
    active_ids = active_ids or enabled_region_ids(regions)
    return {region_id: regions[region_id] for region_id in active_ids}


def source_status(source: str, region_id: str = DEFAULT_REGION_ID,
                  regions: dict | None = None, **kwargs) -> SourceStatus:
    regions = regions or REGIONS
    region = regions[region_id]
    return SourceStatus(source=source, region_id=region_id,
                        region_label=region["label"], **kwargs)


def active_domains(domains: dict | None = None,
                   active_ids: list[str] | None = None) -> dict:
    domains = domains or DOMAINS
    active_ids = active_ids or enabled_domain_ids(domains)
    return {domain_id: domains[domain_id] for domain_id in active_ids}


def active_queries(domains: dict | None = None,
                   active_ids: list[str] | None = None) -> list[str]:
    """Requêtes actives dédupliquées exactement, ordre du catalogue conservé."""
    selected = active_domains(domains, active_ids)
    return list(dict.fromkeys(
        query.strip()
        for domain in selected.values()
        for query in domain["queries"]
        if query.strip()
    ))


def linkedin_queries(domains: dict | None = None,
                     active_ids: list[str] | None = None) -> list[str]:
    """Allocation pondérée et bornée des requêtes LinkedIn.

    Si le budget couvre tous les domaines, chacun reçoit d'abord une requête.
    Les créneaux restants sont distribués par tours : un domaine reçoit autant
    de requêtes consécutives que sa priorité. Quand le budget est inférieur au
    nombre de domaines, les priorités les plus hautes passent d'abord ; l'ordre
    du catalogue départage les priorités égales.
    """
    selected = active_domains(domains, active_ids)
    buckets = {
        domain_id: list(dict.fromkeys(domain["queries"]))
        for domain_id, domain in selected.items()
    }
    priorities = {
        domain_id: domain.get("priority", 1)
        for domain_id, domain in selected.items()
    }
    ordered_ids = sorted(
        selected,
        key=lambda domain_id: (-priorities[domain_id], list(selected).index(domain_id)),
    )
    plan: list[str] = []
    seen: set[str] = set()
    next_index = {domain_id: 0 for domain_id in selected}

    def take(domain_id: str) -> bool:
        bucket = buckets[domain_id]
        while next_index[domain_id] < len(bucket):
            query = bucket[next_index[domain_id]].strip()
            next_index[domain_id] += 1
            if query and query not in seen:
                plan.append(query)
                seen.add(query)
                return True
        return False

    # Minimum garanti lorsque le nombre de créneaux le permet.
    if MAX_LINKEDIN_QUERIES >= len(selected):
        for domain_id in selected:
            take(domain_id)
            if len(plan) >= MAX_LINKEDIN_QUERIES:
                return plan

    while len(plan) < MAX_LINKEDIN_QUERIES:
        added = False
        for domain_id in ordered_ids:
            for _ in range(priorities[domain_id]):
                if len(plan) >= MAX_LINKEDIN_QUERIES:
                    break
                added = take(domain_id) or added
        if not added:
            break
    return plan


def extended_queries(domains: dict | None = None,
                     active_ids: list[str] | None = None) -> list[str]:
    """Variantes FR/EN des métiers pour les sources rapides uniquement.

    LinkedIn n'en reçoit pas : ses 9 requêtes de base prennent déjà ~21 min
    par scan avec la fenêtre de 36 h (mesuré le 01/12/2026, limite 45 min).
    """
    selected = active_domains(domains, active_ids)
    base = set(active_queries(domains, active_ids))
    return list(dict.fromkeys(
        query.strip()
        for domain in selected.values()
        for query in domain.get("extended_queries", [])
        if query.strip() and query.strip() not in base
    ))


def source_queries(site: str, domains: dict | None = None,
                   active_ids: list[str] | None = None) -> list[str]:
    if site == "linkedin":
        return linkedin_queries(domains, active_ids)
    queries = active_queries(domains, active_ids)
    if site == "indeed":
        queries = queries + extended_queries(domains, active_ids)
    return queries


def source_keywords(query: str) -> str:
    """Retire seulement le vocabulaire de contrat pour les API déjà en stage."""
    value = re.sub(r"\b(stage|stagiaire|internship|intern|pfa|pfe)\b", " ", query,
                   flags=re.I)
    return re.sub(r"\s+", " ", value).strip(" -\"'") or query


def normalize_for_match(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", clean_text(value).casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


@lru_cache(maxsize=1024)
def keyword_pattern(keyword: str) -> re.Pattern:
    normalized = normalize_for_match(keyword)
    escaped = re.escape(normalized).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<!\w){escaped}(?!\w)")


def keyword_matches(text: str, keyword: str) -> bool:
    return bool(keyword_pattern(keyword).search(normalize_for_match(text)))


def _strip_exceptions(text: str, exceptions: list[str]) -> str:
    """Retire les expressions qui neutralisent un négatif avant son test."""
    for phrase in exceptions:
        text = keyword_pattern(phrase).sub(" ", normalize_for_match(text))
    return text


def _domain_signals(title: str, description: str, domain: dict) -> tuple[int, int, int]:
    """(score, positifs dans le titre, positifs dans la description)."""
    positive = domain["positive"]
    negative = domain["negative"]
    title_only = domain.get("negative_title_only", [])
    exceptions = domain.get("negative_exceptions", [])
    neg_title = _strip_exceptions(title, exceptions)
    neg_description = _strip_exceptions(description, exceptions)
    title_hits = sum(keyword_matches(title, word) for word in positive)
    description_hits = sum(keyword_matches(description, word) for word in positive)
    score = (
        TITLE_POSITIVE_WEIGHT * title_hits
        + DESCRIPTION_POSITIVE_WEIGHT * description_hits
        + TITLE_NEGATIVE_WEIGHT
        * sum(keyword_matches(neg_title, word) for word in [*negative, *title_only])
        + DESCRIPTION_NEGATIVE_WEIGHT
        * sum(keyword_matches(neg_description, word) for word in negative)
    )
    return score, title_hits, description_hits


def score_domain(title: str, description: str, domain: dict) -> int:
    """Score déterministe ; chaque mot-clé compte au plus une fois par zone."""
    return _domain_signals(title, description, domain)[0]


def apply_scoring_overrides(domain: dict, overrides: dict | None) -> dict:
    """Ajuste un domaine pour une source au format particulier.

    ``extra_positive`` ajoute des positifs, ``ignore_negative`` retire des
    négatifs (titre et titre seul), ``description_only_min_positives``
    remplace le minimum de la description seule. Le catalogue n'est jamais
    modifié.
    """
    if not overrides:
        return domain
    ignored = {value.casefold() for value in overrides.get("ignore_negative", [])}
    adjusted = dict(domain)
    adjusted["positive"] = list(dict.fromkeys(
        domain["positive"] + list(overrides.get("extra_positive", []))))
    for field_name in ("negative", "negative_title_only"):
        adjusted[field_name] = [value for value in domain.get(field_name, [])
                                if value.casefold() not in ignored]
    for key in ("description_only_min_positives", "score_threshold"):
        if key in overrides:
            adjusted[key] = overrides[key]
    return adjusted


def score_offer_domains(title: str, description: str,
                        domains: dict | None = None,
                        active_ids: list[str] | None = None,
                        overrides: dict | None = None) -> tuple[list[str], dict[str, int]]:
    selected = active_domains(domains, active_ids)
    scores: dict[str, int] = {}
    matched: list[str] = []
    for domain_id, domain in selected.items():
        domain = apply_scoring_overrides(domain, overrides)
        score, title_hits, description_hits = _domain_signals(title, description, domain)
        scores[domain_id] = score
        min_description_hits = domain.get(
            "description_only_min_positives", DESCRIPTION_ONLY_MIN_POSITIVES)
        threshold = domain.get("score_threshold", DOMAIN_SCORE_THRESHOLD)
        if score >= threshold and (
                title_hits or description_hits >= min_description_hits):
            matched.append(domain_id)
    return matched, scores


def merge_offer_metadata(existing: dict, incoming: dict) -> None:
    """Fusion multi-label et multi-région d'un doublon intra/inter-source."""
    existing["domains"] = list(dict.fromkeys(
        existing.get("domains", []) + incoming.get("domains", [])
    ))
    existing["regions"] = list(dict.fromkeys(
        existing.get("regions", []) + incoming.get("regions", [])
    ))
    merged_scores = dict(existing.get("domain_scores", {}))
    for domain_id, score in incoming.get("domain_scores", {}).items():
        merged_scores[domain_id] = max(score, merged_scores.get(domain_id, score))
    existing["domain_scores"] = merged_scores
    existing["highlighted"] = bool(existing.get("highlighted") or incoming.get("highlighted"))


def merge_offer_domains(existing: dict, incoming: dict) -> None:
    """Alias rétrocompatible pour les intégrations qui appellent ce helper."""
    merge_offer_metadata(existing, incoming)

def offer_id(url: str, title: str, company: str) -> str:
    base = (url or "") + "|" + (title or "").lower() + "|" + (company or "").lower()
    return hashlib.sha1(base.encode()).hexdigest()[:16]


def is_highlighted_company(company: str, config: dict | None = None) -> bool:
    """Mot entier, insensible aux accents : « octo » ne matche plus « Octopus »."""
    config = config or APP_CONFIG
    return any(keyword_matches(company or "", keyword)
               for keyword in config["highlight_companies"])


def shows_highlight(offer: dict, config: dict | None = None) -> bool:
    """Badge entreprise limité aux régions où il a un sens.

    « Visa-friendly probable » ne concerne que les offres en France : une
    filiale marocaine du même groupe (Capgemini Maroc…) ne le porte pas.
    Sans ``highlight_regions`` dans la config, toutes les régions l'affichent.
    """
    config = config or APP_CONFIG
    if not offer.get("highlighted"):
        return False
    allowed = config.get("highlight_regions")
    if allowed is None:
        return True
    return any(region_id in allowed for region_id in offer.get("regions", []))


def clean_text(value, default="") -> str:
    if value is None:
        return default
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none"}:
        return default
    return text


def safe_url(url) -> str:
    """URL sûre pour un attribut href : http(s) uniquement, échappée."""
    url = clean_text(url)
    if url.startswith(("http://", "https://")):
        return html.escape(url, quote=True)
    return ""


def parse_offer_date(value, now: datetime | None = None) -> datetime | None:
    """Parse une date absolue ou un libellé relatif courant.

    Les libellés très frais sont volontairement reconnus avant le parseur ISO
    (LinkedIn/Indeed peuvent exposer « à l'instant », « aujourd'hui » ou
    « 2 hours ago »). Une valeur réellement inconnue retourne ``None`` ; elle
    sera conservée par :func:`make_offer`, jamais assimilée à une vieille date.
    """
    raw = "" if value is None else str(value).strip()
    if not raw or raw.lower() in {"nan", "nat", "none"}:
        return None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    relative = raw.lower().replace("’", "'")
    relative = re.sub(r"\s+", " ", relative)
    if relative in {"à l'instant", "a l'instant", "aujourd'hui", "today",
                    "just posted", "just now", "nouveau"}:
        return now
    if relative in {"hier", "yesterday"}:
        return now - timedelta(days=1)
    if "quelques heures" in relative or "a few hours" in relative:
        return now - timedelta(hours=2)

    relative_patterns = [
        (r"(?:il y a\s*)?(\d+)\s*min(?:ute)?s?", "minutes"),
        (r"(?:il y a\s*)?(\d+)\s*h(?:eure)?s?", "hours"),
        (r"(?:il y a\s*)?(\d+)\s*jours?", "days"),
        (r"(\d+)\s*minutes?\s+ago", "minutes"),
        (r"(\d+)\s*hours?\s+ago", "hours"),
        (r"(\d+)\s*days?\s+ago", "days"),
    ]
    for pattern, unit in relative_patterns:
        match = re.search(pattern, relative)
        if match:
            return now - timedelta(**{unit: int(match.group(1))})
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(raw[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _log_old_date_rejection(source: str, title: str, raw_date, parsed: datetime) -> None:
    """Trace vérifiable demandée pour chaque rejet de date ancienne."""
    raw = re.sub(r"[\r\n\t]+", " ", str(raw_date))[:100]
    safe_title = re.sub(r"[\r\n\t]+", " ", title)[:100]
    print(
        f"[REJET_DATE] source={source} titre={safe_title!r} "
        f"date_brute={raw!r} date_parsee={parsed.isoformat()} raison={REASON_TOO_OLD}",
        file=sys.stderr,
    )


# Précision d'une date de publication : « datetime » (heure connue),
# « day » (jour seul : impossible de confirmer une fenêtre de 12 h ou 24 h),
# « » (inconnue). Une heure 00:00:00 exacte est traitée comme un jour seul :
# c'est la valeur par défaut des sites qui ne publient que la date.
DATE_TIME_RE = re.compile(r"\d{1,2}:\d{2}")
RELATIVE_TIME_RE = re.compile(
    r"\b(\d+\s*(min(ute)?s?|h(eure)?s?|hours?)\b|minutes?\s+ago|hours?\s+ago|"
    r"à l'instant|a l'instant|just (posted|now)|quelques heures|a few hours)", re.I)


def date_precision(raw: str, published_at: datetime | None) -> str:
    if published_at is None:
        return ""
    text = clean_text(raw).replace("’", "'")
    if RELATIVE_TIME_RE.search(text):
        return "datetime"
    if DATE_TIME_RE.search(text):
        midnight = published_at.astimezone(timezone.utc)
        local_midnight = re.search(r"[T ]00:00(:00(\.0+)?)?(Z|[+-]00:?00)?$", text)
        if local_midnight and (midnight.hour, midnight.minute, midnight.second) == (0, 0, 0):
            return "day"
        return "datetime"
    return "day"


# Technologies affichées sur les cartes (titre + description lus pendant le
# run). Mot entier, insensible aux accents et à la casse.
TECHNOLOGY_KEYWORDS = (
    "Python", "SQL", "PySpark", "Spark", "Scala", "Java", "Power BI", "Tableau",
    "Looker", "Qlik", "Excel", "Azure", "AWS", "GCP", "Google Cloud", "Databricks",
    "Snowflake", "BigQuery", "Redshift", "Synapse", "Data Factory", "Airflow", "dbt",
    "Kafka", "Hadoop", "Hive", "Docker", "Kubernetes", "Terraform", "Git", "Linux",
    "TensorFlow", "PyTorch", "scikit-learn", "Pandas", "NumPy", "MLflow", "LLM",
    "NLP", "RAG", "LangChain", "Computer Vision", "Deep Learning", "Machine Learning",
    "Talend", "Informatica", "SSIS", "Power Platform", "Power Apps", "SAP",
    "MongoDB", "PostgreSQL", "MySQL", "Oracle", "NoSQL", "Elasticsearch", "ETL",
    "FastAPI", "Flask", "Neo4j",
)
MAX_TECHNOLOGIES = 8


def extract_technologies(text: str) -> list[str]:
    found: list[str] = []
    for keyword in TECHNOLOGY_KEYWORDS:
        if keyword_matches(text, keyword):
            if keyword == "Spark" and "PySpark" in found:
                continue
            found.append(keyword)
        if len(found) >= MAX_TECHNOLOGIES:
            break
    return found


# Description et indices recruteur lus pendant le run, par identifiant
# d'offre : utilisés par l'enrichissement recruteurs, jamais persistés tels
# quels dans le store (taille, droits des sites).
RUN_DESCRIPTIONS: dict[str, str] = {}
RUN_RECRUITER_HINTS: dict[str, list[dict]] = {}


def make_offer(title, company, location, url, source, date="",
               confirmed_internship=False, description="", domains: dict | None = None,
               active_ids: list[str] | None = None,
               region_id: str = DEFAULT_REGION_ID,
               regions: dict | None = None,
               now: datetime | None = None,
               freshness_verified: bool = False,
               reject_missing_date: bool = False,
               max_age_hours: int = OFFER_WINDOW_HOURS,
               scoring: dict | None = None,
               log_unknown_date: bool = True) -> tuple[dict | None, str | None]:
    """Normalise une offre. Retourne (offre, None) ou (None, raison_du_rejet)."""
    regions = regions or REGIONS
    if region_id not in regions:
        raise ValueError(f"Région inconnue pour l'offre: {region_id}")
    title = clean_text(title)
    if not title:
        return None, REASON_NO_TITLE
    if not confirmed_internship and not TITLE_MUST_MATCH.search(title):
        return None, REASON_NOT_INTERNSHIP
    description = clean_text(description)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    published_at = parse_offer_date(date, now)
    if (published_at and not freshness_verified
            and published_at < now - timedelta(hours=max_age_hours)):
        _log_old_date_rejection(source, title, date, published_at)
        if max_age_hours != OFFER_WINDOW_HOURS:
            return None, f"plus de {max_age_hours // 24} jours"
        return None, REASON_TOO_OLD
    if published_at is None and reject_missing_date:
        # Une source X-ray n'a que des indices approximatifs de date : sans
        # preuve vérifiable de fraîcheur, l'offre est rejetée plutôt que
        # conservée par précaution (contrairement au comportement par défaut).
        return None, REASON_UNVERIFIABLE_RECENT_DATE
    if published_at is None and log_unknown_date:
        safe_title = re.sub(r"[\r\n\t]+", " ", title)[:100]
        raw = re.sub(r"[\r\n\t]+", " ", clean_text(date))[:100]
        print(
            f"[DATE_INCONNUE] source={source} titre={safe_title!r} "
            f"date_brute={raw!r} — fraîcheur 24 h non vérifiable",
            file=sys.stderr,
        )
    matched_domains, domain_scores = score_offer_domains(
        title, description, domains=domains, active_ids=active_ids,
        overrides=scoring,
    )
    if not matched_domains:
        return None, REASON_NO_DOMAIN
    company = clean_text(company, "Entreprise non précisée")
    location = clean_text(location, regions[region_id]["label"])
    url = clean_text(url)
    identifier = offer_id(url, title, company)
    if description:
        RUN_DESCRIPTIONS[identifier] = description[:6000]
    return {
        "id": identifier,
        "title": title,
        "company": company,
        "location": location,
        "url": url,
        "source": source,
        "date": published_at.date().isoformat() if published_at else "",
        "date_known": published_at is not None,
        "date_raw": clean_text(date),
        # publishedAt selon la source et sa précision ; jamais l'heure du scan.
        "published_at": published_at.isoformat() if published_at else "",
        "published_precision": date_precision(date, published_at),
        "technologies": extract_technologies(f"{title} {description}"),
        # Une date inconnue conserve le comportement historique : classement
        # au moment du scan, sans prétendre qu'il s'agit de sa publication.
        "sort_date": (published_at or now).isoformat(),
        "freshness_verified_at": (now.isoformat() if freshness_verified else ""),
        "domains": matched_domains,
        "regions": [region_id],
        "domain_scores": domain_scores,
        "highlighted": is_highlighted_company(company),
    }, None


def sort_offers(offers: list[dict]) -> list[dict]:
    """Plus récentes d'abord ; tri secondaire stable sur le titre."""
    return sorted(sorted(offers, key=lambda o: o.get("title", "")),
                  key=lambda o: o.get("sort_date") or o.get("date", ""), reverse=True)


def publication_age(date_value: str) -> str:
    if not date_value:
        return "date inconnue"
    published = datetime.fromisoformat(date_value).date()
    days = max(0, (datetime.now(timezone.utc).date() - published).days)
    if days == 0:
        return "aujourd'hui"
    if days == 1:
        return "hier"
    return f"il y a {days} jours"


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'s' if count > 1 else ''}"


def human_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    return f"{seconds // 60} min {seconds % 60:02d} s"


# ============================================================
# SOURCES 1-2 : JobSpy (LinkedIn / Indeed)
# ============================================================

def fetch_jobspy_site(site: str, label: str, scrape_fn=None,
                      region_id: str = DEFAULT_REGION_ID,
                      region_config: dict | None = None,
                      regions: dict | None = None,
                      domains: dict | None = None,
                      active_ids: list[str] | None = None,
                      results_wanted: int | None = None) -> tuple[list[dict], SourceStatus]:
    """Interroge un seul site JobSpy pour toutes les requêtes.

    Chaque site est isolé : une panne Indeed n'influence jamais LinkedIn.
    Un circuit breaker arrête la source après MAX_CONSECUTIVE_BLOCKS
    blocages 403/429 consécutifs (elle sera retentée au prochain cron).
    """
    regions = regions or REGIONS
    domains = domains or DOMAINS
    region_config = region_config or regions[region_id]
    status = source_status(label, region_id, regions)
    started = time.monotonic()
    if scrape_fn is None:
        try:
            from jobspy import scrape_jobs as scrape_fn
        except ImportError:
            status.status = "error"
            status.note = "python-jobspy non installé"
            status.duration_s = round(time.monotonic() - started, 1)
            log_collection_summary(status)
            return [], status

    offers: dict[str, dict] = {}
    consecutive_blocks = attempted = failed = 0
    site_queries = source_queries(site, domains, active_ids)
    if site == "linkedin":
        # Variantes propres à un marché (ex. intitulés anglais au Maroc),
        # ajoutées après le catalogue métier et dédoublonnées.
        site_queries = list(dict.fromkeys(
            site_queries + [query.strip() for query in
                            region_config.get("linkedin_extra_queries", [])]
        ))
    logger_name = {"linkedin": "LinkedIn", "indeed": "Indeed"}[site]

    class CaptureHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records: list[tuple[int, str]] = []

        def emit(self, record):
            self.records.append((record.levelno, record.getMessage()))

    def pages_in_records(records: list[tuple[int, str]], raw_count: int) -> int:
        logged = sum("search page:" in message for _, message in records)
        fallback = max(1, math.ceil(raw_count / JOBSPY_PAGE_SIZES[site]))
        return max(fallback, logged)

    for query in site_queries:
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            status.note = (f"circuit breaker : requêtes restantes ignorées après "
                           f"{consecutive_blocks} blocages consécutifs")
            break
        attempted += 1
        # hours_old borne la fraîcheur au plus près de la source. Le filtre
        # titre local reste l'autorité sur le type de contrat, car les sites
        # étiquettent parfois mal leurs offres.
        native_location = (region_config["linkedin_location"] if site == "linkedin"
                           else region_config["country_indeed"])
        kwargs = dict(
            site_name=[site],
            search_term=query,
            location=native_location,
            results_wanted=(results_wanted if results_wanted is not None
                            else JOBSPY_RESULTS_WANTED.get(site, 15)),
            country_indeed=region_config["country_indeed"],
            hours_old=OFFER_WINDOW_HOURS,
            verbose=int(os.environ.get("JOBSPY_VERBOSE", "1")),
        )
        if site == "linkedin":
            # Les MAX_LINKEDIN_DESCRIPTION_QUERIES premières requêtes reçoivent
            # la description complète : compromis entre biais « titre seul » et
            # coût réseau (une page LinkedIn par offre).
            kwargs["linkedin_fetch_description"] = (
                site_queries.index(query) < MAX_LINKEDIN_DESCRIPTION_QUERIES
            )
        capture = CaptureHandler()
        jobspy_logger = logging.getLogger(f"JobSpy:{logger_name}")
        jobspy_logger.addHandler(capture)
        try:
            df = scrape_fn(**kwargs)
        except Exception as exc:
            jobspy_logger.removeHandler(capture)
            status.pages_fetched += pages_in_records(capture.records, 0)
            failed += 1
            code = block_code(exc)
            if code:
                consecutive_blocks += 1
                status.http_error = f"HTTP {code}"
                print(f"[WARN] {label} '{query}' bloqué ({status.http_error})", file=sys.stderr)
            else:
                status.http_error = status.http_error or safe_error(exc)[:200]
                print(f"[WARN] {label} '{query}' a échoué : {safe_error(exc)}", file=sys.stderr)
            continue
        finally:
            if capture in jobspy_logger.handlers:
                jobspy_logger.removeHandler(capture)

        raw = len(df)
        status.pages_fetched += pages_in_records(capture.records, raw)

        # JobSpy journalise parfois un 403/429 puis retourne un DataFrame vide
        # sans lever d'exception. On transforme ce signal en vrai statut
        # blocked pour le dashboard et le circuit breaker.
        captured_code = next(
            (block_code(Exception(message)) for _, message in capture.records
             if block_code(Exception(message))),
            None,
        )
        if captured_code:
            failed += 1
            consecutive_blocks += 1
            status.http_error = f"HTTP {captured_code}"
            print(f"[WARN] {label} '{query}' bloqué ({status.http_error})", file=sys.stderr)
            if len(df) == 0:
                continue
        else:
            consecutive_blocks = 0
        captured_error = next(
            (message for level, message in capture.records if level >= logging.ERROR),
            "",
        )
        if captured_error and len(df) == 0:
            # Certains connecteurs avalent l'exception, loggent une erreur
            # puis renvoient un DataFrame vide. Sans ce contrôle le dashboard
            # affichait à tort « 0 offre ».
            failed += 1
            status.http_error = status.http_error or captured_error[:200]
            print(f"[WARN] {label} '{query}' a échoué : {captured_error}", file=sys.stderr)
            continue
        status.raw_count += raw
        print(f"[INFO] {label} '{query}' : {raw} résultats bruts")
        accepted_before = status.accepted_count
        for _, row in df.iterrows():
            offer, reason = make_offer(
                row.get("title"), row.get("company"),
                ", ".join(filter(None, [clean_text(row.get("city")),
                                        clean_text(row.get("state"))]))
                or region_config["label"],
                row.get("job_url"), label, row.get("date_posted"),
                description=clean_text(row.get("description")),
                domains=domains, active_ids=active_ids,
                region_id=region_id, regions=regions,
                freshness_verified=True,
            )
            register_offer(status, offers, offer, reason)
        status.query_yield[query] = {
            "raw": raw, "accepted": status.accepted_count - accepted_before,
        }

    status.duration_s = round(time.monotonic() - started, 1)
    if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS or (
            attempted and failed == attempted and status.http_error.startswith("HTTP")):
        status.status = "blocked"
    elif attempted and failed == attempted:
        status.status = "error"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# ============================================================
# SOURCE 5 : APEC (recherche publique de stages, sans compte)
# ============================================================

APEC_HEADERS = {"Accept": "application/json", "User-Agent": "stage-radar/1.0"}
APEC_ADVERTISER_TYPES = [143684, 143685, 143686, 143687, 143706]
APEC_BAC5_LEVEL = 20019


def apec_search_payload(query: str, start_index: int = 0,
                        page_size: int = APEC_PAGE_SIZE) -> dict:
    return {
        "motsCles": query,
        "lieux": [], "fonctions": [], "statutPoste": [],
        "typesContrat": [597171],  # identifiant APEC officiel : STAGE
        # Malgré son nom, typesConvention décrit le type d'ANNONCEUR :
        # 143684 entreprise, 143685 cabinet, 143686 agence, 143687 SSII/ESN,
        # 143706 partenaire (constantes vérifiées dans le bundle APEC).
        # Le partenaire reste inclus : le retirer excluait notamment une offre
        # Data Analyst publiée le jour même. Le filtre métier local élimine le
        # bruit de ces flux sans sacrifier la fraîcheur.
        "typesConvention": APEC_ADVERTISER_TYPES,
        # Référentiel public OFFRE_NIVEAU_ETUDE : 20019=Bac+5,
        # 20020=>Bac+5. Pour un PFE/école d'ingénieur, Bac+5 est le bon niveau.
        "niveauEtude": APEC_BAC5_LEVEL,
        "niveauxExperience": [],
        "idsEtablissement": [], "secteursActivite": [],
        "typesTeletravail": [], "idNomZonesDeplacement": [],
        "positionNumbersExcluded": [], "typeClient": "CADRE",
        "sorts": [{"type": "DATE", "direction": "DESCENDING"}],
        "pagination": {"range": page_size, "startIndex": start_index},
        "activeFiltre": True, "pointGeolocDeReference": {},
    }


def fetch_apec_detail_description(number: str) -> tuple[str, bool]:
    """Texte complet d'une offre APEC (le snippet de recherche est
    tronqué vers 280 caractères, souvent avant les missions).

    Retourne ``(texte, blocked)`` : ``blocked`` distingue un blocage 403/429
    d'une autre erreur, pour permettre un circuit breaker côté appelant sans
    répéter des appels voués à échouer identiquement.
    """
    try:
        resp = requests.get(
            "https://www.apec.fr/cms/webservices/offre/public",
            params={"numeroOffre": number},
            headers=APEC_HEADERS, timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json() or {}
        blocks = [data.get("texteHtml"), data.get("texteHtmlProfil"),
                  data.get("texteHtmlEntreprise")]
        text = " ".join(str(b) for b in blocks if b)
        return re.sub(r"<[^>]+>", " ", text), False
    except Exception as exc:
        print(f"[WARN] APEC détail {number} a échoué : {safe_error(exc)}", file=sys.stderr)
        return "", bool(block_code(exc))


def fetch_apec_all(region_id: str = DEFAULT_REGION_ID,
                   region_config: dict | None = None,
                   regions: dict | None = None,
                   domains: dict | None = None,
                   active_ids: list[str] | None = None) -> tuple[list[dict], SourceStatus]:
    """APEC : scoring titre + texte, avec détails complets bornés."""
    regions = regions or REGIONS
    domains = domains or DOMAINS
    region_config = region_config or regions[region_id]
    status = source_status("APEC", region_id, regions)
    started = time.monotonic()
    if not region_config["apec_available"]:
        status.status = "not_applicable_region"
        status.note = "APEC est une source nationale française"
        status.duration_s = round(time.monotonic() - started, 1)
        print(f"[INFO] APEC · {status.region_label} : non applicable à cette région")
        log_collection_summary(status)
        return [], status

    queries = list(dict.fromkeys(
        source_keywords(query) for query in active_queries(domains, active_ids)
    ))
    raw_by_number: dict[str, dict] = {}
    failed = consecutive_blocks = 0
    for query in queries:
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            # Même garde que les autres sources : la recherche elle-même est
            # bloquée, inutile de marteler APEC avec les requêtes restantes.
            status.note = "circuit breaker : requêtes restantes ignorées"
            failed += 1
            continue
        query_succeeded = False
        stale_pages = 0
        for page in range(MAX_SOURCE_PAGES):
            start_index = page * APEC_PAGE_SIZE
            try:
                resp = requests.post(
                    "https://www.apec.fr/cms/webservices/rechercheOffre",
                    json=apec_search_payload(query, start_index),
                    headers=APEC_HEADERS, timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                results = resp.json().get("resultats", [])
            except Exception as exc:
                code = block_code(exc)
                status.http_error = (f"HTTP {code}" if code
                                     else (status.http_error or safe_error(exc)[:200]))
                if code:
                    consecutive_blocks += 1
                print(f"[WARN] APEC '{query}' page {page + 1} a échoué : {safe_error(exc)}",
                      file=sys.stderr)
                break
            consecutive_blocks = 0
            query_succeeded = True
            status.pages_fetched += 1
            status.raw_count += len(results)
            print(f"[INFO] APEC '{query}' page {page + 1} : "
                  f"{len(results)} résultats bruts")
            if not results:
                break
            before = len(raw_by_number)
            for r in results:
                number = str(r.get("numeroOffre") or "")
                if number:
                    if number in raw_by_number:
                        status.add_reject(REASON_DUPLICATE)
                    else:
                        raw_by_number[number] = r
            stale_pages = stale_pages + 1 if len(raw_by_number) == before else 0
            if stale_pages >= MAX_STALE_PAGES or len(results) < APEC_PAGE_SIZE:
                break
            page_dates = [parse_offer_date(r.get("datePublication")) for r in results]
            if (page_dates and all(page_dates)
                    and min(page_dates) < datetime.now(timezone.utc)
                    - timedelta(hours=OFFER_WINDOW_HOURS)):
                # Le payload impose DATE DESCENDING : les pages suivantes sont
                # nécessairement plus anciennes.
                break
        if not query_succeeded:
            failed += 1

    offers: dict[str, dict] = {}
    detail_budget = APEC_DETAIL_MAX_CALLS
    detail_blocked = False
    for number, r in raw_by_number.items():
        url = f"https://www.apec.fr/candidat/recherche-stage.html/stage/detail-offre/{number}"
        args = (r.get("intitule"), r.get("nomCommercial"), r.get("lieuTexte"),
                url, "APEC", r.get("datePublication"))
        # La recherche APEC ne renvoie que des offres actuellement ouvertes
        # (filtre stage serveur) : une datePublication ancienne ne signifie
        # pas une offre expirée. Sans cet indicateur, toute offre publiée il
        # y a plus de 24h était rejetée à chaque run puis considérée absente
        # par le store — d'où un compteur APEC qui fondait à vue d'œil.
        offer, reason = make_offer(*args, confirmed_internship=True,
                                   description=clean_text(r.get("texteOffre")),
                                   domains=domains, active_ids=active_ids,
                                   region_id=region_id, regions=regions,
                                   freshness_verified=True)
        if (offer is None and reason == REASON_NO_DOMAIN
                and detail_budget > 0 and not detail_blocked):
            # Titre insuffisant et snippet tronqué : lire le texte complet
            # avant de rejeter : un titre générique peut cacher des missions
            # spécifiques à l'un des domaines actifs.
            detail_budget -= 1
            full_text, blocked = fetch_apec_detail_description(number)
            if blocked:
                # L'endpoint détail bloque de façon systématique (403/429) :
                # les appels suivants échoueraient identiquement, autant ne
                # pas les tenter et garder le budget informatif exact.
                detail_blocked = True
            if full_text:
                offer, reason = make_offer(*args, confirmed_internship=True,
                                           description=full_text,
                                           domains=domains, active_ids=active_ids,
                                           region_id=region_id, regions=regions,
                                           freshness_verified=True)
        register_offer(status, offers, offer, reason)
    if detail_blocked:
        status.note = "lectures de détail APEC bloquées (403/429)"
    elif detail_budget == 0:
        status.note = f"budget de {APEC_DETAIL_MAX_CALLS} lectures de détail épuisé"

    status.duration_s = round(time.monotonic() - started, 1)
    if failed == len(queries):
        status.status = "blocked" if status.http_error.startswith("HTTP") else "error"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# ============================================================
# SOURCE 6 : Adzuna (API officielle gratuite)
# ============================================================

def fetch_adzuna_all(region_id: str = DEFAULT_REGION_ID,
                     region_config: dict | None = None,
                     regions: dict | None = None,
                     domains: dict | None = None,
                     active_ids: list[str] | None = None) -> tuple[list[dict], SourceStatus]:
    regions = regions or REGIONS
    domains = domains or DOMAINS
    region_config = region_config or regions[region_id]
    status = source_status("Adzuna", region_id, regions)
    started = time.monotonic()
    # L'adaptateur existant utilise l'index Adzuna /fr. Le catalogue demandé
    # ne fournit pas d'identifiant Adzuna pour les autres pays : ne jamais
    # attribuer par erreur une offre française à une autre région.
    if region_id != DEFAULT_REGION_ID:
        status.status = "not_applicable_region"
        status.note = "connecteur Adzuna actuel limité à l'index France"
        log_collection_summary(status)
        return [], status
    app_id = os.environ.get("ADZUNA_APP_ID")
    app_key = os.environ.get("ADZUNA_APP_KEY")
    if not app_id or not app_key:
        status.status = "disabled_missing_credentials"
        status.note = "secrets ADZUNA_APP_ID / ADZUNA_APP_KEY absents"
        log_collection_summary(status)
        return [], status

    offers: dict[str, dict] = {}
    remote_seen: set[str] = set()
    consecutive_blocks = attempted = failed = 0
    for query in active_queries(domains, active_ids):
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            status.note = "circuit breaker : requêtes restantes ignorées"
            break
        attempted += 1
        query_succeeded = False
        stale_pages = 0
        for page in range(1, MAX_SOURCE_PAGES + 1):
            try:
                resp = requests.get(
                    f"https://api.adzuna.com/v1/api/jobs/fr/search/{page}",
                    params={
                        "app_id": app_id, "app_key": app_key,
                        "what": query, "where": region_config["label"],
                        "results_per_page": ADZUNA_PAGE_SIZE,
                        "sort_by": "date", "max_days_old": 1,
                        "content-type": "application/json",
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                payload = resp.json()
                results = payload.get("results", [])
            except Exception as exc:
                code = block_code(exc)
                if code:
                    consecutive_blocks += 1
                    status.http_error = f"HTTP {code}"
                else:
                    status.http_error = status.http_error or safe_error(exc)[:200]
                print(f"[WARN] Adzuna '{query}' page {page} a échoué : {safe_error(exc)}",
                      file=sys.stderr)
                break
            query_succeeded = True
            consecutive_blocks = 0
            status.pages_fetched += 1
            status.raw_count += len(results)
            print(f"[INFO] Adzuna '{query}' page {page} : "
                  f"{len(results)} résultats bruts")
            if not results:
                break
            page_keys = {
                clean_text(r.get("id") or r.get("redirect_url")) for r in results
            } - {""}
            new_keys = page_keys - remote_seen
            remote_seen.update(page_keys)
            stale_pages = stale_pages + 1 if not new_keys else 0
            for r in results:
                # max_days_old=1 filtre déjà la fraîcheur côté serveur (en
                # jours calendaires) : re-rejeter localement à 24 h glissantes
                # écartait des offres limites pourtant garanties récentes par
                # la source (85 rejets constatés sur un run sain) — même
                # logique que le hours_old de JobSpy.
                offer, reason = make_offer(
                    r.get("title"), (r.get("company") or {}).get("display_name"),
                    (r.get("location") or {}).get("display_name"),
                    r.get("redirect_url"), "Adzuna", r.get("created") or "",
                    description=clean_text(r.get("description")),
                    domains=domains, active_ids=active_ids,
                    region_id=region_id, regions=regions,
                    freshness_verified=True,
                )
                register_offer(status, offers, offer, reason)
            total = int(payload.get("count") or 0)
            if (len(results) < ADZUNA_PAGE_SIZE
                    or (total and page * ADZUNA_PAGE_SIZE >= total)
                    or stale_pages >= MAX_STALE_PAGES):
                break
            page_dates = [parse_offer_date(r.get("created")) for r in results]
            if (page_dates and all(page_dates)
                    and min(page_dates) < datetime.now(timezone.utc)
                    - timedelta(hours=OFFER_WINDOW_HOURS)):
                break
        if not query_succeeded:
            failed += 1

    status.duration_s = round(time.monotonic() - started, 1)
    if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS or (
            attempted and failed == attempted and status.http_error.startswith("HTTP")):
        status.status = "blocked"
    elif attempted and failed == attempted:
        status.status = "error"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


def load_rotation_state(path: Path = LINKEDIN_POSTS_ROTATION_FILE) -> dict:
    """État persisté d'une source rotative ; absent ou corrompu = vide."""
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_rotation_index(path: Path = LINKEDIN_POSTS_ROTATION_FILE) -> int:
    """Curseur de rotation générique ; absent ou corrompu = repart à zéro."""
    try:
        return max(0, int(load_rotation_state(path).get("next_index", 0)))
    except (TypeError, ValueError):
        return 0


def save_rotation_index(index: int, path: Path = LINKEDIN_POSTS_ROTATION_FILE,
                        ran_at: datetime | None = None) -> None:
    """Enregistre le curseur, et l'heure du passage si des crédits ont été
    dépensés (sinon l'heure précédente est conservée)."""
    payload = {"next_index": max(0, int(index))}
    last_run_at = (ran_at.astimezone(timezone.utc).isoformat(timespec="seconds")
                   if ran_at else load_rotation_state(path).get("last_run_at"))
    if last_run_at:
        payload["last_run_at"] = last_run_at
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def tavily_run_deferral(path: Path, now: datetime) -> str:
    """Raison de différer une source Tavily, ou "" si elle peut tourner."""
    last = _store_datetime(str(load_rotation_state(path).get("last_run_at") or ""))
    if last is None:
        return ""
    next_at = last + timedelta(hours=TAVILY_MIN_INTERVAL_HOURS)
    if now >= next_at:
        return ""
    return (f"prochain passage après le {next_at:%d/%m à %H:%M} UTC — "
            f"au plus un passage toutes les {TAVILY_MIN_INTERVAL_HOURS} h "
            "(quota gratuit Tavily, 1000 recherches/mois)")


# ============================================================
# SOURCE 6 : The Muse (API officielle, filtre stage natif)
# ============================================================

THE_MUSE_ENDPOINT = "https://www.themuse.com/api/public/jobs"


def fetch_the_muse_all(region_id: str = DEFAULT_REGION_ID,
                       region_config: dict | None = None,
                       regions: dict | None = None,
                       domains: dict | None = None,
                       active_ids: list[str] | None = None) -> tuple[list[dict], SourceStatus]:
    """The Muse : API officielle avec filtre serveur natif ``level=Internship``.

    Contrairement aux autres sources, aucune requête par mot-clé n'est
    nécessaire : le filtre ``level=Internship`` cible déjà exactement les
    stages (confirmation équivalente au filtre stage natif d'APEC), et
    chaque page couvre l'ensemble du catalogue pour la région — le scoring
    par domaine s'applique ensuite localement, comme pour APEC. Aucune clé
    n'est requise (500 requêtes/heure) ; ``THEMUSE_API_KEY`` est optionnel
    et relève seulement la limite à 3600/heure.
    """
    regions = regions or REGIONS
    domains = domains or DOMAINS
    region_config = region_config or regions[region_id]
    status = source_status("The Muse", region_id, regions)
    started = time.monotonic()
    if region_id != DEFAULT_REGION_ID:
        status.status = "not_applicable_region"
        status.note = "connecteur The Muse actuel limité à la France"
        log_collection_summary(status)
        return [], status

    api_key = os.environ.get("THEMUSE_API_KEY", "").strip()
    offers: dict[str, dict] = {}
    seen_ids: set[str] = set()
    consecutive_blocks = 0
    attempted_pages = failed_pages = 0
    stale_pages = 0
    page = 0
    while page < MAX_SOURCE_PAGES:
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            status.note = "circuit breaker : pages restantes ignorées"
            break
        attempted_pages += 1
        params: dict[str, str | int] = {
            "page": page, "location": region_config["label"],
            "level": "Internship",
        }
        if api_key:
            params["api_key"] = api_key
        try:
            resp = requests.get(
                THE_MUSE_ENDPOINT, params=params, timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("results", [])
        except Exception as exc:
            failed_pages += 1
            code = block_code(exc)
            if code:
                consecutive_blocks += 1
                status.http_error = f"HTTP {code}"
            else:
                consecutive_blocks = 0
                status.http_error = status.http_error or safe_error(exc)[:200]
            print(f"[WARN] The Muse page {page} a échoué : {safe_error(exc)}", file=sys.stderr)
            break

        consecutive_blocks = 0
        status.pages_fetched += 1
        status.raw_count += len(results)
        print(f"[INFO] The Muse page {page} : {len(results)} résultats bruts")
        if not results:
            break
        page_ids = {str(item.get("id") or "") for item in results} - {""}
        new_ids = page_ids - seen_ids
        seen_ids.update(page_ids)
        stale_pages = stale_pages + 1 if not new_ids else 0
        for item in results:
            company = clean_text((item.get("company") or {}).get("name"))
            location_entries = item.get("locations") or []
            location = clean_text(
                location_entries[0].get("name") if location_entries else ""
            ) or region_config["label"]
            url = clean_text((item.get("refs") or {}).get("landing_page"))
            offer, reason = make_offer(
                item.get("name"), company, location, url, "The Muse",
                item.get("publication_date") or "",
                confirmed_internship=True,
                description=clean_text(item.get("contents")),
                domains=domains, active_ids=active_ids,
                region_id=region_id, regions=regions,
                # The Muse n'a pas de paramètre hours_old : chaque run relit
                # tout le catalogue courant des offres "Internship" encore
                # ouvertes, quelle que soit leur date de publication d'origine
                # (souvent bien antérieure à 24h). Sans cet indicateur, 100 %
                # des résultats étaient rejetés "plus de 24 heures" alors que
                # l'API confirme qu'ils sont toujours actifs à l'instant du
                # run — même logique que JobSpy (LinkedIn/Indeed) ci-dessus.
                freshness_verified=True,
            )
            register_offer(status, offers, offer, reason)
        page_count = int(payload.get("page_count") or 0)
        page += 1
        if (page_count and page >= page_count) or stale_pages >= MAX_STALE_PAGES:
            break

    status.duration_s = round(time.monotonic() - started, 1)
    if attempted_pages and failed_pages == attempted_pages and status.http_error.startswith("HTTP"):
        status.status = "blocked"
    elif attempted_pages and failed_pages == attempted_pages:
        status.status = "error"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# ============================================================
# SOURCE 8 : France Travail (API officielle Offres d'emploi v2)
# ============================================================

def ft_token(client_id: str, client_secret: str) -> str | None:
    try:
        resp = requests.post(
            "https://entreprise.francetravail.fr/connexion/oauth2/access_token?realm=%2Fpartenaire",
            data={"grant_type": "client_credentials", "client_id": client_id,
                  "client_secret": client_secret,
                  "scope": "api_offresdemploiv2 o2dsoffre"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()["access_token"]
    except Exception as exc:
        # Ne jamais inclure client_id / client_secret dans les logs.
        print(f"[WARN] Auth France Travail échouée : {type(exc).__name__} {block_code(exc) or ''}",
              file=sys.stderr)
        return None


def fetch_france_travail_all(region_id: str = DEFAULT_REGION_ID,
                             region_config: dict | None = None,
                             regions: dict | None = None,
                             domains: dict | None = None,
                             active_ids: list[str] | None = None) -> tuple[list[dict], SourceStatus]:
    regions = regions or REGIONS
    domains = domains or DOMAINS
    region_config = region_config or regions[region_id]
    status = source_status("France Travail", region_id, regions)
    started = time.monotonic()
    if not region_config["france_travail_available"]:
        status.status = "not_applicable_region"
        status.note = "France Travail est une API nationale française"
        status.duration_s = round(time.monotonic() - started, 1)
        print(f"[INFO] France Travail · {status.region_label} : non applicable à cette région")
        log_collection_summary(status)
        return [], status
    client_id = os.environ.get("FT_CLIENT_ID")
    client_secret = os.environ.get("FT_CLIENT_SECRET")
    if not client_id or not client_secret:
        status.status = "disabled_missing_credentials"
        status.note = "secrets FT_CLIENT_ID / FT_CLIENT_SECRET absents"
        log_collection_summary(status)
        return [], status

    token = ft_token(client_id, client_secret)
    if not token:
        status.status = "error"
        status.note = "authentification OAuth échouée (voir logs)"
        status.duration_s = round(time.monotonic() - started, 1)
        log_collection_summary(status)
        return [], status

    offers: dict[str, dict] = {}
    remote_seen: set[str] = set()
    consecutive_blocks = attempted = failed = 0
    queries = list(dict.fromkeys(
        source_keywords(query) for query in
        active_queries(domains, active_ids) + extended_queries(domains, active_ids)
    ))
    for query in queries:
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            status.note = "circuit breaker : requêtes restantes ignorées"
            break
        attempted += 1
        query_succeeded = False
        stale_pages = 0
        for page in range(MAX_SOURCE_PAGES):
            start = page * FRANCE_TRAVAIL_PAGE_SIZE
            end = start + FRANCE_TRAVAIL_PAGE_SIZE - 1
            try:
                resp = requests.get(
                    "https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search",
                    headers={"Authorization": f"Bearer {token}"},
                    # Stage natif + publications du dernier jour ; le filtre
                    # local UTC reste l'autorité à la seconde près.
                    params={"motsCles": query, "natureContrat": "FS",
                            "publieeDepuis": 1, "sort": "1",
                            "range": f"{start}-{end}"},
                    timeout=REQUEST_TIMEOUT,
                )
                status.pages_fetched += 1
                if resp.status_code == 204:
                    results = []
                else:
                    resp.raise_for_status()
                    results = resp.json().get("resultats", [])
            except Exception as exc:
                code = block_code(exc)
                if code:
                    consecutive_blocks += 1
                    status.http_error = f"HTTP {code}"
                else:
                    status.http_error = status.http_error or safe_error(exc)[:200]
                print(f"[WARN] France Travail '{query}' page {page + 1} "
                      f"a échoué : {safe_error(exc)}", file=sys.stderr)
                break
            query_succeeded = True
            consecutive_blocks = 0
            status.raw_count += len(results)
            print(f"[INFO] France Travail '{query}' page {page + 1} : "
                  f"{len(results)} résultats bruts")
            if not results:
                break
            page_keys = {clean_text(r.get("id")) for r in results} - {""}
            new_keys = page_keys - remote_seen
            remote_seen.update(page_keys)
            stale_pages = stale_pages + 1 if not new_keys else 0
            for r in results:
                url = (r.get("origineOffre") or {}).get("urlOrigine") or \
                      f"https://candidat.francetravail.fr/offres/recherche/detail/{r.get('id')}"
                # Comme APEC/The Muse : l'API ne renvoie que des offres
                # publiées et ouvertes ; dateCreation ancienne ne vaut jamais
                # rejet (68/71 offres rejetées "plus de 24 heures" sur un run
                # sain avant ce correctif).
                offer, reason = make_offer(
                    r.get("intitule"), (r.get("entreprise") or {}).get("nom"),
                    (r.get("lieuTravail") or {}).get("libelle"),
                    url, "France Travail", r.get("dateCreation") or "",
                    confirmed_internship=True,
                    description=clean_text(r.get("description")),
                    domains=domains, active_ids=active_ids,
                    region_id=region_id, regions=regions,
                    freshness_verified=True,
                )
                register_offer(status, offers, offer, reason)
            content_range = resp.headers.get("Content-Range", "")
            total_match = re.search(r"/(\d+)$", content_range)
            total = int(total_match.group(1)) if total_match else 0
            if (len(results) < FRANCE_TRAVAIL_PAGE_SIZE
                    or (total and end + 1 >= total)
                    or stale_pages >= MAX_STALE_PAGES):
                break
            page_dates = [parse_offer_date(r.get("dateCreation")) for r in results]
            if (page_dates and all(page_dates)
                    and min(page_dates) < datetime.now(timezone.utc)
                    - timedelta(hours=OFFER_WINDOW_HOURS)):
                break
        if not query_succeeded:
            failed += 1

    status.duration_s = round(time.monotonic() - started, 1)
    if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS or (
            attempted and failed == attempted and status.http_error.startswith("HTTP")):
        status.status = "blocked"
    elif attempted and failed == attempted:
        status.status = "error"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# ============================================================
# SOURCE 9 : LinkedIn Posts (X-ray public, jamais LinkedIn directement)
# ============================================================

def linkedin_posts_query_plan(
        domains: dict | None = None, active_ids: list[str] | None = None,
        *, start_index: int = 0,
        budget: int = LINKEDIN_POSTS_QUERY_BUDGET) -> tuple[list[str], int]:
    """Sous-ensemble rotatif et déterministe du catalogue, sans écriture."""
    queries = active_queries(domains, active_ids)
    if not queries or budget <= 0:
        return [], start_index
    count = min(budget, len(queries))
    start_index = start_index % len(queries)
    plan = [queries[(start_index + i) % len(queries)] for i in range(count)]
    next_index = (start_index + count) % len(queries)
    return plan, next_index


POST_UNINFORMATIVE_TITLE_RE = re.compile(r"^\s*(?:#|post\s+de\s)|linkedin\s*$", re.I)
POST_SNIPPET_NOISE_RE = re.compile(r"aucune description alternative pour cette image", re.I)


def post_display_title(title: str, snippet: str, limit: int = 110) -> str:
    """Titre lisible pour une carte : le début du post plutôt que des hashtags
    ou « Post de X - LinkedIn ». Le scoring et l'identifiant restent calculés
    sur le titre d'origine."""
    if not POST_UNINFORMATIVE_TITLE_RE.search(title or ""):
        return title
    text = " ".join(POST_SNIPPET_NOISE_RE.sub(" ", snippet or "").split())
    if not text:
        return title
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def _build_linkedin_posts_provider(timeout: float, region_hint: str = "France"):
    """Tavily puis Exa (API officielles) selon les clés fournies.

    Tavily est prioritaire : son plan gratuit se renouvelle chaque mois
    (1000 crédits), là où les crédits d'essai Exa sont à usage unique
    (épuisement constaté en production, HTTP 402). DuckDuckGo reste le
    repli final, mais mesuré en conditions réelles il soumet
    systématiquement ces requêtes à son défi anti-bot (HTTP 202,
    « anomaly-modal ») — jamais contourné, seulement détecté.
    """
    provider = FallbackXRayProvider(
        DuckDuckGoHtmlProvider(timeout=timeout),
        DuckDuckGoLiteProvider(timeout=timeout),
    )
    exa_key = os.environ.get("EXA_API_KEY", "").strip()
    if exa_key:
        provider = FallbackXRayProvider(
            ExaProvider(exa_key, timeout=timeout, region_hint=region_hint),
            provider,
        )
    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if tavily_key:
        provider = FallbackXRayProvider(
            TavilyProvider(tavily_key, timeout=timeout, region_hint=region_hint,
                           search_depth="advanced"),
            provider,
        )
    return provider


def fetch_linkedin_posts_all(region_id: str = DEFAULT_REGION_ID,
                             region_config: dict | None = None,
                             regions: dict | None = None,
                             domains: dict | None = None,
                             active_ids: list[str] | None = None,
                             provider=None,
                             rotation_path: Path = LINKEDIN_POSTS_ROTATION_FILE,
                             now: datetime | None = None
                             ) -> tuple[list[dict], SourceStatus]:
    """Posts LinkedIn publics indexés par un moteur de recherche — jamais LinkedIn.

    Ce connecteur n'ouvre jamais linkedin.com : il lit uniquement ce qu'un
    moteur de recherche public (Tavily, Exa, ou DuckDuckGo en repli) expose
    déjà sur les URLs de posts publics. Le budget par run reste prudent et
    rotatif (rotation persistée). Une offre sans fraîcheur vérifiable — ni
    date précise, ni fenêtre garantie côté moteur — est rejetée plutôt que
    conservée par précaution.
    """
    regions = regions or REGIONS
    domains = domains or DOMAINS
    region_config = region_config or regions[region_id]
    skipped = local_source_status("LinkedIn Posts", region_id, region_config, regions)
    if skipped:
        skipped.note = ("posts LinkedIn quasi absents de l'index du moteur pour "
                        f"{region_config['label']} (mesuré le 26/11/2026)")
        return [], skipped
    status = source_status("LinkedIn Posts", region_id, regions)
    started = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    deferral = tavily_run_deferral(rotation_path, now)
    if deferral:
        # Trop tôt depuis le dernier passage : aucune requête, aucun crédit,
        # rotation intacte. Le statut reste neutre pour ne jamais faire
        # disparaître les offres des passages précédents.
        status.status = "deferred"
        status.note = deferral
        log_collection_summary(status)
        return [], status

    start_index = load_rotation_index(rotation_path)
    plan, next_index = linkedin_posts_query_plan(
        domains, active_ids, start_index=start_index,
    )
    print(f"[INFO] LinkedIn Posts : rotation {len(plan)}/"
          f"{len(active_queries(domains, active_ids))} requêtes "
          f"(curseur {start_index} → {next_index})")
    if not plan:
        status.finalize()
        log_collection_summary(status)
        save_rotation_index(next_index, rotation_path)
        return [], status

    provider = provider or _build_linkedin_posts_provider(
        REQUEST_TIMEOUT, region_hint=region_config["label"],
    )

    offers: dict[str, dict] = {}
    consecutive_blocks = 0
    for index, raw_query in enumerate(plan):
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            # Conserver le détail des échecs providers déjà collecté : c'est
            # lui qui porte la cause primaire (ex. crédits Exa épuisés).
            breaker = "circuit breaker : requêtes restantes ignorées"
            status.note = f"{status.note} · {breaker}"[:220] if status.note else breaker
            break
        term = source_keywords(raw_query)
        host = LINKEDIN_POST_HOSTS[index % len(LINKEDIN_POST_HOSTS)]
        query = f'site:{host}/posts "stage" "{term}"'
        query_seen: set[str] = set()
        for page in range(1, LINKEDIN_POSTS_MAX_PAGES + 1):
            try:
                results = provider.search(query, freshness="d", page=page, max_results=30)
            except XRayBlockedError as exc:
                consecutive_blocks += 1
                code = getattr(exc, "status_code", None)
                status.http_error = f"HTTP {code}" if code else "moteur bloqué"
                # L'exception levée par la chaîne de providers est celle du
                # DERNIER repli (souvent le 202 DuckDuckGo) : détailler chaque
                # tentative pour que le dashboard montre la cause primaire
                # (ex. crédits Exa épuisés), pas seulement l'échec du repli.
                attempts = getattr(provider, "last_attempts", None)
                if attempts:
                    failures = [
                        f"{a['provider']}: {a.get('error', a.get('outcome', '?'))}"
                        for a in attempts if a.get("outcome") != "success"
                    ]
                    if failures:
                        status.note = " · ".join(failures)[:220]
                print(f"[WARN] LinkedIn Posts '{query}' page {page} bloquée : {safe_error(exc)}",
                      file=sys.stderr)
                break
            except XRayTimeoutError as exc:
                status.http_error = safe_error(exc)[:200]
                print(f"[WARN] LinkedIn Posts '{query}' page {page} timeout : {safe_error(exc)}",
                      file=sys.stderr)
                break
            except XRayProviderError as exc:
                status.http_error = status.http_error or safe_error(exc)[:200]
                print(f"[WARN] LinkedIn Posts '{query}' page {page} a échoué : {safe_error(exc)}",
                      file=sys.stderr)
                break

            consecutive_blocks = 0
            status.pages_fetched += 1
            status.raw_count += len(results)
            print(f"[INFO] LinkedIn Posts '{query}' page {page} : "
                  f"{len(results)} résultats bruts")
            if not results:
                break
            page_ids = {result.external_id for result in results}
            if page_ids and page_ids.issubset(query_seen):
                break
            query_seen.update(page_ids)
            for result in results:
                if not is_relevant_internship_post(result):
                    status.add_reject(REASON_NOT_INTERNSHIP)
                    continue
                date_value = (
                    result.published_at.isoformat()
                    if result.published_at is not None else ""
                )
                # Fraîcheur : soit une date précise parsée depuis l'extrait,
                # soit une fenêtre garantie côté moteur (time_range=day de
                # Tavily) — même mécanique que hours_old de JobSpy. Sans
                # l'une ni l'autre, rejet plutôt que conservation.
                source_fresh = bool(getattr(result, "source_fresh", False))
                offer, reason = make_offer(
                    result.title, result.author or "Post LinkedIn",
                    region_config["label"], result.url, "LinkedIn Posts",
                    date_value, confirmed_internship=True,
                    description=result.snippet, domains=domains,
                    active_ids=active_ids, region_id=region_id, regions=regions,
                    freshness_verified=source_fresh,
                    reject_missing_date=not source_fresh,
                    # Posts de recruteurs : hashtags et phrases (« #data »,
                    # « recrute des stagiaires PFE en IT, data ») comme sur
                    # les sites marocains.
                    scoring=LINKEDIN_POSTS_SCORING,
                )
                if offer is not None:
                    offer["title"] = post_display_title(result.title, result.snippet)
                register_offer(status, offers, offer, reason)
            if len(results) < 30:
                break

    status.duration_s = round(time.monotonic() - started, 1)
    if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
        status.status = "blocked"
    else:
        status.finalize()
    log_collection_summary(status)
    save_rotation_index(next_index, rotation_path, ran_at=now)
    return list(offers.values()), status


# ============================================================
# SOURCES LOCALES MAROC : Dreamjob (RSS) et Sites Maroc (Tavily)
# ============================================================

def local_source_status(source: str, region_id: str, region_config: dict,
                        regions: dict) -> SourceStatus | None:
    """Statut « non applicable » si la région n'active pas cette source."""
    if source in region_config.get("local_sources", []):
        return None
    status = source_status(source, region_id, regions)
    status.status = "not_applicable_region"
    status.note = f"source locale non activée pour {region_config['label']}"
    log_collection_summary(status)
    return status


# Les deux sources marocaines publient des titres et résumés éditoriaux
# (« Saham Bank recrute des stagiaires PFE en IT, data et risques ») : le mot
# « data » seul y est le signal métier, « recrute »/« recrutement » figure dans
# presque chaque titre, et le résumé d'une ou deux phrases est trop court pour
# exiger trois mots positifs. Mesuré sur 60 annonces Dreamjob réelles.
MAROC_LOCAL_SCORING = {
    "extra_positive": ["data"],
    "ignore_negative": ["recrutement"],
    "description_only_min_positives": 1,
}
# Posts LinkedIn : le titre (« Post de CIRCET MOROCCO », hashtags) ne porte
# pas le métier et un post long cite en passant des négatifs (commercial,
# finance…). Mesuré le 26/11/2026 sur 8 posts Maroc : seuil 1 avec au moins
# un positif dans le texte retient Expleo, Circet « Stage PFE – Data » et
# Sofrecom, et rejette toujours le candidat, le billet d'opinion et l'article
# RH (scores ≤ -1).
LINKEDIN_POSTS_SCORING = {**MAROC_LOCAL_SCORING, "score_threshold": 1}
MOROCCAN_CITIES = (
    "Casablanca", "Rabat", "Tanger", "Marrakech", "Fès", "Agadir", "Kénitra",
    "Meknès", "Oujda", "Tétouan", "Mohammedia", "Benguerir", "El Jadida",
    "Settat", "Nador", "Bouskoura", "Témara", "Salé", "Berrechid", "Laâyoune",
)


def moroccan_city(text: str, default: str = "Maroc") -> str:
    for city in MOROCCAN_CITIES:
        if keyword_matches(text, city):
            return f"{city}, Maroc"
    return default


DREAMJOB_FEED = "https://www.dreamjob.ma/stage/feed/"
DREAMJOB_MAX_PAGES = 2
# Identifie le radar auprès du site ; le flux RSS est autorisé par son
# robots.txt (seules /?s=, /wp-admin et /wp-json sont interdites).
RADAR_USER_AGENT = "radar-stage/1.0 (+https://neyos10.github.io/radar-stage-france/)"
DREAMJOB_FOOTER_RE = re.compile(r"L['’]article .*? est apparu en premier sur .*$", re.S)
DREAMJOB_COMPANY_RE = re.compile(r"^(?P<company>.+?)\s+Emploi et Recrutement$", re.I)


def parse_dreamjob_feed(xml_text: str) -> list[dict]:
    """Articles du flux RSS Dreamjob « Stages » : titre, lien, date, résumé."""
    root = ET.fromstring(xml_text)
    items = []
    for item in root.iter("item"):
        categories = [clean_text(c.text) for c in item.findall("category")]
        company = next((m.group("company") for m in
                        (DREAMJOB_COMPANY_RE.match(c) for c in categories) if m), "")
        description = re.sub(r"<[^>]+>", " ", html.unescape(item.findtext("description") or ""))
        items.append({
            "title": html.unescape(clean_text(item.findtext("title"))),
            "url": clean_text(item.findtext("link")),
            "date": clean_text(item.findtext("pubDate")),
            "description": " ".join(DREAMJOB_FOOTER_RE.sub("", description).split()),
            "company": company,
        })
    return items


def rss_date_iso(value: str) -> str:
    try:
        return parsedate_to_datetime(value).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ""


def fetch_dreamjob_all(region_id: str = "maroc",
                       region_config: dict | None = None,
                       regions: dict | None = None,
                       domains: dict | None = None,
                       active_ids: list[str] | None = None,
                       now: datetime | None = None) -> tuple[list[dict], SourceStatus]:
    """Dreamjob.ma, rubrique « Stages » : actualité des stages au Maroc.

    Une requête RSS par run (deux si la première page reste dans la
    fenêtre). Les annonces gardent leur date de publication et restent
    éligibles ``days_window`` jours, comme sur le dashboard.
    """
    regions = regions or REGIONS
    region_config = region_config or regions[region_id]
    skipped = local_source_status("Dreamjob", region_id, region_config, regions)
    if skipped:
        return [], skipped
    status = source_status("Dreamjob", region_id, regions)
    started = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_start = now - timedelta(days=MAX_OFFER_AGE_DAYS)
    offers: dict[str, dict] = {}
    for page in range(1, DREAMJOB_MAX_PAGES + 1):
        try:
            resp = requests.get(DREAMJOB_FEED, params={"paged": page} if page > 1 else None,
                                headers={"User-Agent": RADAR_USER_AGENT},
                                timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            if not resp.text.lstrip().startswith("<?xml"):
                # Mesuré sur GitHub Actions : le site renvoie une page HTML
                # (pare-feu sur les IP de datacenter) au lieu du flux. Jamais
                # contourné ; Sites Maroc couvre dreamjob.ma via Tavily.
                raise RuntimeError("HTTP 403 réponse non RSS (pare-feu probable)")
            items = parse_dreamjob_feed(resp.text)
        except Exception as exc:
            code = block_code(exc)
            status.http_error = f"HTTP {code}" if code else safe_error(exc)[:200]
            if page == 1:
                status.status = "blocked" if code else "error"
                if code:
                    status.note = "flux filtré depuis ce serveur — couvert par Sites Maroc"
            print(f"[WARN] Dreamjob page {page} a échoué : {safe_error(exc)}", file=sys.stderr)
            break
        status.pages_fetched += 1
        status.raw_count += len(items)
        print(f"[INFO] Dreamjob page {page} : {len(items)} résultats bruts")
        for item in items:
            offer, reason = make_offer(
                item["title"], item["company"] or "Entreprise (voir l'annonce)",
                moroccan_city(item["title"] + " " + item["description"]),
                item["url"], "Dreamjob", rss_date_iso(item["date"]),
                confirmed_internship=True, description=item["description"],
                domains=domains, active_ids=active_ids,
                region_id=region_id, regions=regions, now=now,
                max_age_hours=MAX_OFFER_AGE_DAYS * 24, scoring=MAROC_LOCAL_SCORING,
            )
            register_offer(status, offers, offer, reason)
        dates = [_store_datetime(rss_date_iso(item["date"])) for item in items]
        if not items or any(d is None or d < window_start for d in dates):
            break
    status.duration_s = round(time.monotonic() - started, 1)
    status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# Stagiaires.ma, lu directement dans le respect de son robots.txt :
# « User-Agent: * » autorise tout sauf /api/ et les URL à paramètres (?), avec
# Crawl-delay: 1. Découverte par le sitemap des offres (prévu pour ça), puis
# lecture des seules pages nouvelles ou modifiées, une requête toutes les
# STAGIAIRES_DELAY_S secondes. Chaque page porte un JobPosting schema.org.
STAGIAIRES_SITEMAP = "https://www.stagiaires.ma/offre-sitemap.xml"
STAGIAIRES_CACHE_FILE = Path("data/stagiaires_cache.json")
STAGIAIRES_DELAY_S = 1.1
STAGIAIRES_MAX_FETCH = 200   # plafond technique par run (~3 min au pire)
STAGIAIRES_OFFER_RE = re.compile(r"^https://www\.stagiaires\.ma/stage-emploi-maroc/\d+[^?#]*$")
STAGIAIRES_SCORING = {"extra_positive": ["data"], "ignore_negative": ["recrutement"]}
JSONLD_RE = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)


def parse_stagiaires_sitemap(xml_text: str) -> list[tuple[str, str]]:
    """(URL d'offre, lastmod ISO) du sitemap des offres."""
    root = ET.fromstring(xml_text)
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    entries = []
    for url in root.findall("sm:url", ns):
        loc = clean_text(url.findtext("sm:loc", namespaces=ns))
        lastmod = clean_text(url.findtext("sm:lastmod", namespaces=ns))
        if STAGIAIRES_OFFER_RE.match(loc):
            entries.append((loc, lastmod))
    return entries


def parse_jobposting(page_html: str) -> dict | None:
    """Champs utiles du JobPosting schema.org d'une page d'offre."""
    for block in JSONLD_RE.findall(page_html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        candidates = data if isinstance(data, list) else data.get("@graph", [data])
        for item in candidates:
            if not isinstance(item, dict) or item.get("@type") != "JobPosting":
                continue
            organization = item.get("hiringOrganization") or {}
            location = item.get("jobLocation") or {}
            if isinstance(location, list):
                location = location[0] if location else {}
            address = (location.get("address") or {}) if isinstance(location, dict) else {}
            description = re.sub(r"<[^>]+>", " ", html.unescape(str(item.get("description") or "")))
            employment = item.get("employmentType") or ""
            if isinstance(employment, list):
                employment = " ".join(str(value) for value in employment)
            country = address.get("addressCountry") or ""
            if isinstance(country, dict):
                country = country.get("name") or ""
            return {
                "title": clean_text(item.get("title")),
                "company": clean_text(organization.get("name") if isinstance(organization, dict) else ""),
                "city": clean_text(address.get("addressLocality")),
                "country": clean_text(str(country)),
                "employment_type": clean_text(str(employment)),
                "date": clean_text(item.get("datePosted")),
                "valid_through": clean_text(item.get("validThrough")),
                "description": " ".join(description.split())[:4000],
            }
    return None


def set_offer_deadline(offer: dict | None, valid_through: str) -> None:
    """Date limite publiée par l'annonce (JobPosting.validThrough)."""
    deadline = _store_datetime(valid_through or "")
    if offer is not None and deadline is not None:
        offer["deadline"] = deadline.isoformat()


def load_stagiaires_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def fetch_stagiaires_all(region_id: str = "maroc",
                         region_config: dict | None = None,
                         regions: dict | None = None,
                         domains: dict | None = None,
                         active_ids: list[str] | None = None,
                         session=None,
                         cache_path: Path = STAGIAIRES_CACHE_FILE,
                         now: datetime | None = None,
                         sleep=time.sleep) -> tuple[list[dict], SourceStatus]:
    regions = regions or REGIONS
    region_config = region_config or regions[region_id]
    skipped = local_source_status("Stagiaires.ma", region_id, region_config, regions)
    if skipped:
        return [], skipped
    status = source_status("Stagiaires.ma", region_id, regions)
    started = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_start = now - timedelta(days=MAX_OFFER_AGE_DAYS)
    session = session or requests.Session()
    headers = {"User-Agent": RADAR_USER_AGENT}
    try:
        resp = session.get(STAGIAIRES_SITEMAP, headers=headers, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        entries = parse_stagiaires_sitemap(resp.text)
    except Exception as exc:
        code = block_code(exc)
        status.status = "blocked" if code else "error"
        status.http_error = f"HTTP {code}" if code else safe_error(exc)[:200]
        status.duration_s = round(time.monotonic() - started, 1)
        print(f"[WARN] Stagiaires.ma sitemap a échoué : {safe_error(exc)}", file=sys.stderr)
        log_collection_summary(status)
        return [], status
    status.pages_fetched += 1
    recent = [(url, lastmod) for url, lastmod in entries
              if (_store_datetime(lastmod) or now) >= window_start]
    recent.sort(key=lambda entry: entry[1], reverse=True)
    status.raw_count = len(recent)

    cache = load_stagiaires_cache(cache_path)
    fresh_cache: dict[str, dict] = {}
    offers: dict[str, dict] = {}
    fetched = consecutive_blocks = 0
    for url, lastmod in recent:
        cached = cache.get(url)
        posting = cached.get("posting") if cached and cached.get("lastmod") == lastmod else None
        if posting is None:
            if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
                status.note = "circuit breaker : pages restantes ignorées"
                continue
            if fetched >= STAGIAIRES_MAX_FETCH:
                status.note = f"plafond de {STAGIAIRES_MAX_FETCH} pages atteint, suite au run suivant"
                continue
            if fetched:
                sleep(STAGIAIRES_DELAY_S)
            fetched += 1
            try:
                page = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
                page.raise_for_status()
                posting = parse_jobposting(page.text)
                consecutive_blocks = 0
            except Exception as exc:
                code = block_code(exc)
                consecutive_blocks += 1 if code else 0
                status.http_error = f"HTTP {code}" if code else safe_error(exc)[:200]
                print(f"[WARN] Stagiaires.ma {url} a échoué : {safe_error(exc)}", file=sys.stderr)
                continue
            status.pages_fetched += 1
            if posting is None:
                status.add_reject("page sans JobPosting")
                continue
        fresh_cache[url] = {"lastmod": lastmod, "posting": posting}
        valid_through = _store_datetime(posting.get("valid_through", ""))
        if valid_through and valid_through < now:
            status.add_reject("offre expirée")
            continue
        city = posting.get("city")
        offer, reason = make_offer(
            posting["title"], posting["company"] or "Entreprise (voir l'annonce)",
            f"{city}, Maroc" if city else "Maroc", url, "Stagiaires.ma",
            posting.get("date") or lastmod, confirmed_internship=True,
            description=posting["description"], domains=domains, active_ids=active_ids,
            region_id=region_id, regions=regions, now=now,
            max_age_hours=MAX_OFFER_AGE_DAYS * 24, scoring=STAGIAIRES_SCORING,
        )
        set_offer_deadline(offer, posting.get("valid_through", ""))
        register_offer(status, offers, offer, reason)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(fresh_cache, ensure_ascii=False, indent=1, sort_keys=True),
                          encoding="utf-8")
    status.duration_s = round(time.monotonic() - started, 1)
    if recent and consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS and not offers:
        status.status = "blocked"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# Sites d'emploi marocains interrogés via l'index de Tavily (API officielle),
# jamais directement : ReKrute interdit le crawl de ses recherches dans son
# robots.txt et Emploi.ma oppose un anti-bot. Seules les pages d'offre
# individuelles sont retenues (pas les listes ni les « demandes de stage »).
# stagiaires.ma n'y figure plus : la source Stagiaires.ma le lit en direct.
MAROC_SITES_DOMAINS = ("rekrute.com", "emploi.ma", "dreamjob.ma")
MAROC_SITES_OFFER_URL_RE = re.compile(
    r"^https://(?:www\.)?(?:stagiaires\.ma/stage-emploi-maroc/\d+"
    r"|dreamjob\.ma/stage/[^/?#]+/?$"
    r"|rekrute\.com/(?:[a-z]{2}/)?offre-emploi-[^/]+-\d+\.html"
    r"|emploi\.ma/offre-emploi-maroc/[^/?#]+)",
    re.I,
)
MAROC_SITES_TITLE_SUFFIX_RE = re.compile(
    r"\s*[|\-–]\s*(?:Stagiaires\.ma|ReKrute(?:\.com)?|Emploi\.ma|Dreamjob(?:\.ma)?)\b.*$", re.I)
MAROC_SITES_COMPANY_RE = re.compile(r"\s+chez\s+(?P<company>[^|–\-]+?)\s*$", re.I)
# 5 requêtes × 2 créneaux = tout le catalogue data_ia (9 requêtes) chaque
# jour, soit 10 crédits/jour ; avec LinkedIn Posts (16/jour) le total reste
# à ~780 crédits/mois sur les 1000 gratuits.
MAROC_SITES_QUERY_BUDGET = 5
MAROC_SITES_ROTATION_FILE = Path("data/maroc_sites_rotation.json")


def parse_maroc_site_result(item: dict) -> dict | None:
    url = clean_text(item.get("url"))
    if not MAROC_SITES_OFFER_URL_RE.match(url):
        return None
    title = MAROC_SITES_TITLE_SUFFIX_RE.sub("", clean_text(item.get("title")))
    title = re.sub(r"^Offre d['’]emploi\s+", "", title, flags=re.I)
    company = ""
    # « … chez Entreprise » en fin de titre est la convention de Stagiaires.ma ;
    # sur Dreamjob, « chez X à Ville » est une phrase éditoriale.
    match = MAROC_SITES_COMPANY_RE.search(title) if "stagiaires.ma" in url else None
    if match:
        company = match.group("company").strip()
        title = title[:match.start()].strip()
    if not title:
        return None
    return {"title": title, "url": url.split("#")[0], "company": company,
            "description": clean_text(item.get("content"))}


def fetch_maroc_sites_all(region_id: str = "maroc",
                          region_config: dict | None = None,
                          regions: dict | None = None,
                          domains: dict | None = None,
                          active_ids: list[str] | None = None,
                          session=None,
                          rotation_path: Path = MAROC_SITES_ROTATION_FILE,
                          now: datetime | None = None) -> tuple[list[dict], SourceStatus]:
    """Offres de stage publiées sur Stagiaires.ma, ReKrute et Emploi.ma.

    Même rythme et même quota que LinkedIn Posts (Tavily gratuit) :
    ``MAROC_SITES_QUERY_BUDGET`` requêtes rotatives par créneau.
    """
    regions = regions or REGIONS
    region_config = region_config or regions[region_id]
    skipped = local_source_status("Sites Maroc", region_id, region_config, regions)
    if skipped:
        return [], skipped
    status = source_status("Sites Maroc", region_id, regions)
    started = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    deferral = tavily_run_deferral(rotation_path, now)
    if deferral:
        status.status = "deferred"
        status.note = deferral
        log_collection_summary(status)
        return [], status
    api_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not api_key:
        status.status = "disabled_missing_credentials"
        status.note = "secret TAVILY_API_KEY absent"
        log_collection_summary(status)
        return [], status

    start_index = load_rotation_index(rotation_path)
    plan, next_index = linkedin_posts_query_plan(
        domains, active_ids, start_index=start_index, budget=MAROC_SITES_QUERY_BUDGET)
    session = session or requests.Session()
    offers: dict[str, dict] = {}
    seen_urls: set[str] = set()
    failed = 0
    for raw_query in plan:
        query = f"stage PFE {source_keywords(raw_query)} Maroc"
        try:
            resp = session.post(
                "https://api.tavily.com/search",
                json={"query": query, "search_depth": "basic", "max_results": 20,
                      "include_domains": list(MAROC_SITES_DOMAINS), "time_range": "week"},
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code in {401, 402, 403, 429, 432}:
                raise RuntimeError(f"HTTP {resp.status_code if resp.status_code != 432 else 429} "
                                   f"Tavily (quota ou clé)")
            resp.raise_for_status()
            results = resp.json().get("results", [])
        except Exception as exc:
            failed += 1
            code = block_code(exc)
            status.http_error = f"HTTP {code}" if code else safe_error(exc)[:200]
            print(f"[WARN] Sites Maroc '{query}' a échoué : {safe_error(exc)}", file=sys.stderr)
            if code:
                break
            continue
        status.pages_fetched += 1
        status.raw_count += len(results)
        accepted_before = status.accepted_count
        for item in results:
            parsed = parse_maroc_site_result(item)
            if parsed is None:
                status.add_reject("page hors offre (liste, demande de stage…)")
                continue
            # Tavily renvoie parfois la même page sous un titre tronqué
            # (« … à ... ») : l'URL fait foi, pas le titre.
            url_key = re.sub(r"^https://(?:www\.)?", "", parsed["url"]).rstrip("/").casefold()
            if url_key in seen_urls:
                status.add_reject(REASON_DUPLICATE)
                continue
            seen_urls.add(url_key)
            offer, reason = make_offer(
                parsed["title"], parsed["company"] or "Entreprise (voir l'annonce)",
                moroccan_city(parsed["title"] + " " + parsed["description"]),
                parsed["url"], "Sites Maroc", "", description=parsed["description"],
                domains=domains, active_ids=active_ids, region_id=region_id,
                regions=regions, now=now, freshness_verified=True,
                scoring=MAROC_LOCAL_SCORING,
            )
            register_offer(status, offers, offer, reason)
        status.query_yield[query] = {"raw": len(results),
                                     "accepted": status.accepted_count - accepted_before}
        print(f"[INFO] Sites Maroc '{query}' : {len(results)} résultats bruts")
    status.duration_s = round(time.monotonic() - started, 1)
    if plan and failed == len(plan) or (failed and status.http_error.startswith("HTTP")):
        status.status = "blocked" if status.http_error.startswith("HTTP") else "error"
    else:
        status.finalize()
    log_collection_summary(status)
    save_rotation_index(next_index, rotation_path, ran_at=now)
    return list(offers.values()), status


# ============================================================
# ORCHESTRATION
# ============================================================

# ============================================================
# SITES CARRIÈRE LUS EN DIRECT : Postule.ma, Welcome to the Jungle,
# SmartRecruiters
# ============================================================

def load_json_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json_cache(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True),
                    encoding="utf-8")


SITEMAP_ENTRY_RE = re.compile(
    r"<loc>\s*([^<\s]+)\s*</loc>(?:\s*<lastmod>\s*([^<\s]*)\s*</lastmod>)?", re.S)


def parse_sitemap_entries(xml_text: str) -> list[tuple[str, str]]:
    """(loc, lastmod) d'un sitemap ou d'un index de sitemaps.

    Expression régulière plutôt qu'ElementTree : les sitemaps WTTJ pèsent
    3,5 Mo chacun et leur format est fixé par le protocole sitemaps.org.
    """
    return [(html.unescape(loc), lastmod or "")
            for loc, lastmod in SITEMAP_ENTRY_RE.findall(xml_text)]


def sitemap_text(response) -> str:
    body = response.content
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    return body.decode("utf-8", errors="replace")


def slug_words(slug: str) -> str:
    return " ".join(part for part in slug.split("-") if part)


# Postule.ma, lu directement dans le respect de son robots.txt (« User-agent:
# * » interdit seulement /job/apply/ et /api/docs|schema/). Ses sitemaps
# « offres des 72 dernières heures » et « des 7 derniers jours » servent la
# découverte ; le titre figurant dans l'URL, seules les annonces de stage ou
# du domaine sont ouvertes (110 sur 729 mesurées le 29/11/2026), une page
# toutes les POSTULE_DELAY_S secondes, avec cache des pages déjà lues.
# Chaque page porte un JobPosting schema.org (datePosted = date affichée
# « Publié le … » sur le site).
POSTULE_SITEMAP_INDEX = "https://www.postule.ma/api/v1/backend-sitemap-index.xml"
POSTULE_RECENT_SITEMAP_RE = re.compile(r"/backend-sitemap-jobs-(?:72h|7d)\.xml(?:\?p=\d+)?$")
POSTULE_OFFER_RE = re.compile(r"^https://www\.postule\.ma/job/(?P<slug>[a-z0-9-]+)$")
POSTULE_SLUG_ID_RE = re.compile(r"-[a-z0-9]{8}$")
POSTULE_CACHE_FILE = Path("data/postule_cache.json")
POSTULE_DELAY_S = 1.1
POSTULE_MAX_FETCH = 150
POSTULE_SCORING = STAGIAIRES_SCORING
MOROCCO_COUNTRY_VALUES = {"ma", "maroc", "morocco"}


def postule_slug_title(url: str) -> str:
    match = POSTULE_OFFER_RE.match(url)
    if not match:
        return ""
    return slug_words(POSTULE_SLUG_ID_RE.sub("", match.group("slug")))


def postule_candidate(url: str, domains: dict, active_ids: list[str] | None) -> bool:
    """Annonce à ouvrir : stage dans le titre, ou titre du domaine (une offre
    « Data Analyst » peut être un stage déclaré par son seul employmentType)."""
    title = postule_slug_title(url)
    if not title:
        return False
    if TITLE_MUST_MATCH.search(title):
        return True
    matched, _scores = score_offer_domains(title, "", domains=domains,
                                           active_ids=active_ids, overrides=POSTULE_SCORING)
    return bool(matched)


def fetch_postule_all(region_id: str = "maroc",
                      region_config: dict | None = None,
                      regions: dict | None = None,
                      domains: dict | None = None,
                      active_ids: list[str] | None = None,
                      session=None,
                      cache_path: Path = POSTULE_CACHE_FILE,
                      now: datetime | None = None,
                      sleep=time.sleep) -> tuple[list[dict], SourceStatus]:
    regions = regions or REGIONS
    domains = domains or DOMAINS
    region_config = region_config or regions[region_id]
    skipped = local_source_status("Postule.ma", region_id, region_config, regions)
    if skipped:
        return [], skipped
    status = source_status("Postule.ma", region_id, regions)
    started = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_start = now - timedelta(days=MAX_OFFER_AGE_DAYS)
    session = session or requests.Session()
    headers = {"User-Agent": RADAR_USER_AGENT}
    entries: dict[str, str] = {}
    try:
        index = session.get(POSTULE_SITEMAP_INDEX, headers=headers, timeout=REQUEST_TIMEOUT)
        index.raise_for_status()
        status.pages_fetched += 1
        sitemaps = [loc for loc, _ in parse_sitemap_entries(sitemap_text(index))
                    if POSTULE_RECENT_SITEMAP_RE.search(loc)]
        for sitemap_url in sitemaps:
            resp = session.get(sitemap_url, headers=headers, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            status.pages_fetched += 1
            for loc, lastmod in parse_sitemap_entries(sitemap_text(resp)):
                if POSTULE_OFFER_RE.match(loc):
                    entries[loc] = max(entries.get(loc, ""), lastmod)
    except Exception as exc:
        code = block_code(exc)
        status.status = "blocked" if code else "error"
        status.http_error = f"HTTP {code}" if code else safe_error(exc)[:200]
        status.duration_s = round(time.monotonic() - started, 1)
        print(f"[WARN] Postule.ma sitemap a échoué : {safe_error(exc)}", file=sys.stderr)
        log_collection_summary(status)
        return [], status

    recent = sorted(((url, lastmod) for url, lastmod in entries.items()
                     if (_store_datetime(lastmod) or now) >= window_start),
                    key=lambda entry: entry[1], reverse=True)
    status.raw_count = len(recent)
    cache = load_json_cache(cache_path)
    fresh_cache: dict[str, dict] = {}
    offers: dict[str, dict] = {}
    fetched = consecutive_blocks = 0
    for url, lastmod in recent:
        if not postule_candidate(url, domains, active_ids):
            status.add_reject(REASON_NOT_INTERNSHIP)
            continue
        cached = cache.get(url)
        posting = cached.get("posting") if cached and cached.get("lastmod") == lastmod else None
        if posting is None:
            if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
                status.note = "circuit breaker : pages restantes ignorées"
                continue
            if fetched >= POSTULE_MAX_FETCH:
                status.note = f"plafond de {POSTULE_MAX_FETCH} pages atteint, suite au run suivant"
                continue
            if fetched:
                sleep(POSTULE_DELAY_S)
            fetched += 1
            try:
                page = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
                page.raise_for_status()
                posting = parse_jobposting(page.text)
                consecutive_blocks = 0
            except Exception as exc:
                code = block_code(exc)
                consecutive_blocks += 1 if code else 0
                status.http_error = f"HTTP {code}" if code else safe_error(exc)[:200]
                print(f"[WARN] Postule.ma {url} a échoué : {safe_error(exc)}", file=sys.stderr)
                continue
            status.pages_fetched += 1
            if posting is None:
                status.add_reject("page sans JobPosting")
                continue
        fresh_cache[url] = {"lastmod": lastmod, "posting": posting}
        country = normalize_for_match(posting.get("country", ""))
        if country and country not in MOROCCO_COUNTRY_VALUES:
            status.add_reject("hors Maroc")
            continue
        valid_through = _store_datetime(posting.get("valid_through", ""))
        if valid_through and valid_through < now:
            status.add_reject("offre expirée")
            continue
        city = posting.get("city")
        offer, reason = make_offer(
            posting["title"], posting["company"] or "Entreprise (voir l'annonce)",
            f"{city}, Maroc" if city else "Maroc", url, "Postule.ma",
            posting.get("date") or lastmod,
            confirmed_internship="INTERN" in posting.get("employment_type", "").upper(),
            description=posting["description"], domains=domains, active_ids=active_ids,
            region_id=region_id, regions=regions, now=now,
            max_age_hours=MAX_OFFER_AGE_DAYS * 24, scoring=POSTULE_SCORING,
        )
        set_offer_deadline(offer, posting.get("valid_through", ""))
        register_offer(status, offers, offer, reason)

    write_json_cache(cache_path, fresh_cache)
    status.duration_s = round(time.monotonic() - started, 1)
    if recent and consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS and not offers:
        status.status = "blocked"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# Welcome to the Jungle refuse ses pages d'offre aux robots (HTTP 403 mesuré
# le 29/11/2026 avec l'user-agent du radar) : jamais contourné. Son robots.txt
# publie en revanche les sitemaps des offres (job-listings.N.xml.gz, ~90 000
# URL), dont l'URL porte le titre, l'entreprise et la ville :
#   /fr/companies/thales/jobs/stage-ingenieur-data-science-h-f_bordeaux
# Le radar s'en tient à ces sitemaps. ``lastmod`` y est une date de mise à
# jour (64 % des offres « modifiées » dans la semaine) : il sert à écarter les
# annonces dormantes, jamais à afficher une date de publication.
WTTJ_SITEMAP_INDEX = "https://www.welcometothejungle.com/sitemaps/index.xml.gz"
WTTJ_JOB_SITEMAP_RE = re.compile(r"/sitemaps/job-listings\.\d+\.xml\.gz$")
WTTJ_JOB_URL_RE = re.compile(
    r"^https://www\.welcometothejungle\.com/(?:fr|en)/companies/(?P<company>[a-z0-9-]+)"
    r"/jobs/(?P<slug>[a-z0-9-]+)_(?P<city>[a-z0-9-]+)(?:_[A-Za-z0-9_-]+)?$")
WTTJ_GENDER_SUFFIX_RE = re.compile(
    r"(?:-(?:h|f|m|w|x|nb|d|e|all|genders?)){2,4}$")
# Un titre français désigne une offre en France (ou au Maroc par sa ville) ;
# un titre seulement anglais (« Data Analyst Intern ») doit venir d'une ville
# française connue : WTTJ publie aussi New York, Londres, San Francisco…
WTTJ_FRENCH_TITLE_RE = re.compile(
    r"\b(stages?|stagiaires?|pfe|pfa|fin d etudes?)\b")
WTTJ_FOREIGN_CITIES = {
    "us", "gb", "ca", "ie", "de", "es", "it", "nl", "be", "ch", "lu", "pt", "uk",
    "london", "new-york", "san-francisco", "berlin", "austin", "mountain-view-ca",
    "toronto", "chicago", "boston", "los-angeles", "san-mateo-ca", "denver",
    "sunnyvale", "barcelona", "amsterdam", "santa-clara-ca", "palo-alto",
    "montreal", "san-jose", "cambridge", "somerville", "madrid", "el-segundo",
    "vancouver", "ottawa", "munich", "milan", "dublin", "lisbon", "lisboa",
    "brussels", "bruxelles", "geneve", "geneva", "zurich", "lausanne",
    "luxembourg", "singapore", "tokyo", "seattle", "warsaw", "prague", "vienna",
    "stockholm", "copenhagen", "hamburg", "rotterdam", "antwerp", "ghent",
    "dubai", "hong-kong", "sydney", "melbourne", "new-york-city", "atlanta",
    "miami", "dallas", "houston", "washington", "philadelphia", "montreal-qc",
}
WTTJ_FRENCH_CITIES = {
    "fr", "paris", "toulouse", "lyon", "bordeaux", "nantes", "nanterre", "lille",
    "courbevoie", "marseille", "puteaux", "grenoble", "montrouge",
    "velizy-villacoublay", "strasbourg", "neuilly-sur-seine", "issy-les-moulineaux",
    "aix-en-provence", "rennes", "montpellier", "boulogne-billancourt",
    "le-plessis-robinson", "pantin", "brest", "levallois-perret", "rouen",
    "gennevilliers", "massy", "villeurbanne", "saint-denis", "tours", "nice",
    "elancourt", "metz", "la-defense", "angers", "orleans", "caen",
    "bois-colombes", "dijon", "amiens", "cergy", "cannes", "colomiers",
    "marcq-en-baroeul", "villeneuve-d-ascq", "clichy", "saint-ouen",
    "saint-ouen-sur-seine", "ivry-sur-seine", "rueil-malmaison", "suresnes",
    "sophia-antipolis", "valbonne", "biot", "palaiseau", "saclay", "guyancourt",
    "saint-cloud", "montreuil", "vincennes", "clermont-ferrand", "reims",
    "le-mans", "nancy", "limoges", "poitiers", "pau", "toulon", "perpignan",
    "annecy", "la-plaine-saint-denis", "saint-herblain", "blagnac", "merignac",
    "sophia-antipolis-valbonne", "noisy-le-grand", "chatillon", "malakoff",
    "arcueil", "vanves", "meudon", "sevres", "saint-quentin-en-yvelines",
}
WTTJ_MOROCCAN_CITIES = {normalize_for_match(city).replace(" ", "-")
                        for city in MOROCCAN_CITIES}
WTTJ_SMALL_WORDS = {"en", "de", "des", "du", "sur", "sous", "les", "la", "le",
                    "d", "l", "aux", "et", "a"}
_WTTJ_ENTRIES_MEMO: dict[str, list[tuple[str, str]]] = {}


def wttj_city_label(city_slug: str) -> str:
    parts = city_slug.split("-")
    return "-".join(part if index and part in WTTJ_SMALL_WORDS else part.capitalize()
                    for index, part in enumerate(parts))


def wttj_company_label(company_slug: str) -> str:
    return " ".join(part.capitalize()
                    for part in re.sub(r"-\d+$", "", company_slug).split("-"))


# Le slug perd accents et majuscules : rétablis pour les mots fréquents des
# titres de stage (affichage seulement ; le scoring ignore déjà les accents).
WTTJ_ACRONYMS = {"ai", "ia", "ml", "bi", "rh", "it", "si", "sql", "etl", "llm", "rag",
                 "ui", "ux", "pfe", "pfa", "kpi", "erp", "crm", "api", "nlp", "mlops",
                 "devops", "saas", "esg", "rse", "b2b", "aws", "gcp", "sap", "cdp"}
WTTJ_ACCENTS = {
    "etudes": "études", "etude": "étude", "ingenieur": "ingénieur",
    "ingenieure": "ingénieure", "ingenierie": "ingénierie", "donnees": "données",
    "donnee": "donnée", "developpement": "développement", "developpeur": "développeur",
    "developpeuse": "développeuse", "systeme": "système", "systemes": "systèmes",
    "strategie": "stratégie", "securite": "sécurité", "generative": "générative",
    "qualite": "qualité", "methodes": "méthodes", "modele": "modèle",
    "modeles": "modèles", "reseau": "réseau", "reseaux": "réseaux",
    "detection": "détection", "prevision": "prévision",
    "charge": "chargé", "chargee": "chargée", "equipe": "équipe",
    "energie": "énergie", "electrique": "électrique", "elements": "éléments",
    "operationnelle": "opérationnelle", "operations": "opérations",
    "intelligence": "intelligence", "deploiement": "déploiement",
    "amelioration": "amélioration", "conformite": "conformité", "gestion": "gestion",
    "analyse": "analyse", "integration": "intégration", "entrepot": "entrepôt",
    "financiere": "financière", "fiabilite": "fiabilité", "credit": "crédit",
    "societe": "société", "experience": "expérience", "metier": "métier",
    "metiers": "métiers", "pre": "pré",
}


def wttj_title(slug: str, city_slug: str = "") -> str:
    slug = WTTJ_GENDER_SUFFIX_RE.sub("", slug)
    if city_slug and slug.endswith("-" + city_slug):
        slug = slug[: -len(city_slug) - 1]
    words = slug_words(slug).split()
    # « h f », « f h », « f h nb » au milieu du titre (avant la ville, etc.)
    cleaned: list[str] = []
    index = 0
    while index < len(words):
        pair = " ".join(words[index:index + 2])
        if pair in {"h f", "f h", "m f", "f m", "w m", "m w"}:
            index += 2
            while index < len(words) and words[index] in {"x", "nb", "d"}:
                index += 1
            continue
        cleaned.append(words[index])
        index += 1
    rendered = [word.upper() if word in WTTJ_ACRONYMS else WTTJ_ACCENTS.get(word, word)
                for word in cleaned]
    title = re.sub(r"\b[rR] [dD]\b", "R&D", " ".join(rendered))
    title = re.sub(r"(?<![&\w])([dlDL]) (?=[aeiouyhéèêàâîôûAEIOUYH])", r"\1'", title)
    return title[:1].upper() + title[1:]


def wttj_region(city_slug: str, title: str) -> str | None:
    if city_slug in WTTJ_MOROCCAN_CITIES:
        return "maroc"
    if city_slug in WTTJ_FOREIGN_CITIES:
        return None
    if WTTJ_FRENCH_TITLE_RE.search(normalize_for_match(title)) or city_slug in WTTJ_FRENCH_CITIES:
        return "france"
    return None


def wttj_listing_entries(session, headers: dict, status: SourceStatus,
                         now: datetime) -> list[tuple[str, str]]:
    """Toutes les offres des sitemaps WTTJ, téléchargées une fois par run
    (France et Maroc partagent la même liste)."""
    memo_key = now.strftime("%Y-%m-%dT%H")
    if memo_key in _WTTJ_ENTRIES_MEMO:
        return _WTTJ_ENTRIES_MEMO[memo_key]
    index = session.get(WTTJ_SITEMAP_INDEX, headers=headers, timeout=REQUEST_TIMEOUT)
    index.raise_for_status()
    status.pages_fetched += 1
    entries: list[tuple[str, str]] = []
    for sitemap_url, _ in parse_sitemap_entries(sitemap_text(index)):
        if not WTTJ_JOB_SITEMAP_RE.search(sitemap_url):
            continue
        resp = session.get(sitemap_url, headers=headers, timeout=REQUEST_TIMEOUT * 2)
        resp.raise_for_status()
        status.pages_fetched += 1
        entries.extend(parse_sitemap_entries(sitemap_text(resp)))
    _WTTJ_ENTRIES_MEMO.clear()
    _WTTJ_ENTRIES_MEMO[memo_key] = entries
    return entries


def fetch_wttj_all(region_id: str = "france",
                   region_config: dict | None = None,
                   regions: dict | None = None,
                   domains: dict | None = None,
                   active_ids: list[str] | None = None,
                   session=None,
                   now: datetime | None = None) -> tuple[list[dict], SourceStatus]:
    regions = regions or REGIONS
    region_config = region_config or regions[region_id]
    skipped = local_source_status("Welcome to the Jungle", region_id, region_config, regions)
    if skipped:
        return [], skipped
    status = source_status("Welcome to the Jungle", region_id, regions)
    started = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_start = now - timedelta(days=MAX_OFFER_AGE_DAYS)
    session = session or requests.Session()
    try:
        entries = wttj_listing_entries(session, {"User-Agent": RADAR_USER_AGENT}, status, now)
    except Exception as exc:
        code = block_code(exc)
        status.status = "blocked" if code else "error"
        status.http_error = f"HTTP {code}" if code else safe_error(exc)[:200]
        status.duration_s = round(time.monotonic() - started, 1)
        print(f"[WARN] Welcome to the Jungle sitemap a échoué : {safe_error(exc)}",
              file=sys.stderr)
        log_collection_summary(status)
        return [], status

    offers: dict[str, dict] = {}
    for url, lastmod in entries:
        match = WTTJ_JOB_URL_RE.match(url)
        if not match:
            continue
        updated = _store_datetime(lastmod)
        if updated is not None and updated < window_start:
            continue
        title = wttj_title(match.group("slug"), match.group("city"))
        if not TITLE_MUST_MATCH.search(title):
            continue    # ~90 % des annonces : CDI, CDD… hors périmètre, non comptées
        if wttj_region(match.group("city"), title) != region_id:
            continue    # autre région active, ou ville à l'étranger
        status.raw_count += 1
        city = wttj_city_label(match.group("city"))
        location = (city if region_id == "france" or city.lower() == "maroc"
                    else f"{city}, {region_config['label']}")
        offer, reason = make_offer(
            title, wttj_company_label(match.group("company")), location, url,
            "Welcome to the Jungle", "", domains=domains, active_ids=active_ids,
            region_id=region_id, regions=regions, now=now,
            # Présente dans le sitemap et mise à jour dans la fenêtre : offre
            # en ligne vérifiée à ce run, date de publication inconnue (jamais
            # journalisée : ~5 000 titres de stage par run).
            freshness_verified=True, log_unknown_date=False,
        )
        register_offer(status, offers, offer, reason)
    status.duration_s = round(time.monotonic() - started, 1)
    status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


# SmartRecruiters : API publique « Posting API » documentée, sans clé, qui
# liste les offres en ligne d'une entreprise cliente (pas de recherche
# globale). Les entreprises suivies sont dans config.json
# (``smartrecruiters_companies`` : identifiant de l'URL jobs.smartrecruiters.com
# /<Identifiant>/…). Une annonce listée est en ligne : elle reste affichée
# tant que l'entreprise la publie, jusqu'à SMARTRECRUITERS_MAX_AGE_DAYS après
# sa date de publication (un PFE se recrute sur plusieurs semaines).
SMARTRECRUITERS_API = "https://api.smartrecruiters.com/v1/companies/{company}/postings"
SMARTRECRUITERS_DEFAULT_COMPANIES = ["Coface"]
SMARTRECRUITERS_COUNTRIES = {"france": "fr", "maroc": "ma", "belgique": "be",
                             "luxembourg": "lu"}
SMARTRECRUITERS_PAGE_SIZE = 100
SMARTRECRUITERS_MAX_PAGES = 5
SMARTRECRUITERS_MAX_AGE_DAYS = 45
SMARTRECRUITERS_DETAIL_DELAY_S = 0.3
SMARTRECRUITERS_CACHE_FILE = Path("data/smartrecruiters_cache.json")
SMARTRECRUITERS_CACHE_DAYS = 60


def smartrecruiters_is_internship(posting: dict) -> bool:
    level = (posting.get("experienceLevel") or {}).get("id", "")
    employment = (posting.get("typeOfEmployment") or {}).get("id", "")
    return (bool(TITLE_MUST_MATCH.search(posting.get("name", "")))
            or level == "internship" or employment == "intern")


def smartrecruiters_description(detail: dict) -> str:
    sections = ((detail.get("jobAd") or {}).get("sections") or {})
    parts = [str((sections.get(key) or {}).get("text") or "")
             for key in ("jobDescription", "qualifications")]
    text = re.sub(r"<[^>]+>", " ", html.unescape(" ".join(parts)))
    return " ".join(text.split())[:4000]


def fetch_smartrecruiters_all(region_id: str = "france",
                              region_config: dict | None = None,
                              regions: dict | None = None,
                              domains: dict | None = None,
                              active_ids: list[str] | None = None,
                              companies: list[str] | None = None,
                              session=None,
                              cache_path: Path = SMARTRECRUITERS_CACHE_FILE,
                              now: datetime | None = None,
                              sleep=time.sleep) -> tuple[list[dict], SourceStatus]:
    regions = regions or REGIONS
    region_config = region_config or regions[region_id]
    skipped = local_source_status("SmartRecruiters", region_id, region_config, regions)
    if skipped:
        return [], skipped
    status = source_status("SmartRecruiters", region_id, regions)
    started = time.monotonic()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    oldest = now - timedelta(days=SMARTRECRUITERS_MAX_AGE_DAYS)
    country = SMARTRECRUITERS_COUNTRIES.get(region_id)
    companies = companies if companies is not None else APP_CONFIG.get(
        "smartrecruiters_companies", SMARTRECRUITERS_DEFAULT_COMPANIES)
    if not country or not companies:
        status.status = "not_applicable_region"
        status.note = "aucune entreprise SmartRecruiters suivie pour cette région"
        log_collection_summary(status)
        return [], status
    session = session or requests.Session()
    headers = {"User-Agent": RADAR_USER_AGENT, "Accept": "application/json"}
    cache = load_json_cache(cache_path)
    offers: dict[str, dict] = {}
    consecutive_blocks = failures = details_fetched = 0
    for company in companies:
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            status.note = "circuit breaker : entreprises restantes ignorées"
            break
        postings: list[dict] = []
        try:
            for page in range(SMARTRECRUITERS_MAX_PAGES):
                resp = session.get(
                    SMARTRECRUITERS_API.format(company=company), headers=headers,
                    params={"country": country, "limit": SMARTRECRUITERS_PAGE_SIZE,
                            "offset": page * SMARTRECRUITERS_PAGE_SIZE},
                    timeout=REQUEST_TIMEOUT)
                resp.raise_for_status()
                payload = resp.json()
                status.pages_fetched += 1
                content = payload.get("content") or []
                postings.extend(content)
                if (len(content) < SMARTRECRUITERS_PAGE_SIZE or
                        (page + 1) * SMARTRECRUITERS_PAGE_SIZE >= int(payload.get("totalFound") or 0)):
                    break
            consecutive_blocks = 0
        except Exception as exc:
            code = block_code(exc)
            consecutive_blocks += 1 if code else 0
            failures += 1
            status.http_error = f"{company} : " + (f"HTTP {code}" if code else safe_error(exc)[:160])
            print(f"[WARN] SmartRecruiters {company} a échoué : {safe_error(exc)}", file=sys.stderr)
            continue
        for posting in postings:
            status.raw_count += 1
            if not smartrecruiters_is_internship(posting):
                status.add_reject(REASON_NOT_INTERNSHIP)
                continue
            released = _store_datetime(posting.get("releasedDate", ""))
            if released is not None and released < oldest:
                status.add_reject(f"plus de {SMARTRECRUITERS_MAX_AGE_DAYS} jours")
                continue
            posting_id = str(posting.get("id", ""))
            cached = cache.get(posting_id) or {}
            if cached.get("released") == posting.get("releasedDate") and "description" in cached:
                description = cached["description"]
                creator = cached.get("creator", "")
            else:
                description = creator = ""
                try:
                    if details_fetched:
                        sleep(SMARTRECRUITERS_DETAIL_DELAY_S)
                    details_fetched += 1
                    detail = session.get(
                        f"{SMARTRECRUITERS_API.format(company=company)}/{posting_id}",
                        headers=headers, timeout=REQUEST_TIMEOUT)
                    detail.raise_for_status()
                    status.pages_fetched += 1
                    payload_detail = detail.json()
                    description = smartrecruiters_description(payload_detail)
                    creator = clean_text(((payload_detail.get("creator") or {}).get("name")) or "")
                    cache[posting_id] = {"released": posting.get("releasedDate"),
                                         "description": description, "creator": creator}
                except Exception as exc:
                    print(f"[WARN] SmartRecruiters détail {company}/{posting_id} : "
                          f"{safe_error(exc)}", file=sys.stderr)
            if posting_id in cache:
                cache[posting_id]["seen_at"] = now.isoformat()
            location = posting.get("location") or {}
            city = clean_text(location.get("city"))
            company_name = clean_text((posting.get("company") or {}).get("name"), company)
            offer, reason = make_offer(
                posting.get("name", ""), company_name,
                f"{city}, {region_config['label']}" if city else region_config["label"],
                f"https://jobs.smartrecruiters.com/{company}/{posting_id}",
                "SmartRecruiters", posting.get("releasedDate", ""),
                confirmed_internship=True, description=description,
                domains=domains, active_ids=active_ids,
                region_id=region_id, regions=regions, now=now,
                freshness_verified=True,
            )
            if offer is not None and creator:
                # Personne déclarée « créatrice » de l'annonce dans l'ATS de
                # l'employeur (champ public de la Posting API) : preuve lue.
                RUN_RECRUITER_HINTS[offer["id"]] = [{
                    "name": creator, "title": "",
                    "source_type": "annonce",
                    "evidence_url": f"{SMARTRECRUITERS_API.format(company=company)}/{posting_id}",
                    "justification": "Créatrice de l'annonce selon l'API publique SmartRecruiters "
                                     "de l'employeur ; rôle de recruteur non confirmé.",
                    "association": "auteur", "confidence": "medium",
                }]
            register_offer(status, offers, offer, reason)

    keep_after = now - timedelta(days=SMARTRECRUITERS_CACHE_DAYS)
    write_json_cache(cache_path, {
        key: value for key, value in cache.items()
        if (_store_datetime(value.get("seen_at", "")) or now) >= keep_after})
    status.duration_s = round(time.monotonic() - started, 1)
    if failures and failures == len(companies):
        status.status = "blocked" if consecutive_blocks else "error"
    else:
        status.finalize()
    log_collection_summary(status)
    return list(offers.values()), status


def run_source_across_regions(source_name: str, fetcher,
                              selected_regions: dict[str, dict]) -> tuple[list[dict], list[SourceStatus]]:
    """Exécute une source séquentiellement par région et fusionne ses doublons."""
    offers: dict[str, dict] = {}
    statuses: list[SourceStatus] = []
    for region_id, region_config in selected_regions.items():
        try:
            regional_offers, status = fetcher(region_id, region_config)
        except Exception as exc:  # ceinture : une région n'arrête pas les autres
            print(f"[ERREUR] {source_name} · {region_config['label']} : {safe_error(exc)}",
                  file=sys.stderr)
            status = source_status(
                source_name, region_id, selected_regions, status="error",
                http_error=safe_error(exc)[:200],
            )
            regional_offers = []
        for offer in regional_offers:
            if offer["id"] in offers:
                merge_offer_metadata(offers[offer["id"]], offer)
            else:
                offers[offer["id"]] = offer
        statuses.append(status)
    return list(offers.values()), statuses


def run_all_sources(domains: dict | None = None,
                    active_domain_ids: list[str] | None = None,
                    regions: dict | None = None,
                    active_region_ids: list[str] | None = None,
                    budget: ScanBudget | None = None) -> tuple[dict[str, dict], list[SourceStatus]]:
    """Croise les régions actives avec les requêtes des domaines actifs.

    Les régions restent séquentielles au sein d'une même source pour ne pas
    marteler le site ; les sources indépendantes s'exécutent en parallèle.
    """
    domains = domains or DOMAINS
    regions = regions or REGIONS
    active_domain_ids = active_domain_ids or enabled_domain_ids(domains)
    active_region_ids = active_region_ids or enabled_region_ids(regions)
    selected_regions = active_regions(regions, active_region_ids)
    budget = budget or calculate_scan_budget(
        len(active_domain_ids), len(active_region_ids)
    )

    def jobspy_fetcher(site: str, label: str):
        return lambda region_id, region_config: fetch_jobspy_site(
            site, label, region_id=region_id, region_config=region_config,
            regions=regions, domains=domains, active_ids=active_domain_ids,
            results_wanted=budget.results_wanted[site],
        )

    fetchers = {
        "LinkedIn": jobspy_fetcher("linkedin", "LinkedIn"),
        "Indeed": jobspy_fetcher("indeed", "Indeed"),
        "APEC": lambda region_id, region_config: fetch_apec_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "Adzuna": lambda region_id, region_config: fetch_adzuna_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "The Muse": lambda region_id, region_config: fetch_the_muse_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "France Travail": lambda region_id, region_config: fetch_france_travail_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "LinkedIn Posts": lambda region_id, region_config: fetch_linkedin_posts_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "Dreamjob": lambda region_id, region_config: fetch_dreamjob_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "Stagiaires.ma": lambda region_id, region_config: fetch_stagiaires_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "Sites Maroc": lambda region_id, region_config: fetch_maroc_sites_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "Postule.ma": lambda region_id, region_config: fetch_postule_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "Welcome to the Jungle": lambda region_id, region_config: fetch_wttj_all(
            region_id, region_config, regions, domains, active_domain_ids),
        "SmartRecruiters": lambda region_id, region_config: fetch_smartrecruiters_all(
            region_id, region_config, regions, domains, active_domain_ids),
    }
    source_names = active_source_names()
    results: dict[str, tuple[list[dict], list[SourceStatus]]] = {}
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_SOURCES) as pool:
        futures = {
            name: pool.submit(run_source_across_regions, name, fetchers[name],
                              selected_regions)
            for name in source_names
        }
        for name, future in futures.items():
            results[name] = future.result()

    all_offers: dict[str, dict] = {}
    statuses: list[SourceStatus] = []
    for name in source_names:
        offers, source_statuses = results[name]
        for offer in offers:
            if offer["id"] in all_offers:
                merge_offer_metadata(all_offers[offer["id"]], offer)
            else:
                all_offers[offer["id"]] = offer
        statuses.extend(source_statuses)
    return all_offers, statuses


def save_status_json(statuses: list[SourceStatus], scan_duration_s: float,
                     active_ids: list[str] | None = None,
                     active_region_ids: list[str] | None = None,
                     budget: ScanBudget | None = None) -> None:
    active_ids = active_ids or enabled_domain_ids()
    active_region_ids = active_region_ids or enabled_region_ids()
    budget = budget or calculate_scan_budget(len(active_ids), len(active_region_ids))
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scan_duration_s": round(scan_duration_s, 1),
        "active_domains": active_ids,
        "active_regions": active_region_ids,
        "query_count": len(active_queries(active_ids=active_ids)),
        "combination_count": budget.combination_count,
        "results_wanted": budget.results_wanted,
        "sources": [dict(asdict(st), label=status_label(st)) for st in statuses],
    }
    STATUS_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                           encoding="utf-8")


# ============================================================
# MEMOIRE / EMAIL / DASHBOARD
# ============================================================

def load_seen() -> set:
    if SEEN_FILE.exists():
        return set(json.loads(SEEN_FILE.read_text()))
    return set()


SEEN_MAX_ENTRIES = 5000


def save_seen(ids: set) -> None:
    """Ordre d'arrivée conservé : la troncature retire les plus anciens.

    Trier les identifiants (des hash) supprimait des entrées au hasard, qui
    pouvaient alors être ré-annoncées comme nouvelles.
    """
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    previous = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else []
    ordered = [value for value in previous if value in ids]
    ordered += sorted(ids - set(ordered))
    SEEN_FILE.write_text(json.dumps(ordered[-SEEN_MAX_ENTRIES:], ensure_ascii=False, indent=1))


def load_offer_store(path: Path | None = None) -> dict[str, dict]:
    """Charge le store complet ; son absence est une migration valide."""
    path = path or OFFERS_FILE
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} doit contenir un objet JSON")
    return {
        str(offer_id_value): dict(offer)
        for offer_id_value, offer in data.items()
        if isinstance(offer, dict)
    }


def save_offer_store(store: dict[str, dict], path: Path | None = None) -> None:
    # Chemin lu à l'appel (pas figé à l'import) : les tests le redirigent.
    path = path or OFFERS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = {offer_id_value: store[offer_id_value] for offer_id_value in sorted(store)}
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=1), encoding="utf-8")


def source_succeeded_for_offer(offer: dict, statuses: list[SourceStatus]) -> bool:
    """Vrai si la source a répondu sainement pour toutes les régions de l'offre.

    ``empty`` est un succès réseau fiable : il confirme précisément que la
    source n'a rien renvoyé. Les statuts bloqués, en erreur, non configurés ou
    non applicables ne doivent jamais faire disparaître une offre persistée.

    Une source à couverture rotative ne confirme jamais une absence : le run
    suivant interroge d'autres requêtes du catalogue, ne pas retrouver l'offre
    n'apporte aucune information. Ses offres expirent par la fenêtre de
    fraîcheur uniquement.
    """
    source = offer.get("source")
    if source in ROTATING_COVERAGE_SOURCES:
        return False
    region_ids = offer.get("regions") or [DEFAULT_REGION_ID]
    by_region = {
        status.region_id: status.status
        for status in statuses
        if status.source == source
    }
    return bool(region_ids) and all(
        by_region.get(region_id) in {"success", "empty"}
        for region_id in region_ids
    )


def _store_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def reconcile_offer_store(found_offers: list[dict], statuses: list[SourceStatus],
                          store: dict[str, dict] | None = None,
                          run_at: datetime | None = None,
                          retention_days: int = OFFER_RETENTION_DAYS) -> dict[str, dict]:
    """Fusionne un run dans le store sans clignotement lors d'une panne source.

    Une absence après un run sain rend l'offre inactive immédiatement. Une
    absence causée par un connecteur bloqué laisse l'offre inchangée. Sont
    purgées les entrées inactives confirmées vues pour la première fois il y a
    plus de ``retention_days`` jours, et toute entrée qu'aucun run n'a revue
    depuis ``retention_days`` jours.
    """
    run_at = (run_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    run_iso = run_at.isoformat(timespec="seconds")
    current = {offer["id"]: offer for offer in found_offers}
    merged = {
        offer_id_value: dict(offer)
        for offer_id_value, offer in (store if store is not None else load_offer_store()).items()
    }

    for offer_id_value, existing in list(merged.items()):
        if offer_id_value in current:
            found = current.pop(offer_id_value)
            first_seen = existing.get("first_seen") or run_iso
            updated = dict(existing)
            updated.update(found)
            updated["first_seen"] = first_seen
            if not found.get("date_known", bool(found.get("date"))):
                # Date inconnue : sort_date vaut l'heure de la PREMIÈRE
                # observation. La rafraîchir à chaque run ferait remonter en
                # tête les offres anciennes revues, au lieu des nouvelles
                # (cas de toutes les offres LinkedIn : JobSpy 1.1.82 ne lit
                # plus leur date).
                updated["sort_date"] = existing.get("sort_date") or found["sort_date"]
            updated["last_seen_run"] = run_iso
            updated["active"] = True
            if source_succeeded_for_offer(found, statuses):
                updated["last_seen_success"] = run_iso
            else:
                updated.setdefault("last_seen_success", "")
            merged[offer_id_value] = updated
        elif source_succeeded_for_offer(existing, statuses):
            existing["active"] = False
            existing["last_seen_success"] = run_iso

    for offer_id_value, found in current.items():
        entry = dict(found)
        entry["first_seen"] = run_iso
        entry["last_seen_run"] = run_iso
        entry["last_seen_success"] = (
            run_iso if source_succeeded_for_offer(found, statuses) else ""
        )
        entry["active"] = True
        merged[offer_id_value] = entry

    cutoff = run_at - timedelta(days=retention_days)
    for offer_id_value, offer in list(merged.items()):
        first_seen = _store_datetime(offer.get("first_seen", ""))
        last_seen_run = _store_datetime(offer.get("last_seen_run", ""))
        last_seen_success = _store_datetime(offer.get("last_seen_success", ""))
        confirmed_absent = (
            not offer.get("active", True)
            and last_seen_success is not None
            and (last_seen_run is None or last_seen_success >= last_seen_run)
        )
        # Plus vue par aucun run depuis la rétention : ni affichable (la
        # fenêtre d'affichage est plus courte) ni utile à la détection de
        # disparition. Couvre les entrées qu'aucun run sain ne peut plus
        # confirmer absentes : région ou source désactivée, source rotative.
        last_sighting = last_seen_run or first_seen
        stale = last_sighting is not None and last_sighting < cutoff
        if offer.get("applicationStatus") == "closed":
            # Archive de l'historique de candidature : gardée après fermeture.
            closed_at = _store_datetime(offer.get("closedAt", "")) or last_sighting
            if closed_at is None or closed_at >= run_at - timedelta(days=ARCHIVE_RETENTION_DAYS):
                continue
        if (first_seen and first_seen < cutoff and confirmed_absent) or stale:
            del merged[offer_id_value]
    return merged


ARCHIVE_RETENTION_DAYS = 120


def archived_offers_from_store(store: dict[str, dict], now: datetime,
                               active_domain_ids: list[str] | None = None,
                               active_region_ids: list[str] | None = None) -> list[dict]:
    """Offres aux candidatures fermées, gardées pour l'historique."""
    cutoff = now - timedelta(days=ARCHIVE_RETENTION_DAYS)
    archived = []
    for offer in store.values():
        if offer.get("applicationStatus") != "closed":
            continue
        if active_domain_ids is not None and not set(offer.get("domains", [])) & set(active_domain_ids):
            continue
        if active_region_ids is not None and not (
                set(offer.get("regions") or [DEFAULT_REGION_ID]) & set(active_region_ids)):
            continue
        closed_at = _store_datetime(offer.get("closedAt", ""))
        if closed_at is None or closed_at >= cutoff:
            archived.append(offer)
    return archived


# Sources dont la réponse est la liste complète des offres encore ouvertes
# (aucun filtre de date côté serveur) : une absence confirmée y signifie une
# offre fermée. Les autres sources ne renvoient que les dernières 24 h ; une
# offre qui en sort n'est pas fermée pour autant.
CATALOG_SNAPSHOT_SOURCES = {"APEC", "The Muse"}


def dashboard_offers_from_store(store: dict[str, dict],
                                now: datetime | None = None,
                                days_window: int = MAX_OFFER_AGE_DAYS,
                                active_domain_ids: list[str] | None = None,
                                active_region_ids: list[str] | None = None) -> list[dict]:
    """Offres affichables, extraites du store persistant.

    Une offre est visible si sa source l'a revue dans les dernières 24 h, ou
    si elle a été publiée (date inconnue : vue pour la première fois) dans
    les ``days_window`` derniers jours. La collecte reste limitée à 24 h ;
    l'affichage tient la promesse « 7 derniers jours » du dashboard. Seule une
    source « catalogue complet » peut retirer une offre avant l'échéance.

    Avec ``active_domain_ids`` / ``active_region_ids``, les offres du store
    rattachées uniquement à des domaines ou régions désactivés sont masquées
    (elles restent dans le store jusqu'à leur purge par rétention).
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = now - timedelta(hours=OFFER_WINDOW_HOURS)
    window_start = now - timedelta(days=days_window)
    visible: list[dict] = []
    for offer in store.values():
        if active_domain_ids is not None and not (
                set(offer.get("domains", [])) & set(active_domain_ids)):
            continue
        if active_region_ids is not None and not (
                set(offer.get("regions") or [DEFAULT_REGION_ID]) & set(active_region_ids)):
            continue
        active = offer.get("active", True)
        verified_at = _store_datetime(offer.get("freshness_verified_at", ""))
        if active and verified_at and verified_at >= cutoff:
            visible.append(offer)
            continue
        if not active and offer.get("source") in CATALOG_SNAPSHOT_SOURCES:
            continue
        if offer.get("date_known", bool(offer.get("date"))):
            reference = _store_datetime(offer.get("sort_date", "") or offer.get("date", ""))
        else:
            # Date de publication inconnue : conservée et datée par sa
            # première observation, comme historiquement.
            reference = _store_datetime(offer.get("first_seen", ""))
        if reference is None or reference >= window_start:
            visible.append(offer)
    return visible


# Une nouvelle source (ex. Welcome to the Jungle, ~500 offres au premier
# passage) ne doit pas produire un email illisible : le dashboard a la suite.
EMAIL_MAX_OFFERS_PER_SOURCE = 25


def send_email(new_offers: list[dict], dashboard_url: str,
               domains: dict | None = None, config: dict | None = None,
               regions: dict | None = None) -> None:
    domains = domains or DOMAINS
    config = config or APP_CONFIG
    regions = regions or REGIONS
    smtp_user = os.environ["SMTP_USER"]
    smtp_pass = os.environ["SMTP_PASS"]
    to_addr = os.environ.get("ALERT_TO", smtp_user)

    n = len(new_offers)
    subject = (f"🎯 {config['app_name']} · {n} nouvelle{'s' if n > 1 else ''} "
               f"offre{'s' if n > 1 else ''}")

    by_source = {}
    for o in new_offers:
        by_source.setdefault(o["source"], []).append(o)

    parts = [f"<h2>{n} nouvelle{'s' if n>1 else ''} offre{'s' if n>1 else ''}</h2>"]
    for src, lst in sorted(by_source.items()):
        parts.append(f"<h3>{html.escape(src)} ({len(lst)})</h3>")
        for o in lst[:EMAIL_MAX_OFFERS_PER_SOURCE]:
            badge = (f" ✅ <b>{html.escape(config['highlight_label'])}</b>"
                     if shows_highlight(o, config) else "")
            labels = [domains[domain_id]["label"] for domain_id in o.get("domains", [])
                      if domain_id in domains]
            region_labels = [regions[region_id]["label"] for region_id in o.get("regions", [])
                             if region_id in regions]
            metadata_labels = labels + region_labels
            domain_line = (f"<br><small>{html.escape(' · '.join(metadata_labels))}</small>"
                           if metadata_labels else "")
            url = safe_url(o["url"])
            title = html.escape(o["title"])
            link = f"<a href='{url}'><b>{title}</b></a>" if url else f"<b>{title}</b>"
            parts.append(
                f"<p>{link}<br>"
                f"{html.escape(o['company'])} · {html.escape(o['location'])}{badge}"
                f"{domain_line}</p>"
            )
        hidden = len(lst) - EMAIL_MAX_OFFERS_PER_SOURCE
        if hidden > 0:
            parts.append(f"<p><i>… et {hidden} autre{'s' if hidden > 1 else ''} "
                         f"sur le dashboard.</i></p>")
    parts.append(f"<hr><p><a href='{html.escape(dashboard_url, quote=True)}'>📊 Ouvrir le dashboard complet</a></p>")
    parts.append(f"<p style='color:#888;font-size:12px'>{html.escape(config['tagline'])}</p>")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = to_addr
    msg.attach(MIMEText("".join(parts), "html"))

    with smtplib.SMTP(os.environ.get("SMTP_HOST", "smtp.gmail.com"),
                      int(os.environ.get("SMTP_PORT", "587"))) as s:
        s.starttls()
        s.login(smtp_user, smtp_pass)
        s.sendmail(smtp_user, [to_addr], msg.as_string())


STATUS_CSS = {
    "success": "ok",
    "empty": "warn",
    "blocked": "bad",
    "error": "bad",
    "disabled_missing_credentials": "muted",
    "not_applicable_region": "muted",
    "deferred": "muted",
}


# ------------------------------------------------------------------
# État du scan publié avec le dashboard (docs/scan_state.json)
# ------------------------------------------------------------------
SCAN_STATE_FILE = Path("docs/scan_state.json")
SCAN_STATE_LABELS = {"success": "Réussi", "partial": "Réussi partiellement",
                     "failed": "Échec — données précédentes conservées"}


def next_scheduled_run(after: datetime) -> datetime:
    """Prochaine occurrence théorique du cron (estimation : GitHub retarde
    parfois les exécutions planifiées, voire en abandonne)."""
    after = after.astimezone(timezone.utc)
    day = after.replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in range(3):
        for hour in SCAN_CRON_HOURS_UTC:
            candidate = day + timedelta(days=offset, hours=hour, minutes=SCAN_CRON_MINUTE)
            if candidate > after:
                return candidate
    return after + timedelta(hours=SCAN_INTERVAL_HOURS)


def load_scan_state(path: Path | None = None) -> dict:
    path = path or SCAN_STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def make_scan_state(status: str, message: str, *, at: datetime | None = None,
                    data_version: str | None = None, extra: dict | None = None,
                    path: Path | None = None) -> dict:
    path = path or SCAN_STATE_FILE
    at = (at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    previous = load_scan_state(path)
    state = {
        "schema": 1,
        "last_attempt_at": at.isoformat(timespec="seconds"),
        "last_attempt_status": status,
        "last_attempt_message": message,
        "last_success_at": (at.isoformat(timespec="seconds") if status != "failed"
                            else previous.get("last_success_at", "")),
        "data_version": data_version or previous.get("data_version", ""),
        "schedule_cron": SCAN_CRON,
        "schedule_label": f"toutes les {SCAN_INTERVAL_HOURS} h",
        "next_run_estimate": next_scheduled_run(at).isoformat(timespec="seconds"),
        "next_run_is_estimate": True,
    }
    state.update(extra or {})
    return state


def save_scan_state(state: dict, path: Path | None = None) -> None:
    path = path or SCAN_STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def write_scan_state(status: str, message: str, **kwargs) -> dict:
    path = kwargs.get("path")
    state = make_scan_state(status, message, **kwargs)
    save_scan_state(state, path)
    return state


def run_validity(statuses: list[SourceStatus]) -> tuple[str, str]:
    """(« success » | « partial » | « failed », message). Un run n'est publié
    que si au moins un connecteur a répondu sainement ; sinon le dernier jeu
    de données valide reste en ligne."""
    healthy = [st for st in statuses if st.status in {"success", "empty"}]
    degraded = [st for st in statuses if st.status in {"blocked", "error"}]
    if not healthy:
        return "failed", (f"aucun connecteur n'a répondu sainement "
                          f"({len(degraded)} bloqués ou en erreur)")
    if degraded:
        return "partial", (f"{len(healthy)} connecteurs opérationnels, "
                           f"{len(degraded)} bloqués ou en erreur")
    return "success", f"{len(healthy)} connecteurs opérationnels"


PRECISION_LABELS = {"datetime": "date et heure", "day": "jour seul"}


def _best_match_threshold() -> int:
    try:
        import matching
        return int(matching.load_profile().get("best_match_threshold", 70))
    except Exception:
        return 70


BEST_MATCH_THRESHOLD = _best_match_threshold()
CONFIDENCE_CSS = {"high": "high", "medium": "medium", "low": "low"}
SOURCE_TYPE_LABELS = {
    "annonce": "Annonce",
    "web": "Recherche Web",
    "site_carrieres": "Site Carrières",
    "linkedin": "LinkedIn",
}


def _iso_attr(value) -> str:
    parsed = _store_datetime(str(value or ""))
    return html.escape(parsed.isoformat(timespec="seconds"), quote=True) if parsed else ""


def _time_html(value, precision: str, css: str = "js-date") -> str:
    """<time> lisible sans JavaScript (UTC), reformaté dans le fuseau du
    navigateur par dashboard.js. Un jour seul n'affiche jamais d'heure."""
    parsed = _store_datetime(str(value or ""))
    if parsed is None:
        return ""
    if precision == "day":
        fallback = parsed.strftime("%d/%m/%Y")
    else:
        fallback = parsed.strftime("%d/%m/%Y %H:%M UTC")
    return (f'<time class="{css}" datetime="{_iso_attr(parsed)}" '
            f'data-precision="{html.escape(precision or "datetime", quote=True)}">{fallback}</time>')


def offer_publication(o: dict) -> tuple[str, str]:
    """(publishedAt ISO, précision) selon la source ; jamais l'heure du scan.

    Les entrées antérieures au champ ``published_at`` sont relues depuis
    ``date_raw`` (même règle que :func:`make_offer`)."""
    if not o.get("date_known", bool(o.get("date"))):
        return "", ""
    precision = o.get("published_precision")
    published = o.get("published_at")
    if not published or not precision:
        raw = o.get("date_raw") or o.get("date") or ""
        parsed = parse_offer_date(raw, _store_datetime(o.get("first_seen", "")) or None)
        if parsed is None and o.get("date"):
            parsed = _store_datetime(o["date"])
        precision = date_precision(raw, parsed) if parsed else ""
        published = parsed.isoformat() if parsed else ""
    if precision == "day" and o.get("date"):
        published = f"{o['date']}T00:00:00+00:00"
    return published, precision


# Empreinte d'un stage, indépendante de la source et du lien : la même
# annonce publiée sur LinkedIn, Indeed et Welcome to the Jungle, ou republiée
# avec un nouveau lien, partage le statut « Déjà postulé » (mesuré du 27/11 au
# 02/12/2026 : 126 stages sur 1 059 présents sous plusieurs identifiants).
GENDER_MARK_RE = re.compile(r"\(?\b[hfmwx]\s*/\s*[hfmwx](?:\s*/\s*[a-z]{1,2})?\b\)?", re.I)
GENERIC_PLACES = {"", "france", "maroc", "morocco", "remote", "teletravail", "ile de france",
                  "idf", "europe", "hybride", "hybrid"}


def _norm_words(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = GENDER_MARK_RE.sub(" ", text)
    text = re.sub(r"\b(?:h|f|m|x)\s+(?:h|f|m|x)\b", " ", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def offer_fingerprint(o: dict) -> tuple[str, str]:
    """(empreinte entreprise+intitulé, ville normalisée ou « » si générique)."""
    import recruiters
    company = recruiters.company_key(o.get("company", "")) or _norm_words(o.get("company", ""))
    title = _norm_words(o.get("title", "")).replace(" ", "")   # « E-commerce » = « ecommerce »
    base = f"{company.replace(' ', '')}|{title}"
    first = _norm_words((o.get("location") or "").split(",")[0])
    first = re.sub(r"^\d+\s+", "", first)            # « 92 - Nanterre » → « nanterre »
    city = "" if first in GENERIC_PLACES else first
    return hashlib.sha1(base.encode()).hexdigest()[:16], city


def offer_score(o: dict, active_ids: list[str]) -> int:
    scores = [int(v) for k, v in (o.get("domain_scores") or {}).items() if k in active_ids]
    return max(scores) if scores else 0


RECRUITER_SCOPES = {
    "offre": '<p class="recruiter-scope offer">Cité dans l’annonce</p>',
    "auteur": '<p class="recruiter-scope">Auteur de l’annonce ; rôle de recruteur non confirmé</p>',
    "entreprise": '<p class="recruiter-scope">Contact de l’entreprise ; rattachement à cette offre non confirmé</p>',
}


def render_recruiters(o: dict) -> tuple[str, list[str]]:
    people = o.get("recruiters") or []
    ids = [str(p.get("id", "")) for p in people if p.get("id")]
    items = []
    for p in people:
        rid = html.escape(str(p.get("id", "")), quote=True)
        name = html.escape(p.get("name", ""))
        profile = safe_url(p.get("profile_url", ""))
        evidence = safe_url(p.get("evidence_url", ""))
        confidence = CONFIDENCE_CSS.get(p.get("confidence"), "low")
        confidence_label = {"high": "élevée", "medium": "moyenne", "low": "faible"}[confidence]
        title = html.escape(p.get("title") or "Titre non indiqué")
        company = html.escape(p.get("company") or o.get("company", ""))
        source = html.escape(SOURCE_TYPE_LABELS.get(p.get("source_type"), p.get("source_type") or "—"))
        name_html = (f'<a class="profile-link recruiter-name" href="{profile}" target="_blank" '
                     f'rel="noopener noreferrer" data-recruiter-id="{rid}">{name}</a>'
                     if profile else f'<strong class="recruiter-name">{name}</strong>')
        profile_action = (f'<a class="profile-link link-btn" href="{profile}" target="_blank" '
                          f'rel="noopener noreferrer" data-recruiter-id="{rid}">Voir le profil ↗</a>'
                          if profile else "")
        evidence_action = (f'<a class="evidence-link link-btn ghost" href="{evidence}" target="_blank" '
                           f'rel="noopener noreferrer">Voir la preuve ↗</a>' if evidence else "")
        verified = _time_html(p.get("verified_at", ""), "datetime")
        items.append(f"""
          <li class="recruiter" data-recruiter-id="{rid}">
            <div class="recruiter-head">{name_html}
              <span class="confidence c-{confidence}">Confiance {confidence_label}</span>
              <span class="contact-state" data-role="contact-state">Non contacté</span></div>
            <p class="recruiter-title">{title} · {company}{" · " + html.escape(p.get("entity", "").capitalize()) if p.get("entity") else ""}</p>
            {RECRUITER_SCOPES.get(p.get("association", "offre"), RECRUITER_SCOPES["offre"])}
            <p class="recruiter-why">{html.escape(p.get("justification", ""))}</p>
            {f'<blockquote class="recruiter-excerpt">« {html.escape(p.get("excerpt", ""))} »</blockquote>' if p.get("excerpt") else ""}
            <p class="recruiter-meta">Source : {source}{" · vérifié " + verified if verified else ""}</p>
            <div class="recruiter-actions">{profile_action}{evidence_action}
              <button class="contact-btn" type="button" data-recruiter-id="{rid}">Marquer contacté</button></div>
          </li>""")
    if items:
        body = f'<ul class="recruiter-list">{"".join(items)}</ul>'
        summary = (f'Recruteurs <span class="rec-count">{len(items)} vérifié{"s" if len(items) > 1 else ""}</span>'
                   f'<span class="rec-contacted" data-role="contacted-count"></span>')
    else:
        channel = o.get("recruiter_channel") or {}
        channel_url = safe_url(channel.get("url", "") or o.get("url", ""))
        channel_label = html.escape(channel.get("label") or "Candidater via l'annonce")
        channel_html = (f'<a class="channel-link" href="{channel_url}" target="_blank" '
                        f'rel="noopener noreferrer">{channel_label} ↗</a>' if channel_url
                        else channel_label)
        status = o.get("recruiter_status") or "pending"
        checked = _time_html(o.get("recruiters_checked_at", ""), "datetime")
        attempt = _time_html(o.get("recruiter_last_attempt_at", ""), "datetime")
        retry = _time_html(o.get("recruiter_next_check_at", ""), "datetime")
        detail = {
            "pending": "Recherche en attente : l’entreprise n’a pas encore été recherchée (file d’attente, "
                       "meilleures offres d’abord).",
            "none": f"Recherche effectuée{' le ' + checked if checked else ''} sans contact vérifiable"
                    f"{' ; nouvelle recherche après le ' + retry if retry else ''}.",
            "blocked": f"Sources bloquées lors de la dernière tentative{' (' + attempt + ')' if attempt else ''} ; "
                       f"aucune vérification effectuée{' ; nouvel essai après le ' + retry if retry else ''}.",
            "error": f"Erreur de recherche{' (' + attempt + ')' if attempt else ''} ; "
                     f"aucune vérification effectuée{' ; nouvel essai après le ' + retry if retry else ''}.",
        }.get(status, "Recherche en attente.")
        label = {"pending": "recherche en attente", "none": "aucun contact vérifiable",
                 "blocked": "sources bloquées", "error": "erreur de recherche"}.get(status, "en attente")
        manual = "".join(
            f'<a class="manual-link link-btn ghost" href="{safe_url(link["url"])}" target="_blank" '
            f'rel="noopener noreferrer">{html.escape(link["label"])} ↗</a>'
            for link in (o.get("recruiter_manual_searches") or []) if safe_url(link.get("url", "")))
        manual_html = (f'<p class="manual-search">Chercher vous-même sur LinkedIn (connecté, dans votre '
                       f'navigateur ; le radar ne lit pas LinkedIn) :</p><div class="recruiter-actions">{manual}</div>'
                       if manual else "")
        body = (f'<p class="no-recruiter">Aucun recruteur vérifié trouvé.</p>'
                f'<p class="recruiter-status st-{html.escape(status, quote=True)}">{detail}</p>'
                f'<p class="channel">Meilleur canal officiel : {channel_html}</p>{manual_html}')
        summary = f'Recruteurs <span class="rec-count muted st-{html.escape(status, quote=True)}">{label}</span>'
    return (f'<details class="recruiters"><summary>{summary}</summary>'
            f'<div class="recruiters-body">{body}</div></details>'), ids


def render_recruiter_panel(stats: dict) -> str:
    """Compteurs de la recherche de recruteurs (dernier scan)."""
    if not stats or "error" in stats and len(stats) == 1:
        body = '<span class="src-stat st-muted"><b>Recherche</b> · pas encore exécutée avec ce pipeline</span>'
        copy = "pas encore de données"
    else:
        errors = len(stats.get("errors") or [])
        blocked = int(stats.get("pages_blocked") or 0)
        month = (f" · Tavily {stats['tavily_month_used']}/{stats['tavily_month_limit']} crédits ce mois"
                 if stats.get("tavily_month_used") is not None else "")
        cells = [
            ("Entreprises en attente", stats.get("companies_pending", 0), "warn"),
            ("Entreprises recherchées", stats.get("companies_searched_total", 0), "ok"),
            ("Pages lues (dernier scan)", stats.get("pages_read", 0), "ok"),
            ("Contacts trouvés", stats.get("contacts_found", 0), "ok" if stats.get("contacts_found") else "warn"),
            ("Erreurs et blocages", f"{errors} erreurs · {blocked} pages bloquées", "bad" if errors or blocked else "ok"),
            ("Recherches consommées", f"{stats.get('searches_used', 0)}/{stats.get('searches_allowed', 0)} ce scan{month}", "muted"),
        ]
        body = "".join(f'<span class="src-stat st-{css}"><b>{html.escape(label)}</b> · {html.escape(str(value))}</span>'
                       for label, value, css in cells)
        if stats.get("budget"):
            body += f'<span class="src-stat st-muted"><b>Budget</b> · {html.escape(stats["budget"])}</span>'
        copy = (f"{stats.get('contacts_found', 0)} contacts · {stats.get('companies_pending', 0)} entreprises "
                f"en attente · afficher le détail")
    return f"""<details class="source-health" data-live="recruiter-health">
  <summary>
    <span class="source-health-title"><span class="live-dot" aria-hidden="true"></span>Recherche de recruteurs</span>
    <span class="source-health-copy">{html.escape(copy)}</span>
  </summary>
  <div class="sources-panel" translate="no">{body}</div>
</details>"""


def render_dashboard(offers: list[dict], new_ids: set,
                     statuses: list[SourceStatus] | None = None,
                     scan_duration_s: float = 0.0,
                     domains: dict | None = None,
                     config: dict | None = None,
                     active_ids: list[str] | None = None,
                     regions: dict | None = None,
                     active_region_ids: list[str] | None = None,
                     scan_state: dict | None = None,
                     archived: list[dict] | None = None) -> None:
    """``offers`` : offres ouvertes ou non vérifiables (liste principale et
    compteurs) ; ``archived`` : offres aux candidatures fermées, gardées pour
    l'historique de suivi et masquées par défaut."""
    archived = archived or []
    domains = domains or DOMAINS
    config = config or APP_CONFIG
    regions = regions or REGIONS
    active_ids = active_ids or enabled_domain_ids(domains)
    active_region_ids = active_region_ids or enabled_region_ids(regions)
    days_window = int(config["days_window"])
    DOCS_INDEX.parent.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now(timezone.utc)
    generated_at_iso = generated_at.isoformat(timespec="seconds")
    scan_state = scan_state or {
        "data_version": generated_at.strftime("%Y%m%dT%H%M%SZ"),
        "last_attempt_status": "success", "last_attempt_at": generated_at_iso,
        "last_success_at": generated_at_iso,
        "next_run_estimate": next_scheduled_run(generated_at).isoformat(timespec="seconds"),
    }
    source_names = active_source_names(config)
    statuses = [st for st in statuses or [] if st.source in source_names] or [
        source_status(name, active_region_ids[0], regions) for name in source_names]
    active_region_labels = [regions[region_id]["label"]
                            for region_id in active_region_ids]
    active_domain_labels = [domains[domain_id]["label"] for domain_id in active_ids]

    final_counts = {name: 0 for name in source_names}
    domain_counts = {domain_id: 0 for domain_id in active_ids}
    region_counts = {region_id: 0 for region_id in active_region_ids}
    for o in offers:
        final_counts[o["source"]] = final_counts.get(o["source"], 0) + 1
        for domain_id in o.get("domains", []):
            if domain_id in domain_counts:
                domain_counts[domain_id] += 1
        for region_id in o.get("regions", []):
            if region_id in region_counts:
                region_counts[region_id] += 1

    cards = []
    recruiter_total = 0
    archived_ids = {o["id"] for o in archived}
    for o in sort_offers(offers) + sort_offers(archived):
        is_new = o["id"] in new_ids and o["id"] not in archived_ids
        published_at, precision = offer_publication(o)
        date_known = bool(published_at)
        oid = html.escape(str(o["id"]), quote=True)
        title = html.escape(o["title"])
        company = html.escape(o["company"])
        location = html.escape(o["location"])
        source = html.escape(o["source"], quote=True)
        search_attr = html.escape(
            " ".join(str(o.get(field, "")) for field in ("title", "company", "location")),
            quote=True,
        )
        offer_domains = [domain_id for domain_id in o.get("domains", [])
                         if domain_id in active_ids]
        domain_attr = html.escape(",".join(offer_domains), quote=True)
        domain_tags = "".join(
            f'<span class="tag domain">{html.escape(domains[domain_id]["label"])}</span>'
            for domain_id in offer_domains
        )
        offer_regions = [region_id for region_id in o.get("regions", [])
                         if region_id in active_region_ids]
        region_attr = html.escape(",".join(offer_regions), quote=True)
        region_tags = "".join(
            f'<span class="tag region">{html.escape(regions[region_id]["label"])}</span>'
            for region_id in offer_regions
        )
        technologies = o.get("technologies") or extract_technologies(o["title"])
        tech_tags = "".join(f'<span class="tag tech">{html.escape(t)}</span>'
                            for t in technologies[:MAX_TECHNOLOGIES])
        highlighted = shows_highlight(o, config)
        raw_score = offer_score(o, active_ids)
        match = o.get("match") or {}
        if not match:
            try:
                import matching
                match = matching.compute_match(o["title"], "", o.get("technologies"))
            except Exception:
                match = {}
        score = int(match.get("score", 0))
        best = score >= BEST_MATCH_THRESHOLD
        first_seen = o.get("first_seen") or o.get("sort_date") or ""
        last_seen = o.get("last_seen_run") or first_seen
        if date_known:
            published_html = (f'{_time_html(published_at, precision)}'
                              f'<span class="precision">({PRECISION_LABELS[precision]})</span>')
        else:
            published_html = '<span class="unknown">Non communiquée par la source</span>'
        deadline = o.get("applicationDeadline") or o.get("deadline", "")
        assumption = o.get("applicationDeadlineAssumption", "")
        deadline_precision = "datetime" if deadline and not ("sans heure" in assumption
                                                             or not o.get("applicationDeadline")) else "day"
        deadline_html = (f'<div class="date-item deadline" title="{html.escape(assumption, quote=True)}">'
                         f'<dt>Date limite</dt><dd>{_time_html(deadline, deadline_precision)}</dd></div>'
                         if deadline else "")
        app_status = "closed" if o["id"] in archived_ids else (
            o.get("applicationStatus") if o.get("applicationStatus") in {"open", "unknown"} else "unknown")
        app_reason = html.escape(o.get("applicationStatusReason")
                                 or "pas encore vérifiée", quote=True)
        checked = _time_html(o.get("applicationStatusCheckedAt", ""), "datetime")
        if app_status == "open":
            app_html = (f'<div class="date-item app-status open" title="{app_reason}"><dt>Candidatures</dt>'
                        f'<dd>Ouvertes · vérifié {checked}</dd></div>')
            app_tag = ""
        elif app_status == "closed":
            closed_at = _time_html(o.get("closedAt", ""), "datetime")
            app_html = (f'<div class="date-item app-status closed" title="{app_reason}"><dt>Candidatures</dt>'
                        f'<dd>Fermées{" le " + closed_at if closed_at else ""} — {app_reason}</dd></div>')
            app_tag = '<span class="tag closed">Candidatures fermées</span>'
        else:
            last = o.get("applicationLastReliableCheck") or {}
            last_html = (f' · dernière vérification fiable {_time_html(last.get("checked_at"), "datetime")}'
                         if last.get("checked_at") and "dernière vérification fiable"
                         not in (o.get("applicationStatusReason") or "") else "")
            short_reason = re.sub(r"^non vérifiable\s*:\s*", "", o.get("applicationStatusReason") or
                                  "pas encore vérifiée", flags=re.I)
            app_html = (f'<div class="date-item app-status unknown" title="{app_reason}"><dt>Candidatures</dt>'
                        f'<dd>Non vérifiable — {html.escape(short_reason)}{last_html}</dd></div>')
            app_tag = f'<span class="tag unverified" title="{app_reason}">Ouverture non vérifiée</span>'

        fingerprint, fp_city = offer_fingerprint(o)
        recruiters_html, recruiter_ids = render_recruiters(o)
        recruiter_total += len(recruiter_ids)
        url = safe_url(o["url"])
        title_html = (f'<a class="offer-link" href="{url}" target="_blank" '
                      f'rel="noopener noreferrer" data-offer-id="{oid}">{title}</a>'
                      if url else title)
        open_html = (f'<a class="offer-link button-link" href="{url}" target="_blank" '
                     f'rel="noopener noreferrer" data-offer-id="{oid}">Ouvrir l’annonce ↗</a>'
                     if url else "")
        cards.append(f"""
      <article class="job{' is-new' if is_new else ''}" data-id="{oid}"
               data-src="{source}" data-domains="{domain_attr}" data-regions="{region_attr}"
               data-highlight="{'1' if highlighted else '0'}" data-search="{search_attr}"
               data-published="{_iso_attr(published_at)}" data-precision="{precision}"
               data-first-seen="{_iso_attr(first_seen)}" data-last-seen="{_iso_attr(last_seen)}"
               data-score="{score}" data-best="{'1' if best else '0'}" data-recruiters="{html.escape(','.join(recruiter_ids), quote=True)}"
               data-app-status="{app_status}" data-fp="{fingerprint}" data-city="{html.escape(fp_city, quote=True)}">
        <div class="job-top">
          <div class="job-content">
            <div class="job-heading">
              <h3 class="job-title">{title_html}</h3>
              <span class="score-pill{' best' if best else ''}" title="{html.escape(f"Intérêt du domaine {match.get('interest', '?')}/100 · compétences {match.get('skills', '?')}/100 · note fondée sur {'la description' if match.get('basis') == 'description' else 'le titre'} · score brut de mots-clés {raw_score} (filtre d'admission)", quote=True)}">Note <b>{score}</b>/100</span>
            </div>
            <p class="job-company"><span class="company">{company}</span><span class="sep" aria-hidden="true">·</span><span class="city">{location}</span></p>
            <p class="match-reason">{html.escape(match.get("reason", ""))}</p>
            <dl class="job-dates">
              <div class="date-item published"><dt>Publiée</dt><dd>{published_html}</dd></div>
              <div class="date-item"><dt>Détectée</dt><dd>{_time_html(first_seen, "datetime")}</dd></div>
              <div class="date-item"><dt>Revue</dt><dd>{_time_html(last_seen, "datetime")}</dd></div>
              {deadline_html}
              {app_html}
            </dl>
          </div>
          <div class="job-side">
            <span class="apply-state" data-role="apply-state">Pas encore postulé</span>
            {open_html}
            <button class="apply-btn" type="button" data-offer-id="{oid}">✓ Marquer comme postulé</button>
          </div>
        </div>
        <div class="tags" translate="no">{'<span class="tag new">NOUVEAU</span>' if is_new else ''}
          {f'<span class="tag highlight">✓ {html.escape(config["highlight_label"])}</span>' if highlighted else ''}
          {'<span class="tag date-unknown">date inconnue</span>' if not date_known else ''}
          {app_tag}{tech_tags}{domain_tags}{region_tags}<span class="tag src">{source}</span></div>
        {recruiters_html}
      </article>""")

    multiple_regions = len(active_region_ids) > 1
    status_rows = "".join(
        f'<span class="src-stat st-{STATUS_CSS.get(st.status, "warn")}">'
        f'<b>{html.escape(st.source)}'
        f'{" · " + html.escape(st.region_label) if multiple_regions else ""}</b> · '
        f'{html.escape(status_label(st, st.accepted_count))}</span>'
        for st in statuses
    )

    source_chips = []
    status_priority = {"blocked": 0, "error": 1, "disabled_missing_credentials": 2,
                       "empty": 3, "deferred": 4, "not_applicable_region": 5,
                       "success": 6}
    for source_name in source_names:
        related = [st for st in statuses if st.source == source_name]
        if not related:
            related = [source_status(source_name, active_region_ids[0], regions)]
        # Une source nationale (APEC, France Travail…) est not_applicable
        # hors France : ce non-statut ne doit jamais masquer le résultat réel
        # de la région où elle a tourné.
        applicable = [st for st in related if st.status != "not_applicable_region"]
        representative = min(applicable or related,
                             key=lambda st: status_priority.get(st.status, 9))
        name = html.escape(source_name, quote=True)
        count = final_counts.get(source_name, 0)
        if not count:
            # Une source sans offre affichée n'a rien à filtrer : son état
            # (différé, bloqué…) reste lisible dans « État des connecteurs ».
            continue
        hint = html.escape(chip_hint(representative, count))
        source_chips.append(
            f'<button class="fchip source-chip" data-src="{name}" '
            f'aria-pressed="false">{name} <b>{hint}</b></button>'
        )
    filter_btns = "".join(source_chips)

    domain_chips = "".join(
        f'<button class="fchip domain-chip" data-domain="{html.escape(domain_id, quote=True)}" '
        f'aria-pressed="false">'
        f'{html.escape(domains[domain_id]["label"])} <b>({domain_counts[domain_id]})</b></button>'
        for domain_id in active_ids
    )
    single_domain_class = " single-domain" if len(active_ids) == 1 else ""
    # Plusieurs marchés actifs : tous visibles d'emblée (« Toutes »). Une
    # seule région : son chip reste actif, le groupe étant masqué.
    default_region_id = "*" if len(active_region_ids) > 1 else active_region_ids[0]
    region_chips = "".join(
        f'<button class="fchip region-chip{(" on" if region_id == default_region_id else "")}" '
        f'data-region="{html.escape(region_id, quote=True)}" '
        f'aria-pressed="{("true" if region_id == default_region_id else "false")}">'
        f'{html.escape(regions[region_id]["label"])} <b>({region_counts[region_id]})</b></button>'
        for region_id in active_region_ids
    )
    single_region_class = " single-region" if len(active_region_ids) == 1 else ""
    app_name = html.escape(str(config["app_name"]))
    tagline = html.escape(str(config["tagline"]))
    highlight_label = html.escape(str(config["highlight_label"]))
    new_offer_count = sum(1 for offer in offers if offer["id"] in new_ids)
    successful_statuses = sum(1 for status in statuses if status.status == "success")
    degraded_statuses = sum(
        1 for status in statuses if status.status in {"blocked", "error"}
    )
    data_version = str(scan_state.get("data_version") or generated_at_iso)
    state_status = scan_state.get("last_attempt_status", "success")
    state_label = SCAN_STATE_LABELS.get(state_status, state_status)
    dashboard_config_json = json.dumps({
        "highlightLabel": str(config["highlight_label"]),
        "domainLabels": {
            domain_id: domains[domain_id]["label"] for domain_id in active_ids
        },
        "regionLabels": {
            region_id: regions[region_id]["label"] for region_id in active_region_ids
        },
        "defaultRegion": default_region_id,
        "dataVersion": data_version,
        "schedule": {"minute": SCAN_CRON_MINUTE, "hoursUtc": list(SCAN_CRON_HOURS_UTC),
                     "intervalHours": SCAN_INTERVAL_HOURS},
        "stateLabels": SCAN_STATE_LABELS,
        "pollMinutes": 5,
    }, ensure_ascii=False).replace("</", "<\\/")

    html_page = f"""<!DOCTYPE html>
<html lang="fr" translate="no"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="google" content="notranslate">
<meta name="radar-generated-at" content="{html.escape(generated_at_iso, quote=True)}">
<meta name="radar-data-version" content="{html.escape(data_version, quote=True)}">
<meta name="theme-color" content="#07111f">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; base-uri 'self'; form-action 'none'; object-src 'none'">
<title>{app_name} — Dashboard</title>
<link rel="stylesheet" href="assets/dashboard.css">
</head>
<body>
<div class="shell">
<header class="topbar">
  <a class="brand" href="#top" aria-label="Accueil {app_name}">
    <span class="brand-mark" aria-hidden="true">◎</span>
    <span>{app_name}</span>
  </a>
  <div class="automation-status"><span class="live-dot" aria-hidden="true"></span><span>Scan automatique · toutes les {SCAN_INTERVAL_HOURS} h</span></div>
</header>
<main id="top">
<section class="hero" aria-labelledby="pageTitle">
  <div>
    <p class="eyebrow">Radar de stages multi-sources</p>
    <h1 id="pageTitle">Trouvez les offres qui méritent votre candidature.</h1>
    <p class="hero-copy">{tagline}. Les résultats récents sont consolidés, dédupliqués et classés automatiquement.</p>
    <div id="scanStatus" class="scan-status" data-live="scan-status" data-state="{html.escape(state_status, quote=True)}">
      <div class="scan-cell"><span>Dernier scan réussi</span><strong data-role="last-success">{_time_html(scan_state.get("last_success_at"), "datetime") or "—"}</strong></div>
      <div class="scan-cell"><span>État du dernier scan</span><strong data-role="last-state" class="state state-{html.escape(state_status, quote=True)}">{html.escape(state_label)}</strong></div>
      <div class="scan-cell"><span>Fréquence prévue</span><strong>Toutes les {SCAN_INTERVAL_HOURS} h</strong></div>
      <div class="scan-cell"><span>Prochain scan (estimation)</span><strong data-role="next-run">{_time_html(scan_state.get("next_run_estimate"), "datetime") or "—"}</strong></div>
    </div>
    <p class="scan-note">Horaires planifiés à titre indicatif : GitHub Actions peut retarder une exécution. Fenêtre d’affichage : {days_window} jours.</p>
  </div>
  <div class="hero-actions">
    <button id="refreshBtn" class="button button-secondary" type="button">
      <span class="button-icon" aria-hidden="true">↺</span><span>Actualiser les offres</span>
    </button>
  </div>
</section>

<section class="metrics" aria-label="Indicateurs du dernier scan" data-live="metrics">
  <article class="metric"><span class="metric-label">Offres actives</span><strong class="metric-value">{len(offers)}</strong><span class="metric-note">sur les {days_window} derniers jours</span></article>
  <article class="metric"><span class="metric-label">Nouvelles</span><strong class="metric-value">{new_offer_count}</strong><span class="metric-note">depuis le scan précédent</span></article>
  <article class="metric"><span class="metric-label">Offres fermées écartées</span><strong class="metric-value">{len(archived)}</strong><span class="metric-note">candidatures closes, gardées en archives</span></article>
  <article class="metric"><span class="metric-label">Recruteurs vérifiés</span><strong class="metric-value">{recruiter_total}</strong><span class="metric-note">sur {len(active_region_ids)} marchés</span></article>
  <article class="metric"><span class="metric-label">Durée du scan</span><strong class="metric-value">{human_duration(scan_duration_s)}</strong><span class="metric-note">collecte et classement</span></article>
</section>

<div class="catalog-summary" data-live="catalog">
  <span class="catalog-icon" aria-hidden="true">⌁</span>
  <span><strong>{plural(len(active_ids), "domaine")}</strong> et <strong>{plural(len(active_region_ids), "région")}</strong> analysés : {html.escape(' · '.join(active_domain_labels + active_region_labels))}</span>
</div>

<details class="source-health" data-live="source-health">
  <summary>
    <span class="source-health-title"><span class="live-dot" aria-hidden="true"></span>État des connecteurs</span>
    <span class="source-health-copy">{successful_statuses} opérationnels · {degraded_statuses} bloqués ou en erreur · afficher le détail</span>
  </summary>
  <div class="sources-panel" translate="no">{status_rows}</div>
</details>
{render_recruiter_panel(scan_state.get("recruiters") or {})}

<section class="workspace" aria-labelledby="offersTitle">
<div class="workspace-head">
  <div><p class="eyebrow">Candidatures</p><h2 id="offersTitle" class="section-title">Explorer les offres</h2></div>
  <label class="search-box" role="search">
    <span aria-hidden="true">⌕</span>
    <input id="searchInput" type="search" placeholder="Poste, entreprise ou ville…" autocomplete="off" aria-label="Rechercher une offre">
  </label>
</div>
<div class="filter-panel" aria-label="Filtres des offres">
  <div class="filter-group"><span class="filter-label">Vue</span>
    <button class="fchip view-chip on" data-view="all" aria-pressed="true">Toutes les opportunités compatibles <b id="viewAllCount"></b></button>
    <button class="fchip view-chip" data-view="best" aria-pressed="false">Meilleures correspondances (note ≥ {BEST_MATCH_THRESHOLD}) <b id="viewBestCount"></b></button>
  </div>
  <div class="filter-group"><span class="filter-label">Candidature</span>
    <button class="fchip status-chip on" data-status="todo" aria-pressed="true">Pas encore postulé <b id="todoCount"></b></button>
    <button class="fchip status-chip" data-status="applied" aria-pressed="false">Déjà postulé <b id="appliedCount"></b></button>
    <button class="fchip status-chip" data-status="all" aria-pressed="false">Toutes <b id="allStatusCount"></b></button>
  </div>
  <div class="filter-group"><span class="filter-label">Ouverture</span>
    <button class="fchip opening-chip on" data-opening="active" aria-pressed="true">Ouvertes ou non vérifiées <b id="openingActiveCount"></b></button>
    <button class="fchip opening-chip" data-opening="verified" aria-pressed="false">Ouvertes vérifiées uniquement <b id="openingVerifiedCount"></b></button>
    <button class="fchip opening-chip" data-opening="closed" aria-pressed="false">Fermées (archives) <b id="openingClosedCount"></b></button>
  </div>
  <div class="filter-group"><span class="filter-label">Recruteurs</span>
    <button class="fchip contact-chip on" data-contact="*" aria-pressed="true">Tous <b id="contactAllCount"></b></button>
    <button class="fchip contact-chip" data-contact="todo" aria-pressed="false">Non contacté <b id="contactTodoCount"></b></button>
    <button class="fchip contact-chip" data-contact="done" aria-pressed="false">Contacté <b id="contactDoneCount"></b></button>
  </div>
  <div class="filter-group" translate="no"><span class="filter-label">Date de publication</span>
    <button class="fchip age-chip" data-age="12" aria-pressed="false">Dernières 12 h <b data-age-count="12"></b></button>
    <button class="fchip age-chip" data-age="24" aria-pressed="false">Dernières 24 h <b data-age-count="24"></b></button>
    <button class="fchip age-chip" data-age="72" aria-pressed="false">3 derniers jours <b data-age-count="72"></b></button>
    <button class="fchip age-chip" data-age="168" aria-pressed="false">7 derniers jours <b data-age-count="168"></b></button>
    <button class="fchip age-chip" data-age="720" aria-pressed="false">30 derniers jours <b data-age-count="720"></b></button>
    <button class="fchip age-chip on" data-age="*" aria-pressed="true">Toutes</button>
    <button id="unknownDateToggle" class="fchip toggle-chip" aria-pressed="false" disabled>Inclure les dates inconnues</button>
  </div>
  <div class="filter-group{single_region_class}" translate="no" data-live="region-filters"><span class="filter-label">Pays</span>
    <button class="fchip region-chip{" on" if default_region_id == "*" else ""}" data-region="*" aria-pressed="{"true" if default_region_id == "*" else "false"}">Toutes</button>{region_chips}
  </div>
  <div class="filter-group" translate="no" data-live="source-filters"><span class="filter-label">Source</span>
    <button class="fchip source-chip on" data-src="*" aria-pressed="true">Toutes</button>{filter_btns}
  </div>
  <div class="filter-group{single_domain_class}" translate="no"><span class="filter-label">Domaine</span>
    <button class="fchip domain-chip on" data-domain="*" aria-pressed="true">Tous</button>{domain_chips}
  </div>
  <div class="filter-group" translate="no"><span class="filter-label">Trier</span>
    <button class="fchip sort-chip on" data-sort="desc" aria-pressed="true">↓ Plus récentes</button>
    <button class="fchip sort-chip" data-sort="asc" aria-pressed="false">↑ Plus anciennes</button>
    <button class="fchip sort-chip" data-sort="score" aria-pressed="false">★ Meilleure note</button>
  </div>
  <div class="filter-group" translate="no"><span class="filter-label">Options</span>
    <button id="highlightFilter" class="fchip" aria-pressed="false">✓ {highlight_label}</button>
  </div>
  <div class="filter-group active-row"><span class="filter-label">Actifs</span>
    <span id="activeFilters" class="active-filters" translate="no"></span>
    <button id="resetBtn" class="fchip reset-btn" disabled>✕ Réinitialiser les filtres</button>
  </div>
  <p class="tracking-help">L’ouverture d’une annonce ou d’un profil met automatiquement à jour votre suivi. Vous pouvez annuler ce statut. Un stage déjà postulé reste marqué s’il réapparaît sur un autre site ou avec un nouveau lien.</p>
  <p id="storageWarning" class="storage-warning" hidden>Ce navigateur n’enregistre pas votre suivi (navigation privée ou stockage bloqué) : il sera perdu à la fermeture de l’onglet. Exportez-le pour le conserver.</p>
  <div class="tracking-tools">
    <button id="exportTracking" class="fchip" type="button">⇩ Exporter mon suivi</button>
    <label class="fchip import-label">⇧ Importer un suivi<input id="importTracking" type="file" accept="application/json,.json" hidden></label>
  </div>
</div>
<div class="list-head"><h3 class="list-title">Offres recommandées</h3><span id="visibleCount" class="visible-count" aria-live="polite"></span></div>
<p id="emptyState" class="empty" hidden>Aucune offre ne correspond à ces filtres.</p>
<div id="jobs" data-live="jobs">{"".join(cards)}</div>
</section>
<p class="footer-note">Suivi personnel uniquement : les statuts restent dans ce navigateur, aucune candidature, aucun message ni aucune invitation n’est envoyé.</p>
</main>
</div>
<div id="toast" class="toast" role="status" aria-live="polite" hidden>
  <span id="toastMessage"></span>
  <button id="toastUndo" class="toast-undo" type="button">Annuler</button>
  <button id="toastClose" class="toast-close" type="button" aria-label="Fermer la notification">✕</button>
</div>
<script id="radarConfig" type="application/json">{dashboard_config_json}</script>
<script src="assets/dashboard.js" defer></script>
</body></html>"""
    # Les badges conditionnels peuvent laisser des espaces en fin de ligne ;
    # normaliser la sortie garde le fichier généré propre et diffable.
    html_page = "\n".join(line.rstrip() for line in html_page.splitlines()) + "\n"
    DOCS_INDEX.write_text(html_page, encoding="utf-8")


# ============================================================
# MAIN
# ============================================================

def main() -> None:
    active_ids = enabled_domain_ids()
    active_region_ids = enabled_region_ids()
    budget = calculate_scan_budget(len(active_ids), len(active_region_ids))
    print("Domaines actifs : " + ", ".join(
        f"{domain_id} ({DOMAINS[domain_id]['label']})" for domain_id in active_ids
    ))
    print("Régions actives : " + ", ".join(
        f"{region_id} ({REGIONS[region_id]['label']})" for region_id in active_region_ids
    ))
    print(f"Requêtes actives dédupliquées : {len(active_queries(active_ids=active_ids))}")
    if budget.is_high:
        print(
            f"[WARN] budget de scan élevé : {budget.domain_count} domaines × "
            f"{budget.region_count} régions = {budget.combination_count} combinaisons — "
            f"durée estimée {human_duration(budget.estimated_duration_s)} ; "
            f"results_wanted ajusté à {budget.results_wanted}",
            file=sys.stderr,
        )
    started = time.monotonic()
    all_offers, statuses = run_all_sources(
        active_domain_ids=active_ids,
        active_region_ids=active_region_ids,
        budget=budget,
    )
    scan_duration = time.monotonic() - started
    run_at = datetime.now(timezone.utc)
    validity, validity_message = run_validity(statuses)
    seen = load_seen()
    new_offers = [o for oid, o in all_offers.items() if oid not in seen]
    new_ids = {o["id"] for o in new_offers}

    final_counts = {name: 0 for name in active_source_names()}
    for o in all_offers.values():
        final_counts[o["source"]] = final_counts.get(o["source"], 0) + 1

    domain_counts = {
        domain_id: sum(domain_id in o.get("domains", []) for o in all_offers.values())
        for domain_id in active_ids
    }
    region_counts = {
        region_id: sum(region_id in o.get("regions", []) for o in all_offers.values())
        for region_id in active_region_ids
    }

    print(f"\nTotal : {len(all_offers)} offres · Nouvelles : {len(new_offers)} · "
          f"Durée : {human_duration(scan_duration)}")
    for st in statuses:
        reasons = ", ".join(
            f"{k} ×{v}" for k, v in sorted(st.reject_reasons.items(), key=lambda kv: -kv[1])
        ) or "—"
        extra = f" · {st.note}" if st.note else ""
        http = f" · {st.http_error}" if st.http_error else ""
        print(f"  - {st.source} · {st.region_label}: {status_label(st, st.accepted_count)} "
              f"[{st.status}] bruts={st.raw_count} acceptés={st.accepted_count} "
              f"rejetés={st.rejected_count} trop_anciens={st.too_old_count} "
              f"doublons={st.duplicate_count} pages={st.pages_fetched} "
              f"dates_inconnues={st.unknown_date_count} "
              f"durée={st.duration_s}s · rejets : {reasons}{extra}{http}")
        for query, stats in st.query_yield.items():
            print(f"      · '{query}' : bruts={stats['raw']} acceptés={stats['accepted']}")
    for domain_id, count in domain_counts.items():
        print(f"  - domaine {domain_id}: {count} offres")
    for region_id, count in region_counts.items():
        print(f"  - région {region_id}: {count} offres")

    save_status_json(statuses, scan_duration, active_ids, active_region_ids, budget)
    if validity == "failed":
        # Rien n'est publié : store, mémoire et dashboard restent ceux du
        # dernier run valide ; seul l'état du scan signale l'échec.
        write_scan_state("failed", validity_message, at=run_at)
        print(f"[ERREUR] scan non publié : {validity_message} — données précédentes conservées",
              file=sys.stderr)
        return

    offer_store = reconcile_offer_store(
        list(all_offers.values()), statuses, run_at=run_at
    )
    window_offers = dashboard_offers_from_store(
        offer_store, run_at,
        active_domain_ids=active_ids, active_region_ids=active_region_ids,
    )
    # Ouverture des candidatures AVANT les recruteurs : aucun budget dépensé
    # sur une offre fermée.
    application_check = verify_application_status(window_offers, new_ids, run_at)
    dashboard_offers = [o for o in window_offers if o.get("applicationStatus") != "closed"]
    archived = archived_offers_from_store(offer_store, run_at, active_ids, active_region_ids)
    update_matches(dashboard_offers)
    enrichment = enrich_recruiters(dashboard_offers, new_ids, run_at)
    print(f"Dashboard persistant : {len(dashboard_offers)} offres actives · "
          f"{len(archived)} fermées en archives · store={len(offer_store)} entrées")

    dashboard_url = os.environ.get("DASHBOARD_URL", "")
    closed_ids = {o["id"] for o in archived}
    new_offers = [o for o in new_offers if o["id"] not in closed_ids]
    if new_offers:
        if os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASS"):
            try:
                send_email(new_offers, dashboard_url, DOMAINS, APP_CONFIG, REGIONS)
                print("Email envoyé.")
            except Exception as e:
                print(f"[ERREUR] email : {e}", file=sys.stderr)
        else:
            print("[INFO] SMTP non configuré (SMTP_USER/SMTP_PASS absents) — pas d'email envoyé.")

    state = make_scan_state(
        validity, validity_message, at=run_at,
        data_version=run_at.strftime("%Y%m%dT%H%M%SZ"),
        extra={"offers": len(dashboard_offers), "new_offers": len(new_offers),
               "closed_offers": len(archived), "application_status": application_check,
               "recruiters": enrichment})
    save_offer_store(offer_store)
    render_dashboard(dashboard_offers, new_ids, statuses, scan_duration,
                     DOMAINS, APP_CONFIG, active_ids, REGIONS, active_region_ids,
                     scan_state=state, archived=archived)
    save_seen(seen | set(all_offers.keys()))
    save_scan_state(state)


def offer_texts() -> dict[str, str]:
    """Textes d'annonce lus pendant ce run : descriptions des sources et
    pages ouvertes par la vérification des candidatures."""
    texts = dict(RUN_DESCRIPTIONS)
    try:
        import application_status
        import recruiters
        for offer_id_value, page in application_status.READ_PAGES.items():
            text = recruiters.html_to_text(page)
            if len(text) > len(texts.get(offer_id_value, "")):
                texts[offer_id_value] = text[:12000]
    except Exception as exc:
        print(f"[WARN] textes d'annonce : {safe_error(exc)}", file=sys.stderr)
    return texts


def update_matches(offers: list[dict]) -> None:
    """Note personnalisée (0-100). Recalculée quand le texte de l'annonce est
    lu ; sinon la dernière note fondée sur la description est conservée."""
    try:
        import matching
        texts = offer_texts()
        for offer in offers:
            text = texts.get(offer["id"], "")
            stored = offer.get("match") or {}
            if len(text) > 200 or stored.get("basis") != "description":
                if text:
                    offer["technologies"] = extract_technologies(f"{offer['title']} {text}")
                offer["match"] = matching.compute_match(offer["title"], text,
                                                        offer.get("technologies"))
    except Exception as exc:
        print(f"[WARN] classement personnalisé : {safe_error(exc)}", file=sys.stderr)


def verify_application_status(offers: list[dict], new_ids: set, now: datetime) -> dict:
    """applicationStatus des offres affichables ; un échec ne bloque pas le scan."""
    try:
        import application_status
        stats = application_status.verify_offers(
            offers, run_iso=now.isoformat(timespec="seconds"), descriptions=RUN_DESCRIPTIONS,
            settings=APP_CONFIG.get("application_check", {}), now=now, priority_ids=new_ids)
    except Exception as exc:
        print(f"[WARN] vérification des candidatures : {safe_error(exc)}", file=sys.stderr)
        return {"error": safe_error(exc)[:200]}
    summary = {"open": stats.open, "closed": stats.closed, "unknown": stats.unknown,
               "newly_closed": stats.newly_closed, "pages_checked": stats.checked_pages,
               "skipped_budget": stats.skipped_budget,
               "reasons": dict(sorted(stats.by_reason.items(), key=lambda kv: -kv[1])[:12])}
    print(f"Candidatures : {stats.open} ouvertes · {stats.closed} fermées "
          f"({stats.newly_closed} nouvelles) · {stats.unknown} non vérifiables · "
          f"{stats.checked_pages} pages vérifiées · {stats.skipped_budget} reportées (budget)")
    return summary


def enrich_recruiters(offers: list[dict], new_ids: set, now: datetime) -> dict:
    """Recruteurs des offres affichées ; un échec n'interrompt jamais le scan."""
    try:
        import recruiters
        settings = {**recruiters.DEFAULT_SETTINGS, **APP_CONFIG.get("recruiter_search", {})}
        api_key = os.environ.get("TAVILY_API_KEY", "").strip()
        usage = recruiters.tavily_usage(api_key) if api_key else None
        allowed, budget_detail = recruiters.searches_budget(settings, usage, now)
        stats = recruiters.enrich_offers(
            offers, descriptions=offer_texts(), hints=RUN_RECRUITER_HINTS,
            settings=settings, api_key=api_key,
            region_labels={rid: REGIONS[rid]["label"] for rid in REGIONS},
            now=now, priority_ids=new_ids, searches_allowed=allowed,
            budget_detail=budget_detail,
        )
        cache = recruiters.load_cache()
    except Exception as exc:
        print(f"[WARN] recruteurs : {safe_error(exc)}", file=sys.stderr)
        return {"error": safe_error(exc)[:200]}
    companies = cache.get("companies", {})
    statuses = {}
    for entry in companies.values():
        statuses[entry.get("status", "?")] = statuses.get(entry.get("status", "?"), 0) + 1
    summary = {
        "companies_total": len({f"{recruiters.company_key(o.get('company', ''))}|"
                                f"{'|'.join(o.get('regions') or [])}" for o in offers}),
        "companies_pending": stats.companies_pending,
        "companies_searched_total": sum(1 for e in companies.values() if e.get("checked_at")),
        "companies_searched_run": stats.companies_searched,
        "companies_by_status": statuses,
        "pages_read": stats.pages_read,
        "pages_blocked": stats.pages_blocked,
        "pages_skipped_robots": stats.pages_skipped_robots,
        "candidates_rejected": stats.candidates_rejected,
        "contacts_found": stats.contacts_found,
        "offers_with_people": stats.offers_with_people,
        "people_from_offers": stats.people_from_offers,
        "searches_used": stats.searches_used,
        "searches_allowed": stats.searches_allowed,
        "budget": stats.budget_detail,
        "tavily_month_used": (usage or {}).get("used"),
        "tavily_month_limit": (usage or {}).get("limit"),
        "errors": [safe_error(RuntimeError(e))[:160] for e in stats.errors[:10]],
        "notes": stats.notes,
    }
    print(f"Recruteurs : {stats.contacts_found} contacts · {stats.offers_with_people} offres avec contact · "
          f"{stats.companies_searched} entreprises recherchées ce scan, {summary['companies_pending']} en attente · "
          f"{stats.searches_used}/{stats.searches_allowed} recherches ({stats.budget_detail}) · "
          f"{stats.pages_read} pages lues, {stats.pages_blocked} bloquées, "
          f"{stats.pages_skipped_robots} refusées (robots/exclues) · "
          f"{stats.candidates_rejected} candidats écartés · erreurs={len(stats.errors)}")
    for trace in stats.traces:
        print(f"  · {trace['company']} ({trace['country']}) : "
              + " | ".join(f"« {q['query']} » {q['status']}" for q in trace["queries"])
              + f" → {sum(1 for p in trace['pages'] if p['status'] == 'ok')} pages lues, "
              f"{len(trace['accepted'])} retenus, {len(trace['rejected'])} écartés")
    return summary


def validate_published_output() -> list[str]:
    """Contrôles avant publication : JSON lisibles, dashboard cohérent avec
    l'état du scan. Retourne la liste des problèmes (vide = publiable)."""
    problems: list[str] = []
    try:
        load_offer_store()
    except Exception as exc:
        problems.append(f"data/offers.json illisible : {exc}")
    state = load_scan_state()
    if not state:
        problems.append("docs/scan_state.json absent ou illisible")
    try:
        page = DOCS_INDEX.read_text(encoding="utf-8")
    except OSError as exc:
        return problems + [f"docs/index.html absent : {exc}"]
    if 'id="jobs"' not in page or "assets/dashboard.js" not in page:
        problems.append("docs/index.html incomplet")
    version = re.search(r'<meta name="radar-data-version" content="([^"]*)"', page)
    if state and state.get("last_attempt_status") != "failed" and (
            not version or version.group(1) != state.get("data_version")):
        problems.append("version du dashboard différente de scan_state.json")
    return problems


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--record-failure":
        message = " ".join(sys.argv[2:]) or "le workflow a échoué avant publication"
        write_scan_state("failed", message)
        print(f"État du scan : échec enregistré ({message})")
    elif len(sys.argv) >= 2 and sys.argv[1] == "--validate-output":
        issues = validate_published_output()
        for issue in issues:
            print(f"[ERREUR] {issue}", file=sys.stderr)
        sys.exit(1 if issues else 0)
    else:
        main()
