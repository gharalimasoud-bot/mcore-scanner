"""Native hourly release selector. Legacy entry points remain available for tests."""
import os

NATIVE = os.environ.get("MCORE_NATIVE_HOURLY", "0") == "1"
SETUP_TF = "1h" if NATIVE else "5m"
CONFIRM_TF = "15m" if NATIVE else "1m"
SOURCE_TF = "1h" if NATIVE else "15m"
REFERENCE_TF = SOURCE_TF
RSI_TFS = ("1h", "4h") if NATIVE else ("5m", "15m")
ELLIOTT_TFS = ("1h", "4h") if NATIVE else ("15m", "1h")
STRUCTURE_TFS = ("1h", "4h") if NATIVE else ("1h", "15m")
REQUIRED_TFS = ("15m", "1h", "4h", "1d") if NATIVE else ("5m", "15m", "1h", "4h", "1d")
TTL_MS = (12 if NATIVE else 4) * 3_600_000
