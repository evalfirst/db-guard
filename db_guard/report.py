"""Verdict envelopes shared by every command."""

from __future__ import annotations

from dataclasses import dataclass

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_BLOCKED = 2


@dataclass(frozen=True)
class Missing:
    """One reason the gate cannot produce a pass/fail verdict."""

    code: str
    detail: str
    user_action: str
    # True only for defects in the payload the agent itself supplied.
    agent_fixable: bool = False

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "detail": self.detail,
            "user_action": self.user_action,
            "agent_fixable": self.agent_fixable,
        }


class Blocked(Exception):
    def __init__(self, items: list[Missing] | Missing):
        self.items = [items] if isinstance(items, Missing) else list(items)
        super().__init__("; ".join(i.code for i in self.items))


def blocked_report(items: list[Missing]) -> dict:
    all_input = all(i.agent_fixable for i in items)
    return {
        "verdict": "blocked",
        "reason": "invalid_input" if all_input else "missing_prerequisites",
        "missing": [i.as_dict() for i in items],
    }


RUNTIME_UNAVAILABLE = Missing(
    code="POSTGRES_RUNTIME_UNAVAILABLE",
    detail="Docker is not installed or the Docker daemon is not running.",
    user_action=(
        "Install Docker and start the Docker daemon (for example Docker Desktop) "
        "so db-guard can run exact EXPLAIN plans on its PostgreSQL 18 engine."
    ),
)
