from datetime import date
from decimal import Decimal

import pytest

from app.bc_entities import missing_required, parse_entity_sets, parse_overrides, resolve
from app.bc_url import ConfigError, private_ip_host, resolve_api_root, scheme_allowed
from app.checkpoint import advance_checkpoint
from app.feeds import FeedClosed, MonoClient, StatementFileDrop
from app.masking import mask_account_number
from app.mismatch import FeedRef, RegisterAccount, classify_mismatches
from app.money import PrecisionError, fit_money, money_text, parse_json_exact
from app.queries import (
    REGISTER_SQL,
    _normalize_account_type,
    exception_counts,
    filter_register_rows,
    register_overview,
)
from app.redact import redact
from app.sync_service import month_slices
from app.trial_balance import merge_trial_balance
from app.web import health_body


def test_json_numbers_stay_exact():
    payload = parse_json_exact('{"amount": 10.10, "count": 9007199254740993}')
    assert payload["amount"] == Decimal("10.10")
    assert payload["count"] == 9007199254740993
    assert fit_money(payload["amount"]) == Decimal("10.10")


def test_over_precise_amount_is_rejected():
    with pytest.raises(PrecisionError):
        fit_money(Decimal("1.123456789"))


def test_missing_money_is_not_zero():
    assert money_text(None) == "Missing"
    assert money_text(Decimal("0")) == "0.00"


def test_mask_keeps_first_and_last_two():
    assert mask_account_number("0123456789") == "01••••••89"
    assert mask_account_number("123") == "•••"
    assert mask_account_number("  ") is None
    assert mask_account_number(None) is None


def test_checkpoint_overlap():
    first = advance_checkpoint({}, [4, 5], 3)
    assert first == {"previousRowVersion": "3", "rowVersion": "5"}
    second = advance_checkpoint(first, [6], None)
    assert second == {"previousRowVersion": "5", "rowVersion": "6"}


def test_month_slices_cover_the_range():
    slices = list(month_slices(date(2026, 1, 15), date(2026, 3, 2)))
    assert slices == [
        (date(2026, 1, 15), date(2026, 1, 31)),
        (date(2026, 2, 1), date(2026, 2, 28)),
        (date(2026, 3, 1), date(2026, 3, 2)),
    ]


def test_sample_and_odata_urls_are_refused():
    with pytest.raises(ConfigError):
        resolve_api_root("http://10.250.50.9:7148/BC230/api/vgg/integration/v1.0")
    with pytest.raises(ConfigError):
        resolve_api_root("https://bc.example.test/BC230/ODataV4")
    with pytest.raises(ConfigError):
        resolve_api_root("https://bc-host.example.local:7048/BC230")
    assert resolve_api_root("https://bc.example.test/BC230") == "https://bc.example.test/BC230/api/vgg/finance/v1.0"
    assert (
        resolve_api_root("https://10.250.50.9:7149/BC230", "/api/vgg/integration/v1.0")
        == "https://10.250.50.9:7149/BC230/api/vgg/integration/v1.0"
    )
    assert private_ip_host("10.250.50.9")
    assert not private_ip_host("bc.example.test")
    assert not scheme_allowed("http://10.250.50.9:8048/BCTEST", False)
    assert scheme_allowed("http://10.250.50.9:8048/BCTEST", True)
    assert (
        resolve_api_root("http://10.250.50.9:8048/BCTEST", "/api/vgg/integration/v1.0", True)
        == "http://10.250.50.9:8048/BCTEST/api/vgg/integration/v1.0"
    )
    with pytest.raises(ConfigError):
        resolve_api_root("http://bc.example.test/BCTEST", allow_private_http=True)


def test_entity_set_names_match_exact_or_one_variant():
    published = parse_entity_sets(
        '<EntitySet Name="GLAccount"/><EntitySet Name="BankAccount"/><EntitySet Name="glEntries"/>'
        '<EntitySet Name="generalLedgerSetups"/>'
    )
    matches = resolve(published)
    by_logical = {item.logical: item for item in matches}
    assert by_logical["glAccounts"].remote == "GLAccount"
    assert by_logical["bankAccounts"].remote == "BankAccount"
    assert by_logical["glEntries"].how == "exact"
    assert by_logical["generalLedgerSetups"].how == "exact"
    assert missing_required(matches) == []
    bctest = resolve(
        parse_entity_sets(
            '<EntitySet Name="accounts"/><EntitySet Name="bankAccounts"/>'
            '<EntitySet Name="generalLedgerEntries"/><EntitySet Name="bankLedgerEntry"/>'
        ),
        parse_overrides(
            "glAccounts=accounts, glEntries=generalLedgerEntries, bankAccountLedgerEntries=bankLedgerEntry"
        ),
    )
    assert missing_required(bctest) == []
    overrides = parse_overrides("bankAccounts=BankAccount, glEntries=MissingThing")
    overridden = {item.logical: item for item in resolve(published, overrides)}
    assert overridden["bankAccounts"].how == "override"
    assert overridden["glEntries"].how == "missing"


def test_merge_does_not_invent_zero():
    rows = merge_trial_balance(
        {"1000": {"name": "Cash", "amount": Decimal("10.00"), "count": 1}},
        {"2000": {"amount": Decimal("5.00"), "entry_count": 2}},
    )
    by_code = {row["code"]: row for row in rows}
    assert by_code["1000"]["bc_amount"] is None
    assert by_code["2000"]["local_amount"] is None
    assert by_code["1000"]["difference"] is None
    matched = merge_trial_balance(
        {"1000": {"amount": Decimal("0.00")}},
        {"1000": {"amount": Decimal("0.00")}},
    )
    assert matched[0]["difference"] == 0
    assert matched[0]["local_amount"] == 0


def test_three_mismatch_states_and_no_dormancy():
    tasks = classify_mismatches(
        [RegisterAccount(1, "bc-1", True, "NO_FEED"), RegisterAccount(2, "bc-2", False, "NO_FEED")],
        [],
    )
    assert [task.mismatch_code for task in tasks] == ["IN_BC_NO_FEED"]
    assert tasks[0].assignee_role == "CENTRAL_OPS"
    fed = classify_mismatches(
        [RegisterAccount(1, "bc-1", True, "STALE")],
        [FeedRef("mono-9", None, True)],
    )
    codes = {task.mismatch_code for task in fed}
    assert codes == {"LINKED_STALE", "FEED_WITHOUT_BC"}
    assert "DORMANT" not in codes


def test_feeds_do_not_return_balances():
    with pytest.raises(FeedClosed):
        MonoClient().pull_balances("account")
    with pytest.raises(FeedClosed):
        StatementFileDrop().accept("statement.csv", b"amount,0")


def test_register_query_joins_secret_for_sec03_masking_only():
    # SEC-03 needs the secret to remask first+last two; unmask is applied in Python, not in SQL.
    folded = REGISTER_SQL.lower()
    assert "bank_account_secret" in folded
    assert "full_account_number" in folded
    assert "iban" not in folded
    assert "raw_record" not in folded


def test_account_type_normalisation():
    assert _normalize_account_type("Current Account") == "Current"
    assert _normalize_account_type("savings") == "Savings"
    assert _normalize_account_type("USD domiciliary") == "Domiciliary"
    assert _normalize_account_type("Fixed Deposit") == "Fixed deposit"
    assert _normalize_account_type("") == "Other"


def test_register_filters_and_exception_buckets():
    rows = [
        {
            "bank_institution": "GTBank",
            "account_type": "Current",
            "lifecycle_status": "Open",
            "accountable_owner": None,
            "currency_code": "NGN",
            "route_status": "Awaiting route",
            "sync_status": "Partial",
            "governance_status": "Ungoverned",
            "exception_bucket": "ungoverned",
            "bank_name": "Ops",
            "account_display": "01••••••89",
            "account_number_masked": "01••••••89",
            "entity_name": "Advancly",
            "bc_account_id": "B1",
        },
        {
            "bank_institution": "Access Bank",
            "account_type": "Savings",
            "lifecycle_status": "Open",
            "accountable_owner": "Ada",
            "currency_code": "USD",
            "route_status": "Linked",
            "sync_status": "Synced",
            "governance_status": "Governed",
            "exception_bucket": None,
            "bank_name": "USD Receipts",
            "account_display": "30••••••72",
            "account_number_masked": "30••••••72",
            "entity_name": "Advancly",
            "bc_account_id": "B2",
        },
    ]
    assert len(filter_register_rows(rows, owner="(ungoverned)")) == 1
    assert len(filter_register_rows(rows, bank="Access Bank")) == 1
    assert len(filter_register_rows(rows, q="30••")) == 1
    assert len(filter_register_rows(rows, status="Active")) == 2
    assert len(filter_register_rows(rows, sync="Awaiting data route")) == 1
    overview = register_overview(rows)
    assert overview["total"] == 2
    assert overview["active"] == 2
    assert overview["closed"] == 0
    counts = exception_counts(rows, [{"mismatch_code": "FEED_WITHOUT_BC"}])
    assert counts["ungoverned"] == 1
    assert counts["unknown"] == 1
    assert counts["unlinked"] == 1


def test_redact_and_health_do_not_carry_a_secret():
    secret = "super-secret-key"
    assert secret not in redact(f"HTTP 401 {secret}", [secret])
    body = health_body("up", "not_configured")
    assert secret not in str(body)
    assert set(body) == {"service", "database", "business_central", "sql_pack"}
