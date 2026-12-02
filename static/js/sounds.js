// Sound dispatcher. Uses <audio> elements from the page. If a sound file is
// missing/404, falls back to a short Web-Audio beep so the game is still
// usable without any installed assets.

(function () {
  const ctx = (window.AudioContext || window.webkitAudioContext)
    ? new (window.AudioContext || window.webkitAudioContext)()
    : null;

  function beep(freq, dur, type) {
    if (!ctx) return;
    const o = ctx.createOscillator();
    const g = ctx.createGain();
    o.type = type || "sine";
    o.frequency.value = freq;
    o.connect(g); g.connect(ctx.destination);
    const now = ctx.currentTime;
    g.gain.setValueAtTime(0.0001, now);
    g.gain.exponentialRampToValueAtTime(0.25, now + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, now + dur);
    o.start(now);
    o.stop(now + dur + 0.05);
  }

  function chord(freqs, dur, type) {
    freqs.forEach(f => beep(f, dur, type));
  }

  const FALLBACKS = {
    dd:       () => { chord([523, 659, 784], 0.5, "triangle"); },
    applause: () => {
      for (let i = 0; i < 8; i++) {
        setTimeout(() => beep(400 + Math.random()*600, 0.08, "square"), i*80);
      }
    },
    stumped:  () => { chord([200, 160], 0.6, "sawtooth"); },
    theme:    () => { chord([523, 659, 784, 1046], 0.3, "triangle"); },
    final_theme: () => {
      [523, 523, 659, 784, 523, 784, 659].forEach((f,i) =>
        setTimeout(() => beep(f, 0.25, "triangle"), i*250));
    }
  };

  window.playSound = function (name) {
    if (!name) return;
    const el = document.getElementById("snd_" + name.replace("_theme",""));
    if (el && el.src && !el.dataset.broken) {
      el.currentTime = 0;
      const p = el.play();
      if (p && p.catch) {
        p.catch(() => {
          el.dataset.broken = "1";
          if (FALLBACKS[name]) FALLBACKS[name]();
        });
      }
      return;
    }
    if (FALLBACKS[name]) FALLBACKS[name]();
  };

  window.stopSound = function (name) {
    const el = document.getElementById("snd_" + name.replace("_theme",""));
    if (el) { try { el.pause(); el.currentTime = 0; } catch (e) {} }
  };

  // Mark broken audio elements so we fall back without retrying every clue.
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("audio").forEach(a => {
      a.addEventListener("error", () => { a.dataset.broken = "1"; });
    });
  });

  // Prime every <audio> and the Web Audio context inside a real user gesture.
  // Browsers only allow the first play() to go through if it started here,
  // so we mute and play-then-pause each element to unlock them for later.
  window.unlockAudio = function () {
    document.querySelectorAll("audio").forEach(a => {
      const wasMuted = a.muted;
      a.muted = true;
      const p = a.play();
      if (p && p.then) {
        p.then(() => {
          a.pause(); a.currentTime = 0; a.muted = wasMuted;
        }).catch(() => {
          a.muted = wasMuted;
        });
      } else {
        a.pause(); a.currentTime = 0; a.muted = wasMuted;
      }
    });
    if (ctx && ctx.state === "suspended") {
      ctx.resume().catch(() => {});
    }
  };
})();
