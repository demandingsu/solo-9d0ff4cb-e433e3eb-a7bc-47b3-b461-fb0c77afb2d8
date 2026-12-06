import os
import sys
import tempfile
from pathlib import Path

import pytest

# 必须在导入 app.db 之前指定一个测试用数据库路径（模块导入时读取环境变量）。
_TMP = Path(tempfile.mkdtemp(prefix="tt-pytest-"))
os.environ["APP_DB_PATH"] = str(_TMP / "pytest.db")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """每个测试一个全新的 SQLite 库，并以 TestClient 驱动完整 ASGI 应用。"""
    from fastapi.testclient import TestClient

    from app import db
    from app.main import app

    db_file = tmp_path / "test.db"
    monkeypatch.setattr(db, "DEFAULT_DB_PATH", db_file)
    db.init_db(db_file)

    with TestClient(app) as c:
        yield c
