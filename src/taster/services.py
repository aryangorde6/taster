"""The outside services a decision needs, whatever connection they are reached through."""

from __future__ import annotations

from typing import Protocol


class ServiceError(Exception):
    """A service didn't answer. A check that ends this way counts as "not known", never as "fine"."""

    def __init__(self, service: str, message: str, *, attempts: int = 1):
        super().__init__(f"{service}: {message}")
        self.service, self.message, self.attempts = service, message, attempts


class Services(Protocol):
    def holes(self, packages: list[tuple[str, str]]) -> dict[tuple[str, str], list[dict]]:
        """OSV records for each (name, version) on PyPI."""

    def repository(self, owner: str, name: str) -> dict | None:
        """GitHub's record of one repository, or None when there is no such repository."""

    def page(self, url: str) -> tuple[int, str]:
        """A web page as (status, text), read through Firecrawl."""
