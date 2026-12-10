"""Source plugins. Each one is enabled by a section under ``sources:`` in config.yml."""

from .base import LoginNeeded, NotConfigured, Source, SourceError, slug
from .github import GitHubSource
from .gmail import GmailSource
from .matter import MatterSource
from .outlook import OutlookSource
from .synology import SynologySource
from .unifi import UniFiSource

REGISTRY: dict[str, type[Source]] = {
    cls.name: cls
    for cls in (GitHubSource, UniFiSource, SynologySource, GmailSource, OutlookSource, MatterSource)
}

__all__ = ["REGISTRY", "Source", "SourceError", "NotConfigured", "LoginNeeded", "slug"]
