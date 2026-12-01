"""Ouverture des candidatures (applicationStatus). Aucun accès réseau."""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import application_status as app
import scan

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
RUN_ISO = NOW.isoformat(timespec="seconds")
SETTINGS = {"delay_s": 0}


def job_page(title="Stage Data Engineer", body="Missions : pipelines ETL.", valid_through=None,
             jsonld=True):
    posting = {"@context": "https://schema.org", "@type": "JobPosting", "title": title}
    if valid_through:
        posting["validThrough"] = valid_through
    script = (f'<script type="application/ld+json">{json.dumps(posting)}</script>' if jsonld else "")
    return f"<html><head>{script}</head><body><h1>{title}</h1><p>{body}</p></body></html>"


class Resp:
    def __init__(self, status=200, text="", url="", history=(), payload=None):
        self.status_code = status
        self.text = text
        self.url = url
        self.history = list(history)
        self._payload = payload
        self.headers = {"Content-Type": "text/html"}

    def json(self):
        if self._payload is None:
            raise ValueError("pas de JSON")
        return self._payload


class Session:
    """Réponses par URL : valeur unique, liste (réponses successives) ou exception."""

    def __init__(self, routes):
        self.routes = {k: (list(v) if isinstance(v, list) else v) for k, v in routes.items()}
        self.calls = []

    def get(self, url, headers=None, timeout=None, allow_redirects=True):
        self.calls.append(url)
        if url.endswith("/robots.txt"):
            return Resp(404, "", url)
        route = self.routes.get(url, Resp(404, "", url))
        if isinstance(route, list):
            route = route.pop(0) if len(route) > 1 else route[0]
        if isinstance(route, Exception):
            raise route
        if not route.url:
            route.url = url
        return route


def offer(url="https://www.postule.ma/job/stage-data-abc", source="Postule.ma", title="Stage Data Engineer",
          region="maroc", **extra):
    entry = {"id": url[-12:], "url": url, "source": source, "title": title, "regions": [region],
             "first_seen": (NOW - timedelta(days=2)).isoformat(), "last_seen_run": "2026-11-27T00:17:00+00:00"}
    entry.update(extra)
    return entry


def verify(offers, routes, descriptions=None, now=NOW):
    session = Session(routes)
    stats = app.verify_offers(offers, run_iso=RUN_ISO, descriptions=descriptions or {},
                              settings=SETTINGS, session=session, now=now, sleep=lambda _s: None)
    return stats, session


class TestClosureEvidence(unittest.TestCase):
    def test_deadline_passed_in_description_closes_without_any_request(self):
        o = offer()
        stats, session = verify([o], {}, {o["id"]: "Date limite de candidature : 20/11/2026. Profil Bac+5."})
        self.assertEqual(o["applicationStatus"], "closed")
        self.assertIn("date limite dépassée", o["applicationStatusReason"])
        self.assertIn("20/11/2026", o["applicationDeadlineAssumption"])
        self.assertEqual(o["closedAt"][:10], "2026-11-20")
        self.assertEqual([c for c in session.calls if not c.endswith("robots.txt")], [])

    def test_explicit_closure_despite_http_200(self):
        o = offer()
        page = job_page(body="Cette offre n’est plus disponible. Découvrez nos autres offres.")
        verify([o], {o["url"]: Resp(200, page)})
        self.assertEqual(o["applicationStatus"], "closed")
        self.assertIn("malgré HTTP 200", o["applicationStatusReason"])
        self.assertEqual(o["applicationStatusSourceUrl"], o["url"])

    def test_footer_word_does_not_close_an_open_offer(self):
        # Pied de page réel d'une annonce France Travail ouverte.
        o = offer(url="https://candidat.francetravail.fr/offres/recherche/detail/9324770",
                  source="France Travail", region="france")
        page = job_page(body="Pour tout signalement concernant une offre déjà pourvue, contactez-nous.")
        verify([o], {o["url"]: Resp(200, page)})
        self.assertEqual(o["applicationStatus"], "open")

    def test_404_and_410_closed_only_when_confirmed(self):
        for code in (404, 410):
            o = offer(url=f"https://www.postule.ma/job/gone-{code}")
            stats, session = verify([o], {o["url"]: [Resp(code), Resp(code)]})
            self.assertEqual(o["applicationStatus"], "closed", code)
            self.assertIn("confirmé par une seconde requête", o["applicationStatusReason"])
            self.assertEqual(session.calls.count(o["url"]), 2)
        flaky = offer(url="https://www.postule.ma/job/flaky")
        verify([flaky], {flaky["url"]: [Resp(404), Resp(200, job_page())]})
        self.assertEqual(flaky["applicationStatus"], "unknown")
        self.assertIn("non confirmée", flaky["applicationStatusReason"])

    def test_soft_404_page_is_a_confirmed_removal(self):
        o = offer(url="https://www.stagiaires.ma/stage-emploi-maroc/1-x", source="Stagiaires.ma")
        page = "<html><head><title>Offre non trouvée | Stagiaires.ma</title></head><body>Offres</body></html>"
        verify([o], {o["url"]: [Resp(200, page), Resp(200, page)]})
        self.assertEqual(o["applicationStatus"], "closed")

    def test_redirect_to_removal_page_vs_generic_page(self):
        removed = offer(url="https://www.postule.ma/job/redir-1")
        verify([removed], {removed["url"]: Resp(200, "<p>Cette annonce n'est plus en ligne.</p>",
                                                "https://www.postule.ma/offres", history=[Resp(301)])})
        self.assertEqual(removed["applicationStatus"], "closed")
        self.assertIn("après redirection", removed["applicationStatusReason"])
        generic = offer(url="https://www.postule.ma/job/redir-2")
        verify([generic], {generic["url"]: Resp(200, "<p>Toutes nos offres</p>",
                                                "https://www.postule.ma/", history=[Resp(301)])})
        self.assertEqual(generic["applicationStatus"], "unknown")

    def test_validthrough_passed(self):
        o = offer()
        verify([o], {o["url"]: Resp(200, job_page(valid_through="2026-11-01"))})
        self.assertEqual(o["applicationStatus"], "closed")
        self.assertIn("validThrough", o["applicationStatusReason"])

    def test_smartrecruiters_inactive_or_missing(self):
        inactive = offer(url="https://jobs.smartrecruiters.com/Coface/111", source="SmartRecruiters")
        api = "https://api.smartrecruiters.com/v1/companies/Coface/postings/111"
        verify([inactive], {api: Resp(200, payload={"active": False})})
        self.assertEqual(inactive["applicationStatus"], "closed")
        self.assertEqual(inactive["applicationStatusSourceUrl"], api)
        missing = offer(url="https://jobs.smartrecruiters.com/Coface/222", source="SmartRecruiters")
        verify([missing], {"https://api.smartrecruiters.com/v1/companies/Coface/postings/222": [Resp(404), Resp(404)]})
        self.assertEqual(missing["applicationStatus"], "closed")
        active = offer(url="https://jobs.smartrecruiters.com/Coface/333", source="SmartRecruiters")
        verify([active], {"https://api.smartrecruiters.com/v1/companies/Coface/postings/333": Resp(200, payload={"active": True})})
        self.assertEqual(active["applicationStatus"], "open")


class TestUncertainty(unittest.TestCase):
    def test_blocks_rate_limits_and_timeouts_are_unknown_with_backoff(self):
        cases = {403: Resp(403), 429: Resp(429), 503: Resp(503),
                 "timeout": requests.Timeout("lent"), "reseau": requests.ConnectionError("x")}
        for label, response in cases.items():
            o = offer(url=f"https://www.postule.ma/job/u-{label}",
                      applicationLastReliableCheck={"status": "open", "reason": "page lue",
                                                    "checked_at": "2026-11-28T12:00:00+00:00"},
                      applicationStatus="open")
            verify([o], {o["url"]: response})
            self.assertEqual(o["applicationStatus"], "unknown", label)
            self.assertIn("ne prouve pas la fermeture", o["applicationStatusReason"])
            self.assertEqual(o["applicationLastReliableCheck"]["checked_at"], "2026-11-28T12:00:00+00:00")
            self.assertEqual(o["applicationCheckFailures"], 1)
            self.assertEqual(o["applicationNextCheckAt"], (NOW + timedelta(hours=12)).isoformat(timespec="seconds"))
            # Deuxième échec : temporisation doublée ; pas de requête avant l'échéance.
            stats, session = verify([o], {o["url"]: response}, now=NOW + timedelta(hours=1))
            self.assertNotIn(o["url"], session.calls)
            verify([o], {o["url"]: response}, now=NOW + timedelta(hours=13))
            self.assertEqual(o["applicationCheckFailures"], 2)
            self.assertEqual(o["applicationNextCheckAt"],
                             (NOW + timedelta(hours=13 + 24)).isoformat(timespec="seconds"))

    def test_captcha_page_is_unknown(self):
        o = offer()
        verify([o], {o["url"]: Resp(200, "<p>Please verify you are a human (captcha)</p>")})
        self.assertEqual(o["applicationStatus"], "unknown")

    def test_javascript_page_without_apply_button_is_never_closed(self):
        o = offer(title="Stage Data Engineer Casablanca")
        shell = '<html><body><div id="__nuxt"></div><script src="/app.js"></script></body></html>'
        verify([o], {o["url"]: Resp(200, shell)})
        self.assertEqual(o["applicationStatus"], "unknown")
        self.assertIn("JavaScript", o["applicationStatusReason"])
        readable = offer(url="https://www.postule.ma/job/sans-bouton")
        verify([readable], {readable["url"]: Resp(200, job_page(body="Profil recherché : Bac+5."))})
        self.assertEqual(readable["applicationStatus"], "open")

    def test_linkedin_is_never_requested_absence_is_not_closure(self):
        seen_now = offer(url="https://www.linkedin.com/jobs/view/1", source="LinkedIn",
                         last_seen_run=RUN_ISO, region="france")
        absent = offer(url="https://www.linkedin.com/jobs/view/2", source="LinkedIn", region="france",
                       applicationLastReliableCheck={"status": "open", "checked_at": "2026-11-27T00:17:00+00:00",
                                                     "reason": "listée comme active par la recherche LinkedIn"})
        stats, session = verify([seen_now, absent], {})
        self.assertEqual(seen_now["applicationStatus"], "open")
        self.assertIn("recherche LinkedIn", seen_now["applicationStatusReason"])
        self.assertEqual(absent["applicationStatus"], "unknown")
        self.assertIn("dernière vérification fiable le 2026-11-27", absent["applicationStatusReason"])
        self.assertFalse([c for c in session.calls if "linkedin" in c])

    def test_deadline_without_time_open_until_end_of_day(self):
        o = offer(region="maroc")
        page = job_page(body="Candidatures jusqu'au 29/11/2026.")
        verify([o], {o["url"]: Resp(200, page)}, now=NOW)
        self.assertEqual(o["applicationStatus"], "open")
        self.assertIn("fin du 29/11/2026", o["applicationDeadlineAssumption"])
        self.assertIn("Africa/Casablanca", o["applicationDeadlineAssumption"])
        later = NOW.replace(hour=23, minute=59) + timedelta(hours=2)
        o["applicationNextCheckAt"] = ""
        verify([o], {o["url"]: Resp(200, page)}, now=later)
        self.assertEqual(o["applicationStatus"], "closed")

    def test_budget_per_host_and_per_run(self):
        offers = [offer(url=f"https://www.postule.ma/job/b{i}") for i in range(5)]
        session = Session({o["url"]: Resp(200, job_page()) for o in offers})
        stats = app.verify_offers(offers, run_iso=RUN_ISO, settings={"delay_s": 0, "max_checks_per_host": 3},
                                  session=session, now=NOW, sleep=lambda _s: None)
        self.assertEqual(stats.checked_pages, 3)
        self.assertEqual(stats.skipped_budget, 2)
        self.assertEqual(sum(1 for o in offers if o["applicationStatus"] == "open"), 3)

    def test_official_company_page_is_preferred(self):
        o = offer()
        aggregator = job_page(body='<a href="https://careers.acme.com/job/42">Voir l\'offre sur le site de l\'entreprise</a>')
        routes = {o["url"]: Resp(200, aggregator),
                  "https://careers.acme.com/job/42": Resp(200, "<p>This position has been filled.</p>")}
        verify([o], routes)
        self.assertEqual(o["applicationStatus"], "closed")
        self.assertIn("annonce officielle", o["applicationStatusReason"])
        self.assertEqual(o["applicationStatusSourceUrl"], "https://careers.acme.com/job/42")


class TestHistoryAndPipeline(unittest.TestCase):
    def test_closed_offers_are_archived_not_purged(self):
        status = [scan.SourceStatus(source="Postule.ma", region_id="maroc", status="success")]
        entry, _ = scan.make_offer("Stage PFE Data Engineer", "Danone", "Casablanca", "https://www.postule.ma/job/x",
                                   "Postule.ma", NOW.date().isoformat(), region_id="maroc", now=NOW)
        store = scan.reconcile_offer_store([entry], status, store={}, run_at=NOW)
        store[entry["id"]].update({"applicationStatus": "closed", "closedAt": NOW.isoformat(),
                                   "applicationStatusReason": "HTTP 404"})
        later = NOW + timedelta(days=scan.OFFER_RETENTION_DAYS + 10)
        store = scan.reconcile_offer_store([], status, store=store, run_at=later)
        self.assertIn(entry["id"], store)                         # historique conservé
        archived = scan.archived_offers_from_store(store, later)
        self.assertEqual([o["id"] for o in archived], [entry["id"]])
        gone = NOW + timedelta(days=scan.ARCHIVE_RETENTION_DAYS + 1)
        store = scan.reconcile_offer_store([], status, store=store, run_at=gone)
        self.assertNotIn(entry["id"], store)

    def test_dashboard_separates_archives_and_counts(self):
        active, _ = scan.make_offer("Stage Data Engineer", "ACME", "Paris", "https://e.com/a", "LinkedIn",
                                    NOW.date().isoformat(), now=NOW)
        active.update({"applicationStatus": "unknown",
                       "applicationStatusReason": "non vérifiable : LinkedIn interdit la lecture automatique"})
        closed, _ = scan.make_offer("Stage Data Analyst", "ACME", "Paris", "https://e.com/c", "LinkedIn",
                                    NOW.date().isoformat(), now=NOW)
        closed.update({"applicationStatus": "closed", "applicationStatusReason": "HTTP 404 sur le lien direct",
                       "closedAt": NOW.isoformat()})
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "index.html"
            with mock.patch.object(scan, "DOCS_INDEX", target):
                scan.render_dashboard([active], set(), archived=[closed])
            page = target.read_text(encoding="utf-8")
        self.assertIn('Offres actives</span><strong class="metric-value">1<', page)
        self.assertIn('Offres fermées écartées</span><strong class="metric-value">1<', page)
        self.assertIn('data-app-status="closed"', page)
        self.assertIn('data-app-status="unknown"', page)
        self.assertIn("Ouverture non vérifiée", page)
        self.assertIn(f'data-id="{closed["id"]}"', page)          # même identifiant que le suivi
        self.assertIn('data-opening="verified"', page)
        self.assertIn('data-opening="closed"', page)

    def test_verification_runs_before_recruiters_and_skips_closed(self):
        calls = []
        healthy = [scan.SourceStatus(source="Postule.ma", region_id="maroc", status="success")]
        # main() lit l'heure réelle : l'offre est datée de l'instant présent,
        # sinon le test échoue dès que NOW sort de la fenêtre de collecte
        # (constaté sur le scan planifié du 01/12/2026).
        found, _ = scan.make_offer("Stage PFE Data Engineer", "Danone", "Casablanca",
                                   "https://www.postule.ma/job/y", "Postule.ma",
                                   datetime.now(timezone.utc).isoformat(), region_id="maroc")
        self.assertIsNotNone(found)

        def fake_verify(offers, new_ids, now):
            calls.append("verify")
            for o in offers:
                o["applicationStatus"] = "closed"
                o["closedAt"] = now.isoformat()
            return {}

        def fake_enrich(offers, new_ids, now):
            calls.append(("enrich", len(offers)))
            return {}

        real_store = Path(scan.__file__).resolve().parent / "data" / "offers.json"
        before = real_store.read_bytes() if real_store.exists() else b""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            patches = [mock.patch.object(scan, name, tmp / f"{name}.out") for name in
                       ("OFFERS_FILE", "SEEN_FILE", "DOCS_INDEX", "STATUS_FILE", "SCAN_STATE_FILE")]
            patches += [mock.patch.object(scan, "run_all_sources", return_value=({found["id"]: found}, healthy)),
                        mock.patch.object(scan, "verify_application_status", side_effect=fake_verify),
                        mock.patch.object(scan, "enrich_recruiters", side_effect=fake_enrich)]
            for p in patches:
                p.start()
            try:
                scan.main()
            finally:
                for p in patches:
                    p.stop()
            page = (tmp / "DOCS_INDEX.out").read_text(encoding="utf-8")
            stored = json.loads((tmp / "OFFERS_FILE.out").read_text(encoding="utf-8"))
        # Le vrai store n'est jamais écrit par les tests.
        self.assertEqual(real_store.read_bytes() if real_store.exists() else b"", before)
        self.assertEqual(calls, ["verify", ("enrich", 0)])         # fermée : aucun budget recruteur
        self.assertEqual(stored[found["id"]]["applicationStatus"], "closed")
        self.assertIn('data-app-status="closed"', page)


if __name__ == "__main__":
    unittest.main()
