"""Entrypoint so `python run.py` starts the app with sane defaults."""

import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8790")),
        reload=os.environ.get("RELOAD", "1") == "1",
    )
