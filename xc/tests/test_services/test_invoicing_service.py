"""
开票/贷项通知单 & 记账服务测试（ODOO-W1-04）

覆盖 ``app/application/invoicing_service.py`` + ``app/services/accounting_services.py`` 新增 API：

- ``invoice()`` 生成平衡凭证 借应收账款(1122, partner) / 贷主营业务收入(6001)，
  ``reference_type='sale'``、``reference_id=order_id``。
- invoice status 独立计算（可先开票后发货）。
- ``credit_note()`` 经 ``reversed_of_id`` 生成反向凭证。
- 重复 ``invoice()`` 幂等，不重复生成。
- 复用通用平衡记账 API ``create_journal_entry``。

使用独立 SQLite / PostgreSQL 会话核验原始销售凭证。
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from sqlalchemy.orm import sessionmaker

from app.application import invoicing_service
from app.db.db_base import Base
from app.db.models import Customer, JournalEntry, Product, SalesOrder, SalesOrderItem
from app.services import accounting_services as svc
from app.utils.operational_errors import BOUNDARY_ERRORS
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@pytest.fixture(scope="function")
def db_session(admission_sessions):
    with admission_sessions() as scoped:
        engine = scoped.get_bind()
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False)() as db:
        yield db


@pytest.fixture(autouse=True)
def _override_get_db(monkeypatch, db_session):
    """把 accounting_services 与 invoicing_service 的 get_db 都覆盖为独立测试库会话。"""

    @contextmanager
    def _get_db():
        yield db_session

    monkeypatch.setattr(svc, "get_db", _get_db)
    monkeypatch.setattr(invoicing_service, "get_db", _get_db)
    yield


def _make_order(db_session, total: float = 1000.0) -> SalesOrder:
    """创建一张报价态（未发货、未开票）的销售订单。"""
    customer = Customer(customer_name="客户A")
    db_session.add(customer)
    db_session.commit()
    db_session.refresh(customer)

    product = Product(name="产品X", price=100.0, unit="个", is_active=1)
    db_session.add(product)
    db_session.commit()
    db_session.refresh(product)

    order = SalesOrder(
        order_no="SO-W104-0001",
        customer_id=customer.id,
        customer_name=customer.customer_name,
        state="quote",
        status="quote",
        invoice_status="not_invoiced",
        payment_state="unpaid",
        total_amount=total,
        paid_amount=0,
    )
    db_session.add(order)
    db_session.commit()
    db_session.refresh(order)

    item = SalesOrderItem(
        order_id=order.id,
        product_id=product.id,
        product_name=product.name,
        quantity=10,
        ordered_quantity=10,
        unit="个",
        unit_price=100.0,
        amount=total,
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(order)
    return order


def _sale_entries(db_session, order_id: int) -> list[JournalEntry]:
    return (
        db_session.query(JournalEntry)
        .filter(
            JournalEntry.reference_type == "sale",
            JournalEntry.reference_id == int(order_id),
        )
        .all()
    )


class TestInvoice:
    def test_invoice_creates_balanced_sale_entry(self, db_session):
        """开票生成 借应收(1122, partner) / 贷收入(6001) 平衡凭证。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)

        result = invoicing_service.invoice(order.id)
        assert result["success"] is True, result.get("message")

        entry = result["data"]
        assert entry["status"] == "posted"
        assert entry["reference_type"] == "sale"
        assert entry["reference_id"] == order.id
        assert entry["balanced"] is True
        lines = {l["account_code"]: l for l in entry["lines"]}
        assert lines["1122"]["debit"] == 1000.0
        assert lines["1122"]["credit"] == 0.0
        assert lines["1122"]["partner_id"] == order.customer_id
        assert lines["1122"]["partner_name"] == order.customer_name
        assert lines["6001"]["credit"] == 1000.0
        assert lines["6001"]["debit"] == 0.0

    def test_invoice_updates_invoice_status(self, db_session):
        """开票后订单 invoice_status 变为 invoiced。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)

        invoicing_service.invoice(order.id)

        reloaded = db_session.query(SalesOrder).filter(SalesOrder.id == order.id).first()
        assert reloaded.invoice_status == "invoiced"

    def test_invoice_status_independent_may_precede_delivery(self, db_session):
        """invoice status 独立：未发货（fulfillment 为空）也可开票。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)
        # 未发货：delivered_quantity 为 0
        item = order.items[0]
        assert item.delivered_quantity == 0

        result = invoicing_service.invoice(order.id)
        assert result["success"] is True, result.get("message")
        reloaded = db_session.query(SalesOrder).filter(SalesOrder.id == order.id).first()
        assert reloaded.invoice_status == "invoiced"
        assert reloaded.fulfillment_state() == "unfulfilled"

    def test_duplicate_invoice_is_idempotent(self, db_session):
        """重复开票幂等：不重复生成凭证。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)

        first = invoicing_service.invoice(order.id)
        assert first["success"] is True

        second = invoicing_service.invoice(order.id)
        assert second["success"] is True
        assert second.get("duplicate") is True
        assert second["entry_id"] == first["data"]["id"]

        entries = _sale_entries(db_session, order.id)
        assert len(entries) == 1

    def test_invoice_missing_order(self, db_session):
        """订单不存在返回失败。"""
        svc.seed_default_chart_of_accounts()
        result = invoicing_service.invoice(999999)
        assert result["success"] is False


class TestCreditNote:
    def test_credit_note_creates_reversing_entry(self, db_session):
        """贷项通知单经 reversed_of_id 关联原销售凭证，方向反转且平衡。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)
        inv = invoicing_service.invoice(order.id)
        invoice_id = inv["data"]["id"]

        result = invoicing_service.credit_note(order.id)
        assert result["success"] is True, result.get("message")

        cn = result["data"]
        assert cn["status"] == "posted"
        assert cn["reversed_of_id"] == invoice_id
        assert cn["is_credit_note"] == 1
        assert cn["balanced"] is True
        lines = {l["account_code"]: l for l in cn["lines"]}
        assert lines["1122"]["credit"] == 1000.0
        assert lines["1122"]["debit"] == 0.0
        assert lines["6001"]["debit"] == 1000.0
        assert lines["6001"]["credit"] == 0.0

    def test_credit_note_marks_original_reversed_and_status(self, db_session):
        """原凭证被标记已冲销，订单开票状态变为 credit_note。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)
        inv = invoicing_service.invoice(order.id)
        invoice_id = inv["data"]["id"]

        invoicing_service.credit_note(order.id)

        original = db_session.query(JournalEntry).filter(JournalEntry.id == invoice_id).first()
        assert original.reversed_at is not None
        reloaded = db_session.query(SalesOrder).filter(SalesOrder.id == order.id).first()
        assert reloaded.invoice_status == "credit_note"

    def test_credit_note_requires_invoice_first(self, db_session):
        """订单未开票时不能生成贷项通知单。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)

        result = invoicing_service.credit_note(order.id)
        assert result["success"] is False


class TestReusableBalancedApi:
    def test_create_sale_invoice_entry_reuses_balanced_api(self, db_session):
        """可复用 API 直接生成销售开票平衡凭证。"""
        svc.seed_default_chart_of_accounts()
        result = svc.create_sale_invoice_entry(
            7, partner_id=101, partner_name="客户A", amount=500.0
        )
        assert result["success"] is True, result.get("message")
        entry = result["data"]
        assert entry["reference_type"] == "sale"
        assert entry["reference_id"] == 7
        assert entry["balanced"] is True

    def test_create_credit_note_entry_links_via_reversed_of(self, db_session):
        """可复用 API 生成贷项通知单并经 reversed_of_id 关联。"""
        svc.seed_default_chart_of_accounts()
        original = svc.create_sale_invoice_entry(
            8, partner_id=102, partner_name="客户B", amount=300.0
        )
        assert original["success"] is True
        original_id = original["data"]["id"]

        result = svc.create_credit_note_entry(original_id, order_id=8)
        assert result["success"] is True, result.get("message")
        cn = result["data"]
        assert cn["reversed_of_id"] == original_id
        assert cn["balanced"] is True


class TestAtomicRollback:
    """失败注入：最终事务失败时整体回滚，不留任何半成品业务状态。"""

    def _install_failing_commit(self, monkeypatch, db_session):
        """让 get_db 变为『退出时提交』，并在提交时注入失败后回滚。"""

        @contextmanager
        def _failing_get_db():
            try:
                yield db_session
                db_session.commit()
            except BOUNDARY_ERRORS:
                db_session.rollback()
                raise

        monkeypatch.setattr(svc, "get_db", _failing_get_db)
        monkeypatch.setattr(invoicing_service, "get_db", _failing_get_db)

        def _boom(*args, **kwargs):
            db_session.rollback()
            raise RuntimeError("injected final transaction failure")

        monkeypatch.setattr(db_session, "commit", _boom)

    def test_invoice_rolls_back_entries_and_status_on_final_failure(self, db_session, monkeypatch):
        """开票最终事务失败 → 回滚：零新增凭证，订单开票状态不变。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)
        self._install_failing_commit(monkeypatch, db_session)

        with pytest.raises(RuntimeError):
            invoicing_service.invoice(order.id)

        assert db_session.query(JournalEntry).count() == 0
        reloaded = db_session.query(SalesOrder).filter(SalesOrder.id == order.id).first()
        assert reloaded.invoice_status == "not_invoiced"

    def test_credit_note_rolls_back_entries_and_original_on_final_failure(
        self, db_session, monkeypatch
    ):
        """贷项通知单最终事务失败 → 回滚：零新增凭证，原凭证未冲销，开票状态不变。"""
        svc.seed_default_chart_of_accounts()
        order = _make_order(db_session)
        inv = invoicing_service.invoice(order.id)
        assert inv["success"] is True
        invoice_id = inv["data"]["id"]
        db_session.commit()  # 固化基线发票，仅回滚后续失败事务

        self._install_failing_commit(monkeypatch, db_session)

        with pytest.raises(RuntimeError):
            invoicing_service.credit_note(order.id)

        assert db_session.query(JournalEntry).count() == 1
        original = db_session.query(JournalEntry).filter(JournalEntry.id == invoice_id).first()
        assert original.reversed_at is None
        reloaded = db_session.query(SalesOrder).filter(SalesOrder.id == order.id).first()
        assert reloaded.invoice_status == "invoiced"


@pytest.mark.parametrize("status", ["draft", "cancelled"])
def test_nonposted_sale_cannot_be_credited_or_reported_as_invoiced(db_session, status):
    svc.seed_default_chart_of_accounts()
    order = _make_order(db_session)
    original = svc.create_journal_entry(
        {
            "status": status,
            "reference_type": "sale",
            "reference_id": order.id,
            "lines": [
                {"account_code": "1122", "debit": 100},
                {"account_code": "6001", "credit": 100},
            ],
        },
        db=db_session,
    )
    assert original["success"] is True
    original_id = original["data"]["id"]
    order_id = order.id
    db_session.commit()

    assert invoicing_service.find_sale_invoice_entry(db_session, order_id) is None
    assert invoicing_service.credit_note(order_id)["success"] is False
    assert svc.create_credit_note_entry(original_id, db=db_session)["success"] is False
    assert invoicing_service.invoice(order_id)["success"] is False
    db_session.commit()
    db_session.expire_all()

    assert db_session.query(JournalEntry).count() == 1
    assert db_session.query(JournalEntry).filter(JournalEntry.status == "posted").count() == 0
    assert db_session.get(JournalEntry, original_id).reversed_at is None
    assert db_session.get(SalesOrder, order_id).invoice_status == "not_invoiced"


def test_credit_note_validation_failure_releases_original_claim(db_session, monkeypatch):
    svc.seed_default_chart_of_accounts()
    order = _make_order(db_session)
    original = invoicing_service.invoice(order.id)
    assert original["success"] is True
    original_id = original["data"]["id"]
    order_id = order.id
    db_session.commit()

    with monkeypatch.context() as patch:
        from app.domain.shared_services import accounting_services

        patch.setattr(
            accounting_services,
            "create_journal_entry",
            lambda *args, **kwargs: {"success": False, "message": "validation failed"},
        )
        assert invoicing_service.credit_note(order_id)["success"] is False

    db_session.commit()
    db_session.expire_all()
    assert db_session.query(JournalEntry).count() == 1
    assert db_session.get(JournalEntry, original_id).reversed_at is None
    assert db_session.get(SalesOrder, order_id).invoice_status == "invoiced"

    assert invoicing_service.credit_note(order_id)["success"] is True
    assert invoicing_service.credit_note(order_id)["success"] is False

@pytest.mark.parametrize(
    "changed",
    [
        {"amount": 999},
        {"partner_id": 999999},
        {"partner_name": "不同客户"},
        {"description": "不同凭证说明"},
    ],
)
def test_invoice_replay_rejects_conflicting_request(db_session, changed):
    svc.seed_default_chart_of_accounts()
    order = _make_order(db_session)
    order_id = order.id
    first = invoicing_service.invoice(order_id, description="原始凭证")
    assert first["success"] is True
    db_session.commit()

    conflict = invoicing_service.invoice(order_id, **changed)
    assert conflict["success"] is False
    assert conflict["error_code"] == "invoice_reconciliation_required"
    assert len(_sale_entries(db_session, order_id)) == 1

    same = invoicing_service.invoice(order_id, description="原始凭证")
    assert same["success"] is True
    assert same["duplicate"] is True
    assert same["entry_id"] == first["data"]["id"]


def test_invoice_replay_rejects_duplicate_original_postings(db_session):
    svc.seed_default_chart_of_accounts()
    order = _make_order(db_session)
    order_id = order.id
    assert invoicing_service.invoice(order_id)["success"] is True
    # Simulate a historical concurrent duplicate in the authoritative ledger.
    duplicate = svc.create_sale_invoice_entry(
        order_id,
        partner_id=order.customer_id,
        partner_name=order.customer_name,
        amount=order.total_amount,
        db=db_session,
    )
    assert duplicate["success"] is True
    db_session.commit()

    result = invoicing_service.invoice(order_id)
    assert result["success"] is False
    assert result["error_code"] == "invoice_reconciliation_required"
    assert len(_sale_entries(db_session, order_id)) == 2


def test_concurrent_invoice_replays_one_committed_posting(db_session, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.infrastructure.tenant_scope import tenant_scope

    make_session = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    with make_session() as db, tenant_scope(1):
        @contextmanager
        def seed_db():
            yield db

        with monkeypatch.context() as patch:
            patch.setattr(svc, "get_db", seed_db)
            svc.seed_default_chart_of_accounts()
        order_id = _make_order(db).id
        db.commit()

    start = Barrier(2, timeout=10)

    def post():
        with make_session() as db, tenant_scope(1):
            start.wait()
            result = invoicing_service.invoice(order_id, db=db)
            db.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(post) for _ in range(2)]
        results = [future.result(timeout=20) for future in futures]

    assert all(result["success"] for result in results), results
    assert sum(bool(result.get("duplicate")) for result in results) == 1
    with make_session() as db, tenant_scope(1):
        assert len(_sale_entries(db, order_id)) == 1
        assert db.get(SalesOrder, order_id).invoice_status == "invoiced"


@pytest.fixture
def invoice_tenant():
    from app.infrastructure.tenant_scope import tenant_scope

    with tenant_scope(1):
        yield


@pytest.mark.parametrize(
    "history",
    ["missing_credit", "wrong_lines", "other_tenant", "credit_note", "invoiced", "invoiced_partial"],
)
def test_invoice_blocks_inconsistent_historical_reversal(db_session, invoice_tenant, history):
    svc.seed_default_chart_of_accounts()
    order = _make_order(db_session)
    order_id = order.id
    if history in {"credit_note", "invoiced", "invoiced_partial"}:
        order.invoice_status = history
    else:
        sale = invoicing_service.invoice(order_id)
        assert sale["success"]
        credit = invoicing_service.credit_note(order_id)
        assert credit["success"]
        reversal = db_session.get(JournalEntry, credit["data"]["id"])
        if history == "missing_credit":
            db_session.delete(reversal)
        elif history == "wrong_lines":
            reversal.lines[0].debit, reversal.lines[0].credit = (
                reversal.lines[0].credit,
                reversal.lines[0].debit,
            )
        else:
            reversal.tenant_id = 2
    db_session.commit()
    prior_status = db_session.get(SalesOrder, order_id).invoice_status
    before = [(row.id, row.reversed_at) for row in _sale_entries(db_session, order_id)]
    for _ in range(2):
        result = invoicing_service.invoice(order_id, db=db_session)
        assert result.get("error_code") == "invoice_reconciliation_required", result
        assert result["success"] is False
        db_session.commit()
        assert [(row.id, row.reversed_at) for row in _sale_entries(db_session, order_id)] == before
        assert db_session.get(SalesOrder, order_id).invoice_status == prior_status


@pytest.mark.parametrize("reversal_type", ["credit-note", "reversal"])
def test_invoice_reposts_once_after_a_complete_historical_pair(db_session, invoice_tenant, reversal_type):
    svc.seed_default_chart_of_accounts()
    order_id = _make_order(db_session).id
    original = invoicing_service.invoice(order_id)
    assert original["success"]
    first_id = original["data"]["id"]
    db_session.commit()  # The independent reversal reads a previously committed posting.
    if reversal_type == "credit-note":
        reversal = invoicing_service.credit_note(order_id)
    else:
        reversal = svc.journal_entry_reverse(first_id)
    assert reversal["success"]
    db_session.commit()
    reversed_at = db_session.get(JournalEntry, first_id).reversed_at
    assert reversed_at is not None

    replacement = invoicing_service.invoice(order_id, db=db_session)
    assert replacement["success"] and not replacement.get("duplicate")
    replacement_id = replacement["data"]["id"]
    assert replacement_id != first_id
    db_session.commit()
    replay = invoicing_service.invoice(order_id, db=db_session)
    assert replay["duplicate"] and replay["entry_id"] == replacement_id
    assert len(_sale_entries(db_session, order_id)) == 2
    assert db_session.get(JournalEntry, first_id).reversed_at == reversed_at
    assert db_session.get(JournalEntry, reversal["data"]["id"]).reversed_of_id == first_id


def test_cancelled_order_rejects_first_invoice_without_posting(db_session, invoice_tenant):
    from app.application.sales_lifecycle_service import SalesLifecycleService

    svc.seed_default_chart_of_accounts()
    order_id = _make_order(db_session).id
    SalesLifecycleService(db_session, tenant_id=1).cancel(order_id)
    db_session.commit()
    result = invoicing_service.invoice(order_id, db=db_session)
    assert result["success"] is False
    assert result["error_code"] == "invoice_order_cancelled"
    db_session.commit()
    db_session.expire_all()
    order = db_session.get(SalesOrder, order_id)
    assert order.state == "cancel"
    assert order.invoice_status == "not_invoiced"
    assert _sale_entries(db_session, order_id) == []


def test_cancelled_historical_invoice_is_not_successful_replay_or_verified(
    db_session, invoice_tenant
):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.verification_transactions import _accounting

    svc.seed_default_chart_of_accounts()
    order_id = _make_order(db_session).id
    original = invoicing_service.invoice(order_id, db=db_session)
    assert original["success"]
    db_session.commit()
    order = db_session.get(SalesOrder, order_id)
    step = SimpleNamespace(action="invoice")
    assert _accounting(db_session, 1, order, step, original["data"], {}) is not None
    order.state = "cancel"  # Pre-existing inconsistent history.
    db_session.commit()
    order = db_session.get(SalesOrder, order_id)
    assert _accounting(db_session, 1, order, step, original["data"], {}) is None
    replay = invoicing_service.invoice(order_id, db=db_session)
    assert replay["success"] is False
    assert replay["error_code"] == "invoice_order_cancelled"
    db_session.commit()
    assert db_session.get(SalesOrder, order_id).invoice_status == "invoiced"
    assert [row.id for row in _sale_entries(db_session, order_id)] == [original["data"]["id"]]


def test_cancel_and_invoice_share_order_lock(db_session, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.application.sales_lifecycle_service import (
        SalesLifecycleCancelBlocked,
        SalesLifecycleService,
    )
    from app.infrastructure.tenant_scope import tenant_scope

    make_session = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    with make_session() as db, tenant_scope(1):
        @contextmanager
        def seed_db():
            yield db

        with monkeypatch.context() as patch:
            patch.setattr(svc, "get_db", seed_db)
            svc.seed_default_chart_of_accounts()
        order_id = _make_order(db).id
        db.commit()

    start = Barrier(2, timeout=10)

    def post():
        with make_session() as db, tenant_scope(1):
            start.wait()
            result = invoicing_service.invoice(order_id, db=db)
            db.commit()
            return result["success"]

    def cancel():
        with make_session() as db, tenant_scope(1):
            start.wait()
            try:
                SalesLifecycleService(db, tenant_id=1).cancel(order_id)
            except SalesLifecycleCancelBlocked:
                db.rollback()
                return False
            db.commit()
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        posted = pool.submit(post)
        cancelled = pool.submit(cancel)
        assert sum([posted.result(timeout=20), cancelled.result(timeout=20)]) == 1

    with make_session() as db, tenant_scope(1):
        order = db.get(SalesOrder, order_id)
        assert (order.state, order.invoice_status, len(_sale_entries(db, order_id))) in {
            ("cancel", "not_invoiced", 0),
            ("quote", "invoiced", 1),
        }


def test_cancel_needs_the_orders_tenant_and_preserves_the_order_on_denial(db_session):
    from app.application.sales_lifecycle_service import (
        SalesLifecycleNotFound,
        SalesLifecycleService,
    )
    from app.infrastructure.tenant_scope import tenant_scope

    with tenant_scope(1):
        order_id = _make_order(db_session).id
    with tenant_scope(None), pytest.raises(SalesLifecycleNotFound):
        SalesLifecycleService(db_session).cancel(order_id)
    db_session.rollback()
    with tenant_scope(2), pytest.raises(SalesLifecycleNotFound):
        SalesLifecycleService(db_session, tenant_id=2).cancel(order_id)
    db_session.rollback()
    with tenant_scope(1):
        assert db_session.get(SalesOrder, order_id).state == "quote"
        assert _sale_entries(db_session, order_id) == []
        assert SalesLifecycleService(db_session).cancel(order_id).state == "cancel"


@pytest.mark.parametrize("identity", ["other", "bool", "float", "str", "same", "default"])
@pytest.mark.parametrize("replay", [False, True])
def test_invoice_binds_customer_identity(db_session, invoice_tenant, identity, replay):
    svc.seed_default_chart_of_accounts()
    order = _make_order(db_session)
    order_id, customer_id = order.id, order.customer_id
    other = Customer(customer_name="客户B")
    db_session.add(other)
    db_session.commit()
    partner_id = {
        "other": other.id,
        "bool": True,
        "float": float(customer_id),
        "str": str(customer_id),
        "same": customer_id,
        "default": None,
    }[identity]
    if replay:
        assert invoicing_service.invoice(order_id, db=db_session)["success"]
        db_session.commit()

    before = [row.id for row in _sale_entries(db_session, order_id)]
    result = invoicing_service.invoice(order_id, partner_id=partner_id, db=db_session)
    db_session.commit()
    db_session.expire_all()
    entries = _sale_entries(db_session, order_id)
    reloaded = db_session.get(SalesOrder, order_id)
    if identity in {"same", "default"}:
        assert result["success"] is True
        assert bool(result.get("duplicate")) is replay
        assert len(entries) == 1
        assert reloaded.invoice_status == "invoiced"
    else:
        assert result["success"] is False
        assert result["error_code"] == "invoice_reconciliation_required"
        assert [row.id for row in entries] == before
        assert reloaded.invoice_status == ("invoiced" if replay else "not_invoiced")
    for entry in entries:
        receivable = next(line for line in entry.lines if line.account_code == "1122")
        assert receivable.partner_id == customer_id
