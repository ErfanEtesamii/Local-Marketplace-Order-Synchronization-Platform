"""Names of the enabled customer-order sources, without building any adapter."""
from __future__ import annotations

from src.config import settings


def configured_source_names() -> list[str]:
    """Same names and order as main.build_engine() - kept equal by a test."""
    names = ["tapsishop", "digikala", "basalam", "farazhonar"]
    if settings.snappshop.enabled:
        names.append("snappshop")
    if settings.snappshop2.enabled:
        names.append("snappshop2")
    if settings.digikala2.enabled:
        names.append("digikala2")
    return names
