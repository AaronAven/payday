import sqlite3
import unittest
import server as app


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(app.SCHEMA)
        app.seed(self.db)

    def test_boundary(self):
        card = app.payday_card(self.db, app.d('2026-12-18'))
        self.assertEqual(card['next'], '2027-01-01')
        self.assertEqual([b['name'] for b in card['bills']], ['Internet','Music','Climbing gym'])

    def test_single_charge_override(self):
        self.db.execute("INSERT INTO bill_overrides VALUES(1,'2026-12-21',80)")
        def price(month):
            return next(b['amount'] for b in app.month_view(self.db,month)['bills'] if b['bill_id']==1)
        self.assertEqual(price('2026-12'),80)
        self.assertEqual(price('2027-01'),58)

    def test_transfer_history(self):
        app.set_moved(self.db,'2026-12-18',2,125)
        self.assertEqual(app.year_view(self.db,2026)['months'][11]['set_aside'],910)
        app.set_moved(self.db,'2026-12-18',2,None)
        self.assertEqual(app.year_view(self.db,2026)['months'][11]['set_aside'],785)
