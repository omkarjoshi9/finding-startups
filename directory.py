"""Coordinator entry points. Keep a private checkpoint and publish only checked exports."""

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import zipfile
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from ledger import (
    CONFIG,
    RANDOM,
    checksum,
    csv_bytes,
    database,
    digest,
    domain,
    freeze,
    ingest,
    insert,
    load,
    records,
    require,
    save,
    shuffle,
)
from opportunities import pay_summary, prioritize
from ranking import rank

RANKED = {
    "Rank": "rank",
    "Company": "display_name",
    "Fresher salary (Pune)": "salary",
    "Salary role": "salary_role",
    "2027 eligibility": "eligibility",
    "Score /100": "score",
    "Why ranked": "why",
    "Sector": "sector",
    "Stage": "stage",
    "Pune presence": "presence",
    "Locality": "locality",
    "Website": "website",
    "Careers": "careers",
    "Fresher priority rank": "priority",
    "Matching job ID": "job_id",
    "Pay status": "pay_status",
    "Pay source ID": "pay_source",
    "Pay date": "pay_date",
    "Fixed low LPA": "fixed_low",
    "Fixed high LPA": "fixed_high",
    "CTC low LPA": "ctc_low",
    "CTC high LPA": "ctc_high",
    "Reported median LPA": "median",
    "Basis": "basis",
    "Adoption": "adoption",
    "Delivery": "delivery",
    "Continuity": "continuity",
    "Coverage": "coverage",
    "Low": "low",
    "High": "high",
    "Overlapping ranges": "overlap",
    "Random position": "position",
    "Company ID": "company_id",
    "Scoring evidence": "evidence_ids",
    "Selected pay ID": "pay_id",
    "Headquarters": "hq",
    "Founded": "founded_year",
}
JOBS = "company_id company job_id title city mode band degree batch experience route pay_id posted deadline url live checked_at conversion evidence_id compatible full_time zero_experience explicit_2027"
PAY = "company_id company pay_id job_id role level city route batch raw basis units low high median sample members kind entity date evidence_id status selected stipend ppo variable bonus equity"
SOURCES = "company_id company evidence_id field value original_url page_or_field event_date checked_at origin_group grade event_id decision"
REVIEW = "company_id display_name decision reason sector locality website lead_id url locator"
LANES = ("business", "employer", "independent")


def values(rows, cols):
    if isinstance(cols, str):
        cols = {
            k.replace("_", " ").capitalize().replace(" id", " ID").replace("Url", "URL"): k
            for k in cols.split()
        }

    def scalar(v):
        if isinstance(v, Decimal):
            return float(v)
        if isinstance(v, (list, dict)):
            return json.dumps(v, ensure_ascii=False)
        return v if v != "" else None

    return [list(cols)] + [[scalar(r.get(k)) for k in cols.values()] for r in rows]


def validate_frozen(root, out):
    snap = load(root / "freeze.json")
    for path, check in snap["inputs"].items():
        require(checksum(Path(path)) == check, f"Changed input {path}")
    require(checksum(root / "frozen.json") == snap["frozen_sha256"], "Changed directory")
    require(checksum(out / "01_random.csv") == snap["random_sha256"], "Changed random CSV")
    companies = load(root / "frozen.json")
    ids = [c["company_id"] for c in companies]
    require(
        ids == shuffle(reversed(ids), snap["seed"]) and len(set(ids)) == len(ids),
        "Random positions",
    )
    require(
        csv_bytes(companies, RANDOM) == (out / "01_random.csv").read_bytes(),
        "Random replay",
    )
    return snap, companies


def assemble(root, out):
    snap, companies = validate_frozen(root, out)
    db = database(root)
    ids = [c["company_id"] for c in companies]
    for task in LANES:
        ingest(db, root / task / "1", ids, snap["frozen_sha256"])
    links = {l["lead_id"]: l["company_id"] for l in records(db, "identity_links")}
    names = {r["company_id"]: r["display_name"] for r in records(db, "ventures")}
    claims = records(db, "claims")
    decisions = load(root / "adjudication.json", {})
    for c in claims:
        if "lead_id" in c:
            c["company_id"] = links[c["lead_id"]]
        c.update(decisions.get(c["evidence_id"], {}))
        c["company"] = names[c["company_id"]]
        c["decision"] = "Context" if "lead_id" in c else "Reviewed"
    evidence = {c["evidence_id"]: c for c in claims}
    business = [evidence[c["evidence_id"]] for c in lines(root / "business/1/evidence.jsonl")]
    save(root / "accepted.json", business)
    scores = rank(ids, business)
    require(scores == rank(reversed(ids), reversed(business)), "Order-sensitive scoring")
    research = records(db, "research")
    all_jobs, pay, ranked = {}, [], []
    per_company = {c["company_id"]: c for c in companies}
    checks = defaultdict(dict)
    for r in research:
        cid = r["company_id"]
        checks[cid][r["lane"]] = r
        for j in r.get("jobs", []):
            require(
                j["job_id"] not in all_jobs and evidence[j["evidence_id"]]["company_id"] == cid,
                j,
            )
            all_jobs[j["job_id"]] = dict(j, company_id=cid, company=names[cid])
        for p in r.get("pay", []):
            require(evidence[p["evidence_id"]]["company_id"] == cid, p)
            pay.append(dict(p, company_id=cid, company=names[cid]))
    review = load(root / "jobs_review.json", {})
    for jid, patch in review.get("corrections", {}).items():
        all_jobs[jid].update(patch)
    mirrors = {p["mirror"]: p["primary"] for p in review.get("pairs", [])}
    for mirror, primary in mirrors.items():
        require(
            all_jobs[mirror]["company_id"] == all_jobs[primary]["company_id"], "Cross-company repost"
        )
    for p in pay:
        p["job_id"] = mirrors.get(p["job_id"], p["job_id"])
    context = set(review.get("nonvacancy_context", []))
    jobs, priority = prioritize(
        j for jid, j in all_jobs.items() if jid not in mirrors and jid not in context
    )
    for score in scores:
        cid = score["company_id"]
        company = per_company[cid]
        lanes = checks[cid]
        require(set(lanes) == set(LANES), cid)
        obs = [p for p in pay if p["company_id"] == cid]
        summary = pay_summary(company, all_jobs, obs, [lanes[k]["status"] for k in LANES[1:]])
        pay.extend(p for p in obs if p not in pay)
        employer = lanes["employer"]
        row = {
            **company,
            **score,
            **summary,
            **priority.get(cid, {"eligibility": "No verified live match"}),
        }
        if not row.get("careers") and employer.get("careers"):
            row["careers"] = employer["careers"]
        ranked.append(row)
    for job in jobs:
        job["pay_id"] = ", ".join(p["pay_id"] for p in pay if p["job_id"] == job["job_id"])
    for c in business:
        c["decision"] = c.get("review_reason") or (
            "Scored input"
            if any(c["evidence_id"] in r["evidence_ids"].split(", ") for r in ranked)
            else "Not used"
        )
    with db:
        for table, key, rows in [
            ("score_inputs", "evidence_id", business),
            ("jobs", "job_id", jobs),
            ("pay_observations", "pay_id", pay),
            ("scores", "company_id", scores),
        ]:
            # Rebuild only the projections. Original attempts and claims stay immutable.
            db.execute(f"DELETE FROM {table}")
            for r in rows:
                insert(
                    db,
                    table,
                    r[key],
                    {k: str(v) if isinstance(v, Decimal) else v for k, v in r.items()},
                )
    require(
        [r["company_id"] for r in sorted(ranked, key=lambda x: x["position"])] == ids,
        "Lost IDs",
    )
    require(
        prioritize([{k: v for k, v in j.items() if k != "pay_id"} for j in jobs])[1] == priority,
        "Pay-dependent priorities",
    )
    require(len({p["pay_id"] for p in pay}) == len(pay), "Duplicate pay IDs")
    for r in ranked:
        for key in ("website", "careers"):
            if r.get(key):
                domain(r[key])
    summary = counts(db, ranked, jobs)
    reports = records(db, "tasks")
    coverage = records(db, "source_tasks")
    notes = load(root / "notes.json", {})
    info = [["Measure", "Value", "Details", "Source URL"]]
    info += [[k.replace("_", " ").capitalize(), v, None, None] for k, v in summary.items()]
    info += [
        [
            "Cutoff",
            CONFIG["cutoff"][:19].replace("T", " ") + " IST",
            CONFIG["region"],
            "https://www.pmrda.gov.in/en/about-us/",
        ],
        [
            "Business score",
            "40% adoption, 35% delivery, 25% continuity",
            "At least two dimensions, two independent origins and one direct fact. Missing dimensions contribute 50 only in the score.",
            None,
        ],
        [
            "Sensitivity",
            "Low and high replace unknowns with 0 and 100.",
            "Overlapping ranges make comparisons uncertain. Documented performance can differ from private results.",
            None,
        ],
        ["Salary", "₹ lakh per annum (LPA)", CONFIG["fresher"], None],
        [
            "Jobs",
            "Bands 1–3 are live. Band 4 is historical.",
            "Blank bands are outside the actionable list. Unknown salaries never count as zero.",
            None,
        ],
        [
            "Limitations",
            "Partial public-source search",
            "Unreachable, undisclosed and stealth companies may be absent. A blank rank means insufficient evidence.",
            None,
        ],
    ]
    for k, v in notes.get("notes", {}).items():
        info.append([k, v, None, None])
    for field in ("source", "locality", "sector"):
        items = records(db, "leads") if field == "source" else companies
        for name, n in sorted(Counter(r[field] or "Unknown" for r in items).items()):
            info.append([field.capitalize(), name, n, None])
    for s in coverage:
        info.append(
            [
                str(s.get("source", "")) + " " + str(s.get("status", "")),
                s.get("query") or s.get("scope"),
                s.get("next_cursor"),
                s.get("url"),
            ]
        )
    for r in research:
        info.append(
            [
                names[r["company_id"]] + " / " + r["lane"],
                r["status"],
                r["reason"],
                r.get("url"),
            ]
        )
    for r in info:
        for i, v in enumerate(r):
            if isinstance(v, (list, dict)):
                r[i] = json.dumps(v, ensure_ascii=False)
    tabs = [
        ("01_Random", values(companies, RANDOM)),
        ("02_Ranked", values(ranked, RANKED)),
        ("Jobs_2027", values(jobs, JOBS)),
        ("Pay_Evidence", values(pay, PAY)),
        ("Sources", values(claims, SOURCES)),
        ("Review", values(records(db, "review"), REVIEW)),
        ("Run_Info", info),
    ]
    db.close()
    save(root / "tables.json", tabs)
    (root / "02_ranked.csv").write_bytes(csv_bytes(ranked, RANKED))
    save(
        root / "metrics.json",
        dict(counts=summary, source_tasks=coverage, agent_reports=reports, **notes),
    )
    print(summary)


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def counts(db, rows, jobs):
    n = len(rows)
    scored = [r for r in rows if r["rank"]]
    supported = sum(r["pay_status"] == "supported" for r in rows)

    def basis(r, key):
        return any(r.get(key + "_" + b) is not None for b in ("low", "high")) or (
            r.get("median") is not None and r["basis"].lower() == key
        )

    def changes(bound):
        return sum(1 + sum(t[bound] > r[bound] for t in scored) != r["rank"] for r in scored)

    return {
        "raw_leads": len(records(db, "leads")),
        "unique_ventures": len(records(db, "ventures")),
        "verified": n,
        "scored": len(scored),
        "unscored": n - len(scored),
        "live_fresher_openings": sum(j["band"] in (1, 2, 3) for j in jobs),
        "supported_salaries": supported,
        "salary_coverage": f"{supported}/{n} ({supported / n:.1%})" if n else "N/A",
        "fixed": sum(basis(r, "fixed") for r in rows),
        "ctc": sum(basis(r, "ctc") for r in rows),
        "both": sum(basis(r, "fixed") and basis(r, "ctc") for r in rows),
        "ranks_changed_at_low": changes("low"),
        "ranks_changed_at_high": changes("high"),
    }


def workbook(root):
    node = os.getenv("NODE", "node")
    subprocess.run([node, "workbook.mjs", str(root)], check=True)
    tabs = load(root / "tables.json")
    with zipfile.ZipFile(root / "pune_startups.xlsx") as book:
        for index, (tab, rows) in enumerate(tabs, 1):
            xml = ET.fromstring(book.read(f"xl/worksheets/sheet{index}.xml"))
            panes = xml.findall(".//{*}pane")
            require(len(panes) == 1 and panes[0].get("ySplit") == "1", f"Freeze {tab}")
            require(not xml.findall(".//{*}c[@t='e']"), f"Error in {tab}")
            require(len(xml.findall(".//{*}row")) == max(2, len(rows)), f"Row count {tab}")
            table = ET.fromstring(book.read(f"xl/tables/table{index}.xml"))
            require(table.find("{*}autoFilter") is not None, f"Filter {tab}")
            for f in xml.findall(".//{*}f"):
                require(f.text.startswith("HYPERLINK("), "Unexpected formula")


def compare(root):
    expected = lines(root / "blind/1/rows.jsonl")
    headers, *ranked = load(root / "tables.json")[1][1]
    require(headers == list(RANKED) and len(expected) == len(ranked), "Blind check size")
    for row, other in zip(ranked, expected, strict=True):
        actual = dict(zip(RANKED.values(), row, strict=True))
        for field in (
            "company_id",
            "rank",
            "score",
            "adoption",
            "delivery",
            "continuity",
            "coverage",
            "low",
            "high",
        ):
            require(
                actual[field] == other[field],
                f"{actual['company_id']} {field}: {actual[field]} vs {other[field]}",
            )
    print(len(ranked), "independent computations matched")


def publish(root, out):
    snap, _ = validate_frozen(root, out)
    compare(root)
    metrics = load(root / "metrics.json")
    checks = load(root / "audit.json")
    require(
        checks
        and checks["passed"]
        and checks["ranked_sha256"] == checksum(root / "02_ranked.csv")
        and checks["tables_sha256"] == checksum(root / "tables.json")
        and checks["evidence_sha256"] == checksum(root / "accepted.json"),
        "Independent audit required",
    )
    workbook(root)
    for file in ("01_random.csv", "02_ranked.csv"):
        path = (root if file.startswith("02") else out) / file
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        require(
            len(rows) == snap["count"]
            and sorted(int(r["Random position"]) for r in rows) == list(range(1, len(rows) + 1)),
            file,
        )
        require(
            digest("\n".join(sorted(r["Company ID"] for r in rows)).encode()) == snap["id_sha256"],
            file,
        )
    for name in ("02_ranked.csv", "pune_startups.xlsx"):
        shutil.copyfile(root / name, out / name)
    inputs = {
        str(p): checksum(p)
        for p in [
            *root.glob("*/*/*.json*"),
            *Path(".").glob("*.py"),
            Path("workbook.mjs"),
            Path("config.json"),
            root / "crosswalk.json",
            root / "accepted.json",
            root / "tables.json",
            root / "audit.json",
            *root.glob("adjudication.json"),
            *root.glob("jobs_review.json"),
            *root.glob("notes.json"),
        ]
    }
    manifest = dict(
        **metrics,
        status="partial",
        run=root.name,
        config=CONFIG,
        freeze=snap,
        versions={
            "python": sys.version.split()[0],
            "artifact_tool": load(Path("node_modules/@oai/artifact-tool/package.json"))["version"],
            "node": subprocess.check_output([os.getenv("NODE", "node"), "--version"], text=True).strip(),
        },
        inputs=inputs,
        audit=checks,
        outputs={p: checksum(out / p) for p in ("01_random.csv", "02_ranked.csv", "pune_startups.xlsx")},
    )
    save(out / "run_manifest.json", manifest)
    save(root / "run_manifest.json", manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("freeze", "assemble", "compare", "workbook", "publish", "verify")
    )
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    root = Path("runs") / ("pilot" if args.pilot else CONFIG["run"])
    out = root / "output" if args.pilot else Path("outputs") / root.name
    if args.action == "freeze":
        freeze(
            root,
            out,
            [
                p.name
                for p in sorted(root.iterdir())
                if p.is_dir()
                and (p / "1/rows.jsonl").exists()
                and p.name in ("A", "B", "C", "holdout", "supplement")
            ],
        )
    elif args.action == "assemble":
        assemble(root, out)
    elif args.action == "workbook":
        workbook(root)
    elif args.action == "compare":
        compare(root)
    elif args.action == "publish":
        publish(root, out)
    else:
        snap, _ = validate_frozen(root, out)
        manifest = load(out / "run_manifest.json")
        for path, sha in manifest["inputs"].items():
            require(checksum(Path(path)) == sha, path)
        for path, sha in manifest["outputs"].items():
            require(checksum(out / path) == sha, path)
        print(snap["count"], "verified. Checksums match.")
