"""Fault hooks scoped to an explicitly active drill."""

import os
from contextvars import ContextVar

_faults = ContextVar("chaos_faults", default=None)


def maybe_inject_fault(point_name, context=None):
    if not os.environ.get("CHAOS_DRILL_ID"):
        return None
    faults = _faults.get()
    if faults and point_name in faults:
        return faults[point_name](context)
    return None
