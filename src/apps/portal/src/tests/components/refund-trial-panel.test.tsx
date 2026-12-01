import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import RefundTrialPanel from '@/components/policy-qa/refund-trial-panel'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const CATALOG = {
  settlement_id: 'T100',
  items: [
    {
      fee_detail_id: 'T100:1',
      item_name: '达克罗宁',
      item_code: 'X001',
      insurance_attribute: '西药',
      billed_quantity: '2',
      unit_price: '10.00',
      line_amount: '20.00',
      selectable: true,
      unselectable_reason: '',
    },
    {
      fee_detail_id: 'T100:2',
      item_name: '已退药',
      item_code: 'X002',
      insurance_attribute: '西药',
      billed_quantity: '-1',
      unit_price: '5.00',
      line_amount: '-5.00',
      selectable: false,
      unselectable_reason: '数量不是正数，不能作为本次退费勾选。',
    },
  ],
  uncertainties: ['勾选上限只是账单数量'],
}

function unavailableResult() {
  return {
    status: 'unavailable',
    trial_time: '2026-12-01T08:00:00+00:00',
    answer: '当前无法取得可核验的院端预结算结论，未生成退费金额估算。',
    calculation_basis: '没有可核验的院端预结算，未计算个人总负担变化和医保基金支付变化。',
    estimated_patient_refund: null,
    selected_original_amount: '10.00',
    personal_burden_before: null,
    personal_burden_after: null,
    personal_burden_change: null,
    fund_payment_change: null,
    sources: [{ title: '结算费用明细', excerpt: '门诊费用明细 1 条' }],
    uncertainties: ['所选项目原始金额是账单金额，不能当作预计退给患者的金额。'],
    executed_refund: false,
  }
}

describe('RefundTrialPanel', () => {
  it('loads real lines and submits only id and quantity', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.includes('/refund-trial/items')) {
        return new Response(JSON.stringify(CATALOG), { status: 200 })
      }
      const body = JSON.parse(String(init?.body))
      expect(body.items).toEqual([{ fee_detail_id: 'T100:1', refund_quantity: '1' }])
      expect(body.intent).toBe('退费试算')
      expect(body.items[0].item_name).toBeUndefined()
      return new Response(JSON.stringify(unavailableResult()), { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<RefundTrialPanel settlementId="T100" />)

    expect(await screen.findByText('达克罗宁')).toBeInTheDocument()
    expect(screen.queryByLabelText('项目名称')).not.toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: '已退药' })).toBeDisabled()
    const quantity = screen.getByLabelText('达克罗宁退费数量')
    expect(quantity).toHaveAttribute('max', '2')
    fireEvent.change(quantity, { target: { value: '1' } })
    fireEvent.click(screen.getByRole('checkbox', { name: '达克罗宁' }))
    fireEvent.click(screen.getByTestId('refund-trial-submit'))

    expect(await screen.findByText('无法可靠试算')).toBeInTheDocument()
    expect(screen.getByTestId('refund-trial-patient-refund')).toHaveTextContent('不可用')
    expect(screen.getByTestId('refund-trial-original-amount')).toHaveTextContent('10.00')
    expect(screen.getByTestId('refund-trial-original-amount')).toHaveTextContent('不是实退')
    expect(screen.getByTestId('refund-trial-time')).toHaveTextContent('2026-12-01T08:00:00+00:00')
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
  })

  it('shows a verified patient refund separately from the bill amount', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/refund-trial/items')) {
          return new Response(JSON.stringify(CATALOG), { status: 200 })
        }
        return new Response(
          JSON.stringify({
            ...unavailableResult(),
            status: 'verified',
            answer: '个人支付预计退还 8.00 元。',
            estimated_patient_refund: '8.00',
            personal_burden_before: '40.00',
            personal_burden_after: '32.00',
            personal_burden_change: '8.00',
            fund_payment_change: '12.00',
            selected_original_amount: '20.00',
          }),
          { status: 200 },
        )
      }),
    )

    render(<RefundTrialPanel settlementId="T100" />)
    expect(await screen.findByText('达克罗宁')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('checkbox', { name: '达克罗宁' }))
    fireEvent.click(screen.getByTestId('refund-trial-submit'))

    expect(await screen.findByText('已取得院端只读试算')).toBeInTheDocument()
    expect(screen.getByTestId('refund-trial-patient-refund')).toHaveTextContent('8.00')
    expect(screen.getByTestId('refund-trial-original-amount')).toHaveTextContent('20.00')
    expect(screen.getByTestId('refund-trial-personal-before')).toHaveTextContent('40.00')
    expect(screen.getByTestId('refund-trial-personal-after')).toHaveTextContent('32.00')
    expect(screen.getByTestId('refund-trial-fund-change')).toHaveTextContent('12.00')
  })

  it('shows a recorded split without treating the bill amount as the refund', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/refund-trial/items')) {
          return new Response(JSON.stringify(CATALOG), { status: 200 })
        }
        return new Response(
          JSON.stringify({
            ...unavailableResult(),
            status: 'recorded',
            answer: '按已结算支付分段试算：预计退给患者 0.00 元。',
            calculation_basis: '按已入账的支付分段分摊。',
            estimated_patient_refund: '0.00',
            selected_original_amount: '12.00',
            personal_burden_before: '0.00',
            personal_burden_after: '0.00',
            personal_burden_change: '0.00',
            fund_payment_change: '12.00',
          }),
          { status: 200 },
        )
      }),
    )

    render(<RefundTrialPanel settlementId="15" />)
    expect(await screen.findByText('达克罗宁')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('checkbox', { name: '达克罗宁' }))
    fireEvent.click(screen.getByTestId('refund-trial-submit'))

    expect(await screen.findByText('按已结算分摊试算')).toBeInTheDocument()
    expect(screen.getByTestId('refund-trial-patient-refund')).toHaveTextContent('0.00')
    expect(screen.getByTestId('refund-trial-patient-refund')).not.toHaveTextContent('不可用')
    expect(screen.getByTestId('refund-trial-original-amount')).toHaveTextContent('12.00')
    expect(screen.getByTestId('refund-trial-original-amount')).toHaveTextContent('不是实退')
    expect(screen.getByTestId('refund-trial-personal-before')).toHaveTextContent('0.00')
    expect(screen.getByTestId('refund-trial-fund-change')).toHaveTextContent('12.00')
  })
})
