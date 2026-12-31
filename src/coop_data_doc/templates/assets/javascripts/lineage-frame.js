// Lineage page of the portal: tell the framed lineage screen which colour
// scheme the reader picked, now and whenever they switch. The frame is its own
// document (over file:// even its own origin), so a message is the only way in.
document.addEventListener("DOMContentLoaded", () => {
    const frame = document.getElementById("coop-lineage-frame");
    if (!frame) return;
    const send = () => {
        const light = document.body.getAttribute("data-md-color-scheme") === "default";
        if (frame.contentWindow) {
            frame.contentWindow.postMessage({ coopLineageTheme: light ? "light" : "dark" }, "*");
        }
    };
    frame.addEventListener("load", send);
    new MutationObserver(send).observe(document.body, {
        attributes: true,
        attributeFilter: ["data-md-color-scheme"],
    });
    send();
});
