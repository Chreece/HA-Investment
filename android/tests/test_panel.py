"""Exercise the packaged assets and actual host via a browser MessageChannel."""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from test_mobile import device, freeze

playwright = pytest.importorskip("playwright.async_api")
BASE = Path(__file__).resolve().parents[1] / "app"
ORIGIN = "https://appassets.androidplatform.net"


def test_device_panel(tmp_path, monkeypatch):
    freeze(monkeypatch)
    asyncio.run(panel(tmp_path))


async def panel(tmp_path):
    host = await device(tmp_path)
    errors = []

    async def assets(route):
        path = urlsplit(route.request.url).path[1:]
        src = BASE / "src/main/assets" / path
        if not src.is_file():
            src = BASE / "build/mobile/assets" / path
        if not src.is_file():
            await route.abort()
        else:
            await route.fulfill(path=src)

    async def local(message):
        reply = await host.request(message)
        if "error" in reply:
            errors.append((message["type"], reply["error"]))
        return json.dumps(reply, allow_nan=False)

    async with playwright.async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM"))
        page = await browser.new_page(viewport={"width": 390, "height": 850}, is_mobile=True,
                                      has_touch=True, locale="en-GB")
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("console", lambda m: print(m.type, m.text) if m.type == "error" else None)
        page.set_default_timeout(5000)
        await page.expose_function("localCommand", local)
        await page.route(ORIGIN + "/**", assets)
        await page.goto(ORIGIN + "/index.html")
        await page.evaluate("""() => {
            const channel = new MessageChannel();
            channel.port1.onmessage = async e => {
                const {id,message} = JSON.parse(e.data);
                const result = await window.localCommand(message);
                channel.port1.postMessage(JSON.stringify([id,JSON.parse(result)]));
            };
            window.postMessage("investments:DE", location.origin, [channel.port2]);
        }""")

        async def check(name):
            await page.wait_for_timeout(200)
            if "SCREENSHOTS" in os.environ:
                await page.screenshot(path=os.environ["SCREENSHOTS"]+"/"+name+".png")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not errors, errors

        await page.locator("#indication").wait_for()
        await check("home")
        await page.locator("#settings").click()
        await check("settings")
        assert not await page.locator(".automation-entities, .source-update-settings").count()
        await page.locator("#close-settings").click()
        await page.locator("#indication").click()
        await check("legal")
        assert await page.locator("[data-accept-indication-disclaimer]").is_disabled()
        await page.locator("[data-indication-disclaimer-ack]").check()
        await page.locator("[data-indication-terms-ack]").check()
        await page.locator("[data-accept-indication-disclaimer]").click()
        await page.locator("#indication-form").wait_for()
        assert not await page.locator("select[name=indication_mode]").count()
        await check("indications")
        await page.locator("input[name=indication_amount]").fill("900")
        await page.locator("select[name=indication_scope]").select_option("portfolio")
        await page.locator("[data-close-indication]").first.click()
        await page.locator("#settings").click()
        await page.locator("#ui-language").select_option("el")
        await page.locator("#close-settings").click()
        await page.set_viewport_size({"width": 320, "height": 720})
        await check("greek")
        await page.locator("#indication").click()
        await page.locator("#indication-form").wait_for()
        assert await page.locator("input[name=indication_amount]").input_value() == "900"
        await check("greek-indications")
        await page.locator("[data-close-indication]").first.click()
        await page.locator("#search").fill("SAP.DE")
        await page.locator("[data-result-buy]").first.click()
        await page.locator("[name=gross_quantity]").fill("3")
        await page.locator("[name=average_buy_price]").fill("90")
        await page.locator("[name=transaction_date]").fill("2025-01-03")
        await check("purchase")
        await page.locator("#add-investment-form [type=submit]").click()
        await page.wait_for_timeout(500)
        await check("after-buy")
        await page.locator(".category-toggle").first.click()
        await page.locator(".holding-card").first.wait_for()
        await check("populated")
        await page.locator("#indication").click()
        await page.locator("[name=indication_costs_confirmed]").check()
        await page.locator("#indication-form [type=submit]").click()
        await page.wait_for_timeout(1600)
        await check("result")
        await page.locator(".indication-results").wait_for()
        assert await page.locator(".indication-results").evaluate("el=>el.getBoundingClientRect().top < innerHeight")
        await check("plan")
        assert await page.locator(".indication-results").evaluate("el=>el.scrollWidth <= el.clientWidth + 1")
        await browser.close()
