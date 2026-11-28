import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["GP_NO_SCHEDULER"] = "1"
os.environ["GP_DB"] = str(Path(tempfile.mkdtemp()) / "test.db")
os.environ["GP_NO_BACKUP"] = "1"  # 测试里不在启动时自动备份,备份行为有专门的用例


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def no_valuation_network(monkeypatch):
    """所有测试默认不访问蛋卷估值接口;估值相关用例自己替换 fetch_all。"""
    from app import valuation
    monkeypatch.setattr(valuation, "fetch_all", lambda: {})
