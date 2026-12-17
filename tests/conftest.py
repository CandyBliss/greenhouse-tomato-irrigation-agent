"""Keep tests hermetic: no SQLite file, no run log, no model calls."""

import os

os.environ["IRRIGATION_DB_PATH"] = ""
os.environ["IRRIGATION_LOG_FILE"] = ""
os.environ["LLM_ENABLED"] = "false"
