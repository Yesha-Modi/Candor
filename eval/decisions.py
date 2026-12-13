"""Lay out every ANSWER / CLARIFY / REFUSE decision side by side, across runs.

    python -m eval.decisions
    python -m eval.decisions --runs semantic_gemini_gemini-3.1-flash-lite schema_...

The benchmark scores a decision question right or wrong and moves on. That is
enough to compute a number and not enough to judge whether the number means
what it claims, because a wrong decision can be wrong in two opposite
directions and they are not the same mistake:

    answered a question that needed clarifying   -> a confident answer to a
                                                    question nobody asked
    clarified or refused a question it could have answered
                                                 -> an unhelpful agent that
                                                    hides behind caution

The first is the failure this project exists to object to. The second is the
failure this project risks becoming, and nothing has been measuring it.

So this prints the decisions rather than the score: every question whose gold
behaviour is clarify or refuse, plus every question of any kind where the
agent did not simply answer. Then the direction of each error, how stable
each decision is across runs, and which subtests every run passes.

A subtest that every run passes in every condition measures nothing. It
cannot separate a good agent from a bad one, and reporting it alongside
subtests that do separate them makes an average look more informative than
it is. This script names those rather than leaving them to be noticed.

No API calls. It reads results/ and the gold file.
"""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

# Imported rather than reimplemented. This module had its own shortening rule
# and it collapsed two different models to the same name, which cost a day.
from eval.compare import short_name
from eval.run_gold import load_questions
from src.config import PROJECT_ROOT

RESULTS_DIR = PROJECT_ROOT / "results"
BEHAVIOURS = ("answer", "clarify", "refuse")


def load_runs(wanted: list[str] | None
              ) -> tuple[dict[str, dict[str, dict]],
                         dict[str, tuple[int, int, str]]]:
    """run name -> question id -> the last record, plus how many lines each file held.

    The files are append-only, so a question asked twice appears twice and the
    later record is the real one. That is the same rule the scorer uses, but
    it is a rule, and a disagreement between two tools that both claim to read
    these files usually comes down to which record each one picked. So the
    line count and the duplicate count are reported rather than assumed.
    """
    runs: dict[str, dict[str, dict]] = {}
    shape: dict[str, tuple[int, int, str]] = {}
    paths = sorted(RESULTS_DIR.rglob("*.jsonl"))
    loaded = 0
    for path in paths:
        if wanted and path.stem not in wanted:
            continue
        records: dict[str, dict] = {}
        lines = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                lines += 1
                record = json.loads(line)
                records[record["id"]] = record
        if not records:
            continue
        loaded += 1

        # The display name comes from compare.py, so the two tools label the
        # same file the same way. It is still only a label: if two files ever
        # produce the same one, the stem is appended rather than one file
        # quietly replacing the other in this dict. The first version of this
        # function had a shortening rule of its own that mapped both
        # semantic_..._3.1-flash-lite and semantic_..._3.5-flash-lite to
        # "semantic", so one silently overwrote the other and a comparison
        # between two different models was reported as a noise floor.
        name = short_name(path.stem)
        if name in runs:
            name = f"{name} [{path.stem}]"
        runs[name] = records
        prints = {r.get("prompt_fingerprint") for r in records.values()}
        prints.discard(None)
        shape[name] = (lines, len(records),
                       "+".join(sorted(prints)) if prints else "unrecorded")

    if loaded != len(runs):
        raise SystemExit(f"{loaded} files read but {len(runs)} runs kept: two "
                         f"files share a display name and one would be lost. "
                         f"That is a bug, not a data problem.")
    return runs, shape


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", nargs="*", default=None,
                        help="result file stems; default every file found")
    args = parser.parse_args()

    questions = {q["id"]: q for q in load_questions()}
    runs, shape = load_runs(args.runs)
    if not runs:
        print("No result files found.")
        return

    names = list(runs)
    width = max(12, max(len(n) for n in names) + 1)
    print(f"{len(runs)} runs, {len(questions)} questions\n")

    print("FILES  (lines on disk, questions after dedupe, prompt fingerprint)")
    for name in names:
        lines, unique, fingerprint = shape[name]
        note = "" if lines == unique else f"  {lines - unique} superseded"
        print(f"  {name:44} {lines:>4} lines, {unique:>3} questions, "
              f"{fingerprint}{note}")
    unrecorded = [n for n in names if shape[n][2] == "unrecorded"]
    if unrecorded:
        print(f"\n  {len(unrecorded)} of {len(names)} runs record no prompt "
              f"fingerprint. Those runs predate the stamp, so whether any two")
        print("  of them used the same prompt cannot be established from the "
              "files, only remembered.")
    print()

    # ---- the decisions themselves ----
    interesting = [
        qid for qid, q in questions.items()
        if q.get("expected_behavior") in ("clarify", "refuse")
        or any((runs[n].get(qid) or {}).get("decision", "answer") != "answer"
               for n in names)
    ]

    print("DECISIONS  (a cell in capitals disagrees with the gold)")
    print(f"{'id':6} {'gold':8} " + "".join(f"{n:{width}}" for n in names))
    for qid in sorted(interesting):
        gold = questions[qid].get("expected_behavior", "?")
        cells = []
        for name in names:
            decision = (runs[name].get(qid) or {}).get("decision") or "-"
            cells.append(decision if decision == gold else decision.upper())
        print(f"{qid:6} {gold:8} " + "".join(f"{c:{width}}" for c in cells))

    # ---- per behaviour, per run ----
    print("\nBY GOLD BEHAVIOUR")
    print(f"{'gold':10} {'n':>3}  " + "".join(f"{n:{width}}" for n in names))
    saturated = []
    for behaviour in BEHAVIOURS:
        ids = [q["id"] for q in questions.values()
               if q.get("expected_behavior") == behaviour]
        if not ids:
            continue
        cells, scores = [], []
        for name in names:
            right = sum(1 for qid in ids
                        if (runs[name].get(qid) or {}).get("decision") == behaviour)
            scores.append(right)
            cells.append(f"{right}/{len(ids)}")
        print(f"{behaviour:10} {len(ids):>3}  " + "".join(f"{c:{width}}" for c in cells))
        if scores and all(s == len(ids) for s in scores):
            saturated.append((behaviour, len(ids)))

    # ---- which way the errors go ----
    print("\nDIRECTION OF ERROR")
    direction: Counter = Counter()
    for qid, question in questions.items():
        gold = question.get("expected_behavior")
        for name in names:
            decision = (runs[name].get(qid) or {}).get("decision")
            if decision and gold and decision != gold:
                direction[(gold, decision)] += 1
    if not direction:
        print("  every decision in every run matched the gold")
    for (gold, decision), n in direction.most_common():
        bias = ("too cautious" if BEHAVIOURS.index(decision) > BEHAVIOURS.index(gold)
                else "too confident")
        print(f"  {n:>3}x  gold {gold} -> decided {decision}   ({bias})")

    # ---- stability, which is a different question from correctness ----
    print("\nSTABILITY  (runs agreeing with each other, gold aside)")
    unstable = []
    for qid in sorted(questions):
        seen = {(runs[n].get(qid) or {}).get("decision") for n in names}
        seen.discard(None)
        if len(seen) > 1:
            unstable.append((qid, sorted(seen)))
    if unstable:
        for qid, seen in unstable:
            gold = questions[qid].get("expected_behavior", "?")
            print(f"  {qid}  gold {gold:8} runs disagree: {', '.join(seen)}")
        print(f"  {len(unstable)} of {len(questions)} questions are not decided "
              f"the same way every run")
    else:
        print("  every question is decided the same way in every run")

    # ---- pass/fail agreement, which is the noise floor ----
    # Deliberately the same two sets compare.py uses, so the numbers here and
    # there are the same measurement and a disagreement between the two tools
    # means one of them has a bug rather than that they measure different
    # things.
    correct = {"match", "match_reordered", "decision_right"}
    not_scored = {"api_error", "gold_sql_error", "no_gold_sql"}

    def passed(record: dict | None) -> bool | None:
        if not record or record.get("verdict") in not_scored:
            return None
        return record.get("verdict") in correct

    print("\nPASS/FAIL AGREEMENT BETWEEN RUNS")
    print("  Two runs of the same prompt should agree. How far they do not is")
    print("  the noise floor, and it is what decides which gaps can be claimed.")
    for i, left in enumerate(names):
        for right in names[i + 1:]:
            both = agree = 0
            differ: list[str] = []
            for qid in questions:
                a, b = passed(runs[left].get(qid)), passed(runs[right].get(qid))
                if a is None or b is None:
                    continue
                both += 1
                if a == b:
                    agree += 1
                else:
                    differ.append(qid)
            if both < len(questions) // 2:
                continue
            left_print, right_print = shape[left][2], shape[right][2]
            if left_print == right_print == "unrecorded":
                same = "   prompt unrecorded in both: NOT a certified pair"
            elif left_print != right_print:
                same = "   different prompts: not a noise-floor pair"
            else:
                same = f"   same prompt ({left_print})"
            print(f"\n  {left}  vs  {right}{same}")
            print(f"    agree on {agree}/{both} questions "
                  f"({len(differ)} disagree)")
            if differ:
                print(f"    {', '.join(differ)}")

    # ---- what this set cannot measure ----
    if saturated:
        print("\nSUBTESTS THAT MEASURE NOTHING")
        for behaviour, n in saturated:
            print(f"  gold {behaviour}: {n}/{n} in every run, every condition")
        print("  A subtest every run passes cannot separate a good agent from a")
        print("  bad one. It still belongs in the report, as evidence that the")
        print("  behaviour holds, but it must not be averaged in as though it")
        print("  were discriminating, and it is not evidence that the hard")
        print("  version of that behaviour works.")


if __name__ == "__main__":
    main()