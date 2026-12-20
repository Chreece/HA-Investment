"""Android's document picker uses the same preview and commit flow as HA."""
from investment import portfolio_transfer
from mobile_host import OWNER, encode, now


async def export(host):
    if host.write_failed:
        raise OSError("Local storage unavailable")
    manager = host.data["investment"]["manager"]
    user = await manager.store.async_user(OWNER)
    return await host.async_add_executor_job(portfolio_transfer.export_text, user)


async def load(host, text):
    async with host.write_lock:
        if host.tasks or host.write_failed:
            return encode({"error": "busy"})
        try:
            result = await portfolio_transfer.preview(host, OWNER, text, now(), allow_store=True)
            return encode({"result": result})
        except portfolio_transfer.TransferError as exc:
            return encode({"error": str(exc)})
