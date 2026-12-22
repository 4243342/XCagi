/** 市场端宿主模式：复用宿主前端壳，但不加载任何 Mod（等同原版软件）。 */
export function isMarketHostMode(): boolean {
  return (
    typeof window !== 'undefined' &&
    Boolean((window as Window & { __XCMAX_MARKET_HOST__?: boolean }).__XCMAX_MARKET_HOST__)
  )
}
