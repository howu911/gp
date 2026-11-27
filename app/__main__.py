import uvicorn

from . import db

if __name__ == "__main__":
    cfg = db.load_config()
    uvicorn.run("app.main:app", host=cfg.get("host", "127.0.0.1"), port=int(cfg.get("port", 8000)))
