"""Classify jobs independently of pay and select comparable, traceable offers."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from statistics import median

from ledger import CUTOFF, digest, domain, months_ago, normalize, require

QUALITY = {"employer": 1, "campus": 2, "report": 3}


def as_date(value):
    return date.fromisoformat(value) if value else date.min


def band(job):
    if not job.get("pune") or job.get("compatible") is False or as_date(job.get("posted")) > CUTOFF:
        return None
    live = job.get("live") and (not job.get("deadline") or as_date(job["deadline"]) >= CUTOFF)
    if live:
        if job.get("internship"):
            return 3 if job.get("conversion") else None
        if job.get("full_time") and job.get("zero_experience"):
            return 1 if job.get("explicit_2027") and job.get("compatible") else 2
    elif job.get("historical_intake") and (CUTOFF - as_date(job.get("posted"))).days <= 365:
        return 4
    return None


def prioritize(jobs):
    unique = {}
    for job in jobs:
        if job.get("context_only"):
            continue
        domain(job["url"])
        key = (
            job["company_id"],
            job.get("requisition") or (job["url"], normalize(job["title"])),
        )
        unique.setdefault(key, dict(job, band=band(job)))
    ordered = sorted(
        unique.values(),
        key=lambda j: (
            j["band"] or 9,
            j["tier"],
            -as_date(j.get("posted")).toordinal(),
            j["company_id"],
            j["job_id"],
        ),
    )
    priority = {}
    for j in ordered:
        if j["band"] in (1, 2, 3) and j["company_id"] not in priority:
            priority[j["company_id"]] = {
                "priority": len(priority) + 1,
                "job_id": j["job_id"],
                "eligibility": {
                    1: "2027 eligible",
                    2: "Confirm batch or degree",
                    3: "Conditional internship",
                }[j["band"]],
            }
    return ordered, priority


def qualify(p, job, company):
    if p["status"] != "candidate":
        return p["status"]
    if (
        normalize(p["entity"])
        not in {
            normalize(company["display_name"]),
            normalize(company.get("legal_name") or ""),
        }
        or not p["entity"]
    ):
        return "employer_unresolved"
    if (
        not (job["pune"] and job["zero_experience"] and job["full_time"])
        or job.get("internship")
        or job.get("mixed_experience")
        or job.get("context_only")
        or p.get("conditional")
    ):
        return "no_comparable_role"
    when = as_date(p.get("date"))
    if when > CUTOFF or when < months_ago(24):
        return "outside_window_or_undated"
    if when < months_ago(12):
        return "historical_only"
    if p["basis"] not in ("fixed", "CTC") or p["kind"] not in QUALITY:
        return "unresolved"
    factor = {"INR/year": Decimal("0.00001"), "LPA": 1}.get(p["units"])
    if p["units"] == "INR/month" and p["basis"] == "fixed" and p.get("recurring"):
        factor = Decimal("0.00012")
    if factor is None:
        return "unresolved"
    for bound in ("low", "high"):
        value = p.get(bound)
        if value is not None:
            p[bound + "_lpa"] = Decimal(str(value)) * factor
    low, high = p.get("low_lpa"), p.get("high_lpa")
    if (low is None and high is None) or any(v <= 0 for v in (low, high) if v is not None):
        return "invalid_amount"
    if low is not None and high is not None and low > high:
        return "invalid_amount"
    return "eligible"


def pay_summary(company, jobs, observations, statuses):
    reports, offers = defaultdict(dict), defaultdict(list)
    for p in observations:
        job = jobs[p["job_id"]]
        require(job["company_id"] == company["company_id"], "Mismatched job")
        p.update(
            company_id=company["company_id"],
            role=job["title"],
            tier=job["tier"],
            city=job["city"],
            route=job["route"],
            batch=job["batch"],
            level=job["experience"],
        )
        p["status"] = qualify(p, job, company)
        if p["status"] != "eligible":
            continue
        if p["kind"] == "report":
            p["status"] = "report_only"
            if p.get("low_lpa") == p.get("high_lpa") and p.get("origin_group"):
                key = tuple(
                    p[k]
                    for k in (
                        "entity",
                        "role",
                        "level",
                        "city",
                        "route",
                        "batch",
                        "basis",
                    )
                )
                reports[key].setdefault(p["origin_group"], p)
        else:
            offers[p.get("offer_id") or job.get("requisition") or p["job_id"], p["basis"]].append(p)
    for group in offers.values():
        if len({(p.get("low_lpa"), p.get("high_lpa")) for p in group}) > 1:
            for p in group:
                p["status"] = "disputed"
    for members in reports.values():
        if len(members) >= 3:
            ids = sorted(m["pay_id"] for m in members.values())
            newest = max(members.values(), key=lambda x: (x["date"], x["evidence_id"]))
            value = median(m["low_lpa"] for m in members.values())
            merged = {
                k: v for k, v in newest.items() if k not in ("low", "high", "low_lpa", "high_lpa", "raw")
            }
            observations.append(
                dict(
                    merged,
                    pay_id="M" + digest("|".join(ids).encode())[:12],
                    members=", ".join(ids),
                    median=value,
                    sample=len(ids),
                    status="eligible",
                )
            )
    eligible = [p for p in observations if p["status"] == "eligible"]
    if not eligible:
        reasons = set(statuses) | {p["status"] for p in observations}
        why = next(
            (
                k
                for k in (
                    "disputed",
                    "not_checked",
                    "historical_only",
                    "no_public_disclosure",
                    "blocked",
                    "conditional_ppo_only",
                )
                if k in reasons
            ),
            "no_comparable_role",
        )
        return {"salary": "Unknown · " + why.replace("_", " "), "pay_status": why}
    best = min(
        eligible,
        key=lambda p: (
            QUALITY[p["kind"]],
            p["tier"],
            -as_date(p["date"]).toordinal(),
            p["evidence_id"],
        ),
    )
    best["selected"] = True
    low, high = best.get("low_lpa"), best.get("high_lpa")

    def fmt(value):
        return format(value.normalize(), "f")

    summary = {
        "salary_role": best["role"],
        "pay_status": "supported",
        "pay_date": best["date"],
        "pay_source": best["evidence_id"],
        "pay_id": best["pay_id"],
        "basis": best["basis"],
    }
    if best["kind"] == "report":
        summary["median"] = best["median"]
        amount, label = fmt(best["median"]), f"reported median, n={best['sample']}"
    else:
        for p in eligible:
            if p is best or (
                best.get("offer_id")
                and p.get("offer_id") == best["offer_id"]
                and best["job_id"] == p["job_id"]
                and p["basis"] != best["basis"]
            ):
                for bound in ("low", "high"):
                    summary[p["basis"].lower() + "_" + bound] = p.get(bound + "_lpa")
        amount = (
            "up to " + fmt(high)
            if low is None
            else "from " + fmt(low)
            if high is None
            else fmt(low)
            if low == high
            else fmt(low) + "–" + fmt(high)
        )
        label = "advertised" if best["kind"] == "employer" else "campus offer"
    display = amount.replace("up to ", "up to ₹").replace("from ", "from ₹")
    summary["salary"] = f"{'' if '₹' in display else '₹'}{display} LPA {best['basis']} · {label}"
    return summary
