from app.core.application import App
from app.core.config.registry import SectionRegistry
from app.core.providers.bootstrap import BootstrapProvider
from app.providers import HuginnProvider


def registry() -> SectionRegistry:
    return App().build(BootstrapProvider(), HuginnProvider()).resolve(SectionRegistry)
