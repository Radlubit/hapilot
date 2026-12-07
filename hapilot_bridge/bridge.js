(() => {
  const api = typeof browser !== "undefined" ? browser : chrome;
  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data || !ev.data.__haDesktopAv) return;
    try {
      const p = api.runtime.sendMessage({
        type: "av_state",
        host: ev.data.host || location.hostname,
        mic: !!ev.data.mic,
        cam: !!ev.data.cam,
      });
      if (p && typeof p.catch === "function") p.catch(() => {});
    } catch (_) {}
  });
})();