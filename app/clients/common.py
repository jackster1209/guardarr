import asyncio
import logging
from urllib.parse import quote, quote_plus

import httpx


class ContractError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def redact(value, secrets):
    if isinstance(value, str):
        for secret in sorted(set(secrets), key=len, reverse=True):
            for spelling in {secret, quote(secret, safe=""), quote_plus(secret)}:
                if spelling:
                    value = value.replace(spelling, "[redacted]")
        return value
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            redact(key, secrets): redact(item, secrets)
            for key, item in value.items()
            if key.lower().replace("-", "").replace("_", "") not in
            {"apikey", "xapikey", "authorization", "password", "token", "cookie", "secret", "url"}
        }
    return value


def shape(value):
    if isinstance(value, dict):
        return {key: shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


async def get_json(client, path, *, params=None, headers=None):
    for attempt in range(2):
        try:
            response = await client.get(path, params=params, headers=headers)
        except httpx.RequestError:
            if attempt == 0:
                await asyncio.sleep(0.15)
                continue
            raise ContractError("Service connection failed") from None
        if response.status_code in {429, 500, 502, 503, 504} and attempt == 0:
            await asyncio.sleep(0.15)
            continue
        if not 200 <= response.status_code < 300:
            raise ContractError(f"Service returned HTTP {response.status_code}", response.status_code)
        try:
            return response.json()
        except ValueError:
            raise ContractError("Service did not return JSON") from None


def new_http(transport=None):
    # HTTPX INFO logs include the SAB authentication query string.
    logging.getLogger("httpx").disabled = True
    logging.getLogger("httpcore").setLevel(logging.CRITICAL + 1)
    return httpx.AsyncClient(
        transport=transport, follow_redirects=False, trust_env=False,
        timeout=httpx.Timeout(12, connect=5), limits=httpx.Limits(max_connections=6),
    )


def records(value):
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ContractError("Expected a JSON array of objects")
    return value


def integer(record, name, minimum=1):
    value = record.get(name)
    if type(value) is not int or value < minimum:
        raise ContractError(f"Missing or invalid {name}")
    return value
