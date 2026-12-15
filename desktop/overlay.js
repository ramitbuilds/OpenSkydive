const cursorEl = document.getElementById("agent-cursor");
const badgeEl = document.getElementById("cursor-badge");
let hideTimer = null;

function moveCursor(x, y, visible = true) {
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;
  cursorEl.style.transform = `translate3d(${Math.round(x)}px, ${Math.round(y)}px, 0)`;
  badgeEl.style.transform = `translate3d(${Math.round(x + 18)}px, ${Math.round(y + 18)}px, 0)`;
  cursorEl.classList.toggle("visible", Boolean(visible));
  badgeEl.classList.toggle("visible", Boolean(visible));
  if (hideTimer) clearTimeout(hideTimer);
  if (visible) {
    hideTimer = setTimeout(() => {
      cursorEl.classList.remove("visible");
      badgeEl.classList.remove("visible");
    }, 6000);
  }
}

function spawnRipple(x, y) {
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;
  const ring = document.createElement("div");
  ring.className = "click-ripple";
  ring.style.left = `${Math.round(x)}px`;
  ring.style.top = `${Math.round(y)}px`;
  document.body.appendChild(ring);
  ring.addEventListener("animationend", () => ring.remove());
}

window.openskydive.onOverlay((msg) => {
  if (!msg || !msg.type) return;
  if (msg.type === "cursor") {
    moveCursor(msg.x, msg.y, msg.visible !== false);
    if (msg.click) {
      spawnRipple(msg.x, msg.y);
    }
  } else if (msg.type === "hide") {
    cursorEl.classList.remove("visible");
    badgeEl.classList.remove("visible");
  }
});
