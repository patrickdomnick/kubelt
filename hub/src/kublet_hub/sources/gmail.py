"""Gmail unread count via IMAP ``STATUS INBOX (UNSEEN)`` with an app password."""

from __future__ import annotations

import asyncio
import imaplib
import re
from typing import Callable

from .base import Source, SourceError

UNSEEN = re.compile(rb"UNSEEN\s+(\d+)", re.I)


def parse_status(lines: list[bytes]) -> int:
    for line in lines:
        if isinstance(line, bytes):
            m = UNSEEN.search(line)
            if m:
                return int(m.group(1))
    raise SourceError(f"no UNSEEN in IMAP STATUS reply: {lines!r}")


class GmailSource(Source):
    name = "gmail"
    default_interval = 120.0
    imap_factory: Callable[[str, int], imaplib.IMAP4] = imaplib.IMAP4_SSL

    def _unseen(self, user: str, password: str) -> int:
        host = str(self.cfg.get("host", "imap.gmail.com"))
        port = int(self.cfg.get("port", 993))
        folder = str(self.cfg.get("folder", "INBOX"))
        imap = self.imap_factory(host, port)
        try:
            imap.login(user, password)
            typ, data = imap.status(folder, "(UNSEEN)")
            if typ != "OK":
                raise SourceError(f"IMAP STATUS failed: {typ}")
            return parse_status(data)
        except imaplib.IMAP4.error as exc:
            raise SourceError(f"IMAP: {exc}") from exc
        finally:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass

    async def poll(self) -> None:
        user = self.require("address", "GMAIL_ADDRESS")
        password = self.require("app_password", "GMAIL_APP_PASSWORD")
        count = await asyncio.to_thread(self._unseen, user, password)
        self.publish("gmail.unread", count, label="Gmail")
