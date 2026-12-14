from fastapi import FastAPI

from request_logging import log_request

app = FastAPI()
app.middleware("http")(log_request)


@app.get("/health")
async def health():
    return {"status": "ok"}
