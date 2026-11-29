"""Modular FastAPI routers and gamification/realtime helpers for Solabort."""

from routers.gamification import router as gamification_router
from routers.realtime import router as realtime_router

__all__ = ["gamification_router", "realtime_router"]
