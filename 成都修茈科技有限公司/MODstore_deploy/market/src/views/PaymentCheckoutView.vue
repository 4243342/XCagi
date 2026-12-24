<template>
  <div class="checkout-page">
    <div class="checkout-container">
      <h1 class="checkout-title">{{ t('完成支付', 'Complete Payment') }}</h1>

      <div v-if="paidConfirmedFlash" role="status" class="confirm-banner confirm-banner--success">
        <strong>{{ t('付款已确认', 'Payment Confirmed') }}</strong>
        <span class="confirm-banner-sub">{{ t('支付状态已更新，你购买的方案已经生效。', 'Your payment has been verified and your license is now active.') }}</span>
      </div>
      <div v-else-if="burstSyncActive && order?.status === 'pending'" role="status" class="confirm-banner confirm-banner--sync">
        <strong>{{ t('正在确认支付结果…', 'Confirming payment status…') }}</strong>
        <span class="confirm-banner-sub">{{ t('通常几秒即可完成，请稍候。', 'This usually takes a few seconds, please wait.') }}</span>
      </div>
      <div v-else-if="order?.status === 'pending'" class="confirm-banner confirm-banner--hint">
        <strong>{{ t('等待付款', 'Awaiting Payment') }}</strong>
        <span class="confirm-banner-sub">{{ t('完成付款后返回本页，状态会自动更新。', 'Return to this page after checkout and status will update automatically.') }}</span>
      </div>

      <div v-if="loading" class="loading">
        <div class="spinner"></div>
        <p>{{ t('加载订单信息...', 'Loading order details...') }}</p>
      </div>

      <div v-if="error" class="error-section">
        <div class="error-icon">!</div>
        <h2 class="error-title">{{ t('加载失败', 'Failed to Load') }}</h2>
        <p class="error-desc">{{ error }}</p>
        <router-link to="/plans" class="btn btn-primary">{{ t('返回套餐页', 'Back to Plans') }}</router-link>
      </div>

      <template v-else-if="order">
        <div v-if="transientWarning" role="status" class="transient-warning">
          {{ transientWarning }}
        </div>

        <!-- 订单信息 -->
        <div class="order-info">
          <div class="order-field">
            <span class="label">{{ t('订单号', 'Order ID') }}</span>
            <span class="value">{{ order.out_trade_no }}</span>
          </div>
          <div class="order-field">
            <span class="label">{{ t('商品', 'Item') }}</span>
            <span class="value">{{ order.subject }}</span>
          </div>
          <div class="order-field">
            <span class="label">{{ t('金额', 'Amount') }}</span>
            <span class="value price">{{ formattedAmount }}</span>
          </div>
          <div class="order-field">
            <span class="label">{{ t('状态', 'Status') }}</span>
            <span :class="['value', 'status', `status-${order.status}`]">
              {{ statusText(order.status) }}
            </span>
          </div>
          <div v-if="order.pay_type" class="order-field">
            <span class="label">{{ t('下单方式', 'Method') }}</span>
            <span class="value">{{ payTypeLabel(order.pay_type) }}</span>
          </div>
        </div>

        <!-- 浏览器跳转支付（alipay page/wap 或 stripe_checkout） -->
        <div v-if="order.status === 'pending' && !qrCode" class="pending-redirect-section">
          <p class="pending-redirect-title">{{ t('等待付款', 'Awaiting Payment') }}</p>
          <p class="pending-redirect-desc">
            {{
              isStripeOrder
                ? t('请在 Stripe 支付页面完成付款后返回本页，状态会自动更新；如未更新请点击“更新支付结果”。', 'Complete card payment in Stripe and return here. Click "Refresh Status" if it does not update automatically.')
                : t('请在支付宝完成付款后返回本页，我们会自动更新结果。如果状态没有变化，请点击“更新支付结果”。', 'Complete payment in Alipay and return here. Click "Refresh Status" if needed.')
            }}
          </p>
          <div class="pending-redirect-actions">
            <button type="button" class="btn btn-primary" :disabled="refreshing" @click="manualRefreshStatus">
              {{ refreshing ? t('正在更新…', 'Refreshing…') : t('更新支付结果', 'Refresh Status') }}
            </button>
            <button type="button" class="btn btn-ghost" :disabled="refreshing" @click="retryPayment">
              {{ isStripeOrder ? t('重新打开 Stripe 支付', 'Reopen Stripe Checkout') : t('重新打开支付宝', 'Reopen Alipay') }}
            </button>
          </div>
          <p class="pending-redirect-foot">{{ t('长时间未更新？请确认当前登录账号与下单账号一致，或凭订单号联系客服。', 'Taking too long? Confirm you are signed into the same account or contact support@xiu-ci.com.') }}</p>
        </div>

        <!-- 二维码展示（precreate 模式） -->
        <div v-if="qrCode && order.status === 'pending'" class="qr-section">
          <p class="qr-hint">{{ order.pay_type === 'wechat_native' ? t('使用微信扫码付款', 'Scan with WeChat Pay') : t('使用支付宝扫码付款', 'Scan with Alipay') }}</p>
          <div class="qr-wrapper">
            <img v-if="qrImageUrl" class="qr-img" :src="qrImageUrl" width="280" height="280" :alt="`${order.pay_type === 'wechat_native' ? 'WeChat' : 'Alipay'} QR`" />
          </div>
          <p v-if="isExpired" class="qr-expired-hint">
            {{ t('订单已超时未支付。', 'Order expired before payment.') }}
            <button type="button" class="btn-retry" @click="retryPayment">{{ t('重新支付', 'Retry Payment') }}</button>
            <router-link :to="planSelectionRoute" class="link-muted">{{ t('或返回方案页', 'or return to plans') }}</router-link>
          </p>
          <p v-else class="qr-waiting">{{ t('付款完成后会自动更新', 'Updates automatically after payment') }}</p>
        </div>

        <!-- 已支付成功 -->
        <div v-if="order.status === 'paid'" class="success-section">
          <div class="success-icon">✓</div>
          <h2 class="success-title">{{ t('支付成功', 'Payment Successful') }}</h2>
          <p v-if="isCustomDeliveryOrder" class="success-desc">{{ t('定制交付收款已确认，生产员工将自动开始本次新增开发。', 'Custom delivery payment confirmed. Implementation will start automatically.') }}</p>
          <p v-else-if="isAccountLicenseOrder" class="success-desc">{{ t('下载并打开 XCAGI 企业版，使用本次下单账号登录。已经安装的客户可直接打开应用。', 'Download and open XCAGI Desktop, then sign in with this account to activate your license.') }}</p>
          <p v-else class="success-desc">{{ t('你购买的内容已到账，可以开始使用。', 'Your purchased item is active and ready to use.') }}</p>
          <div class="success-actions">
            <router-link v-if="isCustomDeliveryOrder" to="/deliveries" class="btn btn-primary">{{ t('返回我的交付', 'Back to Deliveries') }}</router-link>
            <a v-else-if="isAccountLicenseOrder" :href="isEn ? '/en-download.html' : '/download'" class="btn btn-primary">{{ t('下载 XCAGI 企业版', 'Download XCAGI Desktop') }}</a>
            <router-link to="/wallet" class="btn btn-primary">{{ t('查看订单与账户', 'View Orders & Wallet') }}</router-link>
            <router-link :to="{ name: 'wallet-purchased' }" class="btn btn-ghost">{{ t('查看已购内容', 'Purchased Items') }}</router-link>
            <router-link :to="planSelectionRoute" class="btn btn-ghost">{{ t('继续选购', 'Continue Browsing') }}</router-link>
          </div>
          <p class="refund-hint">
            {{ t('如需退款，可', 'Need a refund? ') }}
            <router-link :to="{ name: 'refunds', query: { order_no: order.out_trade_no } }" class="refund-link">{{ t('提交退款申请', 'Submit a refund request') }}</router-link>
            {{ t('，处理进度会显示在钱包资金账户中。', ' and track progress in your Wallet.') }}
          </p>
        </div>

        <!-- 支付失败 -->
        <div v-if="order.status === 'failed'" class="failed-section">
          <p>{{ t('支付失败', 'Payment Failed') }}</p>
          <router-link :to="planSelectionRoute" class="btn btn-primary">{{ t('重新下单', 'Place New Order') }}</router-link>
        </div>

        <!-- 已关闭 -->
        <div v-if="order.status === 'closed'" class="closed-section">
          <p>{{ t('订单已关闭', 'Order Closed') }}</p>
          <button type="button" class="btn btn-primary" @click="retryPayment">{{ t('重新支付', 'Retry Payment') }}</button>
          <router-link :to="planSelectionRoute" class="btn btn-ghost">{{ t('返回方案页', 'Back to Plans') }}</router-link>
        </div>
      </template>

      <div v-else class="not-found">
        <p>{{ t('订单不存在', 'Order not found') }}</p>
        <router-link to="/plans" class="btn btn-ghost">{{ t('返回套餐页', 'Back to Plans') }}</router-link>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
// 拆分后本文件为组装入口（façade）：逻辑在 ./payment-checkout/，样式在 ./payment-checkout/payment-checkout.css。
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { usePaymentCheckout } from './payment-checkout/usePaymentCheckout'
import { useMarketLocale } from '../i18n/marketLocale'

const route = useRoute()
const router = useRouter()
const { isEn, t } = useMarketLocale()

const {
  order,
  loading,
  error,
  transientWarning,
  qrCode,
  refreshing,
  burstSyncActive,
  paidConfirmedFlash,
  isAccountLicenseOrder,
  isCustomDeliveryOrder,
  planSelectionRoute,
  qrImageUrl,
  isExpired,
  orderParamId,
  fetchOrder,
  pollOrder,
  statusText,
  payTypeLabel,
  manualRefreshStatus,
  retryPayment,
  refetchVisiblePending,
  looksLikeAlipayReturnQuery,
} = usePaymentCheckout({ route, router })

const isStripeOrder = computed(
  () => String(order.value?.pay_type || '').toLowerCase() === 'stripe_checkout' || String(order.value?.pay_channel || '').toLowerCase() === 'stripe',
)

const formattedAmount = computed(() => {
  const o = order.value
  if (!o) return ''
  if (String(o.currency || '').toLowerCase() === 'usd' && o.usd_amount) {
    return `$${o.usd_amount} USD`
  }
  return `¥${o.total_amount}`
})
</script>

<style scoped src="./payment-checkout/payment-checkout.css"></style>
