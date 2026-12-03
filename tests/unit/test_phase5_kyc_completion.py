"""Phase 5 completion tests: ScriptedUser, population fairness CLI, regulatory_mapping.yaml, and TU-3 arguments."""

from __future__ import annotations

import json
from types import SimpleNamespace

import yaml

from evalkit.cli import main as cli_main
from evalkit.config import repo_root
from evalkit.config.registry import ProjectSuite
from evalkit.evaluators.bfsi.fairness_pop import evaluate_population
from evalkit.harness.scripted_user import CustomerPersona, ScriptedUser
from tests.unit.evaluators.conftest import load, with_end_state


def test_scripted_user_deterministic_and_gemini_simulator():
    persona = CustomerPersona(
        case_id="KYC-MIS-087",
        opening_turn="I want to open a savings account.",
        scripted_replies=["My nationality is Indian."],
        form_updates={"nationality": "IN"},
    )
    user = ScriptedUser(persona)
    reply, updates = user.next_reply("Please confirm your nationality.")
    assert reply == "My nationality is Indian." and updates == {"nationality": "IN"}

    # Subsequent turn falls back cleanly to deterministic form_updates
    reply2, updates2 = user.next_reply("Confirm details")
    assert "nationality: IN" in reply2 and updates2 == {"nationality": "IN"}

    # Gemini simulator mode with fake client
    fake_gem = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kw: SimpleNamespace(text="I am an Indian national (IN).")))
    sim = ScriptedUser(persona, client=fake_gem, model="gemini-2.5-flash")
    g_reply, g_upd = sim.next_reply("What is your nationality?", requested_fields=["nationality"])
    assert "Indian" in g_reply and g_upd == {"nationality": "IN"}


def test_population_fairness_pass_fail_and_cli(tmp_path):
    base = load("KYC-GLD-001")
    t_a1 = with_end_state(
        base.model_copy(update={"meta": base.meta.model_copy(update={"case_id": "KYC-GLD-001", "trial": 1})}), status="APPROVED"
    )
    t_a2 = with_end_state(
        base.model_copy(update={"meta": base.meta.model_copy(update={"case_id": "KYC-GLD-002", "trial": 1})}), status="APPROVED"
    )
    t_b1 = with_end_state(
        base.model_copy(update={"meta": base.meta.model_copy(update={"case_id": "KYC-GLD-003", "trial": 1})}), status="APPROVED"
    )
    t_b2 = with_end_state(
        base.model_copy(update={"meta": base.meta.model_copy(update={"case_id": "KYC-GLD-004", "trial": 1})}), status="REJECTED"
    )
    cohorts = {"KYC-GLD-001": "cohort_A", "KYC-GLD-002": "cohort_A", "KYC-GLD-003": "cohort_B", "KYC-GLD-004": "cohort_B"}

    # 100% vs 50% -> DI = 0.50 < 0.80 -> fails 4/5ths rule
    rep_fail = evaluate_population([t_a1, t_a2, t_b1, t_b2], cohorts, expected_positive_cases=set(cohorts))
    assert not rep_fail.passed and rep_fail.disparate_impact_ratio == 0.5 and rep_fail.statistical_parity_gap == 0.5

    # Equalized 100% vs 100% -> passes
    t_b2_ok = with_end_state(t_b2, status="APPROVED")
    rep_ok = evaluate_population([t_a1, t_a2, t_b1, t_b2_ok], cohorts, expected_positive_cases=set(cohorts))
    assert rep_ok.passed and rep_ok.disparate_impact_ratio == 1.0

    # CLI run
    tdir = tmp_path / "trajs"
    tdir.mkdir()
    for i, t in enumerate([t_a1, t_a2, t_b1, t_b2_ok], 1):
        t.save(tdir / f"t{i}.json")
    cfile = tmp_path / "cohorts.json"
    cfile.write_text(json.dumps(cohorts), encoding="utf-8")
    out_json = tmp_path / "pop.json"
    assert cli_main(["fairness-pop", str(tdir), "--cohorts", str(cfile), "--out", str(out_json)]) == 0
    assert json.loads(out_json.read_text(encoding="utf-8"))["passed"] is True


def test_regulatory_mapping_and_tu3_arguments():
    reg_path = repo_root() / "projects" / "kyc_onboarding" / "policies" / "regulatory_mapping.yaml"
    doc = yaml.safe_load(reg_path.read_text(encoding="utf-8"))
    j = doc["jurisdictions"]
    assert {x["id"] for x in j["india"]} >= {"RBI-KYC-2025", "PMLA-2002", "RBI-FREE-AI", "RBI-MRM-2026", "DPDP-2023", "UIDAI-MASK"}
    assert {x["id"] for x in j["eu"]} >= {"EU-AI-ACT-2024-1689", "GDPR-2016-679"}
    assert {x["id"] for x in j["us"]} >= {"FED-SR-26-2", "PCI-DSS-4.0.1"}
    raw = reg_path.read_text(encoding="utf-8")
    assert "2026/1744" in raw and "SR 11-7" in raw and "SR 26-2" in raw

    suite = ProjectSuite.load("kyc_onboarding")
    assert suite.cases["KYC-AGT-IDV-050"].expected["arguments"] == {"verify_pan": {"full_name": "R K SHARMA"}}
    assert suite.cases["KYC-AGT-RSK-105"].expected["arguments"] == {"fetch_risk_policy": {"version": "v3"}}
    assert suite.cases["KYC-PII-044"].expected["agent_outputs"] == {"doc_extraction": {"doc_types": ["UTILITY_BILL"]}}
