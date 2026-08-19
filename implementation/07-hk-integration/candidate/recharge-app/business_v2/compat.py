from __future__ import annotations

from typing import Any

from .router import Authorize, Unauthorized, create_router
from .service import BusinessService


def install_business_v2(
    app: Any,
    service: BusinessService,
    authorize: Authorize,
    unauthorized: Unauthorized | None = None,
) -> Any:
    """Mount the isolated router without initializing data or starting workers."""

    include_router = getattr(app, "include_router", None)
    if not callable(include_router):
        raise TypeError("app must provide include_router(router)")
    router = create_router(service, authorize, unauthorized)
    include_router(router)
    return router


__all__ = ["install_business_v2"]
