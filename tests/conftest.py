"""Shared fixtures. Every test works on a copy of data/ and config/ in tmp_path, so no test mutates the repo."""

import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from src import commercial_engine as ce
from src import rbac, state_store
from src.concession_engine import DealTerms
from src.term_reconciliation import MockExtractor, load_crm_rows

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def workspace(tmp_path):
    for name in ("data", "config"):
        shutil.copytree(REPO / name, tmp_path / name)
    (tmp_path / "output").mkdir()
    return tmp_path


@pytest.fixture
def config():
    return ce.load_config(REPO / "config")


@pytest.fixture
def directory():
    return rbac.Directory.load(REPO / "data" / "org_directory.json")


@pytest.fixture
def service_factory(workspace, config, directory):
    """Returns a function that opens a fresh DealService on a fresh DB inside the workspace."""
    conns = []

    def make(db_name="test.db"):
        conn = state_store.connect(str(workspace / "output" / db_name))
        conns.append(conn)
        crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
        return ce.DealService(conn, config, directory, MockExtractor(), workspace / "data", crm)

    yield make
    for conn in conns:
        conn.close()


@pytest.fixture
def make_terms():
    """Build DealTerms directly, for boundary tests that do not need documents."""

    def build(list_value="100000", headline="0", delivery="0", commission="0",
              fractions=None, term=12, deal_id="DEAL-T-000", payment_terms="Net-30"):
        fracs = tuple(Decimal(f) for f in fractions) if fractions else tuple(Decimal(1) for _ in range(term))
        return DealTerms(
            deal_id=deal_id,
            term_months=term,
            list_value=Decimal(list_value),
            headline_discount_pct=Decimal(headline),
            paid_month_fractions=fracs,
            partner_commission_pct=Decimal(commission),
            direct_delivery_cost=Decimal(delivery),
            payment_terms=payment_terms,
        )

    return build


@pytest.fixture
def routing_of(config):
    def route_terms(terms, legal_clauses=()):
        return ce.evaluate(terms, list(legal_clauses), [], config).routing

    return route_terms
