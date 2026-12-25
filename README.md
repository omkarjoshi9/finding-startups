# Pune startup directory

This directory is a dated, partial survey of operating startups in the Pune metropolitan region. Each release under `outputs/` has a random-order CSV, a ranked CSV, an Excel workbook with source and review records, and a manifest. Start with `01_random.csv` for the complete verified set in that release. Filter `Jobs_2027` by band for graduate opportunities.

A blank business rank means the evidence threshold was unmet. The score measures documented adoption (40%), delivery (35%) and continuity (25%). It requires two supported dimensions, two independent origins and at least one direct fact. A missing dimension contributes 50 only to the score. Low and high show the effect of using 0 and 100. Pay and job availability affect neither this rank nor its evidence threshold.

Only explicitly comparable full-time Pune fresher pay enters the salary column. Fixed cash, cost to company, reported medians, internship stipends and possible conversion offers stay distinct. Always check the employer link and deadline before applying.

## Local workflow

Use Python 3.12 or newer. The workbook builder uses Node and `@oai/artifact-tool` from the installed spreadsheet runtime. Link that runtime’s package directory at `node_modules` and set `NODE` to its executable if necessary. The release manifest records exact versions. No network access is used during export.

Run `python3 -m unittest` to check the fictional acceptance cases. The pipeline consumes human-reviewed evidence. It does not invent missing facts or make the public CSV a substitute for the private checkpoint.

1. Lock the cutoff and a new run name in `config.json`. Create `runs/<run>/` locally. For a refresh, copy the previous crosswalk to `previous_ids.json` first. Preserve the prior snapshot.
2. Put discovery batches in `A/1`, `B/1` and `C/1` under the run, plus `supplement/1` and `holdout/1` when used. Each folder has `rows.jsonl`, `evidence.jsonl` and `report.json`. Reports include status, request counts, spend, source cursors and SHA-256 checksums of both streams. Join by lead ID. Resolve ambiguous identities and eligibility in `review.json` keyed by lead ID, with supplemental claims in `verification.json`.
3. Run `python3 directory.py freeze`. Share the resulting random CSV and digest before scoring. The saved seed and locked inputs protect replay. A material correction starts a new run.
4. Collect `business/1`, `employer/1` and `independent/1` in the same format. Each lane returns exactly one outcome per frozen company ID and the SHA-256 of `frozen.json` as `input_sha256`. Keep per-role jobs and pay observations nested in the research rows. Record reviewed claim corrections in `adjudication.json`, job mirrors and non-vacancy records in `jobs_review.json`, and coverage notes in `notes.json`.
5. Run `python3 directory.py assemble` to stage the ranked CSV and workbook data privately. An independent reviewer recomputes from `accepted.json` and `frozen.json` into `blind/1/rows.jsonl`. Run `python3 directory.py compare` and `python3 directory.py workbook`. Review the originals, live openings, exclusions, salary decisions and workbook previews.
6. Record the completed review in `audit.json` with `passed` and the `ranked_sha256`, `evidence_sha256` and `tables_sha256` of the staged CSV, accepted claims and workbook inputs. Only then run `python3 directory.py publish` and `python3 directory.py verify`. The latter requires the private checkpoint. Published file checksums are independently verifiable using the manifest’s `outputs` map.

Use `--pilot` to isolate the pilot. Keep the SQLite database, worker records and all checkpoints under the ignored `runs/` tree. Resume incomplete source partitions from the recorded cursors. Do not edit a completed batch in place. Recheck time-sensitive facts before each release.
