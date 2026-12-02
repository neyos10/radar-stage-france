"""Recruteurs (extraction multi-formats, budget, caches, statuts), empreinte des
doublons et note personnalisée. Aucun accès réseau."""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import matching
import recruiters as r
import scan

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
T = NOW.isoformat(timespec="seconds")


def extract(page, company="Coface", url="https://www.example-news.com/article", country="", official=False):
    return r.extract_people(page, url, company, T, country=country, official=official)


class TestExtractionFormats(unittest.TestCase):
    def test_team_cards_keep_name_title_and_profile_together(self):
        page = """<html><body><h1>L'équipe recrutement de Coface</h1>
          <div class="card"><h3>Sara Benali</h3><p>Chargée de recrutement</p>
            <a href="https://www.linkedin.com/in/sara-benali">LinkedIn</a></div>
          <div class="card"><h3>Youssef Amrani</h3><p>Talent Acquisition Partner</p></div>
        </body></html>"""
        accepted, rejected = extract(page, url="https://www.coface.com/equipe", official=True)
        by_name = {p["name"]: p for p in accepted}
        self.assertEqual(set(by_name), {"Sara Benali", "Youssef Amrani"})
        self.assertEqual(by_name["Sara Benali"]["title"], "Chargée de recrutement")
        self.assertEqual(by_name["Sara Benali"]["profile_url"], "https://www.linkedin.com/in/sara-benali")
        self.assertEqual(by_name["Youssef Amrani"]["profile_url"], "")       # jamais emprunté au voisin
        self.assertEqual(by_name["Sara Benali"]["confidence"], "high")      # page officielle
        self.assertEqual(by_name["Sara Benali"]["association"], "entreprise")
        self.assertEqual(by_name["Sara Benali"]["association"], "entreprise")   # affiché « rattachement non confirmé »

    def test_two_lines_title_before_name_and_tables(self):
        page = """<html><body><p>Coface Maroc recrute ses stagiaires PFE.</p>
          <p>Leila El Amrani<br>Responsable recrutement Maroc</p>
          <p>Talent acquisition specialist : Karim Idrissi</p>
          <table><tr><td>Nadia Tazi</td><td>HR Business Partner</td></tr></table>
        </body></html>"""
        accepted, _ = extract(page, country="maroc")
        by_name = {p["name"]: p for p in accepted}
        self.assertEqual(set(by_name), {"Leila El Amrani", "Karim Idrissi", "Nadia Tazi"})
        self.assertEqual(by_name["Leila El Amrani"]["entity"], "maroc")
        self.assertEqual(by_name["Nadia Tazi"]["confidence"], "medium")      # RH sans lien stages

    def test_structured_person_data(self):
        page = """<html><head><script type="application/ld+json">
          {"@context":"https://schema.org","@graph":[
            {"@type":"Person","name":"Imane Alaoui","jobTitle":"Campus Recruiter","worksFor":{"name":"Coface"}},
            {"@type":"Person","name":"Paul Martin","jobTitle":"Recruiter","worksFor":{"name":"Accenture"}}]}
          </script></head><body>Coface</body></html>"""
        accepted, rejected = extract(page)
        self.assertEqual([p["name"] for p in accepted], ["Imane Alaoui"])
        self.assertTrue(any(x["name"] == "Paul Martin" and "autre organisation" in x["reason"] for x in rejected))
        micro = """<div itemscope itemtype="https://schema.org/Person"><span itemprop="name">Hugo Bernard</span>
          <span itemprop="jobTitle">Data Engineering Manager</span></div><p>Chez Coface</p>"""
        accepted, _ = extract(micro)
        self.assertEqual([(p["name"], p["confidence"]) for p in accepted], [("Hugo Bernard", "low")])

    def test_rejections_are_explained(self):
        page = """<html><body><h2>Coface</h2>
          <div><p>Bac Libre</p><p>Chargé de recrutement</p></div>
          <div><p>Job Description</p><p>Coface recrute un Talent Acquisition</p></div>
          <div><p>Anne Roux</p><p>Marc Petit</p><p>Chargés de recrutement</p></div>
          <p>Julie Moreau, Recruteuse chez Accenture</p>
          <p>Youssef B. — Talent Acquisition</p>
        </body></html>"""
        accepted, rejected = extract(page)
        self.assertEqual(accepted, [])
        reasons = {x["name"]: x["reason"] for x in rejected}
        self.assertIn("mot courant", reasons["Bac Libre"])
        self.assertIn("mot courant", reasons["Job Description"])
        self.assertIn("plusieurs personnes", reasons["Anne Roux / Marc Petit"])
        self.assertIn("autre organisation", reasons["Julie Moreau"])

    def test_company_absent_or_not_associated(self):
        page = "<html><body><div><p>Sara Benali</p><p>Chargée de recrutement</p></div></body></html>"
        accepted, rejected = extract(page)
        self.assertEqual(accepted, [])
        self.assertIn("entreprise absente", rejected[0]["reason"])


class TestBudgetAndCache(unittest.TestCase):
    SETTINGS = {**r.DEFAULT_SETTINGS}

    def test_budget_from_real_shared_usage(self):
        allowed, detail = r.searches_budget(self.SETTINGS, {"used": 30, "limit": 1000}, NOW)
        # 30 jours restants × 2 passages = 60 ; 1000 − 30 − 50 − 13×60 = 140 → 2 par scan
        self.assertEqual(allowed, 2)
        self.assertIn("60 passages restants", detail)
        self.assertEqual(r.searches_budget(self.SETTINGS, {"used": 950, "limit": 1000}, NOW)[0], 0)
        late = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        self.assertEqual(r.searches_budget(self.SETTINGS, {"used": 500, "limit": 1000}, late)[0], 6)
        self.assertEqual(r.searches_budget(self.SETTINGS, None, NOW)[0], 2)

    def search_entry(self, search, previous=None, reader_pages=None, now=NOW):
        stats = r.EnrichmentStats()
        session = mock.Mock()
        pages = reader_pages or {}

        def get(url, headers=None, timeout=None):
            if url.endswith("/robots.txt"):
                return mock.Mock(status_code=404, text="")
            code, text = pages.get(url, (404, ""))
            return mock.Mock(status_code=code, text=text, headers={"Content-Type": "text/html"})
        session.get = get
        reader = r.PageReader(session=session, delay_s=0, sleep=lambda _s: None)
        entry = r.search_company("Coface", "France", "", api_key="k", settings=self.SETTINGS,
                                 stats=stats, reader=reader, search=search, now=now, previous=previous)
        return entry, stats

    def test_found_empty_blocked_error_ttls_and_trace(self):
        careers = "https://www.coface.com/careers"
        team = "<html><body>Coface<div><p>Sara Benali</p><p>Chargée de recrutement</p></div></body></html>"
        found, stats = self.search_entry(lambda *a, **k: [{"url": careers, "title": ""}],
                                         reader_pages={careers: (200, team)})
        self.assertEqual(found["status"], "found")
        self.assertEqual(found["next_check_at"], (NOW + timedelta(days=21)).isoformat(timespec="seconds"))
        self.assertEqual(found["trace"]["accepted"][0]["name"], "Sara Benali")
        self.assertEqual(found["trace"]["pages"][0], {"url": careers, "status": "ok"})

        empty, _ = self.search_entry(lambda *a, **k: [{"url": careers, "title": ""}],
                                     reader_pages={careers: (200, "<p>Coface carrières</p>")})
        self.assertEqual(empty["status"], "empty")
        self.assertEqual(empty["next_check_at"], (NOW + timedelta(days=5)).isoformat(timespec="seconds"))

        blocked, _ = self.search_entry(lambda *a, **k: [{"url": careers, "title": ""}],
                                       reader_pages={careers: (403, "")}, previous=found)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["people"], found["people"])                 # contacts fiables gardés
        self.assertEqual(blocked["checked_at"], found["checked_at"])          # pas de fausse vérification
        self.assertEqual(blocked["next_check_at"], (NOW + timedelta(hours=12)).isoformat(timespec="seconds"))

        def broken(*_a, **_k):
            raise RuntimeError("quota")
        error, stats = self.search_entry(broken, previous={**found, "attempts": 1, "status": "error"})
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["people"], found["people"])
        self.assertEqual(error["next_check_at"], (NOW + timedelta(hours=24)).isoformat(timespec="seconds"))
        self.assertTrue(all("échec" in q["status"] for q in error["trace"]["queries"]))

    def test_queries_rotate_between_passes(self):
        seen = []
        first, _ = self.search_entry(lambda key, q, **k: seen.append(q) or [])
        self.search_entry(lambda key, q, **k: seen.append(q) or [], previous=first)
        self.assertEqual(len(set(seen)), 4)
        self.assertIn("Coface recrutement stage France", seen)
        self.assertIn("Coface recrutement data", seen)

    def test_old_cache_entries_are_migrated_without_21_day_lock(self):
        old = {"checked_at": "2026-11-29T20:00:00+00:00", "people": [], "queries": ["x"]}
        migrated = r.migrate_entry(old, self.SETTINGS)
        self.assertEqual(migrated["status"], "empty")
        self.assertEqual(migrated["next_check_at"], "2026-12-04T20:00:00+00:00")


class TestOfferStatusesAndQueue(unittest.TestCase):
    def offer(self, oid, company, score=50, region="france"):
        return {"id": oid, "company": company, "title": "Stage Data Engineer", "url": f"https://e.com/{oid}",
                "regions": [region], "location": "Paris", "match": {"score": score}}

    def test_status_per_offer_and_best_offers_first(self):
        offers = [self.offer("a", "Alpha", 40), self.offer("b", "Beta", 92), self.offer("c", "Gamma", 70)]
        searched = []

        def search(_key, query, **_k):
            searched.append(query.split()[0])
            return []
        with tempfile.TemporaryDirectory() as tmp:
            stats = r.enrich_offers(offers, descriptions={}, hints={}, api_key="k", search=search,
                                    cache_path=Path(tmp) / "c.json", now=NOW, searches_allowed=2,
                                    region_labels={"france": "France"},
                                    settings={"queries_per_company": 2})
        self.assertEqual(set(searched), {"Beta"})                            # meilleure note d'abord
        by_id = {o["id"]: o for o in offers}
        self.assertEqual(by_id["b"]["recruiter_status"], "none")
        self.assertEqual(by_id["b"]["recruiters_checked_at"], T)
        self.assertEqual(by_id["a"]["recruiter_status"], "pending")
        self.assertEqual(by_id["a"]["recruiters_checked_at"], "")            # jamais vérifiée
        self.assertEqual(stats.companies_pending, 2)

    def test_no_key_means_pending_never_verified(self):
        offers = [self.offer("a", "Alpha")]
        with tempfile.TemporaryDirectory() as tmp:
            r.enrich_offers(offers, descriptions={}, hints={}, api_key="", cache_path=Path(tmp) / "c.json", now=NOW)
        self.assertEqual(offers[0]["recruiter_status"], "pending")
        self.assertEqual(offers[0]["recruiters_checked_at"], "")


class TestFingerprintAndMatching(unittest.TestCase):
    def test_duplicates_share_a_fingerprint_but_cities_stay_distinct(self):
        a = {"company": "Schneider Electric", "title": "Stage Data Analyst E-commerce (H/F)", "location": "Paris, Île-de-France"}
        b = {"company": "Schneider Electric SA", "title": "stage data analyst ecommerce", "location": "France"}
        c = {"company": "CGI", "title": "Stage Data Engineer", "location": "Lyon"}
        d = {"company": "CGI", "title": "Stage Data Engineer", "location": "92 - Nanterre"}
        self.assertEqual(scan.offer_fingerprint(a)[0], scan.offer_fingerprint(b)[0])
        self.assertEqual(scan.offer_fingerprint(b)[1], "")
        self.assertEqual(scan.offer_fingerprint(c)[0], scan.offer_fingerprint(d)[0])
        self.assertEqual((scan.offer_fingerprint(c)[1], scan.offer_fingerprint(d)[1]), ("lyon", "nanterre"))

    def test_match_ranks_preferences_without_excluding(self):
        de = matching.compute_match("Stage Data Engineer", "Pipelines Airflow, Spark et SQL sur Azure.")
        ds = matching.compute_match("Stage Data Scientist", "Préparation des données en SQL, pipelines, tableaux de bord Power BI.")
        dl = matching.compute_match("Stage Deep Learning vision par ordinateur", "Recherche en réseaux de neurones.")
        self.assertGreater(de["score"], ds["score"])
        self.assertGreater(ds["score"], dl["score"])
        self.assertGreater(dl["score"], 0)                                   # jamais exclue
        self.assertIn("Azure à apprendre", de["reason"])
        self.assertTrue(de["reason"].startswith("Bon match"))
        no_azure = matching.compute_match("Stage Data Engineer", "Pipelines Airflow, Spark et SQL.")
        self.assertLessEqual(no_azure["score"] - de["score"], 10)            # pénalité modérée
        for m in (de, ds, dl):
            self.assertTrue(0 <= m["score"] <= 100)

    def test_card_exposes_note_reason_and_fingerprint(self):
        o, _ = scan.make_offer("Stage Data Engineer", "ACME", "Lyon", "https://e.com/x", "LinkedIn",
                               NOW.date().isoformat(), now=NOW, description="Airflow, Spark, SQL, Azure.")
        o["match"] = matching.compute_match(o["title"], "Airflow, Spark, SQL, Azure.")
        o["recruiter_status"] = "none"
        o["recruiters_checked_at"] = T
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "index.html"
            with mock.patch.object(scan, "DOCS_INDEX", target):
                scan.render_dashboard([o], set())
            page = target.read_text(encoding="utf-8")
        self.assertIn(f'Note <b>{o["match"]["score"]}</b>/100', page)
        self.assertIn("Azure à apprendre", page)
        self.assertIn(f'data-fp="{scan.offer_fingerprint(o)[0]}" data-city="lyon"', page)
        self.assertIn("Recherche effectuée", page)
        self.assertIn('data-view="best"', page)
        self.assertIn('id="exportTracking"', page)


if __name__ == "__main__":
    unittest.main()
