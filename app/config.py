import os

from dotenv import load_dotenv

load_dotenv()

MODEL = os.getenv("HERMES_MODEL", "claude-opus-5-5")
DB_PATH = os.getenv("HERMES_DB_PATH", "hermes.db")
MIN_N = int(os.getenv("HERMES_MIN_N", "100"))  # min denominator per arm for a firm verdict
