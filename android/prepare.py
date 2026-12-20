"""Bundle the same ledger, panel, provider and Indications code as the HA branch."""
import ast
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "custom_components" / "investment"
OUT = HERE / "app/build/mobile"
# Explicit exclusions keep the HA installer, updater and entity code off the phone.
SKIP = {"__init__.py", "config_flow.py", "update.py", "sensor.py", "source_sync.py"}
IMPORTS = {
    "from homeassistant.config_entries import ConfigEntry": "",
    "from homeassistant.core import HomeAssistant": "",
    "from homeassistant.components import websocket_api": "import mobile_host as websocket_api",
    "from homeassistant.helpers.dispatcher import async_dispatcher_send":
        "from mobile_host import async_dispatcher_send",
    "from homeassistant.helpers.storage import Store": "from mobile_host import Store",
    "from homeassistant.util import dt as dt_util": "import mobile_host as dt_util",
    "from homeassistant.helpers.aiohttp_client import async_get_clientsession":
        "from mobile_host import async_get_clientsession",
}


def portable(path):
    # Future annotations keep HA-only type hints out of the runtime. Never rewrite
    # scoring, storage normalization, ledger arithmetic or request validators.
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("homeassistant"):
            if node.col_offset == 0:
                lines[node.lineno - 1] = IMPORTS[lines[node.lineno - 1].strip()] + "\n"
            else:
                # The HA background scheduler and AI services are unreachable
                # on mobile. Fail closed if a new path starts to depend on one.
                lines[node.lineno - 1] = ' ' * node.col_offset + 'raise RuntimeError("Requires Home Assistant")\n'
    result = "".join(lines)
    compile(result, str(path), "exec")
    return result


def prepare():
    if OUT.exists():
        shutil.rmtree(OUT)
    package = OUT / "python/investment"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    for path in [p for p in SOURCE.glob("*.py") if p.name not in SKIP] + list((SOURCE / "providers").glob("*.py")):
        dest = package / path.relative_to(SOURCE)
        dest.parent.mkdir(exist_ok=True)
        dest.write_text(portable(path), encoding="utf-8")
    assets = OUT / "assets"
    shutil.copytree(SOURCE / "www", assets, ignore=shutil.ignore_patterns("*.map"))
    revision = re.search(r'^PANEL_ASSET_REVISION = "([\w.-]+)"', (SOURCE / "const.py").read_text(), re.M)[1]
    (assets / "revision.js").write_text(f'export default "{revision}";\n')
    shutil.copyfile(HERE.parent / "LICENSE", assets / "LICENSE.txt")


if __name__ == "__main__":
    prepare()
