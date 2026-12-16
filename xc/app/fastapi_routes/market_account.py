"""Register the market HTTP surface without initializing it in application workers."""

from fastapi import APIRouter

from app.application import market_account as account
from app.fastapi_routes.market_browser_handoff import router as browser_handoff_router

router = APIRouter(prefix="/api/market", tags=["market-account"])
router.get("/session-handoff")(account.market_session_handoff)
router.get("/membership-plans")(account.market_membership_plans)
router.post("/register")(account.market_register)
router.post("/login")(account.market_login)
router.post("/send-phone-code", deprecated=True)(account.market_send_phone_code)
router.post("/send-register-code")(account.market_send_register_code)
router.post("/login-with-phone-code", deprecated=True)(account.market_login_with_phone_code_route)
router.post("/account-sync")(account.market_account_sync)
router.post("/account-overview")(account.market_account_overview)
router.post("/llm-catalog")(account.market_llm_catalog_post)
router.get("/llm-catalog")(account.market_llm_catalog_get)
router.get("/payment/plans")(account.market_payment_plans)
router.post("/payment/checkout")(account.market_payment_checkout)
router.post("/payment/direct-checkout")(account.market_payment_direct_checkout)
router.get("/payment/orders")(account.market_payment_orders)
router.get("/payment/query/{out_trade_no}")(account.market_payment_query)
router.get("/wallet/overview")(account.market_wallet_overview)
router.get("/status")(account.market_status)
router.post("/dev-create-account")(account.market_dev_create_account)
router.include_router(browser_handoff_router)
