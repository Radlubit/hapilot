(() => {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
  const orig = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  const activeTracks = new Set();

  function emit() {
    let mic = false;
    let cam = false;
    for (const t of activeTracks) {
      if (t.readyState === "live") {
        if (t.kind === "audio") mic = true;
        if (t.kind === "video") cam = true;
      } else {
        activeTracks.delete(t);
      }
    }
    window.postMessage(
      { __haDesktopAv: true, host: location.hostname, mic, cam },
      "*"
    );
  }

  navigator.mediaDevices.getUserMedia = async function (constraints) {
    const stream = await orig(constraints);
    for (const track of stream.getTracks()) {
      activeTracks.add(track);
      const origStop = track.stop.bind(track);
      track.stop = function () {
        activeTracks.delete(track);
        emit();
        return origStop();
      };
      track.addEventListener("ended", () => {
        activeTracks.delete(track);
        emit();
      });
    }
    emit();
    return stream;
  };

  setInterval(() => {
    if (activeTracks.size > 0) emit();
  }, 5000);
})();