"use strict";
// Android transfers a single private message port, restricted to the APK origin.
window.addEventListener("message", async function connect(event) {
    if (!event.ports[0] || !String(event.data).startsWith("investments:")) return;
    window.removeEventListener("message", connect);
    try {
        const {start} = await import("./device.js");
        await start(event.ports[0], event.data.slice(12));
    } catch (error) {
        document.querySelector("#startup").textContent =
            "Could not open Investments. Update Android System WebView and try again.";
        console.error(error);
    }
});
