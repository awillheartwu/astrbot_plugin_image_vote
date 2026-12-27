"""Work catalogue and rating client."""
import asyncio
import json
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class ExternalConnector:
    def __init__(self, config):
        if not config.external_connector_enabled:
            raise ValueError("外部连接器未启用")
        self.base = config.external_connector_base_url.strip().rstrip("/")
        self._token = config.external_connector_token.strip()
        self.timeout = config.external_connector_timeout_seconds
        try:
            url = urlsplit(self.base)
            valid = (url.scheme in ("http", "https") and url.hostname and not url.username
                     and not url.password and not url.query and not url.fragment)
        except ValueError:
            valid = False
        if not valid or not self._token or any(c.isspace() for c in self._token):
            raise ValueError("请检查外部连接器地址与令牌")

    def _read(self, path, payload=None, idempotency_key=None):
        try:
            headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
            data = None
            if payload is not None:
                data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
                headers["Content-Type"] = "application/json"
                if idempotency_key:
                    headers["Idempotency-Key"] = idempotency_key
            request = Request(self.base + "/integrations/bot/" + path, data=data, headers=headers)
            with build_opener(_NoRedirect()).open(request, timeout=self.timeout) as response:
                data = response.read(4 * 1024 * 1024 + 1)
                if len(data) <= 4 * 1024 * 1024:
                    result = json.loads(data)
                    if isinstance(result, dict):
                        return result
        except HTTPError as exc:
            exc.close()
            raise ValueError("外部连接器请求失败（HTTP %d）" % exc.code) from None
        except Exception:
            raise ValueError("外部连接器请求失败，请检查配置或服务状态") from None
        raise ValueError("外部连接器返回数据无效或过大")

    async def _request(self, path, *args):
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._read, path, *args), self.timeout)
        except asyncio.TimeoutError:
            raise ValueError("外部连接器请求超时") from None

    async def match(self, work_id, query):
        params = {"workId": work_id} if work_id else {"q": query}
        return await self._request("works/match?" + urlencode({**params, "limit": 10}))

    async def characters(self, work_id):
        if work_id in (".", ".."):
            raise ValueError("无效作品编号")
        return await self._request("works/" + quote(work_id, safe="") + "/characters")

    async def sync_character_ratings(self, payload, idempotency_key=None):
        return await self._request("character-ratings/sync", payload, idempotency_key)
