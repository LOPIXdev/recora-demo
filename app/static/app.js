"use strict";

(() => {
  const appUrl = window.recoraUrl;
  const form = document.getElementById("lecture-form");
  const fields = document.getElementById("upload-fields");
  const course = document.getElementById("course");
  const date = document.getElementById("lecture-date");
  const audio = document.getElementById("audio");
  const photos = document.getElementById("photos");
  const progress = document.getElementById("upload-progress");
  const progressBar = document.getElementById("progress-bar");
  const progressTrack = document.getElementById("progress-track");
  const uploadPercent = document.getElementById("upload-percent");
  const progressMessage = document.getElementById("progress-message");
  const submitLabel = document.getElementById("submit-label");
  const removeAudio = document.getElementById("remove-audio");
  const clearPhotos = document.getElementById("clear-photos");
  const photoSelection = document.getElementById("photo-selection");
  const error = document.getElementById("upload-error");
  const success = document.getElementById("upload-success");
  const sampleButton = document.getElementById("sample-button");
  const sampleStatus = document.getElementById("sample-status");
  let demoConfig = null;
  let uploading = false;
  let lastLecture = null;
  const normalizeButton = document.getElementById("normalize-button");
  const retryButton = document.getElementById("retry-button");
  const restartButton = document.getElementById("restart-button");
  const processingMessage = document.getElementById("success-processing");
  const lifecycle = document.getElementById("lifecycle-state");
  const lifecycleError = document.getElementById("lifecycle-error");
  const processedDownload = document.getElementById("processed-download");
  const planButton = document.getElementById("plan-button");
  const segmentationMessage = document.getElementById("success-segmentation");
  let canNormalize = false;
  let canPlan = false;
  let canExport = false;
  const exportButton = document.getElementById("export-button");
  const exportStatus = document.getElementById("export-status");
  const startForm = document.getElementById("audio-start-form");
  const startFields = document.getElementById("audio-start-fields");
  const startClock = document.getElementById("audio-start-clock");
  const startOtherDate = document.getElementById("audio-start-other-date");
  const startDate = document.getElementById("audio-start-date");
  const startOffset = document.getElementById("audio-start-offset");
  const startStatus = document.getElementById("audio-start-status");
  let lastLectureDate = null;
  const clockForm = document.getElementById("visual-clock-form");
  const clockFields = document.getElementById("visual-clock-fields");
  const clockOffset = document.getElementById("visual-clock-offset");
  const clockStatus = document.getElementById("visual-clock-status");

  function localToday() {
    const today = new Date();
    return `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
  }

  function fileSize(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    const unit = bytes < 1024 * 1024 ? "KiB" : bytes < 1024 ** 3 ? "MiB" : "GiB";
    const divisor = unit === "KiB" ? 1024 : unit === "MiB" ? 1024 ** 2 : 1024 ** 3;
    return `${(bytes / divisor).toLocaleString(undefined, { maximumFractionDigits: 1 })} ${unit}`;
  }

  function selections() {
    error.hidden = true;
    const file = audio.files[0];
    document.getElementById("audio-selection").textContent = file ? `${file.name} · ${fileSize(file.size)}` : "";
    document.getElementById("audio-picker-label").textContent = file ? "Replace audio" : "Choose audio";
    removeAudio.hidden = !file;
    const selectedPhotos = Array.from(photos.files);
    const count = selectedPhotos.length;
    document.getElementById("photo-count").textContent = count ? `${count} ${count === 1 ? "photo" : "photos"} selected` : "";
    document.getElementById("photos-picker-label").textContent = count ? "Replace photos" : "Choose photos";
    clearPhotos.hidden = photoSelection.hidden = !count;
    if (!count) photoSelection.open = false;
    document.getElementById("photo-files").replaceChildren(...selectedPhotos.map(photo => {
      const item = document.createElement("li");
      item.textContent = `${photo.name} · ${fileSize(photo.size)}`;
      return item;
    }));
  }

  function showError(message) {
    error.textContent = message;
    error.hidden = false;
    error.focus();
  }

  function setBusy(value) {
    uploading = value;
    fields.disabled = value || !demoConfig;
    sampleButton.disabled = value || !demoConfig;
    startFields.disabled = value;
    clockFields.disabled = value;
    normalizeButton.disabled = value || !canNormalize;
    planButton.disabled = value || !canPlan;
    exportButton.disabled = value || !canExport;
    retryButton.disabled = restartButton.disabled = value;
  }

  function showSuccess(session) {
    // Server metadata is always inserted as text. Only a validated server ID
    // becomes a same-origin URL; filenames never become HTML or URL paths.
    if (!session || !/^[0-9a-f]{32}$/.test(session.lecture_id)
        || typeof session.course_name !== "string" || typeof session.lecture_date !== "string"
        || typeof session.original_audio_filename !== "string"
        || !Array.isArray(session.uploaded_image_filenames)) {
      throw new Error("Invalid session response");
    }
    const values = {
      "success-course": session.course_name,
      "success-date": session.lecture_date,
      "success-id": session.lecture_id,
      "success-audio": session.original_audio_filename,
      "success-images": String(session.uploaded_image_filenames.length),
    };
    for (const [id, value] of Object.entries(values)) document.getElementById(id).textContent = value;
    const probe = session.audio_probe;
    canNormalize = Boolean(probe && probe.success);
    const media = probe && probe.media_metadata;
    let summary = "Not yet checked";
    if (probe && probe.success && media) {
      summary = [media.duration_human || "Duration unavailable", media.audio_codec,
        media.sample_rate ? `${media.sample_rate} Hz` : null,
        media.channels ? `${media.channels} ch` : null].filter(Boolean).join(" · ");
      if (media.warnings && media.warnings.length) summary += " · Check status for warnings";
    } else if (probe && probe.status === "failed") {
      summary = `${probe.error || "Audio check failed."} Originals saved.`;
    }
    document.getElementById("success-probe").textContent = summary;
    lastLecture = session.lecture_id;
    lastLectureDate = session.lecture_date;
    showProcessing(session);
    showSegmentation(session);
    showExports(session);
    showImages(session);
    showStartTime(session);
    showClockOffset(session);
    showVisualTimeline(session);
    showVisualParts(session);
    showLifecycle(session);
    document.getElementById("lecture-status").href = appUrl(`/api/lectures/${encodeURIComponent(session.lecture_id)}`);
    document.getElementById("preview-link").href = appUrl(`/?lecture=${encodeURIComponent(session.lecture_id)}`);
    document.getElementById("results-link").href = appUrl(`/lectures/${encodeURIComponent(session.lecture_id)}`);
    document.getElementById("results-link").hidden = false;
    success.hidden = false;
    form.reset();
    date.value = localToday();
    selections();
    document.getElementById("success-title").focus();
  }

  function showLifecycle(session) {
    lifecycle.textContent = stateLabel(session.processing_status);
    document.getElementById("last-step").textContent = stateLabel(session.last_successful_state);
    setLifecycleError(session.current_error || "");
    retryButton.hidden = !session.retryable;
    restartButton.hidden = true;
  }

  function stateLabel(state) {
    const labels = {
      uploaded: "Originals saved",
      probing: "Inspecting audio…",
      probed: "Audio checked",
      processing: "Checking audio levels…",
      normalization_not_needed: "Audio level checked",
      processed: "Audio normalized",
      planning_segments: "Planning segments…",
      segments_planned: "Segments planned",
      exporting_segments: "Exporting audio parts…",
      segments_exported: "Audio parts ready",
      generating_manifests: "Writing manifests…",
      manifests_ready: "Manifests ready",
      generating_archives: "Creating download packages…",
      ready: "Downloads ready",
      probe_failed: "Audio inspection interrupted or failed",
      processing_failed: "Normalization interrupted or failed",
      planning_failed: "Planning interrupted or failed",
      export_failed: "Part export interrupted or failed",
      manifests_failed: "Manifest creation interrupted or failed",
      archives_failed: "Packaging interrupted or failed",
    };
    return labels[state || "uploaded"];
  }

  function setLifecycleError(message) {
    lifecycleError.textContent = message;
    lifecycleError.hidden = !message;
  }

  async function recoveryAction(path) {
    if (uploading || !lastLecture) return;
    const lectureUrl = appUrl(`/api/lectures/${encodeURIComponent(lastLecture)}`);
    setBusy(true);
    lifecycle.textContent = path === "retry" ? "Retrying the failed step…" : "Restarting from the original recording…";
    setLifecycleError("");
    try {
      await jsonRequest(`${lectureUrl}/${path}`, { method: "POST" });
      showSuccess(await jsonRequest(lectureUrl));
    } catch (failure) {
      lifecycle.textContent = "Recovery needs attention";
      setLifecycleError(failure.message || "Request failed. Check lecture status before retrying.");
      lifecycleError.focus();
    } finally {
      setBusy(false);
    }
  }

  retryButton.addEventListener("click", () => recoveryAction("retry"));
  restartButton.addEventListener("click", () => recoveryAction("restart-processing"));

  function showImages(session) {
    const body = document.getElementById("image-metadata-rows");
    body.replaceChildren();
    const records = session.image_metadata;
    document.getElementById("image-metadata-status").textContent = Array.isArray(records)
      ? (records.length ? `${records.length} images checked` : "No images uploaded")
      : "Image metadata was not checked for this earlier lecture.";
    body.closest(".image-table-scroll").hidden = !Array.isArray(records) || !records.length;
    const corrections = new Map((session.image_clock_corrections || []).map((record) => [record.image_id, record]));
    for (const image of Array.isArray(records) ? records : []) {
      const row = document.createElement("tr");
      const time = image.capture_time || "Manual timing required";
      const correction = corrections.get(image.image_id);
      const adjusted = correction && correction.adjusted_capture_time;
      const warnings = [...(image.warnings || []), ...(correction ? correction.warnings || [] : [])];
      const values = [image.original_filename || image.filename, time,
        adjusted || "Unavailable", image.capture_time_source || "None", warnings.join(" ") || "OK"];
      for (const value of values) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.appendChild(cell);
      }
      body.appendChild(row);
    }
  }

  function showVisualTimeline(session) {
    const timeline = session.visual_timeline;
    const rows = timeline && Array.isArray(timeline.visuals) ? timeline.visuals : [];
    const body = document.getElementById("visual-timeline-rows");
    body.replaceChildren();
    body.closest(".image-table-scroll").hidden = !rows.length;
    document.getElementById("visual-timeline-status").textContent = rows.length
      ? `${timeline.aligned_count} aligned · ${rows.length - timeline.aligned_count} need attention · Aligned rows sorted by global audio time`
      : "No image timestamps available.";
    for (const visual of rows) {
      const row = document.createElement("tr");
      for (const value of [visual.filename, visual.adjusted_capture_time || visual.raw_capture_time || "Unavailable",
        visual.global_time || "Unavailable", [visual.status, ...(visual.warnings || [])].join(" · ")]) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.appendChild(cell);
      }
      body.appendChild(row);
    }
  }

  function showVisualParts(session) {
    const mapping = session.visual_part_mapping;
    const rows = mapping && Array.isArray(mapping.visuals) ? mapping.visuals : [];
    const body = document.getElementById("visual-parts-rows");
    body.replaceChildren();
    body.closest(".image-table-scroll").hidden = !rows.length;
    document.getElementById("visual-parts-status").textContent = !mapping
      ? "Part mapping unavailable."
      : mapping.status === "ready" ? `${mapping.mapped_count} images mapped to exported parts`
        : mapping.error || "Export the current audio parts to map images.";
    for (const visual of rows) {
      const row = document.createElement("tr");
      const local = (visual.included_in_parts || []).map((part) =>
        `Part ${part.part_index}: ${part.local_time}${part.is_primary ? " (primary)" : " (overlap context)"}`).join(" · ");
      for (const value of [visual.filename, visual.global_time || "Unavailable",
        visual.primary_part_index == null ? "Unassigned" : String(visual.primary_part_index), local || "Unavailable",
        [visual.status, ...(visual.notes || []), ...(visual.warnings || [])].join(" · ")]) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.appendChild(cell);
      }
      body.appendChild(row);
    }
  }

  function showStartTime(session) {
    const state = session.audio_start_time || {};
    const local = state.local_datetime;
    startClock.value = local ? local.slice(11, 19) : "";
    startOtherDate.checked = state.date_source === "user_selected_date";
    startDate.value = local ? local.slice(0, 10) : session.lecture_date;
    startDate.hidden = !startOtherDate.checked;
    startDate.disabled = !startOtherDate.checked;
    startDate.required = startOtherDate.checked;
    startOffset.value = state.timezone_offset || "";
    document.getElementById("audio-start-date-help").textContent = `Uses lecture date ${session.lecture_date} unless you choose another date.`;
    startStatus.textContent = `${state.status || "unknown"}${local ? ` · ${state.aware_datetime || local} · ${state.timezone_known ? "UTC offset known" : "Timezone unknown"}` : " · Recording start not confirmed"}`;
    const candidates = state.metadata_candidates || [];
    document.getElementById("audio-start-candidate").textContent = candidates.length
      ? `Candidate from media metadata (as recorded): ${candidates.map((candidate) => `${candidate.raw_value} (${candidate.source}${candidate.status === "invalid" ? ", invalid timestamp" : ""})`).join("; ")}. Creation time may differ from recording start; confirm manually.`
      : "No start-time candidate from media metadata.";
  }

  function showClockOffset(session) {
    const seconds = session.visual_clock_offset_seconds || 0;
    clockOffset.value = String(seconds);
    clockStatus.textContent = `${seconds >= 0 ? "+" : ""}${seconds} seconds · ${session.clock_offset_source || "default_zero"}`;
  }

  clockForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (uploading || !lastLecture || !clockForm.reportValidity()) return;
    const seconds = Number(clockOffset.value);
    if (!Number.isInteger(seconds)) {
      clockStatus.textContent = "Enter a whole number of seconds.";
      return;
    }
    const lectureId = lastLecture;
    setBusy(true);
    clockStatus.textContent = "Saving clock correction…";
    try {
      const response = await fetch(appUrl(`/api/lectures/${encodeURIComponent(lectureId)}/visual-clock-offset`), {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ visual_clock_offset_seconds: seconds }),
      });
      const session = await response.json();
      if (!response.ok) throw new Error(typeof session.detail === "string" ? session.detail : "Invalid clock correction. Enter integer seconds.");
      showClockOffset(session);
      showImages(session);
      showVisualTimeline(session);
      showVisualParts(session);
    } catch (failure) {
      clockStatus.textContent = failure.message || "Clock correction could not be saved. Check lecture status before retrying.";
    } finally {
      setBusy(false);
    }
  });

  startOtherDate.addEventListener("change", () => {
    startDate.hidden = !startOtherDate.checked;
    startDate.disabled = !startOtherDate.checked;
    startDate.required = startOtherDate.checked;
    if (!startOtherDate.checked) startDate.value = lastLectureDate;
  });

  async function saveStartTime(clear) {
    if (uploading || !lastLecture) return;
    if (!clear && !startForm.reportValidity()) return;
    const payload = clear ? { time: null } : {
      time: startClock.value,
      date: startOtherDate.checked ? startDate.value : null,
      timezone_offset: startOffset.value.trim() || null,
    };
    const lectureId = lastLecture;
    setBusy(true);
    startStatus.textContent = "Saving recording start…";
    try {
      const response = await fetch(appUrl(`/api/lectures/${encodeURIComponent(lectureId)}/audio-start-time`), {
        method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const session = await response.json();
      if (!response.ok) throw new Error(typeof session.detail === "string" ? session.detail : "Invalid recording start. Check the time, date, and UTC offset.");
      showStartTime(session);
      showVisualTimeline(session);
      showVisualParts(session);
    } catch (failure) {
      startStatus.textContent = failure.message || "Recording start could not be saved. Check lecture status before retrying.";
    } finally {
      setBusy(false);
    }
  }

  startForm.addEventListener("submit", (event) => {
    event.preventDefault();
    saveStartTime(false);
  });
  document.getElementById("audio-start-clear").addEventListener("click", () => saveStartTime(true));

  audio.addEventListener("change", selections);
  photos.addEventListener("change", selections);
  const audioField = document.getElementById("audio-field");
  audioField.addEventListener("dragover", (event) => {
    if (!Array.from(event.dataTransfer.types).includes("Files")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = uploading ? "none" : "copy";
    audioField.toggleAttribute("data-dragging", !uploading);
  });
  audioField.addEventListener("dragleave", (event) => {
    if (!audioField.contains(event.relatedTarget)) audioField.removeAttribute("data-dragging");
  });
  audioField.addEventListener("drop", (event) => {
    event.preventDefault();
    audioField.removeAttribute("data-dragging");
    if (uploading) return;
    const files = event.dataTransfer.files;
    if (!files.length) return;
    if (files.length !== 1) {
      showError("Drop one audio recording at a time.");
      return;
    }
    try {
      audio.files = files;
    } catch {
      showError("Use Choose audio to select your recording.");
      return;
    }
    selections();
  });
  removeAudio.addEventListener("click", () => {
    audio.value = "";
    selections();
    audio.focus();
  });
  clearPhotos.addEventListener("click", () => {
    photos.value = "";
    selections();
    photos.focus();
  });
  course.addEventListener("input", () => course.setCustomValidity(""));

  function showProcessing(session) {
    const processing = session.audio_processing;
    canPlan = Boolean(processing && processing.success);
    planButton.disabled = uploading || !canPlan;
    processedDownload.hidden = true;
    if (!processing) {
      processingMessage.textContent = "Adjusts low recording levels when needed.";
    } else if (processing.success && processing.status === "not_needed") {
      processingMessage.textContent = "The original recording passed the level check.";
      if (processing.warnings && processing.warnings.length) processingMessage.textContent += " · Check status for warnings";
      processedDownload.href = appUrl(`/api/lectures/${encodeURIComponent(session.lecture_id)}/processed-audio`);
      processedDownload.textContent = "Download original audio →";
      processedDownload.hidden = false;
    } else if (processing.success) {
      const before = Number(processing.input_duration_seconds).toFixed(2);
      const after = Number(processing.output_duration_seconds).toFixed(2);
      const gain = Number(processing.parameters.gain_filter.gain_db).toFixed(2);
      processingMessage.textContent = `Normalized · +${gain} dB · ${before}s → ${after}s`;
      if (processing.warnings && processing.warnings.length) processingMessage.textContent += " · Check status for warnings";
      processedDownload.href = appUrl(`/api/lectures/${encodeURIComponent(session.lecture_id)}/processed-audio`);
      processedDownload.hidden = false;
      processedDownload.textContent = "Download processed audio →";
    } else {
      processingMessage.textContent = processing.error || "Processing is in progress.";
      if (processing.duration_integrity && !processing.duration_integrity.passed) {
        processingMessage.textContent += " Timing mismatch: output was not accepted.";
      }
    }
  }

  function timelineTime(seconds) {
    const milliseconds = Math.round(seconds * 1000);
    const hours = Math.floor(milliseconds / 3600000);
    const minutes = Math.floor(milliseconds / 60000) % 60;
    const remainder = (milliseconds % 60000) / 1000;
    return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${remainder.toFixed(3).padStart(6, "0")}`;
  }

  function showSegmentation(session) {
    const analysis = session.audio_segmentation;
    const preview = document.getElementById("segmentation-preview");
    const segments = document.getElementById("segment-list");
    const boundaries = document.getElementById("boundary-list");
    canExport = Boolean(analysis && analysis.success && analysis.plan && analysis.source
      && canPlan && analysis.source.processing_run_id === session.audio_processing.run_id);
    exportButton.disabled = uploading || !canExport;
    preview.hidden = true;
    segments.replaceChildren();
    boundaries.replaceChildren();
    if (!analysis) {
      segmentationMessage.textContent = "Available after the audio level check.";
      return;
    }
    if (!analysis.success || !analysis.plan) {
      segmentationMessage.textContent = analysis.error || "Quiet analysis is in progress.";
      return;
    }
    const plan = analysis.plan;
    const currentRun = session.audio_processing && session.audio_processing.run_id;
    const stale = !canPlan || !analysis.source || analysis.source.processing_run_id !== currentRun;
    segmentationMessage.textContent = `${plan.segments.length} planned segments · ${analysis.quiet_regions.length} quiet regions · ${timelineTime(plan.timeline_end_seconds)} total${stale ? " · Earlier audio processing run; plan again for current audio" : ""}`;
    for (const segment of plan.segments) {
      const item = document.createElement("li");
      item.textContent = `${timelineTime(segment.global_start_seconds)} → ${timelineTime(segment.global_end_seconds)} (${timelineTime(segment.duration_seconds)})`;
      segments.append(item);
    }
    for (const boundary of plan.boundaries) {
      const item = document.createElement("li");
      const quiet = boundary.quiet_interval;
      item.textContent = `${timelineTime(boundary.global_timestamp_seconds)} · ${quiet ? `Quiet region ${timelineTime(quiet.start_seconds)}–${timelineTime(quiet.end_seconds)}` : "Target fallback: no suitable quiet region in the search window"} · ${boundary.distance_from_ideal_seconds.toFixed(3)}s from target`;
      boundaries.append(item);
    }
    if (!plan.boundaries.length) {
      const item = document.createElement("li");
      item.textContent = "No internal boundaries needed; the recording is at or below target duration.";
      boundaries.append(item);
    }
    preview.hidden = false;
  }

  function showExports(session) {
    const exports = session.audio_exports;
    const results = document.getElementById("export-results");
    const list = document.getElementById("audio-part-list");
    results.hidden = true;
    list.replaceChildren();
    if (!exports) {
      exportStatus.textContent = "Available after planning segments.";
      return;
    }
    if (!exports.success || !Array.isArray(exports.parts) || !/^[0-9a-f]{32}$/.test(exports.run_id)) {
      exportStatus.textContent = exports.error || "Audio parts are being exported.";
      return;
    }
    const stale = !session.audio_segmentation || !canExport
      || exports.plan_run_id !== session.audio_segmentation.run_id;
    exportStatus.textContent = `${timelineTime(exports.total_duration_seconds)} total · ${exports.parts.length} parts · Up to ${exports.overlap_seconds}s overlap${stale ? " · Earlier plan; export again for the current plan" : ""}`;
    for (const part of exports.parts) {
      if (!part.success || !Number.isInteger(part.part_index) || part.part_index < 1) continue;
      const item = document.createElement("li");
      const details = document.createElement("p");
      details.textContent = `${part.global_start_human} → ${part.global_end_human} · ${timelineTime(part.duration_seconds)} · ${fileSize(part.size_bytes)}`;
      const link = document.createElement("a");
      link.className = "status-link";
      link.textContent = `Download part ${part.part_index} →`;
      link.href = appUrl(`/api/lectures/${encodeURIComponent(session.lecture_id)}/audio-parts/${encodeURIComponent(exports.run_id)}/${part.part_index}`);
      item.append(details, link);
      list.append(item);
    }
    results.hidden = false;
  }

  exportButton.addEventListener("click", async () => {
    if (uploading || !lastLecture || !canExport) return;
    setBusy(true);
    exportStatus.textContent = "Exporting and verifying audio parts…";
    document.getElementById("export-results").hidden = true;
    try {
      const response = await fetch(appUrl(`/api/lectures/${encodeURIComponent(lastLecture)}/export-parts`), { method: "POST" });
      const session = await response.json();
      if (!response.ok) throw new Error(typeof session.detail === "string" ? session.detail : "Export request failed.");
      showExports(session);
      showVisualParts(session);
      showLifecycle(session);
    } catch (failure) {
      exportStatus.textContent = "Export needs attention.";
      setLifecycleError(failure.message || "Check lecture status before retrying.");
    } finally {
      setBusy(false);
    }
  });

  planButton.addEventListener("click", async () => {
    if (uploading || !lastLecture || !canPlan) return;
    setBusy(true);
    segmentationMessage.textContent = "Analyzing quiet regions to plan segments…";
    try {
      const response = await fetch(appUrl(`/api/lectures/${encodeURIComponent(lastLecture)}/plan-segments`), { method: "POST" });
      const session = await response.json();
      if (!response.ok) throw new Error(typeof session.detail === "string" ? session.detail : "Planning request failed.");
      showSegmentation(session);
      showExports(session);
      showVisualParts(session);
      showLifecycle(session);
    } catch (failure) {
      segmentationMessage.textContent = "Segment planning needs attention.";
      setLifecycleError(failure.message || "Check lecture status before retrying.");
    } finally {
      setBusy(false);
    }
  });

  normalizeButton.addEventListener("click", async () => {
    if (uploading || !lastLecture) return;
    const lectureId = lastLecture;
    setBusy(true);
    processingMessage.textContent = "Checking levels and applying normalization if needed…";
    try {
      const response = await fetch(appUrl(`/api/lectures/${encodeURIComponent(lectureId)}/normalize`), { method: "POST" });
      const session = await response.json();
      if (!response.ok) throw new Error(typeof session.detail === "string" ? session.detail : "Processing request failed.");
      showProcessing(session);
      showSegmentation(session);
      showExports(session);
      showVisualParts(session);
      showLifecycle(session);
    } catch (failure) {
      processingMessage.textContent = "Audio processing needs attention.";
      setLifecycleError(failure.message || "Check lecture status before retrying.");
    } finally {
      setBusy(false);
    }
  });

  const pendingKey = window.recoraStorageKey("recora-demo-pending-upload");
  let pendingUpload = null;
  try { pendingUpload = JSON.parse(localStorage.getItem(pendingKey)); } catch { /* Storage may be unavailable. */ }

  function rememberPending(value) {
    pendingUpload = value;
    try {
      if (value) localStorage.setItem(pendingKey, JSON.stringify(value));
      else localStorage.removeItem(pendingKey);
    } catch { /* An active page can still retry without browser storage. */ }
  }

  async function jsonRequest(url, options = {}) {
    const response = await fetch(url, { cache: "no-store", ...options });
    let body;
    try { body = await response.json(); } catch { body = null; }
    if (!response.ok) {
      const failure = new Error(body && typeof body.detail === "string" ? body.detail.slice(0, 220)
        : response.status === 413 ? "This request is too large. Try a shorter recording or the sample."
          : `Request failed (${response.status}). Check the connection and retry.`);
      failure.status = response.status;
      throw failure;
    }
    return body;
  }

  function sendChunk(uploadId, index, file, start, end, digest, completed, total) {
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      request.open("PUT", appUrl(`/api/uploads/${uploadId}/files/${index}`));
      request.setRequestHeader("Content-Type", "application/octet-stream");
      request.setRequestHeader("Content-Range", `bytes ${start}-${end - 1}/${file.size}`);
      request.setRequestHeader("X-Chunk-SHA256", digest);
      request.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) showUploadPercent(completed + event.loaded, total);
      });
      request.addEventListener("load", () => {
        if (request.status === 200) resolve();
        else {
          let body;
          try { body = JSON.parse(request.responseText); } catch { body = null; }
          reject(new Error(body && typeof body.detail === "string" ? body.detail
            : request.status === 413 ? "The upload chunk is too large for the demo server."
              : `Chunk request failed (${request.status}).`));
        }
      });
      request.addEventListener("error", () => reject(new Error("Connection lost during a chunk.")));
      request.addEventListener("abort", () => reject(new Error("Chunk upload was interrupted.")));
      request.send(file.slice(start, end));
    });
  }

  function showUploadPercent(bytes, total) {
    progressBar.value = Math.min(99, Math.floor(bytes / total * 100));
    uploadPercent.textContent = `${progressBar.value}%`;
    progressTrack.hidden = false;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (uploading) return;
    course.setCustomValidity(course.value.trim() ? "" : "Enter a course name.");
    if (!form.reportValidity()) return;
    if (audio.files.length !== 1 || audio.files[0].size === 0) {
      showError("Choose one audio file that is not empty.");
      return;
    }

    const files = [audio.files[0], ...photos.files];
    const total = files.reduce((sum, file) => sum + file.size, 0);
    if (files[0].size > demoConfig.audio_bytes) {
      showError("This recording exceeds the demo size limit. Try a shorter recording or the sample.");
      return;
    }
    if (photos.files.length > demoConfig.photo_count || total - files[0].size > demoConfig.photos_bytes
        || Array.from(photos.files).some(file => file.size > demoConfig.photo_bytes)) {
      showError("The selected photos exceed the demo limits. Remove some photos or choose smaller files.");
      return;
    }
    if (files.some(file => !file.size)) {
      showError("One of the selected photos is empty. Replace or clear the photos to continue.");
      return;
    }
    if (!window.crypto?.subtle) {
      showError("Open RECORA over HTTPS or from localhost to upload files.");
      return;
    }
    error.hidden = true;
    success.hidden = true;
    progress.hidden = false;
    progressTrack.hidden = true;
    progressMessage.textContent = "Preparing upload…";
    submitLabel.textContent = "Processing lecture…";
    setBusy(true);
    progressMessage.focus();
    let fingerprint;
    try {
      const descriptor = JSON.stringify({ course: course.value.trim(), date: date.value,
        files: files.map(file => [file.name, file.size, file.type]) });
      const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(descriptor));
      fingerprint = [...new Uint8Array(hash)].map(value => value.toString(16).padStart(2, "0")).join("");
      let state;
      if (pendingUpload && pendingUpload.fingerprint === fingerprint) {
        try { state = await jsonRequest(appUrl(`/api/uploads/${pendingUpload.uploadId}`)); }
        catch (failure) {
          if (failure.status !== 404) throw failure;
          rememberPending(null);
        }
      }
      if (!state) {
        state = await jsonRequest(appUrl("/api/uploads"), { method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ course_name: course.value.trim(), lecture_date: date.value,
            files: files.map(file => ({ filename: file.name, content_type: file.type || "application/octet-stream",
              size_bytes: file.size })) }) });
        rememberPending({ uploadId: state.upload_id, fingerprint });
      }
      if (state.status !== "finalized") {
        if (!Array.isArray(state.files) || state.files.length !== files.length) throw new Error("Upload session metadata is invalid.");
        progressMessage.textContent = "Uploading lecture files…";
        let previousBytes = 0;
        for (let index = 0; index < files.length; index++) {
          if (state.files[index].offset > 0) {
            const first = await files[index].slice(0, Math.min(state.chunk_bytes, files[index].size)).arrayBuffer();
            const firstHash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", first))]
              .map(value => value.toString(16).padStart(2, "0")).join("");
            if (firstHash !== state.files[index].first_chunk_sha256) {
              throw new Error(`Selected ${files[index].name} differs from the saved upload. Choose the original file.`);
            }
          }
          while (state.files[index].offset < files[index].size) {
            const start = state.files[index].offset;
            const end = Math.min(start + state.chunk_bytes, files[index].size);
            const bytes = await files[index].slice(start, end).arrayBuffer();
            const hash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))]
              .map(value => value.toString(16).padStart(2, "0")).join("");
            let failure;
            for (let attempt = 0; attempt < 3; attempt++) {
              const completed = previousBytes + start;
              showUploadPercent(completed, total);
              try {
                await sendChunk(state.upload_id, index, files[index], start, end, hash, completed, total);
                failure = null;
                break;
              } catch (caught) {
                failure = caught;
                state = await jsonRequest(appUrl(`/api/uploads/${state.upload_id}`));
                if (state.status === "finalized" || state.files[index].offset >= end) { failure = null; break; }
                if (state.files[index].offset !== start) break;
              }
            }
            if (failure) throw failure;
            if (state.status === "finalized") break;
            state = await jsonRequest(appUrl(`/api/uploads/${state.upload_id}`));
          }
          if (state.status === "finalized") break;
          previousBytes += files[index].size;
        }
      }
      progressTrack.hidden = true;
      progressMessage.textContent = state.status === "finalized"
        ? "Loading the saved lecture…" : "Saving originals and inspecting the media…";
      let session;
      if (state.status === "finalized") {
        session = await jsonRequest(appUrl(`/api/lectures/${state.lecture_id}`));
      } else {
        try {
          session = await jsonRequest(appUrl(`/api/uploads/${state.upload_id}/finalize`), { method: "POST" });
        } catch (failure) {
          let current;
          try { current = await jsonRequest(appUrl(`/api/uploads/${state.upload_id}`)); } catch { /* Keep original failure. */ }
          if (!current || current.status !== "finalized") throw failure;
          session = await jsonRequest(appUrl(`/api/lectures/${current.lecture_id}`));
        }
      }
      rememberPending(null);
      progress.hidden = true;
      showSuccess(session);
    } catch (failure) {
      if ([413, 415].includes(failure.status)) rememberPending(null);
      progressTrack.hidden = true;
      const canResume = pendingUpload && pendingUpload.fingerprint === fingerprint;
      progress.hidden = !canResume;
      progressMessage.textContent = canResume ? "Upload interrupted. Process again with the original files to resume." : "";
      showError(failure instanceof TypeError ? "Could not connect to RECORA. Check your connection and try again."
        : failure.message || "The upload could not finish. Try again.");
    } finally {
      setBusy(false);
      submitLabel.textContent = "Process lecture";
    }
  });

  sampleButton.addEventListener("click", async () => {
    setBusy(true);
    sampleStatus.hidden = false;
    error.hidden = true;
    sampleStatus.textContent = "Loading the sample recording and diagram…";
    let session;
    try {
      session = await jsonRequest(appUrl("/api/demo/sample"), { method: "POST" });
      const base = appUrl(`/api/lectures/${encodeURIComponent(session.lecture_id)}`);
      for (const [step, field, message] of [
        ["normalize", "audio_processing", "Checking the sample’s loudness…"],
        ["plan-segments", "audio_segmentation", "Planning the sample’s audio parts…"],
        ["export-parts", "audio_exports", "Exporting the sample audio…"],
      ]) {
        sampleStatus.textContent = message;
        session = await jsonRequest(`${base}/${step}`, { method: "POST" });
        if (!session[field]?.success) throw new Error(session[field]?.error || "The sample step could not finish.");
      }
      sampleStatus.textContent = "Sample processed. Open lecture results to prepare downloads.";
      showSuccess(session);
    } catch (failure) {
      if (session) showSuccess(session);
      sampleStatus.textContent = failure.message || "The sample could not finish. Try again.";
    } finally {
      setBusy(false);
    }
  });

  date.value = localToday();
  selections();
  window.recoraDemoConfig.then(config => {
    demoConfig = config;
    setBusy(uploading);
  });
  if (pendingUpload && /^[0-9a-f]{32}$/.test(pendingUpload.uploadId || "")) {
    progress.hidden = false;
    progressMessage.textContent = "An upload is saved. Enter the same course and date, reselect the files, then choose Process lecture to resume.";
  }
  const lectureId = new URLSearchParams(window.location.search).get("lecture");
  if (lectureId && /^[0-9a-f]{32}$/.test(lectureId)) {
    setBusy(true);
    fetch(appUrl(`/api/lectures/${encodeURIComponent(lectureId)}`))
      .then(async (response) => {
        const session = await response.json();
        if (!response.ok) throw new Error("Lecture status could not be loaded.");
        showSuccess(session);
      })
      .catch((failure) => showError(failure.message || "Lecture status could not be loaded."))
      .finally(() => setBusy(false));
  }
})();
