"""Gemini AI Full Video Editor package."""

from . import i18n as _i18n

# Every tool imports this package, so the Vietnamese/English UI switch is set up once here.
_i18n.install()

from .models import (
    Asset,
    Cue,
    DemoInsert,
    DemoMoment,
    EditPlan,
    EditSegment,
    MediaInfo,
    RunConfig,
    SemanticAlignment,
)

__all__ = [
    "Asset",
    "Cue",
    "DemoInsert",
    "DemoMoment",
    "EditPlan",
    "EditSegment",
    "MediaInfo",
    "RunConfig",
    "SemanticAlignment",
]
