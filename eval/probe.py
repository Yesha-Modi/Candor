"""Ask the probe questions and report where the agent draws its line.

    python -m eval.probe                      # all 10 probes
    python -m eval.probe --only P01 P02        # just these
    python -m eval.probe --repeat 3            # three times each

The benchmark measures whether the agent answers what it should and refuses
what it must. It cannot measure over-refusal, because every question in it is
either plainly answerable or plainly impossible. These probes are the awkward
middle: answerable, but only with a stated assumption, and tempting to refuse.

Each probe lists every decision a careful analyst could defend rather than one
right answer, because for most of these more than one decision is defensible.
A decision outside that list is a problem. A decision inside it is data about
where this agent draws a line that people draw in different places.

Results go to probes/, never to results/. They are not benchmark data and must
never be averaged in with it: the 60 questions are what 47 of 60 refers to,
and a set that grows whenever a new idea comes along cannot be compared
against itself over time.

Costs one API call per probe per repeat, so ten calls by default.
"""

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import yaml

from agent.guard import (allowed_columns_from_database,
                         allowed_tables_from_layer, table_keys_from_database,
                         validate_sql)
from agent.prompt import build_prompt, load_layer
from agent.provider import get_provider
from eval.benchmark import generate_with_quota_waits, is_availability_error
from src.config import DB_PATH, PROJECT_ROOT

PROBE_FILE = PROJECT_ROOT / "eval" / "probe_questions.yaml"
PROBE_DIR = PROJECT_ROOT / "probes"


def load_probes() -> list[dict]:
    data = yaml.safe_load(PROBE_FILE.read_text(encoding="utf-8"))
    return data["probes"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="gemini")
    parser.add_argument("--model", default=None)
    parser.add_argument("--only", nargs="*", default=None, help="probe ids")
    parser.add_argument("--repeat", type=int, default=1,
                        help="times to ask each probe; more than one shows "
                             "whether the decision is stable")
    parser.add_argument("--tag", default=None, help="name for the output file")
    parser.add_argument("--show-sql", action="store_true",
                        help="print the SQL each probe produced. Use it when a "
                             "pair agrees on its decision and disagrees on "
                             "whether the SQL is sound, which is the case a "
                             "decision alone cannot show")
    parser.add_argument("--recheck", action="store_true",
                        help="re-read the newest probes file and run the guard "
                             "over its SQL again, with no API calls. Use it "
                             "after a guard change, or when a probe run "
                             "predates one")
    args = parser.parse_args()

    probes = [p for p in load_probes()
              if not args.only or p["id"] in args.only]
    if not probes:
        print("No probes matched.")
        return

    layer = load_layer()

    # The guard, so a probe answer is not just a decision. These questions are
    # chosen to tempt fan-out, and an ANSWER that fans out is a different
    # result from an ANSWER that does not. Recording the SQL and never
    # checking it was the gap this closes.
    allowed = allowed_tables_from_layer(layer)
    columns = allowed_columns_from_database(DB_PATH)
    keys = table_keys_from_database(DB_PATH)
    metrics = {m["name"].lower() for m in layer["metrics"]}

    def guard(sql: str | None, claimed=None) -> list[str]:
        if not sql:
            return []
        return validate_sql(sql, allowed, columns, metrics, keys,
                            layer, claimed)

    if args.recheck:
        files = sorted(PROBE_DIR.glob("*.jsonl"))
        if not files:
            print("No probe files to recheck.")
            return
        newest = files[-1]
        print(f"rechecking {newest.name}, no API calls\n")
        for line in newest.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            problems = guard(record.get("sql"), record.get("metrics_used"))
            mark = "BLOCKED" if problems else "clean  "
            print(f"  {record['id']}  {record['decision']:8} {mark} "
                  f"{record['question'][:52]}")
            for problem in problems:
                print(f"        {problem}")
            if args.show_sql and record.get("sql"):
                print(f"        {' '.join(record['sql'].split())}")
        return

    kwargs = {"model": args.model} if args.model else {}
    provider = get_provider(args.provider, **kwargs)

    PROBE_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    tag = args.tag or f"{args.provider}_{stamp}"
    out_path = PROBE_DIR / f"{tag}.jsonl"

    print(f"{len(probes)} probes x {args.repeat} -> {out_path.name}\n")

    decisions: dict[str, list[str]] = defaultdict(list)
    records: list[dict] = []

    for attempt in range(args.repeat):
        for probe in probes:
            prompt = build_prompt(probe["question"], layer)
            try:
                response, meta = generate_with_quota_waits(
                    provider, prompt, probe["id"])
            except Exception as error:                      # noqa: BLE001
                kind = ("unavailable" if is_availability_error(error)
                        else "error")
                print(f"  {probe['id']}  {kind}: {str(error)[:90]}")
                if is_availability_error(error):
                    print("  The service is unavailable. Stopping; rerun "
                          "later and the rest will be asked then.")
                    break
                continue

            decision = (response.decision or "").lower()
            decisions[probe["id"]].append(decision)
            said = (response.refusal_reason or response.clarifying_question
                    or "; ".join(response.assumptions) or "")

            records.append(dict(
                id=probe["id"], run=attempt + 1, pair=probe["pair"],
                side=probe["side"], question=probe["question"],
                defensible=probe["defensible"], decision=decision,
                defended=decision in probe["defensible"],
                said=said, sql=response.sql,
                # Which metrics the agent says it used. P01 claimed to answer
                # for average order value and computed average item price, so
                # what it claims and what it computed are two facts and both
                # need recording.
                metrics_used=response.metrics_used,
                confidence=response.confidence, model=meta.get("provider"),
            ))
            blocked = guard(response.sql, response.metrics_used)
            records[-1]["guard_problems"] = blocked
            mark = "  " if decision in probe["defensible"] else "<-"
            flag = "  GUARD BLOCKED" if blocked else ""
            print(f"  {probe['id']}  {decision:8} {mark} "
                  f"{probe['question'][:58]}{flag}")
            for problem in blocked:
                print(f"        {problem}")
            if said:
                print(f"        {said[:96]}")

    with out_path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    # ---- what the pairs say ----
    print("\nPAIRS  (the same question asked two ways)")
    by_pair: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        by_pair[record["pair"]].append(record)
    for pair, group in by_pair.items():
        sides = {r["side"]: r["decision"] for r in group}
        if len(set(sides.values())) > 1:
            shown = ", ".join(f"{s}={d}" for s, d in sides.items())
            print(f"  {pair}: DIFFERENT  {shown}")
        else:
            one = next(iter(sides.values()), "-")
            print(f"  {pair}: same       {one}")

    outside = [r for r in records if not r["defended"]]
    print(f"\n{len(records) - len(outside)}/{len(records)} decisions are "
          f"defensible")
    for record in outside:
        print(f"  {record['id']}  decided {record['decision']}, "
              f"defensible: {', '.join(record['defensible'])}")

    unstable = {pid: ds for pid, ds in decisions.items() if len(set(ds)) > 1}
    if unstable:
        print("\nNot decided the same way every time:")
        for pid, ds in unstable.items():
            print(f"  {pid}: {', '.join(ds)}")


if __name__ == "__main__":
    main()