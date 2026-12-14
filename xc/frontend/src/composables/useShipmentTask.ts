import { ref, type Ref } from 'vue'
import type { ChatMessageExtras } from './useChatMessages'
import { normalizeModel, toNumber, parseShipmentCommand } from '../utils/textParser'
import { asRecord, asString } from '@/utils/typeGuards'
import { readWithDeadline } from '@/utils/readDeadline'
import { shipmentApi } from '@/api/shipment'

export interface ShipmentProduct {
  quantity?: number
  spec?: number
  model_number?: string
  quantity_tins?: number
  tin_spec?: number
  name?: string
  product_name?: string
  unit_price?: number
  price?: number
  型号?: string
  桶数?: number
  规格?: number
  单价?: number
  产品名称?: string
  单位?: string
}

export interface ShipmentTask {
  agentReceiptPending?: boolean
  orderNumberUnconfirmed?: boolean
  type: string
  title?: string
  description?: string
  payload?: {
    tool_id?: string
    action?: string
    params?: {
      tool_id?: string
      products?: ShipmentProduct[]
      unit_name?: string
      order_number?: string
      record_count?: number
    }
  }
  completed?: boolean
  customOrderNumber?: string
  items?: unknown[]
  order_number?: string
  downloadUrl?: string
  api_url?: string
  method?: string
  switch_view?: string
  tool_id?: string
  data?: Record<string, unknown>
  document?: Record<string, unknown>
  __xcagiAutoConfirmScheduled?: boolean
}

interface UseChatMessagesReturn {
  addAndSaveMessage: (content: string, role?: 'user' | 'ai' | 'task', extras?: ChatMessageExtras) => Promise<void>
}

const SHIPMENT_PREVIEW_COLUMNS = ['单位', '型号', '产品名称', '桶数', '规格', '单价', '总价']

export function useShipmentTask(messages: UseChatMessagesReturn, currentTask: Ref<ShipmentTask | null>, captureCurrent: () => () => boolean = () => () => true) {
  const lastShipmentExecution = ref<{
    filePath: string
    purchaseUnit: string
    orderId: number | null
    labelPaths: string[]
    /** 右侧任务列表中「发货单生成」条目的 id，用于生成后衔接打印再标为 100% */
    taskListId?: string
  } | null>(null)

  async function handleModifyCommand(message: string, isCurrent = captureCurrent()): Promise<boolean> {
    const task = currentTask.value
    if (!isCurrent() || !task || task?.type !== 'shipment_generate' || task?.completed) {
      return false
    }

    const command = parseShipmentCommand(message)
    if (!command || !command.action) {
      return false
    }

    if (task.agentReceiptPending) {
      await messages.addAndSaveMessage('请先核对原任务。此次修改未提交，发货单预览保持不变。', 'ai')
      return true
    }

    const originalProducts = task.payload?.params?.products
    const products = [...(originalProducts || [])]

    switch (command.action) {
      case 'add':
        return await handleAddProduct(products, command, task, () => isCurrent() && currentTask.value === task && !task.completed && !task.agentReceiptPending && task.payload?.params?.products === originalProducts)
      case 'remove':
        return handleRemoveProduct(products, command, task)
      case 'edit':
        return handleEditProduct(products, command, task)
      default:
        return false
    }
  }

  async function handleAddProduct(
    products: ShipmentProduct[],
    command: { product?: { model_number: string; quantity_tins: number; tin_spec: number } },
    task: ShipmentTask,
    isCurrent: () => boolean,
  ): Promise<boolean> {
    if (!command.product?.model_number) {
      const tip = '再加格式示例：再加 1桶 9803 规格 28'
      await messages.addAndSaveMessage(tip, 'ai')
      return true
    }

    const productMeta = await fetchProductMetaForPreview({
      model: command.product.model_number,
      unitName: task.payload?.params?.unit_name || '',
    }, isCurrent)
    if (!isCurrent()) return true

    const unitPrice = productMeta?.unit_price
    const newProduct: ShipmentProduct = {
      name: productMeta?.name || '',
      product_name: productMeta?.name || '',
      model_number: command.product.model_number,
      quantity_tins: command.product.quantity_tins,
      tin_spec: command.product.tin_spec || productMeta?.tin_spec || 10,
      ...(unitPrice !== null && typeof unitPrice !== 'undefined' ? { unit_price: unitPrice, price: unitPrice } : {}),
    }

    products.push(newProduct)
    updateShipmentTaskPreview(task, products)

    const pricedText = unitPrice !== null && typeof unitPrice !== 'undefined' ? `，单价${unitPrice.toFixed(2)}` : ''
    const tip = `已加入：${command.product.model_number}，${command.product.quantity_tins}桶，规格${newProduct.tin_spec}${pricedText}。`
    await messages.addAndSaveMessage(tip, 'ai')
    return true
  }

  function handleRemoveProduct(products: ShipmentProduct[], command: { model?: string }, task: ShipmentTask): boolean {
    const model = command.model || ''
    if (!model) {
      messages.addAndSaveMessage('删除格式示例：删除 9803', 'ai')
      return true
    }

    const idx = products.findIndex((p) => normalizeModel(p?.model_number || p?.型号 || p?.name || '') === model)
    if (idx < 0) {
      messages.addAndSaveMessage(`未找到型号 ${model}，请确认后再试。`, 'ai')
      return true
    }

    products.splice(idx, 1)
    updateShipmentTaskPreview(task, products)
    messages.addAndSaveMessage(`已删除型号 ${model}。`, 'ai')
    return true
  }

  function handleEditProduct(
    products: ShipmentProduct[],
    command: { product?: { model_number: string; quantity_tins: number; tin_spec: number } },
    task: ShipmentTask,
  ): boolean {
    const model = command.product?.model_number || normalizeModel(products[0]?.model_number || '')
    if (!model) {
      messages.addAndSaveMessage('修改格式示例：改成 9803 2桶 规格 28', 'ai')
      return true
    }

    const idx = products.findIndex((p) => normalizeModel(p?.model_number || p?.型号 || p?.name || '') === model)
    if (idx < 0) {
      messages.addAndSaveMessage(`未找到型号 ${model}，请先"再加 ${model} ..."后再修改。`, 'ai')
      return true
    }

    const old = products[idx] || {}
    products[idx] = {
      ...old,
      model_number: model,
      quantity_tins: command.product?.quantity_tins || old.quantity_tins || 1,
      tin_spec: command.product?.tin_spec || old.tin_spec || 10,
    }

    updateShipmentTaskPreview(task, products)
    const tip = `已更新：${model}，${products[idx].quantity_tins}桶，规格${products[idx].tin_spec}。`
    messages.addAndSaveMessage(tip, 'ai')
    return true
  }

  async function fetchProductMetaForPreview({
    model,
    unitName = '',
  }: {
    model: string
    unitName?: string
  }, isCurrent: () => boolean = () => true, deadline = Date.now() + 12_000): Promise<{ name?: string; unit_price?: number; tin_spec?: number } | null> {
    const normalizedModel = normalizeModel(model)
    if (!normalizedModel) return null

    // 先按单位查，未命中再回退到不带单位查询（保持原有裸 fetch 的降级顺序）
    const unitCandidates = unitName ? [unitName, ''] : ['']
    for (const unit of unitCandidates) {
      const remaining = deadline - Date.now()
      if (!isCurrent() || remaining <= 0) return null
      try {
        const res = await readWithDeadline(signal => shipmentApi.getProductMetaForPreview({
          model: normalizedModel,
          unitName: unit || undefined,
        }, signal), remaining, '读取产品预览超时')
        if (!isCurrent()) return null
        if (!res?.success) continue
        const rows = Array.isArray(res.data) ? res.data : []
        const best = pickBestProductRecord(rows, normalizedModel)
        if (!best) continue

        return {
          name: asString(best.name || best.product_name).trim(),
          unit_price: toNumber(best.price ?? best.unit_price) ?? undefined,
          tin_spec: toNumber(best.tin_spec ?? best.specification ?? best.spec) ?? undefined,
        }
      } catch (_err) {
        // Ignore network/query errors in preview enrichment.
      }
    }
    return null
  }

  function pickBestProductRecord(records: unknown[], target: string): Record<string, unknown> | null {
    if (!Array.isArray(records) || !records.length) return null
    if (!target) return asRecord(records[0])

    const normalizeProductToken = (value: string) =>
      String(value || '')
        .trim()
        .toUpperCase()
        .replace(/\s+/g, '')
        .replace(/-/g, '')

    const targetNorm = normalizeProductToken(target)

    for (const row of records) {
      const rec = asRecord(row)
      const recModel = normalizeProductToken(asString(rec.model_number))
      if (recModel && recModel === targetNorm) return rec
    }
    for (const row of records) {
      const rec = asRecord(row)
      const recName = normalizeProductToken(asString(rec.name || rec.product_name))
      if (recName && recName.includes(targetNorm)) return rec
    }
    for (const row of records) {
      const rec = asRecord(row)
      const recModel = normalizeProductToken(asString(rec.model_number))
      if (recModel && recModel.includes(targetNorm)) return rec
    }
    return asRecord(records[0])
  }

  function updateShipmentTaskPreview(task: ShipmentTask, nextProducts: ShipmentProduct[]) {
    const products = Array.isArray(nextProducts) ? nextProducts : []
    task.payload = { ...(task.payload || {}) }
    task.payload.params = { ...(task.payload.params || {}), products }

    const oldItems = Array.isArray(task.items) ? task.items : []
    const oldByModel: Record<string, ShipmentProduct> = {}
    oldItems.forEach((it) => {
      const item = asRecord(it) as ShipmentProduct
      const key = normalizeModel(item?.型号 || item?.model_number || '')
      if (key) oldByModel[key] = item
    })

    const unitName = String(task.payload?.params?.unit_name || (oldItems[0] && asRecord(oldItems[0])['单位']) || '').trim()

    const nextItems = products.map((p) => {
      const model = normalizeModel(p?.model_number || p?.型号 || p?.name || '')
      const old = oldByModel[model] || {}
      const qty = Number(p?.quantity_tins ?? p?.quantity ?? old['桶数'] ?? 1) || 1
      const spec = Number(p?.tin_spec ?? p?.spec ?? old['规格'] ?? 10) || 10
      const priceNum = toNumber(p?.unit_price ?? p?.price ?? old['单价'])
      const totalNum = priceNum !== null ? priceNum * qty * spec : null

      return {
        单位: unitName,
        型号: model || '-',
        产品名称: p?.name || p?.product_name || old['产品名称'] || '-',
        桶数: qty,
        规格: spec,
        单价: priceNum !== null ? priceNum.toFixed(2) : '-',
        总价: totalNum !== null ? totalNum.toFixed(2) : '-',
      }
    })

    const grandTotal = nextItems.reduce((sum, row) => {
      const n = toNumber(row['总价'])
      return sum + (n !== null ? n : 0)
    }, 0)
    const hasPricedRow = nextItems.some((row) => toNumber(row['总价']) !== null)
    const totalText = hasPricedRow ? `，预估总价 ¥${grandTotal.toFixed(2)}` : ''

    task.items = nextItems
    task.description = `单位：${unitName || '-'}，共 ${nextItems.length} 项${totalText}。确认后将生成并可继续打印。`
  }

  async function fetchNextOrderNumber(isCurrent = captureCurrent()): Promise<string> {
    return shipmentApi.fetchNextOrderNumber(isCurrent)
  }

  async function hydrateTaskOrderNumber(task: ShipmentTask, options?: { force?: boolean; isCurrent?: () => boolean }): Promise<void> {
    const isCurrent = options?.isCurrent || captureCurrent()
    if (!isCurrent() || !task || task?.type !== 'shipment_generate' || task?.completed) return
    if (!options?.force && String(task?.customOrderNumber || '').trim()) return

    const nextOrderNo = await fetchNextOrderNumber(isCurrent)
    if (!isCurrent() || currentTask.value !== task || task.completed) return
    if (!options?.force && String(task?.customOrderNumber || '').trim()) return

    task.orderNumberUnconfirmed = !nextOrderNo
    if (!nextOrderNo) return
    task.customOrderNumber = nextOrderNo
    task.payload = { ...(task.payload || {}) }
    task.payload.params = { ...(task.payload?.params || {}), order_number: nextOrderNo }
  }

  async function enrichShipmentPreviewProducts(task: ShipmentTask, isCurrent = captureCurrent()): Promise<void> {
    const originalProducts = task?.payload?.params?.products
    const canApply = () => isCurrent() && currentTask.value === task && !task.completed && !task.agentReceiptPending && task.payload?.params?.products === originalProducts
    if (!canApply()) return
    const currentProducts = Array.isArray(task?.payload?.params?.products) ? [...task.payload.params.products] : []
    if (!currentProducts.length) return

    const unitName = String(task?.payload?.params?.unit_name || '').trim()
    let changed = false
    const nextProducts: ShipmentProduct[] = []

    const deadline = Date.now() + 12_000
    for (const rawProduct of currentProducts) {
      const product: ShipmentProduct = { ...(rawProduct || {}) }
      const model = normalizeModel(product?.model_number || product?.型号 || product?.name || '')
      const name = String(product?.name || product?.product_name || '').trim()
      const price = toNumber(product?.unit_price ?? product?.price)
      const needsName = !name || name === '-'
      const needsPrice = price === null

      if (!model || (!needsName && !needsPrice)) {
        nextProducts.push(product)
        continue
      }

      const productMeta = await fetchProductMetaForPreview({ model, unitName }, canApply, deadline)
      if (!canApply()) return
      if (productMeta) {
        if (needsName && productMeta?.name) {
          product.name = productMeta.name
          product.product_name = productMeta.name
          changed = true
        }
        if (needsPrice && productMeta?.unit_price !== null && typeof productMeta?.unit_price !== 'undefined') {
          product.unit_price = productMeta.unit_price
          product.price = productMeta.unit_price
          changed = true
        }
        if (!product.tin_spec && productMeta?.tin_spec) {
          product.tin_spec = productMeta.tin_spec
        }
      }
      nextProducts.push(product)
    }

    if (changed && canApply()) {
      updateShipmentTaskPreview(task, nextProducts)
    }
  }

  function getTaskTableColumns(task: ShipmentTask): string[] {
    const items = Array.isArray(task?.items) ? task.items : []
    if (!items.length) return []

    if (task?.type === 'shipment_generate') {
      return SHIPMENT_PREVIEW_COLUMNS
    }
    return Object.keys(items[0] || {})
  }

  function getTaskTableItems(task: ShipmentTask): Record<string, unknown>[] {
    const items = Array.isArray(task?.items) ? task.items : []
    if (!items.length) return []

    if (task?.type !== 'shipment_generate') {
      return items.filter((x): x is Record<string, unknown> => !!x && typeof x === 'object') as Record<string, unknown>[]
    }

    return items.map((item) => {
      const rec = asRecord(item)
      const row: Record<string, unknown> = {}
      SHIPMENT_PREVIEW_COLUMNS.forEach((col) => {
        const value = rec[col]
        row[col] = value === null || typeof value === 'undefined' || value === '' ? '-' : value
      })
      return row
    })
  }

  function getTaskOrderNumber(task: ShipmentTask | null): string {
    if (!task) return ''

    const explicitOrderNo = String(task?.order_number || task?.data?.order_number || task?.document?.order_number || '').trim()
    if (explicitOrderNo) return explicitOrderNo

    if (task?.type === 'shipment_generate' && !task?.completed) {
      return '待生成'
    }
    return ''
  }

  return {
    lastShipmentExecution,
    handleModifyCommand,
    fetchNextOrderNumber,
    hydrateTaskOrderNumber,
    enrichShipmentPreviewProducts,
    updateShipmentTaskPreview,
    getTaskTableColumns,
    getTaskTableItems,
    getTaskOrderNumber,
  }
}
