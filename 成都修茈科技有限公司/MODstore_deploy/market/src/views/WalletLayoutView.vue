<template>
  <div class="wallet-layout">
    <nav class="wallet-tabs" aria-label="钱包分区">
      <router-link :to="{ name: 'wallet' }" class="wallet-tab">资金与记录</router-link>
      <router-link :to="{ name: 'wallet-purchased' }" class="wallet-tab">已购资产</router-link>
      <router-link to="/wallet/earnings" class="wallet-tab">上架分成</router-link>
    </nav>
    <router-view />
  </div>
</template>

<style scoped>
.wallet-layout { width:100%; padding:0 clamp(12px,3.5vw,40px); box-sizing:border-box; }
.wallet-tabs { display:flex; gap:4px; margin-bottom:20px; flex-wrap:wrap; border-bottom:1px solid var(--color-border-subtle); }
.wallet-tab {
  padding:10px clamp(6px,2vw,16px) 12px; font-size:14px; font-weight:500; color:var(--color-text-secondary);
  text-decoration:none; border-bottom:2px solid transparent; margin-bottom:-1px;
  transition:color .15s,border-color .15s;
}
.wallet-tab:is(:hover,[aria-current="page"]) { color:var(--color-text-primary); }
.wallet-tab[aria-current="page"] { border-bottom-color:var(--color-primary); }
@media (max-width:768px) { .wallet-tabs { padding-inline-start:44px; } }
</style>
