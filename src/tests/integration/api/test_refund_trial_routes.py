"""部分退费试算 API：只读勾选，不提供执行退费入口。"""

import json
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
    _request,
    _service,
    _success,
    _preview,
    settlement_15_fee_payload,
    settlement_15_payment,
)

API = "/api/v1/medical-insurance-ai-agent/policy-qa"


@pytest.fixture
def billing():
    return RecordingBilling()


@pytest.fixture
def client(billing):
    app = create_app()
    app.dependency_overrides[get_refund_trial_service] = lambda: _service(billing=billing)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_refund_trial_openapi_has_no_execute_route():
    paths = create_app().openapi()["paths"]
    refund_paths = sorted(path for path in paths if "refund" in path)

    assert refund_paths == [
        f"{API}/refund-trial",
        f"{API}/refund-trial/items",
    ]
    assert set(paths[f"{API}/refund-trial"]) == {"post"}
    assert set(paths[f"{API}/refund-trial/items"]) == {"get"}
    assert "pre_refund_items" not in json.dumps(paths)
    assert "execute" not in " ".join(refund_paths)


def test_catalog_and_unknown_selection(client: TestClient):
    catalog = client.get(f"{API}/refund-trial/items", params={"settlement_id": "T100"})

    assert catalog.status_code == 200
    body = catalog.json()
    assert body["items"][0]["fee_detail_id"] == "T100:1"
    assert body["items"][0]["selectable"] is True
    assert "item_amount" not in body["items"][0]

    invented = _request(("NO-SUCH", "1")).model_dump(mode="json")
    invented["items"][0]["item_name"] = "手填项目"
    invented["items"][0]["refund_amount"] = "999"
    rejected = client.post(f"{API}/refund-trial", json=invented)

    assert rejected.status_code == 422


def test_unconfigured_trial_keeps_refund_unset(client: TestClient, billing: RecordingBilling):
    billing._result = failed_result(
        context=AdapterCallContext(),
        source_system="billing",
        capability="preview_partial_refund",
        error_type=PreSettlementErrorType.NOT_CONFIGURED.value,
        message="院端门诊部分退费预结算接口未配置",
    )
    response = client.post(
        f"{API}/refund-trial",
        json=_request(("T100:1", "1")).model_dump(mode="json"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["estimated_patient_refund"] is None
    assert body["selected_original_amount"] == "10.00"
    assert body["executed_refund"] is False
    assert body["uncertainties"]
    assert body["sources"]
    assert len(billing.calls) == 1


def test_verified_trial_returns_sourced_personal_delta(client: TestClient, billing: RecordingBilling):
    billing._result = _success(_preview())

    response = client.post(
        f"{API}/refund-trial",
        json=_request(("T100:1", "1")).model_dump(mode="json"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["estimated_patient_refund"] == "8.00"
    assert body["personal_burden_before"] == "40.00"
    assert body["personal_burden_after"] == "32.00"
    assert body["personal_burden_change"] == "8.00"
    assert body["fund_payment_change"] == "12.00"
    assert body["trial_time"]
    assert body["executed_refund"] is False


def test_execution_intent_is_blocked(client: TestClient, billing: RecordingBilling, monkeypatch):
    monkeypatch.setattr(
        "src.runtime.policy_qa.refund_trial.build_human_confirmation_response",
        lambda actions: AgentResponse(
            status="waiting_human_confirmation",
            blocked_actions=["办理退费"],
            uncertainties=["AI 不会自动执行高风险动作"],
        ),
    )

    response = client.post(
        f"{API}/refund-trial",
        json=_request(("T100:1", "1"), intent="请办理退费").model_dump(mode="json"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "waiting_human_confirmation"
    assert body["estimated_patient_refund"] is None
    assert body["executed_refund"] is False
    assert billing.calls == []


def test_recorded_allocation_when_preview_is_not_configured():
    billing = RecordingBilling()
    billing._result = failed_result(
        context=AdapterCallContext(),
        source_system="billing",
        capability="preview_partial_refund",
        error_type=PreSettlementErrorType.NOT_CONFIGURED.value,
        message="院端门诊部分退费预结算接口未配置",
    )
    app = create_app()
    app.dependency_overrides[get_refund_trial_service] = lambda: _service(
        payload=settlement_15_fee_payload(),
        billing=billing,
        payment=settlement_15_payment(),
    )
    with TestClient(app) as client:
        response = client.post(
            f"{API}/refund-trial",
            json=_request(("15:1", "1"), settlement_id="15").model_dump(mode="json"),
        )
    app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "recorded"
    assert body["estimated_patient_refund"] == "0.00"
    assert body["selected_original_amount"] == "12.00"
    assert body["personal_burden_before"] == "0.00"
    assert body["personal_burden_after"] == "0.00"
    assert body["personal_burden_change"] == "0.00"
    assert body["fund_payment_change"] == "12.00"
    assert body["executed_refund"] is False
    assert len(billing.calls) == 1
