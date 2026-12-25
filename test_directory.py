import csv
import json
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from ledger import (
    CUTOFF,
    checksum,
    csv_bytes,
    database,
    ingest,
    normalize,
    records,
    save,
    shuffle,
)
from opportunities import band, pay_summary, prioritize
from public_fetch import fetch
from ranking import rank, score


def fact(kind, days, origin="one", grade="A", **kw):
    event = f"{kind}-{days}"
    return dict(
        field=kind,
        event_date=(CUTOFF - timedelta(days=days)).isoformat(),
        event_id=event,
        value=event,
        evidence_id=event + "-" + origin,
        origin_group=origin,
        grade=grade,
        **kw,
    )


class RankingTests(unittest.TestCase):
    def test_plan_fixture(self):
        scenarios = {
            "V001": [fact("renewal", 10), fact("milestone", 150, "two")],
            "V002": [
                fact("deployment", 110, site="customer"),
                fact("milestone", 190, "two"),
                fact("runway", 3, months=16),
            ],
            "V003": [
                fact("deployment", 95, site="customer"),
                fact("milestone", 210, "two"),
                fact("contract", 11, months=12),
            ],
            "V004": [fact("milestone", 10)],
        }
        ids = shuffle(scenarios, "demo")
        self.assertEqual(ids, ["V002", "V001", "V004", "V003"])
        claims = [dict(c, company_id=cid) for cid, group in scenarios.items() for c in group]
        rows = rank(ids, claims)
        self.assertEqual(rows, rank(reversed(ids), reversed(claims)))
        self.assertEqual([r["rank"] for r in rows], [1, 2, 2, None])
        self.assertEqual([r["score"] for r in rows], [78.75, 66.25, 66.25, None])
        self.assertEqual((rows[0]["low"], rows[0]["high"]), (66.25, 91.25))
        self.assertEqual(rows[3]["coverage"], Decimal(".35"))
        self.assertIsNone(rows[3]["low"])

    def test_gates(self):
        b = fact("renewal", 10, "a", "B")
        self.assertIsNone(score("V", [b, b])["adoption"])
        self.assertEqual(score("V", [b, dict(b, origin_group="b")])["adoption"], 100)
        self.assertIsNone(score("V", [fact("pilot", 2), fact("milestone", 1)])["score"])
        self.assertEqual(score("V", [fact("milestone", 10), fact("milestone", 100)])["delivery"], 100)
        self.assertEqual(score("V", [fact("milestone", 10), fact("pause", 1)])["delivery"], 0)
        self.assertEqual(
            score("V", [fact("operating", 90), fact("operating", 270)])["continuity"],
            50,
        )
        self.assertIsNone(score("V", [fact("milestone", 366)])["delivery"])
        self.assertIsNone(score("V", [fact("milestone", -1)])["delivery"])
        with self.assertRaises(ValueError):
            score("V", [b, dict(b, field="milestone")])

    def test_csv(self):
        self.assertEqual(normalize("Foo, Pvt. Ltd."), "foo")
        data = csv_bytes([{"name": "  =SUM(1,2)"}], {"Name": "name"})
        self.assertEqual(list(csv.reader(data.decode("utf-8-sig").splitlines()))[1], ["'  =SUM(1,2)"])


class PayTests(unittest.TestCase):
    def setUp(self):
        self.company = {"company_id": "V", "display_name": "Fictional"}
        self.job = {
            "company_id": "V",
            "job_id": "J",
            "title": "Engineer",
            "tier": 1,
            "full_time": True,
            "live": True,
            "city": "Pune",
            "pune": True,
            "zero_experience": True,
            "compatible": True,
            "explicit_2027": True,
            "url": "https://example.org/job",
            "route": "Direct",
            "batch": "2027",
            "experience": "0–1",
        }
        self.pay = {
            "entity": "Fictional",
            "job_id": "J",
            "pay_id": "P",
            "status": "candidate",
            "basis": "fixed",
            "units": "INR/month",
            "recurring": True,
            "low": 50000,
            "high": 50000,
            "kind": "employer",
            "date": "2026-01-01",
            "evidence_id": "E",
        }

    def summarize(self, *obs):
        return pay_summary(self.company, {"J": self.job}, list(obs), ["no_comparable_role"])

    def test_fixed_ctc_and_bounds(self):
        self.assertEqual(self.summarize(self.pay)["fixed_low"], 6)
        ctc = dict(self.pay, status="candidate", units="LPA", low=8, high=10, basis="CTC")
        self.assertEqual(self.summarize(ctc)["ctc_high"], 10)
        self.assertNotIn("fixed_low", self.summarize(ctc))
        self.assertEqual(
            self.summarize(dict(self.pay, status="candidate", low=60000))["pay_status"],
            "no_comparable_role",
        )

    def test_median_and_conflicts(self):
        reports = [
            dict(
                self.pay,
                pay_id=str(i),
                origin_group=str(i),
                low=i,
                high=i,
                units="LPA",
                kind="report",
            )
            for i in (6, 8, 13)
        ]
        self.assertEqual(self.summarize(*reports)["median"], 8)
        self.assertEqual(
            self.summarize(self.pay, dict(self.pay, high=70000))["pay_status"],
            "disputed",
        )

    def test_location_and_internship(self):
        self.job.update(pune=False, city="Mumbai")
        self.assertIsNone(band(self.job))
        self.assertNotIn("fixed_low", self.summarize(dict(self.pay, kind="campus")))
        self.job.update(pune=True, city="Pune", internship=True, conversion="Conditional PPO")
        self.assertEqual(band(self.job), 3)
        self.assertNotIn("fixed_low", self.summarize(self.pay))

    def test_priority(self):
        jobs, priority = prioritize(
            [
                self.job,
                self.job,
                dict(self.job, job_id="X", company_id="X", compatible=False),
            ]
        )
        self.assertEqual(len(jobs), 2)
        self.assertEqual(list(priority), ["V"])
        self.assertEqual(band(dict(self.job, compatible=None)), 2)
        self.assertIsNone(band(dict(self.job, deadline="2026-05-01")))
        self.assertEqual(
            band(dict(self.job, live=False, historical_intake=True, posted="2026-05-01")),
            4,
        )

    def test_bound_and_exclusions(self):
        amount = dict(self.pay, low=None)
        self.assertIn("up to ₹6", self.summarize(amount)["salary"])
        self.job["mixed_experience"] = True
        self.assertNotIn("fixed_low", self.summarize(dict(self.pay)))
        self.job["mixed_experience"] = False
        for patch_data in (
            {"conditional": True},
            {"recurring": False},
            {"date": None},
            {"entity": "Different Ltd"},
            {"date": "2025-12-23"},
        ):
            self.assertNotIn("fixed_low", self.summarize(dict(self.pay, **patch_data)))


class LedgerTests(unittest.TestCase):
    def test_replayed_batch_and_atomic_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = database(Path(tmp))
            folder = Path(tmp) / "A/1"
            folder.mkdir(parents=True)
            lead = {
                "lead_id": "A1",
                "decision": "pending_evidence",
                "reason": "Missing activity",
                "url": "https://example.org",
            }

            def batch():
                checks = {n: checksum(folder / n) for n in ("rows.jsonl", "evidence.jsonl")}
                save(
                    folder / "report.json",
                    {"checksums": checks, "status": "done", "spend_inr": 0, "requests": 1},
                )
                ingest(db, folder)

            (folder / "rows.jsonl").write_text(json.dumps(lead))
            (folder / "evidence.jsonl").write_text(json.dumps({"lead_id": "unknown"}))
            with self.assertRaises(ValueError):
                batch()
            self.assertEqual(records(db, "leads"), [])
            (folder / "evidence.jsonl").write_text("")
            batch()
            batch()
            self.assertEqual(len(records(db, "leads")), 1)
            (folder / "rows.jsonl").write_text("changed")
            with self.assertRaisesRegex(ValueError, "checksum"):
                ingest(db, folder)
            db.close()

    @patch("public_fetch.build_opener")
    def test_denial_never_retried(self, opener):
        url = "https://example.org/test"
        opener.return_value.open.side_effect = HTTPError(url, 403, "denied", {}, None)
        with self.assertRaises(HTTPError):
            fetch(url, gap=0)
        opener.return_value.open.assert_called_once()
