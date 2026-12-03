import os
import sys
from pathlib import Path
sys.path.insert(0, ".")

value = os.environ.get("DATABASE_URL")
print("OS_ENV_DATABASE_URL", "SET" if value else "NOT_SET", (value or "").split("@")[-1])
env_file = Path(".env")
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if "DATABASE" in line.upper():
            key = line.split("=", 1)[0]
            print("DOTENV_LINE", key, "(active)" if not line.lstrip().startswith("#") else "(commented)")
from app.core.config import settings
print("EFFECTIVE_HOST_PORT_DB", settings.database_url.split("@")[-1])