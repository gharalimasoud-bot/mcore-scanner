"""Entry thresholds for the paper accounts that use Comparison B's entry engine."""
import os

PROFILE = os.environ.get("MCORE_PAPER_PROFILE", "main")
DIRECTION_MINIMUM, OB_MINIMUM_EXCLUSIVE = {
    "main": (70.0, 60.0),
    "lab-c": (70.0, 60.0),
    "lab-a": (65.0, 60.0),
    "lab-b": (70.0, 65.0),
}[PROFILE]
