/** WalletView 拆分共用的类型与纯常量（自 WalletView.vue 原样迁移） */
import type { WalletTransactionResponse, WalletRefundResponse } from '../../api/wallet'
import type { CatalogProviderBlock } from '../../llmMedia'
import type { LlmBillingSettings } from '../../composables/useLlmPricingDisplay'
import type { LlmCatalogModelRow } from '../../domain/llm/types'
export type { LlmCapability } from '../../domain/llm/types'

/** 与后端 llm_model_taxonomy.CATEGORY_ORDER 一致 */
export { LLM_CATEGORY_ORDER } from '../../composables/llmCatalogModelHelpers'

type TransactionFields = Pick<WalletTransactionResponse, 'id' | 'created_at' | 'type' | 'description' | 'order_no' | 'refund_no'>
export type TransactionRecord = TransactionFields & { amount: number }
export type RawTransactionRecord = TransactionFields & { amount?: unknown }
export type RefundRecord = Pick<WalletRefundResponse, 'id' | 'refund_no'> &
  Partial<Pick<WalletRefundResponse, 'order_no' | 'amount'>> & { status?: string | null }

export interface PlanRecord {
  name?: string
  expires_at?: string | null
}

export interface QuotaRecord {
  quota_type: string
  remaining?: number
  total?: number
}

export type WalletLlmModelRow = LlmCatalogModelRow

export interface WalletCatalogProvider extends CatalogProviderBlock {
  provider: string
  label: string
  models: string[]
  models_detailed?: WalletLlmModelRow[]
  error?: string | null
  fetch_source?: string | null
  fetched_at?: string | null
}

export interface WalletCatalog {
  providers: WalletCatalogProvider[]
  category_labels?: Record<string, string>
  billing_settings?: LlmBillingSettings
  gate_hints?: {
    platform_catalog_gate?: boolean
    byok_catalog_gate?: boolean
    platform_require_priced?: boolean
  }
  preferences?: { provider?: string; model?: string }
  fernet_configured?: boolean
  cache_ttl_seconds?: number
}

export type LlmStatusRecord = import('../../domain/llm/types').LlmProviderStatus

export interface BareCredentialResponse {
  provider?: string
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}
