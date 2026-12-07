const api = typeof browser !== "undefined" ? browser : chrome;
const BRIDGE_URL = "http://127.0.0.1:47821/av-sites";
const tabStates = new Map();

function pushState() {
  const micSites = new Set();
  const camSites = new Set();
  for (const s of tabStates.values()) {
    if (s.mic && s.host) micSites.add(s.host);
    if (s.cam && s.host) camSites.add(s.host);
  }
  fetch(BRIDGE_URL, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      mic_sites: Array.from(micSites),
      cam_sites: Array.from(camSites),
    }),
  }).catch(() => {});
}

api.runtime.onMessage.addListener((msg, sender) => {
  if (!msg || msg.type !== "av_state" || !sender.tab) return;
  const tabId = sender.tab.id;
  if (!msg.mic && !msg.cam) {
    tabStates.delete(tabId);
  } else {
    tabStates.set(tabId, { host: msg.host, mic: msg.mic, cam: msg.cam });
  }
  pushState();
});

api.tabs.onRemoved.addListener((tabId) => {
  if (tabStates.delete(tabId)) pushState();
});

api.tabs.onUpdated.addListener((tabId, info) => {
  if (info.status === "loading" && tabStates.delete(tabId)) pushState();
});

setInterval(pushState, 8000);