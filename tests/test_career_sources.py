"""Sources « sites carrière » lues en direct : Postule.ma, Welcome to the
Jungle (sitemaps seuls) et SmartRecruiters (API publique). Aucun accès réseau.
"""

import email
import gzip
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scan

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def sitemap(entries, index=False):
    tag, item = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    body = "".join(f"<{item}><loc>{loc}</loc><lastmod>{lastmod}</lastmod></{item}>"
                   for loc, lastmod in entries)
    return (f'<?xml version="1.0" encoding="UTF-8"?><{tag} '
            f'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</{tag}>')


def jobposting_page(title, company="ACME", city="Casablanca", country="MA",
                    description="", date=None, employment="INTERN"):
    posting = {"@context": "https://schema.org/", "@type": "JobPosting", "title": title,
               "description": description,
               "datePosted": date or NOW.date().isoformat(),
               "hiringOrganization": {"@type": "Organization", "name": company},
               "jobLocation": {"@type": "Place", "address": {
                   "@type": "PostalAddress", "addressLocality": city,
                   "addressCountry": country}},
               "employmentType": employment}
    return ('<html><head><script type="application/ld+json">' + json.dumps(posting)
            + "</script></head><body>x</body></html>")


class FakeSession:
    """Répond par URL ; une valeur Exception simule un blocage HTTP 403."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get(self, url, headers=None, timeout=None, params=None):
        self.calls.append((url, dict(params or {})))
        body = self.pages[url] if not callable(self.pages.get(url)) else self.pages[url](params)
        response = mock.Mock(status_code=200)
        if isinstance(body, Exception):
            response.status_code = 403
            response.raise_for_status.side_effect = body
            return response
        response.raise_for_status = lambda: None
        if isinstance(body, (dict, list)):
            payload = body
            response.json = lambda: payload
            body = json.dumps(payload)
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        response.content = raw
        response.text = raw.decode("utf-8", errors="replace") if raw[:2] != b"\x1f\x8b" else ""
        return response


class TestSitemapHelpers(unittest.TestCase):
    def test_parses_plain_and_gzipped_sitemaps(self):
        xml = sitemap([("https://a.example/x?p=2&amp;q=1", "2026-11-28")])
        for body in (xml.encode(), gzip.compress(xml.encode())):
            response = mock.Mock(content=body)
            self.assertEqual(scan.parse_sitemap_entries(scan.sitemap_text(response)),
                             [("https://a.example/x?p=2&q=1", "2026-11-28")])

    def test_parse_jobposting_exposes_country_and_employment_type(self):
        posting = scan.parse_jobposting(jobposting_page("Stage PFE Data", country="FR",
                                                        employment=["INTERN", "FULL_TIME"]))
        self.assertEqual(posting["country"], "FR")
        self.assertEqual(posting["employment_type"], "INTERN FULL_TIME")


class TestPostuleMa(unittest.TestCase):
    BASE = "https://www.postule.ma/job/"
    S72 = "https://www.postule.ma/api/v1/backend-sitemap-jobs-72h.xml"
    S7D = "https://www.postule.ma/api/v1/backend-sitemap-jobs-7d.xml"
    S30 = "https://www.postule.ma/api/v1/backend-sitemap-jobs-30d.xml?p=2"

    def pages(self):
        recent = (NOW - timedelta(hours=5)).isoformat()
        b = self.BASE
        return {
            scan.POSTULE_SITEMAP_INDEX: sitemap(
                [(self.S72, recent), (self.S7D, recent), (self.S30, recent)], index=True),
            self.S72: sitemap([(b + "stage-pfe-data-engineer-cgi-ab12cd34", recent),
                               (b + "comptable-senior-acme-zz99yy88", recent)]),
            self.S7D: sitemap([(b + "data-analyst-danone-qq11ww22", recent),
                               (b + "stagiaire-pfe-business-intelligence-uk-ee33rr44", recent),
                               (b + "stagiaire-marketing-acme-tt55yy66", recent)]),
            b + "stage-pfe-data-engineer-cgi-ab12cd34": jobposting_page(
                "Stage PFE Data Engineer (H/F)", "CGI",
                description="Pipelines ETL, Spark et SQL pour la plateforme data."),
            b + "data-analyst-danone-qq11ww22": jobposting_page(
                "Data Analyst – Casablanca", "Danone",
                description="Tableaux de bord Power BI, SQL, data analyst junior."),
            b + "stagiaire-pfe-business-intelligence-uk-ee33rr44": jobposting_page(
                "Stagiaire PFE Business Intelligence", "Capgemini UK", city="London",
                country="GB"),
            b + "stagiaire-marketing-acme-tt55yy66": jobposting_page("Stagiaire Marketing"),
        }

    def test_reads_recent_sitemaps_opens_only_candidate_pages_and_caches(self):
        session = FakeSession(self.pages())
        sleeps = []
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "postule.json"
            offers, status = scan.fetch_postule_all(
                "maroc", session=session, cache_path=cache, now=NOW, sleep=sleeps.append)
            titles = sorted(o["title"] for o in offers)
            # « Data Analyst » sans mot « stage » : retenu car employmentType INTERN.
            self.assertEqual(titles, ["Data Analyst – Casablanca", "Stage PFE Data Engineer (H/F)"])
            self.assertTrue(all(o["regions"] == ["maroc"] for o in offers))
            self.assertTrue(all(o["source"] == "Postule.ma" for o in offers))
            self.assertTrue(all(o["date_known"] for o in offers))
            urls = [url for url, _ in session.calls]
            self.assertNotIn(self.S30, urls)                     # seulement 72 h et 7 jours
            self.assertNotIn(self.BASE + "comptable-senior-acme-zz99yy88", urls)
            self.assertEqual(status.reject_reasons.get("hors Maroc"), 1)
            self.assertEqual(sleeps, [scan.POSTULE_DELAY_S] * 3)
            session.calls.clear()
            scan.fetch_postule_all("maroc", session=session, cache_path=cache, now=NOW,
                                   sleep=sleeps.append)
            self.assertFalse([u for u, _ in session.calls if u.startswith(self.BASE)])

    def test_old_publication_dates_are_rejected(self):
        pages = self.pages()
        pages[self.BASE + "stage-pfe-data-engineer-cgi-ab12cd34"] = jobposting_page(
            "Stage PFE Data Engineer", date="2021-11-03")
        with tempfile.TemporaryDirectory() as tmp:
            offers, status = scan.fetch_postule_all(
                "maroc", session=FakeSession(pages), cache_path=Path(tmp) / "c.json",
                now=NOW, sleep=lambda _s: None)
        self.assertNotIn("Stage PFE Data Engineer", [o["title"] for o in offers])
        self.assertEqual(status.too_old_count, 1)

    def test_not_run_in_france(self):
        offers, status = scan.fetch_postule_all("france", session=FakeSession({}))
        self.assertEqual((offers, status.status), ([], "not_applicable_region"))


class TestWelcomeToTheJungle(unittest.TestCase):
    JOBS = "https://www.welcometothejungle.com/sitemaps/job-listings.0.xml.gz"

    def setUp(self):
        scan._WTTJ_ENTRIES_MEMO.clear()

    def pages(self):
        recent = (NOW - timedelta(days=1)).isoformat()
        stale = (NOW - timedelta(days=scan.MAX_OFFER_AGE_DAYS + 3)).isoformat()
        root = "https://www.welcometothejungle.com"
        jobs = sitemap([
            (f"{root}/fr/companies/thales/jobs/stage-ingenieur-data-science-h-f_bordeaux", recent),
            (f"{root}/en/companies/pigment/jobs/data-scientist-internship_paris_PIG_x1", recent),
            (f"{root}/en/companies/acme/jobs/data-scientist-intern_new-york", recent),
            (f"{root}/en/companies/acme/jobs/data-engineer-intern_springfield", recent),
            (f"{root}/fr/companies/alten-1/jobs/stage-pfe-data-engineer_casablanca", recent),
            (f"{root}/fr/companies/carrefour/jobs/stage-manager-de-rayon-f-h_massy", recent),
            (f"{root}/fr/companies/safran/jobs/stage-data-analyst_toulouse", stale),
            (f"{root}/fr/companies/acme/jobs/data-engineer-cdi_paris", recent),
        ]).encode()
        return {
            scan.WTTJ_SITEMAP_INDEX: gzip.compress(sitemap([
                (self.JOBS, recent),
                ("https://www.welcometothejungle.com/sitemaps/articles.0.xml.gz", recent),
            ], index=True).encode()),
            self.JOBS: gzip.compress(jobs),
        }

    def test_sitemap_only_offers_split_by_region(self):
        session = FakeSession(self.pages())
        france, status = scan.fetch_wttj_all("france", session=session, now=NOW)
        maroc, maroc_status = scan.fetch_wttj_all("maroc", session=session, now=NOW)
        self.assertEqual(sorted(o["title"] for o in france),
                         ["Data scientist internship", "Stage ingénieur data science"])
        self.assertEqual([o["title"] for o in maroc], ["Stage PFE data engineer"])
        self.assertEqual(maroc[0]["company"], "Alten")
        self.assertEqual(maroc[0]["location"], "Casablanca, Maroc")
        bordeaux = next(o for o in france if o["location"] == "Bordeaux")
        self.assertEqual(bordeaux["company"], "Thales")
        # Date de publication inconnue, mais offre en ligne vérifiée à ce run.
        self.assertFalse(bordeaux["date_known"])
        self.assertTrue(bordeaux["freshness_verified_at"])
        self.assertEqual(status.reject_reasons, {scan.REASON_NO_DOMAIN: 1})
        self.assertEqual(maroc_status.raw_count, 1)
        # Les pages d'offre (403 aux robots) ne sont jamais demandées, et les
        # sitemaps ne sont téléchargés qu'une fois pour les deux régions.
        self.assertEqual([u for u, _ in session.calls], [scan.WTTJ_SITEMAP_INDEX, self.JOBS])

    def test_blocked_sitemap_reports_blocked(self):
        session = FakeSession({scan.WTTJ_SITEMAP_INDEX: Exception("403 Client Error: Forbidden")})
        offers, status = scan.fetch_wttj_all("france", session=session, now=NOW)
        self.assertEqual((offers, status.status), ([], "blocked"))

    def test_title_and_labels_from_slugs(self):
        self.assertEqual(scan.wttj_title("data-analyst-stage-f-h-nb"), "Data analyst stage")
        self.assertEqual(
            scan.wttj_title("ai-strategy-stage-de-fin-d-etudes-h-f-nantes", "nantes"),
            "AI strategy stage de fin d'études")
        self.assertEqual(scan.wttj_title("stage-r-d-integration-de-l-ia", "x"),
                         "Stage R&D intégration de l'IA")
        self.assertEqual(scan.wttj_city_label("aix-en-provence"), "Aix-en-Provence")
        self.assertEqual(scan.wttj_company_label("groupe-credit-agricole"),
                         "Groupe Credit Agricole")
        self.assertIsNone(scan.wttj_region("london", "Stage data analyst"))
        self.assertEqual(scan.wttj_region("lyon", "Data analyst intern"), "france")
        self.assertIsNone(scan.wttj_region("springfield", "Data analyst intern"))


class TestSmartRecruiters(unittest.TestCase):
    API = scan.SMARTRECRUITERS_API.format(company="Coface")

    def posting(self, pid, name, days=2, level="entry_level", city="Casablanca"):
        return {"id": pid, "name": name,
                "releasedDate": (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z"),
                "company": {"identifier": "Coface", "name": "Coface"},
                "location": {"city": city},
                "experienceLevel": {"id": level}, "typeOfEmployment": {"id": "permanent"}}

    def pages(self):
        listing = {"totalFound": 4, "content": [
            self.posting("1", " Data Analyst -Power BI(Stagiaire) ", days=13),
            self.posting("2", "Stages PFE 2026/2027 - DataLab", days=40, level="internship"),
            self.posting("3", "Account Manager", level="internship"),
            self.posting("4", "Stage Data Scientist", days=60),
        ]}
        detail = {"jobAd": {"sections": {
            "jobDescription": {"text": "<p>Power BI, SQL, data analyst</p>"},
            "qualifications": {"text": "<ul><li>Python</li></ul>"}}}}
        sales = {"jobAd": {"sections": {
            "jobDescription": {"text": "<p>Prospection commerciale et portefeuille clients</p>"}}}}
        return {self.API: listing, f"{self.API}/1": detail, f"{self.API}/2": detail,
                f"{self.API}/3": sales}

    def test_lists_live_internships_per_country_with_details_cache(self):
        session = FakeSession(self.pages())
        sleeps = []
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "sr.json"
            offers, status = scan.fetch_smartrecruiters_all(
                "maroc", companies=["Coface"], session=session, cache_path=cache,
                now=NOW, sleep=sleeps.append)
            by_title = {o["title"]: o for o in offers}
            self.assertEqual(sorted(by_title),
                             ["Data Analyst -Power BI(Stagiaire)", "Stages PFE 2026/2027 - DataLab"])
            first = by_title["Data Analyst -Power BI(Stagiaire)"]
            # Lien canonique, comme https://jobs.smartrecruiters.com/Coface/744000156531346
            self.assertEqual(first["url"], "https://jobs.smartrecruiters.com/Coface/1")
            self.assertEqual(first["location"], "Casablanca, Maroc")
            self.assertEqual(first["regions"], ["maroc"])
            self.assertTrue(first["date_known"])
            self.assertTrue(first["freshness_verified_at"])   # 13 jours : reste affichée
            self.assertEqual(session.calls[0][1]["country"], "ma")
            self.assertEqual(status.reject_reasons.get(f"plus de {scan.SMARTRECRUITERS_MAX_AGE_DAYS} jours"), 1)
            self.assertEqual(status.reject_reasons.get(scan.REASON_NO_DOMAIN), 1)
            detail_calls = [u for u, _ in session.calls if u.startswith(self.API + "/")]
            self.assertEqual(len(detail_calls), 3)
            session.calls.clear()
            scan.fetch_smartrecruiters_all("maroc", companies=["Coface"], session=session,
                                           cache_path=cache, now=NOW, sleep=sleeps.append)
            self.assertEqual([u for u, _ in session.calls], [self.API])

    def test_unknown_company_does_not_fail_the_source(self):
        pages = self.pages()
        pages[scan.SMARTRECRUITERS_API.format(company="Nope")] = ValueError("HTTP 404")
        with tempfile.TemporaryDirectory() as tmp:
            offers, status = scan.fetch_smartrecruiters_all(
                "france", companies=["Nope", "Coface"], session=FakeSession(pages),
                cache_path=Path(tmp) / "sr.json", now=NOW, sleep=lambda _s: None)
        self.assertEqual(status.status, "success")
        self.assertTrue(offers)
        self.assertEqual(offers[0]["regions"], ["france"])


class TestAlertEmailCap(unittest.TestCase):
    def test_email_lists_at_most_the_cap_per_source(self):
        offers = []
        for i in range(scan.EMAIL_MAX_OFFERS_PER_SOURCE + 5):
            offer, _ = scan.make_offer(f"Stage Data Engineer {i}", "ACME", "Paris",
                                       f"https://example.com/{i}", "Welcome to the Jungle", "")
            offers.append(offer)
        sent = []
        smtp = mock.MagicMock()
        smtp.__enter__.return_value.sendmail.side_effect = (
            lambda _from, _to, raw: sent.append(email.message_from_string(raw)))
        env = {"SMTP_USER": "bot@example.com", "SMTP_PASS": "x"}
        with mock.patch.dict("os.environ", env), mock.patch("smtplib.SMTP", return_value=smtp):
            scan.send_email(offers, "https://example.com/dashboard")
        self.assertEqual(len(sent), 1)
        body = sent[0].get_payload()[0].get_payload(decode=True).decode("utf-8")
        self.assertEqual(body.count("<b>Stage Data Engineer "), scan.EMAIL_MAX_OFFERS_PER_SOURCE)
        self.assertIn("… et 5 autres sur le dashboard.", body)


class TestDashboardDateControls(unittest.TestCase):
    def test_cards_expose_publication_detection_and_controls(self):
        known, _ = scan.make_offer("Stage Data Engineer", "ACME", "Paris",
                                   "https://example.com/1", "LinkedIn", NOW.date().isoformat())
        unknown, _ = scan.make_offer("Stage Data Analyst", "ACME", "Paris",
                                     "https://example.com/2", "Welcome to the Jungle", "")
        unknown["first_seen"] = "2026-11-20T08:00:00+00:00"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "index.html"
            with mock.patch.object(scan, "DOCS_INDEX", target):
                scan.render_dashboard([known, unknown], set())
            page = target.read_text(encoding="utf-8")
        self.assertIn('data-published="" data-precision=""', page)
        self.assertIn('data-first-seen="2026-11-20T08:00:00+00:00"', page)
        self.assertRegex(page, r'data-published="[^"]+T00:00:00\+00:00" data-precision="day"')
        for marker in ('data-sort="asc"', 'data-sort="desc"', 'data-age="12"', 'data-age="24"',
                       'data-age="72"', 'data-age="168"', 'data-age="720"', 'data-age="*"',
                       'id="unknownDateToggle"', 'data-contact="todo"', 'data-contact="done"'):
            self.assertIn(marker, page)


if __name__ == "__main__":
    unittest.main()
