"""HTTP calls for the QQ bot open platform.

Access tokens and the client secret stay in memory. Callers pass the secret
in from the environment at the edge; this module does not read a config value
that could be a raw key.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from qq_codex_bridge.qq_protocol import bot_token


class QQApiError(RuntimeError):
    pass


# Direct binary upload on the C2C file API is limited to 5MB.
C2C_BINARY_UPLOAD_LIMIT = 5 * 1024 * 1024


def build_token_body(app_id: str, client_secret: str) -> dict:
    return {"appId": app_id, "clientSecret": client_secret}


def build_group_text(content: str, msg_id: str | None, msg_seq: int | None) -> dict:
    body: dict = {"msg_type": 0, "content": content}
    if msg_id:
        body["msg_id"] = msg_id
        body["msg_seq"] = msg_seq or 1
    return body


def build_group_file(file_info: str, msg_id: str | None, msg_seq: int | None) -> dict:
    body: dict = {"msg_type": 7, "media": {"file_info": file_info}}
    if msg_id:
        body["msg_id"] = msg_id
        body["msg_seq"] = msg_seq or 1
    return body


def build_file_upload(filename: str, content: bytes) -> dict:
    return {
        "file_type": 4,
        "file_name": filename,
        "file_data": base64.b64encode(content).decode("ascii"),
        "srv_send_msg": False,
    }


class QQApi:
    def __init__(
        self,
        *,
        app_id: str,
        client_secret: str,
        api_base: str,
        token_url: str,
        opener: Callable[..., object] | None = None,
    ):
        self.app_id = app_id
        self._client_secret = client_secret
        self.api_base = api_base.rstrip("/")
        self.token_url = token_url
        self._opener = opener or urllib.request.urlopen
        self._token = ""
        self._expires_at = 0.0

    def access_token(self) -> str:
        if self._token and time.time() < self._expires_at:
            return self._token
        payload = json.dumps(build_token_body(self.app_id, self._client_secret)).encode("utf-8")
        request = urllib.request.Request(
            self.token_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        body = self._read_json(request)
        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            raise QQApiError("token response did not include access_token")
        expires_in = int(body.get("expires_in", 7200))
        self._token = token
        self._expires_at = time.time() + max(expires_in - 60, 30)
        return token

    def gateway_url(self) -> str:
        request = self._authorized(f"{self.api_base}/gateway")
        body = self._read_json(request)
        url = body.get("url")
        if not isinstance(url, str) or not url.startswith("wss://"):
            raise QQApiError("gateway response did not include a wss url")
        return url

    def send_text(self, group_openid: str, content: str, msg_id: str | None, msg_seq: int | None) -> None:
        self._send_text("groups", group_openid, content, msg_id, msg_seq)

    def send_c2c_text(self, user_openid: str, content: str, msg_id: str | None, msg_seq: int | None) -> None:
        self._send_text("users", user_openid, content, msg_id, msg_seq)

    def send_markdown_file(
        self,
        group_openid: str,
        filename: str,
        content: bytes,
        msg_id: str | None,
        msg_seq: int | None,
    ) -> None:
        self._send_file("groups", group_openid, filename, content, msg_id, msg_seq)

    def send_c2c_file(
        self,
        user_openid: str,
        filename: str,
        content: bytes,
        msg_id: str | None,
        msg_seq: int | None,
    ) -> None:
        """Upload and send a file in a private chat.

        The body matches the group upload. The path is `/v2/users/{openid}/files`
        and the returned file_info can only be posted to that private chat.
        """

        self._send_file("users", user_openid, filename, content, msg_id, msg_seq)

    def _send_text(
        self,
        scope: str,
        openid: str,
        content: str,
        msg_id: str | None,
        msg_seq: int | None,
    ) -> None:
        self._post(f"/v2/{scope}/{_quote(openid)}/messages", build_group_text(content, msg_id, msg_seq))

    def _send_file(
        self,
        scope: str,
        openid: str,
        filename: str,
        content: bytes,
        msg_id: str | None,
        msg_seq: int | None,
    ) -> None:
        uploaded = self._post(
            f"/v2/{scope}/{_quote(openid)}/files",
            build_file_upload(filename, content),
        )
        file_info = uploaded.get("file_info")
        if not isinstance(file_info, str) or not file_info:
            raise QQApiError("file upload did not return file_info")
        self._post(
            f"/v2/{scope}/{_quote(openid)}/messages",
            build_group_file(file_info, msg_id, msg_seq),
        )

    def _authorized(self, url: str) -> urllib.request.Request:
        return urllib.request.Request(
            url,
            headers={
                "Authorization": bot_token(self.access_token()),
                "Content-Type": "application/json",
                "X-Union-Appid": self.app_id,
            },
            method="GET",
        )

    def _post(self, path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            f"{self.api_base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": bot_token(self.access_token()),
                "Content-Type": "application/json",
                "X-Union-Appid": self.app_id,
            },
            method="POST",
        )
        return self._read_json(request)

    def _read_json(self, request: urllib.request.Request) -> dict:
        try:
            with self._opener(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise QQApiError(f"qq api http {exc.code}: {_scrub(detail, self._client_secret, self._token)}") from exc
        except urllib.error.URLError as exc:
            raise QQApiError("qq api network error") from exc
        try:
            body = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise QQApiError("qq api returned non-json") from exc
        if not isinstance(body, dict):
            raise QQApiError("qq api returned an unexpected body")
        return body


def _quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _scrub(text: str, *secrets: str) -> str:
    scrubbed = text
    for secret in secrets:
        if secret and len(secret) >= 8:
            scrubbed = scrubbed.replace(secret, "[redacted]")
    return scrubbed
