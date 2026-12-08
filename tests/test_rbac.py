"""4F: RBAC and segregation of duties (no self-approval, authority, legal independence)."""

import json

import pytest

from src import rbac
from src.rbac import AuthorizationError, Directory, User

VP, CFO, DDA, AE = "VP Finance", "CFO / Executive Approver", "Deal Desk Analyst", "AE"
AUTO = "SYSTEM_AUTO_APPROVE"


@pytest.fixture
def d(directory):
    return directory


# ---- no self-approval

def test_submitter_cannot_approve_own_deal_even_as_cfo(d):
    with pytest.raises(AuthorizationError, match="self-approval"):
        rbac.check_financial_approval(d, "cfo.demo.01", CFO, submitter_id="cfo.demo.01")


def test_submitter_cannot_approve_own_deal_at_own_tier(d):
    with pytest.raises(AuthorizationError, match="self-approval"):
        rbac.check_financial_approval(d, "ae.demo.01", AE, submitter_id="ae.demo.01")


# ---- authority ladder

def test_aes_cannot_grant_vp_tier(d):
    with pytest.raises(AuthorizationError, match="insufficient authority"):
        rbac.check_financial_approval(d, "ae.demo.02", VP, submitter_id="ae.demo.01")


def test_vp_cannot_grant_cfo_tier(d):
    with pytest.raises(AuthorizationError, match="insufficient authority"):
        rbac.check_financial_approval(d, "vpf.demo.01", CFO, submitter_id="ae.demo.01")


def test_higher_authority_may_approve_lower_tier(d):
    rbac.check_financial_approval(d, "cfo.demo.01", VP, submitter_id="ae.demo.01")
    rbac.check_financial_approval(d, "vpf.demo.01", DDA, submitter_id="ae.demo.01")
    rbac.check_financial_approval(d, "dda.demo.01", AE, submitter_id="ae.demo.01")


def test_unknown_user_is_refused(d):
    with pytest.raises(AuthorizationError, match="unknown user"):
        rbac.check_financial_approval(d, "nobody", AE, submitter_id="ae.demo.01")


def test_inactive_user_is_refused():
    inactive = Directory([User("vpf", ("VP Finance",), False)], {"VP Finance": 3})
    with pytest.raises(AuthorizationError, match="inactive"):
        rbac.check_financial_approval(inactive, "vpf", VP, submitter_id="ae.demo.01")


# ---- system tier

def test_system_actor_grants_only_auto_tier(d):
    rbac.check_financial_approval(d, "system", AUTO, submitter_id="ae.demo.02")
    with pytest.raises(AuthorizationError, match="system actor cannot grant"):
        rbac.check_financial_approval(d, "system", AE, submitter_id="ae.demo.02")


def test_human_cannot_grant_auto_tier(d):
    with pytest.raises(AuthorizationError, match="only be granted by the system"):
        rbac.check_financial_approval(d, "cfo.demo.01", AUTO, submitter_id="ae.demo.01")


# ---- legal track

def test_legal_counsel_cannot_grant_financial_approval(d):
    # legal.demo.01 holds no financial role at all
    with pytest.raises(AuthorizationError, match="insufficient authority"):
        rbac.check_financial_approval(d, "legal.demo.01", AE, submitter_id="ae.demo.01")


def test_only_legal_counsel_can_review_legal(d):
    with pytest.raises(AuthorizationError, match="Legal Counsel"):
        rbac.check_legal_review(d, "vpf.demo.01", submitter_id="ae.demo.01")
    rbac.check_legal_review(d, "legal.demo.01", submitter_id="ae.demo.01")


def test_legal_reviewer_must_differ_from_submitter(d):
    with pytest.raises(AuthorizationError, match="must differ from submitter"):
        rbac.check_legal_review(d, "legal.demo.01", submitter_id="legal.demo.01")


def test_financial_approver_cannot_also_be_legal_reviewer(d):
    with pytest.raises(AuthorizationError, match="cannot also approve financially"):
        rbac.check_financial_approval(d, "vpf.demo.01", VP, submitter_id="ae.demo.01",
                                      other_track_approver="vpf.demo.01")


def test_legal_reviewer_cannot_also_be_financial_approver(d):
    with pytest.raises(AuthorizationError, match="cannot also review legal"):
        rbac.check_legal_review(d, "legal.demo.01", submitter_id="ae.demo.01",
                                other_track_approver="legal.demo.01")


# ---- who may change terms

def test_only_submitter_or_analyst_may_change_terms(d):
    rbac.check_can_change_terms(d, "ae.demo.01", submitter_id="ae.demo.01")
    rbac.check_can_change_terms(d, "dda.demo.01", submitter_id="ae.demo.01")
    with pytest.raises(AuthorizationError):
        rbac.check_can_change_terms(d, "ae.demo.02", submitter_id="ae.demo.01")
    with pytest.raises(AuthorizationError):
        rbac.check_can_change_terms(d, "vpf.demo.01", submitter_id="ae.demo.01")


def test_directory_loads_from_repo_file(tmp_path):
    path = tmp_path / "dir.json"
    path.write_text(json.dumps({
        "users": [{"id": "a", "roles": ["AE"]}],
        "role_rank": {"AE": 1},
    }), encoding="utf-8")
    d = Directory.load(path)
    assert d.get("a").active is True
