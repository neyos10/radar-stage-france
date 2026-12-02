"""Note de correspondance personnalisée (0-100), explicable.

Deux dimensions séparées, combinées en une note globale :
- intérêt du domaine selon les préférences (data/profile.json) ;
- compatibilité avec les compétences (connues / à apprendre).

Le score brut de mots-clés du domaine (titre +3, description +1, sans
maximum) reste le filtre d'admission des offres ; il n'est jamais présenté
comme une note. La note ne retire aucune offre : elle classe.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

PROFILE_FILE = Path("data/profile.json")


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    return " " + re.sub(r"[^a-z0-9+#]+", " ", text).strip() + " "


def _has(text: str, keyword: str) -> bool:
    return f" {_fold(keyword).strip()} " in text


@lru_cache(maxsize=4)
def load_profile(path: str | None = None) -> dict:
    return json.loads(Path(path or PROFILE_FILE).read_text(encoding="utf-8"))


def _domain_hits(text: str, groups: dict) -> list[str]:
    return [label for label, words in groups.items() if any(_has(text, w) for w in words)]


START_RE = re.compile(r"\b(janvier|fevrier|mars|january|february|march|jan|feb|fev|mar)\w*\s+2027\b")
LONG_RE = re.compile(r"\b(6 mois|six mois|6 months|pfe|projet de fin d etudes|fin d etudes|end of studies|final year)\b")
SHORT_RE = re.compile(r"\b([1-3] mois|[1-3] months|stage d ete|summer internship|stage ouvrier)\b")
WORK_STUDY_RE = re.compile(r"\b(alternance|alternant|apprentissage|apprenti|work study)\b")


def compute_match(title: str, description: str = "", technologies: list[str] | None = None,
                  profile: dict | None = None) -> dict:
    profile = profile or load_profile()
    title_t = _fold(title)
    body_t = _fold(f"{description} {' '.join(technologies or [])}")
    all_t = title_t + body_t
    domains = profile["domains"]
    basis = "description" if len(description or "") > 200 else "titre"

    # --- intérêt du domaine
    pref_title = _domain_hits(title_t, domains["preferred"])
    pref_body = _domain_hits(body_t, domains["preferred"])
    rel_title = _domain_hits(title_t, domains["related"])
    rel_body = _domain_hits(body_t, domains["related"])
    dist_title = _domain_hits(title_t, domains["distant"])
    data_work = sum(1 for w in domains["data_work_signals"] if _has(all_t, w))
    if pref_title:
        interest = 95 if not dist_title else 80
        main = pref_title[0]
    elif dist_title:
        # IA / ML : jamais exclue ; remontée si les missions comptent une part
        # réelle de pipelines, SQL, reporting ou plateforme de données.
        if data_work >= 2:
            interest = 70 if len(pref_body) >= 2 else 62
            main = dist_title[0] + " avec part données"
        else:
            interest = 40
            main = dist_title[0]
    elif pref_body and len(pref_body) >= 2:
        interest = min(85, 70 + 5 * len(pref_body))
        main = pref_body[0]
    elif rel_title:
        interest = 68
        main = rel_title[0]
    elif pref_body:
        interest = 65
        main = pref_body[0]
    elif rel_body:
        interest = 55
        main = rel_body[0]
    else:
        interest = 50
        main = "Data (périmètre peu détaillé)"

    # --- compétences
    known = [(name, w) for name, w in profile["skills_known"].items() if _has(all_t, name)]
    missing = [name for name in profile["skills_missing"] if _has(all_t, name)]
    seen = set()
    known = [(n, w) for n, w in known if not (n.lower() in seen or seen.add(n.lower()))]
    if known or missing:
        weight = sum(w * (2 if _has(title_t, n) else 1) for n, w in known)
        skills = 50 + min(45, 6 * weight) - min(24, 8 * len(missing))
    else:
        skills = 55          # compétences non détaillées : neutre
    skills = max(0, min(100, skills))

    # --- adéquation PFE (léger)
    bonus, notes = 0, []
    if LONG_RE.search(all_t):
        bonus += 4
        notes.append("PFE / 6 mois")
    if START_RE.search(all_t):
        bonus += 4
        notes.append("début janvier-mars 2027")
    if SHORT_RE.search(all_t):
        bonus -= 10
        notes.append("stage court")
    if WORK_STUDY_RE.search(all_t):
        bonus -= 10
        notes.append("alternance")

    weights = profile["weights"]
    score = round(weights["interest"] * interest + weights["skills"] * skills + bonus)
    score = max(0, min(100, score))

    # --- raison courte
    if score >= 75:
        quality = "Bon match"
    elif score >= 60:
        quality = "Match correct"
    else:
        quality = "Match partiel"
    top = sorted(known, key=lambda kw: -kw[1])[:3]
    parts = [f"{quality} {'/'.join(n for n, _ in top)}" if top else f"{quality} — compétences non détaillées"]
    if missing:
        parts.append(f"{'/'.join(missing[:2])} à apprendre")
    parts.append(main)
    if notes:
        parts.append(", ".join(notes))
    return {
        "score": score,
        "interest": interest,
        "skills": skills,
        "reason": " ; ".join(parts),
        "known": [n for n, _ in known],
        "missing": missing,
        "domain": main,
        "basis": basis,
    }
