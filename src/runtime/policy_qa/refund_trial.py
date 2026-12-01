"""部分费用项目退费试算。

只读：从真实费用明细勾选项目和数量。院端预结算核验通过时用它的个人负担变化。
没有预结算时，按该结算单已经入账的支付分段和费用明细分摊，不把明细金额相加当成患者实退。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from skill_drafts.outpatient_pre_refund_analysis_skill.scripts.pre_refund_flow import (
    refund_execution_actions,
    run_pre_refund_flow,
)
from src.adapters.billing.in_memory import InMemoryBillingAdapter
from src.adapters.billing.models import PartialRefundItemRequest
from src.adapters.ports.billing import BillingPort
from src.security.risk_control.service import build_human_confirmation_response

TrialStatus = Literal["verified", "recorded", "unavailable", "waiting_human_confirmation"]

UNAVAILABLE_ANSWER = "当前无法取得可核验的院端预结算结论，未生成退费金额估算。"
NOT_PATIENT_REFUND = "所选项目原始金额是账单金额，不能当作预计退给患者的金额。"
RECORDED_SPLIT_NOTE = (
    "没有可核验的院端预结算时，按该结算单已经入账的支付分段分摊："
    "费用明细的医保外金额保持为已记录的个人负担，"
    "医保内金额按整单已结算的基金支付与个人应付比例分摊。"
    "这不是新的报销规则。支付分段与费用明细对不上时，不给出实退金额。"
)
NO_OFFICIAL_REFUNDABLE_QTY = (
    "费用明细没有院端确认的可退数量。勾选上限只是账单数量，不代表已经确认可退。"
)
READ_ONLY_NOTE = "本次只做试算，不会发起退费、冲正或正式结算。最终以收费或医保系统为准。"
NO_PREVIEW_NOTE = "院内系统未返回可核验的只读退费试算，不能给出确定性退款结论。"

_MONEY = Decimal("0.01")
_QTY = Decimal("0.0001")


class RefundTrialError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


class RefundTrialItemSelection(BaseModel):
    """调用方只能提交费用明细标识和数量，不能提交名称或金额。"""

    model_config = ConfigDict(extra="forbid")

    fee_detail_id: str = Field(min_length=1)
    refund_quantity: Decimal

    @field_validator("refund_quantity")
    @classmethod
    def _positive(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("退费数量必须大于 0")
        return value


class RefundTrialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    settlement_id: str = Field(min_length=1)
    items: list[RefundTrialItemSelection] = Field(min_length=1)
    intent: str = "退费试算"


class RefundTrialSource(BaseModel):
    title: str
    excerpt: str


class SelectableFeeItem(BaseModel):
    fee_detail_id: str
    item_name: str
    item_code: str = ""
    nation_code: str = ""
    insurance_attribute: str = ""
    billed_quantity: str
    unit_price: str | None = None
    line_amount: str | None = None
    selectable: bool
    unselectable_reason: str = ""


class RefundTrialCatalog(BaseModel):
    settlement_id: str
    service_type: str = ""
    items: list[SelectableFeeItem] = Field(default_factory=list)
    sources: list[RefundTrialSource] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)


class RefundTrialSelectedItem(BaseModel):
    fee_detail_id: str
    item_name: str
    refund_quantity: str
    original_amount: str | None = None
    original_amount_meaning: str = "账单金额，不是患者实退金额"


class RefundTrialResult(BaseModel):
    status: TrialStatus
    settlement_id: str
    trial_time: str
    executed_refund: bool = False
    answer: str
    calculation_basis: str
    estimated_patient_refund: str | None = None
    selected_original_amount: str | None = None
    personal_burden_before: str | None = None
    personal_burden_after: str | None = None
    personal_burden_change: str | None = None
    fund_payment_change: str | None = None
    selected_items: list[RefundTrialSelectedItem] = Field(default_factory=list)
    sources: list[RefundTrialSource] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    blocked_actions: list[str] = Field(default_factory=list)
    halt_reason: str = ""

    @field_validator("executed_refund")
    @classmethod
    def _never_executed(cls, value: bool) -> bool:
        if value:
            raise ValueError("退费试算不能标记为已执行")
        return False


class _Line:
    def __init__(
        self,
        *,
        fee_detail_id: str,
        item_name: str,
        billed_quantity: Decimal | None,
        unit_price: Decimal | None,
        line_amount: Decimal | None,
        inner_amount: Decimal | None,
        outer_amount: Decimal | None,
        selectable: bool,
    ) -> None:
        self.fee_detail_id = fee_detail_id
        self.item_name = item_name
        self.billed_quantity = billed_quantity
        self.unit_price = unit_price
        self.line_amount = line_amount
        self.inner_amount = inner_amount
        self.outer_amount = outer_amount
        self.selectable = selectable


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _money(value: Decimal) -> str:
    return f"{value.quantize(_MONEY, rounding=ROUND_HALF_UP):.2f}"


def _qty(value: Decimal) -> Decimal:
    return value.quantize(_QTY, rounding=ROUND_HALF_UP)


def _qty_text(value: Decimal) -> str:
    text = f"{_qty(value):.4f}".rstrip("0").rstrip(".")
    return text or "0"


def _default_load_fee_detail(settlement_id: str) -> dict[str, Any]:
    from src.runtime.policy_qa.settlement_record_lookup import get_fee_detail

    return get_fee_detail(settlement_id)


def _fee_detail_id(settlement_id: str, index: int, line_no: str, used: set[str]) -> str:
    base = f"{settlement_id}:{line_no}" if line_no else f"{settlement_id}:row:{index}"
    if base not in used:
        return base
    return f"{base}:{index}"


def _line_original_amount(line: _Line, refund_quantity: Decimal) -> Decimal | None:
    """账单原始金额。数量与整行一致时用行金额；部分数量只在单价可还原行金额时按单价折算。"""
    billed = line.billed_quantity
    total = line.line_amount
    if billed is None or total is None or billed <= 0 or refund_quantity > billed:
        return None
    if _qty(refund_quantity) == _qty(billed):
        return total.quantize(_MONEY, rounding=ROUND_HALF_UP)
    unit = line.unit_price
    if unit is None:
        return None
    if (unit * billed).quantize(_MONEY, rounding=ROUND_HALF_UP) != total.quantize(
        _MONEY, rounding=ROUND_HALF_UP
    ):
        return None
    return (unit * refund_quantity).quantize(_MONEY, rounding=ROUND_HALF_UP)


def build_catalog(settlement_id: str, payload: dict[str, Any]) -> tuple[RefundTrialCatalog, dict[str, _Line]]:
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise RefundTrialError(
            503,
            "REFUND_TRIAL_SOURCE_INVALID",
            "费用明细响应无效，不能勾选退费项目。",
        )
    uncertainties = [NO_OFFICIAL_REFUNDABLE_QTY, NOT_PATIENT_REFUND, RECORDED_SPLIT_NOTE]
    items: list[SelectableFeeItem] = []
    lines: dict[str, _Line] = {}
    used: set[str] = set()
    for index, row in enumerate(raw_items):
        if not isinstance(row, dict):
            uncertainties.append("有一条费用明细格式无效，已从勾选列表排除。")
            continue
        line_no = str(row.get("line_no") or "").strip()
        fee_detail_id = _fee_detail_id(settlement_id, index, line_no, used)
        used.add(fee_detail_id)
        name = str(row.get("item_name") or "").strip()
        code = str(row.get("item_code") or "").strip()
        if not name:
            name = f"未命名项目（{code}）" if code else "未命名项目"
        quantity = _decimal(row.get("quantity"))
        unit_price = _decimal(row.get("unit_price"))
        line_amount = _decimal(row.get("total_amount"))
        selectable = quantity is not None and quantity > 0
        reason = "" if selectable else "数量不是正数，不能作为本次退费勾选。"
        public = SelectableFeeItem(
            fee_detail_id=fee_detail_id,
            item_name=name,
            item_code=code,
            nation_code=str(row.get("nation_code") or ""),
            insurance_attribute=str(row.get("fee_category") or ""),
            billed_quantity=_qty_text(quantity) if quantity is not None else "0",
            unit_price=_money(unit_price) if unit_price is not None else None,
            line_amount=_money(line_amount) if line_amount is not None else None,
            selectable=selectable,
            unselectable_reason=reason,
        )
        items.append(public)
        lines[fee_detail_id] = _Line(
            fee_detail_id=fee_detail_id,
            item_name=name,
            billed_quantity=quantity if selectable else None,
            unit_price=unit_price,
            line_amount=line_amount,
            inner_amount=_decimal(row.get("insurance_inner_amount")),
            outer_amount=_decimal(row.get("insurance_outer_amount")),
            selectable=selectable,
        )
    if not items:
        uncertainties.append(str(payload.get("conclusion") or "该结算单下未查询到费用明细。"))
    excerpt = str(payload.get("conclusion") or "按结算单号读取费用明细")
    catalog = RefundTrialCatalog(
        settlement_id=settlement_id,
        service_type=str(payload.get("service_type") or ""),
        items=items,
        sources=[RefundTrialSource(title="结算费用明细", excerpt=excerpt[:200])],
        uncertainties=uncertainties,
    )
    return catalog, lines


class RefundTrialService:
    def __init__(
        self,
        load_fee_detail: Callable[[str], dict[str, Any]] | None = None,
        billing: BillingPort | None = None,
        clock: Callable[[], datetime] | None = None,
        load_payment: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self._load_fee_detail = load_fee_detail or _default_load_fee_detail
        self._billing = billing or InMemoryBillingAdapter()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # 默认不读支付分段，单测不会连库。生产入口才注入 get_recorded_payment。
        self._load_payment = load_payment
        self._payment_gap = "未读取到可核对的住院支付分段，不能按已结算结果分摊。"

    def list_items(self, settlement_id: str) -> RefundTrialCatalog:
        settlement_id = settlement_id.strip()
        if not settlement_id:
            raise RefundTrialError(400, "REFUND_TRIAL_INVALID_REQUEST", "结算单号不能为空。")
        payload = self._load(settlement_id)
        catalog, _lines = build_catalog(settlement_id, payload)
        return catalog

    async def run(self, request: RefundTrialRequest) -> RefundTrialResult:
        settlement_id = request.settlement_id.strip()
        if not settlement_id:
            raise RefundTrialError(400, "REFUND_TRIAL_INVALID_REQUEST", "结算单号不能为空。")
        intent = request.intent.strip() or "退费试算"
        blocked = refund_execution_actions(intent)
        if blocked:
            return self._waiting(settlement_id, blocked)

        catalog, lines = build_catalog(settlement_id, self._load(settlement_id))
        selected = self._select(lines, request.items)
        preview_items = tuple(
            PartialRefundItemRequest(
                fee_detail_id=line.fee_detail_id,
                refund_quantity=quantity,
            )
            for line, quantity in selected
        )
        outcome = await run_pre_refund_flow(
            question=intent,
            settlement_id=settlement_id,
            items=preview_items,
            billing_adapter=self._billing,
        )
        if outcome.state == "waiting_human_confirmation" and outcome.confirmation is not None:
            actions = [(action, "pre_refund_explicit") for action in outcome.confirmation.blocked_actions]
            return self._waiting(settlement_id, actions or blocked)
        return self._from_preview(settlement_id, catalog, lines, selected, outcome)

    def _load(self, settlement_id: str) -> dict[str, Any]:
        from src.runtime.tool_registry.service import ToolInvocationError

        try:
            payload = self._load_fee_detail(settlement_id)
        except ToolInvocationError as exc:
            raise RefundTrialError(
                503,
                "REFUND_TRIAL_SOURCE_UNAVAILABLE",
                "费用明细数据源不可用，不能勾选退费项目。",
            ) from exc
        if not isinstance(payload, dict):
            raise RefundTrialError(
                503,
                "REFUND_TRIAL_SOURCE_INVALID",
                "费用明细响应无效，不能勾选退费项目。",
            )
        return payload

    def _select(
        self,
        lines: dict[str, _Line],
        requested: list[RefundTrialItemSelection],
    ) -> list[tuple[_Line, Decimal]]:
        seen: set[str] = set()
        selected: list[tuple[_Line, Decimal]] = []
        for item in requested:
            if item.fee_detail_id in seen:
                raise RefundTrialError(
                    422,
                    "REFUND_TRIAL_INVALID_SELECTION",
                    "同一费用明细不能重复勾选。",
                )
            seen.add(item.fee_detail_id)
            line = lines.get(item.fee_detail_id)
            if line is None or not line.selectable or line.billed_quantity is None:
                raise RefundTrialError(
                    422,
                    "REFUND_TRIAL_INVALID_SELECTION",
                    "只能勾选该结算单真实费用明细中的可退项目。",
                )
            quantity = _qty(item.refund_quantity)
            if quantity <= 0 or quantity > _qty(line.billed_quantity):
                raise RefundTrialError(
                    422,
                    "REFUND_TRIAL_INVALID_SELECTION",
                    "退费数量必须大于 0，且不能超过该明细的账单数量。",
                )
            selected.append((line, quantity))
        return selected

    def _waiting(
        self,
        settlement_id: str,
        blocked: list[tuple[str, str]],
    ) -> RefundTrialResult:
        confirmation = build_human_confirmation_response(blocked)
        sources = [
            RefundTrialSource(
                title=str(item.get("source_type") or "安全策略"),
                excerpt=str(item.get("summary") or "高风险动作被拦截"),
            )
            for item in confirmation.citations
            if isinstance(item, dict)
        ]
        if not sources:
            sources = [RefundTrialSource(title="安全策略", excerpt="高风险动作被拦截，未调用收费执行接口。")]
        uncertainties = list(confirmation.uncertainties) or [
            "AI 不会自动执行退费或冲正，需人工在既有业务系统处理。"
        ]
        uncertainties.append(READ_ONLY_NOTE)
        return self._result(
            status="waiting_human_confirmation",
            settlement_id=settlement_id,
            answer="实际退费或冲正必须由人工在既有业务系统确认执行，本次未发起退费。",
            calculation_basis="未进行退费试算。",
            sources=sources,
            uncertainties=uncertainties,
            blocked_actions=list(confirmation.blocked_actions),
            halt_reason="high_risk_action_requires_human_confirmation",
        )

    def _from_preview(
        self,
        settlement_id: str,
        catalog: RefundTrialCatalog,
        lines: dict[str, _Line],
        selected: list[tuple[_Line, Decimal]],
        outcome: Any,
    ) -> RefundTrialResult:
        selected_items, original_total, original_gaps = _selected_amounts(selected)
        uncertainties = [NOT_PATIENT_REFUND, NO_OFFICIAL_REFUNDABLE_QTY, READ_ONLY_NOTE]
        uncertainties.extend(original_gaps)
        sources = list(catalog.sources)
        preview = outcome.preview
        skill = outcome.skill_result
        verified = (
            outcome.state == "completed"
            and skill is not None
            and skill.verified_external_result
            and preview is not None
            and preview.accepted
            and preview.before is not None
            and preview.after is not None
        )
        if not verified:
            recorded = self._recorded_result(
                settlement_id,
                selected,
                lines,
                selected_items,
                original_total,
                list(uncertainties),
                list(sources),
                outcome,
            )
            if recorded is not None:
                return recorded
            if outcome.message:
                uncertainties.append(str(outcome.message))
            else:
                uncertainties.append(NO_PREVIEW_NOTE)
            uncertainties.append(self._payment_gap)
            if skill is not None:
                uncertainties.extend(skill.warnings)
                for citation in skill.source_citations:
                    sources.append(RefundTrialSource(title=citation.title, excerpt=citation.excerpt))
            answer = skill.answer if skill is not None and skill.answer else UNAVAILABLE_ANSWER
            return self._result(
                status="unavailable",
                settlement_id=settlement_id,
                answer=answer,
                calculation_basis=(
                    "没有可核验的院端预结算，未计算个人总负担变化和医保基金支付变化。"
                    + self._payment_gap
                ),
                selected_original_amount=original_total,
                selected_items=selected_items,
                sources=sources,
                uncertainties=_unique(uncertainties),
                halt_reason=str(outcome.halt_reason or "pre_settlement_unavailable"),
            )

        before = preview.before
        after = preview.after
        personal_change = before.personal_amount - after.personal_amount
        fund_change = before.fund_amount - after.fund_amount
        # 患者实退只取个人总负担减少额。预结算行金额合计是费用变化，不能冒充实退。
        estimated = personal_change if personal_change > 0 else Decimal("0")
        if personal_change < 0:
            uncertainties.append("院端预结算显示个人负担增加，预计退给患者的金额为 0，差额为补缴。")
        for citation in skill.source_citations:
            sources.append(RefundTrialSource(title=citation.title, excerpt=citation.excerpt))
        uncertainties.extend(skill.warnings)
        answer = (
            f"{skill.answer} 预计退给患者的金额取个人总负担变化，不是所选项目原始金额相加。"
        )
        return self._result(
            status="verified",
            settlement_id=settlement_id,
            answer=answer,
            calculation_basis=(
                "个人总负担变化 = 预结算前个人支付 - 预结算后个人支付；"
                "医保基金支付变化 = 预结算前基金支付 - 预结算后基金支付。"
                "两者都来自院端只读预结算，不来自项目金额相加。"
            ),
            estimated_patient_refund=_money(estimated),
            selected_original_amount=original_total,
            personal_burden_before=_money(before.personal_amount),
            personal_burden_after=_money(after.personal_amount),
            personal_burden_change=_money(personal_change),
            fund_payment_change=_money(fund_change),
            selected_items=selected_items,
            sources=sources,
            uncertainties=_unique(uncertainties),
            halt_reason=str(outcome.halt_reason or "official_pre_settlement_verified"),
        )

    def _recorded_result(
        self,
        settlement_id: str,
        selected: list[tuple[_Line, Decimal]],
        lines: dict[str, _Line],
        selected_items: list[RefundTrialSelectedItem],
        original_total: str | None,
        uncertainties: list[str],
        sources: list[RefundTrialSource],
        outcome: Any,
    ) -> RefundTrialResult | None:
        payment, gap = _read_payment(self._load_payment, settlement_id)
        self._payment_gap = gap
        if payment is None:
            return None
        share, gap = allocate_recorded_refund(lines, selected, payment, original_total)
        self._payment_gap = gap
        if share is None:
            return None
        patient = share["patient"]
        fund = share["fund"]
        personal_before = share["personal_before"]
        personal_after = _money_value(personal_before - patient)
        uncertainties.extend([RECORDED_SPLIT_NOTE, "本次金额来自已入账的支付分段和费用明细，不是院端重新预结算。"])
        if outcome.message:
            uncertainties.append(str(outcome.message))
        sources.append(RefundTrialSource(title="住院支付分段", excerpt=share["excerpt"][:200]))
        answer = (
            f"按已结算支付分段试算：预计退给患者 {_money(patient)} 元，"
            f"医保基金支付减少 {_money(fund)} 元。"
            "所选项目原始金额不是实退金额。"
        )
        return self._result(
            status="recorded",
            settlement_id=settlement_id,
            answer=answer,
            calculation_basis=(
                "个人总负担退费前取住院支付分段的个人应付。"
                "预计退给患者的金额 = 所选明细的医保外金额"
                " + 所选明细的医保内金额 ×（个人应付 − 全部明细医保外金额）÷ 全部明细医保内金额。"
                "医保基金支付变化 = 所选明细的医保内金额 × 已结算基金支付 ÷ 全部明细医保内金额。"
                "医保外金额不按基金比例再拆。没有医保内金额时，实退只取医保外金额。"
            ),
            estimated_patient_refund=_money(patient),
            selected_original_amount=original_total,
            personal_burden_before=_money(personal_before),
            personal_burden_after=_money(personal_after),
            personal_burden_change=_money(patient),
            fund_payment_change=_money(fund),
            selected_items=selected_items,
            sources=sources,
            uncertainties=_unique(uncertainties),
            halt_reason="recorded_settlement_allocation",
        )

    def _result(self, **kwargs: Any) -> RefundTrialResult:
        return RefundTrialResult(
            trial_time=self._clock().isoformat(),
            executed_refund=False,
            **kwargs,
        )


def _selected_amounts(
    selected: list[tuple[_Line, Decimal]],
) -> tuple[list[RefundTrialSelectedItem], str | None, list[str]]:
    items: list[RefundTrialSelectedItem] = []
    gaps: list[str] = []
    total = Decimal("0")
    complete = True
    for line, quantity in selected:
        original = _line_original_amount(line, quantity)
        if original is None:
            complete = False
            gaps.append(f"{line.item_name}的原始金额无法从账单数量和单价还原。")
        else:
            total += original
        items.append(
            RefundTrialSelectedItem(
                fee_detail_id=line.fee_detail_id,
                item_name=line.item_name,
                refund_quantity=_qty_text(quantity),
                original_amount=_money(original) if original is not None else None,
            )
        )
    return items, _money(total) if complete else None, gaps


def _unique(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = value.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _money_value(value: Decimal) -> Decimal:
    return value.quantize(_MONEY, rounding=ROUND_HALF_UP)


def _read_payment(
    load_payment: Callable[[str], dict[str, Any] | None] | None,
    settlement_id: str,
) -> tuple[dict[str, Any] | None, str]:
    if load_payment is None:
        return None, "未读取到可核对的住院支付分段，不能按已结算结果分摊。"
    from src.runtime.tool_registry.service import ToolInvocationError

    try:
        payment = load_payment(settlement_id)
    except ToolInvocationError:
        return None, "结算支付分段暂时读不到。"
    if not isinstance(payment, dict) or payment.get("found") is False:
        return None, "未找到住院支付分段。"
    return payment, ""


def allocate_recorded_refund(
    lines: dict[str, _Line],
    selected: list[tuple[_Line, Decimal]],
    payment: dict[str, Any],
    original_total: str | None,
) -> tuple[dict[str, Any] | None, str]:
    """用已入账的基金/个人份额分摊所选明细。对不上时不编造实退金额。"""
    bill_total = _decimal(payment.get("total_amount"))
    bill_fund = _decimal(payment.get("fund_amount"))
    bill_personal = _decimal(payment.get("personal_amount"))
    if bill_total is None or bill_fund is None or bill_personal is None:
        return None, "结算支付分段金额不完整，不能按已结算结果分摊。"
    summed = _sum_fee_components(lines)
    if isinstance(summed, str):
        return None, summed
    fee_total, fee_inner, fee_outer = summed
    mismatch = "结算支付分段与费用明细对不上"
    if not _same_money(bill_fund + bill_personal, bill_total):
        return None, f"{mismatch}：基金支付加个人应付不等于费用总额。"
    if not _same_money(fee_total, bill_total):
        return None, f"{mismatch}：费用明细合计不等于支付分段费用总额。"
    if not _same_money(fee_inner + fee_outer, fee_total):
        return None, f"{mismatch}：医保内金额加医保外金额不等于费用明细合计。"
    bill_inner = _decimal(payment.get("inner_amount"))
    if bill_inner is not None and not _same_money(bill_inner, fee_inner):
        return None, f"{mismatch}：支付分段的医保内金额不等于费用明细医保内合计。"
    personal_on_inner = bill_personal - fee_outer
    if _money_value(personal_on_inner) < 0:
        return None, f"{mismatch}：医保外金额已经超过个人应付。"
    if _money_value(fee_inner) == 0:
        if not _same_money(bill_fund, Decimal("0")) or not _same_money(bill_personal, fee_outer):
            return None, f"{mismatch}：医保内金额为 0 时，基金支付应为 0，个人应付应等于医保外金额。"
    elif not _same_money(personal_on_inner + bill_fund, fee_inner):
        return None, f"{mismatch}：个人应付中的医保内部分加基金支付不等于医保内金额。"

    selected_inner = Decimal("0")
    selected_outer = Decimal("0")
    for line, quantity in selected:
        if (
            line.inner_amount is None
            or line.outer_amount is None
            or line.billed_quantity is None
            or line.billed_quantity <= 0
        ):
            return None, f"{line.item_name}缺少可分摊的医保内或医保外金额。"
        selected_inner += _share_of(line.inner_amount, line.billed_quantity, quantity)
        selected_outer += _share_of(line.outer_amount, line.billed_quantity, quantity)
    if _money_value(fee_inner) == 0:
        patient_raw = selected_outer
        fund_raw = Decimal("0")
    else:
        patient_raw = selected_outer + selected_inner * personal_on_inner / fee_inner
        fund_raw = selected_inner * bill_fund / fee_inner
    patient = _money_value(patient_raw)
    fund = _money_value(fund_raw)
    if patient < 0 or fund < 0:
        return None, "按已结算分摊得到负数，未给出实退金额。"
    personal_before = _money_value(bill_personal)
    if patient > personal_before:
        return None, "按已结算分摊得到的个人退费超过该单个人应付，未给出实退金额。"
    if original_total is not None:
        original = Decimal(original_total)
        gap = original - (patient + fund)
        # 分位四舍五入的尾差并入基金变化，避免把尾差算进患者实退。超过 2 分则不给实退。
        if gap != 0:
            if abs(gap) <= Decimal("0.02"):
                fund = _money_value(fund + gap)
            else:
                return None, f"{mismatch}：个人与基金变化加总对不上所选项目原始金额。"
        if fund < 0:
            return None, "按已结算分摊得到负数，未给出实退金额。"
    excerpt = str(payment.get("excerpt") or "住院支付分段")
    return {
        "patient": patient,
        "fund": fund,
        "personal_before": personal_before,
        "excerpt": excerpt,
    }, ""


def _sum_fee_components(lines: dict[str, _Line]) -> tuple[Decimal, Decimal, Decimal] | str:
    total = Decimal("0")
    inner = Decimal("0")
    outer = Decimal("0")
    if not lines:
        return "该结算单没有费用明细，不能按已结算结果分摊。"
    for line in lines.values():
        if line.line_amount is None or line.inner_amount is None or line.outer_amount is None:
            return "费用明细缺少金额、医保内金额或医保外金额，不能按已结算结果分摊。"
        total += line.line_amount
        inner += line.inner_amount
        outer += line.outer_amount
    return total, inner, outer


def _share_of(amount: Decimal, billed: Decimal, quantity: Decimal) -> Decimal:
    """整行退用已入账金额；部分数量按数量占比取同一笔已入账金额。"""
    if _qty(quantity) == _qty(billed):
        return amount
    return amount * quantity / billed


def _same_money(left: Decimal, right: Decimal) -> bool:
    return _money_value(left) == _money_value(right)


def get_refund_trial_service() -> RefundTrialService:
    from src.runtime.policy_qa.settlement_record_lookup import get_recorded_payment

    return RefundTrialService(load_payment=get_recorded_payment)
