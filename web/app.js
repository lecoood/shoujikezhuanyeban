const state = {
  profiles: [],
  repairProfile: null,
  providers: [],
  template: null,
  artworks: [],
  exports: [],
  generationJobs: [],
  activeProfile: "",
  selectedArtwork: null,
  selectionRequest: 0,
  referenceImages: [],
  submittingReferences: false,
  uploadingReferenceId: "",
  referenceQueueReady: false,
  referenceQueueScope: "",
  editingReferenceQueue: false,
  runningReferenceQueue: false,
  referenceQueueTimer: null,
  submittingGeneration: false,
  pastedReferenceCount: 0,
  selectedScreen: "design",
  openSceneIndex: 0,
  jobTimer: null,
  pollingJobs: false,
  draftTimer: null,
  designDrafts: {},
  designReview: null,
  transformTimer: null,
  convertingArtworkId: null,
  deletingArtworkIds: new Set(),
  deletedArtworkIds: new Set(),
  uploadingArtworkPhoto: false,
  exporting: false,
  artworkReview: null,
  artworkReviewRequest: 0,
  artworkReviewScrollAnchor: null,
  caseExtraction: null,
  caseExtractionTimer: null,
  pollingCaseExtraction: false,
};
const $ = (id) => document.getElementById(id);
const unsupportedDirectModelMessage = "此模型暂不支持接近 1:2 的直接生图。请选择 Seedream v5 Pro 或 Hy Image 3.5。";
const unsupportedReferenceModelMessage = "参考图生图需要 Seedream v5 Pro。";
const referenceImageMaximumBytes = 20 * 1024 * 1024;
const printAreaGuidance = $("print-area-guidance").textContent;
const manualPrintAreaGuidance = "打开「显示打印区与参考线」，对照紫色打印区内的两条横向参考线检查主体。上方 40% 留作背景，主体底边靠近距底部 10% 的参考线。打印区和黄色内侧边界按厂家参考图估算。参考线仅供屏幕校对，不进入生图图案或导出文件。";
const templateOverlayUrl = "/api/template/overlay.png?v=20261216.7";
const transformFields = ["visible", "scale", "opacity", "rotation", "x-offset", "y-offset"];
const providerCapacityMessage = "服务商并发名额暂满，系统会自动等待并重试。";
function captureWorkScrollAnchor() {
  const screen = state.selectedScreen;
  const list = screen === "artworks" ? $("artwork-grid") : screen === "exports" ? $("export-grid") : null;
  if (!list) return null;
  const visibleCards = [...list.querySelectorAll("[data-scroll-anchor]")]
    .map((item) => ({ item, rect: item.getBoundingClientRect() }))
    .filter(({ rect }) => rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < window.innerHeight)
    .sort((left, right) => Math.abs(left.rect.top) - Math.abs(right.rect.top));
  return {
    screen,
    candidates: visibleCards.map(({ item, rect }) => ({ id: item.dataset.scrollAnchor || "", top: rect.top })),
    scrollY: window.scrollY,
  };
}

function restoreWorkScrollAnchor(saved) {
  if (!saved || saved.screen !== state.selectedScreen) return;
  requestAnimationFrame(() => {
    if (saved.screen !== state.selectedScreen) return;
    const list = saved.screen === "artworks" ? $("artwork-grid") : $("export-grid");
    const cards = [...list.querySelectorAll("[data-scroll-anchor]")];
    const candidate = saved.candidates.find(({ id }) => id && cards.some((card) => card.dataset.scrollAnchor === id));
    const card = candidate && cards.find((item) => item.dataset.scrollAnchor === candidate.id);
    if (card) {
      const offset = card.getBoundingClientRect().top - candidate.top;
      if (Math.abs(offset) > 0.5) window.scrollBy(0, offset);
    } else {
      window.scrollTo(0, saved.scrollY);
    }
  });
}

function rememberExport(record) {
  if (!record) return;
  state.exports = [record, ...state.exports.filter((item) => item.export_id !== record.export_id)];
  $("export-count").textContent = String(state.exports.length);
}

async function api(path, options = {}) {
  const isFormData = typeof FormData !== "undefined" && options.body instanceof FormData;
  const headers = { ...options.headers };
  if (options.body && !isFormData && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, {
    ...options,
    headers,
  });
  const type = response.headers.get("content-type") || "";
  const payload = type.includes("application/json") ? await response.json() : null;
  if (!response.ok) {
    if ((response.status === 401 || response.headers.get("X-Imprint-Session-Ended")) &&
        accountInfo && !path.startsWith("/api/auth/")) {
      location.reload();
    }
    const message = payload?.detail?.message || payload?.detail || payload?.message || `HTTP ${response.status}`;
    const error = new Error(typeof message === "string" ? message : JSON.stringify(message));
    error.status = response.status;
    error.detail = payload?.detail;
    throw error;
  }
  return payload;
}

function createProductIdField(input) {
  let revision = 0;
  let manual = false;
  input.addEventListener("input", () => {
    revision += 1;
    manual = Boolean(input.value.trim());
  });

  return {
    exportBody() {
      return manual ? { product_id: input.value.trim() } : {};
    },
    async refresh() {
      const request = ++revision;
      manual = false;
      input.value = "";
      input.placeholder = "留空自动编号";
      try {
        const result = await api("/api/exports/next-product-id", { cache: "no-store" });
        if (request !== revision) return;
        input.value = result.product_id;
        input.placeholder = result.product_id;
      } catch {
        // An automatic export still receives an ID when the preview is unavailable.
      }
    },
  };
}

const deliveryProductId = createProductIdField($("product-id"));
const reviewProductId = createProductIdField($("review-product-id"));

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[character]);
}

function showToast(message) {
  const toast = $("toast");
  toast.textContent = message;
  toast.classList.add("show");
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => toast.classList.remove("show"), 3000);
}

function setMessage(id, message, kind = "") {
  const element = $(id);
  element.textContent = message;
  element.className = `form-message ${kind}`.trim();
}

function setScreen(name) {
  state.selectedScreen = name;
  document.querySelectorAll(".screen").forEach((screen) => screen.classList.toggle("active", screen.id === `screen-${name}`));
  document.querySelectorAll(".nav-item").forEach((button) => button.classList.toggle("active", button.dataset.screen === name));
  const labels = { design: "设计工作台", "case-extraction": "手机壳印花提取", artworks: "作品列表", exports: "导出列表", models: "模型配置", accounts: "账号管理", delivery: "交付导出", "export-settings": "导出设置" };
  $("page-crumb").textContent = labels[name] || "设计工作台";
  if (name === "artworks") renderArtworks({ preserveScroll: false });
  if (name === "exports") renderExports({ preserveScroll: false });
  if (name === "delivery") {
    fillDeliverySelect();
    if (name !== state.previousScreen) deliveryProductId.refresh();
  }
  if (name === "accounts") loadMembers();
  if (name !== state.previousScreen) window.scrollTo({ top: 0, behavior: "smooth" });
  state.previousScreen = name;
}

function caseExtractionSetMessage(message, kind = "") {
  setMessage("case-extraction-message", message, kind);
}

function positionCaseCorners() {
  const { corners, source_size: [width, height] } = state.caseExtraction;
  const source = $("case-extraction-source");
  const normalized = corners.map(([x, y]) => [x / width * 100, y / height * 100]);
  source.querySelector("polygon").setAttribute("points", normalized.map((point) => point.join(",")).join(" "));
  source.querySelectorAll("[data-case-corner]").forEach((handle) => {
    const [x, y] = normalized[Number(handle.dataset.caseCorner)];
    handle.style.left = `${x}%`;
    handle.style.top = `${y}%`;
  });
}

function renderCaseExtraction(snapshot) {
  const status = snapshot?.status || "idle";
  const tag = $("case-extraction-status-tag");
  const labels = { idle: "等待上传", queued: "排队中", running: "提取中", needs_correction: "需要校正", succeeded: "已完成", failed: "失败", cancelled: "已取消" };
  tag.textContent = labels[status] || status;
  const source = $("case-extraction-source");
  const sourceUrl = snapshot?.source_url;
  const needsCorrection = ["needs_correction", "failed"].includes(status) && !snapshot.artwork_id && !retrievalOnly();
  if (sourceUrl) {
    const [width, height] = snapshot.source_size || [];
    const showCorners = width > 0 && height > 0 && (snapshot.corners?.length === 4 || needsCorrection);
    if (showCorners && snapshot.corners?.length !== 4) {
      const halfWidth = Math.min(width * 0.32, height * 0.21);
      const left = Math.round(width / 2 - halfWidth), right = Math.round(width / 2 + halfWidth);
      const top = Math.round(height / 2 - 2 * halfWidth), bottom = Math.round(height / 2 + 2 * halfWidth);
      snapshot.corners = [[left, top], [right, top], [right, bottom], [left, bottom]];
    }
    const outline = showCorners ? '<svg class="case-extraction-outline" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true"><polygon vector-effect="non-scaling-stroke"></polygon></svg>' : "";
    const handles = showCorners && needsCorrection ? ["左上", "右上", "右下", "左下"].map((label, index) => (
      `<button type="button" class="case-extraction-handle" data-case-corner="${index}" aria-label="调整${label}角"></button>`
    )).join("") : "";
    const maxWidth = width > 0 && height > 0 ? ` style="max-width:${420 * width / height}px"` : "";
    source.innerHTML = `<div class="case-extraction-source-inner"${maxWidth}><img class="case-extraction-image" src="${escapeHtml(sourceUrl)}" alt="手机壳原图">${outline}${handles}</div>`;
    if (showCorners) positionCaseCorners();
  }
  const result = $("case-extraction-result");
  const resultUrl = snapshot?.result_url;
  if (resultUrl) result.innerHTML = `<img class="case-extraction-image" src="${escapeHtml(resultUrl)}" alt="提取后的平面印花">`;
  else if (status !== "idle") {
    const progress = status === "running" ? `<span>${Number(snapshot.progress) || 0}%</span>` : "";
    result.innerHTML = `<span class="canvas-placeholder"><strong>${needsCorrection ? "等待四角校正" : escapeHtml(labels[status] || status)}</strong>${progress}</span>`;
  }
  $("case-extraction-correction-hint").classList.toggle("hidden", !needsCorrection);
  $("retry-case-extraction").classList.toggle("hidden", !needsCorrection);
  $("open-case-extraction-artwork").classList.toggle("hidden", !snapshot?.artwork_id);
  if (snapshot?.status === "failed") caseExtractionSetMessage(snapshot.message || "提取失败，原图和处理记录已保留。", "error");
  else if (snapshot?.status === "succeeded") caseExtractionSetMessage("印花提取完成，作品已创建，可打开预览并导出。", "success");
  else if (snapshot?.message) caseExtractionSetMessage(snapshot.message);
}

async function pollCaseExtraction() {
  const current = state.caseExtraction;
  if (!current?.intake_id || state.pollingCaseExtraction) return;
  state.pollingCaseExtraction = true;
  try {
    const snapshot = await api(`/api/case-extractions/${encodeURIComponent(current.intake_id)}`, { cache: "no-store" });
    if (current !== state.caseExtraction) return;
    state.caseExtraction = snapshot;
    renderCaseExtraction(state.caseExtraction);
    if (["queued", "processing", "running"].includes(snapshot.status)) return;
    window.clearInterval(state.caseExtractionTimer);
    state.caseExtractionTimer = null;
    if (snapshot.artwork_id) await loadArtworks();
  } catch (error) {
    if (current === state.caseExtraction) caseExtractionSetMessage(`读取提取进度失败：${error.message}`, "error");
  } finally {
    state.pollingCaseExtraction = false;
  }
}

function startCaseExtractionPolling() {
  window.clearInterval(state.caseExtractionTimer);
  state.caseExtractionTimer = window.setInterval(pollCaseExtraction, 1000);
  pollCaseExtraction();
}

async function submitCaseExtraction() {
  const file = $("case-extraction-file").files?.[0];
  if (!file) {
    caseExtractionSetMessage("请先选择手机壳照片。", "error");
    return;
  }
  const button = $("start-case-extraction");
  button.disabled = true;
  const formData = new FormData();
  formData.append("file", file, file.name);
  caseExtractionSetMessage("正在上传原图并识别手机壳壳面……");
  try {
    const result = await api("/api/case-extractions", { method: "POST", body: formData });
    state.caseExtraction = { ...result, intake_id: result.intake_id || result.extraction_id };
    renderCaseExtraction(state.caseExtraction);
    startCaseExtractionPolling();
  } catch (error) {
    caseExtractionSetMessage(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function retryCaseExtraction() {
  const current = state.caseExtraction;
  if (!current?.intake_id || current.corners?.length !== 4) return;
  const button = $("retry-case-extraction");
  button.disabled = true;
  caseExtractionSetMessage("正在按校正后的四角重新提取……");
  try {
    const result = await api(`/api/case-extractions/${encodeURIComponent(current.intake_id)}/corners`, {
      method: "PUT", body: JSON.stringify({ corners: current.corners }),
    });
    if (current !== state.caseExtraction) return;
    state.caseExtraction = result;
    renderCaseExtraction(state.caseExtraction);
    startCaseExtractionPolling();
  } catch (error) {
    caseExtractionSetMessage(error.message, "error");
  } finally { button.disabled = false; }
}
async function effectivePrompt() {
  const pendingOptions = state.referenceImages.find(scheduledReference)?.options;
  if (pendingOptions?.approved_prompt) return pendingOptions.approved_prompt;
  const selectedModel = state.profiles.find((profile) => profile.profile_id === $("profile").value);
  const settings = pendingOptions || {
    prompt: $("prompt").value.trim(),
    style: $("style").value,
    placement: $("placement").value,
    profile_id: selectedModel?.profile_id || "",
    model: selectedModel?.model || "",
  };
  const result = await api("/api/prompt-preview", {
    method: "POST",
    body: JSON.stringify({
      ...settings,
      reference: Boolean(pendingOptions) || state.referenceImages.some((reference) =>
        reference.status === "ready" && Boolean(reference.url)),
    }),
  });
  return result.prompt;
}

async function previewPrompt() {
  if (!state.runningReferenceQueue && state.referenceImages.some((item) => item.status === "unreceived")) {
    return openDesignPlan(referenceDesignSelection());
  }
  if (!state.referenceImages.some(scheduledReference)) return openDesignPlan(referenceDesignSelection());
  try {
    $("prompt-full").textContent = await effectivePrompt();
    $("prompt-dialog").showModal();
  } catch (error) {
    setMessage("design-message", error.message, "error");
  }
}

async function saveDraft() {
  window.clearTimeout(state.draftTimer);
  state.draftTimer = window.setTimeout(async () => {
    try {
      await api("/api/draft", {
        method: "PUT",
        body: JSON.stringify({
          prompt: $("prompt").value,
          style: $("style").value,
          placement: $("placement").value,
          artwork_id: state.selectedArtwork?.artwork_id || "",
          design_drafts: state.designDrafts,
        }),
      });
    } catch (error) {
      setMessage("design-message", `草稿保存失败：${error.message}`, "error");
    }
  }, 450);
}

function fillModelPicker() {
  const picker = $("profile");
  const current = state.activeProfile;
  picker.innerHTML = '<option value="">请选择模型配置</option>' + state.profiles.map((profile) => (
    `<option value="${escapeHtml(profile.profile_id)}">${escapeHtml(profile.name)} · ${escapeHtml(profile.model)}</option>`
  )).join("");
  picker.value = state.profiles.some((profile) => profile.profile_id === current) ? current : "";
  const active = state.profiles.find((profile) => profile.profile_id === picker.value);
  $("stat-model").textContent = active?.model || "尚未配置";
  $("stat-provider").textContent = active ? providerLabel(active.provider_type) : "配置模型后开始生成";
  updateDirectModelNote();
}

function updateDirectModelNote() {
  const profile = state.profiles.find((item) => item.profile_id === $("profile").value);
  const message = state.referenceImages.some((reference) => reference.status === "ready" && Boolean(reference.url)) && profile && !profile.reference_image_available
    ? unsupportedReferenceModelMessage
    : profile?.direct_mode_available === false ? unsupportedDirectModelMessage : "";
  const note = $("direct-model-note");
  note.classList.toggle("hidden", !message);
  note.textContent = message;
}

function referenceSubmissionId() {
  // randomUUID is unavailable at the workbench's temporary HTTP address.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

const referenceQueueOwner = referenceSubmissionId();
const scheduledReference = (reference) => ["waiting", "uploading", "unknown"].includes(reference.status);
const needsDesignConfirmation = (reference) => ["ready", "unreceived"].includes(reference.status);

function referenceDesignSelection() {
  const first = state.referenceImages.find((item) => item.status === "unreceived");
  const confirmation = first?.options?.confirmation_id;
  if (confirmation) {
    return state.referenceImages.filter((item) => item.options?.confirmation_id === confirmation &&
      ["unreceived", "waiting"].includes(item.status));
  }
  return state.referenceImages.filter(needsDesignConfirmation);
}
const referenceScope = () => state.referenceQueueScope;
const referenceAccountHeaders = () => ({ "X-Imprint-Reference-Account": referenceScope() });

function referenceRecord(reference) {
  const { url, ...record } = reference;
  return record;
}

function referenceQueueMessage(message) {
  $("reference-queue-message").textContent = message;
}

function referenceImageUrl(record) {
  if (record.file) return URL.createObjectURL(record.file);
  return record.artworkId ? `/api/artworks/${encodeURIComponent(record.artworkId)}/reference.png` : "";
}

function referenceJob(record) {
  if (!record.jobId || !record.jobStatus) return null;
  return {
    job_id: record.jobId, status: record.jobStatus, stage: record.jobStage,
    reference_name: record.name, message: record.message || "",
    failure_code: record.jobFailureCode, artwork_id: record.jobArtworkId,
    retryable_provider_limit: record.jobProviderLimited,
  };
}

function updateReferenceImages(records) {
  const previous = new Map(state.referenceImages.map((item) => [item.submissionId, item]));
  state.referenceImages = records.map((record) => {
    const old = previous.get(record.submissionId);
    previous.delete(record.submissionId);
    return { ...record, url: old?.url ?? referenceImageUrl(record) };
  });
  for (const record of previous.values()) {
    if (record.file && record.url) URL.revokeObjectURL(record.url);
  }
  renderReferenceImages();
}

async function loadReferenceQueue() {
  updateReferenceImages(await referenceQueue.load(referenceScope()));
}

async function addReferenceImages(references) {
  if (!state.referenceQueueReady || state.editingReferenceQueue) return false;
  state.editingReferenceQueue = true;
  renderReferenceControls();
  const records = references.map((reference) => referenceRecord({
    status: "ready", submissionId: referenceSubmissionId(), ...reference,
  }));
  let saved = 0;
  try {
    for (let start = 0; start < records.length; start += 10) {
      const group = records.slice(start, start + 10);
      await referenceQueue.saveMany(referenceScope(), group);
      state.referenceImages.push(...group.map((record) => ({ ...record, url: referenceImageUrl(record) })));
      saved += group.length;
    }
    return true;
  } catch (error) {
    const storage = error.name === "QuotaExceededError" ? "浏览器存储空间不足" : "浏览器队列保存失败";
    referenceQueueMessage(`${storage}。本次已保存 ${saved} 张，剩余 ${records.length - saved} 张需重新添加。`);
    return false;
  } finally {
    state.editingReferenceQueue = false;
    renderReferenceImages();
  }
}

async function removeReferenceImages(matches) {
  if (!state.referenceQueueReady || state.editingReferenceQueue) return;
  state.editingReferenceQueue = true;
  renderReferenceControls();
  try {
    for (const reference of state.referenceImages.filter(matches)) {
      if (reference.submissionId === state.uploadingReferenceId) continue;
      if (!await referenceQueue.remove(referenceScope(), reference.submissionId)) {
        referenceQueueMessage("这张图正在另一个标签页提交，稍后可移除。");
        continue;
      }
      if (reference.file && reference.url) URL.revokeObjectURL(reference.url);
      state.referenceImages = state.referenceImages.filter((item) => item.submissionId !== reference.submissionId);
    }
  } catch (error) {
    referenceQueueMessage(`移除参考图失败。${error.message}`);
  } finally {
    state.editingReferenceQueue = false;
    renderReferenceImages();
    renderGenerationJobs();
  }
}

function renderReferenceImages() {
  const { referenceImages: references } = state;
  const list = $("reference-list");
  list.classList.toggle("hidden", !references.length);
  list.innerHTML = references.map((reference) => {
    const id = reference.submissionId;
    const name = escapeHtml(reference.name);
    const preview = reference.url
      ? `<button type="button" class="reference-preview" data-reference-preview="${id}" aria-label="预览 ${name}"><img src="${escapeHtml(reference.url)}" alt="" loading="lazy"></button>`
      : "";
    return `<li class="reference-row" data-reference-id="${id}">
      ${preview}<div class="reference-info">${name}<span class="reference-status"></span></div>
      <div class="reference-row-actions"><button type="button" class="button-secondary small-button hidden" data-reference-retry>重新生成</button><button type="button" class="button-danger small-button" data-reference-remove="${id}" aria-label="移除 ${name}">移除</button></div>
    </li>`;
  }).join("");
  list.querySelectorAll("img").forEach((image) => {
    const unavailable = () => { image.closest("button").hidden = true; };
    if (image.complete && !image.naturalWidth) unavailable();
    else image.addEventListener("error", unavailable);
  });
  renderReferenceProgress();
  updateDirectModelNote();
}

function renderReferenceControls() {
  const references = state.referenceImages;
  const hasUsableImage = references.some((reference) => needsDesignConfirmation(reference) && Boolean(reference.url));
  const ready = references.filter(needsDesignConfirmation).length;
  const reapproval = references.some((reference) => reference.status === "unreceived");
  const scheduled = references.some(scheduledReference);
  const editing = state.editingReferenceQueue;
  $("clear-references").classList.toggle("hidden", !references.length);
  $("choose-reference").disabled = !state.referenceQueueReady || editing;
  $("clear-references").disabled = editing;
  $("style").disabled = hasUsableImage;
  $("style").title = hasUsableImage ? "默认随参考图，可在设计方案中指定其他风格。" : "";
  $("generate").textContent = state.runningReferenceQueue ? "暂停补交" : reapproval ? "重新确认待提交图片"
    : scheduled ? "继续提交" : ready ? `设计方案（${ready} 张）` : "✦　设计方案并生成";
  $("generate").disabled = editing || state.submittingGeneration || retrievalOnly();
}

function renderReferenceProgress() {
  const jobs = new Map(state.generationJobs.map((job) => [job.job_id, job]));
  const references = new Map(state.referenceImages.map((reference) => [reference.submissionId, reference]));
  const counts = { pending: 0, uploading: 0, generating: 0, composing: 0, succeeded: 0, failed: 0 };
  $("reference-list").querySelectorAll("[data-reference-id]").forEach((row) => {
    const reference = references.get(row.dataset.referenceId);
    if (!reference) return;
    const job = jobs.get(reference.jobId) || referenceJob(reference);
    const status = row.querySelector(".reference-status");
    const failed = reference.status === "invalid" || ["failed", "cancelled"].includes(job?.status);
    const waiting = job?.stage === "waiting_provider_capacity" && job.status === "running";
    const retryable = retryableReference(job);
    const retryButton = row.querySelector("[data-reference-retry]");
    retryButton.classList.toggle("hidden", !retryable || !hasRetrySource(reference) || retrievalOnly());
    retryButton.disabled = state.editingReferenceQueue || Boolean(reference.retrySubmissionId);
    retryButton.textContent = reference.retrySubmissionId ? "已安排重试" : "重新生成";
    row.querySelector("[data-reference-remove]").disabled =
      reference.submissionId === state.uploadingReferenceId || state.editingReferenceQueue;
    status.classList.toggle("error", failed);
    if (failed) counts.failed += 1;
    else if (job?.status === "succeeded") counts.succeeded += 1;
    else if (job?.stage === "rendering_previews") counts.composing += 1;
    else if (reference.status === "accepted") counts.generating += 1;
    else if (reference.status === "uploading") counts.uploading += 1;
    else counts.pending += 1;
    if (job) {
      const progress = job.status === "running" && !waiting ? ` · ${Math.max(0, Math.min(100, Number(job.progress) || 0))}%` : "";
      const missingSource = retryable && !hasRetrySource(reference) && !retrievalOnly();
      const detail = [];
      if (waiting) detail.push(providerCapacityMessage);
      else if ((failed || job.stage === "waiting_provider_connection") && job.message) detail.push(job.message);
      if (missingSource) detail.push("如需再次生成，请重新添加这张参考图。");
      status.textContent = [`${generationStatusLabel(job)}${progress}`, ...detail].join(" · ");
    } else {
      const labels = { ready: "待提交", waiting: "等待空位", uploading: "上传中", accepted: "已接收", unknown: "待核对提交记录" };
      status.textContent = reference.message || labels[reference.status] || "";
    }
  });
  $("reference-count").classList.toggle("hidden", !references.size);
  $("reference-count").textContent = [
    `待提交 ${counts.pending}`, `上传中 ${counts.uploading}`, `生图中 ${counts.generating}`,
    `合成中 ${counts.composing}`, `完成 ${counts.succeeded}`, `失败 ${counts.failed}`,
  ].join(" · ");
  renderReferenceControls();
}

function attachReferenceFiles(files, { pasted = false } = {}) {
  if (!state.referenceQueueReady || state.editingReferenceQueue) return;
  const references = files.map((file) => {
    const genericClipboardName = pasted && (!file.name || /^image\.(jpe?g|png|webp|tiff?)$/i.test(file.name));
    const extension = file.name?.match(/\.[a-z0-9]+$/i)?.[0] || (file.type === "image/jpeg" ? ".jpg" : ".png");
    const name = genericClipboardName ? `粘贴参考图 ${++state.pastedReferenceCount}${extension}` : file.name || "参考图";
    const supportedMime = /^image\/(jpeg|png|webp|tiff)$/i.test(file.type);
    const supportedExtension = /\.(jpe?g|png|webp|tiff?)$/i.test(file.name);
    if (!supportedMime && !supportedExtension) {
      return { name, status: "invalid", message: "请选择 JPEG、PNG、WebP 或 TIFF 图片。" };
    }
    if (!file.size || file.size > referenceImageMaximumBytes) {
      return { name, status: "invalid", message: "参考图须大于 0 字节，且不超过 20 MB。" };
    }
    return { file, name };
  });
  if (references.length) addReferenceImages(references);
}

function pasteReferenceImage(event) {
  if (retrievalOnly() || state.selectedScreen !== "design" || $("workspace").classList.contains("hidden") ||
      document.querySelector("dialog[open]")) return;
  const items = Array.from(event.clipboardData?.items || []);
  const files = items.filter((item) => item.kind === "file" && item.type.startsWith("image/"))
    .map((item) => item.getAsFile()).filter(Boolean);
  if (!files.length) files.push(...Array.from(event.clipboardData?.files || []).filter((file) =>
    file.type.startsWith("image/") || /\.(jpe?g|png|webp|tiff?)$/i.test(file.name)));
  if (!files.length) return;
  event.preventDefault();
  attachReferenceFiles(files, { pasted: true });
}

function providerLabel(providerType) {
  return state.providers.find((provider) => provider.id === providerType)?.label || providerType;
}

function fillProviderTypes() {
  $("provider-type").innerHTML = state.providers.map((provider) => (
    `<option value="${escapeHtml(provider.id)}">${escapeHtml(provider.label)}</option>`
  )).join("");
}

function renderProfiles(selectedId = $("profile-id").value) {
  const list = $("profile-list");
  if (!state.profiles.length) {
    list.innerHTML = '<div class="profile-empty">尚未保存模型配置。添加一套 API 地址、模型 ID 和 Key 后即可测试。</div>';
  } else {
    list.innerHTML = state.profiles.map((profile) => `
      <button class="profile-item ${profile.profile_id === selectedId ? "active" : ""}" data-profile-id="${escapeHtml(profile.profile_id)}" type="button">
        <strong>${escapeHtml(profile.name)}${profile.profile_id === state.activeProfile ? " · 当前使用" : ""}</strong>
        <span>${escapeHtml(providerLabel(profile.provider_type))} · ${escapeHtml(profile.model)}</span>
      </button>`).join("");
  }
  list.querySelectorAll("[data-profile-id]").forEach((button) => {
    button.addEventListener("click", () => loadProfileIntoForm(button.dataset.profileId));
  });
  fillModelPicker();
  updateArtworkStats();
}

function clearProfileForm() {
  $("profile-id").value = "";
  $("profile-name").value = "";
  const active = state.profiles.find((profile) => profile.profile_id === state.activeProfile);
  $("provider-type").value = active?.provider_type || state.providers[0]?.id || "";
  $("base-url").value = "";
  $("model-id").value = "";
  $("generation-cost").value = "";
  $("generation-max-cost").value = "";
  $("api-key").value = "";
  $("profile-form-title").textContent = "新建模型配置";
  $("key-state").className = "key-state";
  $("key-state").innerHTML = "<i></i><span>未保存 API Key</span>";
  $("delete-profile").disabled = true;
  setMessage("model-message", "");
}

function loadProfileIntoForm(profileId) {
  const profile = state.profiles.find((item) => item.profile_id === profileId);
  if (!profile) return;
  $("profile-id").value = profile.profile_id;
  $("profile-name").value = profile.name;
  $("provider-type").value = profile.provider_type;
  $("base-url").value = profile.base_url;
  $("model-id").value = profile.model;
  $("generation-cost").value = profile.estimated_cost_rmb ?? "";
  $("generation-max-cost").value = profile.max_cost_rmb ?? "";
  $("api-key").value = "";
  $("api-key").placeholder = profile.has_api_key ? "已保存。留空可保留当前 Key" : "填写模型 API Key";
  $("profile-form-title").textContent = profile.name;
  $("key-state").className = `key-state ${profile.has_api_key ? "saved" : ""}`;
  $("key-state").innerHTML = `<i></i><span>${profile.has_api_key ? "API Key 已保存" : "未保存 API Key"}</span>`;
  $("delete-profile").disabled = false;
  setMessage("model-message", "");
  renderProfiles(profileId);
}

function onProviderTypeChanged() {
  const provider = state.providers.find((item) => item.id === $("provider-type").value);
  if (!provider) return;
  const defaults = new Set(state.providers.map((item) => item.base_url));
  if (!$("base-url").value || defaults.has($("base-url").value.replace(/\/$/, ""))) {
    $("base-url").value = provider.base_url;
  }
  $("model-id").value = provider.model;
}

function createProfileId() {
  const cryptoApi = window.crypto;
  if (typeof cryptoApi?.randomUUID === "function") {
    return cryptoApi.randomUUID().replaceAll("-", "");
  }
  return `${Date.now().toString(16)}${Math.random().toString(16).slice(2)}`;
}

async function saveProfile(event) {
  event.preventDefault();
  const existingId = $("profile-id").value;
  const profileId = existingId || createProfileId();
  const profile = {
    profile_id: profileId,
    name: $("profile-name").value.trim(),
    provider_type: $("provider-type").value,
    base_url: $("base-url").value.trim(),
    model: $("model-id").value.trim(),
    estimated_cost_rmb: $("generation-cost").value,
    max_cost_rmb: $("generation-max-cost").value,
    api_key: $("api-key").value.trim(),
  };
  const profiles = state.profiles.filter((item) => item.profile_id !== profileId).map((item) => ({
    profile_id: item.profile_id,
    name: item.name,
    provider_type: item.provider_type,
    base_url: item.base_url,
    model: item.model,
    estimated_cost_rmb: item.estimated_cost_rmb,
    max_cost_rmb: item.max_cost_rmb,
  }));
  profiles.push(profile);
  try {
    const saved = await api("/api/models", {
      method: "PUT",
      body: JSON.stringify({ profiles, active_profile: existingId ? (state.activeProfile || profileId) : profileId }),
    });
    state.profiles = saved.profiles;
    state.activeProfile = saved.active_profile;
    $("api-key").value = "";
    $("api-key").placeholder = "已保存。留空可保留当前 Key";
    loadProfileIntoForm(profileId);
    renderProfiles(profileId);
    setMessage("model-message", "模型配置已保存。", "success");
    showToast("模型配置已保存");
  } catch (error) {
    setMessage("model-message", error.message, "error");
  }
}

async function deleteProfile() {
  const profileId = $("profile-id").value;
  if (!profileId) return;
  const profile = state.profiles.find((item) => item.profile_id === profileId);
  if (!window.confirm(`删除模型配置“${profile?.name || ""}”及其本机 Key？`)) return;
  const profiles = state.profiles.filter((item) => item.profile_id !== profileId).map((item) => ({
    profile_id: item.profile_id,
    name: item.name,
    provider_type: item.provider_type,
    base_url: item.base_url,
    model: item.model,
    estimated_cost_rmb: item.estimated_cost_rmb,
    max_cost_rmb: item.max_cost_rmb,
  }));
  try {
    const saved = await api("/api/models", { method: "PUT", body: JSON.stringify({ profiles, active_profile: state.activeProfile }) });
    state.profiles = saved.profiles;
    state.activeProfile = saved.active_profile;
    clearProfileForm();
    renderProfiles();
    showToast("配置已删除");
  } catch (error) {
    setMessage("model-message", error.message, "error");
  }
}

async function testConnection() {
  const profileId = $("profile-id").value;
  if (!profileId) {
    setMessage("model-message", "请先保存配置，再测试连通性。", "error");
    return;
  }
  const button = $("test-connection");
  button.disabled = true;
  setMessage("model-message", "正在检查模型目录…");
  try {
    const result = await api("/api/models/test", { method: "POST", body: JSON.stringify({ profile_id: profileId }) });
    setMessage("model-message", result.message, result.ok ? "success" : "error");
  } catch (error) {
    setMessage("model-message", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function fillRepairModelForm(profile) {
  state.repairProfile = profile || null;
  $("repair-profile-name").value = profile?.name || "";
  $("repair-base-url").value = profile?.base_url || "";
  $("repair-model-id").value = profile?.model || "";
  $("repair-api-key").value = "";
  $("repair-api-key").placeholder = profile?.has_api_key ? "已保存。留空以保留当前 Key" : "填写修图模型 API Key";
  $("repair-cost").value = profile?.estimated_cost_rmb ?? 0.5;
  $("repair-max-cost").value = profile?.max_cost_rmb ?? "";
  $("repair-key-state").classList.toggle("saved", Boolean(profile?.has_api_key));
  $("repair-key-state").querySelector("span").textContent = profile?.has_api_key ? "API Key 已保存" : "未保存 API Key";
}

async function saveRepairModel(showNotice = true) {
  const payload = {
    profile_id: state.repairProfile?.profile_id || createProfileId(),
    name: $("repair-profile-name").value.trim(),
    base_url: $("repair-base-url").value.trim(),
    model: $("repair-model-id").value.trim(),
    estimated_cost_rmb: Number($("repair-cost").value),
    max_cost_rmb: $("repair-max-cost").value,
    api_key: $("repair-api-key").value.trim(),
  };
  const result = await api("/api/repair-model", { method: "PUT", body: JSON.stringify(payload) });
  fillRepairModelForm(result.profile);
  if (showNotice) setMessage("repair-model-message", "修图模型配置已保存，API Key 保存在本机。", "success");
  return result.profile;
}

async function saveRepairModelFromButton() {
  const button = $("save-repair-model");
  button.disabled = true;
  try {
    await saveRepairModel();
    showToast("修图模型配置已保存");
  } catch (error) {
    setMessage("repair-model-message", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function testRepairModel() {
  const button = $("test-repair-model");
  button.disabled = true;
  try {
    await saveRepairModel(false);
    setMessage("repair-model-message", "正在检查模型目录和图片编辑路由，不会发送图片。", "");
    const result = await api("/api/repair-model/test", { method: "POST" });
    setMessage("repair-model-message", result.message, result.ok ? "success" : "error");
  } catch (error) {
    setMessage("repair-model-message", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function deleteRepairModel() {
  if (!state.repairProfile) return;
  try {
    await api("/api/repair-model", { method: "PUT", body: JSON.stringify({ enabled: false }) });
    fillRepairModelForm(null);
    setMessage("repair-model-message", "修图模型配置已删除。", "success");
  } catch (error) {
    setMessage("repair-model-message", error.message, "error");
  }
}

async function submitCustomerImage() {
  const file = $("customer-image").files?.[0];
  if (!file) {
    setMessage("customer-image-message", "请先选择客户图片。", "error");
    return;
  }
  const button = $("process-customer-image");
  button.disabled = true;
  setMessage("customer-image-message", "正在上传原图并创建主体识别任务。", "");
  const formData = new FormData();
  formData.append("file", file, file.name);
  formData.append("description", $("customer-description").value.trim());
  try {
    const result = await api("/api/customer-images", { method: "POST", body: formData });
    upsertGenerationJob({
      job_id: result.job_id,
      job_type: "customer_image",
      intake_id: result.intake_id,
      title: `客户来图 · ${file.name}`,
      status: result.status,
      stage: "queued",
      progress: 0,
      spent_rmb: 0,
      budget_rmb: 2,
      attempt: 0,
      message: "来图已保存，等待主体识别。",
      artwork_id: "",
      created_at: new Date().toISOString(),
    });
    renderGenerationJobs();
    setMessage("customer-image-message", "原图已保存，自动识别与安全检查已排队。", "success");
    startGenerationPolling();
  } catch (error) {
    setMessage("customer-image-message", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function activateSelectedProfile() {
  const profileId = $("profile").value;
  if (!profileId) return;
  state.activeProfile = profileId;
  const active = state.profiles.find((profile) => profile.profile_id === profileId);
  $("stat-model").textContent = active?.model || "尚未配置";
  $("stat-provider").textContent = active ? providerLabel(active.provider_type) : "配置模型后开始生成";
  renderProfiles($("profile-id").value);
  try {
    await api("/api/models/active", { method: "PUT", body: JSON.stringify({ profile_id: profileId }) });
  } catch (error) {
    setMessage("design-message", `保存当前模型失败：${error.message}`, "error");
  }
}

function updateArtworkStats() {
  const count = state.artworks.length;
  $("artwork-count").textContent = String(count);
  $("stat-artworks").innerHTML = `${count} <small>幅</small>`;
  $("artwork-list-count").textContent = `${count} 幅作品`;
}

function isDirectArtwork(artwork) {
  return artwork?.render_mode === "direct";
}

function compositionBlocksDelivery(artwork) {
  return isDirectArtwork(artwork) && !["manual", "passed"].includes(artwork.composition_check?.status);
}

function compositionIssue(artwork) {
  return artwork.composition_check?.message || "原图暂无法用于整幅直出。";
}

function artworkExportIssue(artwork) {
  if (compositionBlocksDelivery(artwork)) return compositionIssue(artwork);
  if (artwork?.source_type === "customer_upload" && artwork.validation_status !== "passed") {
    return "客户来图尚未通过安全区域检查，暂时不能导出生产文件。";
  }
  return "";
}

function reviewPrintUrl(artwork) {
  return printArtworkUrl(artwork, { thumbnail: true });
}

function updateArtworkReviewStatus() {
  const review = state.artworkReview;
  const button = $("review-export-confirm");
  const status = $("review-status");
  if (!review) {
    button.disabled = true;
    status.textContent = "";
    status.classList.remove("error");
    return;
  }

  const issue = artworkExportIssue(review.artwork);
  const loadedScenes = review.scenes.filter(Boolean).length;
  const failedScenes = review.sceneFailures.size;
  const allImagesLoaded = review.printLoaded && loadedScenes === 8 && !failedScenes;
  button.disabled = !allImagesLoaded || Boolean(issue) || state.exporting;

  if (issue) {
    status.textContent = issue;
  } else if (review.printFailure) {
    status.textContent = `生产画布加载失败：${review.printFailure}`;
  } else if (failedScenes) {
    status.textContent = `${loadedScenes}/8 张场景已加载，${failedScenes} 张加载失败，请重试失败的预览。`;
  } else if (!allImagesLoaded) {
    status.textContent = `正在加载预览，已完成 ${loadedScenes}/8 张场景。`;
  } else {
    status.textContent = "生产画布和 8 张商品场景均已加载，请检查主体与镜头开孔位置。";
  }
  status.classList.toggle("error", Boolean(issue || review.printFailure || failedScenes));
}

function canConvertArtwork(artwork) {
  return Boolean(artwork) && !isDirectArtwork(artwork) &&
    (artwork.source_type || "generated") === "generated" && !retrievalOnly();
}

function printArtworkUrl(artwork, { thumbnail = false } = {}) {
  if (compositionBlocksDelivery(artwork)) return (thumbnail && artwork.thumbnail_url) || artwork.image_url;
  if (thumbnail && artwork.print_display_url) return artwork.print_display_url;
  return `/api/artworks/${artwork.artwork_id}/print-preview.png?v=${encodeURIComponent(artwork.print_preview_version || "")}`;
}

function getSceneUrl(artwork, index, { thumbnail = false } = {}) {
  const scene = artwork?.previews?.find((item) => item.index === index);
  if (scene?.thumbnail_url) return thumbnail ? scene.thumbnail_url : scene.url;
  if (scene?.ready) return scene.url;
  const templateScene = state.template?.scenes?.[index - 1];
  if (artwork || !templateScene?.available) return "";
  return (thumbnail && templateScene.thumbnail_url) || templateScene.url || `/api/scenes/${index}.png`;
}

function renderSceneGrid() {
  const grid = $("scene-grid");
  const artwork = state.selectedArtwork;
  const blocked = compositionBlocksDelivery(artwork);
  grid.classList.toggle("hidden", blocked);
  $("scene-heading").classList.toggle("hidden", blocked);
  $("render-all").disabled = !artwork || blocked || retrievalOnly();
  if (blocked) {
    grid.replaceChildren();
    return;
  }
  for (let offset = 0; offset < 8; offset += 1) {
    const index = offset + 1;
    const scene = state.template?.scenes?.[offset];
    const preview = artwork?.previews?.find((item) => item.index === index);
    const url = getSceneUrl(artwork, index, { thumbnail: true });
    const caption = `${String(index).padStart(2, "0")} · ${scene?.name || preview?.name || "未配置"}`;
    const previous = grid.children[offset];
    if (previous?.dataset.url === url && previous.dataset.caption === caption) continue;

    const card = document.createElement("article");
    card.className = "scene-card";
    card.dataset.scene = index;
    card.dataset.url = url;
    card.dataset.caption = caption;
    card.innerHTML = `<div class="scene-media">
      <img alt="${escapeHtml(scene?.name || preview?.name || `场景 ${index}`)}" loading="lazy" decoding="async">
      <span class="scene-loading"></span>
    </div><div class="scene-name">${escapeHtml(caption)}</div>`;
    const image = card.querySelector("img");
    const status = card.querySelector(".scene-loading");
    status.textContent = url ? (artwork && !preview?.ready ? "合成中…" : "加载中…") : "暂无预览";
    if (url) {
      const label = artwork ? "成品预览" : "原始场景";
      card.title = `点击放大${label}`;
      card.tabIndex = 0;
      card.setAttribute("role", "button");
      card.addEventListener("click", () => openScene(index));
      card.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          openScene(index);
        }
      });
      image.addEventListener("load", () => status.classList.add("hidden"));
      image.addEventListener("error", () => { status.textContent = "预览加载失败"; });
      image.src = url;
    }
    if (previous) previous.replaceWith(card);
    else grid.append(card);
  }
}

function openScene(index) {
  if (compositionBlocksDelivery(state.selectedArtwork)) return;
  const url = getSceneUrl(state.selectedArtwork, index);
  if (!url) return;
  state.openSceneIndex = index;
  $("scene-large").src = url;
  $("scene-large-overlay").classList.add("hidden");
  const name = state.template?.scenes?.[index - 1]?.name || `场景 ${index}`;
  $("scene-caption").textContent = `${String(index).padStart(2, "0")} · ${name}${state.selectedArtwork ? " · 成品预览" : " · 原始场景"}`;
  $("rerender-scene").classList.toggle("hidden", !state.selectedArtwork || retrievalOnly());
  $("scene-dialog").showModal();
}

function openPrintArtwork() {
  const artwork = state.selectedArtwork;
  if (!artwork) return;
  state.openSceneIndex = 0;
  const blocked = compositionBlocksDelivery(artwork);
  $("scene-large").src = printArtworkUrl(artwork);
  const overlay = $("scene-large-overlay");
  overlay.classList.toggle("hidden", blocked || !$("show-template").checked);
  if (!overlay.classList.contains("hidden")) overlay.src = templateOverlayUrl;
  $("scene-caption").textContent = blocked ? "模型返回的原图" :
    `印刷画布预览 · ${state.template?.width_px ?? 1618} × ${state.template?.height_px ?? 3289} px · ${state.template?.dpi ?? 500} DPI`;
  $("rerender-scene").classList.add("hidden");
  $("scene-dialog").showModal();
}

function renderSelectedArtwork() {
  const artwork = state.selectedArtwork;
  const hasArtwork = Boolean(artwork);
  const direct = isDirectArtwork(artwork);
  const blocked = compositionBlocksDelivery(artwork);
  const originalLabel = blocked ? "模型返回的原图，点击放大查看" : "生产画布图案预览，点击放大查看";
  $("print-art").alt = originalLabel;
  $("print-art").title = originalLabel;
  $("canvas-placeholder").classList.toggle("hidden", hasArtwork);
  $("print-art").classList.toggle("hidden", !hasArtwork);
  $("canvas-caption").classList.toggle("hidden", blocked);
  $("canvas-stage").querySelectorAll(".canvas-dim").forEach((dimension) => dimension.classList.toggle("hidden", blocked));
  $("show-template").disabled = blocked;
  const guidance = $("print-area-guidance");
  guidance.classList.toggle("error", blocked);
  guidance.textContent = blocked ? `${compositionIssue(artwork)} 原图已保存。` : direct ? manualPrintAreaGuidance : printAreaGuidance;
  if (hasArtwork) {
    const printUrl = printArtworkUrl(artwork, { thumbnail: true });
    if ($("print-art").getAttribute("src") !== printUrl) $("print-art").src = printUrl;
    $("selected-title").textContent = artwork.title || "未命名作品";
    $("selected-date").textContent = new Date(artwork.created_at).toLocaleString("zh-CN", { dateStyle: "short", timeStyle: "short" });
    const thumbnail = artwork.thumbnail_url || artwork.image_url;
    if ($("selected-thumb").firstElementChild?.getAttribute("src") !== thumbnail) {
      $("selected-thumb").innerHTML = `<img src="${escapeHtml(thumbnail)}" alt="" decoding="async">`;
    }
    $("scale").value = direct ? 100 : artwork.scale;
    $("scale-output").value = `${$("scale").value}%`;
    $("opacity").value = direct ? 100 : artwork.opacity;
    $("opacity-output").value = `${$("opacity").value}%`;
    $("rotation").value = direct ? 0 : artwork.rotation;
    $("x-offset").value = direct ? 0 : artwork.x_offset;
    $("y-offset").value = direct ? 0 : artwork.y_offset;
    $("visible").checked = direct || artwork.visible;
  } else {
    $("selected-title").textContent = "尚未选择作品";
    $("selected-date").textContent = "图案图层";
    $("selected-thumb").innerHTML = "<span>✦</span>";
    $("print-art").removeAttribute("src");
  }
  $("direct-artwork-note").classList.toggle("hidden", !direct);
  transformFields.forEach((id) => { $(id).disabled = !hasArtwork || direct || retrievalOnly(); });
  $("use-direct-fit").classList.toggle("hidden", !canConvertArtwork(artwork));
  $("use-direct-fit").disabled = Boolean(state.convertingArtworkId);
  $("reuse-work").disabled = !hasArtwork || blocked || retrievalOnly();
  $("open-delivery").disabled = !hasArtwork || blocked;
  showTemplateOverlay();
  renderSceneGrid();
}

async function selectArtwork(artworkId, { restorePrompt = true } = {}) {
  if (!artworkId || state.deletingArtworkIds.has(artworkId) || state.deletedArtworkIds.has(artworkId)) return false;
  const request = ++state.selectionRequest;
  try {
    const artwork = state.artworks.find((item) => item.artwork_id === artworkId)
      || await api(`/api/artworks/${encodeURIComponent(artworkId)}`);
    if (request !== state.selectionRequest || state.deletingArtworkIds.has(artworkId) || state.deletedArtworkIds.has(artworkId)) return false;
    if (state.selectedArtwork?.artwork_id !== artworkId && $("scene-dialog").open) $("scene-dialog").close();
    state.selectedArtwork = artwork;
    if (!state.artworks.some((item) => item.artwork_id === artworkId) &&
        !state.exports.some((record) => record.artwork_id === artworkId)) {
      state.artworks.unshift(artwork);
      updateArtworkStats();
      fillDeliverySelect();
    }
    setMessage("direct-fit-message", "");
    $("direct-fit-message").classList.add("hidden");
    renderSelectedArtwork();
    const pendingReferences = state.referenceImages.some((reference) =>
      scheduledReference(reference) || reference.status === "ready" && reference.file);
    if (restorePrompt && !retrievalOnly() && !state.runningReferenceQueue && !pendingReferences) {
      $("prompt").value = state.selectedArtwork.prompt;
      $("style").value = state.selectedArtwork.style;
      $("placement").value = state.selectedArtwork.placement;
      $("profile").value = state.selectedArtwork.profile_id;
      await removeReferenceImages((reference) => reference.status === "ready" && !reference.file);
      if (request !== state.selectionRequest) return false;
      if (artwork.reference_image_url) await addReferenceImages([{
        artworkId: artwork.artwork_id,
        name: artwork.reference_name || "已保存的参考图",
      }]);
      saveDraft();
    }
    return true;
  } catch (error) {
    if (request === state.selectionRequest && !state.deletedArtworkIds.has(artworkId)) showToast(error.message);
    return false;
  }
}

async function useSavedOriginalForDirectFit() {
  const artwork = state.selectedArtwork;
  if (!canConvertArtwork(artwork) || state.convertingArtworkId) return;
  state.convertingArtworkId = artwork.artwork_id;
  $("use-direct-fit").disabled = true;
  setMessage("direct-fit-message", "正在检查原图画幅并合成预览…");
  try {
    const converted = await api(`/api/artworks/${encodeURIComponent(artwork.artwork_id)}/direct-fit`, { method: "POST" });
    if (state.deletedArtworkIds.has(artwork.artwork_id)) return;
    state.artworks = state.artworks.map((item) => item.artwork_id === converted.artwork_id ? converted : item);
    if (state.selectedArtwork?.artwork_id === converted.artwork_id) {
      state.selectedArtwork = converted;
      setMessage("direct-fit-message", "");
      $("direct-fit-message").classList.add("hidden");
      renderSelectedArtwork();
    }
    fillDeliverySelect();
    showToast("已用原图更新直接合成预览。");
  } catch (error) {
    if (state.selectedArtwork?.artwork_id === artwork.artwork_id) {
      setMessage("direct-fit-message", error.message, "error");
    }
  } finally {
    state.convertingArtworkId = null;
    $("use-direct-fit").disabled = false;
  }
}

function scheduleTransformSave() {
  const artwork = state.selectedArtwork;
  if (!artwork || isDirectArtwork(artwork)) return;
  $("scale-output").value = `${$("scale").value}%`;
  $("opacity-output").value = `${$("opacity").value}%`;
  window.clearTimeout(state.transformTimer);
  state.transformTimer = window.setTimeout(async () => {
    if (state.selectedArtwork !== artwork) return;
    const body = {
      visible: $("visible").checked,
      scale: Number($("scale").value),
      opacity: Number($("opacity").value),
      rotation: Number($("rotation").value),
      x_offset: Number($("x-offset").value),
      y_offset: Number($("y-offset").value),
    };
    try {
      const updated = await api(`/api/artworks/${artwork.artwork_id}`, { method: "PUT", body: JSON.stringify(body) });
      if (state.selectedArtwork === artwork) {
        state.selectedArtwork = updated;
        state.artworks = state.artworks.map((item) => item.artwork_id === updated.artwork_id ? updated : item);
        renderSelectedArtwork();
      }
    } catch (error) {
      if (state.selectedArtwork === artwork) setMessage("design-message", error.message, "error");
    }
  }, 250);
}

async function renderPreviews() {
  const artwork = state.selectedArtwork;
  if (!artwork || compositionBlocksDelivery(artwork) || retrievalOnly()) return;
  const button = $("render-all");
  button.disabled = true;
  button.textContent = "正在合成…";
  try {
    const updated = await api(`/api/artworks/${artwork.artwork_id}/previews`, { method: "POST", body: "{}" });
    if (state.selectedArtwork !== artwork) return;
    state.selectedArtwork = updated;
    state.artworks = state.artworks.map((item) => item.artwork_id === updated.artwork_id ? updated : item);
    renderSelectedArtwork();
    showToast("8 张场景预览已更新");
  } catch (error) {
    if (state.selectedArtwork === artwork) setMessage("design-message", error.message, "error");
  } finally {
    button.textContent = "重新渲染 8 张";
    button.disabled = !state.selectedArtwork || compositionBlocksDelivery(state.selectedArtwork) || retrievalOnly();
  }
}

async function renderOneScene(index) {
  const artwork = state.selectedArtwork;
  if (!artwork || compositionBlocksDelivery(artwork) || retrievalOnly()) return;
  const card = document.querySelector(`.scene-card[data-scene="${index}"]`);
  if (card) card.classList.add("rendering");
  try {
    const updated = await api(`/api/artworks/${artwork.artwork_id}/previews/${index}`, { method: "POST", body: "{}" });
    if (state.selectedArtwork !== artwork) return;
    state.selectedArtwork = updated;
    state.artworks = state.artworks.map((item) => item.artwork_id === updated.artwork_id ? updated : item);
    renderSelectedArtwork();
    if ($("scene-dialog").open && state.openSceneIndex === index) {
      const url = getSceneUrl(state.selectedArtwork, index);
      $("scene-large").src = url;
      $("scene-caption").textContent = `${String(index).padStart(2, "0")} · ${state.template.scenes[index - 1].name} · 成品预览`;
    }
    showToast(`场景 ${String(index).padStart(2, "0")} 已重新渲染`);
  } catch (error) {
    if (state.selectedArtwork === artwork) setMessage("design-message", error.message, "error");
  }
}

function providerLimitedReference(job) {
  return job?.status === "failed" && !job.artwork_id && Boolean(job.reference_name) && (
    job.retryable_provider_limit === true ||
    /\bHTTP 429\b[\s\S]*\bRateLimitExceeded\b[\s\S]*\bGenerateImage task reached the maximum concurrency\b/i.test(job.message || "")
  );
}

function unconfirmedReference(job) {
  return job?.status === "failed" && !job.artwork_id && Boolean(job.reference_name) && (
    job.failure_code === "provider_submission_unconfirmed" ||
    (!job.failure_code && /\bTimeoutError\(['"]The write operation timed out['"]\)/i.test(job.message || ""))
  );
}

function retryableReference(job) {
  return unconfirmedReference(job) || providerLimitedReference(job) || (
    job?.status === "failed" && !job.artwork_id && Boolean(job.reference_name) &&
    job.failure_code === "provider_connect_timeout"
  );
}

function hasRetrySource(reference) {
  return reference.status === "accepted" && Boolean(reference.options?.profile_id && (reference.file || reference.artworkId));
}

function generationStatusLabel(job) {
  if (job.status === "cancelled") return "已取消";
  if (job.status === "queued") return "\u6392\u961f\u4e2d";
  if (job.status === "succeeded") return "\u5df2\u5b8c\u6210";
  if (job.status === "failed" && job.artwork_id && job.job_type !== "customer_image") return "原图已保存";
  if (providerLimitedReference(job)) return "模型并发已满";
  if (unconfirmedReference(job)) return "模型接收未确认";
  if (job.status === "failed") return "\u5931\u8d25";
  const stages = {
    preparing_subject: "\u8bc6\u522b\u5e76\u5b89\u653e\u4e3b\u4f53",
    segmenting: "\u8bc6\u522b\u4e3b\u4f53",
    editing: "AI \u4fee\u6574",
    validating: "\u5b89\u5168\u533a\u6821\u9a8c",
    rendering_previews: "\u751f\u6210\u5370\u5237\u7a3f\u4e0e\u573a\u666f\u56fe",
  };
  if (job.job_type === "customer_image") return stages[job.stage] || "\u6765\u56fe\u5904\u7406\u4e2d";
  if (job.stage === "preparing_subject") return stages.preparing_subject;
  if (job.stage === "waiting_provider_capacity") return "等待模型空位";
  if (job.stage === "waiting_provider_connection") return "等待自动重试";
  if (job.stage === "checking_composition") return "检查原图画幅";
  if (job.stage === "rendering_previews") return "\u5408\u6210\u573a\u666f";
  return "\u6b63\u5728\u751f\u56fe";
}

function renderGenerationJobs() {
  const container = $("generation-jobs");
  const jobs = [...state.generationJobs].sort((left, right) => right.created_at.localeCompare(left.created_at));
  const savedArtworks = new Map(state.artworks.map((artwork) => [artwork.artwork_id, artwork]));
  const localReferenceJobs = new Set(state.referenceImages.filter(hasRetrySource).map((reference) => reference.jobId));
  container.classList.toggle("hidden", jobs.length === 0);
  container.innerHTML = jobs.map((job) => {
    const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
    const terminal = ["succeeded", "failed", "cancelled"].includes(job.status);
    const waiting = job.stage === "waiting_provider_capacity" && job.status === "running";
    const customer = job.job_type === "customer_image";
    const artwork = savedArtworks.get(job.artwork_id);
    const recovered = !customer && job.status === "failed" && artwork?.composition_check?.status === "manual" &&
      /^(检测到主体超出紫色打印区|暂时无法确认主体)/.test(job.message || "");
    const message = waiting ? providerCapacityMessage : recovered ? "打开作品即可合成场景，并按参考线人工核对主体。" :
      job.message || (job.status === "failed" ? "\u4efb\u52a1\u5931\u8d25\u3002" : "\u7b49\u5f85\u5904\u7406\u2026");
    const status = recovered ? "原图可用" : generationStatusLabel(job);
    const budget = Number(job.budget_rmb ?? 2);
    const spent = Number(job.spent_rmb || 0);
    const costLabel = customer ? `<div class="job-cost">\u4fee\u6574 ${Number(job.attempt || 0)} \u8f6e \u00b7 \u00a5${spent.toFixed(2)} / \u00a5${budget.toFixed(2)}</div>` : "";
    const validation = customer && job.validation && Object.keys(job.validation).length
      ? `<div class="job-cost">\u5b89\u5168\u533a\u5916\u4e3b\u4f53 ${((Number(job.validation.outside_safe_ratio) || 0) * 100).toFixed(2)}% \u00b7 \u5c3a\u5bf8${job.validation.within_size_cap ? "\u901a\u8fc7" : "\u672a\u901a\u8fc7"}</div>`
      : "";
    const artworkSaved = (terminal && artwork) || (job.status === "running" && job.stage === "rendering_previews" && job.artwork_id && !customer);
    const openArtwork = artworkSaved && !state.deletedArtworkIds.has(job.artwork_id)
      ? `<button class="button-secondary small-button" data-open-generated-artwork="${escapeHtml(job.artwork_id)}">\u6253\u5f00\u4f5c\u54c1</button>`
      : "";
    const openRecord = customer && job.intake_id
      ? `<a class="job-record-link" href="/api/customer-images/${encodeURIComponent(job.intake_id)}" target="_blank" rel="noopener">查看处理记录</a>`
      : "";
    const retryHint = state.referenceQueueReady && retryableReference(job) && !retrievalOnly() && !localReferenceJobs.has(job.job_id)
      ? '<div class="job-detail">如需再次生成，请重新添加这张参考图。</div>'
      : "";
    return `<article class="job-box generation-job ${job.status === "failed" && !recovered ? "job-failed" : ""}">
      <div class="job-top"><strong class="job-title" title="${escapeHtml(job.reference_name || job.title)}">${escapeHtml(job.reference_name || job.title || "\u56fe\u7247\u751f\u6210\u4efb\u52a1")}</strong><span class="job-status">${status}${!terminal && !waiting ? ` \u00b7 ${progress}%` : ""}</span></div>
      <div class="job-detail">${escapeHtml(message)}</div>
      ${costLabel}${validation}${retryHint}
      <div class="progress-track"><i style="width:${progress}%"></i></div>
      ${openArtwork}${openRecord}
    </article>`;
  }).join("");
  container.querySelectorAll("[data-open-generated-artwork]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (await selectArtwork(button.dataset.openGeneratedArtwork)) setScreen("design");
    });
  });
}

function upsertGenerationJob(job) {
  const index = state.generationJobs.findIndex((item) => item.job_id === job.job_id);
  const previous = index >= 0 ? state.generationJobs[index] : null;
  if (index >= 0) state.generationJobs[index] = { ...previous, ...job };
  else state.generationJobs.push(job);
  return previous;
}

function syncReferenceJobs(jobs) {
  if (!state.referenceQueueReady) return;
  const references = new Map(state.referenceImages.filter((item) => item.jobId).map((item) => [item.jobId, item]));
  const changed = jobs.filter((job) => {
    const reference = references.get(job.job_id);
    if (!reference) return false;
    const fields = referenceQueue.jobFields(job);
    if (Object.entries(fields).every(([key, value]) => reference[key] === value)) return false;
    Object.assign(reference, fields);
    return true;
  });
  if (changed.length) referenceQueue.rememberJobs(referenceScope(), changed).catch(() => {});
}

async function applyGenerationUpdates(jobs) {
  const artworkJobs = [];
  for (const job of jobs) {
    const previous = upsertGenerationJob(job);
    if (previous?.status === job.status) continue;
    if (job.status === "succeeded" || (job.status === "failed" && job.artwork_id && job.job_type !== "customer_image")) {
      artworkJobs.push(job);
    }
    if (job.status === "failed" && job.job_type === "customer_image") {
      setMessage("customer-image-message", `来图处理失败，原图与检查记录已保留。${job.message || ""}`, "error");
    }
  }
  syncReferenceJobs(jobs);
  renderGenerationJobs();
  renderReferenceProgress();
  if (artworkJobs.length) {
    await loadArtworks();
    const [job] = artworkJobs;
    const message = artworkJobs.length > 1 ? `${artworkJobs.length} 件作品已保存到作品列表。`
      : job.status === "failed" ? "原图已保存到作品列表，请打开作品查看处理结果。"
      : job.job_type === "customer_image" ? "客户来图已通过校验并保存到作品列表。"
      : "图案已生成并保存到作品列表。";
    showToast(message);
  }
}

async function pollGenerationJobs() {
  if (state.pollingJobs) return;
  state.pollingJobs = true;
  try {
    const jobs = await api("/api/generations");
    const listedIds = new Set(jobs.map((job) => job.job_id));
    const trackedIds = new Set(state.generationJobs.filter((job) =>
      !listedIds.has(job.job_id) && ["queued", "running"].includes(job.status)).map((job) => job.job_id));
    for (const reference of state.referenceImages) {
      const job = referenceJob(reference);
      if (job && !listedIds.has(job.job_id) && ["queued", "running"].includes(job.status)) trackedIds.add(job.job_id);
    }
    const ids = [...trackedIds];
    const results = await Promise.allSettled(ids.map((id) => api(`/api/generations/${id}`)));
    for (const [index, result] of results.entries()) {
      if (result.status === "fulfilled") {
        jobs.push(result.value);
      } else if (result.reason.status === 404) {
        const id = ids[index];
        const previous = state.generationJobs.find((job) => job.job_id === id) ||
          referenceJob(state.referenceImages.find((reference) => reference.jobId === id) || {});
        if (previous) jobs.push({
          ...previous, status: "failed", stage: "failed", message: "服务端任务记录已不可用，请核对作品列表。",
          created_at: previous.created_at || new Date().toISOString(),
        });
      }
    }
    await applyGenerationUpdates(jobs);
    if (!state.generationJobs.some((job) => ["queued", "running"].includes(job.status)) &&
        !state.referenceImages.some((reference) => ["queued", "running"].includes(reference.jobStatus))) {
      window.clearInterval(state.jobTimer);
      state.jobTimer = null;
      await refreshAccountUsage();
    }
  } catch (error) {
    setMessage("design-message", `任务状态读取失败：${error.message}`, "error");
  } finally {
    state.pollingJobs = false;
  }
}

function startGenerationPolling() {
  if (state.jobTimer) return;
  state.jobTimer = window.setInterval(pollGenerationJobs, 1200);
}

function generationOptions(reference, allowPlan = false) {
  const body = {
    prompt: $("prompt").value.trim(),
    profile_id: $("profile").value,
    style: $("style").value,
    placement: $("placement").value,
  };
  if (!body.prompt && !reference && !allowPlan) {
    setMessage("design-message", "请填写图案描述或添加参考图。", "error");
    $("prompt").focus();
    return null;
  }
  if (!body.profile_id) {
    setMessage("design-message", "请先选择模型配置。", "error");
    setScreen("models");
    return null;
  }
  const profile = state.profiles.find((item) => item.profile_id === body.profile_id);
  if ((reference && !profile?.reference_image_available) || profile?.direct_mode_available === false) {
    setMessage("design-message", reference ? unsupportedReferenceModelMessage : unsupportedDirectModelMessage, "error");
    $("profile").focus();
    return null;
  }
  return body;
}

function acceptReferenceJob(reference, job) {
  if (job.created_at) {
    applyGenerationUpdates([job]).catch((error) => setMessage("design-message", error.message, "error"));
  } else if (!state.generationJobs.some((item) => item.job_id === job.job_id)) {
    upsertGenerationJob({
      job_id: job.job_id,
      title: reference.name,
      reference_name: job.reference_name || reference.name,
      status: "queued",
      stage: "queued",
      progress: 0,
        message: "参考图已接收。",
      created_at: new Date().toISOString(),
    });
    renderGenerationJobs();
    renderReferenceProgress();
  }
  startGenerationPolling();
}

async function findReferenceSubmission(reference) {
  try {
    const job = await api(`/api/generations/submission/${encodeURIComponent(reference.submissionId)}`, {
      headers: referenceAccountHeaders(),
      signal: AbortSignal.timeout(15000),
    });
    if (!job?.job_id) throw new Error("缺少任务编号。");
    return job;
  } catch (error) {
    if (error.status === 404 && error.detail) return null;
    throw error;
  }
}

async function uploadReferenceImage(reference) {
  const body = { ...reference.options, submission_id: reference.submissionId };
  const request = { method: "POST", headers: referenceAccountHeaders(), signal: AbortSignal.timeout(120000) };
  if (reference.file) {
    const formData = new FormData();
    formData.append("file", reference.file, reference.name);
    for (const key of ["profile_id", "prompt", "style", "placement", "submission_id", "confirmation_id", "retry_of"]) {
      if (body[key] !== undefined) formData.append(key, body[key]);
    }
    return api("/api/generations/reference", { ...request, body: formData });
  }
  const { profile_id, prompt, style, placement, submission_id, confirmation_id, retry_of } = body;
  return api("/api/generations", { ...request, body: JSON.stringify({
    profile_id, prompt, style, placement, submission_id, confirmation_id, retry_of,
    reference_artwork_id: reference.artworkId,
  }) });
}

function referenceSlotStatus() {
  return api("/api/generations/reference-slots", {
    headers: referenceAccountHeaders(),
    signal: AbortSignal.timeout(15000),
  });
}

function stopReferenceQueue(message) {
  state.runningReferenceQueue = false;
  window.clearTimeout(state.referenceQueueTimer);
  state.referenceQueueTimer = null;
  referenceQueueMessage(message);
  renderReferenceControls();
}

function scheduleReferencePump(delay = 0) {
  if (!state.runningReferenceQueue || state.referenceQueueTimer !== null) return;
  state.referenceQueueTimer = window.setTimeout(() => {
    state.referenceQueueTimer = null;
    pumpReferenceQueue();
  }, delay);
}

async function updateClaimedReference(reference, keepLease = false) {
  const saved = await referenceQueue.saveClaimed(
    referenceScope(), referenceRecord(reference), referenceQueueOwner, keepLease,
  );
  if (!saved) throw new Error("此图片的提交已由另一个页面处理。");
  const index = state.referenceImages.findIndex((item) => item.submissionId === reference.submissionId);
  if (index >= 0) {
    state.referenceImages[index] = { ...reference, url: state.referenceImages[index].url };
    renderReferenceProgress();
  }
}

async function settleReferenceReceipt(reference, job) {
  const recorded = {
    ...reference, status: "accepted", jobId: job.job_id,
    ...referenceQueue.jobFields({ status: "queued", stage: "queued", ...job }),
  };
  await updateClaimedReference(recorded);
  acceptReferenceJob(recorded, job);
}

async function dispatchClaimedReference(reference, checkedCapacity) {
  if (["uploading", "unknown"].includes(reference.status)) {
    const receipt = await findReferenceSubmission(reference);
    if (receipt) {
      await settleReferenceReceipt(reference, receipt);
      return;
    }
  }
  if (!state.runningReferenceQueue) return;
  const capacity = checkedCapacity || await referenceSlotStatus();
  if (!state.runningReferenceQueue) return;
  if (!capacity.available) {
    referenceQueueMessage("生图槽位已满，有空位后自动补交。");
    return 1200;
  }
  const uploading = { ...reference, status: "uploading", message: "" };
  state.uploadingReferenceId = reference.submissionId;
  await updateClaimedReference(uploading, true);
  if (!state.runningReferenceQueue) return;
  referenceQueueMessage(`正在提交「${reference.name}」。`);
  try {
    const job = await uploadReferenceImage(reference);
    if (!job?.job_id) throw new Error("缺少任务编号。");
    await settleReferenceReceipt(reference, job);
  } catch (error) {
    if (error.status === 409 && error.detail?.code === "design_changed") {
      await updateClaimedReference({ ...reference, status: "unreceived", message: error.message });
      stopReferenceQueue("方案或参考图已变化，待提交图片已保留。请重新确认。");
      return;
    }
    if (error.status === 409 && error.detail?.code === "reference_slots_full") {
      await updateClaimedReference({ ...reference, status: "waiting", message: "" });
      referenceQueueMessage("生图槽位已满，有空位后自动补交。");
      return 1200;
    }
    const missingSource = error.status === 404 && !reference.file;
    if (error.detail?.code === "invalid_reference_file" || [413, 415].includes(error.status) || missingSource) {
      const message = missingSource ? `${error.message} 请重新添加这张参考图。` : error.message;
      await updateClaimedReference({ ...reference, status: "invalid", message });
      return;
    }
    if ([400, 401, 403, 404, 422, 429].includes(error.status)) {
      await updateClaimedReference({ ...reference, status: "waiting", message: error.message });
      stopReferenceQueue(`补交已暂停。${error.message} 待提交图片已保留。`);
      return;
    }
    try {
      const receipt = await findReferenceSubmission(reference);
      if (receipt) {
        await settleReferenceReceipt(reference, receipt);
        return;
      }
    } catch (_) {
      // Keep the same submission ID for reconciliation on the next resume.
    }
    await updateClaimedReference({ ...reference, status: "unknown", message: "提交结果未确认" });
    stopReferenceQueue(`「${reference.name}」的提交未确认。继续提交时会先核对任务记录。`);
  }
}

async function pumpReferenceQueue() {
  if (!state.runningReferenceQueue || state.submittingReferences) return;
  if (state.editingReferenceQueue) {
    scheduleReferencePump(500);
    return;
  }
  state.submittingReferences = true;
  let nextDelay = 0;
  try {
    const scope = referenceScope();
    const current = state.referenceImages.find(scheduledReference);
    let capacity;
    if (current?.status === "waiting") {
      capacity = await referenceSlotStatus();
      if (!capacity.available) {
        if (state.runningReferenceQueue) referenceQueueMessage("生图槽位已满，有空位后自动补交。");
        nextDelay = 1200;
        return;
      }
    }
    const records = await referenceQueue.load(scope);
    if (records.length !== state.referenceImages.length || records.some((record, index) => {
      const local = state.referenceImages[index];
      return record.submissionId !== local.submissionId || record.status !== local.status ||
        record.jobId !== local.jobId || record.message !== local.message ||
        record.jobStatus !== local.jobStatus || record.jobStage !== local.jobStage ||
        record.jobFailureCode !== local.jobFailureCode || record.jobArtworkId !== local.jobArtworkId ||
        record.jobProviderLimited !== local.jobProviderLimited || record.retrySubmissionId !== local.retrySubmissionId;
    })) updateReferenceImages(records);
    if (!state.runningReferenceQueue) return;
    const first = records.find(scheduledReference);
    if (!first) {
      stopReferenceQueue("待提交队列已处理，可查看每张图的生成进度。");
      return;
    }
    const reference = await referenceQueue.claim(scope, first.submissionId, referenceQueueOwner);
    if (!reference) {
      referenceQueueMessage("正在等待另一个标签页完成提交。");
      nextDelay = 1200;
      return;
    }
    const leaseTimer = window.setInterval(() => {
      referenceQueue.renew(scope, reference.submissionId, referenceQueueOwner).catch(() => {});
    }, 10000);
    try {
      if (state.runningReferenceQueue) nextDelay = await dispatchClaimedReference(reference, capacity) || 0;
    } finally {
      window.clearInterval(leaseTimer);
      await referenceQueue.release(scope, reference.submissionId, referenceQueueOwner);
    }
  } catch (error) {
    stopReferenceQueue(`补交已暂停。${error.message} 待提交图片已保留，可继续提交。`);
  } finally {
    state.submittingReferences = false;
    if (state.uploadingReferenceId) {
      state.uploadingReferenceId = "";
      renderReferenceProgress();
    }
    scheduleReferencePump(nextDelay);
  }
}

function continueReferenceQueue() {
  if (!state.referenceQueueReady || retrievalOnly()) return;
  state.runningReferenceQueue = true;
  referenceQueueMessage("正在检查生图槽位…");
  renderReferenceControls();
  scheduleReferencePump();
}

async function submitReferenceBatch(references, body, replaceConfirmation) {
  if (!references.length || !state.referenceQueueReady || state.editingReferenceQueue || retrievalOnly()) return false;
  state.editingReferenceQueue = true;
  renderReferenceControls();
  try {
    await referenceQueue.schedule(referenceScope(), references.map((reference) => reference.submissionId),
      body, replaceConfirmation);
    await loadReferenceQueue();
    delete state.designDrafts.reference;
    saveDraft();
    continueReferenceQueue();
    return true;
  } catch (error) {
    referenceQueueMessage(`启动批量生成失败。${error.message}`);
    return false;
  } finally {
    state.editingReferenceQueue = false;
    renderReferenceProgress();
  }
}

async function retryReference(reference) {
  if (!state.referenceQueueReady || state.editingReferenceQueue || retrievalOnly() || reference.retrySubmissionId) return;
  const job = state.generationJobs.find((item) => item.job_id === reference.jobId) || referenceJob(reference);
  if (!retryableReference(job) || !hasRetrySource(reference)) return;
  if (unconfirmedReference(job) && !window.confirm(`重新生成「${reference.name}」？\n\n模型可能已接收上一次请求。重新生成会创建一条新任务，可能再次计费。`)) return;
  state.editingReferenceQueue = true;
  renderReferenceProgress();
  try {
    const result = await referenceQueue.scheduleRetry(referenceScope(), reference.submissionId, job.job_id, referenceSubmissionId());
    await loadReferenceQueue();
    renderGenerationJobs();
    if (result === "created") continueReferenceQueue();
    else if (result === "scheduled") referenceQueueMessage("这张参考图已安排重试。若仍在等待，可点击「继续提交」。");
    else referenceQueueMessage("原参考图已移除，请重新添加这张图片。");
  } catch (error) {
    referenceQueueMessage(`安排重试失败。${error.message}`);
  } finally {
    state.editingReferenceQueue = false;
    renderReferenceProgress();
  }
}

async function createGeneration() {
  if ($("generate").disabled || retrievalOnly()) return;
  if (state.runningReferenceQueue) return stopReferenceQueue("补交已暂停，已接收的任务继续运行。");
  if (state.referenceImages.some((item) => item.status === "unreceived")) return openDesignPlan(referenceDesignSelection());
  if (state.referenceImages.some(scheduledReference)) return continueReferenceQueue();
  return openDesignPlan(referenceDesignSelection());
}

async function enqueueTextDesign(body) {
  state.submittingGeneration = true;
  $("generate").disabled = true;
  saveDraft();
  try {
    const result = await api("/api/generations", {
      method: "POST", body: JSON.stringify(body), signal: AbortSignal.timeout(15000),
    });
    setMessage("design-message", "已进入生成队列，完成后可在作品列表查看。");
    upsertGenerationJob({
      job_id: result.job_id,
      title: body.prompt.slice(0, 36),
      status: result.status,
      stage: "queued",
      progress: 0,
      message: "已进入生成队列。",
      artwork_id: "",
      preview_errors: [],
      created_at: new Date().toISOString(),
    });
    renderGenerationJobs();
    startGenerationPolling();
  } finally {
    state.submittingGeneration = false;
    renderReferenceImages();
  }
}


const planDialog = $("design-plan-dialog");
const planFields = [...planDialog.querySelectorAll("[data-plan]")];
const colorRoles = { primary: "主色", secondary: "辅助色", accent: "点缀色" };

function designSelect(field, values) {
  planDialog.querySelector(`[data-plan="${field}"]`).replaceChildren(
    ...Object.entries(values).map(([id, label]) => new Option(label, id))
  );
}

function currentDesignStyleIds(review) {
  if (Array.isArray(review.edits.style_ids)) return review.edits.style_ids;
  const legacyStyle = state.template.design_options.legacy_presets?.[review.edits.preset];
  return legacyStyle ? [legacyStyle] : [];
}

function saveDesignStyleSelection(review, styleIds, method = "manual", seed = "", preset = "style_library") {
  if (review.submitting) return;
  if (styleIds.length && !review.edits.style && $("design-style").value === $("style").value) {
    $("design-style").value = "";
  }
  review.edits.style_ids = [...styleIds];
  if (method === "random" || preset !== "style_library") review.edits.style_mode = "single";
  review.edits.selection_method = method;
  review.edits.random_seed = seed;
  review.edits.preset = preset;
  $("design-preset").value = review.edits.preset;
  $("design-style-mode").value = review.edits.style_mode || "single";
  invalidateDesignPreview();
  renderStyleLibrary(review);
  $("accept-design-plan").textContent = "正在更新提示词…";
  setMessage("design-plan-message", "正在更新提示词…");
  window.clearTimeout(review.previewTimer);
  review.previewTimer = window.setTimeout(refreshDesignPlan, 300);
  saveDesignDraft();
}

function renderStyleLibrary(review = state.designReview) {
  if (!review || !state.template?.design_options) return;
  const settings = state.template.design_options;
  const selected = currentDesignStyleIds(review);
  const mode = $("design-style-mode").value;
  const search = $("design-style-search").value.trim().toLocaleLowerCase();
  const categoryOptions = { all: "全部系列", ...Object.fromEntries(
    Object.entries(settings.categories).map(([id, entry]) => [id, entry.label])
  ) };
  if (!$("design-style-category").options.length) {
    $("design-style-category").replaceChildren(
      ...Object.entries(categoryOptions).map(([id, label]) => new Option(label, id))
    );
    $("design-style-category").value = "all";
  }
  const category = $("design-style-category").value;
  const filtered = Object.values(settings.styles).filter((style) =>
    (category === "all" || style.category === category) &&
    (!search || `${style.label} ${style.english} ${settings.categories[style.category].label}`
      .toLocaleLowerCase().includes(search))
  );
  const grid = $("design-style-options");
  grid.replaceChildren();
  for (const style of filtered) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.styleId = style.id;
    button.className = `design-style-card${selected.includes(style.id) ? " selected" : ""}`;
    button.setAttribute("aria-pressed", String(selected.includes(style.id)));
    button.disabled = review.preparing || review.submitting;
    const name = document.createElement("strong");
    name.textContent = style.label;
    const english = document.createElement("span");
    english.className = "design-style-english";
    english.textContent = style.english;
    const detail = document.createElement("span");
    detail.className = "design-style-detail";
    detail.textContent = style.visual;
    const accent = document.createElement("span");
    accent.className = "design-style-accent";
    accent.textContent = `${style.line} · ${style.material} · 配色参考（可改）${style.palette_directions.slice(0, 2).join(" / ")}`;
    button.append(name, english, detail, accent);
    button.addEventListener("click", () => {
      const current = currentDesignStyleIds(review);
      const next = mode === "single"
        ? [style.id]
        : current.includes(style.id) ? current.filter((id) => id !== style.id) : [...current, style.id];
      saveDesignStyleSelection(review, next);
    });
    grid.append(button);
  }
  const selectedNames = selected.map((id) => settings.styles[id]?.label).filter(Boolean);
  $("design-style-count").textContent = selected.length
    ? `已选 ${selected.length} 种：${selectedNames.join("、")}`
    : mode === "batch" ? "从全部 50 种风格自动分配。可选择至少两种来限定范围。"
    : review.edits.preset === "reference" ? "沿用参考图绘画方式。" : "按描述和手动设计字段生成。";
  const batchOption = $("design-style-mode").querySelector('option[value="batch"]');
  batchOption.disabled = review.references.length < 2;
  $("design-follow-reference").classList.toggle("hidden", !review.references.length);
  $("design-style").disabled = review.edits.preset === "reference" && mode !== "batch";
}

function renderDesignFields() {
  const review = state.designReview;
  const settings = state.template.design_options;
  const edits = review.edits;
  const selectedStyleIds = currentDesignStyleIds(review);
  let preset = edits.preset || (review.references.length > 1 ? "style_library" : review.references.length ? "reference" : "custom");
  const defaultMode = !edits.preset && review.references.length > 1 ? "batch" : selectedStyleIds.length > 1 ? "blend" : "single";
  if (!Array.isArray(edits.style_ids) && settings.legacy_presets?.[preset]) {
    const oldPalette = settings.legacy_palette_defaults?.[preset] || {};
    edits.palette = { ...edits.palette };
    for (const [role, color] of Object.entries(oldPalette)) {
      const previous = edits.palette?.[role];
      if (previous && !previous.locked && previous.color?.toUpperCase() === color) {
        edits.palette[role] = { ...previous, color: "" };
      }
    }
    edits.style_ids = [settings.legacy_presets[preset]];
    preset = "style_library";
  }
  edits.preset = preset;
  edits.style_mode ||= defaultMode;
  if (edits.style_mode === "batch" && review.references.length < 2) {
    edits.style_mode = selectedStyleIds.length > 1 ? "blend" : "single";
  }
  edits.palette_direction ||= "auto";
  $("design-preset").value = preset;
  $("design-style-mode").value = edits.style_mode;
  const defaults = settings.presets[preset] || {};
  const values = {
    preset, style: edits.style || (selectedStyleIds.length || review.references.length ? "" : $("style").value),
    layout: "lower", placement: $("placement").value === "局部构图" ? "local" : "full",
    size: "standard", source: "unspecified", purpose: "preserve", shell: "auto",
    ...defaults, ...edits,
  };
  for (const input of planFields) {
    const name = input.dataset.plan;
    if (input.type === "checkbox") input.checked = Boolean(values[name]);
    else input.value = name === "style" && preset === "reference" ? "" : values[name] || "";
  }
  $("design-reference-fields").classList.toggle("hidden", !review.references.length);
  renderStyleLibrary(review);
  for (const role of Object.keys(colorRoles)) {
    const value = edits.palette?.[role];
    $(`design-color-${role}`).value = value?.color ?? defaults.palette?.[role] ?? "";
    $(`design-lock-${role}`).checked = Boolean(value?.locked);
    $(`design-suggestion-${role}`).replaceChildren();
  }
}

function invalidateDesignPreview() {
  const review = state.designReview;
  if (!review) return;
  review.revision += 1;
  review.preview = null;
  $("accept-design-plan").disabled = true;
  $("design-compiled-prompt").textContent = "";
  $("design-plan-budget").textContent = "";
  $("design-batch-preview").classList.add("hidden");
}

function readDesignRequest(review) {
  const design_plan = { ...(review.edits.original_palette ? { original_palette: review.edits.original_palette } : {}) };
  for (const input of planFields) {
    if (!review.references.length && ["source", "purpose"].includes(input.dataset.plan)) continue;
    design_plan[input.dataset.plan] = input.type === "checkbox" ? input.checked : input.value;
  }
  design_plan.palette = Object.fromEntries(Object.keys(colorRoles).map((role) => [
    role, { color: $(`design-color-${role}`).value.trim(), locked: $(`design-lock-${role}`).checked },
  ]));
  design_plan.style_ids = currentDesignStyleIds(review);
  design_plan.style_mode = $("design-style-mode").value;
  design_plan.selection_method = review.edits.selection_method || "manual";
  design_plan.random_seed = review.edits.random_seed || "";
  return { prompt: review.raw, send_description: $("design-send").value, profile_id: review.profileId,
    design_plan, references: review.items || [] };
}

function renderColorSuggestions(result) {
  for (const role of Object.keys(colorRoles)) {
    const row = $(`design-suggestion-${role}`);
    row.replaceChildren();
    const original = result.plan.original_palette[role];
    const swatch = document.createElement("span");
    swatch.className = "design-palette-origin";
    if (original) {
      const chip = document.createElement("i");
      chip.style.backgroundColor = original;
      swatch.append(chip);
    }
    swatch.append(`原色 ${original || "自动"}`);
    row.append(swatch);
    const proposed = result.suggestions[role];
    if (!proposed) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "text-button";
    button.textContent = `应用 ${proposed}`;
    button.addEventListener("click", () => {
      const review = state.designReview;
      if (!review || review.preview !== result || $(`design-lock-${role}`).checked) return;
      review.edits.original_palette ||= { ...result.plan.original_palette };
      const input = $(`design-color-${role}`);
      input.value = proposed;
      input.dispatchEvent(new Event("input", { bubbles: true }));
      refreshDesignPlan();
    });
    row.append(button);
  }
}

function renderBatchStylePreview(preview, review) {
  const container = $("design-batch-preview");
  const select = $("design-batch-reference");
  const assignments = preview.batch_previews || [];
  container.classList.toggle("hidden", assignments.length === 0);
  if (!assignments.length) {
    select.replaceChildren();
    $("design-batch-assignment").textContent = "";
    return;
  }
  const styles = state.template.design_options.styles;
  select.replaceChildren(...assignments.map((item, index) => {
    const reference = review.references.find((entry) => entry.submissionId === item.reference_id);
    const title = reference?.name || reference?.artworkId || `图片 ${index + 1}`;
    const styleNames = item.style_ids.map((id) => styles[id]?.label || id).join(" + ");
    const option = new Option(`${String(index + 1).padStart(2, "0")} · ${title} · ${styleNames}`, item.reference_id);
    return option;
  }));
  const showSelected = () => {
    const item = assignments.find((entry) => entry.reference_id === select.value);
    if (!item) return;
    const styleNames = item.style_ids.map((id) => styles[id]?.label || id).join(" + ");
    const direction = state.template.design_options.palette_direction_labels[item.palette_direction] || item.palette_direction;
    $("design-batch-assignment").textContent =
      `${styleNames} · ${direction} · ${item.prompt_chars} / ${item.can_generate ? preview.max_chars ?? "模型字符上限" : "超出提示词限制"} 字符`;
    $("design-compiled-prompt").textContent = item.prompt;
  };
  select.onchange = showSelected;
  showSelected();
}

async function refreshDesignPlan() {
  const review = state.designReview;
  if (!review || review.preparing || review.submitting) return;
  window.clearTimeout(review.previewTimer);
  invalidateDesignPreview();
  const styleCount = currentDesignStyleIds(review).length;
  const selectionMode = $("design-style-mode").value;
  if ((selectionMode === "blend" && styleCount < 2) ||
      (selectionMode === "batch" && (styleCount === 1 || review.references.length < 2))) {
    $("accept-design-plan").textContent = "确认并生成";
    setMessage("design-plan-message",
      selectionMode === "batch" ? "请选择至少两种候选风格，或清空选择以使用完整风格库。" : "多选融合至少选择两种风格。",
      "error");
    return;
  }
  $("accept-design-plan").textContent = "正在更新提示词…";
  setMessage("design-plan-message", "正在编译提示词…");
  if (!review.items) {
    review.preparing = true;
    try {
      review.items = await prepareDesignReferences(review);
    } catch (error) {
      if (state.designReview === review) {
        $("accept-design-plan").textContent = "确认并生成";
        setMessage("design-plan-message", `${error.message} 请点击「更新提示词」重试。`, "error");
      }
      return;
    } finally {
      review.preparing = false;
    }
    if (state.designReview !== review) return;
  }
  const revision = review.revision;
  const request = readDesignRequest(review);
  try {
    const preview = await api("/api/prompt-preview", {
      method: "POST", body: JSON.stringify(request), signal: AbortSignal.timeout(15000),
    });
    if (state.designReview !== review || review.revision !== revision) return;
    review.preview = preview;
    review.request = request;
    $("design-compiled-prompt").textContent = preview.prompt;
    $("design-plan-budget").textContent = preview.max_chars === null
      ? `${preview.prompt_chars} 字符` : `${preview.prompt_chars} / ${preview.max_chars} 字符`;
    renderColorSuggestions(preview);
    renderBatchStylePreview(preview, review);
    const note = request.design_plan.text !== preview.plan.text ? "文字要求以你的发送描述为准。" : "";
    setMessage("design-plan-message", preview.can_generate ? note : "提示词过长，请调整本次发送描述后更新。", preview.can_generate ? "info" : "error");
    $("accept-design-plan").disabled = !preview.can_generate;
  } catch (error) {
    if (state.designReview === review && review.revision === revision) {
      setMessage("design-plan-message", `提示词更新失败。${error.message} 请重试更新。`, "error");
    }
  } finally {
    if (state.designReview === review && review.revision === revision) {
      $("accept-design-plan").textContent = "确认并生成";
    }
  }
}

async function prepareDesignReferences(review) {
  const items = [];
  let worker;
  try {
    for (const reference of review.references) {
      if (state.designReview !== review) return [];
      setMessage("design-plan-message", `正在核对参考图内容 ${items.length + 1}/${review.references.length}…`);
      let sha256;
      if (reference.file) {
        worker ||= new Worker("/static/reference_digest_worker.js?v=pod-design-1");
        sha256 = await new Promise((resolve, reject) => {
          review.cancelHash = () => reject(new Error("参考图校验已取消。"));
          worker.onmessage = ({ data }) => data.sha256 ? resolve(data.sha256) : reject(new Error(data.error));
          worker.onerror = () => reject(new Error("参考图校验组件无法启动。"));
          worker.postMessage({ file: reference.file });
        });
      } else {
        const source = await api(`/api/artworks/${encodeURIComponent(reference.artworkId)}/reference-identity`,
          { cache: "no-store", signal: AbortSignal.timeout(15000) });
        sha256 = source.sha256;
      }
      items.push({ submission_id: reference.submissionId, sha256, artwork_id: reference.artworkId || "" });
    }
  } finally {
    worker?.terminate();
    review.cancelHash = null;
  }
  return items;
}

async function openDesignPlan(references) {
  if (planDialog.open || state.submittingGeneration || retrievalOnly() || !state.template?.design_options) return;
  const config = generationOptions(Boolean(references.length), true);
  if (!config) return;
  const settings = state.template.design_options;
  const mode = references.length ? "reference" : "text";
  const previous = references.find((item) => item.status === "unreceived")?.options;
  const draft = previous?.confirmed_plan
    ? { edits: previous.confirmed_plan, raw: previous.prompt, send: previous.send_description }
    : state.designDrafts[mode] || {};
  const raw = previous?.prompt ?? $("prompt").value;
  const review = { mode, references, profileId: config.profile_id, raw, edits: { ...(draft.edits || {}) }, revision: 0,
    replaceConfirmation: previous?.confirmation_id || "" };
  state.designReview = review;
  designSelect("style_mode", settings.style_modes);
  designSelect("palette_direction", settings.palette_direction_labels);
  for (const [field, key] of Object.entries({ layout: "layouts", size: "sizes", source: "sources",
    purpose: "purposes", shell: "shells" })) designSelect(field, settings[key]);
  $("design-palette-fields").innerHTML = Object.entries(colorRoles).map(([role, label]) => `
    <div class="design-palette-row"><label>${label}<input id="design-color-${role}" type="text"
      data-color="${role}" placeholder="#RRGGBB" maxlength="7"></label>
      <label><input id="design-lock-${role}" type="checkbox" data-color="${role}">锁定</label>
      <span id="design-suggestion-${role}"></span></div>`).join("");
  renderDesignFields();
  $("design-original").value = raw;
  $("design-send").value = draft.raw === raw ? draft.send ?? raw : raw;
  $("design-plan-context").textContent = references.length ? `${references.length} 张参考图 · 每张独立生成` : "文字生图";
  planDialog.showModal();
  await refreshDesignPlan();
}

$("design-style-search").addEventListener("input", () => renderStyleLibrary());
$("design-style-category").addEventListener("change", () => renderStyleLibrary());
$("design-style-random").addEventListener("click", () => {
  const review = state.designReview;
  if (!review) return;
  const settings = state.template.design_options;
  const category = $("design-style-category").value;
  const search = $("design-style-search").value.trim().toLocaleLowerCase();
  const candidates = Object.values(settings.styles).filter((style) =>
    (category === "all" || style.category === category) &&
    (!search || `${style.label} ${style.english} ${settings.categories[style.category].label}`
      .toLocaleLowerCase().includes(search))
  );
  if (!candidates.length) {
    setMessage("design-plan-message", "当前搜索条件没有可随机选择的风格。", "error");
    return;
  }
  const randomBytes = crypto.getRandomValues(new Uint32Array(2));
  const seed = [...randomBytes].map((value) => value.toString(16)).join("-");
  saveDesignStyleSelection(review, [candidates[randomBytes[0] % candidates.length].id], "random", seed);
});
$("design-follow-reference").addEventListener("click", () => {
  const review = state.designReview;
  if (!review?.references.length) return;
  saveDesignStyleSelection(review, [], "manual", "", "reference");
});
$("design-use-custom-style").addEventListener("click", () => {
  const review = state.designReview;
  if (!review) return;
  saveDesignStyleSelection(review, [], "manual", "", "custom");
});

function saveDesignDraft() {
  const review = state.designReview;
  if (!review) return;
  state.designDrafts[review.mode] = { edits: review.edits, raw: review.raw, send: $("design-send").value };
  saveDraft();
}

planDialog.addEventListener("input", (event) => {
  const review = state.designReview;
  const input = event.target;
  if (!review || review.submitting) return;
  const field = input.dataset.plan;
  const color = input.dataset.color;
  if (field) {
    review.edits[field] = input.type === "checkbox" ? input.checked : input.value;
    if (field === "preset") renderDesignFields();
    if (field === "style_mode") {
      if (input.value === "single" && currentDesignStyleIds(review).length > 1) {
        review.edits.style_ids = currentDesignStyleIds(review).slice(0, 1);
      }
      if (input.value === "batch") review.edits.preset = "style_library";
      else if (!currentDesignStyleIds(review).length && review.edits.preset === "style_library") {
        review.edits.preset = review.references.length ? "reference" : "custom";
      }
      $("design-preset").value = review.edits.preset;
      renderStyleLibrary(review);
    }
  } else if (color) {
    review.edits.palette = { ...review.edits.palette, [color]: {
      color: $(`design-color-${color}`).value.trim(), locked: $(`design-lock-${color}`).checked,
    } };
    $(`design-suggestion-${color}`).replaceChildren();
  } else if (input !== $("design-send")) return;
  invalidateDesignPreview();
  if (!review.preparing) {
    $("accept-design-plan").textContent = "正在更新提示词…";
    setMessage("design-plan-message", "正在更新提示词…");
    window.clearTimeout(review.previewTimer);
    review.previewTimer = window.setTimeout(refreshDesignPlan, 300);
  }
  saveDesignDraft();
});

$("close-design-plan").addEventListener("click", () => {
  if (!state.designReview?.submitting) planDialog.close();
});
planDialog.addEventListener("cancel", (event) => {
  if (state.designReview?.submitting) event.preventDefault();
});
planDialog.addEventListener("close", () => {
  window.clearTimeout(state.designReview?.previewTimer);
  state.designReview?.cancelHash?.();
  state.designReview = null;
});
$("refresh-design-plan").addEventListener("click", refreshDesignPlan);
$("accept-design-plan").addEventListener("click", async () => {
  const review = state.designReview;
  if (!review?.preview?.can_generate || review.submitting || review.preparing) return;
  review.submitting = true;
  $("accept-design-plan").disabled = true;
  $("accept-design-plan").textContent = "正在提交…";
  $("refresh-design-plan").disabled = true;
  setMessage("design-plan-message", "正在确认方案并提交任务…");
  const controls = [...planDialog.querySelectorAll("input,select,textarea")].filter((input) => !input.disabled);
  controls.forEach((input) => { input.disabled = true; });
  try {
    const result = await api("/api/design-confirmations", { method: "POST",
      body: JSON.stringify({ ...review.request, fingerprint: review.preview.fingerprint }),
      signal: AbortSignal.timeout(15000) });
    saveDesignDraft();
    const options = { profile_id: review.profileId, confirmation_id: result.confirmation_id,
      prompt: review.raw, approved_prompt: review.preview.prompt, confirmed_plan: review.preview.plan,
      send_description: review.preview.send_description };
    if (review.references.length) {
      if (await submitReferenceBatch(review.references, options, review.replaceConfirmation)) planDialog.close();
      else setMessage("design-plan-message", "参考图未进入队列，请关闭后刷新列表并重试。", "error");
    } else {
      review.submissionId ||= referenceSubmissionId();
      await enqueueTextDesign({ ...options, submission_id: review.submissionId });
      planDialog.close();
    }
  } catch (error) {
    if (error.status === 409 && error.detail?.code === "design_changed") {
      invalidateDesignPreview();
      setMessage("design-plan-message", `${error.message} 请更新提示词后重新确认。`, "error");
    } else {
      setMessage("design-plan-message", `提交失败。${error.message}`, "error");
    }
  } finally {
    review.submitting = false;
    controls.forEach((input) => { input.disabled = false; });
    $("refresh-design-plan").disabled = false;
    $("accept-design-plan").disabled = !review.preview?.can_generate;
    $("accept-design-plan").textContent = "确认并生成";
  }
});

async function loadArtworks({ scrollAnchor } = {}) {
  const anchor = scrollAnchor === undefined && state.selectedScreen === "artworks"
    ? captureWorkScrollAnchor()
    : scrollAnchor;
  const artworks = await api("/api/artworks");
  state.artworks = artworks.filter((artwork) => !state.deletedArtworkIds.has(artwork.artwork_id));
  updateArtworkStats();
  if (state.selectedScreen === "artworks") {
    renderArtworks({ preserveScroll: false });
    restoreWorkScrollAnchor(anchor);
  }
  renderGenerationJobs();
  fillDeliverySelect();
}

function chooseArtworkPhoto() {
  if (retrievalOnly() || state.uploadingArtworkPhoto) return;
  $("artwork-photo-file").click();
}

async function uploadArtworkPhoto(file) {
  if (!file || retrievalOnly() || state.uploadingArtworkPhoto) return;
  const scrollAnchor = state.selectedScreen === "artworks" ? captureWorkScrollAnchor() : null;
  const form = new FormData();
  form.append("file", file, file.name);
  state.uploadingArtworkPhoto = true;
  $("add-artwork-photo").disabled = true;
  $("empty-add-artwork-photo").disabled = true;
  setMessage("artwork-upload-message", "正在导入照片并准备 8 张商品场景预览……");
  try {
    const result = await api("/api/artworks/import", { method: "POST", body: form });
    try {
      await loadArtworks({ scrollAnchor });
    } catch (error) {
      state.artworks = [result, ...state.artworks.filter((artwork) => artwork.artwork_id !== result.artwork_id)];
      updateArtworkStats();
      if (state.selectedScreen === "artworks") {
        renderArtworks({ preserveScroll: false });
        restoreWorkScrollAnchor(scrollAnchor);
      }
      fillDeliverySelect();
      setMessage("artwork-upload-message", `照片已添加，但列表刷新失败。${error.message}`, "error");
      return;
    }
    const errors = Array.isArray(result.preview_errors) ? result.preview_errors : [];
    if (errors.length) {
      setMessage("artwork-upload-message", `照片已添加，${errors.length} 张场景预览未完成，可在作品预览中重试。`, "error");
    } else {
      setMessage("artwork-upload-message", `已添加「${result.title || file.name}」，可以预览 8 张场景并导出。`, "success");
    }
  } catch (error) {
    setMessage("artwork-upload-message", `添加照片失败。${error.message}`, "error");
  } finally {
    state.uploadingArtworkPhoto = false;
    const disabled = retrievalOnly();
    $("add-artwork-photo").disabled = disabled;
    $("empty-add-artwork-photo").disabled = disabled;
  }
}

function startZipDownload(url) {
  if (!url) return;
  const link = document.createElement("a");
  link.href = url;
  link.download = "";
  link.style.display = "none";
  document.body.append(link);
  link.click();
  link.remove();
}

async function loadExports({ scrollAnchor } = {}) {
  const anchor = scrollAnchor === undefined && state.selectedScreen === "exports"
    ? captureWorkScrollAnchor()
    : scrollAnchor;
  try {
    const payload = await api("/api/exports");
    state.exports = Array.isArray(payload?.exports) ? payload.exports : [];
    $("export-count").textContent = String(state.exports.length);
    if (state.selectedScreen === "exports") {
      renderExports({ preserveScroll: false });
      restoreWorkScrollAnchor(anchor);
    }
    return true;
  } catch (error) {
    showToast(`导出列表加载失败。${error.message}`);
    return false;
  }
}

function renderExports({ preserveScroll = true } = {}) {
  const anchor = preserveScroll ? captureWorkScrollAnchor() : null;
  const grid = $("export-grid");
  const exports = state.exports;
  grid.innerHTML = exports.map((record, index) => {
    const anchor = record.export_id || `${record.artwork_id}-${index}`;
    const exportedAt = record.exported_at ? new Date(record.exported_at).toLocaleString("zh-CN") : "时间未知";
    return `
      <article class="artwork-card export-card" data-scroll-anchor="${escapeHtml(anchor)}">
        <img class="art-thumb" src="${escapeHtml(record.thumbnail_url || "")}" alt="${escapeHtml(record.artwork_title || "导出作品")}" loading="lazy" decoding="async">
        <div class="art-body"><h3>${escapeHtml(record.artwork_title || "未命名作品")}</h3>
          <p>商品 ID：${escapeHtml(record.product_id || "—")}</p>
          <div class="art-meta"><span>${escapeHtml(exportedAt)}</span><span>${escapeHtml(record.filename || "ZIP")}</span></div>
          <div class="art-actions">
            ${record.artwork_available ? `<button class="button-primary" data-review-export-artwork="${escapeHtml(record.artwork_id)}">预览并再次导出</button>` : ""}
            ${record.download_available && record.download_url ? `<button class="button-secondary" data-redownload="${escapeHtml(anchor)}">重新下载 ZIP</button>` : ""}
          </div>
          ${!record.download_available ? '<p class="muted">ZIP 文件当前不可用</p>' : ""}
          ${!record.artwork_available ? '<p class="muted">原作品当前不可用</p>' : ""}
        </div>
      </article>`;
  }).join("");
  $("export-empty").classList.toggle("hidden", exports.length > 0);
  grid.classList.toggle("hidden", exports.length === 0);
  grid.querySelectorAll("[data-redownload]").forEach((button) => button.addEventListener("click", () => {
    const record = state.exports.find((item, index) => (item.export_id || `${item.artwork_id}-${index}`) === button.dataset.redownload);
    if (record?.download_url) startZipDownload(record.download_url);
  }));
  grid.querySelectorAll("[data-review-export-artwork]").forEach((button) => button.addEventListener("click", () => {
    openArtworkReview(button.dataset.reviewExportArtwork);
  }));
  restoreWorkScrollAnchor(anchor);
}

async function deleteArtwork(artworkId) {
  if (retrievalOnly() || state.deletingArtworkIds.has(artworkId)) return;
  const artwork = state.artworks.find((item) => item.artwork_id === artworkId);
  if (!artwork) return;
  const title = artwork.title || "未命名作品";
  if (!window.confirm(`永久删除作品“${title}”？\n\n此操作会删除作品原图和预览图，无法恢复。已生成的交付 ZIP 和客户来图处理记录会保留。`)) return;

  state.deletingArtworkIds.add(artworkId);
  renderArtworks();
  try {
    await api(`/api/artworks/${encodeURIComponent(artworkId)}`, { method: "DELETE" });
    state.deletedArtworkIds.add(artworkId);
    state.artworks = state.artworks.filter((item) => item.artwork_id !== artworkId);
    removeReferenceImages((reference) => reference.artworkId === artworkId && reference.status !== "uploading");
    if (state.selectedArtwork?.artwork_id === artworkId) {
      window.clearTimeout(state.transformTimer);
      state.selectedArtwork = null;
      state.openSceneIndex = 0;
      if ($("scene-dialog").open) $("scene-dialog").close();
      $("scene-large").removeAttribute("src");
      $("direct-fit-message").classList.add("hidden");
      renderSelectedArtwork();
      saveDraft();
    }
    updateArtworkStats();
    renderGenerationJobs();
    fillDeliverySelect();
    showToast("作品已删除");
  } catch (error) {
    showToast(`删除作品失败。${error.message}`);
  } finally {
    state.deletingArtworkIds.delete(artworkId);
    renderArtworks();
  }
}

function renderArtworkReviewScenes(artwork, requestId) {
  const grid = $("review-scene-grid");
  const previews = Array.isArray(artwork.previews) ? artwork.previews : [];
  grid.innerHTML = Array.from({ length: 8 }, (_, offset) => {
    const index = offset + 1;
    const preview = previews.find((item) => item.index === index);
    const name = state.template?.scenes?.[offset]?.name || preview?.name || `场景 ${index}`;
    const url = preview?.thumbnail_url || `/api/artworks/${encodeURIComponent(artwork.artwork_id)}/previews/${index}.webp`;
    return `<article class="review-scene-card" data-review-scene="${index}" data-url="${escapeHtml(url)}" role="button" tabindex="0" aria-label="放大查看 ${escapeHtml(name)}">
      <img alt="${escapeHtml(name)}" loading="eager" decoding="async">
      <div class="review-image-status">正在加载场景 ${index}</div>
      <button class="button-secondary small-button review-scene-retry hidden" type="button" data-review-retry="${index}">重试</button>
      <span>${String(index).padStart(2, "0")} · ${escapeHtml(name)}
        ${(["black", "dark"].includes(artwork.design_shell) && [3, 8].includes(index)) ||
          (["white", "light"].includes(artwork.design_shell) && [4, 7].includes(index))
          ? '<strong class="review-sample-label">壳底对照</strong>' : ""}</span>
    </article>`;
  }).join("");

  grid.querySelectorAll(".review-scene-card").forEach((card) => {
    const index = Number(card.dataset.reviewScene);
    const image = card.querySelector("img");
    const status = card.querySelector(".review-image-status");
    const retry = card.querySelector("[data-review-retry]");
    image.addEventListener("load", () => {
      if (state.artworkReviewRequest !== requestId || !state.artworkReview) return;
      state.artworkReview.scenes[index - 1] = true;
      state.artworkReview.sceneFailures.delete(index);
      status.classList.add("hidden");
      retry.classList.add("hidden");
      updateArtworkReviewStatus();
    });
    image.addEventListener("error", () => {
      if (state.artworkReviewRequest !== requestId || !state.artworkReview) return;
      state.artworkReview.scenes[index - 1] = false;
      state.artworkReview.sceneFailures.set(index, "预览加载失败");
      status.textContent = `场景 ${index} 加载失败`;
      status.classList.remove("hidden");
      retry.classList.remove("hidden");
      updateArtworkReviewStatus();
    });
    card.addEventListener("click", (event) => {
      if (event.target.closest("[data-review-retry]") || !state.artworkReview?.scenes[index - 1]) return;
      openArtworkReviewScene(index);
    });
    card.addEventListener("keydown", (event) => {
      if ((event.key === "Enter" || event.key === " ") && state.artworkReview?.scenes[index - 1]) {
        event.preventDefault();
        openArtworkReviewScene(index);
      }
    });
    retry.addEventListener("click", (event) => {
      event.stopPropagation();
      retryArtworkReviewScene(index);
    });
    image.src = card.dataset.url;
  });
}

function renderArtworkReview(artwork, requestId) {
  const review = state.artworkReview;
  if (!review || review.requestId !== requestId) return;
  review.artwork = artwork;
  review.printLoaded = false;
  review.printFailure = "";
  review.scenes = Array(8).fill(false);
  review.sceneFailures.clear();

  $("review-title").textContent = artwork.title || "未命名作品";
  $("review-design-record").disabled = false;
  $("review-subtitle").textContent = `${artwork.model || "未记录模型"} · ${new Date(artwork.created_at).toLocaleDateString("zh-CN")}`;
  $("review-scene-note").textContent = "场景 02 的手指只叠在商品样机上，可能遮住左下图案。原图与生产 TIFF 保留该区域，请对照生产画布并逐张核对开孔、壳边和文字。";
  $("review-show-template").checked = false;
  $("review-show-template").disabled = compositionBlocksDelivery(artwork);
  $("review-print-overlay").classList.add("hidden");

  const printImage = $("review-print-art");
  const printStatus = $("review-print-status");
  const printStatusText = $("review-print-status-text");
  const printRetry = $("review-print-retry");
  printStatusText.textContent = "正在加载生产画布";
  printRetry.classList.add("hidden");
  printStatus.classList.remove("hidden");
  printImage.onload = () => {
    if (state.artworkReviewRequest !== requestId || !state.artworkReview) return;
    state.artworkReview.printLoaded = true;
    state.artworkReview.printFailure = "";
    printStatus.classList.add("hidden");
    updateArtworkReviewStatus();
  };
  printImage.onerror = () => {
    if (state.artworkReviewRequest !== requestId || !state.artworkReview) return;
    state.artworkReview.printLoaded = false;
    state.artworkReview.printFailure = "请求生产画布失败";
    printStatusText.textContent = "生产画布加载失败";
    printRetry.classList.remove("hidden");
    printStatus.classList.remove("hidden");
    updateArtworkReviewStatus();
  };
  printImage.onclick = openArtworkReviewPrint;
  printImage.title = "点击放大生产画布";
  printImage.src = reviewPrintUrl(artwork);

  renderArtworkReviewScenes(artwork, requestId);
  updateArtworkReviewStatus();
}

async function openArtworkReview(artworkId) {
  state.artworkReviewScrollAnchor = captureWorkScrollAnchor();
  const requestId = ++state.artworkReviewRequest;
  state.artworkReview = {
    requestId,
    artworkId,
    artwork: null,
    printLoaded: false,
    printFailure: "",
    scenes: Array(8).fill(false),
    sceneFailures: new Map(),
    retryingScenes: new Set(),
  };
  $("review-title").textContent = "正在读取作品";
  $("review-design-record").disabled = true;
  $("review-subtitle").textContent = "";
  $("review-scene-grid").replaceChildren();
  $("review-print-status-text").textContent = "正在加载生产画布";
  $("review-print-retry").classList.add("hidden");
  $("review-print-status").classList.remove("hidden");
  $("review-export-confirm").disabled = true;
  $("review-status").textContent = "正在读取作品预览。";
  $("review-status").classList.remove("error");
  $("artwork-review-dialog").showModal();
  try {
    const artwork = await api(`/api/artworks/${encodeURIComponent(artworkId)}`);
    if (requestId !== state.artworkReviewRequest || !state.artworkReview) return;
    state.artworks = state.artworks.map((item) => item.artwork_id === artworkId ? artwork : item);
    renderArtworkReview(artwork, requestId);
  } catch (error) {
    if (requestId !== state.artworkReviewRequest || !state.artworkReview) return;
    $("review-print-status-text").textContent = error.message;
    $("review-print-status").classList.remove("hidden");
    $("review-status").textContent = "无法读取该作品的预览。";
    $("review-status").classList.add("error");
  }
}

const designRecordDialog = $("design-record-dialog");
let designRecordData = null;

$("review-design-record").addEventListener("click", async () => {
  const artwork = state.artworkReview?.artwork;
  if (!artwork) return;
  const content = $("design-record-content");
  designRecordData = null;
  $("reuse-design-record").classList.add("hidden");
  content.textContent = "正在读取…";
  designRecordDialog.showModal();
  try {
    const result = await api(`/api/artworks/${encodeURIComponent(artwork.artwork_id)}/generation-record`, { cache: "no-store" });
    if (!designRecordDialog.open || artwork.artwork_id !== state.artworkReview?.artworkId) return;
    const record = result.record;
    if (!record) {
      content.textContent = "这件历史作品没有新版生成记录。";
      return;
    }
    designRecordData = { record, artwork, hasReference: result.has_reference };
    content.replaceChildren();
    const labels = { theme: "主题", style: "风格补充", subject: "主体", placement: "背景分布", layout: "布局",
      size: "主体大小", shell: "壳底", background: "背景", text: "文字", texture: "线条质感",
      density: "装饰密度", keep: "必留元素", exclude: "禁用元素" };
    const plan = record.plan;
    const choices = state.template?.design_options;
    const lookup = { layout: choices?.layouts, size: choices?.sizes, shell: choices?.shells,
      placement: { full: "满版", local: "局部集中" } };
    const fields = plan ? Object.entries(labels)
      .filter(([key]) => plan[key])
      .map(([key, label]) => `${label}：${lookup[key]?.[plan[key]] || plan[key]}`) : [];
    if (plan?.style_ids?.length) {
      const names = plan.style_ids.map((id) => choices?.styles?.[id]?.label || id);
      fields.unshift(`标准风格：${names.join(" + ")}`);
    }
    if (plan?.style_mode) fields.push(`使用方式：${choices?.style_modes?.[plan.style_mode] || plan.style_mode}`);
    if (plan?.palette_direction) {
      fields.push(`配色方向：${choices?.palette_direction_labels?.[plan.palette_direction] || plan.palette_direction}`);
    }
    if (plan?.palette) for (const [key, item] of Object.entries(plan.palette)) {
      if (item.color) fields.push(`${colorRoles[key]}：${item.color}${item.locked ? "（锁定）" : ""}`);
    }
    const reference = record.reference;
    const blocks = {
      "原始描述": record.raw_description, "确认后的设计方案": fields.join("\n") || "旧版生成流程",
      "实际发送的完整提示词": record.prompt,
      "模型和规则": [record.model.model_id, record.model.output_size, record.preset_version, record.rule_version].filter(Boolean).join(" · "),
      "请求参数": JSON.stringify(record.model.parameters, null, 2),
    };
    if (plan?.style_configs) blocks["实际风格配置"] = JSON.stringify(plan.style_configs, null, 2);
    if (record.batch_style_assignment) {
      blocks["批次实际分配"] = JSON.stringify(record.batch_style_assignment, null, 2);
    }
    if (reference) blocks["参考图"] = [reference.name, `该次输入 SHA-256 ${reference.source_sha256}`,
      reference.original_upload_sha256 ? `原始上传 SHA-256 ${reference.original_upload_sha256}` : "原始上传摘要未记录",
      `实际发送 SHA-256 ${reference.sent_sha256}`, `发送尺寸 ${reference.sent_size.join(" × ")} px`].join("\n");
    for (const [label, value] of Object.entries(blocks)) {
      const heading = document.createElement("h3");
      heading.textContent = label;
      const block = document.createElement("pre");
      block.textContent = value;
      content.append(heading, block);
    }
    $("reuse-design-record").classList.toggle("hidden", !plan || retrievalOnly());
  } catch (error) {
    if (designRecordDialog.open) content.textContent = error.message;
  }
});

$("close-design-record").addEventListener("click", () => designRecordDialog.close());
$("reuse-design-record").addEventListener("click", async () => {
  const saved = designRecordData;
  if (!saved?.record.plan || retrievalOnly()) return;
  const { record, artwork, hasReference } = saved;
  $("prompt").value = record.raw_description;
  const plan = { ...record.plan };
  const pending = state.referenceImages.some((item) => scheduledReference(item) || needsDesignConfirmation(item));
  let reference = hasReference && pending;
  if (hasReference && !pending) {
    reference = await addReferenceImages([{ artworkId: artwork.artwork_id, name: artwork.reference_name || "已保存的参考图" }]);
  }
  const mode = reference ? "reference" : "text";
  if (!reference && plan.preset === "reference") plan.preset = "custom";
  state.designDrafts[mode] = { edits: plan, raw: record.raw_description, send: record.send_description };
  if (state.profiles.some((profile) => profile.profile_id === record.model.profile_id)) $("profile").value = record.model.profile_id;
  designRecordDialog.close();
  $("artwork-review-dialog").close();
  setScreen("design");
  saveDraft();
  showToast("方案已复制到设计工作台。");
});

function openArtworkReviewScene(index) {
  const review = state.artworkReview;
  if (!review?.scenes[index - 1]) return;
  const preview = review.artwork.previews?.find((item) => item.index === index);
  const name = state.template?.scenes?.[index - 1]?.name || preview?.name || `场景 ${index}`;
  state.openSceneIndex = index;
  $("scene-large").src = preview?.url || `/api/artworks/${encodeURIComponent(review.artworkId)}/previews/${index}.png`;
  $("scene-large-overlay").classList.add("hidden");
  $("scene-caption").textContent = `${String(index).padStart(2, "0")} · ${name} · 商品场景预览`;
  $("rerender-scene").classList.add("hidden");
  $("scene-dialog").showModal();
}

function openArtworkReviewPrint() {
  const review = state.artworkReview;
  if (!review?.printLoaded) return;
  state.openSceneIndex = 0;
  $("scene-large").src = printArtworkUrl(review.artwork);
  const overlay = $("scene-large-overlay");
  const showOverlay = $("review-show-template").checked && !compositionBlocksDelivery(review.artwork);
  overlay.classList.toggle("hidden", !showOverlay);
  if (showOverlay) overlay.src = templateOverlayUrl;
  $("scene-caption").textContent = `生产画布 · ${state.template?.width_px ?? 1618} × ${state.template?.height_px ?? 3289} px · ${state.template?.dpi ?? 500} DPI`;
  $("rerender-scene").classList.add("hidden");
  $("scene-dialog").showModal();
}

async function retryArtworkReviewScene(index) {
  const review = state.artworkReview;
  if (!review || review.retryingScenes.has(index)) return;
  const requestId = review.requestId;
  review.retryingScenes.add(index);
  review.sceneFailures.delete(index);
  review.scenes[index - 1] = false;
  const card = document.querySelector(`.review-scene-card[data-review-scene="${index}"]`);
  if (card) {
    card.querySelector(".review-image-status").textContent = `正在重新生成场景 ${index}`;
    card.querySelector(".review-image-status").classList.remove("hidden");
    card.querySelector("[data-review-retry]").classList.add("hidden");
  }
  updateArtworkReviewStatus();
  try {
    const updated = await api(`/api/artworks/${encodeURIComponent(review.artworkId)}/previews/${index}`, {
      method: "POST",
      body: "{}",
    });
    if (requestId !== state.artworkReviewRequest || state.artworkReview !== review) return;
    review.artwork = updated;
    state.artworks = state.artworks.map((item) => item.artwork_id === updated.artwork_id ? updated : item);
    const preview = updated.previews?.find((item) => item.index === index);
    const image = card?.querySelector("img");
    if (!preview?.thumbnail_url || !image) throw new Error("场景预览没有生成，请重试。");
    const separator = preview.thumbnail_url.includes("?") ? "&" : "?";
    image.src = `${preview.thumbnail_url}${separator}retry=${Date.now()}`;
  } catch (error) {
    if (requestId !== state.artworkReviewRequest || state.artworkReview !== review) return;
    review.scenes[index - 1] = false;
    review.sceneFailures.set(index, error.message);
    if (card) {
      card.querySelector(".review-image-status").textContent = `场景 ${index}：${error.message}`;
      card.querySelector(".review-image-status").classList.remove("hidden");
      card.querySelector("[data-review-retry]").classList.remove("hidden");
    }
  } finally {
    review.retryingScenes.delete(index);
    updateArtworkReviewStatus();
  }
}

function retryArtworkReviewPrint() {
  const review = state.artworkReview;
  if (!review) return;
  review.printLoaded = false;
  review.printFailure = "";
  $("review-print-status-text").textContent = "正在重试生产画布";
  $("review-print-retry").classList.add("hidden");
  $("review-print-status").classList.remove("hidden");
  const separator = reviewPrintUrl(review.artwork).includes("?") ? "&" : "?";
  $("review-print-art").src = `${reviewPrintUrl(review.artwork)}${separator}retry=${Date.now()}`;
  updateArtworkReviewStatus();
}

function updateArtworkReviewOverlay() {
  const overlay = $("review-print-overlay");
  const visible = $("review-show-template").checked && Boolean(state.artworkReview) &&
    !compositionBlocksDelivery(state.artworkReview.artwork);
  overlay.classList.toggle("hidden", !visible);
  if (visible && overlay.getAttribute("src") !== templateOverlayUrl) overlay.src = templateOverlayUrl;
}

function openArtworkQuickExport() {
  const review = state.artworkReview;
  if (!review || $("review-export-confirm").disabled) return;
  reviewProductId.refresh();
  setMessage("review-export-message", "");
  $("review-export-submit").disabled = false;
  $("review-export-submit").textContent = "生成并下载";
  $("review-export-dialog").showModal();
  $("review-product-id").focus({ preventScroll: true });
}

async function submitArtworkQuickExport(event) {
  event.preventDefault();
  const review = state.artworkReview;
  if (!review || state.exporting || $("review-export-confirm").disabled) return;

  state.exporting = true;
  $("review-product-id").disabled = true;
  $("review-export-submit").disabled = true;
  $("review-export-submit").textContent = "正在打包";
  $("review-export-message").textContent = "正在生成生产文件和 8 张商品图。";
  $("review-export-message").className = "form-message";
  updateArtworkReviewStatus();

  const scrollAnchor = state.artworkReviewScrollAnchor;
  const sourceScreen = state.selectedScreen;
  let exportedProductId = "";
  try {
    const result = await api(`/api/artworks/${encodeURIComponent(review.artworkId)}/export`, {
      method: "POST",
      body: JSON.stringify(reviewProductId.exportBody()),
    });
    exportedProductId = result.product_id;
    if (result.export) rememberExport(result.export);
    startZipDownload(result.download_url);
    $("review-export-dialog").close();
    $("artwork-review-dialog").close();
    showToast(`交付包 ${exportedProductId}.zip 已生成，浏览器开始下载。`);

    if (sourceScreen === "artworks") {
      try {
        await loadArtworks({ scrollAnchor });
      } catch (error) {
        state.artworks = state.artworks.filter((artwork) => artwork.artwork_id !== review.artworkId);
        updateArtworkStats();
        fillDeliverySelect();
        renderArtworks({ preserveScroll: false });
        await loadExports();
        restoreWorkScrollAnchor(scrollAnchor);
        showToast(`已导出 ${exportedProductId}.zip，列表刷新失败。${error.message}`);
      }
    } else if (sourceScreen === "exports") {
      const loaded = await loadExports({ scrollAnchor });
      if (!loaded) {
        renderExports({ preserveScroll: false });
        restoreWorkScrollAnchor(scrollAnchor);
      }
    } else {
      restoreWorkScrollAnchor(scrollAnchor);
    }
  } catch (error) {
    if (!exportedProductId) {
      $("review-export-message").textContent = error.message;
      $("review-export-message").className = "form-message error";
    } else {
      if (sourceScreen === "artworks") {
        state.artworks = state.artworks.filter((artwork) => artwork.artwork_id !== review.artworkId);
        updateArtworkStats();
        fillDeliverySelect();
        renderArtworks({ preserveScroll: false });
      } else if (sourceScreen === "exports") {
        renderExports({ preserveScroll: false });
      }
      restoreWorkScrollAnchor(scrollAnchor);
      showToast(`已导出 ${exportedProductId}.zip，列表更新失败。${error.message}`);
    }
  } finally {
    if (exportedProductId) state.artworkReviewScrollAnchor = null;
    state.exporting = false;
    $("review-product-id").disabled = false;
    $("review-export-submit").disabled = false;
    $("review-export-submit").textContent = "生成并下载";
    updateArtworkReviewStatus();
  }
}

function renderArtworks({ preserveScroll = true } = {}) {
  const anchor = preserveScroll ? captureWorkScrollAnchor() : null;
  const photoUploadDisabled = retrievalOnly() || state.uploadingArtworkPhoto;
  $("add-artwork-photo").disabled = photoUploadDisabled;
  $("empty-add-artwork-photo").disabled = photoUploadDisabled;
  const query = $("artwork-search").value.trim().toLowerCase();
  const visible = state.artworks.filter((artwork) => !query || artwork.title.toLowerCase().includes(query) || artwork.prompt.toLowerCase().includes(query));
  const grid = $("artwork-grid");
  grid.innerHTML = visible.map((artwork) => `
    <article class="artwork-card" data-scroll-anchor="${escapeHtml(artwork.artwork_id)}">
      <img class="art-thumb" src="${escapeHtml(artwork.thumbnail_url || artwork.image_url)}" alt="${escapeHtml(artwork.title)}" loading="lazy" decoding="async" data-open-artwork="${escapeHtml(artwork.artwork_id)}">
      <div class="art-body"><h3>${escapeHtml(artwork.title || "未命名作品")}</h3>
        <p>${escapeHtml(artwork.prompt)}</p>
        <div class="art-meta"><span>${escapeHtml(artwork.model)}</span><span>${escapeHtml(new Date(artwork.created_at).toLocaleDateString("zh-CN"))}</span></div>
        ${compositionBlocksDelivery(artwork) ? `<p class="form-message error">${escapeHtml(compositionIssue(artwork))}</p>` : ""}
        <div class="art-actions">
          <button class="button-primary" data-review-artwork="${escapeHtml(artwork.artwork_id)}">预览并导出</button>
          <button class="button-secondary" data-open-artwork="${escapeHtml(artwork.artwork_id)}">打开作品</button>
          ${retrievalOnly() || compositionBlocksDelivery(artwork) ? "" : `<button class="button-primary" data-reuse-artwork="${escapeHtml(artwork.artwork_id)}">复用并渲染</button>`}
          ${retrievalOnly() ? "" : `<button type="button" class="button-danger" data-delete-artwork="${escapeHtml(artwork.artwork_id)}" aria-label="删除作品 ${escapeHtml(artwork.title || "未命名作品")}"${state.deletingArtworkIds.has(artwork.artwork_id) ? " disabled" : ""}>${state.deletingArtworkIds.has(artwork.artwork_id) ? "删除中…" : "删除"}</button>`}
        </div>
      </div>
    </article>`).join("");
  $("artwork-empty").classList.toggle("hidden", visible.length > 0);
  grid.classList.toggle("hidden", visible.length === 0);
  grid.querySelectorAll("[data-review-artwork]").forEach((element) => element.addEventListener("click", () => {
    openArtworkReview(element.dataset.reviewArtwork);
  }));
  grid.querySelectorAll("[data-open-artwork]").forEach((element) => element.addEventListener("click", async () => {
    if (await selectArtwork(element.dataset.openArtwork)) setScreen("design");
  }));
  grid.querySelectorAll("[data-reuse-artwork]").forEach((element) => element.addEventListener("click", async () => {
    if (await selectArtwork(element.dataset.reuseArtwork)) {
      setScreen("design");
      renderPreviews();
    }
  }));
  grid.querySelectorAll("[data-delete-artwork]").forEach((element) => element.addEventListener("click", () => {
    deleteArtwork(element.dataset.deleteArtwork);
  }));
  restoreWorkScrollAnchor(anchor);
}

function fillDeliverySelect() {
  const select = $("delivery-artwork");
  const current = state.selectedArtwork?.artwork_id || select.value;
  select.innerHTML = '<option value="">选择已保存作品</option>' + state.artworks.map((artwork) => (
    `<option value="${escapeHtml(artwork.artwork_id)}">${escapeHtml(artwork.title)} · ${escapeHtml(artwork.model)}${compositionBlocksDelivery(artwork) ? " · 暂停导出" : ""}</option>`
  )).join("");
  if (state.artworks.some((artwork) => artwork.artwork_id === current)) select.value = current;
  updateDeliveryAvailability();
}

function updateDeliveryAvailability() {
  const artwork = state.artworks.find((item) => item.artwork_id === $("delivery-artwork").value);
  const blocked = compositionBlocksDelivery(artwork);
  const manualReview = isDirectArtwork(artwork) && !blocked;
  const message = $("delivery-composition-message");
  message.textContent = blocked ? compositionIssue(artwork) : manualReview ? "可在印刷画布上打开参考线，人工核对主体位置。" : "";
  message.classList.toggle("error", blocked);
  message.classList.toggle("hidden", !blocked && !manualReview);
  $("export-button").disabled = blocked || state.exporting;
}

async function exportArtwork() {
  if (state.exporting) return;
  const artworkId = $("delivery-artwork").value;
  if (!artworkId) {
    setMessage("delivery-message", "请选择作品。", "error");
    return;
  }
  const artwork = state.artworks.find((item) => item.artwork_id === artworkId);
  if (compositionBlocksDelivery(artwork)) return;
  const button = $("export-button");
  state.exporting = true;
  $("product-id").disabled = true;
  updateDeliveryAvailability();
  button.textContent = "正在准备交付文件…";
  setMessage("delivery-message", "正在检查场景预览并打包文件…");
  try {
    const result = await api(`/api/artworks/${encodeURIComponent(artworkId)}/export`, {
      method: "POST",
      body: JSON.stringify(deliveryProductId.exportBody()),
    });
    deliveryProductId.refresh();
    if (result.export) {
      rememberExport(result.export);
    } else {
      await loadExports();
    }
    startZipDownload(result.download_url);
    setMessage("delivery-message", `交付包 ${result.product_id}.zip 已生成，浏览器开始下载。`, "success");
    await loadArtworks().catch((error) => showToast(`已导出 ${result.product_id}.zip，列表刷新失败。${error.message}`));
  } catch (error) {
    setMessage("delivery-message", error.message, "error");
  } finally {
    state.exporting = false;
    $("product-id").disabled = false;
    updateDeliveryAvailability();
    button.textContent = "打包并下载";
  }
}

function showTemplateOverlay() {
  const show = $("show-template").checked && Boolean(state.selectedArtwork) && !compositionBlocksDelivery(state.selectedArtwork);
  $("print-overlay").classList.toggle("hidden", !show);
  if (show) {
    const url = state.template?.overlay_display_url || templateOverlayUrl;
    if ($("print-overlay").getAttribute("src") !== url) $("print-overlay").src = url;
  }
  if ($("scene-dialog").open && state.openSceneIndex === 0) {
    const zoomOverlay = $("scene-large-overlay");
    zoomOverlay.classList.toggle("hidden", !show);
    if (show) zoomOverlay.src = templateOverlayUrl;
  }
}

async function initialize() {
  try {
    if (!await initializeAccount()) return;
    const initialSelection = state.selectionRequest;
    const artworkState = Promise.all([api("/api/templates"), api("/api/draft")]);
    const optionalRequests = [
      ["参考图队列", initializeReferenceQueue()],
      ["作品列表", loadArtworks()],
      ["导出列表", loadExports()],
      ["任务列表", api("/api/generations").then((jobs) => {
        for (const job of jobs) {
          if (!state.generationJobs.some((item) => item.job_id === job.job_id)) upsertGenerationJob(job);
        }
        syncReferenceJobs(state.generationJobs);
        renderGenerationJobs();
        renderReferenceProgress();
        if (state.generationJobs.some((job) => ["queued", "running"].includes(job.status))) startGenerationPolling();
      })],
      ["模型配置", Promise.all([api("/api/models"), api("/api/providers")]).then(([models, providers]) => {
        state.profiles = models.profiles;
        state.activeProfile = models.active_profile;
        state.providers = providers;
        fillProviderTypes();
        const currentProfile = state.profiles.find((profile) => profile.profile_id === state.activeProfile) || state.profiles[0];
        if (currentProfile) loadProfileIntoForm(currentProfile.profile_id);
        else renderProfiles();
        if (!state.profiles.length) {
          const shared = accountInfo?.role === "member" && accountInfo.billing === "shared";
          setMessage("design-message", shared ? "请联系管理员分配共享生图模型。" : "先在模型配置中保存 API 地址、模型 ID 和 Key，再开始生成。");
        }
      })],
      ["修图模型", api("/api/repair-model").then((repairModel) => fillRepairModelForm(repairModel.profile))],
    ];
    for (const [label, request] of optionalRequests) {
      request.catch((error) => showToast(`${label}加载失败。${error.message}`));
    }

    const [template, draft] = await artworkState;
    state.template = template;
    $("style").innerHTML = template.styles.map((style) => `<option>${escapeHtml(style)}</option>`).join("");
    $("placement").innerHTML = template.placements.map((placement) => `<option>${escapeHtml(placement)}</option>`).join("");
    let restored = false;
    if (draft && state.selectionRequest === initialSelection) {
      $("prompt").value = draft.prompt || "";
      state.designDrafts = draft.design_drafts || {};
      $("style").value = draft.style || template.styles[0];
      $("placement").value = draft.placement || template.placements[0];
      if (draft.artwork_id) restored = await selectArtwork(draft.artwork_id, { restorePrompt: false });
    }
    if (!restored) renderSceneGrid();
    if (accountInfo) window.setInterval(() => refreshAccountUsage().catch(() => {}), 30000);
  } catch (error) {
    document.body.innerHTML = `<main style="max-width:680px;margin:12vh auto;padding:24px;font-family:Arial,sans-serif;color:#34443d"><h1>工作台暂时无法启动</h1><p>${escapeHtml(error.message)}</p><p>请关闭本机服务窗口后重新启动网页工作台。</p></main>`;
  }
}

async function initializeReferenceQueue() {
  if (retrievalOnly()) return;
  state.referenceQueueScope = accountInfo?.id || "local";
  renderReferenceControls();
  try {
    await loadReferenceQueue();
    state.referenceQueueReady = true;
    syncReferenceJobs(state.generationJobs);
    renderGenerationJobs();
    if (state.referenceImages.some((reference) => ["queued", "running"].includes(reference.jobStatus))) startGenerationPolling();
    if (state.referenceImages.some(scheduledReference)) referenceQueueMessage("待提交图片已恢复，点击「继续提交」即可补位。");
  } catch (error) {
    referenceQueueMessage("浏览器队列不可用。请允许本站存储数据后刷新。");
  } finally {
    renderReferenceProgress();
  }
}

document.querySelectorAll(".nav-item").forEach((button) => button.addEventListener("click", () => setScreen(button.dataset.screen)));
$("new-work").addEventListener("click", () => {
  state.selectionRequest += 1;
  state.selectedArtwork = null;
  $("direct-fit-message").classList.add("hidden");
  renderSelectedArtwork();
  $("prompt").value = "";
  removeReferenceImages((reference) => reference.status === "ready" && !reference.file);
  setScreen("design");
  saveDraft();
});
$("new-work-from-list").addEventListener("click", () => $("new-work").click());
$("empty-create").addEventListener("click", () => $("new-work").click());
$("add-artwork-photo").addEventListener("click", chooseArtworkPhoto);
$("empty-add-artwork-photo").addEventListener("click", chooseArtworkPhoto);
$("artwork-photo-file").addEventListener("change", (event) => {
  const file = event.target.files?.[0];
  event.target.value = "";
  if (file) uploadArtworkPhoto(file);
});
$("add-profile").addEventListener("click", () => { clearProfileForm(); onProviderTypeChanged(); $("profile-name").focus(); });
$("provider-type").addEventListener("change", onProviderTypeChanged);
$("profile-form").addEventListener("submit", saveProfile);
$("delete-profile").addEventListener("click", deleteProfile);
$("test-connection").addEventListener("click", testConnection);
$("save-repair-model").addEventListener("click", saveRepairModelFromButton);
$("test-repair-model").addEventListener("click", testRepairModel);
$("delete-repair-model").addEventListener("click", deleteRepairModel);
$("process-customer-image").addEventListener("click", submitCustomerImage);
$("start-case-extraction").addEventListener("click", submitCaseExtraction);
$("retry-case-extraction").addEventListener("click", retryCaseExtraction);
$("case-extraction-source").addEventListener("pointerdown", (event) => {
  const handle = event.target.closest("[data-case-corner]");
  if (!handle || event.button !== 0) return;
  event.preventDefault();
  handle.focus({ preventScroll: true });
  handle.setPointerCapture(event.pointerId);
});
function moveCaseCorner(handle, x, y) {
  const [width, height] = state.caseExtraction.source_size;
  state.caseExtraction.corners[Number(handle.dataset.caseCorner)] = [
    Math.round(Math.max(0, Math.min(width - 1, x))),
    Math.round(Math.max(0, Math.min(height - 1, y))),
  ];
  positionCaseCorners();
}
$("case-extraction-source").addEventListener("pointermove", (event) => {
  const handle = event.target.closest("[data-case-corner]");
  if (!handle?.hasPointerCapture(event.pointerId)) return;
  const rect = handle.parentElement.querySelector("img").getBoundingClientRect();
  const [width, height] = state.caseExtraction.source_size;
  moveCaseCorner(handle, (event.clientX - rect.left) / rect.width * width, (event.clientY - rect.top) / rect.height * height);
});
$("case-extraction-source").addEventListener("keydown", (event) => {
  const handle = event.target.closest("[data-case-corner]");
  const offset = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
  if (!handle || !offset) return;
  event.preventDefault();
  const [x, y] = state.caseExtraction.corners[Number(handle.dataset.caseCorner)];
  const step = event.shiftKey ? 10 : 1;
  moveCaseCorner(handle, x + offset[0] * step, y + offset[1] * step);
});
$("open-case-extraction-artwork").addEventListener("click", async () => {
  const id = state.caseExtraction?.artwork_id;
  if (!id) return;
  await openArtworkReview(id);
});
$("choose-reference").addEventListener("click", () => $("reference-file").click());
$("reference-file").addEventListener("change", (event) => {
  const files = Array.from(event.target.files);
  event.target.value = "";
  attachReferenceFiles(files);
});
$("clear-references").addEventListener("click", () => removeReferenceImages(() => true));
window.addEventListener("pagehide", () => {
  if (state.runningReferenceQueue) stopReferenceQueue("补交已暂停，点击「继续提交」即可恢复。");
});
$("reference-list").addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  const row = button?.closest("[data-reference-id]");
  const reference = state.referenceImages.find((item) => item.submissionId === row?.dataset.referenceId);
  if (!reference) return;
  if (button.hasAttribute("data-reference-preview")) {
    $("reference-large").src = reference.url;
    $("reference-caption").textContent = reference.name;
    $("reference-dialog").showModal();
  } else if (state.editingReferenceQueue) {
    return;
  } else if (button.hasAttribute("data-reference-remove")) {
    await removeReferenceImages((item) => item === reference);
  } else if (button.hasAttribute("data-reference-retry")) {
    await retryReference(reference);
  }
});
document.addEventListener("paste", pasteReferenceImage);
$("generate").addEventListener("click", createGeneration);
$("render-all").addEventListener("click", renderPreviews);
$("reuse-work").addEventListener("click", renderPreviews);
$("use-direct-fit").addEventListener("click", useSavedOriginalForDirectFit);
$("open-delivery").addEventListener("click", () => { fillDeliverySelect(); $("delivery-artwork").value = state.selectedArtwork?.artwork_id || ""; setScreen("delivery"); });
$("export-button").addEventListener("click", exportArtwork);
$("close-artwork-review").addEventListener("click", () => $("artwork-review-dialog").close());
$("artwork-review-dialog").addEventListener("click", (event) => {
  if (event.target === $("artwork-review-dialog")) $("artwork-review-dialog").close();
});
$("artwork-review-dialog").addEventListener("close", () => {
  state.artworkReviewRequest += 1;
  state.artworkReview = null;
  $("review-print-art").removeAttribute("src");
  $("review-print-overlay").removeAttribute("src");
  $("review-scene-grid").replaceChildren();
  updateArtworkReviewStatus();
  if (!state.exporting) {
    restoreWorkScrollAnchor(state.artworkReviewScrollAnchor);
    state.artworkReviewScrollAnchor = null;
  }
});
$("review-print-retry").addEventListener("click", retryArtworkReviewPrint);
$("review-show-template").addEventListener("change", updateArtworkReviewOverlay);
$("review-export-confirm").addEventListener("click", openArtworkQuickExport);
$("review-export-form").addEventListener("submit", submitArtworkQuickExport);
$("cancel-review-export").addEventListener("click", () => $("review-export-dialog").close());
$("close-review-export").addEventListener("click", () => $("review-export-dialog").close());
$("review-export-dialog").addEventListener("click", (event) => {
  if (event.target === $("review-export-dialog")) $("review-export-dialog").close();
});
$("review-export-dialog").addEventListener("close", () => {
  if (!state.exporting && !$("artwork-review-dialog").open) {
    restoreWorkScrollAnchor(state.artworkReviewScrollAnchor);
    state.artworkReviewScrollAnchor = null;
  }
});
$("artwork-search").addEventListener("input", renderArtworks);
$("delivery-artwork").addEventListener("change", () => {
  updateDeliveryAvailability();
  const id = $("delivery-artwork").value;
  if (id) selectArtwork(id, { restorePrompt: false });
});
$("show-template").addEventListener("change", showTemplateOverlay);
$("print-art").addEventListener("click", openPrintArtwork);
$("print-art").addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    openPrintArtwork();
  }
});
$("preview-prompt").addEventListener("click", previewPrompt);
$("close-scene").addEventListener("click", () => $("scene-dialog").close());
$("close-reference").addEventListener("click", () => $("reference-dialog").close());
$("rerender-scene").addEventListener("click", () => renderOneScene(state.openSceneIndex));
$("close-prompt").addEventListener("click", () => $("prompt-dialog").close());
$("scene-dialog").addEventListener("click", (event) => { if (event.target === $("scene-dialog")) $("scene-dialog").close(); });
$("scene-dialog").addEventListener("close", (event) => {
  if (!event.currentTarget.open) {
    $("scene-large").removeAttribute("src");
  }
});
$("reference-dialog").addEventListener("click", (event) => { if (event.target === $("reference-dialog")) $("reference-dialog").close(); });
$("reference-dialog").addEventListener("close", () => $("reference-large").removeAttribute("src"));
$("prompt-dialog").addEventListener("click", (event) => { if (event.target === $("prompt-dialog")) $("prompt-dialog").close(); });
["prompt", "style", "placement", "profile"].forEach((id) => $(id).addEventListener("input", saveDraft));
["prompt", "style", "placement"].forEach((id) => $(id).addEventListener("change", saveDraft));
$("profile").addEventListener("change", () => { updateDirectModelNote(); saveDraft(); activateSelectedProfile(); });
transformFields.forEach((id) => $(id).addEventListener("input", scheduleTransformSave));
["rotation", "x-offset", "y-offset", "visible"].forEach((id) => $(id).addEventListener("change", scheduleTransformSave));
initialize();
