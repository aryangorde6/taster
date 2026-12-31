"""The outside services a decision needs, whatever connection they are reached through."""

from __future__ import annotations

from typing import Protocol


class ServiceError(Exception):
    """A service didn't answer. A check that ends this way counts as "not known", never as "fine"."""

    def __init__(self, service: str, message: str, *, attempts: int = 1, known: dict | None = None):
        super().__init__(f"{service}: {message}")
        self.service, self.message, self.attempts = service, message, attempts
        self.known = known or {}  # the part that did get an answer: a known hole counts, whatever else is missing


class LimitReached(ServiceError):
    """No credits left, or a daily limit of our own. The message is ours, so anyone may read it."""


class Refused(ServiceError):
    """Produck doesn't accept the key. Trying again or another way doesn't help; a person has to look at it."""


class Services(Protocol):
    def holes(self, packages: list[tuple[str, str]]) -> dict[tuple[str, str], list[dict]]:
        """OSV records for each (name, version) in the selected registry."""

    def repository(self, owner: str, name: str) -> dict | None:
        """GitHub's record of one repository, or None when there is no such repository."""

    def page(self, url: str) -> tuple[int, str]:
        """A web page as (status, text), read through Firecrawl."""

    def readme(self, owner: str, name: str) -> str:
        """A repository's README, straight from GitHub. The second source when Firecrawl gives no answer."""

    def moves(self, name: str) -> list[dict]:
        """GitHub pages about projects that stopped using a library: title, url and text, found through Exa."""

    def repositories(self, names: list[str]) -> list[dict]:
        """GitHub's name, stars, language and fork for each "owner/name" that exists."""
