import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["GP_NO_SCHEDULER"] = "1"
os.environ["GP_DB"] = str(Path(tempfile.mkdtemp()) / "test.db")
os.environ["GP_NO_BACKUP"] = "1"  # 测试里不在启动时自动备份,备份行为有专门的用例
