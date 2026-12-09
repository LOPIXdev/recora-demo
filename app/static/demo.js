"use strict";

// The reverse proxy removes the public path prefix before forwarding, so the backend serves
// application paths from "/". The server publishes the prefix in <meta name="recora-base">
// (empty on localhost). Every page script builds application URLs through recoraUrl.
window.recoraBase = (() => {
  const meta = document.querySelector('meta[name="recora-base"]');
  const value = meta ? meta.content : "";
  return /^(\/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)*$/.test(value) ? value : "";
})();

window.recoraUrl = (path) => {
  if (typeof path !== "string" || !path.startsWith("/") || path.startsWith("//")) throw new Error("Invalid application path.");
  return window.recoraBase + path;
};

// The current page path without the public prefix, or null outside the application.
window.recoraRoute = () => {
  const { pathname } = window.location;
  const base = window.recoraBase;
  if (pathname === base) return "/";
  return pathname.startsWith(base + "/") ? pathname.slice(base.length) : null;
};

// localStorage is shared by every path on an origin, so saved state is namespaced by base path.
window.recoraStorageKey = (name) => (window.recoraBase ? `${name}@${window.recoraBase}` : name);

window.recoraDemoConfig = (async () => {
  const privacy = document.getElementById("demo-privacy");
  const limits = document.getElementById("demo-limits");
  try {
    const response = await fetch(window.recoraUrl("/api/demo/config"), { cache: "no-store" });
    if (!response.ok) throw new Error();
    const config = await response.json();
    const mib = bytes => new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(bytes / 1048576);
    const duration = seconds => {
      if (seconds % 3600 === 0) return `${seconds / 3600} ${seconds === 3600 ? "hour" : "hours"}`;
      if (seconds % 60 === 0) return `${seconds / 60} ${seconds === 60 ? "minute" : "minutes"}`;
      if (seconds < 60) return `${seconds} seconds`;
      return `${Math.floor(seconds / 60)} min ${seconds % 60} sec`;
    };
    if (limits) {
      limits.textContent = `Audio up to ${duration(config.audio_seconds)} and ${mib(config.audio_bytes)} MiB. ${config.photo_count} photos, up to ${mib(config.photo_bytes)} MiB each and ${mib(config.photos_bytes)} MiB total.`;
    }
    if (privacy) {
      privacy.append(` Sessions expire ${duration(config.retention_seconds)} after creation. The server removes expired media once active work finishes.`);
    }
    return config;
  } catch {
    if (limits) limits.textContent = "Upload limits are unavailable. Reload to try again.";
    return null;
  }
})();

document.querySelectorAll("[data-clear-demo]").forEach(button => {
  button.addEventListener("click", async () => {
    const status = button.parentElement.querySelector("[data-clear-status]");
    button.disabled = true;
    status.hidden = false;
    status.textContent = "Clearing the demo session…";
    try {
      const response = await fetch(window.recoraUrl("/api/demo/session"), { method: "DELETE", cache: "no-store" });
      if (!response.ok) {
        const error = await response.json();
        throw new Error(error?.detail || "Could not clear the session. Try again.");
      }
      try {
        localStorage.removeItem("recora-pending-upload-v1");
        localStorage.removeItem("recora-demo-pending-upload");
        localStorage.removeItem(window.recoraStorageKey("recora-demo-pending-upload"));
      } catch { /* Browser storage may be disabled. */ }
      window.location.replace(window.recoraUrl("/?cleared=1"));
    } catch (failure) {
      button.disabled = false;
      status.textContent = failure.message || "Could not clear the session. Try again.";
    }
  });
});

if (new URLSearchParams(window.location.search).has("cleared")) {
  const status = document.querySelector("[data-clear-status]");
  if (status) {
    status.hidden = false;
    status.textContent = "Demo session cleared.";
    history.replaceState(null, "", window.recoraUrl("/"));
  }
}
