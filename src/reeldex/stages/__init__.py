"""Stage registry. Importing this package registers all built-in stages."""

from . import (  # noqa: F401
    asr,
    autophoto,
    extract,
    fetch,
    geocode,
    links,
    media,
    memory,
    notify,
    ocr,
    render,
    resolve,
    upsert,
    vision,
    website,
)  # fmt: skip
from .base import REGISTRY, STAGE_ORDER, PermanentError, StageContext, next_stage, register

__all__ = ["REGISTRY", "STAGE_ORDER", "PermanentError", "StageContext", "next_stage", "register"]
