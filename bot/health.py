"""
Health status file — atomic JSON write each poll cycle.

Allows external monitoring tools to inspect bot state without tailing logs.
"""
import json
import os
import time

import numpy as np

HEALTH_FILE = os.path.join("logs", "health.json")


class _NumpyEncoder(json.JSONEncoder):
    """Handle numpy types that json.dump can't serialize."""
    def default(self, obj):
        if isinstance(obj, np.bool_):
            return bool(obj)
        if isinstance(obj, (np.integer,)):
            return int(obj)
        if isinstance(obj, (np.floating,)):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        return super().default(obj)


def write_health(status: dict) -> None:
    """
    Atomically write the current bot status to logs/health.json.
    Adds timestamp fields automatically.
    Uses tempfile + rename for atomic write.
    """
    os.makedirs(os.path.dirname(HEALTH_FILE), exist_ok=True)

    payload = {
        **status,
        "timestamp": time.time(),
        "timestamp_human": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    tmp = HEALTH_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2, cls=_NumpyEncoder)
    os.replace(tmp, HEALTH_FILE)
