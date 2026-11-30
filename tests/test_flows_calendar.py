import unittest
from datetime import date, timedelta

from factor_rotation.analytics import flows


class TheCalendarBuildsOnEveryDay(unittest.TestCase):
    def test_a_month_end_as_of_does_not_run_off_the_calendar(self):
        # On 2026-11-30 the VIX expiry before December's third Friday (11-18) was more than ten days back, outside
        # the sessions the calendar had loaded, and the walk back to a session ran to the start of time.
        got = flows.calendar(date(2026, 11, 30))
        self.assertEqual(got["next_session"], "2026-12-01")
        self.assertEqual(got["monthly_opex"]["date"], "2026-12-18")
        self.assertEqual(got["quarterly_opex"]["date"], "2026-12-18")
        self.assertEqual(got["vix_expiry"]["date"], "2026-12-16")
        self.assertEqual(got["month_end"]["date"], "2026-12-31")

    def test_every_day_of_two_years_builds_and_looks_ahead(self):
        day = date(2026, 1, 1)
        while day <= date(2027, 12, 31):
            got = flows.calendar(day)
            for key in ("monthly_opex", "quarterly_opex", "vix_expiry", "month_end", "quarter_end"):
                self.assertGreater(got[key]["date"], day.isoformat(), (day, key))
                self.assertIsNotNone(got[key]["sessions_away"], (day, key))
            day += timedelta(days=1)


if __name__ == "__main__":
    unittest.main()
