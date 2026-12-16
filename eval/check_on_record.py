"""Measure the guard against every query already on record.

    python -m eval.check_on_record

A guard that blocks a working query is worse than no guard, because the next
person to meet it switches it off. So before a new rule is trusted, it is run
over the queries whose correctness is already known:

  1. All 60 gold queries. These were written by hand and reconciled against
     the warehouse, so every one of them must pass. One block here is a bug
     in the guard, not a finding about the data.

  2. Every agent query in results/ that scored match or match_reordered.
     These produced the right number, so they must pass too.

  3. Every agent query that failed with sql_error. The database caught these;
     the count the guard now catches first is what the column rule bought.

  4. Every agent query that returned the wrong number. Nothing caught these:
     they are the silent failures the whole project exists to object to, and
     the count the guard now refuses is what the fan-out rule bought.

Groups 1 and 2 are the safety net and group 4 is the point. Named for the
queries it reads rather than for one rule, because it was called
check_columns.py when the column rule was the only one it tested.

No API calls. It reads files that are already there, so it costs nothing to
run again after any change to the guard.
"""

import json
import sys
from collections import Counter
from pathlib import Path

from agent.guard import (allowed_columns_from_database,
                         allowed_tables_from_layer, metric_claim_notes,
                         table_keys_from_database, validate_sql)
from agent.prompt import load_layer
from eval.run_gold import load_questions
from src.config import DB_PATH, PROJECT_ROOT

RESULTS_DIR = PROJECT_ROOT / "results"
CORRECT_VERDICTS = {"match", "match_reordered"}
# A wrong number that no error announced. These are what the project is about.
SILENT_VERDICTS = {"value_mismatch", "shape_mismatch"}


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
    keys = table_keys_from_database(DB_PATH)
    metrics = {m["name"].lower() for m in layer["metrics"]}

    def check(sql, claimed=None):
        """The whole guard, including the rules that need the answer's claim.

        Gold queries have no claim and get None, so the claim-dependent rules
        are inert for them. Agent queries carry the claim they were recorded
        with, which is what makes the previously-correct group a real test of
        those rules rather than a formality: if one of the 208 is blocked, the
        rule is wrong.
        """
        return validate_sql(sql, allowed, columns, metrics, keys,
                            layer, claimed)

    print(f"{len(columns)} tables, "
          f"{sum(len(c) for c in columns.values())} columns, "
          f"{len(metrics)} metric names, "
          f"{sum(len(k) for k in keys.values())} keys\n")

    false_positives = 0

    print("GOLD QUERIES (every one must pass)")
    checked = 0
    for question in load_questions():
        sql = question.get("sql")
        if not sql:
            continue
        checked += 1
        problems = check(sql)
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
        problems = check(record["sql"], record.get("metrics_used"))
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
        problems = check(record["sql"], record.get("metrics_used"))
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
    print("AGENT QUERIES THAT RETURNED THE WRONG NUMBER (the silent failures)")
    silent = refused = 0
    reasons: Counter = Counter()
    for record in all_records:
        if record.get("verdict") not in SILENT_VERDICTS or not record.get("sql"):
            continue
        silent += 1
        problems = check(record["sql"], record.get("metrics_used"))
        if problems:
            refused += 1
            reasons[problems[0]] += 1
    if silent:
        print(f"  {refused}/{silent} would now be refused instead of returning "
              f"a confident wrong number")
        for reason, n in reasons.most_common():
            print(f"    {n}x  {reason}")
    else:
        print("  no wrong-number records on file")

    print()
    print("METRIC CLAIMS  (does the SQL compute what the answer says it did)")
    print("  Reported, never blocking. On the recorded answers this rule is")
    print("  right about half the time: see Session 19.")
    # Every run ever recorded carries metrics_used, so this reads back over
    # all of them. No API calls: the claim and the SQL are both already on
    # disk, and nobody has ever compared them.
    claimed = mismatched = warned = 0
    by_reason: Counter = Counter()
    for record in all_records:
        if not record.get("sql") or not record.get("metrics_used"):
            continue
        claimed += 1
        claim_notes, filter_notes = metric_claim_notes(
            record["sql"], record["metrics_used"], layer, columns)
        if claim_notes:
            mismatched += 1
            by_reason[claim_notes[0]] += 1
            print(f"  MISMATCH  {record['_run']}  {record['id']}  "
                  f"{record.get('verdict')}")
            for note in claim_notes:
                print(f"            {note}")
        if filter_notes:
            warned += 1
    if claimed:
        print(f"  {claimed - mismatched}/{claimed} answers compute the metric "
              f"they claim")
        print(f"  {warned}/{claimed} do not apply a filter their metric "
              f"declares (reported, not blocked)")
    else:
        print("  no records carry both SQL and a metric claim")

    print()
    if false_positives:
        print(f"{false_positives} false positives. The guard is blocking "
              f"queries that work. Do not ship this.")
        sys.exit(1)
    print("No false positives.")


if __name__ == "__main__":
    main()