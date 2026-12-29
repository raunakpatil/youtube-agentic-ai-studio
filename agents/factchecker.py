"""
Fact-Check Agent — checks the script's factual claims before anything is recorded.

  1. Extract   pull the check-worthy claims out of the narration (numbers, dates,
               names, "X causes Y"), each tied to the exact sentence it came from
  2. Gather    evidence: the topic's Wikipedia/arXiv grounding, plus a Wikipedia
               lookup per claim for anything the grounding doesn't cover
  3. Verify    label every claim supported / contradicted / unsupported against
               that evidence, citing the passages it used
  4. Repair    rewrite contradicted lines to match the evidence and hedge or drop
               unsupported ones (FACT_CHECK_MODE = "fix"), or only report them ("flag")

The report is saved as output/factcheck.json and shown on the Review screen,
so "fact-checked" means each claim was actually checked, with its source.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor

import config
from agents.gemini_client import generate_json

VERDICTS = ("supported", "contradicted", "unsupported")

CLAIMS_SCHEMA = {
    "type": "object",
    "required": ["claims"],
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["section_id", "quote", "claim"],
                "properties": {
                    "section_id": {"type": "integer"},
                    "quote":      {"type": "string", "minLength": 1},
                    "claim":      {"type": "string", "minLength": 1},
                },
            },
        },
    },
}

VERDICTS_SCHEMA = {
    "type": "object",
    "required": ["results"],
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["claim_id", "verdict", "evidence", "reason", "fix"],
                "properties": {
                    "claim_id": {"type": "integer"},
                    "verdict":  {"type": "string", "enum": list(VERDICTS)},
                    "evidence": {"type": "array", "items": {"type": "integer"}},
                    "reason":   {"type": "string"},
                    "fix":      {"type": "string"},
                },
            },
        },
    },
}

_PASSAGE_CHARS  = 700     # each evidence passage, as shown to the verifier
_EVIDENCE_CHARS = 9000    # all passages together


# ── 1. Extract ───────────────────────────────────────────────────────────────

def extract_claims(script: dict, max_claims: int | None = None) -> list:
    """[{id, section_id, quote, claim}] — quotes are verbatim sentences from the narration."""
    max_claims = max_claims or getattr(config, "FACT_CHECK_MAX_CLAIMS", 12)
    sections = [s for s in script.get("sections", []) if (s.get("narration") or "").strip()]
    if not sections:
        return []
    text = "\n\n".join(f"[section {s['id']}]\n{s['narration']}" for s in sections)

    prompt = f"""You are a fact-checking editor for a science YouTube channel.

From the narration below, list up to {max_claims} CHECK-WORTHY factual claims: statements about the
real world that could be true or false, such as numbers, dates, distances, names, records, what
something is made of, or what causes what. Prefer the most specific and most surprising claims.

Do NOT list: questions, opinions, jokes, calls to subscribe, clearly hypothetical "what if" or
"imagine" statements, or vague lines with nothing to check.

For each claim give:
- section_id: the section number it appears in
- quote: the sentence it comes from, copied EXACTLY, character for character
- claim: the claim restated as one standalone sentence that makes sense without the script

NARRATION:
{text}"""
    data = generate_json(prompt, CLAIMS_SCHEMA, label="Fact-check (claims)")
    by_id = {s["id"]: s["narration"] for s in sections}

    claims = []
    for c in data["claims"]:
        quote = c["quote"].strip()
        narration = by_id.get(c["section_id"], "")
        # Keep a claim only if its quote is really in that section; otherwise a
        # repair could never find the line, and the model may have made it up.
        if quote and quote in narration:
            claims.append({"id": len(claims) + 1, "section_id": c["section_id"],
                           "quote": quote, "claim": c["claim"].strip()})
        if len(claims) >= max_claims:
            break
    return claims


# ── 2. Gather evidence ───────────────────────────────────────────────────────

def _grounding_docs(research: dict) -> list:
    g = (research or {}).get("grounding") or {}
    if g.get("docs"):
        return list(g["docs"])
    # research.json from older versions only kept the joined text: split it back
    docs, url = [], {s["title"]: s.get("url", "") for s in g.get("sources", [])}
    for block in (g.get("facts") or "").split("\n\n"):
        m = re.match(r"\[(\w+): (.+?)\]\n(.+)", block.strip(), re.S)
        if m:
            docs.append({"source": m[1], "title": m[2], "text": m[3], "url": url.get(m[2], "")})
    return docs


def gather_evidence(claims: list, research: dict, lookup=None) -> list:
    """Numbered passages [{id, source, title, url, text}] from grounding + per-claim lookups."""
    if lookup is None:
        from apis.knowledge import lookup
    docs = _grounding_docs(research)
    if getattr(config, "FACT_CHECK_LOOKUPS", True) and claims:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for found in ex.map(lambda c: lookup(c["claim"]), claims):
                docs += found or []

    seen, out, total = set(), [], 0
    for d in docs:
        key = d.get("url") or d.get("title")
        text = " ".join((d.get("text") or "").split())[:_PASSAGE_CHARS]
        if not text or key in seen or total + len(text) > _EVIDENCE_CHARS:
            continue
        seen.add(key)
        total += len(text)
        out.append({"id": len(out) + 1, "source": d.get("source", ""), "title": d.get("title", ""),
                    "url": d.get("url", ""), "text": text})
    return out


# ── 3. Verify ────────────────────────────────────────────────────────────────

def verify_claims(claims: list, evidence: list) -> list:
    """Each claim plus {verdict, evidence: [ids], reason, fix}. One LLM call for all claims."""
    if not claims:
        return []
    ev_text = "\n\n".join(f"[E{e['id']}] {e['source']}: {e['title']}\n{e['text']}" for e in evidence) \
        or "(no evidence was found)"
    cl_text = "\n".join(f"C{c['id']}: {c['claim']}\n    (script line: \"{c['quote']}\")" for c in claims)

    prompt = f"""You are a strict fact-checker. Judge each claim ONLY against the evidence passages below,
not against your own memory. If the evidence does not settle a claim, it is "unsupported", even if
you believe it is true.

Verdicts:
- "supported":    the evidence states it, or it follows directly. Rounded numbers are fine
                  ("about 384,000 km" for 384,399 km).
- "contradicted": the evidence states something incompatible (a wrong number, date, name or cause).
- "unsupported":  the evidence does not mention it, or only partly.

For each claim return:
- claim_id: the number after C
- verdict
- evidence: the numbers of the passages you used (E3 → 3); [] if none
- reason: one short sentence a viewer would understand
- fix: for "contradicted", the script line rewritten so it matches the evidence, keeping the same
  tone and length. For "unsupported", the line rewritten so it no longer states the unverified part
  as fact (hedge it, e.g. "some scientists think…", or drop that detail), or "" if nothing is left
  worth saying. For "supported", "".

EVIDENCE:
{ev_text}

CLAIMS:
{cl_text}"""
    data = generate_json(prompt, VERDICTS_SCHEMA, label="Fact-check (verdicts)")
    by_id = {r["claim_id"]: r for r in data["results"]}
    valid_ev = {e["id"] for e in evidence}

    out = []
    for c in claims:
        r = by_id.get(c["id"])
        if r is None:   # the model skipped it: never count a skipped claim as checked
            r = {"verdict": "unsupported", "evidence": [], "reason": "The checker gave no verdict.", "fix": ""}
        out.append({**c,
                    "verdict":  r["verdict"],
                    "evidence": [i for i in r["evidence"] if i in valid_ev],
                    "reason":   r["reason"].strip(),
                    "fix":      r["fix"].strip()})
    return out


# ── 4. Repair ────────────────────────────────────────────────────────────────

def apply_fixes(script: dict, results: list, mode: str = "fix") -> dict:
    """
    Rewrite the narration in place for failed claims and record what happened in
    each result's "action": kept | fixed | removed | flagged.
    """
    sections = {s["id"]: s for s in script.get("sections", [])}
    done: dict = {}   # (section, quote) → action, for two claims from one sentence
    for r in results:
        if r["verdict"] == "supported":
            r["action"] = "kept"
            continue
        key = (r["section_id"], r["quote"])
        if key in done:
            r["action"] = done[key]
            continue
        sec = sections.get(r["section_id"])
        if mode != "fix" or not sec or r["quote"] not in sec.get("narration", ""):
            r["action"] = "flagged"
            continue
        new = r["fix"]
        rewritten = re.sub(r"\s{2,}", " ", sec["narration"].replace(r["quote"], new, 1)).strip()
        if not rewritten:   # never leave a section with nothing to say
            r["action"] = done[key] = "flagged"
            continue
        sec["narration"] = rewritten
        r["action"] = done[key] = "fixed" if new else "removed"
    return script


# ── Whole step ───────────────────────────────────────────────────────────────

def summarize(results: list) -> dict:
    count = lambda key, val: sum(1 for r in results if r.get(key) == val)
    return {
        "claims":       len(results),
        "supported":    count("verdict", "supported"),
        "contradicted": count("verdict", "contradicted"),
        "unsupported":  count("verdict", "unsupported"),
        "fixed":        count("action", "fixed"),
        "removed":      count("action", "removed"),
        "flagged":      count("action", "flagged"),
    }


def fact_check(script: dict, research: dict, mode: str | None = None, lookup=None) -> tuple:
    """
    Check `script` and return (script, report). The script comes back with
    failed lines repaired when mode is "fix"; the report is what the Review
    screen shows and what gets saved as factcheck.json.
    """
    mode = mode or getattr(config, "FACT_CHECK_MODE", "fix")
    print("   → Finding the claims worth checking…")
    claims = extract_claims(script)
    print(f"   → {len(claims)} claims to check")
    evidence = gather_evidence(claims, research, lookup=lookup)
    print(f"   → Checking them against {len(evidence)} source passages…")
    results = verify_claims(claims, evidence)
    apply_fixes(script, results, mode)
    report = {
        "checked_at": int(time.time()),
        "mode":       mode,
        "summary":    summarize(results),
        "claims":     results,
        "evidence":   [{k: e[k] for k in ("id", "source", "title", "url")} for e in evidence],
    }
    s = report["summary"]
    print(f"   → {s['supported']} supported, {s['contradicted']} contradicted, "
          f"{s['unsupported']} unsupported · {s['fixed']} fixed, {s['removed']} removed, {s['flagged']} flagged")
    return script, report
