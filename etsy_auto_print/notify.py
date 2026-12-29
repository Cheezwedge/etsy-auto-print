"""Failure notifications.

Held orders need a human; this makes sure a human finds out. Two backends,
either or both may be configured in [notify]:

- ntfy_url        — ntfy.sh (or a self-hosted server): subscribe to the
                     topic in the ntfy phone app.
- pushover_user_key + pushover_api_token — pushover.net: install the app,
                     log into your account, create an application token.

Unconfigured, notifications just go to the log.

Notification failures are deliberately swallowed (logged, never raised):
alerting must never break the pipeline it's alerting about.
"""

from __future__ import annotations

import logging

import requests

log = logging.getLogger("etsy-auto-print")

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"


class Notifier:
    def __init__(
        self,
        ntfy_url: str | None = None,
        pushover_user_key: str | None = None,
        pushover_api_token: str | None = None,
        on_order: bool = True,
    ):
        self.ntfy_url = ntfy_url
        self.pushover_user_key = pushover_user_key
        self.pushover_api_token = pushover_api_token
        # Whether a *successful* order is worth a push. On by default: the
        # label appearing on the printer is only a notification if you happen
        # to be standing next to it. A shop shipping all day can turn it off.
        self.on_order = on_order

    def send_order_ready(self, title: str, message: str) -> None:
        if self.on_order:
            self.send(title, message)

    def send_approval(self, title: str, message: str, url: str = "") -> None:
        """Ask the owner to approve a quoted label. Never includes secrets."""
        log.warning("NOTIFY: %s — %s", title, message)
        if self.ntfy_url:
            self._send_ntfy(title, message)
        if self.pushover_user_key and self.pushover_api_token:
            self._send_pushover(title, message, url=url, url_title="Review and approve")

    def send(self, title: str, message: str) -> None:
        log.warning("NOTIFY: %s — %s", title, message)
        if self.ntfy_url:
            self._send_ntfy(title, message)
        if self.pushover_user_key and self.pushover_api_token:
            self._send_pushover(title, message)

    def _send_ntfy(self, title: str, message: str) -> None:
        try:
            requests.post(
                self.ntfy_url,
                data=message.encode(),
                headers={"Title": title, "Priority": "high", "Tags": "package"},
                timeout=10,
            )
        except requests.RequestException as exc:
            log.error("ntfy delivery failed: %s", exc)

    def _send_pushover(
        self, title: str, message: str, url: str = "", url_title: str = ""
    ) -> None:
        payload = {
            "token": self.pushover_api_token,
            "user": self.pushover_user_key,
            "title": title,
            "message": message,
            "priority": 1,  # high priority: bypasses phone quiet hours
        }
        if url:
            payload["url"] = url
            payload["url_title"] = url_title or "Open"
        try:
            requests.post(
                PUSHOVER_URL,
                data=payload,
                timeout=10,
            )
        except requests.RequestException as exc:
            # Do not log the payload: it carries the Pushover secrets.
            log.error("Pushover delivery failed: %s", exc)
