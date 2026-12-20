"""Round-trip a browser download through the Android picker adapter and back."""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from test_mobile import ASSET, call, device
from test_panel import BASE, ORIGIN
import transfer

playwright = pytest.importorskip("playwright.async_api")
WEB = Path(os.environ.get("HA_PANEL_DIR", BASE / "build/mobile/assets"))


def test_transfer_screens(tmp_path):
    asyncio.run(screens(tmp_path))


async def screens(tmp_path):
    ha = await device(tmp_path / "ha")
    phone = await device(tmp_path / "android")
    buy = await call(ha, "add", asset=ASSET, quantity=5, average_buy_price=100, transaction_costs={"bank": 2},
                     transaction_date="2025-01-03", transaction_note="Ιστορικό")
    restore_file = tmp_path / "ha-export.json"
    backup_file = tmp_path / "phone-export.json"
    errors = []

    async def connected(command):
        reply = await ha.request(command)
        return reply

    async def local(command):
        if command["type"] == "device/import":
            return json.loads(await transfer.load(phone, restore_file.read_text()))
        if command["type"] == "device/export":
            backup_file.write_text(await transfer.export(phone))
            return {"result": True}
        return await phone.request(command)

    async def assets(route):
        path = urlsplit(route.request.url).path[1:]
        if path == "panel":
            return await route.fulfill(content_type="text/html", body="""<html><head>
                <meta name="viewport" content="width=device-width, initial-scale=1">
                <style>:root{--card-background-color:#fff;--ha-card-background:#fff;
                --primary-background-color:#f5f6fa;--secondary-background-color:#e9eef2;
                --primary-text-color:#1d2730;--secondary-text-color:#516270;
                --divider-color:#d6dce1;--primary-color:#036c99;--text-primary-color:#fff}
                body{margin:0}</style></head><body></body></html>""")
        if path.startswith("web/"):
            src = WEB / path[4:]
        else:
            src = BASE / "src/main/assets" / path
            if not src.is_file():
                src = BASE / "build/mobile/assets" / path
        if not src.is_file():
            return await route.abort()
        await route.fulfill(path=src)

    async def shot(page, name):
        await page.wait_for_timeout(200)
        box = page.locator(".portfolio-transfer")
        assert await box.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        if "SCREENSHOTS" in os.environ:
            await page.screenshot(path=os.environ["SCREENSHOTS"]+"/"+name+".png")

    async with playwright.async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM"))
        context = await browser.new_context(viewport={"width": 360, "height": 800}, locale="en-GB")
        await context.route(ORIGIN + "/**", assets)
        web, app = await context.new_page(), await context.new_page()
        for page in [web, app]:
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("dialog", lambda dialog: dialog.accept())
            page.set_default_timeout(7000)
        await web.expose_function("sendCommand", connected)
        await web.goto(ORIGIN + "/panel")
        await web.evaluate("""async alternate => {
            const revision = (await import("/revision.js")).default;
            await import(alternate ? "/web/investment-panel-indications.js?asset_revision="+revision : "/web/investment-panel.js?v=transfer");
            const panel=document.createElement(alternate ? "investment-panel-"+revision.split("-").pop() : "investment-panel");
            document.body.append(panel);
            panel.hass={connected:true, language:"en",config:{country:"DE"},
                connection:{connected:true,sendMessagePromise:async message=>{
                    const reply=await window.sendCommand(message);
                    if(reply.error)throw new Error(reply.error);
                    return reply.result;
                }}};
        }""", (WEB / "investment-panel-indications.js").is_file())
        await web.locator("#settings").click()
        async with web.expect_download() as downloaded:
            await web.locator('[data-transfer="export"]').click()
        await (await downloaded.value).save_as(restore_file)
        assert json.loads(restore_file.read_text())["portfolio"]["holdings"][0]["id"] == buy["holding"]["id"]
        await app.set_viewport_size({"width": 320, "height": 740})
        await app.expose_function("localCommand", local)
        await app.goto(ORIGIN + "/index.html")
        await app.evaluate("""()=>{
            const channel = new MessageChannel();
            channel.port1.onmessage = async e => {
                const {id,message}=JSON.parse(e.data);
                channel.port1.postMessage(JSON.stringify([id,await window.localCommand(message)]));
            };
            window.postMessage("investments:DE",location.origin,[channel.port2]);
        }""")
        await app.locator(".phone-import").click()
        await app.locator('[data-transfer="apply"]').wait_for()
        await shot(app, "transfer-preview")
        await app.locator('[data-transfer="cancel"]').click()
        assert not (await call(phone,"get_portfolio",bootstrap=True))["holdings"]
        await app.locator('[data-transfer="import"]').click()
        await app.locator('[data-transfer="apply"]').click()
        await app.get_by_text("Portfolio imported", exact=True).wait_for()
        await shot(app, "transfer-success")
        await call(phone, "sell", holding_id=buy["holding"]["id"], quantity=1, sell_price=125,
                   transaction_date="2025-01-05")
        await app.locator('[data-transfer="export"]').click()
        await app.get_by_text("Backup saved", exact=True).wait_for()
        async with web.expect_file_chooser() as picker:
            await web.locator('[data-transfer="import"]').click()
        await (await picker.value).set_files(backup_file)
        await web.locator('[data-transfer="apply"]').wait_for()
        assert await web.locator(".portfolio-transfer dd").all_text_contents() == ["0","1","1","0","0"]
        await shot(web, "transfer-ha")
        await web.locator('[data-transfer="apply"]').click()
        await web.get_by_text("Portfolio imported", exact=True).wait_for()
        assert (await call(ha, "get_portfolio", bootstrap=True))["holdings"][0]["quantity"] == 4
        await web.locator("[data-transfer-file]").set_input_files(backup_file)
        await web.get_by_text("Already up to date.", exact=False).wait_for()
        assert not errors, errors
        await browser.close()
