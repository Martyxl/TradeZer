from app.routers.tickers import router as tickers_router
from app.routers.news import router as news_router
from app.routers.summary import router as summary_router
from app.routers.admin import router as admin_router
from app.routers.history import router as history_router
from app.routers.stream import router as stream_router
from app.routers.stats import router as stats_router
from app.routers.bias import router as bias_router
from app.routers.valuation import router as valuation_router
from app.routers.auth import router as auth_router
from app.routers.journal import router as journal_router
from app.routers.discovery import router as discovery_router
from app.routers.gamma import router as gamma_router
from app.routers.regime import router as regime_router
from app.routers.dashboard import router as dashboard_router
from app.routers.smart_money import router as smart_money_router
from app.routers.billing import router as billing_router
from app.routers.investments import router as investments_router
from app.routers.darkpool import router as darkpool_router
from app.routers.fund import router as fund_router
from app.routers.marketstats import router as marketstats_router
from app.routers.ea import router as ea_router
from app.routers.help import router as help_router
from app.routers.mail import router as mail_router
from app.routers.monitor import router as monitor_router
from app.routers.investor import router as investor_router

__all__ = [
    "billing_router",
    "investments_router",
    "darkpool_router",
    "fund_router",
    "marketstats_router",
    "ea_router",
    "help_router",
    "mail_router",
    "monitor_router",
    "investor_router",
    "bias_router",
    "valuation_router",
    "auth_router",
    "journal_router",
    "discovery_router",
    "gamma_router",
    "regime_router",
    "dashboard_router",
    "smart_money_router",
    "tickers_router",
    "news_router",
    "summary_router",
    "admin_router",
    "history_router",
    "stream_router",
    "stats_router",
]
