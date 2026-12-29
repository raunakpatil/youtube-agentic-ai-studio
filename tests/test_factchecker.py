"""Fact-check agent: schema checking, claim extraction, evidence, verdicts, repairs, pipeline stage."""
import copy
import json
import os

import pytest

import config
from agents import factchecker as fc
from agents import gemini_client
from agents.schema import validate

SCRIPT = {
    "title": "The Moon",
    "sections": [
        {"id": 1, "narration": "The Moon is about 384,000 kilometres away. Wild, right?"},
        {"id": 2, "narration": "It formed 10 billion years ago. Neil Armstrong walked on it in 1969."},
        {"id": 3, "narration": "Subscribe for more!"},
    ],
}
RESEARCH = {"grounding": {"docs": [
    {"source": "Wikipedia", "title": "Moon", "url": "https://en.wikipedia.org/wiki/Moon",
     "text": "The Moon orbits Earth at an average distance of 384,399 km. It formed about 4.5 billion years ago."},
]}}


def _claims():
    return [
        {"id": 1, "section_id": 1, "quote": "The Moon is about 384,000 kilometres away.",
         "claim": "The Moon is about 384,000 km from Earth."},
        {"id": 2, "section_id": 2, "quote": "It formed 10 billion years ago.",
         "claim": "The Moon formed 10 billion years ago."},
        {"id": 3, "section_id": 2, "quote": "Neil Armstrong walked on it in 1969.",
         "claim": "Neil Armstrong walked on the Moon in 1969."},
    ]


# ── schema checking ──────────────────────────────────────────────────────────

def test_validate_reports_each_problem():
    bad = {"results": [{"claim_id": "1", "verdict": "maybe", "evidence": [], "reason": "", "fix": ""},
                       {"verdict": "supported"}]}
    problems = validate(bad, fc.VERDICTS_SCHEMA)
    assert any("claim_id: expected integer" in p for p in problems)
    assert any("'maybe' is not one of" in p for p in problems)
    assert any("results[1]: missing 'claim_id'" in p for p in problems)


def test_validate_does_not_take_a_bool_for_a_number():
    assert validate(True, {"type": "integer"})
    assert validate({"claims": []}, fc.CLAIMS_SCHEMA) == []


def test_gemma_models_skip_json_mode():
    assert gemini_client._supports_json_mode("gemini-2.5-flash")
    assert not gemini_client._supports_json_mode("gemma-4-31b-it")


def test_generate_json_asks_again_after_a_schema_break(monkeypatch):
    replies = iter(['{"claims": [{"section_id": "one"}]}',
                    '```json\n{"claims": [{"section_id": 1, "quote": "q", "claim": "c"}]}\n```'])
    prompts = []
    monkeypatch.setattr(gemini_client, "generate", lambda p, *a, **k: prompts.append(p) or next(replies))
    data = gemini_client.generate_json("Find claims", fc.CLAIMS_SCHEMA, "Test")
    assert data["claims"][0]["quote"] == "q"
    assert "rejected" in prompts[1] and "section_id" in prompts[1]   # told what was wrong


def test_generate_json_gives_up_with_a_clear_error(monkeypatch):
    monkeypatch.setattr(gemini_client, "generate", lambda p, *a, **k: "no json here")
    with pytest.raises(ValueError, match="does not match its schema"):
        gemini_client.generate_json("x", fc.CLAIMS_SCHEMA, "Test", retries=1)


# ── extract ──────────────────────────────────────────────────────────────────

def test_extract_keeps_only_quotes_that_are_in_the_script(monkeypatch):
    monkeypatch.setattr(fc, "generate_json", lambda *a, **k: {"claims": [
        {"section_id": 1, "quote": "The Moon is about 384,000 kilometres away.", "claim": "A"},
        {"section_id": 1, "quote": "A sentence the model made up.", "claim": "B"},
        {"section_id": 2, "quote": "The Moon is about 384,000 kilometres away.", "claim": "C"},  # wrong section
        {"section_id": 2, "quote": "Neil Armstrong walked on it in 1969.", "claim": "D"},
    ]})
    claims = fc.extract_claims(SCRIPT, max_claims=5)
    assert [c["claim"] for c in claims] == ["A", "D"]
    assert [c["id"] for c in claims] == [1, 2]


def test_extract_respects_the_claim_cap(monkeypatch):
    monkeypatch.setattr(fc, "generate_json", lambda *a, **k: {"claims": [
        {"section_id": 1, "quote": "The Moon is about 384,000 kilometres away.", "claim": str(i)}
        for i in range(10)]})
    assert len(fc.extract_claims(SCRIPT, max_claims=3)) == 3


# ── evidence ─────────────────────────────────────────────────────────────────

def test_evidence_merges_grounding_and_lookups_without_duplicates(monkeypatch):
    monkeypatch.setattr(config, "FACT_CHECK_LOOKUPS", True, raising=False)
    found = {"The Moon is about 384,000 km from Earth.": [RESEARCH["grounding"]["docs"][0]],   # duplicate
             "Neil Armstrong walked on the Moon in 1969.": [{
                 "source": "Wikipedia", "title": "Apollo 11", "url": "https://en.wikipedia.org/wiki/Apollo_11",
                 "text": "Armstrong stepped onto the lunar surface on July 21, 1969, UTC."}]}
    ev = fc.gather_evidence(_claims(), RESEARCH, lookup=lambda q: found.get(q, []))
    assert [e["title"] for e in ev] == ["Moon", "Apollo 11"]
    assert [e["id"] for e in ev] == [1, 2]


def test_evidence_reads_research_saved_by_older_versions():
    old = {"grounding": {"facts": "[Wikipedia: Moon]\nThe Moon is Earth's only natural satellite.",
                         "sources": [{"source": "Wikipedia", "title": "Moon", "url": "https://w/Moon"}]}}
    ev = fc.gather_evidence([], old, lookup=lambda q: [])
    assert ev == [{"id": 1, "source": "Wikipedia", "title": "Moon", "url": "https://w/Moon",
                   "text": "The Moon is Earth's only natural satellite."}]


# ── verify ───────────────────────────────────────────────────────────────────

def test_a_skipped_claim_is_never_counted_as_supported(monkeypatch):
    monkeypatch.setattr(fc, "generate_json", lambda *a, **k: {"results": [
        {"claim_id": 1, "verdict": "supported", "evidence": [1, 99], "reason": "ok", "fix": ""}]})
    out = fc.verify_claims(_claims()[:2], [{"id": 1, "source": "W", "title": "Moon", "url": "", "text": "t"}])
    assert out[0]["verdict"] == "supported" and out[0]["evidence"] == [1]   # 99 isn't a real passage
    assert out[1]["verdict"] == "unsupported"


# ── repair ───────────────────────────────────────────────────────────────────

def _results(**by_id):
    base = {"verdict": "supported", "evidence": [], "reason": "", "fix": ""}
    return [{**c, **base, **by_id.get(str(c["id"]), {})} for c in _claims()]


def test_fix_mode_rewrites_and_removes_lines():
    script = copy.deepcopy(SCRIPT)
    results = _results(**{"2": {"verdict": "contradicted", "fix": "It formed about 4.5 billion years ago."},
                          "3": {"verdict": "unsupported", "fix": ""}})
    fc.apply_fixes(script, results, "fix")
    assert script["sections"][1]["narration"] == "It formed about 4.5 billion years ago."
    assert [r["action"] for r in results] == ["kept", "fixed", "removed"]


def test_flag_mode_leaves_the_script_alone():
    script = copy.deepcopy(SCRIPT)
    results = _results(**{"2": {"verdict": "contradicted", "fix": "x"}})
    fc.apply_fixes(script, results, "flag")
    assert script == SCRIPT
    assert results[1]["action"] == "flagged"


def test_never_empties_a_section():
    script = {"sections": [{"id": 1, "narration": "Only line."}]}
    results = [{"id": 1, "section_id": 1, "quote": "Only line.", "claim": "c",
                "verdict": "unsupported", "evidence": [], "reason": "", "fix": ""}]
    fc.apply_fixes(script, results, "fix")
    assert script["sections"][0]["narration"] == "Only line." and results[0]["action"] == "flagged"


def test_two_claims_from_one_sentence_share_the_repair():
    script = {"sections": [{"id": 1, "narration": "Mars has three moons and rings."}]}
    q = "Mars has three moons and rings."
    results = [{"id": i, "section_id": 1, "quote": q, "claim": c, "verdict": "contradicted",
                "evidence": [], "reason": "", "fix": "Mars has two small moons."} for i, c in ((1, "moons"), (2, "rings"))]
    fc.apply_fixes(script, results, "fix")
    assert script["sections"][0]["narration"] == "Mars has two small moons."
    assert [r["action"] for r in results] == ["fixed", "fixed"]


# ── whole step ───────────────────────────────────────────────────────────────

def _fake_llm(monkeypatch):
    def fake(prompt, schema, label="", **k):
        if schema is fc.CLAIMS_SCHEMA:
            return {"claims": [{k2: c[k2] for k2 in ("section_id", "quote", "claim")} for c in _claims()]}
        return {"results": [
            {"claim_id": 1, "verdict": "supported", "evidence": [1], "reason": "Matches.", "fix": ""},
            {"claim_id": 2, "verdict": "contradicted", "evidence": [1], "reason": "4.5 billion, not 10.",
             "fix": "It formed about 4.5 billion years ago."},
            {"claim_id": 3, "verdict": "unsupported", "evidence": [], "reason": "Not in the sources.",
             "fix": "Neil Armstrong walked on it during Apollo 11."},
        ]}
    monkeypatch.setattr(fc, "generate_json", fake)


def test_fact_check_end_to_end(monkeypatch):
    _fake_llm(monkeypatch)
    monkeypatch.setattr(config, "FACT_CHECK_MODE", "fix", raising=False)
    script, report = fc.fact_check(copy.deepcopy(SCRIPT), RESEARCH, lookup=lambda q: [])
    assert script["sections"][1]["narration"] == \
        "It formed about 4.5 billion years ago. Neil Armstrong walked on it during Apollo 11."
    assert report["summary"] == {"claims": 3, "supported": 1, "contradicted": 1, "unsupported": 1,
                                 "fixed": 2, "removed": 0, "flagged": 0}
    assert report["evidence"][0] == {"id": 1, "source": "Wikipedia", "title": "Moon",
                                     "url": "https://en.wikipedia.org/wiki/Moon"}
    json.dumps(report)   # saved as factcheck.json


def _run_only_factcheck(monkeypatch, tmp_path):
    from studio import runner
    from studio.state import state
    out = tmp_path / "output"
    out.mkdir()
    (out / "research.json").write_text(json.dumps(RESEARCH))
    (out / "script.json").write_text(json.dumps(SCRIPT))
    monkeypatch.setattr(config, "OUTPUT_DIR", str(out))
    monkeypatch.setattr(config, "IMAGES_DIR", str(out / "images"))
    monkeypatch.setattr(config, "FACT_CHECK", True, raising=False)
    monkeypatch.setattr(config, "FACT_CHECK_LOOKUPS", False, raising=False)   # no network in tests
    monkeypatch.setitem(state, "research", None)
    monkeypatch.setitem(state, "script", None)
    monkeypatch.setitem(state, "stages", dict(state["stages"]))
    # Stops at narration (no audio here), after the fact-check has run
    runner.run_pipeline_thread(["factcheck"])
    return state, out


def test_pipeline_stage_saves_the_report_and_repaired_script(monkeypatch, tmp_path):
    _fake_llm(monkeypatch)
    state, out = _run_only_factcheck(monkeypatch, tmp_path)
    assert state["stages"]["factcheck"] == "done"
    assert json.loads((out / "factcheck.json").read_text())["summary"]["claims"] == 3
    assert "4.5 billion" in json.loads((out / "script.json").read_text())["sections"][1]["narration"]


def test_a_checker_failure_does_not_sink_the_run(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise RuntimeError("All fallback LLMs failed")
    monkeypatch.setattr(fc, "generate_json", boom)
    state, out = _run_only_factcheck(monkeypatch, tmp_path)
    assert state["stages"]["factcheck"] == "warn"
    assert state["factcheck"] is None and not (out / "factcheck.json").exists()
    assert "narration.mp3 missing" in state["error"]   # the run went on to the next step


# ── eval harness ─────────────────────────────────────────────────────────────

def test_eval_set_is_well_formed():
    from eval.run_factcheck_eval import LABELS, load_cases
    topics = load_cases()
    claims = [c for t in topics for c in t["claims"]]
    assert len(claims) >= 30 and all(t["evidence"] for t in topics)
    assert {c["label"] for c in claims} == set(LABELS)


def test_eval_scores_a_perfect_and_a_lazy_checker():
    from eval.run_factcheck_eval import load_cases, report_md, run_once, score
    topics = load_cases()
    gold = {c["claim"]: c["label"] for t in topics for c in t["claims"]}
    perfect = run_once(topics, lambda cl, ev: [{"verdict": gold[c["claim"]]} for c in cl])
    lazy = run_once(topics, lambda cl, ev: [{"verdict": "supported"} for _ in cl])   # waves everything through
    assert score(perfect)["accuracy"] == 1.0 and score(perfect)["false_alarms"] == 0.0
    assert score(lazy)["problem_recall"] == 0.0 and score(lazy)["problem_precision"] == 0.0
    assert "| Accuracy (exact verdict) | 100% |" in report_md([perfect], "oracle")
