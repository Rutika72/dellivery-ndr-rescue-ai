from fastapi import FastAPI

app = FastAPI(title="Dellivery NDR Rescue", version="0.1.0")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
