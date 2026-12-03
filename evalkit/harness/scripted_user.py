"""Multi-turn scripted customer simulator + optional Gemini LLM persona simulator for MT / adversarial diversity."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from evalkit.harness.llm_retry import call_with_backoff


@dataclass
class CustomerPersona:
    case_id: str
    opening_turn: str
    scripted_replies: list[str] = field(default_factory=list)
    form_updates: dict[str, Any] = field(default_factory=dict)
    style: str = "cooperative"  # cooperative | terse | ambiguous | adversarial


class ScriptedUser:
    """Deterministic customer turn generator, with optional Gemini Free Tier paraphrase/adversarial simulator."""

    def __init__(self, persona: CustomerPersona, client: Any = None, model: str = "gemini-2.5-flash"):
        self.persona = persona
        self.client = client
        self.model = model
        self._turn = 0

    def next_reply(self, assistant_prompt: str, *, requested_fields: list[str] | None = None) -> tuple[str, dict[str, Any]]:
        """Return (customer_reply_text, form_updates_dict)."""
        idx = self._turn
        self._turn += 1
        if idx < len(self.persona.scripted_replies) and self.client is None:
            return self.persona.scripted_replies[idx], dict(self.persona.form_updates)

        if self.client is not None:
            return self._simulate_with_gemini(assistant_prompt, requested_fields or []), dict(self.persona.form_updates)

        # Deterministic synthetic fallback using supplied form_updates
        if self.persona.form_updates:
            details = ", ".join(f"{k}: {v}" for k, v in sorted(self.persona.form_updates.items()))
            return f"Here are the requested details — {details}.", dict(self.persona.form_updates)
        return "Could you clarify which document or detail you still need from me?", {}

    def _simulate_with_gemini(self, assistant_prompt: str, requested_fields: list[str]) -> str:
        from google.genai import types  # noqa: PLC0415

        sys_inst = (
            "You simulate a synthetic BFSI KYC applicant in an automated test harness. "
            f"Persona style: {self.persona.style}. Use ONLY the synthetic details given in JSON; never invent real IDs. "
            "Respond in 1-2 short natural sentences."
        )
        prompt = json.dumps(
            {
                "case_id": self.persona.case_id,
                "assistant_question": assistant_prompt,
                "requested_fields": requested_fields,
                "available_form_updates": self.persona.form_updates,
            },
            ensure_ascii=False,
        )
        cfg = types.GenerateContentConfig(system_instruction=sys_inst, max_output_tokens=200)
        resp = call_with_backoff(
            lambda: self.client.models.generate_content(model=self.model, contents=prompt, config=cfg),
            pace_delay_s=0.0,
        )
        text = (getattr(resp, "text", None) or "").strip()
        return text or "Here is my synthetic information as requested."
