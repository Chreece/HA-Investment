"""Small Android host for the integration's asynchronous command handlers."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import voluptuous as vol

OWNER = "device"
HOSTS = frozenset({
    "query1.finance.yahoo.com", "query2.finance.yahoo.com", "api.kraken.com",
    "api.frankfurter.dev", "stooq.com",
})


def now():
    return datetime.now().astimezone()


def encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


class Store:
    """The event loop runs off the UI thread. A successful write replaces one file."""
    def __init__(self, host, version, key):
        self.path = Path(host.root, key + ".json")
        self.version = version
        self.host = host

    def __class_getitem__(cls, _item):
        return cls

    async def async_load(self):
        if not self.path.exists():
            return None
        record = json.loads(self.path.read_bytes())
        if record["version"] != self.version or not isinstance(record["data"], dict):
            raise ValueError("Incompatible local data")
        return record["data"]

    async def async_save(self, data):
        temp = self.path.with_suffix(".tmp")
        try:
            with temp.open("w", encoding="utf-8") as target:
                target.write(encode({"version": self.version, "data": data}))
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp, self.path)
        except Exception:
            # The shared store mutates its in-memory dictionary before writing.
            # Block further use of that copy if a save fails.
            if self.path.name == "investment.portfolios.json":
                self.host.write_failed = True
            raise


class Response:
    def __init__(self, url, headers, timeout, fetch):
        self.url = url
        self.headers = headers or {}
        self.timeout = int(timeout * 1000)
        self.fetch = fetch

    async def __aenter__(self):
        body = await asyncio.to_thread(self.fetch, self.url, self.headers, self.timeout)
        self.status, self.body = int(body[0]), str(body[1])
        return self

    async def __aexit__(self, *_):
        self.body = None

    async def json(self, **_):
        return json.loads(self.body)

    async def text(self):
        return self.body


def android_get(url, headers, timeout):
    from java import jclass
    client = jclass("gr.hass.investments.MarketClient")
    return client.get(url, headers.get("User-Agent", ""), headers.get("Accept", ""), timeout)


class Session:
    def __init__(self, fetch=android_get):
        self.fetch = fetch

    def get(self, url, *, params=None, headers=None, timeout=12):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc not in HOSTS or parsed.fragment:
            raise ValueError("Unknown market data host")
        if params:
            url += ("&" if parsed.query else "?") + urlencode(params, doseq=True)
        return Response(url, headers, timeout, self.fetch)


def async_get_clientsession(host):
    return host.session


def async_dispatcher_send(*_):
    raise ValueError("Entity publishing is unavailable on this device")


def websocket_command(schema):
    """Retain the original command names, defaults, coercion and strict field checks."""
    def decorate(handler):
        handler.command = schema["type"]
        handler.validate = vol.Schema(schema)
        return handler
    return decorate


def async_response(handler):
    return handler


def async_register_command(host, handler):
    host.commands[handler.command] = handler


class Reply:
    user = SimpleNamespace(id=OWNER)
    remote = "127.0.0.1"

    def send_result(self, _, payload):
        self.value = {"result": payload}

    def send_error(self, _, code, message):
        self.value = {"error": message or code}


class Host:
    def __init__(self, root, session=None):
        self.root = Path(root)
        self.session = session or Session()
        self.commands = {}
        self.tasks = set()
        self.data = {}
        self.write_failed = False
        self.write_lock = asyncio.Lock()

    def async_create_task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def async_add_executor_job(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    async def initialize(self):
        from investment.contribution_manager import InvestmentManager
        from investment.runtime_websocket import async_register_commands
        self.root.mkdir(parents=True, exist_ok=True)
        manager = InvestmentManager(self)
        await manager.async_initialize()
        user = await manager.store.async_user(OWNER)
        if not user.get("developer_indicator_unlocked"):
            # Expose the feature directly. Consent remains a separate explicit action.
            await manager.store.async_set_preferences(OWNER, developer_indicator_unlocked=True)
        self.data["investment"] = {"manager": manager}
        async_register_commands(self)

    async def request(self, msg):
        try:
            cmd = msg["type"]
            handler = self.commands[cmd]
            if cmd == "investment/portfolio_apply" and msg.get("confirm") and self.tasks:
                return {"error": "busy"}
            if cmd == "investment/set_preferences":
                if {"developer_indicator_unlocked", "exposed_entities"} & msg.keys() or msg.get("remote_privacy"):
                    raise ValueError("Unsupported device preference")
            for obj in (msg, msg.get("indication_preferences") or {}):
                if obj.get("mode", "deterministic") != "deterministic" or obj.get("ai_task_entity_id") or obj.get("ai_agent_id"):
                    raise ValueError("Only on-device analysis is available")
            validated = handler.validate(msg)
            reply = Reply()
            async def invoke():
                if self.write_failed:
                    raise OSError("Save failed. Free up storage, then restart the app.")
                await handler(self, reply, dict(validated, id=1))
            if cmd in {"investment/get_portfolio", "investment/search", "investment/history",
                       "investment/fx_rate", "investment/quote", "investment/indication_status"}:
                await invoke()
            else:
                async with self.write_lock:
                    await invoke()
            if cmd == "investment/get_portfolio" and "result" in reply.value:
                self._hide_partial_totals(reply.value["result"])
            return reply.value
        except (KeyError, TypeError, AttributeError, vol.Invalid):
            return {"error": "Unsupported or invalid request"}
        except (ValueError, OSError) as exc:
            return {"error": str(exc)}

    @staticmethod
    def _hide_partial_totals(portfolio):
        # Excluding an unpriced position can otherwise make an offline account
        # appear to be worth zero. Preserve known ledger amounts and quantities.
        incomplete = {row["category"] for row in portfolio["holdings"]
                      if row.get("status") == "error" and float(row.get("quantity") or 0) > 0}
        if not incomplete:
            return
        portfolio.update(incomplete_valuation=True, total=None, today_change=None, today_pct=None,
                         pnl=None, pnl_pct=None)
        for category in portfolio["categories"]:
            if category["category"] in incomplete:
                category.update(value=None, today_change=None, today_pct=None, pnl=None, pnl_pct=None)
