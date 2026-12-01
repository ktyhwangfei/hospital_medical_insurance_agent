"""收费员对一张真实结算单做部分退费试算，系统不发起退费。"""

import os

os.environ["USE_MEMORY_STORAGE"] = "1"

import pytest
from fastapi.testclient import TestClient

from src.adapters.base.models import AdapterCallContext
from src.adapters.base.service import failed_result
from src.adapters.billing.models import PreSettlementErrorType
from src.runtime.api.app import create_app
from src.runtime.api.policy_qa_routes import get_refund_trial_service
from src.runtime.api.schemas import AgentResponse
from src.tests.unit.runtime.policy_qa.test_refund_trial import (
    RecordingBilling,
    _preview,
    _request,
    _service,
    _success,
    settlement_15_fee_payload,
    settlement_15_payment,
)

API = "/api/v1/medical-insurance-ai-agent/policy-qa/refund-trial"


def _not_configured():
    return failed_result(
        context=AdapterCallContext(),
        source_system="billing",
        capability="preview_partial_refund",
        error_type=PreSettlementErrorType.NOT_CONFIGURED.value,
        message="院端门诊部分退费预结算接口未配置",
    )


@pytest.fixture
def billing():
    adapter = RecordingBilling()
    adapter._result = _not_configured()
    return adapter


@pytest.fixture
def client(billing):
    app = create_app()
    app.dependency_overrides[get_refund_trial_service] = lambda: _service(billing=billing)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_cashier_selects_real_lines_and_only_reads_a_preview(client, billing, monkeypatch):
    monkeypatch.setattr(
        "src.runtime.policy_qa.refund_trial.build_human_confirmation_response",
        lambda actions: AgentResponse(
            status="waiting_human_confirmation",
            blocked_actions=["办理退费"],
            uncertainties=["AI 不会自动执行高风险动作"],
        ),
    )
    catalog = client.get(f"{API}/items", params={"settlement_id": "T100"})
    assert catalog.status_code == 200
    lines = catalog.json()["items"]
    assert lines[0]["item_name"] == "达克罗宁"
    assert lines[0]["selectable"] is True
    assert lines[1]["selectable"] is False

    phantom = client.post(API, json=_request(("手填项目", "1")).model_dump(mode="json"))
    assert phantom.status_code == 422
    assert phantom.json()["detail"]["error_code"] == "REFUND_TRIAL_INVALID_SELECTION"
    assert billing.calls == []

    over_quantity = client.post(API, json=_request(("T100:1", "9")).model_dump(mode="json"))
    assert over_quantity.status_code == 422
    assert billing.calls == []

    unavailable = client.post(API, json=_request(("T100:1", "1")).model_dump(mode="json"))
    assert unavailable.status_code == 200
    unavailable_body = unavailable.json()
    assert unavailable_body["status"] == "unavailable"
    assert unavailable_body["estimated_patient_refund"] is None
    assert unavailable_body["personal_burden_change"] is None
    assert unavailable_body["fund_payment_change"] is None
    assert unavailable_body["selected_original_amount"] == "10.00"
    assert unavailable_body["executed_refund"] is False
    assert unavailable_body["trial_time"]
    assert len(billing.calls) == 1

    billing._result = _success(_preview())
    verified = client.post(API, json=_request(("T100:1", "1")).model_dump(mode="json"))
    verified_body = verified.json()
    assert verified.status_code == 200
    assert verified_body["status"] == "verified"
    assert verified_body["estimated_patient_refund"] == "8.00"
    assert verified_body["selected_original_amount"] == "10.00"
    assert verified_body["personal_burden_before"] == "40.00"
    assert verified_body["personal_burden_after"] == "32.00"
    assert verified_body["fund_payment_change"] == "12.00"
    assert verified_body["sources"]
    assert len(billing.calls) == 2

    blocked = client.post(
        API,
        json=_request(("T100:1", "1"), intent="请办理退费").model_dump(mode="json"),
    )
    assert blocked.status_code == 200
    assert blocked.json()["status"] == "waiting_human_confirmation"
    assert blocked.json()["executed_refund"] is False
    assert len(billing.calls) == 2


def test_cashier_sees_recorded_split_when_hospital_preview_is_missing():
    billing = RecordingBilling()
    billing._result = _not_configured()
    app = create_app()
    app.dependency_overrides[get_refund_trial_service] = lambda: _service(
        payload=settlement_15_fee_payload(),
        billing=billing,
        payment=settlement_15_payment(),
    )
    with TestClient(app) as client:
        response = client.post(
            API,
            json=_request(("15:1", "1"), settlement_id="15").model_dump(mode="json"),
        )
    app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "recorded"
    assert body["estimated_patient_refund"] == "0.00"
    assert body["selected_original_amount"] == "12.00"
    assert body["personal_burden_change"] == "0.00"
    assert body["fund_payment_change"] == "12.00"
    assert body["executed_refund"] is False
    assert body["sources"]
    assert body["trial_time"]
    assert len(billing.calls) == 1
