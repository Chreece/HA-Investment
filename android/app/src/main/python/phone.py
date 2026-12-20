"""One persistent asyncio loop, shared by every activity in this app process."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Thread

from mobile_host import Host, encode

_loop = None
_host = None


def start(root):
    global _loop, _host
    if _loop is None:
        _loop = asyncio.new_event_loop()
        _loop.set_default_executor(ThreadPoolExecutor(max_workers=8))
        Thread(target=_loop.run_forever, name="portfolio", daemon=True).start()
    if _host is None:
        host = Host(root)
        asyncio.run_coroutine_threadsafe(host.initialize(), _loop).result()
        _host = host


async def _dispatch(payload):
    msg = json.loads(payload)
    return encode(await _host.request(msg))


def request(payload):
    return asyncio.run_coroutine_threadsafe(_dispatch(payload), _loop).result()


def backup():
    from transfer import export
    return asyncio.run_coroutine_threadsafe(export(_host), _loop).result()


def restore(payload):
    from transfer import load
    return asyncio.run_coroutine_threadsafe(load(_host, payload), _loop).result()
