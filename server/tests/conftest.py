import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Tests must never hit real providers or read the developer's keys.
for name in list(os.environ):
    if name.endswith(("_APIKEY", "_API_KEY")) or name in ("DEVICE_KEYS", "ADMIN_KEY"):
        os.environ.pop(name)
os.environ["OPENROUTER_API_KEY"] = "test-key"
os.environ["DEVICE_KEYS"] = "esp32-test:dev-secret"
os.environ["ADMIN_KEY"] = "admin-secret"
os.environ["BASE_PATH"] = "/jarvis"  # every route must also work at the root
os.environ.setdefault("DATA_DIR", str(ROOT / ".pytest_cache" / "data"))
