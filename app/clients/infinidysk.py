from app.clients.common import ContractError, get_json, records, redact
from app.domain import Download


class InfiniDysk:
    category_fields = {"queue": "cat", "history": "category"}
    page_fields = {"queue": "limit", "history": "pageSize"}

    def __init__(self, http, settings):
        self.http = http
        self.base = settings.infini_url
        self.key = settings.infini_key
        self.auth = settings.infini_auth
        self.category = settings.category
        self.secrets = settings.secrets

    async def page(self, mode, start=0, limit=100):
        if mode not in {"queue", "history", "version"}:
            raise ValueError("Unsupported SAB read mode")
        if not self.base or not self.key:
            raise ContractError("InfiniDysk URL or key is unset")
        params = {"mode": mode, "output": "json"}
        headers = {}
        if mode != "version":
            params.update(start=start)
            params[self.page_fields[mode]] = limit
            if self.auth == "query":
                params["apikey"] = self.key
            else:
                headers["X-Api-Key"] = self.key
        body = await get_json(self.http, self.base + "/api", params=params, headers=headers)
        if not isinstance(body, dict) or body.get("status") is False:
            raise ContractError("Unrecognized SAB response or invalid key")
        return redact(body, self.secrets)

    async def scan(self, mode, size=100):
        collected = []
        pages = set()
        start = 0
        for _ in range(1000):
            body = await self.page(mode, start, size)
            wrapper = body.get(mode)
            if not isinstance(wrapper, dict):
                raise ContractError(f"Missing SAB {mode} object")
            slots = records(wrapper.get("slots"))
            if not slots:
                if type(wrapper.get("noofslots")) is int and start < wrapper["noofslots"]:
                    raise ContractError("SAB pagination ended before the reported total")
                return collected
            ids = tuple(row.get("nzo_id") if isinstance(row.get("nzo_id"), str) else "" for row in slots)
            if ids in pages:
                raise ContractError("SAB pagination repeated a page")
            pages.add(ids)
            for row in slots:
                if row.get(self.category_fields[mode]) != self.category:
                    continue
                job_id, name, status = row.get("nzo_id"), row.get("name") or row.get("filename"), row.get("status")
                if not all(isinstance(value, str) and value for value in (job_id, name, status)):
                    raise ContractError("Dedicated-category SAB row is missing identity or status")
                path = row.get("storage")
                completed = row.get("completed")
                collected.append(Download(
                    job_id, name, self.category, status, path if isinstance(path, str) else "",
                    completed if type(completed) is int and completed > 0 else None, row,
                ))
            start += len(slots)
        raise ContractError("SAB pagination exceeded its safety limit")
