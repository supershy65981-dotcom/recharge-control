from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping

from .cdk_domain import (
    CdkDomainError,
    CdkNotFound,
    DuplicateCode,
    IdempotencyConflict as CdkIdempotencyConflict,
    InvalidCategory as CdkInvalidCategory,
    InvalidCode,
    InvalidDeadline,
    InvalidState,
    InvalidStatus as CdkInvalidStatus,
    LockNotExpired,
    OrderNotFound as CdkOrderNotFound,
    OutOfStock,
)
from .order_queue import (
    IdempotencyConflict as QueueIdempotencyConflict,
    ImmutableOrderConflict,
    InvalidCategory as QueueInvalidCategory,
    InvalidStatus as QueueInvalidStatus,
    InvalidTransition,
    OrderNotFound as QueueOrderNotFound,
    OrderQueueError,
)
from .service import (
    BusinessService,
    BusinessV2Error,
    CONTRACT_VERSION,
    SagaConflict,
    SagaIncomplete,
)

try:
    from fastapi import APIRouter, Request
    from fastapi.responses import JSONResponse
except ImportError:  # The offline acceptance runtime intentionally has no FastAPI.
    APIRouter = None  # type: ignore[assignment]
    Request = Any  # type: ignore[assignment,misc]
    JSONResponse = None  # type: ignore[assignment]


API_PREFIX = "/api/business-v2"
ROUTE_SPECS = (
    ("GET", f"{API_PREFIX}/health", False),
    ("POST", f"{API_PREFIX}/admin/cdks/generate", True),
    ("POST", f"{API_PREFIX}/admin/cdks/plus/page", True),
    ("POST", f"{API_PREFIX}/admin/cdks/pro_5x/page", True),
    ("POST", f"{API_PREFIX}/admin/cdks/pro_20x/page", True),
    ("POST", f"{API_PREFIX}/admin/cdks/all/page", True),
    ("POST", f"{API_PREFIX}/admin/cdks/inventory", True),
    ("POST", f"{API_PREFIX}/admin/cdks/disable", True),
    ("POST", f"{API_PREFIX}/store/lock", True),
    ("POST", f"{API_PREFIX}/store/issue", True),
    ("POST", f"{API_PREFIX}/store/release", True),
    ("POST", f"{API_PREFIX}/processing/submit", True),
    ("POST", f"{API_PREFIX}/processing/saga", True),
    ("POST", f"{API_PREFIX}/processing/redeem", True),
    ("POST", f"{API_PREFIX}/queue/orders", True),
    ("POST", f"{API_PREFIX}/queue/pending", True),
    ("POST", f"{API_PREFIX}/queue/order", True),
    ("POST", f"{API_PREFIX}/queue/pause", True),
    ("POST", f"{API_PREFIX}/queue/cancel", True),
)
_ROUTE_INDEX = {path: (method, protected) for method, path, protected in ROUTE_SPECS}
_CATEGORY_PAGE_PATHS = {
    f"{API_PREFIX}/admin/cdks/plus/page": "plus",
    f"{API_PREFIX}/admin/cdks/pro_5x/page": "pro_5x",
    f"{API_PREFIX}/admin/cdks/pro_20x/page": "pro_20x",
}

Authorize = Callable[[Request], bool]
Unauthorized = Callable[[], Any]


@dataclass(frozen=True, slots=True)
class HttpResult:
    status_code: int
    payload: Mapping[str, object]


class StrictJsonError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class BusinessHttpApi:
    """Dependency-free HTTP contract used by FastAPI and offline tests."""

    def __init__(self, service: BusinessService) -> None:
        self._service = service

    def dispatch(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
        *,
        authorized: bool,
    ) -> HttpResult:
        route = _ROUTE_INDEX.get(path)
        if route is None:
            return self._error(404, "not_found", "resource not found")
        expected_method, protected = route
        if method.upper() != expected_method:
            return self._error(405, "method_not_allowed", "method not allowed")
        if protected and not authorized:
            return self._error(401, "unauthorized", "unauthorized")

        if not protected and path == f"{API_PREFIX}/health":
            return HttpResult(
                200,
                {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "database_role": "isolated_business_v2",
                    "automatic_scheduling": False,
                    "execution_integration": False,
                    "legacy_worker_integration": False,
                },
            )

        try:
            data = self._strict_json(headers, body)
            payload = self._dispatch_payload(path, data)
            return HttpResult(200, self._ok(payload))
        except BaseException as error:
            return self._error_result(error)

    def _dispatch_payload(
        self, path: str, data: dict[str, object]
    ) -> Mapping[str, object]:
        if path == f"{API_PREFIX}/admin/cdks/generate":
            self._fields(data, {"category", "count"})
            batch = self._service.generate_codes(
                self._text(data, "category"), self._integer(data, "count")
            )
            return {"batch": asdict(batch)}

        category = _CATEGORY_PAGE_PATHS.get(path)
        if category is not None:
            self._fields(data, set(), {"status", "limit", "offset"})
            return {
                "page": self._service.cdk_category_page(
                    category,
                    status=self._optional_text(data, "status"),
                    limit=self._optional_integer(data, "limit", 50),
                    offset=self._optional_integer(data, "offset", 0),
                )
            }

        if path == f"{API_PREFIX}/admin/cdks/all/page":
            self._fields(data, set(), {"category", "status", "limit", "offset"})
            return {
                "page": self._service.cdk_all_page(
                    category=self._optional_text(data, "category"),
                    status=self._optional_text(data, "status"),
                    limit=self._optional_integer(data, "limit", 50),
                    offset=self._optional_integer(data, "offset", 0),
                )
            }

        if path == f"{API_PREFIX}/admin/cdks/inventory":
            self._fields(data, set(), {"category"})
            return {
                "inventory": list(
                    self._service.inventory(self._optional_text(data, "category"))
                )
            }

        if path == f"{API_PREFIX}/admin/cdks/disable":
            self._fields(data, {"cdk_id", "reason", "idempotency_key"})
            return {
                "cdk": self._service.disable_cdk(
                    self._integer(data, "cdk_id"),
                    self._text(data, "reason"),
                    self._text(data, "idempotency_key"),
                )
            }

        if path == f"{API_PREFIX}/store/lock":
            self._fields(
                data,
                {"store_order_ref", "category", "lock_deadline", "idempotency_key"},
            )
            return {
                "lock": self._service.lock_store_order(
                    self._text(data, "store_order_ref"),
                    self._text(data, "category"),
                    self._number(data, "lock_deadline"),
                    self._text(data, "idempotency_key"),
                )
            }

        if path == f"{API_PREFIX}/store/issue":
            self._fields(data, {"store_order_ref", "idempotency_key"})
            return {
                "issue": self._service.issue_store_order(
                    self._text(data, "store_order_ref"),
                    self._text(data, "idempotency_key"),
                )
            }

        if path == f"{API_PREFIX}/store/release":
            self._fields(data, {"store_order_ref", "idempotency_key"})
            return {
                "release": self._service.release_store_order(
                    self._text(data, "store_order_ref"),
                    self._text(data, "idempotency_key"),
                )
            }

        if path == f"{API_PREFIX}/processing/submit":
            self._fields(
                data,
                {"raw_cdk", "processing_order_ref", "idempotency_key"},
            )
            return {
                "submission": asdict(
                    self._service.submit_cdk(
                        self._text(data, "raw_cdk"),
                        self._text(data, "processing_order_ref"),
                        self._text(data, "idempotency_key"),
                    )
                )
            }

        if path == f"{API_PREFIX}/processing/saga":
            self._fields(data, {"processing_order_ref"})
            return {
                "saga": asdict(
                    self._service.saga(self._text(data, "processing_order_ref"))
                )
            }

        if path == f"{API_PREFIX}/processing/redeem":
            self._fields(
                data,
                {"processing_order_ref", "success_fact_ref", "idempotency_key"},
            )
            return {
                "redemption": self._service.redeem_cdk(
                    self._text(data, "processing_order_ref"),
                    self._text(data, "success_fact_ref"),
                    self._text(data, "idempotency_key"),
                )
            }

        if path == f"{API_PREFIX}/queue/orders":
            self._fields(data, set(), {"category", "status", "limit", "offset"})
            return {
                "orders": list(
                    self._service.queue_orders(
                        category=self._optional_text(data, "category"),
                        status=self._optional_text(data, "status"),
                        limit=self._optional_integer(data, "limit", 1000),
                        offset=self._optional_integer(data, "offset", 0),
                    )
                )
            }

        if path == f"{API_PREFIX}/queue/pending":
            self._fields(data, set(), {"category", "limit"})
            return {
                "orders": list(
                    self._service.pending_queue(
                        category=self._optional_text(data, "category"),
                        limit=self._optional_integer(data, "limit", 1000),
                    )
                )
            }

        if path == f"{API_PREFIX}/queue/order":
            self._fields(data, {"processing_order_ref"})
            return {
                "order": self._service.order_queue_projection(
                    self._text(data, "processing_order_ref")
                )
            }

        manual = {
            f"{API_PREFIX}/queue/pause": self._service.pause_order,
            f"{API_PREFIX}/queue/cancel": self._service.cancel_order,
        }.get(path)
        if manual is not None:
            self._fields(data, {"processing_order_ref", "request_id"})
            return {
                "order": manual(
                    self._text(data, "processing_order_ref"),
                    self._text(data, "request_id"),
                )
            }
        raise KeyError("route was not found")

    @staticmethod
    def _strict_json(headers: Mapping[str, str], body: bytes) -> dict[str, object]:
        content_type = next(
            (value for key, value in headers.items() if key.lower() == "content-type"),
            "",
        )
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise StrictJsonError("Content-Type must be application/json", 415)
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as error:
            raise StrictJsonError("request body must be UTF-8 JSON") from error

        def object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, value in pairs:
                if key in result:
                    raise StrictJsonError("request body contains duplicate fields")
                result[key] = value
            return result

        try:
            value = json.loads(
                text,
                object_pairs_hook=object_pairs,
                parse_constant=lambda _value: (_ for _ in ()).throw(
                    StrictJsonError("request body contains a non-finite number")
                ),
            )
        except StrictJsonError:
            raise
        except (json.JSONDecodeError, ValueError) as error:
            raise StrictJsonError("request body must be valid JSON") from error
        if type(value) is not dict:
            raise StrictJsonError("request body must be a JSON object")
        return value

    @staticmethod
    def _fields(
        data: Mapping[str, object],
        required: set[str],
        optional: set[str] | None = None,
    ) -> None:
        optional = optional or set()
        keys = set(data)
        missing = required - keys
        extra = keys - required - optional
        if missing:
            raise StrictJsonError(f"missing fields: {', '.join(sorted(missing))}")
        if extra:
            raise StrictJsonError(f"unexpected fields: {', '.join(sorted(extra))}")

    @staticmethod
    def _text(data: Mapping[str, object], field: str) -> str:
        value = data[field]
        if type(value) is not str or not value.strip():
            raise StrictJsonError(f"{field} must be a non-empty string")
        return value

    @classmethod
    def _optional_text(cls, data: Mapping[str, object], field: str) -> str | None:
        if field not in data or data[field] is None:
            return None
        return cls._text(data, field)

    @staticmethod
    def _integer(data: Mapping[str, object], field: str) -> int:
        value = data[field]
        if type(value) is not int:
            raise StrictJsonError(f"{field} must be an integer")
        return value

    @classmethod
    def _optional_integer(
        cls, data: Mapping[str, object], field: str, default: int
    ) -> int:
        if field not in data:
            return default
        return cls._integer(data, field)

    @staticmethod
    def _number(data: Mapping[str, object], field: str) -> int | float:
        value = data[field]
        if type(value) not in {int, float} or not math.isfinite(value):
            raise StrictJsonError(f"{field} must be a finite number")
        return value

    @staticmethod
    def _ok(payload: Mapping[str, object]) -> Mapping[str, object]:
        return {"ok": True, "contract_version": CONTRACT_VERSION, **payload}

    @staticmethod
    def _error(status: int, code: str, message: str) -> HttpResult:
        return HttpResult(
            status,
            {
                "ok": False,
                "contract_version": CONTRACT_VERSION,
                "error_code": code,
                "message": message,
            },
        )

    def _error_result(self, error: BaseException) -> HttpResult:
        if isinstance(error, StrictJsonError):
            return self._error(error.status_code, "invalid_request", str(error))
        if isinstance(
            error,
            (
                CdkInvalidCategory,
                CdkInvalidStatus,
                InvalidCode,
                InvalidDeadline,
                QueueInvalidCategory,
                QueueInvalidStatus,
                TypeError,
                ValueError,
            ),
        ):
            return self._error(400, "invalid_request", str(error))
        if isinstance(error, (CdkNotFound, CdkOrderNotFound, QueueOrderNotFound, KeyError)):
            return self._error(404, "not_found", "resource not found")
        if isinstance(
            error,
            (
                CdkIdempotencyConflict,
                QueueIdempotencyConflict,
                ImmutableOrderConflict,
                InvalidState,
                InvalidTransition,
                LockNotExpired,
                OutOfStock,
                DuplicateCode,
                SagaConflict,
            ),
        ):
            return self._error(409, "conflict", str(error))
        if isinstance(error, SagaIncomplete):
            payload = dict(
                self._error(
                    503,
                    "retryable_submission",
                    "submission is incomplete and may be retried",
                ).payload
            )
            payload["processing_order_ref"] = error.processing_order_ref
            payload["stage"] = error.stage
            return HttpResult(503, payload)
        if isinstance(error, (BusinessV2Error, CdkDomainError, OrderQueueError)):
            return self._error(500, "business_v2_error", "business v2 operation failed")
        return self._error(500, "internal_error", "internal business v2 error")


def create_router(
    service: BusinessService,
    authorize: Authorize,
    unauthorized: Unauthorized | None = None,
):
    if APIRouter is None or JSONResponse is None:
        raise RuntimeError("FastAPI is required to create the business v2 router")

    router = APIRouter(prefix=API_PREFIX, tags=["business-v2"])
    api = BusinessHttpApi(service)

    def make_endpoint(full_path: str, protected: bool):
        async def endpoint(request: Request):
            if protected and not authorize(request):
                if unauthorized is not None:
                    return unauthorized()
                result = BusinessHttpApi._error(401, "unauthorized", "unauthorized")
                return JSONResponse(dict(result.payload), status_code=result.status_code)
            result = api.dispatch(
                request.method,
                full_path,
                dict(request.headers),
                await request.body(),
                authorized=True,
            )
            return JSONResponse(dict(result.payload), status_code=result.status_code)

        return endpoint

    for method, full_path, protected in ROUTE_SPECS:
        relative_path = full_path[len(API_PREFIX) :]
        route_name = "business_v2_" + "_".join(
            part.replace("-", "_") for part in relative_path.split("/") if part
        )
        router.add_api_route(
            relative_path,
            make_endpoint(full_path, protected),
            methods=[method],
            name=route_name,
        )
    return router


__all__ = [
    "API_PREFIX",
    "BusinessHttpApi",
    "HttpResult",
    "ROUTE_SPECS",
    "StrictJsonError",
    "create_router",
]
