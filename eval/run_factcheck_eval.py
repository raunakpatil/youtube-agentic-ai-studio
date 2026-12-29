"""
Scores the fact-check verifier against eval/factcheck/cases.json.

    python -m eval.run_factcheck_eval            # uses your Settings / .env keys
    python -m eval.run_factcheck_eval --runs 3   # average over 3 runs

Each topic's claims go through agents.factchecker.verify_claims with that
topic's evidence, exactly as in the pipeline, and the verdicts are compared
with the labels. Writes eval/factcheck/results.md and results.json.

What the numbers mean
  accuracy          share of claims given the labelled verdict
  problem recall    of the claims that should NOT go out as fact (contradicted or
                    unsupported), the share the checker caught
  problem precision of the claims it flagged, the share that really were problems
  false alarms      share of supported claims it flagged anyway (needless rewrites)
"""
import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

CASES   = os.path.join(ROOT, "eval", "factcheck", "cases.json")
OUT_DIR = os.path.join(ROOT, "eval", "factcheck")
LABELS  = ("supported", "contradicted", "unsupported")


def load_cases(path: str = CASES) -> list:
    with open(path, encoding="utf-8") as f:
        return json.load(f)["topics"]


def run_once(topics: list, verify) -> list:
    """[(topic, claim, label, predicted)] for every claim, one verify call per topic."""
    rows = []
    for t in topics:
        evidence = [{**e, "id": i + 1} for i, e in enumerate(t["evidence"])]
        claims = [{"id": i + 1, "section_id": 1, "quote": c["claim"], "claim": c["claim"]}
                  for i, c in enumerate(t["claims"])]
        results = verify(claims, evidence)
        for c, r in zip(t["claims"], results):
            rows.append((t["topic"], c["claim"], c["label"], r["verdict"]))
    return rows


def score(rows: list) -> dict:
    n = len(rows)
    problem = lambda v: v != "supported"
    tp = sum(1 for *_, gold, pred in rows if problem(gold) and problem(pred))
    flagged = sum(1 for *_, pred in rows if problem(pred))
    problems = sum(1 for *_, gold, _ in rows if problem(gold))
    supported = n - problems
    confusion = {g: {p: 0 for p in LABELS} for g in LABELS}
    for *_, gold, pred in rows:
        confusion[gold][pred] += 1
    return {
        "claims":            n,
        "accuracy":          sum(1 for *_, g, p in rows if g == p) / n if n else 0.0,
        "problem_recall":    tp / problems if problems else 0.0,
        "problem_precision": tp / flagged if flagged else 0.0,
        "false_alarms":      (flagged - tp) / supported if supported else 0.0,
        "contradicted_caught": confusion["contradicted"]["contradicted"] / max(1, sum(confusion["contradicted"].values())),
        "confusion":         confusion,
    }


def report_md(runs: list, model: str) -> str:
    s = [score(r) for r in runs]
    avg = lambda k: sum(x[k] for x in s) / len(s)
    pct = lambda v: f"{v * 100:.0f}%"
    last = s[-1]
    lines = [
        "# Fact-check eval results",
        "",
        f"Model: `{model}` · {len(runs)} run(s) · {last['claims']} labelled claims · {time.strftime('%Y-%m-%d')}",
        "",
        "| Metric | Score |",
        "|---|---|",
        f"| Accuracy (exact verdict) | {pct(avg('accuracy'))} |",
        f"| Problem recall (wrong or unverified claims caught) | {pct(avg('problem_recall'))} |",
        f"| Problem precision (flags that were real problems) | {pct(avg('problem_precision'))} |",
        f"| Wrong claims caught as contradicted | {pct(avg('contradicted_caught'))} |",
        f"| False alarms on supported claims | {pct(avg('false_alarms'))} |",
        "",
        "Confusion matrix, last run (rows: label, columns: verdict):",
        "",
        "| | supported | contradicted | unsupported |",
        "|---|---|---|---|",
    ]
    for g in LABELS:
        lines.append(f"| **{g}** | " + " | ".join(str(last["confusion"][g][p]) for p in LABELS) + " |")
    misses = [(t, c, g, p) for t, c, g, p in runs[-1] if g != p]
    if misses:
        lines += ["", "Misses, last run:", ""]
        lines += [f"- {t}: \"{c}\" labelled **{g}**, checker said **{p}**" for t, c, g, p in misses]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=1, help="repeat the eval and average the scores")
    args = ap.parse_args(argv)

    from agents import factchecker, gemini_client
    topics = load_cases()
    runs = []
    for i in range(args.runs):
        print(f"Run {i + 1}/{args.runs}…")
        runs.append(run_once(topics, factchecker.verify_claims))
    model = gemini_client.last_provider or "unknown"

    md = report_md(runs, model)
    with open(os.path.join(OUT_DIR, "results.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(OUT_DIR, "results.json"), "w", encoding="utf-8") as f:
        json.dump({"model": model, "runs": [score(r) for r in runs],
                   "rows": [list(r) for r in runs[-1]]}, f, indent=2)
    print(md)


if __name__ == "__main__":
    main()
