"use strict";

(() => {
  const appUrl = window.recoraUrl;
  const route = window.recoraRoute();
  const match = route && route.match(/^\/lectures\/([0-9a-f]{32})\/?$/);
  const error = document.getElementById("results-error");
  const state = document.getElementById("ready-state");
  const content = document.getElementById("results-content");
  const prepare = document.getElementById("prepare-downloads");
  const rebuild = document.getElementById("rebuild-downloads");
  const reload = document.getElementById("reload-results");
  let loading = false;
  if (!match) {
    error.textContent = "Lecture not found.";
    error.hidden = false;
    state.textContent = "Unavailable";
    return;
  }
  const lectureId = match[1];
  const base = `/api/lectures/${lectureId}`; // Application path; appUrl adds the public prefix.
  document.getElementById("lecture-setup").href = appUrl(`/?lecture=${lectureId}`);

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function size(bytes) {
    return bytes < 1024 ** 2 ? `${(bytes / 1024).toFixed(1)} KiB` : `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
  }

  function action(label, file, className = "") {
    const node = element(file ? "a" : "span", label, `download-action ${className}`);
    if (file) {
      const url = new URL(file.url, window.location.origin);
      if (url.origin !== window.location.origin || !url.pathname.startsWith(`${base}/results/`)) {
        throw new Error("Invalid download link.");
      }
      node.href = appUrl(url.pathname);
    } else {
      node.setAttribute("aria-disabled", "true");
    }
    return node;
  }

  function render(data) {
    if (data.lecture_id !== lectureId || !Array.isArray(data.parts)) throw new Error("Invalid lecture results.");
    const date = data.lecture_date.split("-").reverse().join(".");
    document.getElementById("lecture-heading").textContent = data.course_name;
    const lectureDay = document.getElementById("lecture-day");
    lectureDay.dateTime = data.lecture_date;
    lectureDay.textContent = date;
    document.getElementById("lecture-subtitle").hidden = false;
    document.title = `${data.course_name} — Recora`;
    const labels = {
      ready: "Downloads ready",
      attention_required: "Downloads need attention",
      not_prepared: "Ready to package",
      not_ready: "Setup incomplete",
    };
    state.textContent = labels[data.status] || "Downloads unavailable";
    state.classList.toggle("is-ready", data.status === "ready");
    document.getElementById("master-duration").textContent = data.master_duration;
    document.getElementById("part-count").textContent = data.part_count;
    document.getElementById("visual-count").textContent = data.visual_count;
    const warnings = document.getElementById("warning-list");
    warnings.replaceChildren(...data.warnings.map(warning => element("li", warning)));
    document.getElementById("results-warnings").hidden = !data.warnings.length;
    document.getElementById("warnings-label").textContent = `Warnings (${data.warnings.length})`;
    document.getElementById("results-message").textContent = data.message;
    document.getElementById("prepare-area").hidden = data.status === "ready";
    prepare.hidden = !data.can_prepare;
    prepare.textContent = data.status === "attention_required" ? "Rebuild downloads" : "Prepare downloads";
    document.getElementById("rebuild-area").hidden = data.status !== "ready";
    const cards = document.getElementById("part-cards");
    document.getElementById("part-downloads").hidden = !data.parts.length;
    cards.replaceChildren();
    for (const part of data.parts) {
      const card = element("article", undefined, "part-card");
      const overview = element("div", undefined, "part-overview");
      const info = element("div");
      info.append(element("h3", `Part ${String(part.part_index).padStart(2, "0")}`));
      info.append(element("p", part.global_range, "part-range"));
      overview.append(info);
      const zip = action(part.downloads.zip ? "Download Part ZIP" : "ZIP unavailable", part.downloads.zip, "secondary zip-action");
      if (part.downloads.zip) zip.setAttribute("aria-label", `Download Part ZIP for part ${part.part_index}`);
      overview.append(zip);
      card.append(overview);

      const details = element("details", undefined, "disclosure part-details");
      details.append(element("summary", "Part details and individual files"));
      details.append(element("p", `${part.duration} duration · ${part.visual_count} ${part.visual_count === 1 ? "photo" : "photos"}`, "hint"));
      const actions = element("div", undefined, "part-actions");
      actions.append(action("Download Audio", part.downloads.audio, "secondary"),
        action("Download Manifest", part.downloads.manifest, "secondary"));
      details.append(actions);
      if (part.visuals.length) {
        details.append(element("h4", "Photo files"));
        const list = element("ul", undefined, "visual-download-list");
        for (const visual of part.visuals) {
          const item = element("li");
          item.append(action(visual.filename, visual.download, "secondary"));
          if (visual.inclusion === "overlap-context") item.append(element("span", "Overlap context", "hint"));
          list.append(item);
        }
        details.append(list);
      }
      card.append(details);
      cards.append(card);
    }
    const timeline = document.getElementById("results-timeline");
    timeline.replaceChildren(...data.visual_timeline.map(visual => element("li",
      `${visual.global_time || "Time unavailable"} — ${visual.filename}${visual.status !== "aligned" ? " · Needs timing" : ""}`)));
    if (!data.visual_timeline.length) timeline.append(element("li", data.visual_count
      ? "Photo timing will appear when the lecture is processed." : "No photos were included."));
    const archive = document.getElementById("full-archive");
    document.getElementById("archive-area").hidden = !data.full_archive;
    archive.hidden = !data.full_archive;
    if (data.full_archive) archive.href = action("", data.full_archive).href;
    document.getElementById("archive-note").textContent = data.full_archive
      ? `${size(data.full_archive.size_bytes)} · Original media, audio parts and lecture metadata` : "";
    content.hidden = false;
  }

  async function load(method = "GET") {
    if (loading) return;
    loading = true;
    const busy = method === "POST";
    error.hidden = true;
    prepare.disabled = rebuild.disabled = reload.disabled = true;
    if (busy) {
      state.textContent = "Creating download packages…";
      state.classList.remove("is-ready");
      content.setAttribute("aria-busy", "true");
      state.focus();
    } else {
      state.textContent = "Loading lecture…";
    }
    try {
      const response = await fetch(appUrl(`${base}/${busy ? "prepare-results" : "results"}`), { method, cache: "no-store" });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Lecture downloads are unavailable.");
      render(data);
      if (document.activeElement === reload) state.focus();
      reload.hidden = true;
    } catch (failure) {
      error.textContent = failure instanceof TypeError
        ? "Could not connect to RECORA. Check your connection and try again."
        : failure.message || "Downloads could not be loaded. Try again.";
      error.hidden = false;
      error.focus();
      state.textContent = busy ? "Packaging needs attention" : "Downloads unavailable";
      state.classList.remove("is-ready");
      reload.hidden = busy;
    } finally {
      loading = false;
      prepare.disabled = rebuild.disabled = reload.disabled = false;
      content.removeAttribute("aria-busy");
    }
  }
  prepare.addEventListener("click", () => load("POST"));
  rebuild.addEventListener("click", () => load("POST"));
  reload.addEventListener("click", () => load());
  load();
})();
