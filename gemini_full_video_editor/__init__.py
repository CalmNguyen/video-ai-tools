"""Gemini AI Full Video Editor package."""

from . import i18n as _i18n
from . import ui_fit as _ui_fit

# Every tool imports this package, so the Vietnamese/English UI switch and the
# small-screen window sizing are set up once here.
_i18n.install()
_ui_fit.install()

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
