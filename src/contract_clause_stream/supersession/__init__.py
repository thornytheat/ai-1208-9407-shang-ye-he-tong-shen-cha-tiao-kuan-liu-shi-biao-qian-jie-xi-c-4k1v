"""Late-arriving supplemental agreement handling and prior-clause supersession."""

from .rules import SupersessionIntent, detect_supplement, normalize_target
from .service import SupersessionResult, SupersessionService

__all__ = [
    "SupersessionIntent",
    "SupersessionResult",
    "SupersessionService",
    "detect_supplement",
    "normalize_target",
]
