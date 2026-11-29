"""P2 Track C, item 7 support: the owner-only knowledge seed import with scope, source, version and a leak check (HQ track 0007)."""
import pytest

from app.hq import knowledge_import
from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, code, ok, seed, session_for


def _rec(key="zatca-vat-rate", version=1, scope="global", tenant=None, body="The standard VAT rate in Saudi Arabia is 15%.", **kw):
    r = {"seed_key": key, "version": version, "scope_kind": scope, "domain": "tax.vat", "title": "VAT rate", "body": body,
         "source": "zatca.gov.sa (2026-11)", "confidence": "high", "sensitivity": "public", **kw}
    if tenant:
        r["tenant_id"] = tenant
    return r


def _import(hq, records, label="seed v1"):
    return hq.owner(f"{P}/knowledge/import", {"label": label, "records": records})


def test_owner_imports_global_and_tenant_records_idempotently_with_versions(hq, owner_sql):
    seed(hq)
    r = ok(_import(hq, [_rec(), _rec("alpha-chart-of-accounts", scope="tenant", tenant="alpha", body="Alpha uses account 1100 for cash.",
                                     title="Chart of accounts")]))
    assert (r["inserted"], r["unchanged"], r["retired"]) == (2, 0, 0)
    again = ok(_import(hq, [_rec()]))                                          # same key, version and content: unchanged
    assert (again["inserted"], again["unchanged"]) == (0, 1)
    assert code(_import(hq, [_rec(body="The VAT rate is 5%.")])) == "knowledge_version_conflict"
    v2 = ok(_import(hq, [_rec(version=2, body="The standard VAT rate in Saudi Arabia is 15% (since 2020-07-01).")]))
    assert (v2["inserted"], v2["retired"]) == (1, 1)
    assert code(_import(hq, [_rec(version=1, body="x" * 10)])) in ("knowledge_version_conflict", "knowledge_version_stale")
    rows = owner_sql.execute("SELECT seed_key, version, status, scope_kind, tenant_id, approved_by ~ '^owner' FROM hq.knowledge_records"
                             " ORDER BY seed_key, version").fetchall()
    assert rows == [("alpha-chart-of-accounts", 1, "approved", "tenant", "alpha", True),
                    ("zatca-vat-rate", 1, "retired", "global", None, True), ("zatca-vat-rate", 2, "approved", "global", None, True)]
    assert owner_sql.execute("SELECT count(*), sum(inserted) FROM hq.knowledge_imports").fetchone() == (3, 3)
    # what agents see: the current global version, and tenant records only in their bound tenant
    found = ok(hq.agent("mizan", f"{P}/knowledge/search", {"query": "VAT", "session_key": session_for(hq, "mizan", "alpha")}))
    assert [(x["title"], x["version"]) for x in found["records"]] == [("VAT rate", 2)]
    found = ok(hq.agent("rawaj", f"{P}/knowledge/search", {"query": "account 1100", "session_key": session_for(hq, "rawaj", "beta")}))
    assert found["records"] == []


@pytest.mark.parametrize("body,kind", [
    ("Customer Alpha pays late.", "tenant_identifier"),                       # tenant id as a token
    ("Tenant beta's numbers.", "tenant_identifier"),
    ("TRN 300000000000003 must appear on invoices.", "vat_trn_sa"),
    ("Pay to SA03 8000 0000 6080 1016 7519.", "iban_sa"),
    ("Call 0551234567 for help.", "mobile_sa"),
    ("Iqama 2123456789 renewal.", "national_id_sa"),
])
def test_global_records_with_tenant_identifiers_are_refused(hq, owner_sql, body, kind):
    seed(hq)
    r = _import(hq, [_rec(key="ok-one"), _rec(key="bad-one", body=body)])
    assert r.status_code == 422 and code(r) == "knowledge_leak_detected"
    f = r.json()["detail"]["findings"]
    assert {(x["index"], x["kind"]) for x in f} >= {(1, kind)} and all(x["index"] == 1 for x in f)
    assert body not in r.text                                                   # the matched value is never echoed
    assert owner_sql.execute("SELECT count(*) FROM hq.knowledge_records").fetchone()[0] == 0     # all or nothing


def test_markers_canaries_and_other_tenants(hq, owner_sql):
    seed(hq)
    ok(hq.owner(f"{P}/knowledge/leak-markers", {"kind": "canary", "value": "BASHT-CANARY-7f3a91"}))
    ok(hq.owner(f"{P}/knowledge/leak-markers", {"tenant_id": "beta", "kind": "identifier", "value": "CR 1010123456"}))
    assert code(hq.agent("main", f"{P}/knowledge/leak-markers", {"kind": "canary", "value": "abcd1234"})) == "owner_only"
    for body in ("leak basht canary 7f3a91 here", "B-A-S-H-T-C-A-N-A-R-Y-7F3A91"):
        r = _import(hq, [_rec(scope="tenant", tenant="alpha", body=body)])       # a canary is refused in ANY record
        assert code(r) == "knowledge_leak_detected" and r.json()["detail"]["findings"][0]["kind"] == "canary", body
    r = _import(hq, [_rec(scope="tenant", tenant="alpha", body="Their CR 1010123456 is beta's.")])   # another tenant's identifier
    assert {x.get("tenant_id") for x in r.json()["detail"]["findings"]} == {"beta"}
    assert ok(_import(hq, [_rec(scope="tenant", tenant="beta", body="Our CR 1010123456; VAT 300000000000003.")]))["inserted"] == 1
    assert owner_sql.execute("SELECT count(*) FROM hq.knowledge_records").fetchone()[0] == 1


def test_import_is_owner_only_and_validated(hq):
    seed(hq)
    for who in ("main", "miyar", "mizan"):
        assert code(hq.agent(who, f"{P}/knowledge/import", {"label": "x", "records": [_rec()]}, auto_session=False)) == "owner_only"
    assert code(hq.broker("main", f"{P}/knowledge/import", {"label": "x", "records": [_rec()]})) == "broker_route_forbidden"
    assert code(_import(hq, [_rec(scope="global", tenant="alpha")])) == "scope_kind_tenant_mismatch"
    assert code(_import(hq, [_rec(scope="tenant", tenant="nope")])) == "unknown_tenant"
    assert code(_import(hq, [_rec(), _rec()])) == "knowledge_import_duplicate_key"
    assert _import(hq, []).status_code == 422


def test_leak_check_is_a_pure_function():
    tenants = [{"tenant_id": "alnoor", "display_name": "شركة النور"}]
    assert knowledge_import.leak_findings([_rec(body="نصيحة عامة عن الضريبة")], tenants, []) == []
    f = knowledge_import.leak_findings([_rec(body="عميل شركة  النور يدفع متأخرًا")], tenants, [])
    assert f == [{"index": 0, "field": "body", "kind": "tenant_identifier", "tenant_id": "alnoor"}]
    assert knowledge_import.leak_findings([_rec(body="alnoorish is a word")], tenants, []) == []   # token, not substring


@pytest.mark.parametrize("body,kind", [("call 055 123 4567", "mobile_sa"), ("+966-55-123-4567", "mobile_sa"),
                                       ("٠٥٥١٢٣٤٥٦٧", "mobile_sa"), ("05\u200b51234567", "mobile_sa"),
                                       ("هوية ١٠١٢٣٤٥٦٧٨", "national_id_sa")])
def test_leak_check_formatted_and_arabic_digits(body, kind):
    """P2-R M5: separators, Arabic-Indic digits and zero-width characters do not hide a mobile / national id."""
    assert [f["kind"] for f in knowledge_import.leak_findings([_rec(body=body)], [], [])] == [kind]


def test_leak_check_arabic_spelling_variants_and_tenant_records():
    tenants = [{"tenant_id": "alamal", "display_name": "شركة الأمل للتجارة"}, {"tenant_id": "beta", "display_name": "مؤسسة النور"}]
    for body in ("عميل شركة الامل للتجاره", "شركة الأمـــل للتجارة", "شركة الأَمَل للتجارة"):
        assert [f["kind"] for f in knowledge_import.leak_findings([_rec(body=body)], tenants, [])] == ["tenant_identifier"], body
    own = _rec(scope="tenant", tenant="beta", body="هوية المفوض 1012345678")       # personal ids are blocked in tenant records too
    assert [f["kind"] for f in knowledge_import.leak_findings([own], tenants, [])] == ["national_id_sa"]
    vat = _rec(scope="tenant", tenant="beta", body="Beta VAT TRN 300000000000003")   # the tenant's own company VAT number is allowed
    assert knowledge_import.leak_findings([vat], tenants, []) == []
    assert knowledge_import.leak_findings([_rec(body="Due 2026-11-30, amount 1,150.00 SAR")], tenants, []) == []
