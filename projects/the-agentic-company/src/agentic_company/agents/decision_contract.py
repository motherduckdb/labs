"""Shared context fields and prose/action coherence for company decisions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


_ACTION_PREFIX = (
    r"(?:\b(?:we|i)\s+(?:will|are|am|have|intend(?:ing)?\s+to|plan(?:ning)?\s+to)"
    r"\s+(?!not\b|no\b|hold(?:ing)?\b|defer(?:ring|red)?\b|declin(?:e|ing|ed)\b)"
    r"|\b(?:executing|initiating|implementing|propos(?:e|ed|ing)|"
    r"request(?:ed|ing)|approv(?:e|ed|ing)|authoriz(?:e|ed|ing)|"
    r"reject(?:ed|ing))\s+)"
)


def _action_pattern(terms: str) -> re.Pattern[str]:
    return re.compile(
        rf"{_ACTION_PREFIX}.{{0,120}}?\b(?:{terms})\b",
        re.IGNORECASE,
    )


# Qualified forms only. A bare "position" or "role" is too common in ordinary
# business prose ("a healthy cash position") to imply a headcount action on its
# own, and this target is matched through `_ACTION_PREFIX`, which accepts a
# lead-in as weak as "we have".
_HEADCOUNT_TARGET = (
    r"(?:hir(?:e|es|ed|ing)|headcounts?|requisitions?|"
    r"(?:open|new|unfilled|staff(?:ing)?|job)\s+positions?|"
    r"(?:manager|director|executive|lead)\s+roles?)"
)
# A ruling subject is always anchored by an explicit approve/deny verb, which is
# specific enough to admit a bare "position"/"role" without the false positives
# the unanchored target would produce.
_HEADCOUNT_SUBJECT = (
    rf"(?:{_HEADCOUNT_TARGET}|positions?|roles?|REQ-[A-Za-z0-9-]+)"
)


def _headcount_ruling_pattern(
    active_verb: str, passive_verb: str
) -> re.Pattern[str]:
    active = _action_pattern(
        rf"(?:{active_verb} .{{0,100}}{_HEADCOUNT_SUBJECT})"
    ).pattern
    passive = (
        rf"\b(?:no\s+)?{_HEADCOUNT_SUBJECT}.{{0,120}}?"
        rf"\b(?:is|are|was|were|has been|have been)\s+{passive_verb}\b"
    )
    return re.compile(rf"(?:{active}|{passive})", re.IGNORECASE)


_ACTION_FIELD_RULES: dict[
    str, tuple[tuple[re.Pattern[str], tuple[str, ...], str], ...]
] = {
    "CEODecision": (
        (
            _action_pattern(
                r"(?:3pl|warehouse expansion|facility expansion)"
            ),
            ("facility_action",),
            "facility action",
        ),
        (
            _action_pattern(r"launch approv(?:al|e)"),
            ("launch_approvals",),
            "launch approval",
        ),
        (
            _action_pattern(r"launch reject(?:ion)?"),
            ("launch_rejections",),
            "launch rejection",
        ),
        (
            _action_pattern(
                r"(?:(?:capex|tooling).{0,40}(?:approv|authoriz)|"
                r"(?:approv|authoriz).{0,40}(?:capex|tooling))"
            ),
            ("capex_authorizations",),
            "capex authorization",
        ),
        (
            _action_pattern(_HEADCOUNT_TARGET),
            ("headcount_requests",),
            "headcount request",
        ),
    ),
    "ProductPlan": (
        (
            _action_pattern(r"discontinu(?:e|ing|ation)"),
            ("discontinuations",),
            "discontinuation",
        ),
        (
            _action_pattern(
                r"(?:new .{0,30}platform|"
                r"platform .{0,30}propos(?:al|e|ed|ing))"
            ),
            ("platform_proposals",),
            "new-platform proposal",
        ),
        (
            _action_pattern(
                r"(?:product variant|variant proposal|colorway)"
            ),
            ("product_variant_proposals",),
            "product-variant proposal",
        ),
    ),
    "SalesPlan": (
        (
            _action_pattern(
                r"(?:(?:pursu(?:e|ing)|pitch(?:ing)?)"
                r".{0,50}(?:new account|prospect)|"
                r"(?:new account|prospect).{0,50}"
                r"(?:pursu(?:e|ing)|pitch(?:ing)?))"
            ),
            ("account_pursuits",),
            "account pursuit",
        ),
    ),
    "MarketingPlan": (
        (
            _action_pattern(r"(?:promo(?:tion)?|discount|markdown)"),
            ("promos",),
            "promotion",
        ),
    ),
    "SupplyPlan": (
        (
            _action_pattern(
                r"(?:liquidat(?:e|ing|ion)|inventory markdown)"
            ),
            ("liquidation_proposals",),
            "inventory liquidation",
        ),
        (
            _action_pattern(
                r"(?:cancel(?:ling|lation)? "
                r".{0,30}(?:po|purchase order|inbound))"
            ),
            ("cancel_purchase_order_ids",),
            "purchase-order cancellation",
        ),
        (
            _action_pattern(r"(?:expedit(?:e|ing)|air freight)"),
            (
                "air_freight_purchase_orders",
                "expedite_purchase_order_ids",
                # Old checkpoints carried the new-buy expedite in its own list.
                "expedite_skus",
            ),
            "expedite",
        ),
    ),
    "FinancePlan": (
        (
            _action_pattern(r"(?:loan|term facility|refinanc(?:e|ing))"),
            ("loan_request",),
            "financing request",
        ),
        (
            _headcount_ruling_pattern(
                r"approv(?:e|es|ed|ing|al)",
                "approved",
            ),
            ("approved_req_ids",),
            "headcount approval",
        ),
        (
            _headcount_ruling_pattern(
                r"den(?:y|ies|ied|ying|ial)",
                "denied",
            ),
            ("denied_req_ids",),
            "headcount denial",
        ),
    ),
    "FinancePolicyPlan": (
        (
            _action_pattern(r"(?:loan|term facility|refinanc(?:e|ing))"),
            ("loan_request",),
            "financing request",
        ),
    ),
    "FinanceRulingPlan": (
        (
            _action_pattern(r"(?:loan|term facility|refinanc(?:e|ing))"),
            ("loan_request",),
            "financing request",
        ),
        (
            _headcount_ruling_pattern(
                r"approv(?:e|es|ed|ing|al)",
                "approved",
            ),
            ("approved_req_ids",),
            "headcount approval",
        ),
        (
            _headcount_ruling_pattern(
                r"den(?:y|ies|ied|ying|ial)",
                "denied",
            ),
            ("denied_req_ids",),
            "headcount denial",
        ),
    ),
}
_NONCOMMITTAL_ACTION = re.compile(
    r"\b(?:potential|consider(?:ing)?|might|may|could|if|contingent|"
    r"defer(?:s|red|ring)?|declin(?:e|es|ed|ing)|not|without|"
    r"hold(?:s|ing)?|rather\s+than|over\s+(?:paying|approving|authorizing)|"
    r"no\s+(?:new\s+)?|watch(?:es|ed|ing)?|monitor(?:s|ed|ing)?|"
    r"track(?:s|ed|ing)?|review(?:s|ed|ing)?|revisit(?:s|ed|ing)?|"
    r"assess(?:es|ed|ing)?|evaluat(?:e|es|ed|ing))\b",
    re.IGNORECASE,
)
_ACTION_CLAUSE_BOUNDARY = re.compile(
    r"(?:[.!?;\n]+|,\s*(?:and|but|yet)\s+|\b(?:but|however)\b)",
    re.IGNORECASE,
)
_EXPEDITE_ACTION = _action_pattern(r"(?:expedit(?:e|ing)|air freight)")
_PURCHASE_RULING_DENIAL = re.compile(
    r"\b(?:den(?:y|ies|ied|ying|ial)|reject(?:s|ed|ing|ion)?)\b",
    re.IGNORECASE,
)
_PURCHASE_REQUEST_ID = re.compile(
    r"\bPOR-[A-Za-z0-9-]+\b",
    re.IGNORECASE,
)
_SUPPLY_QUEUE_STATE_TARGET = (
    r"(?:backorders?|allocation(?:\s+treatment)?|"
    r"(?:backorder|allocation|next[- ]receipt|substitut(?:e|ion)|priority)"
    r"\s+queues?|reservations?)"
)
_SUPPLY_QUEUE_STATE_VERB = (
    r"(?:mov(?:e|ed|ing)|chang(?:e|ed|ing)|set(?:ting)?|put(?:ting)?|"
    r"plac(?:e|ed|ing)|rout(?:e|ed|ing)|assign(?:ed|ing)?|"
    r"convert(?:ed|ing)?).{0,100}"
    rf"{_SUPPLY_QUEUE_STATE_TARGET}|"
    r"backorder(?:ed|ing)?|reserv(?:e|ed|ing)|allocat(?:e|ed|ing)"
)
_SUPPLY_QUEUE_PROSE_ACTION = _action_pattern(_SUPPLY_QUEUE_STATE_VERB)
_SUPPLY_QUEUE_DISPOSITION_ACTION = re.compile(
    rf"\b(?:{_SUPPLY_QUEUE_STATE_VERB})\b",
    re.IGNORECASE,
)
# A shift promise is a number, not a field presence: the ERP derives a schedule
# whenever `shifts` is unset, so the mismatch is between the count the prose
# names and the count the payload executes, which the field-presence rules in
# `_ACTION_FIELD_RULES` cannot express.
_SHIFT_COMMITMENT = re.compile(
    r"(?:\b(?:mov(?:e|es|ed|ing)|switch(?:es|ed|ing)?|"
    r"increas(?:e|es|ed|ing)|rais(?:e|es|ed|ing)|reduc(?:e|es|ed|ing)|"
    r"drop(?:s|ped|ping)?|cut(?:s|ting)?|return(?:s|ed|ing)?|"
    r"go(?:es|ing)?|set(?:s|ting)?)"
    r"[^\n.]{0,25}?\bto\s+([123]|one|two|three)[\s-]*shifts?\b"
    # Bare "running 2 shifts" needs the first-person commitment lead-in the
    # other rules use, because an unset `shifts` is the normal case and prose
    # accurately describing the schedule the ERP derived is not a mismatch.
    rf"|{_ACTION_PREFIX}.{{0,40}}?"
    r"\b(?:run(?:s|ning)?|staff(?:s|ed|ing)?|schedul(?:e|es|ed|ing))\s+"
    r"(?:at\s+)?([123]|one|two|three)[\s-]*shifts?\b)",
    re.IGNORECASE,
)
# A shift count framed as history is a report, not a promise, whichever verb
# carries it; a state verb ("running 2 shifts now") is also narration when it
# describes the present, while a change verb ("switching to 3 shifts this
# week") stays a commitment and an explicit future ("will run 3 shifts today")
# stays one regardless of the time word.
_SHIFT_PAST_NARRATION = re.compile(
    r"\b(?:last\s+(?:week|month|quarter|year)|previous(?:ly)?|earlier|"
    r"historically|had\s+been|this\s+past|yesterday|"
    r"in\s+(?:january|february|march|april|may|june|july|august|"
    r"september|october|november|december)|"
    r"in\s+q[1-4])\b",
    re.IGNORECASE,
)
_SHIFT_PRESENT_NARRATION = re.compile(
    r"\b(?:have\s+been|already|currently|now|today|this\s+week)\b",
    re.IGNORECASE,
)
_SHIFT_FUTURE_COMMITMENT = re.compile(
    r"\b(?:will|going\s+to|plan(?:s|ning)?\s+(?:to|on)|"
    r"intend(?:s|ing)?\s+to|commit(?:s|ted|ting)?\s+to)\b",
    re.IGNORECASE,
)
# Qualifiers must qualify the shift proposition itself, not merely share a
# clause with it: "we ran 2 shifts last quarter and are moving to 3" commits,
# and "moving to 3 shifts, which may be enough" hedges the adequacy, not the
# move. Coordinations and relative clauses bound the proposition.
_SHIFT_PROPOSITION_BOUNDARY = re.compile(
    r"(?:[.!?;\n]+|,\s*(?:and|but|yet|which|though|although|while)\s+|"
    r"\b(?:but|however|and|while|whereas)\b)",
    re.IGNORECASE,
)
_SHIFT_WORD_COUNTS = {"one": 1, "two": 2, "three": 3}


def _shift_proposition(text: str, match: re.Match[str]) -> str:
    """The coordination-bounded span whose qualifiers govern this count."""
    start = 0
    for boundary in _SHIFT_PROPOSITION_BOUNDARY.finditer(text, 0, match.start()):
        start = boundary.end()
    boundary = _SHIFT_PROPOSITION_BOUNDARY.search(text, match.end())
    end = boundary.start() if boundary else len(text)
    return text[start:end]

_ACTION_REPAIR_HINTS = {
    "financing request": (
        "A split Finance ruling cannot open financing. Move the action to "
        "FinancePolicyPlan.loan_request on the next policy pass, or make the "
        "ruling prose explicitly observational, deferred, or declined."
    ),
    "inventory liquidation": (
        "Either add one liquidation_proposals item per affected SKU with an "
        "exact briefing SKU, positive qty, and rationale; or "
        "remove the liquidation claim and add a dead_inventory "
        "exception_dispositions item explaining the adaptation, escalation, "
        "or accepted failure."
    ),
    "expedite": (
        "Set freight=\"air\" on the purchase_orders item for a new buy, or "
        "put the exact in-production PO id in expedite_purchase_order_ids."
    ),
    "headcount approval": (
        "Copy every approved requisition's exact REQ-... identifier from the "
        "briefing into approved_req_ids; role titles and wildcards do not execute."
    ),
    "headcount denial": (
        "Copy every denied requisition's exact REQ-... identifier from the "
        "briefing into denied_req_ids; 'all', 'other', and 'the rest' do not execute."
    ),
}


@dataclass(frozen=True)
class ProseActionMismatch:
    """Narration that claims an action the typed payload cannot execute."""

    action: str
    fields: tuple[str, ...]
    claimed: str
    message: str
    remediation: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "fields": list(self.fields),
            "claimed": self.claimed,
            "remediation": self.remediation,
        }


def _has_action_value(value: Any) -> bool:
    return value not in (None, "", "none", [], {}, ())


def _match_is_noncommittal(text: str, match: re.Match[str]) -> bool:
    """Scope a qualifier to the clause containing one concrete action match."""
    clause_start = 0
    for boundary in _ACTION_CLAUSE_BOUNDARY.finditer(
        text, 0, match.start()
    ):
        clause_start = boundary.end()
    return bool(
        _NONCOMMITTAL_ACTION.search(text[clause_start : match.end()])
    )


def _action_clause(text: str, match: re.Match[str]) -> str:
    """Return the local clause so a ruling verb and exact ID stay correlated."""
    clause_start = 0
    for boundary in _ACTION_CLAUSE_BOUNDARY.finditer(
        text, 0, match.start()
    ):
        clause_start = boundary.end()
    boundary = _ACTION_CLAUSE_BOUNDARY.search(text, match.end())
    clause_end = boundary.start() if boundary else len(text)
    return text[clause_start:clause_end]


def _claimed_shift_counts(text: str) -> list[tuple[int, re.Match[str]]]:
    """Shift counts the prose commits to running, with their matches.

    Deferred or hypothetical phrasing drops out through the same clause-scoped
    qualifier check the field-presence rules use, so "we may move to 3 shifts"
    stays narration rather than becoming a promise.
    """
    claims: list[tuple[int, re.Match[str]]] = []
    for match in _SHIFT_COMMITMENT.finditer(text):
        # A count is a number, so a qualifier after it ("...to 3 shifts if
        # volume grows") still hedges the claim — but only a qualifier inside
        # the same proposition, and an explicit future keeps its time word.
        span = _shift_proposition(text, match)
        if _NONCOMMITTAL_ACTION.search(span) or _SHIFT_PAST_NARRATION.search(
            span
        ):
            continue
        if (
            match.group(2)
            and _SHIFT_PRESENT_NARRATION.search(span)
            and not _SHIFT_FUTURE_COMMITMENT.search(span)
        ):
            continue
        count = match.group(1) or match.group(2)
        if count:
            claims.append(
                (_SHIFT_WORD_COUNTS.get(count.lower(), 0) or int(count), match)
            )
    return claims


def _exact_purchase_ids_in_clause(
    clause: str, typed_ids: list[str]
) -> bool:
    claimed = {
        value.upper() for value in _PURCHASE_REQUEST_ID.findall(clause)
    }
    typed = {value.upper() for value in typed_ids}
    return bool(claimed) and claimed <= typed


class _Decision(_Base):
    """Reasoning, public summary, and retained context for a company decision."""

    rationale: str
    memo_summary: str
    journal: str = Field(
        default="",
        max_length=1500,
        description=(
            "Private notes to your future self, replayed verbatim at your next "
            "cadence. Rewrite them from scratch each turn to retain open "
            "threads, hypotheses, watched commitments, and lessons; drop stale "
            "material and aim for at most 1,200 characters. Nothing written "
            "here executes, so intended actions must still use typed fields. "
            "Omitting this field does not preserve last turn's notes — it "
            "silently resets your working memory to the bootstrap line, with no "
            "diagnostic."
        ),
    )

    def prose_action_mismatches(self) -> list[ProseActionMismatch]:
        """Prose claiming an action this payload has no typed field for.

        Narration style is not a line stop: the plan applies and the caller
        records the mismatch, because a rejection here bought one full LLM
        repair round trip for a sentence that executes nothing. Enforcement
        lives in the post-hoc memo audit, not here.
        """
        # Retained notes may describe prior or future actions that are not
        # intended to execute in this cadence, so journal is excluded.
        text = f"{self.rationale}\n{self.memo_summary}"
        rules = next(
            (
                _ACTION_FIELD_RULES[model.__name__]
                for model in type(self).__mro__
                if model.__name__ in _ACTION_FIELD_RULES
            ),
            (),
        )
        found: list[ProseActionMismatch] = []
        for pattern, fields, action_name in rules:
            if any(
                _has_action_value(getattr(self, field_name, None))
                for field_name in fields
            ):
                continue
            for match in pattern.finditer(text):
                # A deferral qualifies only the concrete phrase containing it.
                # It must not suppress a later, unconditional promise of the
                # same action class elsewhere in the rationale or memo.
                if _match_is_noncommittal(text, match):
                    continue
                joined = " or ".join(fields)
                claimed = " ".join(match.group(0).split())
                repair_hint = _ACTION_REPAIR_HINTS.get(action_name)
                found.append(
                    ProseActionMismatch(
                        action=action_name,
                        fields=fields,
                        claimed=claimed,
                        message=(
                            f"prose commits to {action_name}, but {joined} has "
                            f"no executable action; matched prose: {claimed!r}"
                        ),
                        remediation=(
                            "Populate the typed field or explicitly "
                            "defer/decline the action"
                            + (f". {repair_hint}" if repair_hint else "")
                        ),
                    )
                )
                break
        return found
