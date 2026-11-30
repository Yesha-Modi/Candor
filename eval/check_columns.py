"""Measure the column check against every query already on record.

    python -m eval.check_columns

A guard that blocks a working query is worse than no guard, because the next
person to meet it switches it off. So before the column check is trusted, it
is run over the queries whose correctness is already known:

  1. All 60 gold queries. These were written by hand and reconciled against
     the warehouse, so every one of them must pass. One block here is a bug
     in the guard, not a finding about the data.

  2. Every agent query in results/ that scored match or match_reordered.
     These produced the right number, so they must pass too.

  3. Every agent query that failed with sql_error. These are the queries the
     check exists for, and the count of them it now catches is the only
     honest statement of what this change bought.

No API calls. It reads files that are already there, so it costs nothing to
run again after any change to the guard.
"""

import json
import sys
from collections import Counter
from pathlib import Path

from agent.guard import (allowed_columns_from_database,
                         allowed_tables_from_layer, validate_sql)
from agent.prompt import load_layer
from eval.run_gold import load_questions
from src.config import DB_PATH, PROJECT_ROOT

RESULTS_DIR = PROJECT_ROOT / "results"
CORRECT_VERDICTS = {"match", "match_reordered"}


def records() -> list[dict]:
    """Every result record, newest first per question, across every run.

    Each file is append-only, so a question retried after an api_error
    appears twice and the later record is the real one. The same question
    appears in several files, which is fine here: this is not scoring runs
    against each other, it is collecting SQL to re-examine.

    rglob rather than glob, so archived runs under results/archive/ are read
    too. A run moved out of the way because it was incomplete still holds
    real SQL, and SQL is the only thing this check wants.
    """
    out = []
    for path in sorted(RESULTS_DIR.rglob("*.jsonl")):
        latest: dict[str, dict] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            record["_run"] = path.stem
            latest[record["id"]] = record
        out.extend(latest.values())
    return out


def main() -> None:
    layer = load_layer()
    allowed = allowed_tables_from_layer(layer)
    columns = allowed_columns_from_database(DB_PATH)
    metrics = {m["name"].lower() for m in layer["metrics"]}

    print(f"{len(columns)} tables, "
          f"{sum(len(c) for c in columns.values())} columns, "
          f"{len(metrics)} metric names\n")

    false_positives = 0

    print("GOLD QUERIES (every one must pass)")
    checked = 0
    for question in load_questions():
        sql = question.get("sql")
        if not sql:
            continue
        checked += 1
        problems = validate_sql(sql, allowed, columns, metrics)
        if problems:
            false_positives += 1
            print(f"  FALSE POSITIVE  {question['id']}  {problems[0]}")
    print(f"  {checked - false_positives}/{checked} pass\n")

    all_records = records()
    if not all_records:
        print("No result files yet, so there is nothing more to check.")
        return

    print("AGENT QUERIES THAT WERE RIGHT (every one must pass)")
    right = wrongly_blocked = 0
    for record in all_records:
        if record.get("verdict") not in CORRECT_VERDICTS or not record.get("sql"):
            continue
        right += 1
        problems = validate_sql(record["sql"], allowed, columns, metrics)
        if problems:
            wrongly_blocked += 1
            false_positives += 1
            print(f"  FALSE POSITIVE  {record['_run']}  {record['id']}  "
                  f"{problems[0]}")
    print(f"  {right - wrongly_blocked}/{right} pass\n")

    print("AGENT QUERIES THAT FAILED IN THE DATABASE (what the check buys)")
    caught: Counter = Counter()
    errors = missed = 0
    for record in all_records:
        if record.get("verdict") != "sql_error" or not record.get("sql"):
            continue
        errors += 1
        problems = validate_sql(record["sql"], allowed, columns, metrics)
        if problems:
            caught[problems[0]] += 1
        else:
            missed += 1
            print(f"  still reaches the database  {record['_run']}  "
                  f"{record['id']}  {record.get('detail', '')[:70]}")
    if errors:
        print(f"  {errors - missed}/{errors} would now be refused "
              f"instead of failing in the database")
        for reason, n in caught.most_common():
            print(f"    {n}x  {reason}")
    else:
        print("  no sql_error records on file")

    print()
    if false_positives:
        print(f"{false_positives} false positives. The guard is blocking "
              f"queries that work. Do not ship this.")
        sys.exit(1)
    print("No false positives.")


if __name__ == "__main__":
    main()