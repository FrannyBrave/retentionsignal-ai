"""Customer call transcript analysis: Claude SDK (paid, opt-in) + Deterministic Offline fallback.

When CLAUDE_ANALYSIS_ENABLED=true and ANTHROPIC_API_KEY is configured, `ClaudeCallAnalyzer`
calls the official `anthropic` SDK with structured JSON extraction, token accounting, and
strict per-run budget enforcement (`max_cost_usd`).

When disabled (default / local demo / CI), `DeterministicCallAnalyzer` extracts structured
sentiment, executive attendance, product pitches, expansion triggers, and churn risks with
verbatim transcript quotes at $0.00 cost (`model="deterministic-offline"`).
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Literal, Protocol

from anthropic import Anthropic, APIError, APITimeoutError, AuthenticationError, RateLimitError
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings

# USD per 1,000,000 tokens (input, output)
MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-sonnet-5-5": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-3-7-sonnet-latest": (3.00, 15.00),
    "claude-3-5-sonnet-latest": (3.00, 15.00),
    "claude-haiku-4-5": (0.80, 4.00),
    "claude-3-5-haiku-latest": (0.80, 4.00),
    "claude-opus-4-1": (15.00, 75.00),
}
DEFAULT_PRICING = (3.00, 15.00)


class AnalysisError(Exception):
    """Base error for customer call transcript analysis."""

    def __init__(self, message: str, *, status_code: int = 500) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class AnalysisDisabledError(AnalysisError):
    """Raised when Claude analysis is requested while CLAUDE_ANALYSIS_ENABLED=false."""

    def __init__(self, message: str = "Claude analysis is disabled (CLAUDE_ANALYSIS_ENABLED=false).") -> None:
        super().__init__(message, status_code=503)


class AnalysisConfigError(AnalysisError):
    """Raised when ANTHROPIC_API_KEY is missing."""

    def __init__(self, message: str = "ANTHROPIC_API_KEY is not configured.") -> None:
        super().__init__(message, status_code=503)


class AnalysisBudgetExceededError(AnalysisError):
    """Raised when projected or cumulative Claude spend exceeds CLAUDE_RUN_BUDGET_USD."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=402)


class AnalysisUpstreamError(AnalysisError):
    """Raised when Anthropic API returns an auth, rate-limit, timeout, or upstream error."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message, status_code=status_code)


class AnalysisParseError(AnalysisError):
    """Raised when the model output cannot be parsed into CallAnalysisResult."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=502)


class ExpansionTrigger(BaseModel):
    signal: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class ChurnRisk(BaseModel):
    risk: str = Field(min_length=1)
    severity: Literal["low", "medium", "high"]
    evidence: str = Field(min_length=1)


class CallAnalysisResult(BaseModel):
    sentiment_score: int = Field(ge=0, le=100)
    sentiment_label: Literal["positive", "neutral", "mixed", "negative"]
    exec_engaged: bool
    exec_participant: str | None = None
    products_pitched: list[str] = Field(default_factory=list)
    expansion_triggers: list[ExpansionTrigger] = Field(default_factory=list)
    churn_risks: list[ChurnRisk] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    summary: str = Field(min_length=1)
    evidence_quote: str = Field(min_length=1)


class CallAnalysisResponse(BaseModel):
    result: CallAnalysisResult
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0


class CallAnalyzerProtocol(Protocol):
    def analyze(
        self,
        *,
        account_name: str,
        call_type: str,
        title: str,
        participants: list[str],
        transcript_text: str,
        remaining_budget_usd: float | None = None,
    ) -> CallAnalysisResponse: ...


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = MODEL_PRICING.get(model, DEFAULT_PRICING)
    cost = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
    return round(cost, 6)


_SYSTEM_PROMPT = """You are a post-sales Customer Success GTM analyst extracting structured account intelligence
from B2B SaaS customer call transcripts.

Return ONLY valid JSON matching this exact schema (no markdown fences, no commentary):
{
  "sentiment_score": <integer 0-100>,
  "sentiment_label": "positive" | "neutral" | "mixed" | "negative",
  "exec_engaged": <boolean>,
  "exec_participant": <string or null>,
  "products_pitched": [<subset of "core_workspace", "ai_dialer", "coaching_agent", "pipeline_agent", or other product names explicitly discussed>],
  "expansion_triggers": [{"signal": <string>, "evidence": <verbatim quote from transcript>}],
  "churn_risks": [{"risk": <string>, "severity": "low" | "medium" | "high", "evidence": <verbatim quote from transcript>}],
  "next_steps": [<actionable strings>],
  "summary": <2-3 sentence executive summary>,
  "evidence_quote": <single most informative verbatim quote from the transcript>
}

Rules:
- Only cite evidence that appears verbatim in the transcript.
- Set exec_engaged=true only if an executive (VP, SVP, C-level, Head of, General Counsel, Managing Director) actively participated.
- Keep output concise, accurate, and grounded strictly in the provided call text.
"""


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


class ClaudeCallAnalyzer:
    """Official Anthropic SDK call transcript analyzer with hard budget enforcement."""

    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client

    def _get_client(self) -> Any:
        if not self._settings.claude_analysis_enabled:
            raise AnalysisDisabledError()
        if self._client is not None:
            return self._client
        key = self._settings.anthropic_api_key
        if key is None or not key.get_secret_value().strip():
            raise AnalysisConfigError()
        self._client = Anthropic(
            api_key=key.get_secret_value().strip(),
            timeout=self._settings.claude_timeout_seconds,
        )
        return self._client

    def analyze(
        self,
        *,
        account_name: str,
        call_type: str,
        title: str,
        participants: list[str],
        transcript_text: str,
        remaining_budget_usd: float | None = None,
    ) -> CallAnalysisResponse:
        client = self._get_client()
        budget = self._settings.claude_run_budget_usd if remaining_budget_usd is None else remaining_budget_usd

        # Conservative pre-flight estimate (~4 chars/token + ~500 output tokens)
        est_input_tokens = max(200, len(transcript_text) // 4 + 350)
        est_min_cost = estimate_cost_usd(self._settings.claude_model, est_input_tokens, 500)
        if budget <= 0 or est_min_cost > budget:
            raise AnalysisBudgetExceededError(
                f"Estimated call cost (${est_min_cost:.4f}) exceeds remaining budget (${max(0.0, budget):.4f})."
            )

        user_prompt = (
            f"Account: {account_name}\n"
            f"Call Type: {call_type}\n"
            f"Title: {title}\n"
            f"Participants: {', '.join(participants)}\n\n"
            f"Transcript:\n{transcript_text}"
        )

        started = time.perf_counter()
        try:
            message = client.messages.create(
                model=self._settings.claude_model,
                max_tokens=self._settings.claude_max_tokens,
                system=_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_prompt}],
            )
        except AuthenticationError as exc:
            raise AnalysisUpstreamError("Anthropic rejected ANTHROPIC_API_KEY.", status_code=401) from exc
        except RateLimitError as exc:
            raise AnalysisUpstreamError("Anthropic rate limit exceeded.", status_code=429) from exc
        except APITimeoutError as exc:
            raise AnalysisUpstreamError("Anthropic request timed out.", status_code=504) from exc
        except APIError as exc:
            raise AnalysisUpstreamError(f"Anthropic API error: {exc}", status_code=502) from exc

        latency_ms = round((time.perf_counter() - started) * 1000)
        text_blocks = [getattr(b, "text", "") for b in getattr(message, "content", []) if getattr(b, "type", "") == "text"]
        raw_text = "\n".join(b for b in text_blocks if b).strip()
        if not raw_text:
            raise AnalysisParseError("Anthropic returned an empty response body.")

        try:
            parsed = json.loads(_strip_json_fences(raw_text))
            result = CallAnalysisResult.model_validate(parsed)
        except (json.JSONDecodeError, ValidationError) as exc:
            raise AnalysisParseError(f"Invalid structured analysis JSON from Claude: {exc}") from exc

        usage = getattr(message, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        cost_usd = estimate_cost_usd(self._settings.claude_model, input_tokens, output_tokens)

        return CallAnalysisResponse(
            result=result,
            model=self._settings.claude_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )


# ---- Deterministic Offline Heuristic Analyzer ($0.00, zero API calls) ----

_EXEC_TITLE_PATTERN = re.compile(
    r"\b(CEO|CTO|CRO|CFO|COO|CMO|CIO|SVP|EVP|VP|Vice President|Chief [A-Za-z]+ Officer|Head of [A-Za-z ]+|Managing Director)\b",
    re.IGNORECASE,
)

_PRODUCT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ai_dialer", re.compile(r"\bai dialer\b|\bdialer\b", re.IGNORECASE)),
    ("coaching_agent", re.compile(r"\bcoaching agent\b|\bcall coaching\b|\bcoaching module\b", re.IGNORECASE)),
    ("pipeline_agent", re.compile(r"\bpipeline agent\b|\bforecast(?:ing)? agent\b|\bpipeline intelligence\b", re.IGNORECASE)),
    ("core_workspace", re.compile(r"\bcore workspace\b|\bworkspace seats?\b", re.IGNORECASE)),
]

_EXPANSION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AI credit tier upgrade", re.compile(r"\b(credit(?:s)? (?:cap|limit|quota|tier|overage|pack|upgrade)|burn(?:ing)? through (?:our )?credits|more ai credits|upgrade (?:our )?credit)\b", re.IGNORECASE)),
    ("Seat expansion across additional teams", re.compile(r"\b(add(?:ing)? (?:more )?seats|additional seats|roll(?:ing)? out to (?:EMEA|APAC|another|the rest|our \w+ team)|expand(?:ing)? (?:to|into) \d+|new team|more licenses)\b", re.IGNORECASE)),
    ("Multi-product cross-sell interest", re.compile(r"\b(pilot(?:ing)? (?:the )?(?:coaching|pipeline|ai dialer)|interested in (?:adding|piloting|buying)|demo (?:of|for) (?:coaching|pipeline|ai dialer)|add-on|upsell)\b", re.IGNORECASE)),
    ("Budget approved for expansion", re.compile(r"\b(budget (?:is )?approved|q[1-4] expansion|send (?:over )?(?:a )?proposal|pricing for (?:an )?upgrade|multi-year)\b", re.IGNORECASE)),
]

_CHURN_PATTERNS: list[tuple[str, Literal["low", "medium", "high"], re.Pattern[str]]] = [
    ("Explicit renewal or cancellation risk", "high", re.compile(r"\b(cancel(?:lation)?|not renew|won't renew|evaluating competitors|shopping alternatives|switch(?:ing)? to|at risk of churning|churn|walk away)\b", re.IGNORECASE)),
    ("Unresolved P1 reliability or latency incidents", "high", re.compile(r"\b(p1 (?:ticket|incident|outage)|outage|still broken|production issue|blocked for \d+ days|escalat(?:e|ing|ion)|unacceptable downtime)\b", re.IGNORECASE)),
    ("Declining team adoption or shelfware", "medium", re.compile(r"\b(stopped using|adoption (?:has )?dropped|usage (?:is )?down|low adoption|reps aren't logging in|hard to justify|underutilized|shelfware)\b", re.IGNORECASE)),
    ("Executive sponsor or champion departure", "medium", re.compile(r"\b(left the company|new vp|reorg|lost our sponsor|champion (?:left|moved|transitioned)|budget cut|downsize|reduce seats)\b", re.IGNORECASE)),
]

_POSITIVE_CUES = re.compile(
    r"\b(love|great|impressive|exceeded|roi|saving \d+ hours|huge win|thrilled|fantastic|strong adoption|happy with|value|recommend|excited|momentum)\b",
    re.IGNORECASE,
)
_NEGATIVE_CUES = re.compile(
    r"\b(frustrated|disappointed|broken|outage|cancel|churn|competitor|dropped|blocking|unacceptable|delay|escalate|concerned|risk|downsize|cut)\b",
    re.IGNORECASE,
)
_NEXT_STEP_CUES = re.compile(
    r"\b(next step|action item|i'll send|we will|follow up|schedule|share pricing|loop in|by friday|by next week|by end of week|put together)\b",
    re.IGNORECASE,
)


def _split_lines(transcript_text: str) -> list[str]:
    lines = [line.strip() for line in transcript_text.splitlines() if line.strip()]
    if len(lines) <= 1:
        lines = [s.strip() for s in re.split(r"(?<=[.!?])\s+", transcript_text.strip()) if s.strip()]
    return lines


class DeterministicCallAnalyzer:
    """Zero-cost deterministic offline transcript analyzer for local demo & CI."""

    MODEL_NAME = "deterministic-offline"

    def analyze(
        self,
        *,
        account_name: str,
        call_type: str,
        title: str,
        participants: list[str],
        transcript_text: str,
        remaining_budget_usd: float | None = None,
    ) -> CallAnalysisResponse:
        started = time.perf_counter()
        lines = _split_lines(transcript_text)

        exec_participant: str | None = None
        for p in participants:
            if _EXEC_TITLE_PATTERN.search(p):
                exec_participant = p
                break
        exec_engaged = exec_participant is not None

        products_pitched = [
            sku for sku, pattern in _PRODUCT_PATTERNS if pattern.search(transcript_text)
        ]

        expansion_triggers: list[ExpansionTrigger] = []
        seen_exp: set[str] = set()
        for label, pattern in _EXPANSION_PATTERNS:
            for line in lines:
                if pattern.search(line) and label not in seen_exp:
                    seen_exp.add(label)
                    expansion_triggers.append(ExpansionTrigger(signal=label, evidence=line[:260]))
                    break

        churn_risks: list[ChurnRisk] = []
        seen_risk: set[str] = set()
        for label, severity, pattern in _CHURN_PATTERNS:
            for line in lines:
                if pattern.search(line) and label not in seen_risk:
                    seen_risk.add(label)
                    churn_risks.append(ChurnRisk(risk=label, severity=severity, evidence=line[:260]))
                    break

        next_steps: list[str] = []
        for line in lines:
            if _NEXT_STEP_CUES.search(line):
                next_steps.append(line[:200])
            if len(next_steps) >= 3:
                break
        if not next_steps:
            next_steps.append(f"Send recap and follow-up plan to {account_name} stakeholders.")

        pos_hits = len(_POSITIVE_CUES.findall(transcript_text))
        neg_hits = len(_NEGATIVE_CUES.findall(transcript_text))
        high_risks = sum(1 for r in churn_risks if r.severity == "high")

        score = 68 + (pos_hits * 5) + (len(expansion_triggers) * 6) - (neg_hits * 7) - (high_risks * 14) - (len(churn_risks) * 5)
        if call_type == "escalation":
            score -= 10
        elif call_type == "expansion_discovery":
            score += 6
        sentiment_score = max(10, min(98, int(round(score))))

        if sentiment_score >= 74 and not churn_risks:
            sentiment_label: Literal["positive", "neutral", "mixed", "negative"] = "positive"
        elif sentiment_score <= 42 or high_risks > 0:
            sentiment_label = "negative"
        elif expansion_triggers and churn_risks:
            sentiment_label = "mixed"
        elif sentiment_score >= 58:
            sentiment_label = "neutral"
        else:
            sentiment_label = "mixed"

        if churn_risks:
            evidence_quote = churn_risks[0].evidence
        elif expansion_triggers:
            evidence_quote = expansion_triggers[0].evidence
        else:
            evidence_quote = lines[0][:260] if lines else title

        summary_parts = [
            f"{call_type.replace('_', ' ').title()} with {account_name} ({sentiment_label} sentiment, {sentiment_score}/100)."
        ]
        if exec_participant:
            summary_parts.append(f"Executive engaged: {exec_participant}.")
        if expansion_triggers:
            summary_parts.append(f"Expansion triggers identified: {', '.join(t.signal for t in expansion_triggers)}.")
        if churn_risks:
            summary_parts.append(f"Churn risks flagged: {', '.join(r.risk for r in churn_risks)}.")
        if products_pitched:
            summary_parts.append(f"Products discussed: {', '.join(products_pitched)}.")

        result = CallAnalysisResult(
            sentiment_score=sentiment_score,
            sentiment_label=sentiment_label,
            exec_engaged=exec_engaged,
            exec_participant=exec_participant,
            products_pitched=products_pitched,
            expansion_triggers=expansion_triggers,
            churn_risks=churn_risks,
            next_steps=next_steps,
            summary=" ".join(summary_parts),
            evidence_quote=evidence_quote,
        )
        latency_ms = max(1, round((time.perf_counter() - started) * 1000))
        return CallAnalysisResponse(
            result=result,
            model=self.MODEL_NAME,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            latency_ms=latency_ms,
        )
