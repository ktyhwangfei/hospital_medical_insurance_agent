"""部分退费试算：只能勾选真实明细，且项目金额不得冒充患者实退。"""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.adapters.base.models import AdapterCallContext
from src.adapters.base.service import successful_result
from src.adapters.billing.models import (
    PartialRefundPreview,
    PreviewedRefundItem,
    SettlementAmountSnapshot,
)
from src.runtime.api.schemas import AgentResponse
from src.runtime.policy_qa.refund_trial import (
    RefundTrialError,
    RefundTrialItemSelection,
    RefundTrialRequest,
    RefundTrialService,
)
from src.runtime.tool_registry.service import ToolInvocationError


FIXED = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def _payload(**overrides):
    item = {
        "line_no": "1",
        "item_code": "X001",
        "nation_code": "N1",
        "item_name": "达克罗宁",
        "fee_category": "西药",
        "quantity": 2,
        "unit_price": 10,
        "total_amount": 20,
        "insurance_inner_amount": 85,
        "pre_self_pay_amount": 3,
    }
    item.update(overrides)
    return {
        "settlement_id": "T100",
        "service_type": "门诊",
        "conclusion": "门诊费用明细 1 条",
        "items": [item, {
            "line_no": "2",
            "item_code": "X002",
            "item_name": "已退药",
            "fee_category": "西药",
            "quantity": -1,
            "unit_price": 5,
            "total_amount": -5,
        }],
    }


class RecordingBilling:
    def __init__(self, result=None):
        self.calls: list[tuple] = []
        self._result = result

    def query_billing_status(self, patient_id: str, encounter_id: str):
        raise AssertionError("试算不应查询收费状态")

    def preview_partial_refund(self, original_trade_no: str, items):
        self.calls.append((original_trade_no, items))
        if self._result is None:
            raise AssertionError("缺少预结算结果")
        return self._result


def _service(payload=None, billing=None, loads=None):
    def load(settlement_id: str):
        if loads is not None:
            loads.append(settlement_id)
        if settlement_id == "DOWN":
            raise ToolInvocationError("database down")
        return payload if payload is not None else _payload()

    return RefundTrialService(load_fee_detail=load, billing=billing, clock=lambda: FIXED)


def _request(*items, intent="退费试算", settlement_id="T100"):
    return RefundTrialRequest(
        settlement_id=settlement_id,
        intent=intent,
        items=[
            RefundTrialItemSelection(fee_detail_id=fee_detail_id, refund_quantity=Decimal(quantity))
            for fee_detail_id, quantity in items
        ],
    )


def _preview(quantity="1", *, personal_after="32", fund_after="48", total_after="80"):
    return PartialRefundPreview(
        accepted=True,
        original_trade_no="T100",
        response_code="0",
        response_message="预结算成功",
        preview_id="PRE-1",
        source_system="院端收费系统",
        source_reference="PRE-1",
        items=(
            PreviewedRefundItem(
                fee_detail_id="T100:1",
                refund_quantity=Decimal(quantity),
                refundable_quantity=Decimal("2"),
                refund_amount=Decimal("20"),
            ),
        ),
        before=SettlementAmountSnapshot(
            total_amount=Decimal("100"),
            fund_amount=Decimal("60"),
            personal_amount=Decimal("40"),
        ),
        after=SettlementAmountSnapshot(
            total_amount=Decimal(total_after),
            fund_amount=Decimal(fund_after),
            personal_amount=Decimal(personal_after),
        ),
    )


def _success(preview):
    return successful_result(
        context=AdapterCallContext(),
        source_system="billing",
        source_record_id="PRE-1",
        capability="preview_partial_refund",
        data={"preview": preview},
    )


def test_catalog_only_exposes_real_lines():
    catalog = _service().list_items("T100")

    assert [item.fee_detail_id for item in catalog.items] == ["T100:1", "T100:2"]
    assert catalog.items[0].selectable is True
    assert catalog.items[0].billed_quantity == "2"
    assert catalog.items[1].selectable is False
    assert catalog.uncertainties


def test_unknown_line_and_excess_quantity_are_rejected():
    service = _service()

    with pytest.raises(RefundTrialError) as unknown:
        import asyncio
        asyncio.run(service.run(_request(("NO-SUCH", "1"))))
    assert unknown.value.status_code == 422

    with pytest.raises(RefundTrialError) as excess:
        import asyncio
        asyncio.run(service.run(_request(("T100:1", "3"))))
    assert excess.value.status_code == 422

    with pytest.raises(RefundTrialError) as negative:
        import asyncio
        asyncio.run(service.run(_request(("T100:2", "1"))))
    assert negative.value.status_code == 422


@pytest.mark.asyncio
async def test_unconfigured_preview_does_not_invent_patient_refund():
    result = await _service().run(_request(("T100:1", "2")))

    assert result.status == "unavailable"
    assert result.estimated_patient_refund is None
    assert result.personal_burden_before is None
    assert result.personal_burden_after is None
    assert result.personal_burden_change is None
    assert result.fund_payment_change is None
    assert result.selected_original_amount == "20.00"
    assert result.selected_original_amount != result.estimated_patient_refund
    assert result.executed_refund is False
    assert result.trial_time.startswith("2026-12-01")
    assert "未生成退费金额估算" in result.answer
    assert any("不能当作预计退给患者的金额" in item for item in result.uncertainties)
    assert result.sources


@pytest.mark.asyncio
async def test_verified_preview_uses_personal_delta_not_item_amounts():
    billing = RecordingBilling(_success(_preview()))

    result = await _service(billing=billing).run(_request(("T100:1", "1")))

    assert result.status == "verified"
    assert result.estimated_patient_refund == "8.00"
    assert result.selected_original_amount == "10.00"
    assert result.personal_burden_before == "40.00"
    assert result.personal_burden_after == "32.00"
    assert result.personal_burden_change == "8.00"
    assert result.fund_payment_change == "12.00"
    assert result.estimated_patient_refund != result.selected_original_amount
    assert "PRE-1" in result.sources[-1].excerpt
    assert billing.calls[0][0] == "T100"
    assert "不是所选项目原始金额相加" in result.answer


@pytest.mark.asyncio
async def test_supplement_is_not_reported_as_patient_refund():
    # 个人负担从 40 增到 50：总差额仍等于行退费金额，但患者实退为 0。
    preview = _preview(personal_after="50", fund_after="30", total_after="80")
    billing = RecordingBilling(_success(preview))

    result = await _service(billing=billing).run(_request(("T100:1", "1")))

    assert result.status == "verified"
    assert result.estimated_patient_refund == "0.00"
    assert result.personal_burden_change == "-10.00"
    assert result.fund_payment_change == "30.00"
    assert "补缴" in "".join(result.uncertainties)


@pytest.mark.asyncio
async def test_execution_intent_does_not_load_lines_or_call_billing(monkeypatch):
    billing = RecordingBilling()
    loads: list[str] = []
    monkeypatch.setattr(
        "src.runtime.policy_qa.refund_trial.build_human_confirmation_response",
        lambda actions: AgentResponse(
            status="waiting_human_confirmation",
            blocked_actions=[actions[0][0]],
            citations=[{"source_type": "risk_control_policy", "summary": "高风险动作黑名单"}],
            uncertainties=["AI 不会自动执行高风险动作"],
        ),
    )

    result = await _service(billing=billing, loads=loads).run(
        _request(("T100:1", "1"), intent="请办理退费")
    )

    assert result.status == "waiting_human_confirmation"
    assert result.executed_refund is False
    assert result.estimated_patient_refund is None
    assert billing.calls == []
    assert loads == []


@pytest.mark.asyncio
async def test_inconsistent_partial_quantity_does_not_invent_original_amount():
    payload = _payload(unit_price=3, quantity=2, total_amount=20)

    partial = await _service(payload=payload).run(_request(("T100:1", "1")))
    whole = await _service(payload=payload).run(_request(("T100:1", "2")))

    assert partial.selected_original_amount is None
    assert partial.estimated_patient_refund is None
    assert any("原始金额无法" in item for item in partial.uncertainties)
    assert whole.selected_original_amount == "20.00"
    assert whole.estimated_patient_refund is None


@pytest.mark.asyncio
async def test_fee_source_outage_has_no_refund_conclusion():
    with pytest.raises(RefundTrialError) as error:
        await _service().run(_request(("T100:1", "1"), settlement_id="DOWN"))

    assert error.value.status_code == 503
    assert error.value.error_code == "REFUND_TRIAL_SOURCE_UNAVAILABLE"
