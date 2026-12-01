'use client'

import { useEffect, useRef, useState } from 'react'
import { LoaderCircle } from 'lucide-react'

const ITEMS_URL = '/api/v1/medical-insurance-ai-agent/policy-qa/refund-trial/items'
const TRIAL_URL = '/api/v1/medical-insurance-ai-agent/policy-qa/refund-trial'

interface SelectableFeeItem {
  fee_detail_id: string
  item_name: string
  item_code: string
  insurance_attribute: string
  billed_quantity: string
  unit_price: string | null
  line_amount: string | null
  selectable: boolean
  unselectable_reason: string
}

interface RefundTrialCatalog {
  settlement_id: string
  items: SelectableFeeItem[]
  uncertainties: string[]
}

interface RefundTrialSource {
  title: string
  excerpt: string
}

interface RefundTrialResult {
  status: 'verified' | 'recorded' | 'unavailable' | 'waiting_human_confirmation'
  trial_time: string
  answer: string
  calculation_basis: string
  estimated_patient_refund: string | null
  selected_original_amount: string | null
  personal_burden_before: string | null
  personal_burden_after: string | null
  personal_burden_change: string | null
  fund_payment_change: string | null
  sources: RefundTrialSource[]
  uncertainties: string[]
  executed_refund: boolean
}

async function readError(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: { message?: string } | string }
    if (typeof body.detail === 'string') return body.detail
    if (body.detail?.message) return body.detail.message
  } catch {
    // 保留 HTTP 状态作为兜底说明。
  }
  return `请求失败（HTTP ${response.status}）`
}

function money(value: string | null): string {
  return value ?? '不可用'
}

export default function RefundTrialPanel({ settlementId }: { settlementId: string | null }) {
  const [draftId, setDraftId] = useState(settlementId ?? '')
  const [catalog, setCatalog] = useState<RefundTrialCatalog | null>(null)
  const [checked, setChecked] = useState<Record<string, boolean>>({})
  const [quantities, setQuantities] = useState<Record<string, string>>({})
  const [loading, setLoading] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<RefundTrialResult | null>(null)
  const loadSeq = useRef(0)

  useEffect(() => {
    if (!settlementId) return
    setDraftId(settlementId)
    void loadItems(settlementId)
    // 选中的结算单变化时重新读取明细；loadItems 的身份在渲染内稳定。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settlementId])

  async function loadItems(settlementIdToLoad: string) {
    const id = settlementIdToLoad.trim()
    if (!id) return
    const seq = ++loadSeq.current
    setLoading(true)
    setError(null)
    setResult(null)
    setCatalog(null)
    try {
      const response = await fetch(`${ITEMS_URL}?${new URLSearchParams({ settlement_id: id })}`)
      if (!response.ok) throw new Error(await readError(response))
      const body = (await response.json()) as RefundTrialCatalog
      if (seq !== loadSeq.current) return
      const nextQuantities: Record<string, string> = {}
      for (const item of body.items) {
        if (item.selectable) nextQuantities[item.fee_detail_id] = item.billed_quantity
      }
      setCatalog(body)
      setChecked({})
      setQuantities(nextQuantities)
      setDraftId(body.settlement_id || id)
    } catch (loadError) {
      if (seq !== loadSeq.current) return
      setError(loadError instanceof Error ? loadError.message : '费用明细读取失败')
    } finally {
      if (seq === loadSeq.current) setLoading(false)
    }
  }

  async function submitTrial() {
    if (!catalog) return
    const items = catalog.items
      .filter((item) => item.selectable && checked[item.fee_detail_id])
      .map((item) => ({
        fee_detail_id: item.fee_detail_id,
        refund_quantity: quantities[item.fee_detail_id] || item.billed_quantity,
      }))
    if (items.length === 0) {
      setError('请从费用明细中勾选项目。')
      return
    }
    setSubmitting(true)
    setError(null)
    try {
      const response = await fetch(TRIAL_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          settlement_id: catalog.settlement_id,
          items,
          intent: '退费试算',
        }),
      })
      if (!response.ok) throw new Error(await readError(response))
      setResult((await response.json()) as RefundTrialResult)
    } catch (trialError) {
      setError(trialError instanceof Error ? trialError.message : '退费试算失败')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <section
      data-testid="refund-trial-panel"
      className="space-y-4 rounded-2xl border border-slate-200 bg-white p-4"
    >
      <header className="space-y-1">
        <h2 className="text-base font-semibold text-slate-950">部分退费试算</h2>
        <p className="text-sm text-slate-500">
          只从这张结算单的费用明细里勾选项目和数量。试算不会发起退费、冲正或正式结算。
        </p>
      </header>

      <form
        className="flex flex-wrap items-end gap-2"
        onSubmit={(event) => {
          event.preventDefault()
          void loadItems(draftId)
        }}
      >
        <label className="flex min-w-[220px] flex-1 flex-col gap-1 text-xs text-slate-500">
          结算单号
          <input
            aria-label="结算单号"
            data-testid="refund-trial-settlement-id"
            value={draftId}
            onChange={(event) => {
              loadSeq.current += 1
              setDraftId(event.target.value)
              setCatalog(null)
              setResult(null)
              setLoading(false)
            }}
            className="rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900"
          />
        </label>
        <button
          type="submit"
          data-testid="refund-trial-load"
          disabled={loading || !draftId.trim()}
          className="rounded-full bg-slate-900 px-3 py-2 text-xs text-white disabled:opacity-50"
        >
          读取费用明细
        </button>
      </form>

      {loading ? (
        <p role="status" className="flex items-center gap-2 text-sm text-slate-500">
          <LoaderCircle className="size-4 animate-spin" aria-hidden />
          正在读取费用明细…
        </p>
      ) : null}

      {error ? (
        <p role="alert" className="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
          {error}
        </p>
      ) : null}

      {catalog ? (
        <div className="space-y-3">
          {catalog.items.length === 0 ? (
            <p className="text-sm text-slate-500">这张结算单没有可勾选的费用明细。</p>
          ) : (
            <ul className="space-y-2">
              {catalog.items.map((item) => (
                <li
                  key={item.fee_detail_id}
                  data-testid={`refund-trial-item-${item.fee_detail_id}`}
                  className="rounded-xl border border-slate-200 px-3 py-2"
                >
                  <label className="flex items-start gap-2 text-sm text-slate-800">
                    <input
                      type="checkbox"
                      aria-label={item.item_name}
                      disabled={!item.selectable}
                      checked={Boolean(checked[item.fee_detail_id])}
                      onChange={(event) =>
                        setChecked((current) => ({
                          ...current,
                          [item.fee_detail_id]: event.target.checked,
                        }))
                      }
                    />
                    <span className="min-w-0 flex-1">
                      <span className="font-medium">{item.item_name}</span>
                      <span className="mt-0.5 block text-xs text-slate-500">
                        {item.item_code ? `${item.item_code} · ` : ''}
                        {item.insurance_attribute || '医保属性未提供'}
                        {item.unit_price ? ` · 单价 ${item.unit_price}` : ''}
                        {item.line_amount ? ` · 行金额 ${item.line_amount}` : ''}
                      </span>
                      {!item.selectable ? (
                        <span className="mt-0.5 block text-xs text-amber-700">{item.unselectable_reason}</span>
                      ) : null}
                    </span>
                  </label>
                  {item.selectable ? (
                    <label className="mt-2 flex items-center gap-2 text-xs text-slate-500">
                      退费数量
                      <input
                        aria-label={`${item.item_name}退费数量`}
                        type="number"
                        min="0.0001"
                        max={item.billed_quantity}
                        step="0.0001"
                        value={quantities[item.fee_detail_id] ?? item.billed_quantity}
                        onChange={(event) =>
                          setQuantities((current) => ({
                            ...current,
                            [item.fee_detail_id]: event.target.value,
                          }))
                        }
                        className="w-28 rounded-lg border border-slate-200 px-2 py-1 text-sm text-slate-900"
                      />
                      <span>账单数量 {item.billed_quantity}</span>
                    </label>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
          <button
            type="button"
            data-testid="refund-trial-submit"
            onClick={() => void submitTrial()}
            disabled={submitting || catalog.items.every((item) => !item.selectable)}
            className="rounded-full border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-800 disabled:opacity-50"
          >
            {submitting ? '正在试算…' : '只读试算'}
          </button>
        </div>
      ) : null}

      {result ? (
        <div data-testid="refund-trial-result" className="space-y-3 rounded-xl bg-slate-50 p-3 text-sm">
          <p className="font-medium text-slate-900">
            {result.status === 'verified'
              ? '已取得院端只读试算'
              : result.status === 'recorded'
                ? '按已结算分摊试算'
                : result.status === 'waiting_human_confirmation'
                  ? '需人工确认，未发起退费'
                  : '无法可靠试算'}
          </p>
          <p className="whitespace-pre-wrap text-slate-700">{result.answer}</p>
          <dl className="grid gap-2 sm:grid-cols-2">
            <div data-testid="refund-trial-patient-refund">
              <dt className="text-xs text-slate-500">预计退给患者</dt>
              <dd className="font-mono tabular-nums text-slate-950">{money(result.estimated_patient_refund)}</dd>
            </div>
            <div data-testid="refund-trial-original-amount">
              <dt className="text-xs text-slate-500">所选项目原始金额（不是实退）</dt>
              <dd className="font-mono tabular-nums text-slate-950">{money(result.selected_original_amount)}</dd>
            </div>
            <div data-testid="refund-trial-personal-before">
              <dt className="text-xs text-slate-500">个人总负担退费前</dt>
              <dd className="font-mono tabular-nums">{money(result.personal_burden_before)}</dd>
            </div>
            <div data-testid="refund-trial-personal-after">
              <dt className="text-xs text-slate-500">个人总负担退费后</dt>
              <dd className="font-mono tabular-nums">{money(result.personal_burden_after)}</dd>
            </div>
            <div data-testid="refund-trial-personal-change">
              <dt className="text-xs text-slate-500">个人总负担变化</dt>
              <dd className="font-mono tabular-nums">{money(result.personal_burden_change)}</dd>
            </div>
            <div data-testid="refund-trial-fund-change">
              <dt className="text-xs text-slate-500">医保基金支付变化</dt>
              <dd className="font-mono tabular-nums">{money(result.fund_payment_change)}</dd>
            </div>
          </dl>
          <p data-testid="refund-trial-time" className="text-xs text-slate-500">
            试算时间 {result.trial_time}
          </p>
          <p className="text-xs text-slate-600">{result.calculation_basis}</p>
          <ul data-testid="refund-trial-uncertainties" className="list-disc space-y-1 pl-4 text-xs text-slate-600">
            {result.uncertainties.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
          <ul data-testid="refund-trial-sources" className="space-y-1 text-xs text-slate-500">
            {result.sources.map((source) => (
              <li key={`${source.title}-${source.excerpt}`}>
                {source.title}：{source.excerpt}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </section>
  )
}
