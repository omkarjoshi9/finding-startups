"""Import immutable worker batches, resolve reviewed identities and freeze the directory."""

import csv
import hashlib
import io
import json
import re
import secrets
import sqlite3
import unicodedata
from calendar import monthrange
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

CONFIG = json.loads(Path("config.json").read_text())
CUTOFF = date.fromisoformat(CONFIG["cutoff"][:10])
RANDOM = {
    "Random position": "position",
    "Company": "display_name",
    "Sector": "sector",
    "Pune presence": "presence",
    "Locality": "locality",
    "Website": "website",
    "Company ID": "company_id",
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def months_ago(months):
    year, month = divmod(CUTOFF.year * 12 + CUTOFF.month - 1 - months, 12)
    return date(year, month + 1, min(CUTOFF.day, monthrange(year, month + 1)[1]))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checksum(path):
    return digest(path.read_bytes())


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def save(path, value):
    tempsave = path.with_suffix(path.suffix + ".tmp")
    tempsave.write_text(encode(value))
    tempsave.replace(path)


def load(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def literal(value):
    if isinstance(value, str) and re.match(r"^([\t\n\r]|\s*[=+@-])", value):
        return "'" + value
    return value


def csv_bytes(rows, columns):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(columns)
    for row in rows:
        writer.writerow(literal(row.get(key)) for key in columns.values())
    return stream.getvalue().encode("utf-8-sig")


def shuffle(ids, seed):
    return sorted(ids, key=lambda cid: (digest(f"{seed}|{cid}".encode()), cid))


def domain(url):
    parsed = urlsplit(url or "")
    require(
        parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username,
        f"Invalid link {url}",
    )
    return parsed.hostname.removeprefix("www.")


def normalize(name):
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", name).casefold())
    while words and words[-1] in ("ltd", "llp", "pvt", "private", "limited", "inc"):
        words.pop()
    return " ".join(words)


def database(root):
    db = sqlite3.connect(root / "directory.sqlite")
    for table in (
        "tasks",
        "leads",
        "ventures",
        "identity_links",
        "identity_changes",
        "claims",
        "source_tasks",
        "jobs",
        "pay_observations",
        "score_inputs",
        "scores",
        "review",
        "snapshots",
        "research",
    ):
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
    return db


def insert(db, table, key, row):
    payload = encode(row)
    existing = db.execute(f"SELECT data FROM {table} WHERE id=?", (key,)).fetchone()
    if existing:
        require(existing[0] == payload, f"Conflicting {table} record {key}")
    else:
        db.execute(f"INSERT INTO {table} VALUES (?, ?)", (key, payload))


def records(db, table):
    return [json.loads(r[0]) for r in db.execute(f"SELECT data FROM {table} ORDER BY id")]


def ingest(db, path, assigned=None, frozen_hash=None):
    task = path.parent.name
    key = f"{task}/{path.name}"
    report = load(path / "report.json")
    require(report and report["status"] in ("done", "partial", "blocked", "failed"), key)
    require(report["spend_inr"] == 0 and report["requests"] >= 0, key)
    require(report.get("cutoff", CONFIG["cutoff"]) == CONFIG["cutoff"], f"{key} cutoff")
    if assigned is not None:
        require(report["input_sha256"] == frozen_hash, f"{key} stale input")
    batches = []
    for filename in ("rows.jsonl", "evidence.jsonl"):
        file = path / filename
        require(checksum(file) == report["checksums"][filename], f"{file} checksum")
        batches.append([json.loads(line) for line in file.read_text().splitlines() if line.strip()])
    rows, claims = batches
    id_key = "company_id" if assigned is not None else "lead_id"
    ids = {r[id_key] for r in rows}
    require(len(ids) == len(rows), f"Duplicate IDs in {key}")
    if assigned is not None:
        require(ids == set(assigned), f"Unreconciled assignment {key}")
    with db:
        insert(db, "tasks", key, dict(report, task=key))
        for i, source in enumerate(report.get("coverage", [])):
            insert(db, "source_tasks", f"{key}/{i}", source)
        for row in rows:
            if assigned is None:
                require(
                    row["decision"]
                    in (
                        "verified",
                        "pending_evidence",
                        "scale_up",
                        "out_of_scope",
                        "closed_or_absorbed",
                    )
                    and row["reason"],
                    row,
                )
                domain(row["url"])
                insert(db, "leads", row["lead_id"], dict(row, task_id=task))
            else:
                require(row["status"] and row.get("reason"), row)
                insert(db, "research", f"{task}/{row[id_key]}", dict(row, lane=task))
        for i, c in enumerate(claims, 1):
            require(
                c[id_key] in ids
                and c["grade"] in ("A", "B", "C")
                and c["origin_group"]
                and c["value"]
                and c["page_or_field"]
                and c["checked_at"],
                c,
            )
            domain(c["original_url"])
            if c.get("event_date"):
                require(date.fromisoformat(c["event_date"]) <= CUTOFF, f"Future event {c}")
            eid = c.get("evidence_id") or f"{task}-{i:04}"
            insert(
                db,
                "claims",
                eid,
                dict(c, evidence_id=eid, event_id=c.get("event_id") or eid),
            )


def verify(row, claims):
    by_field = {
        field: [c for c in claims if c["field"] == field and c["grade"] in ("A", "B")]
        for field in ("presence", "activity", "venture")
    }

    def recent(c):
        return c.get("event_date") and 0 <= (CUTOFF - date.fromisoformat(c["event_date"])).days <= 365

    local = by_field["presence"]
    require(
        row["locality"]
        and row["presence"]
        and (
            any(c["grade"] == "A" for c in local)
            or len({c["origin_group"] for c in local if recent(c)}) >= 2
        ),
        f"Local evidence {row['lead_id']}",
    )
    require(
        by_field["venture"] and any(map(recent, by_field["activity"])),
        f"Venture/activity {row['lead_id']}",
    )


def resolve(db, review, crosswalk):
    groups = {}
    for lead in records(db, "leads"):
        lid = lead["lead_id"]
        decision = review.get(lid, {})
        lead.update(decision)
        name = normalize(lead["display_name"])
        site = domain(lead["website"]) if lead.get("website") else ""
        canonical = decision.get("canonical", f"{name}|{site}")
        groups.setdefault(canonical, []).append(lead)
    claims = records(db, "claims")
    verified = []
    with db:
        for canonical, leads in sorted(groups.items()):
            if len(leads) > 1:
                require(
                    all(r.get("match_evidence") for r in leads),
                    f"Review duplicate {canonical}",
                )
            row = next((r for r in leads if r["decision"] == "verified"), leads[0])
            cid = crosswalk.setdefault(canonical, f"V{len(crosswalk) + 1:04}")
            row = dict(row, company_id=cid)
            insert(db, "ventures", cid, row)
            for lead in leads:
                lid = lead["lead_id"]
                link = {
                    k: lead.get(k)
                    for k in (
                        "legal_name",
                        "CIN_or_LLPIN",
                        "parent_id",
                        "valid_dates",
                        "match_evidence",
                    )
                }
                insert(
                    db,
                    "identity_links",
                    lid,
                    dict(
                        link,
                        company_id=cid,
                        lead_id=lid,
                        brand_alias=lead["raw_name"],
                        source_record_id=lead["source_record_id"],
                        disposition=row["decision"],
                        relation="alias" if len(leads) > 1 else "direct",
                    ),
                )
                if lid in review:
                    insert(db, "identity_changes", lid, review[lid])
            if row["decision"] == "verified":
                verify(
                    row,
                    [c for c in claims if c.get("lead_id") in {r["lead_id"] for r in leads}],
                )
                verified.append(row)
            else:
                insert(db, "review", cid, row)
    return verified


def add_verification(db, claims):
    ids = {r["lead_id"] for r in records(db, "leads")}
    with db:
        for i, c in enumerate(claims, 1):
            require(c["lead_id"] in ids and c["grade"] in ("A", "B", "C"), c)
            domain(c["original_url"])
            require(c["origin_group"] and c["value"] and c["page_or_field"] and c["checked_at"], c)
            if c.get("event_date"):
                require(date.fromisoformat(c["event_date"]) <= CUTOFF, c)
            key = f"review-{i:04}"
            insert(db, "claims", key, dict(c, evidence_id=key, event_id=c.get("event_id") or key))


def freeze(root, out, tasks):
    out.mkdir(exist_ok=True, parents=True)
    require(set("ABC") <= set(tasks), "Missing discovery batch")
    files = [
        Path("config.json"),
        *[p for task in tasks for p in (root / task / "1").glob("*.json*")],
    ]
    files += [
        p
        for p in (root / "review.json", root / "verification.json", root / "previous_ids.json")
        if p.exists()
    ]
    inputs = {str(p): checksum(p) for p in files}
    snap = load(root / "freeze.json", {})
    require(
        not snap or inputs == snap["inputs"],
        "Changed frozen inputs. Start a new snapshot.",
    )
    db = database(root)
    for task in tasks:
        ingest(db, root / task / "1")
    add_verification(db, load(root / "verification.json", []))
    crosswalk = load(root / "previous_ids.json", {})
    companies = resolve(db, load(root / "review.json", {}), crosswalk)
    by_id = {c["company_id"]: c for c in companies}
    require(len(by_id) == len(companies), "Duplicate company ID")
    seed = snap.get("seed") or secrets.token_hex(16)
    rows = [dict(by_id[cid], position=i) for i, cid in enumerate(shuffle(by_id, seed), 1)]
    payload = csv_bytes(rows, RANDOM)
    metadata = {
        "seed": seed,
        "inputs": inputs,
        "count": len(rows),
        "random_sha256": digest(payload),
        "id_sha256": digest("\n".join(sorted(by_id)).encode()),
        "frozen_sha256": digest(encode(rows).encode()),
    }
    require(not snap or metadata == snap, "Snapshot mismatch")
    path = out / "01_random.csv"
    require(
        not path.exists() or path.read_bytes() == payload,
        "Refusing to overwrite random export",
    )
    path.write_bytes(payload)
    save(root / "frozen.json", rows)
    save(root / "crosswalk.json", crosswalk)
    save(root / "freeze.json", metadata)
    with db:
        insert(db, "snapshots", root.name, metadata)
    db.close()
    print(len(rows), "verified", metadata["random_sha256"])
