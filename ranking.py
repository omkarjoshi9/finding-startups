"""Score distinct, reviewed events. Missing dimensions stay blank outside the calculation."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from ledger import CONFIG, CUTOFF, months_ago, require

WEIGHTS = {key: Decimal(value) / 100 for key, value in CONFIG["weights"].items()}


def accepted(claims):
    events = defaultdict(list)
    for c in claims:
        if c.get("event_date") and c["grade"] in ("A", "B") and not c.get("disputed"):
            events[c["event_id"]].append(c)
    for event, group in sorted(events.items()):
        require(
            len({(c["field"], c["event_date"], c.get("site"), c.get("months")) for c in group}) == 1,
            f"Conflicting event {event}",
        )
        first = group[0]
        when = date.fromisoformat(first["event_date"])
        if (
            when > CUTOFF
            or (CUTOFF - when).days > 365
            and not (first["field"] == "cashflow" and when >= months_ago(18))
        ):
            continue
        origins = {c["origin_group"] for c in group}
        direct = any(c["grade"] == "A" for c in group)
        if direct or len(origins) >= 2:
            yield dict(
                first,
                age=(CUTOFF - when).days,
                origins=origins,
                direct=direct,
                evidence=sorted(c["evidence_id"] for c in group),
            )


def dimensions(claims):
    events = sorted(accepted(claims), key=lambda c: c["age"])

    def matches(*kinds):
        return [e for e in events if e["field"] in kinds]

    result = {}
    adoption = matches("lost_all", "prelaunch", "deployment", "renewal", "repeat_use", "pilot")
    if adoption:
        latest = adoption[0]
        if latest["field"] in ("lost_all", "prelaunch"):
            result["adoption"] = (0 if latest["field"] == "lost_all" else 25, [latest])
        elif repeat := matches("renewal", "repeat_use"):
            result["adoption"] = (100, repeat[:1])
        elif deployed := matches("deployment"):
            sites = {}
            for d in deployed:
                require(d.get("site"), "Missing deployment site")
                sites.setdefault(d["site"], d)
            result["adoption"] = (
                100 if len(sites) >= 2 else 75,
                list(sites.values())[:2],
            )
        else:
            result["adoption"] = (50, [latest])

    delivery = matches("pause", "delay", "milestone")
    if delivery:
        last = delivery[0]
        past = [e for e in matches("milestone") if e["age"] - last["age"] >= 90]
        if last["field"] in ("pause", "delay"):
            result["delivery"] = (0 if last["field"] == "pause" else 25, [last])
        elif last["age"] <= 180 and past:
            result["delivery"] = (100, [last, past[0]])
        else:
            result["delivery"] = (75 if last["age"] <= 180 else 50, [last])

    financial = matches("default", "runway", "cashflow", "contract")
    qualifying = []
    for event in financial:
        kind = event["field"]
        if kind == "default":
            require(event.get("reviewed"), "Review default independently")
            qualifying.append((0, event))
        elif kind == "cashflow":
            qualifying.append((100, event))
        elif kind == "runway":
            months = event["months"]
            qualifying.append(
                (
                    100 if months >= 18 else 75 if months >= 12 else 50 if months >= 6 else 25,
                    event,
                )
            )
        elif event["months"] >= 12:
            qualifying.append((75, event))
    if qualifying:
        points, event = qualifying[0] if qualifying[0][0] < 50 else max(qualifying, key=lambda e: e[0])
        result["continuity"] = (points, [event])
    elif operations := matches("operating"):
        if operations[0]["age"] <= 90 and operations[-1]["age"] - operations[0]["age"] >= 180:
            result["continuity"] = (50, [operations[0], operations[-1]])
    return result


def score(cid, claims):
    supported = dimensions(claims)
    events = [e for _, group in supported.values() for e in group]
    coverage = sum((WEIGHTS[k] for k in supported), Decimal(0))
    missing = [k for k in WEIGHTS if k not in supported]
    reasons = []
    if len(supported) < 2:
        reasons.append("Fewer than two supported dimensions")
    if len({o for e in events for o in e["origins"]}) < 2:
        reasons.append("Need two independent origins")
    if not any(e["direct"] for e in events):
        reasons.append("Need direct evidence")
    row = {
        "company_id": cid,
        "coverage": coverage,
        "score": None,
        "low": None,
        "high": None,
        "rank": None,
        "evidence_ids": ", ".join(i for e in events for i in e["evidence"]),
    }
    row.update({k: supported[k][0] if k in supported else None for k in WEIGHTS})
    if not reasons:
        low = sum(WEIGHTS[k] * value for k, (value, _) in supported.items())
        row.update(low=low, score=low + 50 * (1 - coverage), high=low + 100 * (1 - coverage))
    facts = [group[0]["value"].rstrip(".") for _, group in supported.values()]
    reasons.extend(facts[:2])
    if missing:
        reasons.append("Unknown " + ", ".join(missing))
    row["why"] = ". ".join(reasons) + "."
    return row


def rank(ids, claims):
    groups = defaultdict(list)
    for claim in claims:
        groups[claim["company_id"]].append(claim)
    rows = [score(cid, groups[cid]) for cid in ids]
    rows.sort(
        key=lambda r: (
            r["score"] is None,
            -(r["score"] or 0),
            -r["coverage"] if r["score"] is not None else 0,
            r["company_id"],
        )
    )
    for i, row in enumerate(rows):
        if row["score"] is None:
            break
        row["rank"] = rows[i - 1]["rank"] if i and row["score"] == rows[i - 1]["score"] else i + 1
        row["overlap"] = any(
            other is not row
            and other["score"] is not None
            and row["low"] <= other["high"]
            and row["high"] >= other["low"]
            for other in rows
        )
    return rows
