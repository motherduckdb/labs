"""Shared immutable models for deterministic plan preflight."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


Severity = str


@dataclass(frozen=True)
class PreflightDiagnostic:
    """One deterministic contradiction or planning warning."""

    code: str
    role: str
    severity: Severity
    subject: str
    message: str
    evidence: Mapping[str, Any] = field(default_factory=dict)
    remediation: str = ""

    @property
    def material(self) -> bool:
        return self.severity == "material"

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "role": self.role,
            "severity": self.severity,
            "subject": self.subject,
            "message": self.message,
            "evidence": dict(self.evidence),
            "remediation": self.remediation,
        }


__all__ = ["PreflightDiagnostic", "Severity"]
