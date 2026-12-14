import json
import logging
from time import perf_counter
from uuid import uuid4

from fastapi import Request

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("requests")


async def log_request(request: Request, call_next):
    start = perf_counter()
    request_id = request.headers.get("X-Request-ID") or str(uuid4())
    request.state.request_id = request_id
    status = 500
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        status = response.status_code
        return response
    finally:
        logger.info(json.dumps({
            "event": "http_request",
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status": status,
            "duration_ms": round((perf_counter() - start) * 1000, 2),
        }))
