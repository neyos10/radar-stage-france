"""Recruteurs, dates de publication, état du scan et publication sûre.
Aucun accès réseau : recherche et pages sont simulées."""

import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import recruiters
import scan

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def make(title="Stage Data Engineer", company="Coface", url="https://example.com/o/1",
         source="LinkedIn", date="", description="", region_id="france", now=NOW, **kw):
    offer, reason = scan.make_offer(title, company, "Paris", url, source, date,
                                    description=description, region_id=region_id, now=now, **kw)
    assert reason is None, reason
    return offer


class TestPublicationDates(unittest.TestCase):
    def test_precision_never_turns_a_day_into_a_time(self):
        cases = {
            "2026-11-28": "day",
            "2026-11-27T00:00:00+00:00": "day",
            "2026-11-28T10:12:00+0000": "datetime",
            "2026-11-28T10:39:48.660Z": "datetime",
            "il y a 3 heures": "datetime",
            "2 hours ago": "datetime",
            "today": "day",
            "hier": "day",
        }
        for raw, expected in cases.items():
            parsed = scan.parse_offer_date(raw, NOW)
            self.assertEqual(scan.date_precision(raw, parsed), expected, raw)
        self.assertEqual(scan.date_precision("", None), "")

    def test_offer_keeps_published_at_and_never_uses_scan_time(self):
        dated = make(date="2026-11-28T10:12:00+00:00")
        self.assertEqual(dated["published_at"], "2026-11-28T10:12:00+00:00")
        self.assertEqual(dated["published_precision"], "datetime")
        unknown = make(url="https://example.com/o/2")
        self.assertEqual(unknown["published_at"], "")
        self.assertEqual(unknown["published_precision"], "")
        self.assertFalse(unknown["date_known"])

    def test_legacy_store_entries_are_backfilled_from_raw_date(self):
        legacy = {"date_known": True, "date": "2026-11-28", "date_raw": "2026-11-28",
                  "first_seen": "2026-11-28T15:00:00+00:00"}
        self.assertEqual(scan.offer_publication(legacy),
                         ("2026-11-28T00:00:00+00:00", "day"))
        legacy_time = {"date_known": True, "date": "2026-11-28",
                       "date_raw": "2026-11-28T09:30:00+0000"}
        published, precision = scan.offer_publication(legacy_time)
        self.assertEqual(precision, "datetime")
        self.assertTrue(published.startswith("2026-11-28T09:30:00"))
        self.assertEqual(scan.offer_publication({"date_known": False}), ("", ""))

    def test_technologies_are_extracted_from_title_and_description(self):
        offer = make(description="Pipelines PySpark et Spark, SQL, Power BI, Azure Data Factory, dbt.")
        self.assertEqual(offer["technologies"][:4], ["SQL", "PySpark", "Power BI", "Azure"])
        self.assertNotIn("Spark", offer["technologies"])

    def test_collection_window_overlaps_two_scan_intervals(self):
        self.assertGreaterEqual(scan.OFFER_WINDOW_HOURS, 2 * scan.SCAN_INTERVAL_HOURS)
        recent = make(date=(NOW - timedelta(hours=30)).isoformat(), url="https://e.com/30h")
        self.assertIsNotNone(recent)


class TestRecruiterExtraction(unittest.TestCase):
    DESCRIPTION = (
        "Envoyez votre candidature à Sara Benali, Chargée de recrutement chez Coface Maroc.\n"
        "Contact : Mme Leila El Amrani\n"
        "Votre interlocuteur : Youssef B.\n"
        "responsable rh : envoyez votre cv\n"
        "Questions : recrutement@coface.ma\n")

    def test_only_full_names_written_in_the_ad_are_kept(self):
        people = recruiters.people_from_description(
            self.DESCRIPTION, "Coface", "https://example.com/o/1", "2026-11-29T12:00:00+00:00")
        names = sorted(p["name"] for p in people)
        self.assertEqual(names, ["Leila El Amrani", "Sara Benali"])
        sara = next(p for p in people if p["name"] == "Sara Benali")
        self.assertEqual(sara["title"], "Chargée de recrutement chez Coface Maroc")
        self.assertEqual(sara["confidence"], "high")
        self.assertEqual(sara["evidence_url"], "https://example.com/o/1")
        leila = next(p for p in people if p["name"] == "Leila El Amrani")
        self.assertEqual(leila["title"], "")              # jamais inventé
        for p in people:
            for key in ("name", "title", "company", "profile_url", "evidence_url", "source_type",
                        "verified_at", "confidence", "justification", "id"):
                self.assertIn(key, p)

    def test_emails_only_when_published_and_never_guessed(self):
        self.assertEqual(recruiters.published_emails(self.DESCRIPTION), ["recrutement@coface.ma"])
        self.assertEqual(recruiters.published_emails("Contact : Sara Benali"), [])
        channel = recruiters.offer_channel({"url": "https://e.com/x"}, self.DESCRIPTION, None, "t")
        self.assertEqual(channel["url"], "mailto:recrutement@coface.ma")

    def test_page_people_need_company_context_and_role(self):
        page = ("<html><body><h2>Équipe Coface</h2>"
                "<p>Hanane Agla – Talent Acquisition Manager chez Coface</p>"
                "<p>Karim Idrissi, Head of Data</p>"
                "<p>Nadia Tazi, Comptable</p>"
                "<a href='https://www.linkedin.com/in/hanane-agla'>Hanane Agla</a></body></html>")
        people = {p["name"]: p for p in recruiters.people_from_page(
            page, "https://coface.com/equipe", "Coface", "t")}
        self.assertEqual(set(people), {"Hanane Agla", "Karim Idrissi"})
        self.assertEqual(people["Hanane Agla"]["confidence"], "medium")
        self.assertEqual(people["Hanane Agla"]["profile_url"], "https://www.linkedin.com/in/hanane-agla")
        self.assertEqual(people["Karim Idrissi"]["confidence"], "low")
        self.assertEqual(recruiters.people_from_page(page, "https://x.com", "Danone", "t"), [])

    def test_recruiter_ids_are_stable(self):
        a = recruiters.recruiter_id("Coface SA", "Sara Benali")
        self.assertEqual(a, recruiters.recruiter_id("COFACE", "Sara  Benali"))
        self.assertNotEqual(a, recruiters.recruiter_id("Coface", "Sara Benali", "https://p"))


class FakeResponse:
    def __init__(self, text="", status=200, headers=None):
        self.text = text
        self.status_code = status
        self.headers = headers or {"Content-Type": "text/html"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        value = self.pages.get(url)
        if value is None:
            return FakeResponse("", 404)
        return FakeResponse(value)


class TestPageReader(unittest.TestCase):
    def test_linkedin_is_never_requested_and_robots_is_respected(self):
        session = FakeSession({
            "https://site.example/robots.txt": "User-agent: *\nDisallow: /prive/\n",
            "https://site.example/equipe": "<p>ok</p>",
        })
        reader = recruiters.PageReader(session=session, delay_s=0, sleep=lambda _s: None)
        self.assertFalse(reader.allowed("https://www.linkedin.com/in/someone"))
        self.assertFalse(reader.allowed("https://site.example/prive/page"))
        self.assertEqual(reader.read("https://site.example/equipe"), "<p>ok</p>")
        self.assertFalse(any("linkedin" in url for url in session.calls))


class TestEnrichment(unittest.TestCase):
    def offers(self):
        first = make(url="https://jobs.smartrecruiters.com/Coface/1", source="SmartRecruiters",
                     description="Contact : Sara Benali")
        second = make(title="Stage Data Analyst", company="Danone", url="https://e.com/danone",
                      region_id="maroc")
        return [dict(first), dict(second)]

    def reader(self):
        session = FakeSession({
            "https://www.coface.com/robots.txt": "User-agent: *\nAllow: /\n",
            "https://www.coface.com/careers": "<p>Join Coface careers</p>"
                                              "<p>Hanane Agla – Talent Acquisition Manager, Coface</p>",
        })
        return recruiters.PageReader(session=session, delay_s=0, sleep=lambda _s: None), session

    def test_budget_cache_and_assembly(self):
        searches = []

        def search(_key, query):
            searches.append(query)
            return [{"url": "https://www.linkedin.com/in/x", "title": "x"},
                    {"url": "https://www.coface.com/careers", "title": "Careers"}]

        offers = self.offers()
        descriptions = {offers[0]["id"]: "Contact : Sara Benali"}
        reader, session = self.reader()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "recruiters.json"
            stats = recruiters.enrich_offers(
                offers, descriptions=descriptions, hints={}, api_key="test",
                settings={"max_searches_per_run": 2, "queries_per_company": 2},
                cache_path=cache, region_labels={"france": "France", "maroc": "Maroc"},
                now=NOW, search=search, reader=reader)
            self.assertEqual(stats.searches_used, 2)                 # budget respecté
            self.assertEqual(len(searches), 2)
            self.assertFalse(any("linkedin" in url for url in session.calls))
            coface = offers[0]
            names = [p["name"] for p in coface["recruiters"]]
            self.assertEqual(names, ["Sara Benali", "Hanane Agla"])  # annonce d'abord
            self.assertEqual(coface["recruiters"][1]["evidence_url"], "https://www.coface.com/careers")
            danone = offers[1]
            self.assertEqual(danone["recruiters"], [])
            self.assertEqual(danone["recruiter_channel"]["url"], "https://e.com/danone")
            # Run suivant : l'entreprise est en cache, aucune nouvelle recherche
            # pour elle ; le budget passe à l'entreprise suivante.
            searches.clear()
            offers2 = self.offers()
            stats2 = recruiters.enrich_offers(
                offers2, descriptions={}, hints={}, api_key="test",
                settings={"max_searches_per_run": 2, "queries_per_company": 2},
                cache_path=cache, region_labels={"france": "France", "maroc": "Maroc"},
                now=NOW + timedelta(hours=12), search=search, reader=self.reader()[0])
            self.assertEqual(stats2.cache_hits, 1)
            self.assertTrue(all("Danone" in q for q in searches))
            self.assertIn("Hanane Agla", [p["name"] for p in offers2[0]["recruiters"]])

    def test_search_failure_never_raises_and_no_key_means_no_search(self):
        def broken(_key, _query):
            raise RuntimeError("quota")

        offers = self.offers()
        with tempfile.TemporaryDirectory() as tmp:
            stats = recruiters.enrich_offers(
                offers, descriptions={}, hints={}, api_key="test", cache_path=Path(tmp) / "c.json",
                now=NOW, search=broken, reader=self.reader()[0])
            self.assertTrue(stats.errors)
            self.assertTrue(all("recruiters" in o for o in offers))
            called = []
            recruiters.enrich_offers(
                self.offers(), descriptions={}, hints={}, api_key="",
                cache_path=Path(tmp) / "c2.json", now=NOW,
                search=lambda *_a: called.append(1) or [])
            self.assertEqual(called, [])

    def test_smartrecruiters_creator_is_kept_as_author_not_recruiter(self):
        offer = make(url="https://jobs.smartrecruiters.com/Coface/9", source="SmartRecruiters")
        hints = {offer["id"]: [{"name": "Imane Alaoui", "title": "", "source_type": "annonce",
                                "evidence_url": "https://api.smartrecruiters.com/v1/companies/Coface/postings/9",
                                "justification": "Créatrice de l'annonce."}]}
        with tempfile.TemporaryDirectory() as tmp:
            recruiters.enrich_offers([offer], descriptions={}, hints=hints,
                                     cache_path=Path(tmp) / "c.json", now=NOW)
        self.assertEqual(offer["recruiters"][0]["name"], "Imane Alaoui")
        self.assertEqual(offer["recruiters"][0]["confidence"], "medium")
        self.assertEqual(offer["recruiters"][0]["association"], "auteur")
        self.assertEqual(offer["recruiter_channel"]["url"], "https://jobs.smartrecruiters.com/Coface")


class TestScanState(unittest.TestCase):
    def test_next_run_is_the_next_cron_slot(self):
        self.assertEqual(scan.next_scheduled_run(datetime(2026, 11, 29, 11, 0, tzinfo=timezone.utc)),
                         datetime(2026, 11, 29, 12, 17, tzinfo=timezone.utc))
        self.assertEqual(scan.next_scheduled_run(datetime(2026, 11, 29, 12, 17, tzinfo=timezone.utc)),
                         datetime(2026, 11, 30, 0, 17, tzinfo=timezone.utc))

    def test_validity(self):
        ok = scan.SourceStatus(source="Indeed", status="success")
        bad = scan.SourceStatus(source="LinkedIn", status="blocked")
        self.assertEqual(scan.run_validity([ok])[0], "success")
        self.assertEqual(scan.run_validity([ok, bad])[0], "partial")
        self.assertEqual(scan.run_validity([bad])[0], "failed")

    def test_failed_state_keeps_last_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            scan.write_scan_state("success", "ok", at=NOW, data_version="v1", path=path)
            later = NOW + timedelta(hours=12)
            state = scan.write_scan_state("failed", "boom", at=later, path=path)
            self.assertEqual(state["last_success_at"], NOW.isoformat(timespec="seconds"))
            self.assertEqual(state["data_version"], "v1")
            self.assertEqual(state["last_attempt_status"], "failed")
            self.assertTrue(state["next_run_is_estimate"])

    def test_failed_run_publishes_nothing_but_the_state(self):
        blocked = [scan.SourceStatus(source="LinkedIn", region_id="france", status="blocked")]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            files = {"OFFERS_FILE": tmp / "offers.json", "SEEN_FILE": tmp / "seen.json",
                     "DOCS_INDEX": tmp / "index.html", "STATUS_FILE": tmp / "status.json",
                     "SCAN_STATE_FILE": tmp / "state.json"}
            files["OFFERS_FILE"].write_text('{"keep": {"id": "keep"}}', encoding="utf-8")
            files["DOCS_INDEX"].write_text("ancien dashboard", encoding="utf-8")
            patches = [mock.patch.object(scan, name, value) for name, value in files.items()]
            patches.append(mock.patch.object(scan, "run_all_sources", return_value=({}, blocked)))
            for patcher in patches:
                patcher.start()
            try:
                scan.main()
            finally:
                for patcher in patches:
                    patcher.stop()
            self.assertEqual(files["DOCS_INDEX"].read_text(encoding="utf-8"), "ancien dashboard")
            self.assertEqual(json.loads(files["OFFERS_FILE"].read_text()), {"keep": {"id": "keep"}})
            self.assertFalse(files["SEEN_FILE"].exists())
            state = json.loads(files["SCAN_STATE_FILE"].read_text())
            self.assertEqual(state["last_attempt_status"], "failed")

    def test_validate_output_detects_version_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            offers_file, index, state_file = tmp / "o.json", tmp / "i.html", tmp / "s.json"
            offers_file.write_text("{}", encoding="utf-8")
            with mock.patch.object(scan, "OFFERS_FILE", offers_file), \
                 mock.patch.object(scan, "DOCS_INDEX", index), \
                 mock.patch.object(scan, "SCAN_STATE_FILE", state_file), \
                 mock.patch.object(scan, "load_offer_store", lambda: {}):
                state = scan.write_scan_state("success", "ok", at=NOW, data_version="v2")
                scan.render_dashboard([], set(), scan_state=state)
                self.assertEqual(scan.validate_published_output(), [])
                scan.write_scan_state("success", "ok", at=NOW, data_version="v3")
                self.assertTrue(scan.validate_published_output())


class TestOverlapAndRendering(unittest.TestCase):
    def test_overlapping_runs_never_duplicate_an_offer(self):
        status = [scan.SourceStatus(source="LinkedIn", region_id="france", status="success")]
        first = make(url="https://e.com/same")
        store = scan.reconcile_offer_store([first], status, store={}, run_at=NOW)
        again = make(url="https://e.com/same", now=NOW + timedelta(hours=12))
        store = scan.reconcile_offer_store([again], status, store=store,
                                           run_at=NOW + timedelta(hours=12))
        self.assertEqual(list(store), [first["id"]])
        self.assertEqual(store[first["id"]]["first_seen"], NOW.isoformat(timespec="seconds"))

    def test_enriched_fields_survive_the_next_scan(self):
        status = [scan.SourceStatus(source="LinkedIn", region_id="france", status="success")]
        first = make(url="https://e.com/keep")
        store = scan.reconcile_offer_store([first], status, store={}, run_at=NOW)
        store[first["id"]]["recruiters"] = [{"id": "r1", "name": "Sara Benali"}]
        store = scan.reconcile_offer_store([make(url="https://e.com/keep")], status, store=store,
                                           run_at=NOW + timedelta(hours=12))
        self.assertEqual(store[first["id"]]["recruiters"][0]["name"], "Sara Benali")

    def render(self, offers):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "index.html"
            with mock.patch.object(scan, "DOCS_INDEX", target):
                scan.render_dashboard(offers, set())
            return target.read_text(encoding="utf-8")

    def test_recruiter_block_and_fallback_channel(self):
        with_people = make(url="https://e.com/a")
        with_people["recruiters"] = [
            recruiters.person(name="Sara <b>Benali</b>", title="Chargée de recrutement",
                              company="Coface", evidence_url="https://e.com/a",
                              source_type="annonce", verified_at=NOW.isoformat(),
                              confidence="high", justification="Citée dans l'annonce.",
                              profile_url="https://www.linkedin.com/in/sara"),
            recruiters.person(name="Hanane Agla", title="", company="Coface",
                              evidence_url="https://coface.com/equipe", source_type="web",
                              verified_at=NOW.isoformat(), confidence="medium",
                              justification="RH de l'entreprise."),
        ]
        without = make(url="https://e.com/b", title="Stage Data Analyst")
        without["recruiters"] = []
        without["recruiter_channel"] = {"label": "Site Carrières officiel",
                                        "url": "https://coface.com/careers"}
        page = self.render([with_people, without])
        self.assertNotIn("<b>Benali</b>", page)
        self.assertIn("Sara &lt;b&gt;Benali&lt;/b&gt;", page)
        self.assertEqual(page.count('class="profile-link'), 2)   # nom + « Voir le profil »
        self.assertIn("Voir la preuve ↗", page)
        self.assertIn("Confiance élevée", page)
        self.assertIn("Confiance moyenne", page)
        self.assertIn("Titre non indiqué", page)
        self.assertIn("Aucun recruteur vérifié trouvé.", page)
        self.assertIn('href="https://coface.com/careers"', page)
        ids = re.search(r'data-id="%s"[^>]*' % with_people["id"], page, re.S).group(0)
        self.assertIn('data-recruiters="%s,%s"' % tuple(p["id"] for p in with_people["recruiters"]), ids)
        # Le lien d'annonce porte l'identifiant stable de l'offre.
        self.assertIn(f'class="offer-link" href="https://e.com/a" target="_blank" '
                      f'rel="noopener noreferrer" data-offer-id="{with_people["id"]}"', page)
        self.assertIn("L’ouverture d’une annonce ou d’un profil met automatiquement à jour "
                      "votre suivi. Vous pouvez annuler ce statut.", page)


if __name__ == "__main__":
    unittest.main()
