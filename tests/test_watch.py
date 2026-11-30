"""Detector + state-machine tests against real archived pages and synthetic edge cases.

Run:  python3 -m unittest discover -s tests -v
"""
import copy
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import watch  # noqa: E402

FX = os.path.join(HERE, "fixtures")


def fx(name):
    with open(os.path.join(FX, name), encoding="utf-8") as f:
        return f.read()


EN_WAIT = fx("en_waiting_2026-11-29.html")
FR_WAIT = fx("fr_waiting_2026-11-29.html")
EN_ONSALE = fx("en_onsale_2024-12-12.html")
FR_SOLDOUT = fx("fr_soldout_2025-12-10.html")


def with_main_body(page, new_inner):
    """Replace the description text of the current page (keeps the real template)."""
    start = page.index('<div class="description-wrapper">') + len('<div class="description-wrapper">')
    end = page.index("</div><!-- .entry-content -->", start)
    return page[:start] + new_inner + page[end:]


def with_page_links(page, links_html):
    marker = '<div class="page-links d-flex justify-content-center">'
    i = page.index(marker) + len(marker)
    return page[:i] + links_html + page[i:]


class Classify(unittest.TestCase):
    def test_current_pages_are_waiting(self):
        for lang, page in (("en", EN_WAIT), ("fr", FR_WAIT)):
            r = watch.classify(lang, page)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["strong"], [], (lang, r["strong"]))
            self.assertTrue(r["soon"], lang)
            self.assertIn("2027", r["text"])

    def test_archived_on_sale_page_fires(self):
        r = watch.classify("en", EN_ONSALE)
        self.assertTrue(r["ok"])
        self.assertTrue(any("eventim" in s for s in r["strong"]), r["strong"])
        self.assertIn("https://www.eventim.fr/artist/saut-hermes/?affiliate=qhe", r["links"])

    def test_archived_fr_sold_out_page_fires(self):
        r = watch.classify("fr", FR_SOLDOUT)
        self.assertTrue(r["ok"])
        self.assertTrue(r["strong"])

    def test_buy_button_injected_into_current_template_fires(self):
        page = with_page_links(EN_WAIT, '<a class="saut-button billetterie-button" '
                                        'href="https://www.eventim.fr/event/saut-hermes-2027/">'
                                        'Buy my ticket</a>')
        r = watch.classify("en", page)
        self.assertTrue(r["strong"])

    def test_unknown_seller_button_fires_on_button_class(self):
        page = with_page_links(EN_WAIT, '<a class="saut-button billetterie-button" '
                                        'href="https://shop.example.com/sh27">Tickets</a>')
        self.assertTrue(watch.classify("en", page)["strong"])

    def test_buy_text_link_fires(self):
        page = with_page_links(FR_WAIT, '<a href="https://billets.example.fr/x">J\'achète un billet</a>')
        self.assertTrue(watch.classify("fr", page)["strong"])

    def test_announced_date_is_a_change_not_open(self):
        page = with_main_body(EN_WAIT, "The Saut Hermès ... 19, 20 and 21 March 2027.<br/>"
                                       "<b>Ticket sales open on 4 December at 10am. You can "
                                       "buy tickets here from then.</b>")
        r = watch.classify("en", page)
        self.assertTrue(r["ok"])
        self.assertEqual(r["strong"], [])
        self.assertFalse(r["soon"])
        self.assertNotEqual(r["hash"], watch.classify("en", EN_WAIT)["hash"])

    def test_unrelated_link_is_not_open(self):
        page = with_page_links(EN_WAIT, '<a href="https://www.instagram.com/sauthermes">Follow us</a>')
        r = watch.classify("en", page)
        self.assertEqual(r["strong"], [])
        self.assertNotEqual(r["hash"], None)

    def test_whitespace_only_change_is_not_a_change(self):
        page = EN_WAIT.replace("Ticket sales will open very soon.", "Ticket   sales will\n open very soon.")
        self.assertEqual(watch.classify("en", page)["hash"], watch.classify("en", EN_WAIT)["hash"])

    def test_page_without_main_is_an_error(self):
        r = watch.classify("en", "<html><title>Maintenance</title><body>Back soon</body></html>")
        self.assertFalse(r["ok"])
        self.assertIn("structure changed", r["error"])

    def test_page_without_main_but_eventim_is_open(self):
        r = watch.classify("en", "<html><body><a href='https://www.eventim.fr/x'>Buy</a></body></html>")
        self.assertTrue(r["ok"] and r["strong"])

    def test_case_variants_never_canonical_and_rotate(self):
        seen = set()
        for n in range(127):
            v = watch.case_variant("tickets", n)
            self.assertEqual(v.lower(), "tickets")
            self.assertNotEqual(v, "tickets")
            seen.add(v)
        self.assertEqual(len(seen), 127)     # 2^7 - 1: every variant before any repeat


class StateMachine(unittest.TestCase):
    """Drive run_check() with fake fetches and capture what would be sent."""

    def setUp(self):
        self.base_state = {
            "version": 1, "status": "waiting", "opened_at": None,
            "baseline": {l: {"hash": watch.classify(l, p)["hash"],
                             "text": watch.classify(l, p)["text"], "since": "x"}
                         for l, p in (("en", EN_WAIT), ("fr", FR_WAIT))},
            "consecutive_errors": 0, "error_alerted_at": None, "last_error": None,
            "error_log": [], "outbox": [], "sent_log": [], "heartbeat_date": None,
            "last_weekly": "2099-01-01", "change_alerts": 0}
        self.sent = []
        self.pushes = []
        self.issues = []
        self.prev_run = None
        env = {"EMAIL_ROB": "rob@example.com", "EMAIL_AGI": "agi@example.com",
               "RESEND_API_KEY": "k", "EMAIL_FROM": "f@example.com"}
        self.patches = [
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(watch, "send_email",
                              side_effect=lambda to, s, t, h: self.sent.append((to, s)) or "id"),
            mock.patch.object(watch, "send_ntfy",
                              side_effect=lambda **p: self.pushes.append(p) or "pid"),
            mock.patch.object(watch, "disable_workflow"),
            mock.patch.object(watch, "previous_run_at", side_effect=lambda: self.prev_run),
            mock.patch.object(watch, "create_issue",
                              side_effect=lambda t, b: self.issues.append(t) or "url"),
            mock.patch.object(watch.time, "sleep"),
        ]
        for p in self.patches:
            p.start()
        self.disable = watch.disable_workflow

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def run_with(self, state, pages):
        def fake_fetch(lang, attempt_base=None):
            v = pages[lang]
            if isinstance(v, dict):
                return v
            r = watch.classify(lang, v)
            r.update(status=200, x_cache="Miss from cloudfront", age=None, url="u")
            return r
        with mock.patch.object(watch, "fetch_page", side_effect=fake_fetch):
            return watch.run_check(state, "check")

    def test_quiet_when_nothing_changes(self):
        s = copy.deepcopy(self.base_state)
        for _ in range(5):
            self.assertEqual(self.run_with(s, {"en": EN_WAIT, "fr": FR_WAIT}), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(s["status"], "waiting")

    def test_open_alerts_both_exactly_once_then_stops(self):
        s = copy.deepcopy(self.base_state)
        self.run_with(s, {"en": EN_ONSALE, "fr": FR_WAIT})
        self.assertEqual(sorted(t for t, _ in self.sent), ["agi@example.com", "rob@example.com"])
        self.assertTrue(all("ON SALE" in subj for _, subj in self.sent))
        self.assertEqual(s["status"], "open")
        self.assertTrue(self.disable.called)
        for _ in range(3):
            self.run_with(s, {"en": EN_ONSALE, "fr": FR_SOLDOUT})
        self.assertEqual(len(self.sent), 2)                  # never repeated

    def test_failed_delivery_is_retried_next_run_only_for_that_person(self):
        s = copy.deepcopy(self.base_state)
        calls = {"n": 0}

        def flaky(to, subj, t, h):
            if to == "agi@example.com" and calls["n"] < 3:
                calls["n"] += 1
                raise RuntimeError("temporary 500")
            self.sent.append((to, subj))
            return "id"
        with mock.patch.object(watch, "send_email", side_effect=flaky):
            rc = self.run_with(s, {"en": EN_ONSALE, "fr": FR_WAIT})
            self.assertEqual(rc, 2)                           # run fails -> GitHub emails Rob
            self.assertEqual([t for t, _ in self.sent], ["rob@example.com"])
            self.assertEqual(len(s["outbox"]), 1)
            self.assertFalse(self.disable.called)             # keep running until delivered
            rc = self.run_with(s, {"en": EN_ONSALE, "fr": FR_WAIT})
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(t for t, _ in self.sent), ["agi@example.com", "rob@example.com"])
        self.assertEqual(s["outbox"], [])

    def test_wording_change_alerts_both_once_and_keeps_watching(self):
        s = copy.deepcopy(self.base_state)
        dated = with_main_body(EN_WAIT, "<b>Ticket sales open on 4 December at 10am.</b>")
        self.run_with(s, {"en": dated, "fr": FR_WAIT})
        self.run_with(s, {"en": dated, "fr": FR_WAIT})
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(all("changed" in subj for _, subj in self.sent))
        self.assertEqual(s["status"], "waiting")
        self.run_with(s, {"en": EN_ONSALE, "fr": FR_WAIT})      # then sales open
        self.assertEqual(len(self.sent), 4)
        self.assertTrue(all("ON SALE" in subj for _, subj in self.sent[2:]))

    def test_errors_alert_rob_only_after_three_then_recovery(self):
        s = copy.deepcopy(self.base_state)
        blocked = {"ok": False, "error": "could not load page: HTTP 403", "strong": []}
        self.run_with(s, {"en": blocked, "fr": FR_WAIT})
        self.run_with(s, {"en": blocked, "fr": FR_WAIT})
        self.assertEqual(self.sent, [])
        self.run_with(s, {"en": blocked, "fr": FR_WAIT})
        self.assertEqual([t for t, _ in self.sent], ["rob@example.com"])
        for _ in range(10):                                   # no spam while still broken
            self.run_with(s, {"en": blocked, "fr": FR_WAIT})
        self.assertEqual(len(self.sent), 1)
        self.run_with(s, {"en": EN_WAIT, "fr": FR_WAIT})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("recovered", self.sent[1][1])
        self.assertEqual(s["consecutive_errors"], 0)

    def test_open_still_detected_when_other_language_is_broken(self):
        s = copy.deepcopy(self.base_state)
        blocked = {"ok": False, "error": "timeout", "strong": []}
        self.run_with(s, {"en": blocked, "fr": FR_SOLDOUT})
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(s["status"], "open")

    def test_open_also_opens_one_github_issue(self):
        s = copy.deepcopy(self.base_state)
        self.run_with(s, {"en": EN_ONSALE, "fr": FR_WAIT})
        self.run_with(s, {"en": EN_ONSALE, "fr": FR_WAIT})
        self.assertEqual(len(self.issues), 1)
        self.assertIn("ON SALE", self.issues[0])

    def test_first_run_with_link_tracking_is_silent(self):
        s = copy.deepcopy(self.base_state)          # baseline has no "nav" yet
        self.run_with(s, {"en": EN_WAIT, "fr": FR_WAIT})
        self.assertEqual(self.sent, [])
        self.assertEqual(s["baseline"]["en"]["nav"], ["https://www.sauthermes.com/en/tickets/"])

    def test_header_ticket_link_moving_is_a_change(self):
        s = copy.deepcopy(self.base_state)
        self.run_with(s, {"en": EN_WAIT, "fr": FR_WAIT})
        moved = EN_WAIT.replace('href="https://www.sauthermes.com/en/tickets/">Tickets',
                                'href="https://www.sauthermes.com/en/ticketing-2027/">Tickets')
        self.assertNotEqual(moved, EN_WAIT)
        self.run_with(s, {"en": moved, "fr": FR_WAIT})
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(all("changed" in subj for _, subj in self.sent))
        self.run_with(s, {"en": moved, "fr": FR_WAIT})
        self.assertEqual(len(self.sent), 2)         # once per new state

    def test_gap_between_runs_alerts_rob_once_a_day(self):
        s = copy.deepcopy(self.base_state)
        self.prev_run = watch.now_utc() - watch.timedelta(hours=6)
        self.run_with(s, {"en": EN_WAIT, "fr": FR_WAIT})
        self.assertEqual([t for t, _ in self.sent], ["rob@example.com"])
        self.assertIn("triggered", self.sent[0][1])
        self.run_with(s, {"en": EN_WAIT, "fr": FR_WAIT})
        self.assertEqual(len(self.sent), 1)

    def test_normal_gap_is_quiet(self):
        s = copy.deepcopy(self.base_state)
        self.prev_run = watch.now_utc() - watch.timedelta(minutes=12)
        self.run_with(s, {"en": EN_WAIT, "fr": FR_WAIT})
        self.assertEqual(self.sent, [])

    def test_state_is_json_serialisable_and_has_no_addresses(self):
        s = copy.deepcopy(self.base_state)
        self.run_with(s, {"en": EN_ONSALE, "fr": FR_WAIT})
        dumped = json.dumps(s, ensure_ascii=False)
        self.assertNotIn("@example.com", dumped)


if __name__ == "__main__":
    unittest.main()
