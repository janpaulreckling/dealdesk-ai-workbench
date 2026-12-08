"""Role-based access and segregation-of-duties (SoD) checks.

Rules (config/commercial_rules.json, playbook §4.2):
  * Nobody approves their own deal (submitter != approver).
  * The legal reviewer differs from the submitter; the financial approver differs from the legal reviewer.
  * A human approver's financial rank must be >= the required tier rank.
  * SYSTEM_AUTO_APPROVE is only valid for the SYSTEM_AUTO_APPROVE tier and only for the system actor.
  * Legal Counsel cannot grant financial approval and vice versa.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional

SYSTEM_TIER = "SYSTEM_AUTO_APPROVE"
LEGAL_ROLE = "Legal Counsel"
ANALYST_ROLE = "Deal Desk Analyst"


class AuthorizationError(PermissionError):
    """An action was refused by RBAC or segregation of duties."""


@dataclass(frozen=True)
class User:
    user_id: str
    roles: tuple
    active: bool


class Directory:
    def __init__(self, users: List[User], role_rank: Dict[str, int]):
        self._users = {u.user_id: u for u in users}
        self._rank = dict(role_rank)

    @classmethod
    def load(cls, path: Path) -> "Directory":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        users = [
            User(u["id"], tuple(u["roles"]), bool(u.get("active", True)))
            for u in data["users"]
        ]
        return cls(users, data["role_rank"])

    def get(self, user_id: str) -> User:
        user = self._users.get(user_id)
        if user is None:
            raise AuthorizationError(f"unknown user '{user_id}'")
        if not user.active:
            raise AuthorizationError(f"user '{user_id}' is inactive")
        return user

    def financial_rank(self, user: User) -> int:
        """Highest financial rank of a user's human roles (system and legal roles excluded)."""
        ranks = [self._rank[r] for r in user.roles if self._rank.get(r, 0) > 0]
        return max(ranks, default=-1)

    def rank_of_tier(self, tier: str) -> int:
        if tier not in self._rank:
            raise AuthorizationError(f"unknown tier '{tier}'")
        return self._rank[tier]


AMENDER_MSG = "segregation of duties: a user who amended this version cannot approve it"


def check_financial_approval(
    directory: Directory,
    actor_id: str,
    required_tier: str,
    submitter_id: str,
    other_track_approver: Optional[str] = None,
    version_amenders: Iterable[str] = (),
) -> None:
    user = directory.get(actor_id)

    if actor_id == submitter_id:
        raise AuthorizationError("self-approval refused (segregation of duties: submitter)")
    if actor_id in set(version_amenders):
        raise AuthorizationError(AMENDER_MSG)
    if other_track_approver is not None and actor_id == other_track_approver:
        raise AuthorizationError("segregation of duties: legal reviewer cannot also approve financially")

    if required_tier == SYSTEM_TIER:
        if SYSTEM_TIER in user.roles:
            return
        raise AuthorizationError("SYSTEM_AUTO_APPROVE tier can only be granted by the system actor")

    if SYSTEM_TIER in user.roles:
        raise AuthorizationError("system actor cannot grant human-approval tiers")
    if directory.financial_rank(user) < directory.rank_of_tier(required_tier):
        raise AuthorizationError(
            f"insufficient authority: '{actor_id}' cannot grant tier '{required_tier}'"
        )


def check_legal_review(
    directory: Directory,
    actor_id: str,
    submitter_id: str,
    other_track_approver: Optional[str] = None,
    version_amenders: Iterable[str] = (),
) -> None:
    user = directory.get(actor_id)
    if LEGAL_ROLE not in user.roles:
        raise AuthorizationError(f"'{actor_id}' does not hold the Legal Counsel role")
    if actor_id == submitter_id:
        raise AuthorizationError("segregation of duties: legal reviewer must differ from submitter")
    if actor_id in set(version_amenders):
        raise AuthorizationError(AMENDER_MSG)
    if other_track_approver is not None and actor_id == other_track_approver:
        raise AuthorizationError("segregation of duties: financial approver cannot also review legal")


def check_can_change_terms(directory: Directory, actor_id: str, submitter_id: str) -> None:
    user = directory.get(actor_id)
    if actor_id == submitter_id or ANALYST_ROLE in user.roles:
        return
    raise AuthorizationError(f"'{actor_id}' may not change terms of this deal")
