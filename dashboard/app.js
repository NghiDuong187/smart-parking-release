/**
 * Dashboard Application Logic (ES6 WebSocket Client)
 * Quản lý kết nối /ws/dashboard và cập nhật DOM thời gian thực.
 */

const TOKEN_STORAGE_KEY = "smart-parking-dashboard-token";
// Không nhúng token vào mã nguồn: truy cập nội bộ dùng cookie HttpOnly,
// truy cập từ xa phải nhập token (hoặc mở link kèm ?token=).
const DEFAULT_DASHBOARD_TOKEN = "";
const LOCAL_HOSTNAMES = ["localhost", "127.0.0.1", "::1"];
let ws = null;
let deviceConnected = false;
const readerHealth = { entry: null, exit: null };
let dashboardToken = DEFAULT_DASHBOARD_TOKEN;
let reconnectTimer = null;
let reconnectAttempt = 0;
let authRejected = false;
let sessionRefreshAttempted = false;
let allSessions = [];
let totalSlots = 4;
let backendAvailable = null; // Số chỗ Backend còn nhận xe (đã trừ phiên chưa được IR ô đỗ xác nhận)
let reconcileSessions = [];
let hasLoadedLogs = false;
let sessionViewMode = "all";
let audioCtx = null;
let alarmOscillator = null;
let fireAlertActive = false;
let mismatchAlertActive = false;
const pendingCommands = new Map();
const pendingReviews = new Map();
let activeReviewId = null;
let reviewCountdownTimer = null;
let activeRfidEnrollRequestId = null;
let rfidEnrollTimer = null;
let rfidEnrollSecondsLeft = 0;
let capturedRfidDuplicate = false;
// Mỗi camera có một kết nối MJPEG, bộ hẹn giờ và trạng thái hiển thị riêng.
const cameraStreams = {
  entry: { online: true, ready: false, active: false, attempt: 0, generation: 0, retryTimer: null, frameTimer: null },
  exit: { online: true, ready: false, active: false, attempt: 0, generation: 0, retryTimer: null, frameTimer: null }
};

// Khởi chạy khi tài liệu nạp xong
document.addEventListener("DOMContentLoaded", () => {
  initClock();
  bindControls();
  initNavigation();
  dashboardToken = loadInitialToken();
  const isLocal = LOCAL_HOSTNAMES.includes(window.location.hostname);
  if (!dashboardToken && !isLocal) {
    promptForToken();
    return;
  }
  startDashboard(isLocal);
});

// Truy cập từ xa: đổi token lấy cookie phiên trước để dữ liệu và camera được cấp quyền.
async function startDashboard(isLocal) {
  if (!isLocal && dashboardToken && typeof fetch === "function") {
    try {
      const res = await fetch("/api/remote-session", {
        method: "POST", headers: { "X-Token": dashboardToken }, credentials: "same-origin",
      });
      if (res.status === 401) {
        sessionStorage.removeItem(TOKEN_STORAGE_KEY);
        promptForToken("Mã truy cập không đúng hoặc đã hết hạn. Vui lòng nhập lại.");
        return;
      }
    } catch (error) {
      console.error("Không tạo được phiên từ xa:", error);
    }
  }
  initCameraStreams();
  connectWebSocket();
  fetchLogs();
  loadVehicles();
  loadConfig();
  fetchStats();
  loadReconcile();
  setInterval(fetchStats, 60000);
}

function initNavigation() {
  const toggle = document.getElementById("nav-toggle");
  const overlay = document.getElementById("nav-overlay");
  const closeDrawer = () => {
    document.body?.classList.remove("sidebar-open");
    if (toggle) toggle.setAttribute("aria-expanded", "false");
  };
  if (toggle) toggle.addEventListener("click", () => {
    const opened = document.body?.classList.toggle("sidebar-open") ?? false;
    toggle.setAttribute("aria-expanded", String(opened));
  });
  if (overlay) overlay.addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && document.body?.classList.contains("sidebar-open")) {
      closeDrawer();
      toggle?.focus();
    }
  });
  document.querySelectorAll("[data-nav]").forEach((link) => {
    link.addEventListener("click", () => {
      navigateToSection(link.dataset.nav);
      closeDrawer();
    });
  });
}

function setActiveNavigation(section) {
  document.querySelectorAll(".sidebar-nav [data-nav]").forEach((link) => {
    const active = link.dataset.nav === section;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
}

function navigateToSection(section) {
  if (section === "parked" || section === "sessions") {
    sessionViewMode = section === "parked" ? "parked" : "all";
    switchTab("sessions");
    filterLogs();
  } else if (section === "residents") {
    switchTab("residents");
  } else if (section === "reconcile") {
    loadReconcile();
  }
  setActiveNavigation(section);
}

function bindControls() {
  document.getElementById("fire-reset-button").addEventListener("click", resetFireAlert);
  document.getElementById("mismatch-close-button").addEventListener("click", hideMismatchModal);
  const mismatchModalClose = document.getElementById("mismatch-modal-close");
  if (mismatchModalClose) mismatchModalClose.addEventListener("click", hideMismatchModal);
  const mismatchModalConfirm = document.getElementById("mismatch-modal-confirm");
  if (mismatchModalConfirm) mismatchModalConfirm.addEventListener("click", hideMismatchModal);
  document.getElementById("image-modal-close-button").addEventListener("click", closeImageModal);
  document.querySelectorAll(".manual-gate-button").forEach((button) => {
    button.addEventListener("click", () => controlGate(button.dataset.gate, button.dataset.command));
  });
  document.querySelectorAll(".light-control-button").forEach((button) => {
    button.addEventListener("click", () => controlLight(button.dataset.lightMode));
  });
  document.getElementById("review-approve").addEventListener("click", () => submitReviewDecision(true));
  document.getElementById("review-reject").addEventListener("click", () => submitReviewDecision(false));
  const resetLotBtn = document.getElementById("btn-reset-lot");
  if (resetLotBtn) resetLotBtn.addEventListener("click", resetLot);
  const resetCamBtn = document.getElementById("btn-reset-cam");
  if (resetCamBtn) resetCamBtn.addEventListener("click", resetCameras);
  document.getElementById("system-restart")?.addEventListener("click", restartSystem);
  bindStorageControls();
  const importInput = document.getElementById("import-xlsx-input");
  document.getElementById("btn-import-xlsx")?.addEventListener("click", () => importInput?.click());
  importInput?.addEventListener("change", () => {
    const file = importInput.files && importInput.files[0];
    importInput.value = "";
    if (file) importExcel(file);
  });
  const resetRegistrationBtn = document.getElementById("btn-reset-registration-data");
  if (resetRegistrationBtn) resetRegistrationBtn.addEventListener("click", resetRegistrationData);
  const openAddCardBtn = document.getElementById("btn-open-add-card");
  if (openAddCardBtn) openAddCardBtn.addEventListener("click", openAddCardModal);
  const closeAddCardBtn = document.getElementById("add-card-modal-close");
  if (closeAddCardBtn) closeAddCardBtn.addEventListener("click", closeAddCardModal);
  const cancelAddCardBtn = document.getElementById("add-card-cancel");
  if (cancelAddCardBtn) cancelAddCardBtn.addEventListener("click", closeAddCardModal);
  const scanRfidBtn = document.getElementById("add-card-scan-rfid");
  if (scanRfidBtn) scanRfidBtn.addEventListener("click", startRfidEnrollment);
  const addCardForm = document.getElementById("add-card-form");
  if (addCardForm) addCardForm.addEventListener("submit", submitAddCardForm);

  // Sự kiện chuyển Tab & Quản lý Cư dân
  const tabSessionsBtn = document.getElementById("btn-tab-sessions");
  const tabResidentsBtn = document.getElementById("btn-tab-residents");
  if (tabSessionsBtn) tabSessionsBtn.addEventListener("click", () => navigateToSection("sessions"));
  if (tabResidentsBtn) tabResidentsBtn.addEventListener("click", () => navigateToSection("residents"));

  const tabAddResidentBtn = document.getElementById("btn-tab-add-resident");
  if (tabAddResidentBtn) tabAddResidentBtn.addEventListener("click", openAddCardModal);

  const reloadResidentsBtn = document.getElementById("btn-reload-residents");
  if (reloadResidentsBtn) reloadResidentsBtn.addEventListener("click", loadVehicles);

  const editResidentCloseBtn = document.getElementById("edit-resident-modal-close");
  if (editResidentCloseBtn) editResidentCloseBtn.addEventListener("click", closeEditResidentModal);

  const editResidentCancelBtn = document.getElementById("edit-resident-cancel");
  if (editResidentCancelBtn) editResidentCancelBtn.addEventListener("click", closeEditResidentModal);

  const editResidentForm = document.getElementById("edit-resident-form");
  if (editResidentForm) editResidentForm.addEventListener("submit", submitEditResidentForm);

  const tariffOpenBtn = document.getElementById("tariff-open");
  if (tariffOpenBtn) tariffOpenBtn.addEventListener("click", openTariffModal);
  const sidebarTariffBtn = document.getElementById("sidebar-tariff-btn");
  if (sidebarTariffBtn) sidebarTariffBtn.addEventListener("click", openTariffModal);
  const tariffCancelBtn = document.getElementById("tariff-cancel");
  if (tariffCancelBtn) tariffCancelBtn.addEventListener("click", closeTariffModal);
  const tariffCloseBtn = document.getElementById("tariff-modal-close");
  if (tariffCloseBtn) tariffCloseBtn.addEventListener("click", closeTariffModal);
  const tariffModal = document.getElementById("tariff-modal");
  if (tariffModal) {
    tariffModal.addEventListener("click", (e) => {
      if (e.target === tariffModal) closeTariffModal();
    });
  }
  const tariffSaveBtn = document.getElementById("tariff-save");
  if (tariffSaveBtn) tariffSaveBtn.addEventListener("click", submitTariff);
  for (const unit of Object.keys(tariffUnits)) {
    document.getElementById(`tariff-${unit}`)?.addEventListener("click", () => {
      document.getElementById("tariff-price").value = tariffPresets[unit];
      updateTariffExample();
    });
  }
  document.getElementById("tariff-price")?.addEventListener("input", updateTariffExample);
  const reloadReconcileBtn = document.getElementById("btn-reload-reconcile");
  if (reloadReconcileBtn) reloadReconcileBtn.addEventListener("click", loadReconcile);
}

function openAddCardModal() {
  resetAddCardFormState();
  document.getElementById("add-card-modal").classList.remove("hidden");
  document.getElementById("add-card-owner").focus();
}

function closeAddCardModal() {
  cancelActiveRfidEnrollment();
  document.getElementById("add-card-modal").classList.add("hidden");
  resetAddCardFormState();
}

function setRfidEnrollStatus(message, kind = "idle") {
  const element = document.getElementById("add-card-rfid-status");
  if (!element) return;
  element.textContent = message;
  const classes = {
    idle: "mt-2 rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs text-slate-400",
    pending: "mt-2 rounded-lg border border-cyan-500/40 bg-cyan-950/30 px-3 py-2 text-xs text-cyan-200",
    success: "mt-2 rounded-lg border border-emerald-500/40 bg-emerald-950/30 px-3 py-2 text-xs text-emerald-200",
    error: "mt-2 rounded-lg border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-xs text-rose-200"
  };
  element.className = classes[kind] || classes.idle;
}

function clearRfidEnrollTimer() {
  if (rfidEnrollTimer) clearInterval(rfidEnrollTimer);
  rfidEnrollTimer = null;
  rfidEnrollSecondsLeft = 0;
}

function setRfidScanButtonWaiting(waiting) {
  const button = document.getElementById("add-card-scan-rfid");
  if (!button) return;
  button.disabled = waiting;
  button.classList.toggle("opacity-60", waiting);
  button.classList.toggle("cursor-wait", waiting);
  button.innerHTML = waiting
    ? '<i class="fa-solid fa-spinner fa-spin mr-1"></i>Đang chờ thẻ...'
    : '<i class="fa-solid fa-wifi mr-1"></i>Quét thẻ RFID';
}

function resetAddCardFormState() {
  const form = document.getElementById("add-card-form");
  if (form) form.reset();
  activeRfidEnrollRequestId = null;
  capturedRfidDuplicate = false;
  clearRfidEnrollTimer();
  setRfidScanButtonWaiting(false);
  const saveButton = document.getElementById("add-card-save");
  if (saveButton) saveButton.disabled = true;
  setRfidEnrollStatus("Bấm “Quét thẻ RFID”, sau đó đưa thẻ lại gần một trong hai đầu đọc.");
}

function cancelActiveRfidEnrollment() {
  if (!activeRfidEnrollRequestId) return;
  const requestId = activeRfidEnrollRequestId;
  activeRfidEnrollRequestId = null;
  clearRfidEnrollTimer();
  setRfidScanButtonWaiting(false);
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ v: 1, type: "RFID_ENROLL_CANCEL", request_id: requestId }));
  }
}

function startRfidEnrollment() {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    showToast("Backend đang offline, chưa thể quét thẻ RFID", "error");
    return;
  }
  cancelActiveRfidEnrollment();
  const requestId = createCommandId("rfid-enroll");
  activeRfidEnrollRequestId = requestId;
  capturedRfidDuplicate = false;
  document.getElementById("add-card-uid").value = "";
  document.getElementById("add-card-save").disabled = true;
  setRfidScanButtonWaiting(true);
  setRfidEnrollStatus("Đang mở phiên quét RFID...", "pending");
  if (!sendWebSocketMessage({ type: "RFID_ENROLL_START", request_id: requestId })) {
    activeRfidEnrollRequestId = null;
    setRfidScanButtonWaiting(false);
    setRfidEnrollStatus("Không thể bắt đầu quét RFID vì Backend đang offline.", "error");
  }
}

function startRfidEnrollCountdown(timeoutSeconds) {
  clearRfidEnrollTimer();
  rfidEnrollSecondsLeft = Math.max(1, Number(timeoutSeconds) || 15);
  const render = () => {
    setRfidEnrollStatus(`Đưa thẻ lại gần đầu đọc RC522... còn ${rfidEnrollSecondsLeft}s`, "pending");
  };
  render();
  rfidEnrollTimer = setInterval(() => {
    rfidEnrollSecondsLeft -= 1;
    if (rfidEnrollSecondsLeft <= 0) {
      clearRfidEnrollTimer();
      return;
    }
    render();
  }, 1000);
}

function handleRfidEnrollStatus(msg) {
  if (!activeRfidEnrollRequestId || msg.request_id !== activeRfidEnrollRequestId) return;
  if (msg.status === "ACTIVE") {
    startRfidEnrollCountdown(msg.timeout_s);
    return;
  }

  activeRfidEnrollRequestId = null;
  clearRfidEnrollTimer();
  setRfidScanButtonWaiting(false);
  document.getElementById("add-card-save").disabled = true;
  if (msg.status === "TIMEOUT") {
    setRfidEnrollStatus("Hết thời gian chờ. Bấm “Quét thẻ RFID” để thử lại.", "error");
  } else if (msg.status === "REPLACED") {
    setRfidEnrollStatus("Phiên quét này đã được thay bằng một phiên quét khác.", "error");
  } else if (msg.status === "CANCELED") {
    setRfidEnrollStatus("Đã hủy quét RFID.", "idle");
  }
}

function handleRfidEnrollCaptured(msg) {
  if (!activeRfidEnrollRequestId || msg.request_id !== activeRfidEnrollRequestId) return;
  activeRfidEnrollRequestId = null;
  clearRfidEnrollTimer();
  setRfidScanButtonWaiting(false);
  const uid = String(msg.uid || "").trim().toUpperCase();
  document.getElementById("add-card-uid").value = uid;
  capturedRfidDuplicate = Boolean(msg.already_registered);
  const saveButton = document.getElementById("add-card-save");
  saveButton.disabled = !uid || capturedRfidDuplicate;
  const gateName = msg.gate === "EXIT" ? "cổng ra" : "cổng vào";
  if (capturedRfidDuplicate) {
    setRfidEnrollStatus(`UID ${uid} đã được đăng ký. Hãy quét thẻ khác.`, "error");
    showToast(`Thẻ UID ${uid} đã tồn tại trong hệ thống`, "error");
  } else {
    setRfidEnrollStatus(`Đã đọc UID ${uid} tại ${gateName}. Có thể lưu thẻ.`, "success");
  }
}

function handleRfidEnrollDisconnected() {
  if (!activeRfidEnrollRequestId) return;
  activeRfidEnrollRequestId = null;
  clearRfidEnrollTimer();
  setRfidScanButtonWaiting(false);
  const saveButton = document.getElementById("add-card-save");
  if (saveButton) saveButton.disabled = true;
  setRfidEnrollStatus("Mất kết nối Backend. Kết nối lại rồi quét thẻ lại.", "error");
}

async function submitAddCardForm(event) {
  event.preventDefault();
  const uid = document.getElementById("add-card-uid").value.trim().toUpperCase();
  const plate = document.getElementById("add-card-plate").value.trim().toUpperCase();
  const owner = document.getElementById("add-card-owner").value.trim();

  if (!owner || !plate) {
    showToast("Vui lòng nhập tên và biển số xe", "error");
    return;
  }
  if (!uid) {
    showToast("Hãy bấm “Quét thẻ RFID” và quét thẻ trước khi lưu", "error");
    return;
  }
  if (capturedRfidDuplicate) {
    showToast(`Thẻ UID ${uid} đã tồn tại trong hệ thống`, "error");
    return;
  }

  try {
    const res = await fetch("/api/vehicles", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Token": dashboardToken
      },
      body: JSON.stringify({
        rfid_uid: uid,
        license_plate: plate,
        owner_name: owner,
        is_resident: true,
        enabled: true
      })
    });

    if (res.status === 201) {
      showToast(`Đã thêm thẻ ${uid} (${plate}) thành công!`, "success");
      closeAddCardModal();
      loadVehicles();
    } else if (res.status === 409) {
      showToast(`Thẻ UID ${uid} đã tồn tại trong hệ thống!`, "error");
    } else {
      const err = await res.json().catch(() => ({}));
      showToast(`Lỗi thêm thẻ: ${err.detail || res.statusText}`, "error");
    }
  } catch (err) {
    showToast(`Lỗi kết nối: ${err.message}`, "error");
  }
}

async function resetLot() {
  if (!confirm("Đặt lại bãi xe?\n\nMọi phiên đang gửi sẽ bị đóng cưỡng bức (không tính phí) và hai barrier được lệnh hạ xuống. Trạng thái ô đỗ vẫn lấy từ cảm biến IR thực tế.")) {
    return;
  }
  showToast("Đang thực hiện reset bãi xe...", "pending");
  try {
    const res = await fetch("/api/reset-lot", {
      method: "POST",
      headers: { "X-Token": dashboardToken }
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    showToast(data.message || "Đã reset bãi xe thành công!", "success");
    closeReviewModal();
    fetchLogs();
    fetchStats();
  } catch (err) {
    console.error("Loi reset lot:", err);
    showToast("Không thể reset bãi xe: " + err.message, "error");
  }
}

async function resetCameras() {
  showToast("Đang làm mới camera...", "pending");
  try {
    const res = await fetch("/api/reset-cameras", {
      method: "POST",
      headers: { "X-Token": dashboardToken }
    });
    if (res.ok) {
      ["entry", "exit"].forEach(prefix => startCameraStream(prefix));
      showToast("Đã làm mới luồng video camera thành công!", "success");
    } else {
      throw new Error(`HTTP ${res.status}`);
    }
  } catch (err) {
    console.warn("Loi goi API reset-cameras:", err);
    showToast(`Không thể làm mới camera: ${err.message}`, "error");
  }
}

async function resetRegistrationData() {
  const confirmation = prompt(
    "Thao tác này sẽ xóa toàn bộ thẻ, phiên gửi xe, ảnh giao dịch và whitelist ESP32.\nTrước khi xóa, hệ thống lưu toàn bộ vào một file lưu trữ đối soát (xem ở Kho lưu trữ).\nNhập XOA THE để tiếp tục:"
  );
  if (confirmation !== "XOA THE") {
    showToast("Đã hủy xóa dữ liệu thẻ.", "info");
    return;
  }
  if (!confirm("Xác nhận lần cuối: dữ liệu thẻ và phiên gửi xe sẽ không thể khôi phục?")) {
    return;
  }

  showToast("Đang xóa dữ liệu đăng ký và đồng bộ ESP32...", "pending");
  try {
    const res = await fetch("/api/reset-registration-data", {
      method: "POST",
      headers: { "X-Token": dashboardToken }
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    allSessions = [];
    renderLogsTable(allSessions);
    closeReviewModal();
    const deviceNote = data.device_reset_sent ? "ESP32 đã nhận lệnh reset." : "ESP32 đang offline; whitelist sẽ rỗng khi kết nối lại.";
    showToast(`${data.message} ${deviceNote}`, "success");
  } catch (err) {
    console.error("Loi reset registration data:", err);
    showToast("Không thể xóa dữ liệu thẻ: " + err.message, "error");
  }
}

// ==============================================================================
// XUẤT / NHẬP EXCEL VÀ KHỞI ĐỘNG LẠI THIẾT BỊ
// ==============================================================================
function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

// Tải file từ API có token (Excel, CSV, file lưu trữ). App desktop dùng hộp thoại "Lưu thành".
async function downloadFile(url, fallbackName, label) {
  showToast(`Đang tạo ${label}...`, "pending");
  try {
    const res = await fetch(url, {
      headers: { "X-Token": dashboardToken }, credentials: "same-origin"
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${res.status}`);
    }
    const blob = await res.blob();
    const match = /filename="?([^";]+)"?/.exec(res.headers.get("Content-Disposition") || "");
    const filename = match ? match[1].trim() : fallbackName;
    const api = window.pywebview && window.pywebview.api;
    if (api && api.save_file) {
      const result = await api.save_file(filename, await blobToBase64(blob));
      if (result.canceled) return showToast(`Đã hủy lưu ${label}.`, "info");
      if (result.error) throw new Error(result.error);
      return showToast(`Đã lưu ${label}: ${result.path}`, "success");
    }
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    showToast(`Đã xuất file ${filename}`, "success");
  } catch (err) {
    console.error("Loi tai file:", err);
    showToast(`Không xuất được ${label}: ${err.message}`, "error");
  }
}

// ==============================================================================
// XUẤT DỮ LIỆU, KHO LƯU TRỮ ĐỐI SOÁT, CẢNH BÁO LƯU TRỮ
// ==============================================================================
const STORAGE_ALERT_TITLES = {
  DISK_LOW: "Ổ đĩa sắp đầy",
  ARCHIVE_FAILED: "Không tạo được file lưu trữ",
  ARCHIVE_SKIPPED: "Đã xóa ảnh khi chưa lưu trữ được",
  ARCHIVE_NO_IMAGES: "File lưu trữ không kèm ảnh",
  ARCHIVE_TAMPERED: "Phát hiện file lưu trữ bị sửa"
};
let storageAlerts = {};
let archiveVerifyItems = {};

function bindStorageControls() {
  bindHistoryPurge();
  document.getElementById("btn-open-export")?.addEventListener("click", openExportModal);
  document.getElementById("export-modal-close")?.addEventListener("click", () => toggleModal("export-modal", false));
  document.querySelectorAll(".st-chip").forEach((chip) => {
    chip.addEventListener("click", () => setExportRange(chip.dataset.range));
  });
  document.getElementById("export-xlsx")?.addEventListener("click", () => saveExport("xlsx", "file Excel"));
  document.getElementById("export-sessions-csv")?.addEventListener("click", () =>
    saveExport("sessions_csv", "CSV lịch sử vào/ra"));
  document.getElementById("export-events-csv")?.addEventListener("click", () => {
    const severity = document.getElementById("export-severity")?.value || "";
    saveExport("events_csv", "CSV nhật ký hệ thống", severity ? { severity } : {});
  });
  document.getElementById("export-open-dir")?.addEventListener("click", openExportDir);
  document.getElementById("btn-open-archive")?.addEventListener("click", openArchiveModal);
  document.getElementById("storage-alert-open")?.addEventListener("click", openArchiveModal);
  document.getElementById("archive-modal-close")?.addEventListener("click", () => toggleModal("archive-modal", false));
  document.getElementById("archive-refresh")?.addEventListener("click", loadArchives);
  document.getElementById("archive-verify")?.addEventListener("click", verifyArchives);
  ["export-modal", "archive-modal"].forEach((id) => {
    const modal = document.getElementById(id);
    modal?.addEventListener("click", (event) => { if (event.target === modal) toggleModal(id, false); });
  });
}

function bindHistoryPurge() {
  const el = (id) => document.getElementById(id);
  const dialog = el("purge-modal");
  const from = el("purge-from");
  const to = el("purge-to");
  const inactive = el("purge-include-inactive");
  const preview = el("purge-preview");
  const confirm = el("purge-confirm");
  const cancel = el("purge-cancel");
  const download = el("purge-download");
  let token = null;
  let saved = null;
  let busy = false;

  function show(id, visible) {
    el(id).classList.toggle("hidden", !visible);
  }
  inactive.addEventListener("change", () => show("purge-scope-note", inactive.checked));

  function setBusy(value) {
    busy = value;
    for (const control of [from, to, inactive, preview, confirm, cancel]) control.disabled = value;
  }

  function selectRange() {
    token = null;
    saved = null;
    show("purge-filters", true);
    show("purge-preview", true);
    show("purge-confirm", false);
    show("purge-download", false);
    show("purge-location", false);
    show("purge-counts", false);
    cancel.textContent = "Hủy";
  }

  async function request(action, body) {
    const response = await fetch(`/api/sessions/purge/${action}`, {
      method: "POST", credentials: "same-origin",
      headers: { "X-Token": dashboardToken, "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(data.detail || `HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  el("btn-purge-history").addEventListener("click", () => {
    from.value = "";
    to.value = "";
    inactive.checked = false;
    show("purge-scope-note", false);
    selectRange();
    setText("purge-status", "");
    dialog.showModal();
  });
  dialog.addEventListener("cancel", (event) => {
    if (busy) event.preventDefault();
    else token = null;
  });
  cancel.addEventListener("click", () => {
    if (busy) return;
    token = null;
    dialog.close();
  });
  preview.addEventListener("click", async () => {
    if (busy || token || saved) return;
    if (from.validity?.badInput || to.validity?.badInput) {
      setText("purge-status", "Hãy nhập đầy đủ ngày, tháng và năm hoặc xóa trống ô ngày.");
      return;
    }
    const filters = {};
    if (from.value) filters.date_from = from.value;
    if (to.value) filters.date_to = to.value;
    if (inactive.checked) filters.include_inactive = true;
    if (from.value && to.value && from.value > to.value) {
      setText("purge-status", "Ngày bắt đầu phải trước hoặc bằng ngày kết thúc.");
      return;
    }
    setBusy(true);
    setText("purge-status", "Đang đếm các phiên đã chọn…");
    try {
      const data = await request("preview", filters);
      if (!data.count) {
        setText("purge-status", "Không có phiên phù hợp trong khoảng đã chọn.");
        return;
      }
      const { EXITED, CANCELED, FORCE_CLOSED } = data.counts || {};
      if (![EXITED, CANCELED, FORCE_CLOSED].every(n => Number.isSafeInteger(n) && n >= 0)
          || EXITED + CANCELED + FORCE_CLOSED !== data.count || !data.token
          || (!inactive.checked && (CANCELED || FORCE_CLOSED))) {
        throw new Error("Số phiên theo trạng thái không khớp với lựa chọn.");
      }
      token = data.token;
      const day = (value) => value.split("-").reverse().join("/");
      const range = [
        from.value && `từ ngày ${day(from.value)}`,
        to.value && `đến hết ngày ${day(to.value)}`
      ].filter(Boolean).join(" ") || "trong toàn bộ lịch sử";
      setText("purge-status", `Xóa ${data.count} phiên ${range}? Hệ thống sẽ lưu Excel thành công trước khi xóa.`);
      setText("purge-count-exited", String(EXITED));
      setText("purge-count-canceled", String(CANCELED));
      setText("purge-count-force-closed", String(FORCE_CLOSED));
      show("purge-counts", true);
      setText("purge-path", data.folder);
      setText("purge-path-label", "Thư mục lưu Excel");
      show("purge-filters", false);
      show("purge-preview", false);
      show("purge-location", true);
      show("purge-confirm", true);
    } catch (error) {
      setText("purge-status", `Không tải được bản xem trước. ${error.message}`);
    } finally {
      setBusy(false);
      if (token) cancel.focus();
    }
  });
  confirm.addEventListener("click", async () => {
    if (busy || !token) return;
    setBusy(true);
    setText("purge-status", "Đang xuất Excel và xóa các phiên đã chọn…");
    try {
      saved = await request("confirm", { token });
      token = null;
      setText("purge-status", `Đã lưu Excel và xóa ${saved.count} phiên.`);
      setText("purge-path-label", "File Excel đã lưu");
      setText("purge-path", saved.path);
      show("purge-confirm", false);
      show("purge-download", true);
      cancel.textContent = "Đóng";
      await fetchLogs();
    } catch (error) {
      if (error.status === 409) {
        selectRange();
        setText("purge-status", error.message);
      } else {
        setText("purge-status", `${error.message} Bạn có thể thử lại với cùng danh sách phiên đã xác nhận.`);
      }
    } finally {
      setBusy(false);
      cancel.focus();
    }
  });
  download.addEventListener("click", () => {
    if (saved) downloadFile(saved.download_url, saved.download_url.split("/").pop(), "Excel lịch sử gửi xe");
  });
}

function toggleModal(id, show) {
  document.getElementById(id)?.classList.toggle("hidden", !show);
}

function isoDay(date) {
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 10);
}

function setExportRange(range) {
  const fromInput = document.getElementById("export-from");
  const toInput = document.getElementById("export-to");
  if (!fromInput || !toInput) return;
  if (range === "all") {
    fromInput.value = "";
    toInput.value = "";
    return;
  }
  const today = new Date();
  const days = range === "today" ? 0 : Number(range) - 1;
  const start = new Date(today.getTime() - days * 86400000);
  fromInput.value = isoDay(start);
  toInput.value = isoDay(today);
}

// Xuất dữ liệu: Backend lưu file vào EXPORT_DIR (mặc định data/exports/YYYY-MM) rồi trả đường dẫn.
async function saveExport(kind, label, extra = {}) {
  const body = { kind, ...extra };
  const from = document.getElementById("export-from")?.value;
  const to = document.getElementById("export-to")?.value;
  if (from) body.from = from;
  if (to) body.to = to;
  showToast(`Đang tạo ${label}...`, "pending");
  try {
    const res = await fetch("/api/exports", {
      method: "POST",
      headers: { "X-Token": dashboardToken, "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body)
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    setText("export-dir", data.folder);
    showToast(`Đã lưu ${label}: ${data.path}`, "success");
    if (document.getElementById("export-also-download")?.checked) {
      await downloadFile(data.download_url, data.file.split("/").pop(), label);
    }
  } catch (err) {
    console.error("Loi xuat du lieu:", err);
    showToast(`Không xuất được ${label}: ${err.message}`, "error");
  }
}

async function openExportDir() {
  const api = window.pywebview && window.pywebview.api;
  if (!api || !api.open_export_dir) return;
  const result = await api.open_export_dir();
  if (result.error) showToast(result.error, "error");
}

async function openExportModal() {
  toggleModal("export-modal", true);
  // Nút "Mở thư mục" chỉ có trong app desktop (trình duyệt không được mở thư mục trên máy).
  document.getElementById("export-open-dir")?.classList.toggle("hidden", !window.pywebview?.api?.open_export_dir);
  try {
    const res = await fetch("/api/archives", {
      headers: { "X-Token": dashboardToken }, credentials: "same-origin"
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    setText("export-dir", data.storage?.export_dir || "—");
  } catch (err) {
    console.error("Loi tai thu muc xuat:", err);
    setText("export-dir", "Không đọc được cấu hình thư mục");
  }
}

function openArchiveModal() {
  toggleModal("archive-modal", true);
  loadArchives();
}

function formatBytes(size) {
  if (!Number.isFinite(size)) return "—";
  if (size >= 1024 * 1024) {
    return `${(size / (1024 * 1024)).toLocaleString("vi-VN", { maximumFractionDigits: 2 })} MB`;
  }
  return `${Math.max(1, Math.round(size / 1024)).toLocaleString("vi-VN")} KB`;
}

// Giờ Việt Nam dạng dd/mm/yyyy HH:MM:SS, cùng kiểu với nhãn thời gian do Backend trả về.
function formatVnDateTime(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso);
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Ho_Chi_Minh", day: "2-digit", month: "2-digit", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
  }).formatToParts(date).map((part) => [part.type, part.value]));
  return `${parts.day}/${parts.month}/${parts.year} ${parts.hour}:${parts.minute}:${parts.second}`;
}

function setText(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

async function loadArchives() {
  try {
    const res = await fetch("/api/archives", {
      headers: { "X-Token": dashboardToken }, credentials: "same-origin"
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    renderArchiveInfo(data);
    renderArchiveRows(data.records || []);
  } catch (err) {
    console.error("Loi tai kho luu tru:", err);
    showToast("Không tải được kho lưu trữ: " + err.message, "error");
  }
}

function renderArchiveInfo(data) {
  const storage = data.storage || {};
  setText("archive-dir", `${data.archive_dir}${data.archive_dir_available ? "" : " (chưa tồn tại / chưa cắm USB)"}`);
  setText("archive-disk", storage.disk_free_mb == null
    ? "Chưa đo"
    : `${Math.round(Number(storage.disk_free_mb)).toLocaleString("vi-VN")} MB (ngưỡng ${Number(storage.min_free_disk_mb).toLocaleString("vi-VN")} MB)`);
  const last = storage.last_cleanup;
  setText("archive-last-cleanup", last
    ? `${formatVnDateTime(last.time)}: xóa ${last.deleted || 0} ảnh${last.archive ? `, lưu trữ số ${last.archive.seq}` : ""}${last.archive_error ? " (lỗi lưu trữ, chưa xóa)" : ""}`
    : "Chưa chạy");
  const verify = data.last_verify;
  setText("archive-last-verify", verify
    ? `${verify.checked_label}: ${verify.ok ? "nguyên vẹn" : `${verify.bad_count} file có vấn đề`}`
    : "Chưa kiểm tra");
  const warnings = [];
  if (data.same_drive_as_images) {
    warnings.push("Thư mục lưu trữ đang nằm cùng ổ đĩa với ảnh: xóa ảnh sẽ không giải phóng được chỗ và hỏng ổ là mất cả hai. Nên đặt ARCHIVE_DIR sang ổ khác hoặc USB trong backend/.env.");
  }
  if (!data.include_images) warnings.push("Đang tắt lưu ảnh vào file lưu trữ (ARCHIVE_INCLUDE_IMAGES=false): chỉ giữ mã băm của ảnh.");
  const box = document.getElementById("archive-warning");
  if (box) {
    box.textContent = warnings.join(" ");
    box.classList.toggle("hidden", warnings.length === 0);
  }
  renderStorageAlerts(storage.alerts || {});
}

function renderArchiveRows(records) {
  const tbody = document.getElementById("archive-rows");
  if (!tbody) return;
  tbody.replaceChildren();
  if (!records.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 8;
    cell.className = "st-empty";
    cell.textContent = "Chưa có file lưu trữ nào. File đầu tiên được tạo khi hệ thống dọn ảnh quá hạn hoặc khi xóa dữ liệu thẻ.";
    row.appendChild(cell);
    tbody.appendChild(row);
    return;
  }
  records.forEach((record) => {
    const row = document.createElement("tr");
    const values = [
      `#${record.seq}`,
      record.created_label || record.created_at,
      record.reason_label || record.reason,
      String(record.session_count),
      String(record.image_count),
      formatBytes(record.size_bytes)
    ];
    values.forEach((value) => {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.appendChild(cell);
    });
    const statusCell = document.createElement("td");
    const verified = archiveVerifyItems[record.seq];
    const badge = document.createElement("span");
    badge.className = `st-badge ${verified ? (verified.ok ? "ok" : "bad") : "unknown"}`;
    badge.textContent = verified ? (verified.ok ? "Nguyên vẹn" : "Có vấn đề") : "Chưa kiểm tra";
    statusCell.appendChild(badge);
    if (verified && !verified.ok) {
      const list = document.createElement("ul");
      list.className = "st-problems";
      verified.problems.forEach((problem) => {
        const item = document.createElement("li");
        item.textContent = problem;
        list.appendChild(item);
      });
      statusCell.appendChild(list);
    }
    row.appendChild(statusCell);
    const actionCell = document.createElement("td");
    const download = document.createElement("button");
    download.type = "button";
    download.className = "st-secondary";
    download.textContent = "Tải về";
    download.addEventListener("click", () =>
      downloadFile(`/api/archives/${record.seq}/download`, record.file_name, `file lưu trữ số ${record.seq}`));
    actionCell.appendChild(download);
    row.appendChild(actionCell);
    tbody.appendChild(row);
  });
}

async function verifyArchives() {
  const button = document.getElementById("archive-verify");
  if (button) button.disabled = true;
  const box = document.getElementById("archive-verify-result");
  try {
    const res = await fetch("/api/archives/verify", {
      method: "POST", headers: { "X-Token": dashboardToken }, credentials: "same-origin"
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    archiveVerifyItems = {};
    (data.items || []).forEach((item) => { archiveVerifyItems[item.seq] = item; });
    if (box) {
      box.replaceChildren();
      box.className = `st-result ${data.ok ? "ok" : "bad"}`;
      const title = document.createElement("div");
      title.textContent = data.ok
        ? `Đã kiểm tra ${data.count} file lưu trữ: tất cả nguyên vẹn, chuỗi mã băm liền mạch.`
        : `Phát hiện vấn đề: ${data.bad_count} file không hợp lệ${data.problems.length ? `, ${data.problems.length} lỗi chung` : ""}.`;
      box.appendChild(title);
      if (data.problems.length) {
        const list = document.createElement("ul");
        data.problems.forEach((problem) => {
          const item = document.createElement("li");
          item.textContent = problem;
          list.appendChild(item);
        });
        box.appendChild(list);
      }
    }
    await loadArchives();
  } catch (err) {
    console.error("Loi kiem tra luu tru:", err);
    showToast("Không kiểm tra được kho lưu trữ: " + err.message, "error");
  } finally {
    if (button) button.disabled = false;
  }
}

function renderStorageAlerts(alerts) {
  storageAlerts = { ...(alerts || {}) };
  const banner = document.getElementById("storage-alert");
  if (!banner) return;
  const codes = Object.keys(storageAlerts);
  if (!codes.length) {
    banner.classList.add("hidden");
    return;
  }
  const order = ["DISK_LOW", "ARCHIVE_SKIPPED", "ARCHIVE_FAILED", "ARCHIVE_TAMPERED", "ARCHIVE_NO_IMAGES"];
  const rank = (code) => (order.includes(code) ? order.indexOf(code) : order.length);
  codes.sort((first, second) => rank(first) - rank(second));
  const top = storageAlerts[codes[0]];
  banner.classList.remove("hidden");
  banner.classList.toggle("st-alert-warn", top.severity !== "CRITICAL");
  setText("storage-alert-title", STORAGE_ALERT_TITLES[codes[0]] || codes[0]);
  setText("storage-alert-text", codes.length > 1 ? `${top.message} (+${codes.length - 1} cảnh báo khác)` : top.message);
}

function handleSystemEvent(msg) {
  const kind = msg.severity === "CRITICAL" ? "error" : msg.severity === "WARN" ? "info" : "success";
  showToast(`${msg.label || msg.code || "Hệ thống"}: ${msg.message}`, kind);
  if (msg.code && STORAGE_ALERT_TITLES[msg.code]) {
    renderStorageAlerts({ ...storageAlerts, [msg.code]: { severity: msg.severity, message: msg.message } });
  }
}

async function importExcel(file) {
  if (!confirm(`Nhập danh sách thẻ/cư dân từ "${file.name}"?\n\nThẻ có UID đã tồn tại sẽ được CẬP NHẬT, thẻ mới sẽ được THÊM. Thẻ không có trong file giữ nguyên. Nếu file có lỗi, không dữ liệu nào được ghi.`)) {
    return;
  }
  showToast("Đang nhập dữ liệu thẻ...", "pending");
  try {
    const form = new FormData();
    form.append("file", file);
    const res = await fetch("/api/import-vehicles", {
      method: "POST", headers: { "X-Token": dashboardToken }, credentials: "same-origin", body: form
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 422 && data.errors) {
      const shown = data.errors.slice(0, 15).join("\n");
      const more = data.error_count > 15 ? `\n... và ${data.error_count - 15} lỗi khác` : "";
      showToast(`File có ${data.error_count} lỗi, chưa nhập dữ liệu nào.`, "error");
      alert(`Không nhập được: file có ${data.error_count} lỗi (chưa ghi dữ liệu nào).\n\n${shown}${more}`);
      return;
    }
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    showToast(`Đã thêm ${data.created} thẻ, cập nhật ${data.updated} thẻ.`, "success");
    loadVehicles();
  } catch (err) {
    console.error("Loi nhap Excel:", err);
    showToast("Không nhập được Excel: " + err.message, "error");
  }
}

async function restartSystem() {
  if (!confirm("Khởi động lại thiết bị?\n\nESP32 sẽ khởi động lại (mất kết nối khoảng 10 giây) và camera/AI được làm mới. Dữ liệu không bị xóa.\nESP32 sẽ từ chối nếu đang báo cháy hoặc cổng đang xử lý xe.")) {
    return;
  }
  const button = document.getElementById("system-restart");
  if (button) button.disabled = true;
  showToast("Đang gửi lệnh khởi động lại...", "pending");
  try {
    const res = await fetch("/api/system-restart", {
      method: "POST", headers: { "X-Token": dashboardToken }, credentials: "same-origin"
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    let refusal = `ESP32 từ chối khởi động lại (${data.detail}).`;
    if (data.detail === "FIRE_ACTIVE") refusal = "ESP32 từ chối: đang báo cháy. Hãy dập cảnh báo trước.";
    if (data.detail === "GATE_BUSY") refusal = "ESP32 từ chối: cổng đang xử lý xe hoặc barrier chưa đóng. Thử lại sau.";
    const messages = {
      ACK_OK: "ESP32 đang khởi động lại, camera đã được làm mới.",
      ACK_FAIL: refusal,
      NO_ACK: "ESP32 không phản hồi lệnh; camera đã được làm mới.",
      DEVICE_OFFLINE: "ESP32 đang offline; chỉ làm mới camera.",
      DEVICE_NOT_READY: "ESP32 chưa sẵn sàng; chỉ làm mới camera."
    };
    const kind = data.device === "ACK_OK" ? "success" : (data.device === "ACK_FAIL" ? "error" : "info");
    showToast(messages[data.device] || data.message, kind);
    if (data.cameras_restarted) ["entry", "exit"].forEach(prefix => startCameraStream(prefix));
  } catch (err) {
    console.error("Loi khoi dong lai:", err);
    showToast("Không thể khởi động lại: " + err.message, "error");
  } finally {
    if (button) setTimeout(() => { button.disabled = false; }, 5000);
  }
}

// ==============================================================================
// LINK TRUY CẬP: chỉ có trong app desktop (pywebview), không hiện với trình duyệt từ xa.
// ==============================================================================
window.addEventListener?.("pywebviewready", () => {
  const button = document.getElementById("share-open");
  if (!button || !window.pywebview?.api) return;
  button.classList.remove("hidden");
  button.addEventListener("click", openShareDialog);
});

async function openShareDialog() {
  if (document.getElementById("share-dialog")) return;
  const api = window.pywebview.api;
  const links = await api.get_links();
  const overlay = document.createElement("div");
  overlay.id = "share-dialog";
  overlay.className = "modal-backdrop";
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");
  overlay.innerHTML = `
    <div class="share-card">
      <h2>Link truy cập Dashboard</h2>
      <div class="share-row">
        <label for="share-lan">Cùng mạng Wi-Fi / LAN</label>
        <div class="share-field"><input id="share-lan" readonly><button type="button" data-copy="share-lan">Sao chép</button></div>
      </div>
      <div class="share-row">
        <label for="share-remote">Từ bất kỳ mạng nào (Internet)</label>
        <div class="share-field"><input id="share-remote" readonly placeholder="Chưa tạo link"><button type="button" data-copy="share-remote">Sao chép</button></div>
        <p id="share-status"></p>
        <button type="button" id="share-create" class="secondary-action">Tạo link Internet</button>
      </div>
      <div class="share-warn">Link đã kèm mã truy cập: ai có link đều xem và điều khiển được cổng. Chỉ gửi cho người tin cậy. Link Internet đổi mỗi lần mở lại app.</div>
      <div class="share-actions"><button type="button" class="secondary" id="share-close">Đóng</button></div>
    </div>`;
  document.body.appendChild(overlay);
  const lan = overlay.querySelector("#share-lan");
  const remote = overlay.querySelector("#share-remote");
  const status = overlay.querySelector("#share-status");
  const createButton = overlay.querySelector("#share-create");
  lan.value = links.lan || "";
  remote.value = links.remote || "";
  if (!links.lan) status.textContent = "Không xác định được địa chỉ LAN.";
  if (links.remote) createButton.classList.add("hidden");
  const close = () => overlay.remove();
  overlay.querySelector("#share-close").addEventListener("click", close);
  overlay.addEventListener("click", (event) => { if (event.target === overlay) close(); });
  overlay.querySelectorAll("[data-copy]").forEach((copyButton) => {
    copyButton.addEventListener("click", async () => {
      const input = overlay.querySelector(`#${copyButton.dataset.copy}`);
      if (!input.value) return;
      input.select();
      try { await navigator.clipboard.writeText(input.value); } catch { document.execCommand("copy"); }
      copyButton.textContent = "Đã chép";
      setTimeout(() => { copyButton.textContent = "Sao chép"; }, 1500);
    });
  });
  createButton.addEventListener("click", async () => {
    createButton.disabled = true;
    status.textContent = "Đang tạo link, có thể mất vài chục giây...";
    const result = await api.create_remote_link();
    createButton.disabled = false;
    if (result.url) {
      remote.value = result.url;
      status.textContent = "Đã tạo link.";
      createButton.classList.add("hidden");
    } else {
      status.textContent = result.error || "Không tạo được link.";
    }
  });
}

// Hộp nhập token cho người truy cập từ xa (không có cookie nội bộ).
function promptForToken(message) {
  if (!document.body || document.getElementById("token-prompt")) return;
  const overlay = document.createElement("div");
  overlay.id = "token-prompt";
  overlay.className = "modal-backdrop";
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");
  overlay.innerHTML = `
    <form class="token-card">
      <h2>Đăng nhập Dashboard</h2>
      <p>${message || "Nhập mã truy cập do quản trị viên cung cấp."}</p>
      <input type="password" name="token" autocomplete="current-password" placeholder="Mã truy cập" required>
      <button type="submit">Vào Dashboard</button>
    </form>`;
  document.body.appendChild(overlay);
  const input = overlay.querySelector("input");
  input.focus();
  overlay.querySelector("form").addEventListener("submit", (event) => {
    event.preventDefault();
    const value = input.value.trim();
    if (!value) return;
    sessionStorage.setItem(TOKEN_STORAGE_KEY, value);
    window.location.reload();
  });
}

function loadInitialToken() {
  const url = new URL(window.location.href);
  const queryToken = url.searchParams.get("token");
  if (queryToken) {
    sessionStorage.setItem(TOKEN_STORAGE_KEY, queryToken);
    url.searchParams.delete("token");
    history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
    return queryToken;
  }
  return sessionStorage.getItem(TOKEN_STORAGE_KEY) || DEFAULT_DASHBOARD_TOKEN;
}

// Đồng hồ thời gian thực
function initClock() {
  const clockEl = document.getElementById("clock-display");
  setInterval(() => {
    const now = new Date();
    clockEl.textContent = now.toLocaleTimeString("vi-VN", { hour12: false });
  }, 1000);
}

// ==============================================================================
// WEBSOCKET: /ws/dashboard
// ==============================================================================
function connectWebSocket() {
  if (authRejected || (ws && [WebSocket.OPEN, WebSocket.CONNECTING].includes(ws.readyState))) return;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  reconnectTimer = null;
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  const wsUrl = `${protocol}//${window.location.host}/ws/dashboard${dashboardToken ? `?token=${encodeURIComponent(dashboardToken)}` : ""}`;

  console.log("[WS] Đang kết nối tới /ws/dashboard");
  ws = new WebSocket(wsUrl);

  ws.onopen = () => {
    // Server có thể accept WebSocket rồi đóng 1008 nếu cookie hết hạn.
    // Chỉ xác nhận Online khi đã nhận STATE_SNAPSHOT hợp lệ.
  };

  ws.onclose = (event) => {
    ws = null;
    updateBadge("badge-backend", false, "Backend: Offline");
    updateConnectionStatus({ esp32: false, ai: false, cameras: { entry: false, exit: false } });
    rejectPendingCommands("Mất kết nối Backend");
    handleRfidEnrollDisconnected();
    if (event.code === 1008) {
      refreshLocalDashboardSession();
      return;
    }
    if (!authRejected) scheduleReconnect();
  };

  ws.onerror = (err) => {
    console.error("[WS] Loi WebSocket:", err);
  };

  ws.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data);
      if (msg.type === "STATE_SNAPSHOT") {
        reconnectAttempt = 0;
        authRejected = false;
        sessionRefreshAttempted = false;
        updateBadge("badge-backend", true, "Backend: Online");
      }
      handleIncomingMessage(msg);
      if (["STATE_SNAPSHOT", "SLOT_UPDATE", "GATE_STATE", "LIGHT_STATE", "HEARTBEAT", "CONNECTION_STATUS"].includes(msg.type)) {
        const updated = document.getElementById("last-sync");
        if (updated) updated.textContent = `Nhận lúc ${new Date().toLocaleTimeString("vi-VN", { hour12: false })}`;
      }
    } catch (e) {
      console.error("[WS] Loi phan giai goi tin:", e);
    }
  };
}

async function refreshLocalDashboardSession() {
  // Chỉ loopback mới được Backend cấp cookie HttpOnly khi GET trang chủ.
  const localHost = LOCAL_HOSTNAMES.includes(window.location.hostname);
  if (!localHost || sessionRefreshAttempted) {
    authRejected = true;
    sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    promptForToken("Mã truy cập không đúng hoặc đã hết hạn. Vui lòng nhập lại.");
    return;
  }

  sessionRefreshAttempted = true;
  updateBadge("badge-backend", false, "Đang khôi phục phiên...");
  try {
    const response = await fetch("/", { credentials: "same-origin", cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    // Trên localhost sử dụng cookie mới hoặc token mặc định.
    dashboardToken = DEFAULT_DASHBOARD_TOKEN;
    sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    connectWebSocket();
  } catch (error) {
    console.error("[WS] Không thể làm mới phiên Dashboard:", error);
    scheduleReconnect();
  }
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  const delayMs = Math.min(30000, 1000 * (2 ** reconnectAttempt));
  reconnectAttempt += 1;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectWebSocket();
  }, delayMs);
  updateBadge("badge-backend", false, `Kết nối lại sau ${Math.ceil(delayMs / 1000)}s`);
}

function sendWebSocketMessage(payload) {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    showToast("Backend đang offline, chưa gửi được lệnh", "error");
    return false;
  }
  ws.send(JSON.stringify({ v: 1, ...payload }));
  return true;
}

function handleIncomingMessage(msg) {
  const type = msg.type;

  switch (type) {
    case "STATE_SNAPSHOT":
      renderStateSnapshot(msg);
      if (msg.storage) renderStorageAlerts(msg.storage.alerts || {});
      break;

    case "SYSTEM_EVENT":
      handleSystemEvent(msg);
      break;

    case "CONNECTION_STATUS":
      updateConnectionStatus(msg);
      break;

    case "SLOT_UPDATE":
      if (msg.slots) updateSlotsUI(msg.slots, msg.available);
      break;

    case "GATE_STATE":
      updateGateUI(msg.gate, msg.fsm_state, msg.barrier, msg.angle, msg.pass_blocked, msg.timestamp);
      break;

    case "HEARTBEAT":
      updateReaderHealth(msg);
      updateDeviceDiagnostics(msg);
      break;

    case "DEVICE_INFO":
      updateFirmwareVersion(msg.fw_version);
      updateResetReason(msg.reset_reason);
      if (msg.new_boot && msg.abnormal_reset) {
        showToast(`ESP32 vừa tự khởi động lại: ${describeResetReason(msg.reset_reason)}`, "error");
      }
      break;

    case "LIVE_PLATE_UPDATE":
      updateLivePlateUI(msg);
      break;

    case "AI_RESULT":
      updateAiUI(msg);
      break;

    case "DECISION":
      handleDecision(msg);
      break;

    case "MISMATCH":
      showMismatchModal(msg);
      break;

    case "FIRE_ALERT":
      toggleFireAlert(msg.active);
      break;

    case "LIGHT_STATE":
      updateLightUI(msg.on, msg.ldr, msg.mode);
      break;

    case "REVIEW_REQUIRED":
      queueReview(msg);
      break;

    case "ACK":
      handleAck(msg);
      break;

    case "RFID_ENROLL_STATUS":
      handleRfidEnrollStatus(msg);
      break;

    case "RFID_ENROLL_CAPTURED":
      handleRfidEnrollCaptured(msg);
      break;

    case "TARIFF_UPDATED":
      handleTariffUpdated(msg);
      break;

    case "SESSIONS_CHANGED":
      // Phiên đổi trạng thái sau quyết định (PASSED, hủy, quá hạn): nạp lại bảng và thống kê.
      fetchLogs();
      fetchStats();
      if (msg.reason === "OFFLINE_BATCH" || msg.reason === "RECONCILED") loadReconcile();
      break;

    case "MANUAL_OPEN":
      showToast(`Cổng ${msg.gate} vừa được mở tay bằng nút cứng (không qua kiểm tra RFID/biển số)`, "error");
      break;

    default:
      break;
  }
}

// ==============================================================================
// CẬP NHẬT GIAO DIỆN THEO THỜI GIAN THỰC
// ==============================================================================

function renderStateSnapshot(snapshot) {
  // Trạng thái kết nối phải được áp dụng trước dữ liệu cảm biến.
  if (snapshot.connection_status) updateConnectionStatus(snapshot.connection_status);
  // Hiển thị nhật ký trước để các lỗi hiển thị cảm biến không chặn bảng dữ liệu.
  if (Array.isArray(snapshot.recent_sessions)) {
    allSessions = snapshot.recent_sessions;
    hasLoadedLogs = true;
    filterLogs();
    updateRecentCount();
  }

  // 1. Cập nhật 4 vị trí ô đỗ
  if (snapshot.slots) {
    updateSlotsUI(snapshot.slots, snapshot.available);
  }

  // 2. Cổng vào & Cổng ra
  if (snapshot.entry_gate) {
    const eg = snapshot.entry_gate;
    updateGateUI("ENTRY", eg.fsm_state, eg.barrier, eg.angle, eg.pass_blocked, eg.pass_updated_at);
  }
  if (snapshot.exit_gate) {
    const xg = snapshot.exit_gate;
    updateGateUI("EXIT", xg.fsm_state, xg.barrier, xg.angle, xg.pass_blocked, xg.pass_updated_at);
  }

  // 3. Báo cháy & Đèn
  if (typeof snapshot.fire === "boolean") toggleFireAlert(snapshot.fire);
  if (snapshot.light) {
    updateLightUI(snapshot.light.on, snapshot.light.ldr, snapshot.light.mode);
  }

  if (snapshot.rfid_readers && typeof snapshot.rfid_readers === "object") {
    const health = {};
    if (Object.hasOwn(snapshot.rfid_readers, "entry")) health.rfid_entry_online = snapshot.rfid_readers.entry;
    if (Object.hasOwn(snapshot.rfid_readers, "exit")) health.rfid_exit_online = snapshot.rfid_readers.exit;
    updateReaderHealth(health);
  }
  if (Object.hasOwn(snapshot, "fw_version")) updateFirmwareVersion(snapshot.fw_version);
  if (Object.hasOwn(snapshot, "reset_reason")) updateResetReason(snapshot.reset_reason);
  if (snapshot.device) updateDeviceDiagnostics(snapshot.device);

  if (Array.isArray(snapshot.pending_reviews)) {
    const currentReview = activeReviewId;
    pendingReviews.clear();
    for (const review of snapshot.pending_reviews) {
      if (review && review.transaction_id) {
        stampReviewDeadline(review);
        pendingReviews.set(review.transaction_id, review);
      }
    }
    // Không ghi đè biển số nhân viên đang nhập cho review vẫn còn hiệu lực.
    if (currentReview && !pendingReviews.has(currentReview)) closeReviewModal();
    if (!activeReviewId) showNextReview();
  }
}

function updateConnectionStatus(status) {
  const wasConnected = deviceConnected;
  deviceConnected = Boolean(status.esp32);
  updateBadge("badge-esp32", deviceConnected, deviceConnected ? "ESP32: Online" : "ESP32: Offline");
  if (!deviceConnected || !wasConnected) {
    // Mất kết nối hoặc vừa tái kết nối: không hiển thị telemetry phiên cũ.
    for (const gate of ["entry", "exit"]) {
      const el = document.getElementById(`${gate}-pass-text`);
      const time = document.getElementById(`${gate}-pass-time`);
      if (el) {
        el.textContent = deviceConnected ? "CHƯA CÓ DỮ LIỆU" : "MẤT KẾT NỐI";
        el.className = "font-mono text-slate-400";
      }
      if (time) time.textContent = "—";
    }
    readerHealth.entry = null;
    readerHealth.exit = null;
    updateReaderHealthDisplay();
    updateFirmwareVersion(null);
    updateResetReason(null);
    updateDeviceDiagnostics({});
    updateSlotsUI(null);
    updateGateUI("ENTRY", null, null, null, null, null);
    updateGateUI("EXIT", null, null, null, null, null);
    updateLightUI(null, null);
  }
  updateGateButtons();
  updateBadge("badge-ai", Boolean(status.ai), status.ai ? "AI: Ready" : "AI: Model lỗi");
  const cameras = status.cameras || { entry: false, exit: false };
  setCameraStatus("entry", Boolean(cameras.entry));
  setCameraStatus("exit", Boolean(cameras.exit));
}

function updateFirmwareVersion(version) {
  const el = document.getElementById("device-fw-version");
  if (el) el.textContent = deviceConnected && typeof version === "string" && version
    ? version : "CHƯA XÁC NHẬN";
}

const RESET_REASON_TEXT = {
  POWERON: "Bật nguồn",
  EXT: "Nút RESET",
  SW: "Khởi động lại theo lệnh / nạp code",
  DEEPSLEEP: "Thức dậy từ ngủ sâu",
  BROWNOUT: "Sụt áp nguồn (kiểm tra nguồn servo)",
  PANIC: "Lỗi chương trình (panic)",
  INT_WDT: "Watchdog ngắt (treo CPU)",
  TASK_WDT: "Watchdog tác vụ (treo vòng lặp)",
  WDT: "Watchdog phần cứng",
  SDIO: "Reset qua SDIO",
  UNKNOWN: "Không xác định (thường do nạp code qua USB)",
};
const ABNORMAL_RESET_REASONS = new Set(["BROWNOUT", "PANIC", "INT_WDT", "TASK_WDT", "WDT"]);

function describeResetReason(reason) {
  return RESET_REASON_TEXT[reason] || String(reason || "—");
}

function updateResetReason(reason) {
  const el = document.getElementById("device-reset-reason");
  if (!el) return;
  const known = deviceConnected && typeof reason === "string" && reason;
  el.textContent = known ? describeResetReason(reason) : "—";
  el.style.color = known && ABNORMAL_RESET_REASONS.has(reason) ? "var(--danger)" : "";
}

function updateReaderHealth(message) {
  if (Object.hasOwn(message, "rfid_entry_online")) readerHealth.entry = message.rfid_entry_online;
  if (Object.hasOwn(message, "rfid_exit_online")) readerHealth.exit = message.rfid_exit_online;
  updateReaderHealthDisplay();
}

function updateReaderHealthDisplay() {
  for (const gate of ["entry", "exit"]) {
    const el = document.getElementById(`${gate}-reader-text`);
    if (!el) continue;
    const value = readerHealth[gate];
    el.textContent = !deviceConnected ? "MẤT KẾT NỐI" :
      value === true ? "ONLINE" : value === false ? "OFFLINE" : "CHƯA CÓ DỮ LIỆU (UNKNOWN)";
    el.className = value === true && deviceConnected ? "text-emerald-400" :
      value === false && deviceConnected ? "text-rose-400" : "text-slate-400";
  }
}

function initCameraStreams() {
  ["entry", "exit"].forEach(prefix => {
    const imgEl = document.getElementById(`${prefix}-cam-img`);
    if (!imgEl) return;
    imgEl.addEventListener("load", () => {
      const state = cameraStreams[prefix];
      if (!state.active || !state.online || state.ready) return;
      state.ready = true;
      state.attempt = 0;
      clearTimeout(state.frameTimer);
      state.frameTimer = null;
      renderCameraStatus(prefix, "TRỰC TIẾP", "", "ready");
    });
    imgEl.addEventListener("error", () => failCameraStream(prefix));
    // Thử lấy ảnh ngay khi mở trang, kể cả khi WebSocket chưa gửi trạng thái.
    startCameraStream(prefix);
  });
}

function renderCameraStatus(prefix, label, message, phase) {
  const badge = document.getElementById(`${prefix}-cam-status`);
  const image = document.getElementById(`${prefix}-cam-img`);
  const placeholder = document.getElementById(`${prefix}-cam-placeholder`);
  const messageEl = document.getElementById(`${prefix}-cam-message`);
  if (badge) {
    badge.textContent = label;
    badge.className = phase === "ready"
      ? "px-2 py-0.5 rounded bg-emerald-500/10 text-emerald-400 font-bold"
      : phase === "loading"
        ? "px-2 py-0.5 rounded bg-amber-500/10 text-amber-400"
        : "px-2 py-0.5 rounded bg-rose-500/10 text-rose-400";
  }
  if (image && placeholder) {
    image.classList.toggle("hidden", phase !== "ready");
    placeholder.classList.toggle("hidden", phase === "ready");
  }
  if (messageEl) messageEl.textContent = message;
  const states = Object.values(cameraStreams);
  const allReady = states.every(state => state.online && state.ready);
  const anyUnavailable = states.some(state => !state.online || (state.attempt > 0 && !state.active));
  updateBadge("badge-camera", allReady,
    allReady ? "Dual Cam: OK" : anyUnavailable ? "Camera: Lỗi luồng" : "Camera: Đang tải");
}

function startCameraStream(prefix) {
  const state = cameraStreams[prefix];
  const imgEl = document.getElementById(`${prefix}-cam-img`);
  if (!imgEl || !state.online) return;
  clearTimeout(state.retryTimer);
  clearTimeout(state.frameTimer);
  state.retryTimer = null;
  state.ready = false;
  state.active = true;
  renderCameraStatus(prefix, "ĐANG TẢI", "Đang kết nối luồng video...", "loading");
  state.generation += 1;
  imgEl.src = `/stream/${prefix}?t=${Date.now()}-${state.generation}`;
  // HTTP 200 không đảm bảo có khung hình; phát hiện luồng đứng chờ vô hạn.
  state.frameTimer = setTimeout(() => failCameraStream(prefix), 12000);
}

function failCameraStream(prefix) {
  const state = cameraStreams[prefix];
  if (!state.active || !state.online) return;
  state.active = false;
  state.ready = false;
  clearTimeout(state.frameTimer);
  state.frameTimer = null;
  const imgEl = document.getElementById(`${prefix}-cam-img`);
  if (imgEl) imgEl.removeAttribute("src");
  const delayMs = Math.min(15000, 1000 * (2 ** Math.min(state.attempt, 4)));
  state.attempt += 1;
  renderCameraStatus(prefix, "MẤT LUỒNG", `Không nhận được hình ảnh. Thử lại sau ${delayMs / 1000} giây...`, "error");
  clearTimeout(state.retryTimer);
  state.retryTimer = setTimeout(() => {
    state.retryTimer = null;
    startCameraStream(prefix);
  }, delayMs);
}

function setCameraStatus(prefix, online) {
  const state = cameraStreams[prefix];
  const wasOnline = state.online;
  state.online = online;
  if (!online) {
    clearTimeout(state.retryTimer);
    clearTimeout(state.frameTimer);
    state.retryTimer = null;
    state.frameTimer = null;
    state.active = false;
    state.ready = false;
    state.attempt = 0;
    const imgEl = document.getElementById(`${prefix}-cam-img`);
    if (imgEl) imgEl.removeAttribute("src");
    renderCameraStatus(prefix, "OFFLINE", "Backend chưa nhận được camera. Kiểm tra kết nối USB.", "error");
  } else if (!wasOnline) {
    state.attempt = 0;
    startCameraStream(prefix);
  }
}

function updateSlotsUI(slots, available) {
  let occupiedCount = 0;
  let knownCount = 0;

  for (let i = 1; i <= 4; i++) {
    const value = deviceConnected && slots && slots[`s${i}`];
    const isOccupied = value === 1;
    const isFree = value === 0;
    if (isOccupied) occupiedCount++;
    if (isOccupied || isFree) knownCount++;

    const card = document.getElementById(`slot-card-${i}`);
    const badge = document.getElementById(`slot-badge-${i}`);
    const icon = document.getElementById(`slot-icon-${i}`);
    const timeEl = document.getElementById(`slot-time-${i}`);

    if (card && badge && icon && timeEl) {
      if (isOccupied) {
        card.className = "border-2 rounded-xl p-4 flex flex-col items-center justify-between h-44 transition-all duration-300 slot-occupied bg-rose-950/20";
        badge.className = "px-2 py-0.5 rounded text-[10px] font-bold bg-rose-500/20 text-rose-300";
        badge.textContent = "CÓ XE";
        icon.className = "text-4xl text-rose-500 transition-transform scale-110";
        setIcon(icon, "fa-solid fa-car-side");
        timeEl.textContent = "Đang đỗ";
      } else if (isFree) {
        card.className = "border-2 rounded-xl p-4 flex flex-col items-center justify-between h-44 transition-all duration-300 slot-free bg-slate-950/40";
        badge.className = "px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-300";
        badge.textContent = "TRỐNG";
        icon.className = "text-4xl text-emerald-500/40 transition-transform";
        setIcon(icon, "fa-solid fa-circle-check");
        timeEl.textContent = "Sẵn sàng";
      } else {
        card.className = "border-2 rounded-xl p-4 flex flex-col items-center justify-between h-44 transition-all duration-300 slot-unknown";
        badge.className = "px-2 py-0.5 rounded text-[10px] font-bold bg-slate-200 text-slate-600";
        badge.textContent = deviceConnected ? "CHƯA CÓ DỮ LIỆU" : "MẤT KẾT NỐI";
        icon.className = "text-4xl text-slate-400 transition-transform";
        setIcon(icon, "fa-solid fa-circle-question");
        timeEl.textContent = "—";
      }
    }
  }

  const known = knownCount === 4;
  if (typeof available === "number" && Number.isFinite(available)) backendAvailable = available;
  const occupied = document.getElementById("stat-occupied");
  if (occupied) occupied.textContent = known ? String(occupiedCount) : "—";
  renderAvailable(known ? 4 - occupiedCount : null);
}

function setIcon(container, className) {
  const icon = document.createElement("i");
  icon.className = className;
  container.replaceChildren(icon);
}

// Nhãn thân thiện cho trạng thái FSM firmware (mã gốc hiển thị ở tooltip).
const GATE_STATE_LABELS = {
  IDLE: { label: "Sẵn sàng", className: "gate-state-idle" },
  WAIT_RFID: { label: "Sẵn sàng", className: "gate-state-idle" },
  WAIT_VERIFY: { label: "Đang xác thực", className: "gate-state-busy" },
  OPEN: { label: "Đang mở", className: "gate-state-ok" },
  WAIT_PASS: { label: "Chờ xe qua", className: "gate-state-ok" },
  CLOSE: { label: "Đang đóng", className: "gate-state-busy" },
  MISMATCH: { label: "Sai biển số", className: "gate-state-bad" },
  ERROR: { label: "Lỗi", className: "gate-state-bad" },
};

function updateGateUI(gate, fsmState, barrier, angle, passBlocked, updatedAt) {
  const isEntry = gate === "ENTRY";
  const armEl = document.getElementById(isEntry ? "entry-barrier" : "exit-barrier");
  const badgeEl = document.getElementById(isEntry ? "entry-fsm-badge" : "exit-fsm-badge");
  const angleEl = document.getElementById(isEntry ? "entry-angle-text" : "exit-angle-text");

  if (badgeEl) {
    const info = deviceConnected ? (GATE_STATE_LABELS[fsmState] || null) : null;
    badgeEl.textContent = !deviceConnected ? "Mất kết nối"
      : info ? info.label : (fsmState || "Chưa có dữ liệu");
    badgeEl.title = fsmState ? `Trạng thái firmware: ${fsmState}` : "";
    badgeEl.className = `px-1.5 py-0.5 rounded font-bold ${info ? info.className : "gate-state-idle"}`;
  }

  if (armEl) {
    const validAngle = deviceConnected && typeof angle === "number" && Number.isFinite(angle) && angle >= 0 && angle <= 180;
    if (validAngle && (barrier === "OPEN" || angle >= 80)) {
      armEl.className = "barrier-arm barrier-open w-24 h-2 bg-gradient-to-r from-emerald-400 to-cyan-500 rounded-full shadow-lg relative -ml-1";
    } else if (validAngle) {
      armEl.className = "barrier-arm barrier-closed w-24 h-2 bg-gradient-to-r from-amber-400 to-rose-500 rounded-full shadow-lg relative -ml-1";
    } else {
      armEl.className = "barrier-arm w-24 h-2 bg-slate-400 rounded-full relative -ml-1";
    }
    if (angleEl) angleEl.textContent = validAngle ? `Góc ước tính: ${angle}°` : "Góc ước tính: —";
  }

  const passEl = document.getElementById(isEntry ? "entry-pass-text" : "exit-pass-text");
  const passTimeEl = document.getElementById(isEntry ? "entry-pass-time" : "exit-pass-time");
  if (passEl) {
    const known = typeof passBlocked === "boolean";
    passEl.textContent = !deviceConnected ? "MẤT KẾT NỐI" :
      !known ? "CHƯA CÓ DỮ LIỆU" : passBlocked ? "BỊ CHẮN" : "THOÁNG";
    passEl.className = !deviceConnected || !known ? "font-mono text-slate-400" :
      passBlocked ? "font-mono text-rose-400 font-bold" : "font-mono text-emerald-400";
    if (passTimeEl) {
      const timestamp = updatedAt && Date.parse(updatedAt);
      passTimeEl.textContent = deviceConnected && known && Number.isFinite(timestamp)
        ? new Date(timestamp).toLocaleTimeString("vi-VN", { hour12: false }) : "—";
    }
  }
}

function updateLivePlateUI(msg) {
  const isEntry = (msg.gate || "").toUpperCase() === "ENTRY";
  const prefix = isEntry ? "entry" : "exit";

  const plateEl = document.getElementById(`${prefix}-ai-plate`);
  const confEl = document.getElementById(`${prefix}-ai-conf`);
  const cropImg = document.getElementById(`${prefix}-crop-img`);
  const cropEmpty = document.getElementById(`${prefix}-crop-empty`);

  if (msg.plate) {
    if (plateEl) {
      plateEl.textContent = msg.plate;
      plateEl.className = "text-lg font-black tracking-widest text-emerald-400 font-mono";
    }
    if (confEl) confEl.textContent = Number.isFinite(msg.confidence)
      ? `${Math.round(msg.confidence * 100)}%` : "—";
  } else {
    if (plateEl) {
      plateEl.textContent = "--";
      plateEl.className = "text-lg font-black tracking-widest text-slate-400 font-mono";
    }
    if (confEl) confEl.textContent = "--%";
  }
  setImageWithPlaceholder(cropImg, cropEmpty, msg.plate ? msg.crop_url : null);
}

function updateAiUI(msg) {
  const isEntry = msg.gate === "ENTRY";
  const prefix = isEntry ? "entry" : "exit";

  const plateEl = document.getElementById(`${prefix}-ai-plate`);
  const confEl = document.getElementById(`${prefix}-ai-conf`);
  const cropImg = document.getElementById(`${prefix}-crop-img`);
  const cropEmpty = document.getElementById(`${prefix}-crop-empty`);

  if (msg.plate) {
    if (plateEl) {
      plateEl.textContent = msg.plate;
      plateEl.className = "text-lg font-black tracking-widest text-emerald-400 font-mono";
    }
    if (confEl) confEl.textContent = `${Math.round(msg.confidence * 100)}%`;
  } else {
    if (plateEl) {
      plateEl.textContent = "--";
      plateEl.className = "text-lg font-black tracking-widest text-slate-400 font-mono";
    }
    if (confEl) confEl.textContent = "--%";
  }

  setImageWithPlaceholder(cropImg, cropEmpty, msg.plate ? msg.crop_url : null);
}

function handleDecision(msg) {
  if (msg.transaction_id) removeReview(msg.transaction_id);
  const uidText = msg.uid ? ` (UID: ${msg.uid})` : "";
  const actionText = msg.action === "CHECK_OUT" ? "ra" : msg.action === "CHECK_IN" ? "vào" : "qua";
  const resultText = msg.allow
    ? `Cho phép xe ${actionText} tại cổng ${msg.gate}${uidText}`
    : `Từ chối xe ${actionText} tại cổng ${msg.gate}: ${msg.code || "UNKNOWN"}${uidText}`;
  showToast(resultText, msg.allow ? "success" : "error");
  fetchLogs();

}

function controlLight(mode) {
  if (!deviceConnected) {
    showToast("ESP32 đang mất kết nối, không gửi được lệnh đèn", "error");
    return;
  }
  const cmdId = createCommandId("light");
  const label = mode === "ON" ? "Bật đèn bãi xe" : mode === "OFF" ? "Tắt đèn bãi xe" : "Đèn bãi xe: chế độ tự động";
  if (sendWebSocketMessage({ type: "LIGHT_CMD", cmd_id: cmdId, mode })) {
    trackCommand(cmdId, label);
  }
}

function updateLightUI(on, ldr, mode) {
  const modeEl = document.getElementById("light-mode");
  if (modeEl) {
    modeEl.textContent = !deviceConnected || !mode ? "Chế độ: —" : mode === "MANUAL" ? "Chế độ: thủ công" : "Chế độ: tự động (LDR)";
  }
  const st = document.getElementById("light-status");
  const ldrEl = document.getElementById("ldr-value");
  const known = deviceConnected && typeof on === "boolean";
  if (st) st.textContent = !deviceConnected ? "MẤT KẾT NỐI" : !known ? "CHƯA CÓ DỮ LIỆU" : on ? "BẬT" : "TẮT";
  if (st) st.className = known && on ? "text-amber-500 font-bold" : "text-slate-500";
  if (ldrEl) ldrEl.textContent = deviceConnected && typeof ldr === "number" && Number.isFinite(ldr) ? String(ldr) : "—";
}

// ==============================================================================
// BÁO CHÁY & CẢNH BÁO
// ==============================================================================
function toggleFireAlert(active) {
  if (typeof active !== "boolean") return;
  fireAlertActive = active;
  const banner = document.getElementById("fire-banner");
  if (active) {
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }
  syncAlarmSound();
}

function resetFireAlert() {
  const cmdId = createCommandId("fire");
  if (sendWebSocketMessage({ type: "FIRE_RESET", cmd_id: cmdId })) {
    trackCommand(cmdId, "Đặt lại cảnh báo cháy");
  }
}

function showMismatchModal(msg) {
  const modal = document.getElementById("mismatch-modal");
  // kind=PLATE_IN_USE: biển đang thuộc phiên của thẻ khác (dùng thẻ khác để lấy xe).
  const inUse = msg.kind === "PLATE_IN_USE";
  const setText = (id, text) => {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  };
  setText("mismatch-banner-title", inUse
    ? "Cảnh báo: xe đang trong bãi bị quét bằng thẻ khác"
    : "Cảnh báo: biển số ra không khớp biển số vào");
  if (modal) {
    setText("mismatch-modal-title", inUse
      ? "CẢNH BÁO AN NINH: XE ĐANG TRONG BÃI, SAI THẺ!"
      : "CẢNH BÁO AN NINH: BIỂN SỐ KHÔNG KHỚP!");
    setText("mismatch-modal-entry-label", inUse ? "Biển của xe đang gửi" : "Biển Số Lúc Vào (Check-in)");
    setText("mismatch-modal-exit-label", inUse ? "Biển vừa quét tại cổng" : "Biển Số Lúc Ra (Check-out)");
    setText("mismatch-modal-owner-uid", msg.owner_uid || "N/A");
    document.getElementById("mismatch-modal-desc")?.classList.toggle("hidden", inUse);
    document.getElementById("mismatch-modal-desc-in-use")?.classList.toggle("hidden", !inUse);

    const entryEl = document.getElementById("mismatch-modal-entry-plate");
    if (entryEl) entryEl.textContent = msg.entry_plate || "KHÔNG CÓ";

    const exitEl = document.getElementById("mismatch-modal-exit-plate");
    if (exitEl) exitEl.textContent = msg.exit_plate || "KHÔNG CÓ";

    const uidEl = document.getElementById("mismatch-modal-uid");
    if (uidEl) uidEl.textContent = msg.uid || "N/A";

    const timeEl = document.getElementById("mismatch-modal-time");
    if (timeEl) timeEl.textContent = msg.timestamp ? new Date(msg.timestamp).toLocaleTimeString() : new Date().toLocaleTimeString();

    const entryImg = document.getElementById("mismatch-modal-entry-img");
    const entryEmpty = document.getElementById("mismatch-modal-entry-empty");
    setImageWithPlaceholder(entryImg, entryEmpty, msg.entry_image);

    const exitImg = document.getElementById("mismatch-modal-exit-img");
    const exitEmpty = document.getElementById("mismatch-modal-exit-empty");
    setImageWithPlaceholder(exitImg, exitEmpty, msg.exit_image);

    modal.classList.remove("hidden");
  }

  showMismatchBanner(msg);
  mismatchAlertActive = true;
  syncAlarmSound();
}

function hideMismatchModal() {
  const modal = document.getElementById("mismatch-modal");
  if (modal) modal.classList.add("hidden");
  mismatchAlertActive = false;
  syncAlarmSound();
  hideMismatchBanner();
}

function showMismatchBanner(msg) {
  const banner = document.getElementById("mismatch-banner");
  const detail = document.getElementById("mismatch-detail");
  if (detail) {
    detail.textContent = msg.kind === "PLATE_IN_USE"
      ? `(Biển ${msg.exit_plate || 'N/A'} đang gửi bằng thẻ ${msg.owner_uid || 'N/A'}, bị quét bằng thẻ ${msg.uid || 'N/A'})`
      : `(Vào: ${msg.entry_plate || 'N/A'} - Ra: ${msg.exit_plate || 'N/A'})`;
  }
  if (banner) banner.classList.remove("hidden");
}

function hideMismatchBanner() {
  const banner = document.getElementById("mismatch-banner");
  if (banner) banner.classList.add("hidden");
}

function syncAlarmSound() {
  if (fireAlertActive || mismatchAlertActive) startAlarmSound();
  else stopAlarmSound();
}

function startAlarmSound() {
  try {
    if (!audioCtx) {
      audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    }
    if (!alarmOscillator) {
      alarmOscillator = audioCtx.createOscillator();
      const gainNode = audioCtx.createGain();
      alarmOscillator.type = "sawtooth";
      alarmOscillator.frequency.setValueAtTime(880, audioCtx.currentTime);
      alarmOscillator.connect(gainNode);
      gainNode.connect(audioCtx.destination);
      gainNode.gain.setValueAtTime(0.1, audioCtx.currentTime);
      alarmOscillator.start();
    }
  } catch (e) {
    console.warn("Không thể kích hoạt Audio Context:", e);
  }
}

function stopAlarmSound() {
  if (alarmOscillator) {
    try {
      alarmOscillator.stop();
      alarmOscillator.disconnect();
    } catch (e) {}
    alarmOscillator = null;
  }
}

// ==============================================================================
// ĐIỀU KHIỂN CỔNG THỦ CÔNG VÀ ACK QUA WEBSOCKET
// ==============================================================================
function createCommandId(prefix) {
  const randomPart = window.crypto && crypto.randomUUID
    ? crypto.randomUUID().replaceAll("-", "").slice(0, 12)
    : `${Date.now()}${Math.floor(Math.random() * 1000)}`;
  return `${prefix}-${randomPart}`;
}

function updateGateButtons() {
  document.querySelectorAll(".manual-gate-button, .light-control-button").forEach((button) => {
    button.disabled = !deviceConnected;
    button.title = deviceConnected ? "" : "ESP32 đang mất kết nối";
  });
}

function controlGate(gate, command) {
  if (!deviceConnected) {
    showToast("ESP32 đang mất kết nối, không gửi được lệnh cổng", "error");
    return;
  }
  const gateLabel = gate === "ENTRY" ? "cổng VÀO" : "cổng RA";
  if (command === "OPEN" && !confirm(`Mở ${gateLabel} bằng tay?\n\nXe đi qua sẽ không được kiểm tra thẻ và biển số. Thao tác được ghi nhật ký.`)) {
    return;
  }
  const cmdId = createCommandId("web");
  if (sendWebSocketMessage({ type: "GATE_CMD", cmd_id: cmdId, gate, command })) {
    trackCommand(cmdId, `${command === "OPEN" ? "Mở" : "Đóng"} cổng ${gate}`);
  }
}

function trackCommand(ref, label) {
  const timeoutId = setTimeout(() => {
    if (!pendingCommands.has(ref)) return;
    pendingCommands.delete(ref);
    showToast(`${label}: quá thời gian chờ ESP32 phản hồi`, "error");
  }, 7000);
  pendingCommands.set(ref, { label, timeoutId });
  showToast(`${label}: đang chờ ESP32 xác nhận`, "pending");
}

function handleAck(msg) {
  const command = pendingCommands.get(msg.ref);
  if (command) {
    clearTimeout(command.timeoutId);
    pendingCommands.delete(msg.ref);
    showToast(
      `${command.label}: ${msg.ok ? "đã chấp nhận" : `bị từ chối (${msg.detail || "UNKNOWN"})`}`,
      msg.ok ? "success" : "error"
    );
  }
  if (pendingReviews.has(msg.ref) || activeReviewId === msg.ref) {
    if (msg.ok) {
      removeReview(msg.ref);
      showToast("Đã xử lý yêu cầu duyệt", "success");
    } else {
      setReviewButtonsDisabled(false);
      showToast(`Không xử lý được yêu cầu duyệt: ${msg.detail || "UNKNOWN"}`, "error");
    }
  }
}

function rejectPendingCommands(reason) {
  for (const command of pendingCommands.values()) {
    clearTimeout(command.timeoutId);
    showToast(`${command.label}: ${reason}`, "error");
  }
  pendingCommands.clear();
}

// ==============================================================================
// DUYỆT THỦ CÔNG KHI AI/CAMERA KHÔNG ĐỦ TIN CẬY
// ==============================================================================
function queueReview(review) {
  if (!review || !review.transaction_id) return;
  stampReviewDeadline(review);
  pendingReviews.set(review.transaction_id, review);
  if (!activeReviewId) showNextReview();
}

function showNextReview() {
  const next = pendingReviews.values().next().value;
  if (!next) {
    closeReviewModal();
    return;
  }
  activeReviewId = next.transaction_id;
  const actionText = next.action === "CHECK_OUT" ? "xe ra" : next.action === "CHECK_IN" ? "xe vào" : "giao dịch";
  document.getElementById("review-meta").textContent = `${next.transaction_id} · ${actionText} tại cổng ${next.gate}`;
  const plateInUseNear = next.reason === "PLATE_IN_USE_NEAR";
  let reasonText = next.reason || "AI_ERROR";
  if (plateInUseNear) reasonText = `Biển gần trùng xe đang gửi bằng thẻ ${next.conflict_uid || "khác"}`;
  else if (next.reason === "REGISTERED_PLATE_MISMATCH") reasonText = "Xe khác biển đăng ký của thẻ";
  document.getElementById("review-reason").textContent = reasonText;
  const registeredInfo = document.getElementById("review-registered-info");
  if (registeredInfo) {
    const registeredEl = document.getElementById("review-registered-plate");
    if (registeredEl) registeredEl.textContent = next.registered_plate || "";
    registeredInfo.classList.toggle("hidden", !next.registered_plate);
  }
  const confidence = Number(next.confidence || 0);
  document.getElementById("review-detected-plate").textContent = next.plate
    ? `${next.plate} (${Math.round(confidence * 100)}%)`
    : "Không đọc được";
  document.getElementById("review-plate-override").value = next.plate || "";
  const entryInfo = document.getElementById("review-entry-info");
  const entryTimeInput = document.getElementById("review-entry-time");
  entryTimeInput.value = "";
  if (next.action === "CHECK_OUT" || plateInUseNear) {
    const entryTimeText = next.entry_time ? next.entry_time.replace("T", " ").substring(0, 19) : "chưa rõ (phiên offline)";
    document.getElementById("review-entry-plate").textContent = next.entry_plate || "Không có biển lúc vào";
    document.getElementById("review-entry-time-text").textContent = entryTimeText;
    entryInfo.classList.remove("hidden");
  } else {
    entryInfo.classList.add("hidden");
  }
  document.getElementById("review-entry-time-wrap").classList.toggle("hidden", !next.needs_entry_time);
  setSafeImage(document.getElementById("review-frame"), next.frame_url);
  setSafeImage(document.getElementById("review-crop"), next.crop_url);
  document.getElementById("review-modal").classList.remove("hidden");
  setReviewButtonsDisabled(false);
  startReviewCountdown(next);
}

// Hạn duyệt = giờ máy này lúc nhận bản tin + số giây còn lại Backend báo,
// không phụ thuộc lệch đồng hồ giữa máy Dashboard và máy chủ.
function stampReviewDeadline(review) {
  if (review._expiresAt) return;
  const remaining = Number(review.remaining_s ?? review.timeout_s ?? 60);
  review._expiresAt = Date.now() + Math.max(0, remaining) * 1000;
}

function startReviewCountdown(review) {
  if (reviewCountdownTimer) clearInterval(reviewCountdownTimer);
  stampReviewDeadline(review);
  const expiresAt = review._expiresAt;
  const render = () => {
    const seconds = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
    document.getElementById("review-countdown").textContent = `${seconds}s`;
    if (seconds === 0) {
      clearInterval(reviewCountdownTimer);
      reviewCountdownTimer = null;
      setReviewButtonsDisabled(true);
      const expiredId = review.transaction_id;
      setTimeout(() => {
        if (activeReviewId === expiredId) {
          removeReview(expiredId);
        }
      }, 2000);
    }
  };
  render();
  if (expiresAt > Date.now()) reviewCountdownTimer = setInterval(render, 1000);
}

function submitReviewDecision(approve) {
  if (!activeReviewId) return;
  const plateOverride = document.getElementById("review-plate-override").value.trim().toUpperCase();
  const payload = {
    type: "REVIEW_DECISION",
    transaction_id: activeReviewId,
    approve,
  };
  if (approve && plateOverride) payload.plate_override = plateOverride;
  const review = pendingReviews.get(activeReviewId);
  if (approve && review && review.needs_entry_time) {
    const entryTimeValue = document.getElementById("review-entry-time").value;
    if (!entryTimeValue) {
      showToast("Phiên vào offline: cần nhập giờ vào trước khi duyệt", "error");
      return;
    }
    // datetime-local không có múi giờ: gắn múi giờ của máy đang dùng Dashboard.
    const local = new Date(entryTimeValue);
    if (Number.isNaN(local.getTime())) {
      showToast("Giờ vào không hợp lệ", "error");
      return;
    }
    payload.entry_time_override = local.toISOString();
  }
  if (sendWebSocketMessage(payload)) {
    setReviewButtonsDisabled(true);
    showToast("Đang gửi quyết định duyệt...", "pending");
  }
}

function setReviewButtonsDisabled(disabled) {
  document.getElementById("review-approve").disabled = disabled;
  document.getElementById("review-reject").disabled = disabled;
}

function removeReview(transactionId) {
  pendingReviews.delete(transactionId);
  if (activeReviewId === transactionId) {
    activeReviewId = null;
    showNextReview();
  }
}

function closeReviewModal() {
  activeReviewId = null;
  if (reviewCountdownTimer) clearInterval(reviewCountdownTimer);
  reviewCountdownTimer = null;
  document.getElementById("review-modal").classList.add("hidden");
}

// ==============================================================================
// QUẢN LÝ NHẬT KÝ LƯỢT XE
// ==============================================================================
async function fetchLogs() {
  try {
    const res = await fetch("/api/logs?limit=50");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (!Array.isArray(data.sessions)) throw new Error("Dữ liệu nhật ký không hợp lệ");
    allSessions = data.sessions;
    hasLoadedLogs = true;
    filterLogs();
    updateRecentCount();
  } catch (e) {
    console.error("Loi fetch logs:", e);
    if (!hasLoadedLogs) {
      renderLogsMessage("Không tải được nhật ký gửi xe. Kiểm tra kết nối Backend rồi tải lại trang.");
    }
  }
}

function updateRecentCount() {
  const count = document.getElementById("stat-recent");
  if (count) count.textContent = hasLoadedLogs ? String(allSessions.length) : "—";
}

function renderLogsMessage(message) {
  const tbody = document.getElementById("logs-tbody");
  if (!tbody) return;
  const row = document.createElement("tr");
  const cell = document.createElement("td");
  cell.colSpan = 10;
  cell.className = "p-6 text-center text-rose-300 font-sans";
  cell.textContent = message;
  row.appendChild(cell);
  tbody.replaceChildren(row);
}

function renderLogsTable(sessions) {
  const tbody = document.getElementById("logs-tbody");
  tbody.replaceChildren();
  if (!sessions || sessions.length === 0) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 10;
    cell.className = "p-6 text-center text-slate-400 font-sans";
    cell.textContent = "Chưa có lượt gửi xe nào được ghi nhận.";
    row.appendChild(cell);
    tbody.appendChild(row);
    return;
  }

  sessions.forEach((session) => {
    const s = session || {};
    const statusInfo = describeSessionStatus(s);
    const entryTimeStr = s.entry_time ? s.entry_time.replace("T", " ").substring(0, 19)
      : (s.time_uncertain ? "Chưa rõ (offline)" : "--");
    // Lượt ra bị hủy (NO_VEHICLE/quá hạn) vẫn giữ dữ liệu ra để khôi phục khi PASSED đến muộn:
    // xe còn trong bãi thì không hiển thị biển ra, giờ ra và phí của lượt đã hủy.
    const exitCanceled = s.status === "PARKED" && !s.pending_action;
    const exitTimeStr = !exitCanceled && s.exit_time ? s.exit_time.replace("T", " ").substring(0, 19) : "--";
    const numericFee = exitCanceled ? 0 : Number(s.fee || 0);
    const feeStr = numericFee > 0 ? `${numericFee.toLocaleString("vi-VN")}đ` : "--";
    const row = document.createElement("tr");
    row.className = "hover:bg-slate-900/60 transition";
    appendTextCell(row, s.session_id || "--", "p-3 font-bold text-cyan-400");
    appendTextCell(row, s.uid || "--", "p-3 text-slate-300");
    appendTextCell(row, s.entry_plate || "--", "p-3 text-emerald-400 font-bold");
    appendTextCell(row, (!exitCanceled && s.exit_plate) || "--", "p-3 text-amber-400 font-bold");
    appendTextCell(row, entryTimeStr, "p-3 text-slate-400 font-sans");
    appendTextCell(row, exitTimeStr, "p-3 text-slate-400 font-sans");
    appendTextCell(row, feeStr, "p-3 text-rose-300 font-bold");

    const statusCell = document.createElement("td");
    statusCell.className = "p-3 font-sans";
    const statusBadge = document.createElement("span");
    statusBadge.className = `px-2 py-0.5 rounded ${statusInfo.className}`;
    statusBadge.textContent = statusInfo.label;
    if (statusInfo.title) statusBadge.title = statusInfo.title;
    statusCell.appendChild(statusBadge);
    row.appendChild(statusCell);

    const imageCell = document.createElement("td");
    imageCell.className = "p-3 text-center";
    const imageButton = document.createElement("button");
    imageButton.type = "button";
    imageButton.className = "text-cyan-400 hover:text-cyan-300 disabled:text-slate-700";
    imageButton.disabled = !s.entry_image && !s.exit_image;
    imageButton.setAttribute("aria-label", "Xem ảnh phiên gửi xe");
    const icon = document.createElement("i");
    icon.className = "fa-solid fa-image";
    imageButton.appendChild(icon);
    imageButton.addEventListener("click", () => openImageModal(
      s.entry_image, s.exit_image, s.entry_plate
    ));
    imageCell.appendChild(imageButton);
    row.appendChild(imageCell);

    const actionCell = document.createElement("td");
    actionCell.className = "p-3 text-center";
    if (s.status === "PARKED" || s.status === "PENDING_IN") {
      const closeButton = document.createElement("button");
      closeButton.type = "button";
      closeButton.className = "row-action";
      closeButton.textContent = "Đóng phiên";
      closeButton.addEventListener("click", () => openForceCloseDialog(s));
      actionCell.appendChild(closeButton);
    } else if (s.status === "TIME_UNCERTAIN") {
      const reconcileButton = document.createElement("button");
      reconcileButton.type = "button";
      reconcileButton.className = "row-action";
      reconcileButton.textContent = "Đối soát";
      reconcileButton.addEventListener("click", () => {
        document.getElementById("section-reconcile")?.scrollIntoView({ behavior: "smooth" });
        setActiveNavigation("reconcile");
      });
      actionCell.appendChild(reconcileButton);
    } else {
      actionCell.textContent = "—";
    }
    row.appendChild(actionCell);
    tbody.appendChild(row);
  });
}

// Nhãn trạng thái phiên: PENDING_IN/PARKED đang ra là các trạng thái chờ firmware báo PASSED.
function describeSessionStatus(s) {
  switch (s.status) {
    // Trạng thái chỉ đổi khi ESP32 báo xe đã qua barrier và barrier hạ xong (PASS_EVENT PASSED).
    case "PENDING_IN":
      return { label: "Đang vào bãi", className: "bg-amber-500/20 text-amber-300 font-bold", title: "Đã cho phép vào, barrier đang mở chờ xe đi qua" };
    case "PARKED":
      return s.pending_action === "OUT"
        ? { label: "Đang ra khỏi bãi", className: "bg-amber-500/20 text-amber-300 font-bold", title: "Đã cho phép ra, barrier đang mở chờ xe đi qua" }
        : { label: "Đã vào bãi", className: "bg-rose-500/20 text-rose-300 font-bold", title: "Xe đã qua cổng vào và đang gửi trong bãi" };
    case "EXITED":
      return { label: "Đã ra khỏi bãi", className: "bg-slate-800 text-slate-400", title: "Xe đã qua cổng ra, phiên gửi xe kết thúc" };
    case "CANCELED":
      return { label: "Đã hủy", className: "bg-slate-800 text-slate-500", title: "Xe không đi qua barrier, lượt vào bị hủy" };
    case "FORCE_CLOSED":
      return { label: "Đóng cưỡng bức", className: "bg-violet-500/20 text-violet-300", title: "Nhân viên đóng phiên hoặc đặt lại bãi, không tính phí" };
    case "TIME_UNCERTAIN":
      return { label: "Chờ đối soát giờ", className: "bg-orange-500/20 text-orange-300 font-bold", title: "Lượt ra lúc mất mạng chưa rõ giờ, cần nhân viên đối soát" };
    default:
      return { label: String(s.status || "--"), className: "bg-slate-800 text-slate-400", title: "" };
  }
}

function appendTextCell(row, value, className) {
  const cell = document.createElement("td");
  cell.className = className;
  cell.textContent = String(value);
  row.appendChild(cell);
}

function filterLogs() {
  const query = document.getElementById("search-input").value.toLowerCase().trim();
  const sessions = sessionViewMode === "parked"
    ? allSessions.filter((session) => session?.status === "PARKED")
    : allSessions;
  if (!query) {
    renderLogsTable(sessions);
    return;
  }

  const filtered = sessions.filter(s => {
    const uid = (s.uid || "").toLowerCase();
    const entryPlate = (s.entry_plate || "").toLowerCase();
    const exitPlate = (s.exit_plate || "").toLowerCase();
    const sid = (s.session_id || "").toLowerCase();
    return uid.includes(query) || entryPlate.includes(query) || exitPlate.includes(query) || sid.includes(query);
  });

  renderLogsTable(filtered);
}

// Modal Xem Ảnh
function openImageModal(entryImg, exitImg, plate) {
  const modal = document.getElementById("image-modal");
  const modalTitle = document.getElementById("modal-title");
  const frameImg = document.getElementById("modal-frame-img");
  const cropImg = document.getElementById("modal-crop-img");

  modalTitle.textContent = `Ảnh Chụp Xe: ${plate || 'Không có biển số'}`;
  setSafeImage(frameImg, entryImg);
  setSafeImage(cropImg, exitImg);

  modal.classList.remove("hidden");
}

function closeImageModal() {
  document.getElementById("image-modal").classList.add("hidden");
}

function updateBadge(id, isOk, text) {
  const el = document.getElementById(id);
  if (!el) return;
  el.className = isOk
    ? "flex items-center space-x-1.5 px-2.5 py-1.5 rounded-lg bg-emerald-500/10 text-emerald-400 border border-emerald-500/20"
    : "flex items-center space-x-1.5 px-2.5 py-1.5 rounded-lg bg-rose-500/10 text-rose-400 border border-rose-500/20";
  const dot = document.createElement("span");
  dot.className = isOk
    ? "w-2 h-2 rounded-full bg-emerald-500 animate-pulse"
    : "w-2 h-2 rounded-full bg-rose-500";
  const label = document.createElement("span");
  label.textContent = text;
  el.replaceChildren(dot, label);
}

function safeImageUrl(value, cacheBust = false) {
  if (!value || typeof value !== "string") return null;
  try {
    const url = new URL(value, window.location.origin);
    if (url.origin !== window.location.origin) return null;
    if (!url.pathname.startsWith("/images/") && !url.pathname.startsWith("/stream/")) return null;
    if (cacheBust) url.searchParams.set("t", Date.now().toString());
    return `${url.pathname}${url.search}`;
  } catch (_) {
    return null;
  }
}

// Ảnh vùng cắt biển số (crop) cập nhật theo từng bản tin AI. Để không nháy và không vỡ ảnh:
// - URL không đổi thì không làm gì (tên file Backend theo hash nội dung, URL bất biến
//   nên không gắn tham số chống cache);
// - URL mới được tải trước bằng Image() ngầm, chỉ thay vào thẻ <img> khi đã tải xong
//   và vẫn là URL mới nhất được yêu cầu;
// - tải lỗi thì hiện dòng chữ thay thế, không bao giờ hiện ảnh vỡ.
function showCropPlaceholder(image, placeholder) {
  image.removeAttribute("src");
  image.classList.add("hidden");
  placeholder.classList.remove("hidden");
}

function setImageWithPlaceholder(image, placeholder, value) {
  if (!image || !placeholder) return;
  if (!image.dataset) image.dataset = {};
  if (!image.dataset.cropGuard) {
    image.dataset.cropGuard = "1";
    // Lưới an toàn: ảnh đang gắn mà lỗi (vd file bị xóa) thì ẩn đi thay vì hiện chữ alt.
    image.addEventListener("error", () => {
      image.dataset.shownUrl = "";
      showCropPlaceholder(image, placeholder);
    });
  }

  const url = safeImageUrl(value, false);
  image.dataset.wantedUrl = url || "";
  if (!url) {
    image.dataset.shownUrl = "";
    showCropPlaceholder(image, placeholder);
    return;
  }
  if (image.dataset.shownUrl === url) return;

  const loader = new Image();
  loader.onload = () => {
    if (image.dataset.wantedUrl !== url) return; // đã có bản tin mới hơn
    image.src = url; // đã nằm trong cache trình duyệt nên hiển thị tức thì
    image.dataset.shownUrl = url;
    image.classList.remove("hidden");
    placeholder.classList.add("hidden");
  };
  loader.onerror = () => {
    if (image.dataset.wantedUrl !== url) return;
    // URL Backend chỉ đổi khi biển số đổi, nên ảnh cũ là của biển khác: không giữ lại.
    image.dataset.shownUrl = "";
    showCropPlaceholder(image, placeholder);
  };
  loader.src = url;
}

function setSafeImage(element, value) {
  const safeUrl = safeImageUrl(value, true);
  const emptyState = document.getElementById(`${element.id}-empty`);
  if (safeUrl) {
    element.src = safeUrl;
    element.classList.remove("hidden", "opacity-20");
    if (emptyState) emptyState.classList.add("hidden");
  } else {
    element.removeAttribute("src");
    if (emptyState) {
      element.classList.add("hidden");
      emptyState.classList.remove("hidden");
    } else {
      element.classList.add("opacity-20");
    }
  }
}

let toastTimer = null;
function showToast(message, kind = "pending") {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  const colorClass = kind === "success"
    ? "bg-emerald-950 border-emerald-500/50 text-emerald-200"
    : kind === "error"
      ? "bg-rose-950 border-rose-500/50 text-rose-200"
      : "bg-slate-900 border-cyan-500/50 text-cyan-200";
  toast.className = `fixed right-5 bottom-5 z-[90] max-w-sm rounded-lg border px-4 py-3 text-sm shadow-2xl ${colorClass}`;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.add("hidden"), kind === "error" ? 6000 : 3500);
}

// ==============================================================================
// QUẢN LÝ TAB & DANH SÁCH CƯ DÂN ĐĂNG KÝ TRƯỚC (RESIDENTS MANAGEMENT)
// ==============================================================================
let currentTab = "sessions";
let allVehicles = [];

function switchTab(tab) {
  currentTab = tab;
  const btnSessions = document.getElementById("btn-tab-sessions");
  const btnResidents = document.getElementById("btn-tab-residents");
  const viewSessions = document.getElementById("view-sessions");
  const viewResidents = document.getElementById("view-residents");
  const toolbarSessions = document.getElementById("sessions-toolbar");
  const toolbarResidents = document.getElementById("residents-toolbar");

  if (tab === "sessions") {
    if (btnSessions) btnSessions.className = "px-4 py-2 rounded-xl text-xs font-bold transition flex items-center gap-2 whitespace-nowrap shrink-0 bg-cyan-600 text-white shadow-lg shadow-cyan-950/50";
    if (btnResidents) btnResidents.className = "px-4 py-2 rounded-xl text-xs font-bold transition flex items-center gap-2 whitespace-nowrap shrink-0 bg-slate-800 text-slate-400 hover:text-white hover:bg-slate-700";
    if (viewSessions) viewSessions.classList.remove("hidden");
    if (viewResidents) viewResidents.classList.add("hidden");
    if (toolbarSessions) toolbarSessions.classList.remove("hidden");
    if (toolbarResidents) toolbarResidents.classList.add("hidden");
  } else {
    if (btnResidents) btnResidents.className = "px-4 py-2 rounded-xl text-xs font-bold transition flex items-center gap-2 whitespace-nowrap shrink-0 bg-emerald-600 text-white shadow-lg shadow-emerald-950/50";
    if (btnSessions) btnSessions.className = "px-4 py-2 rounded-xl text-xs font-bold transition flex items-center gap-2 whitespace-nowrap shrink-0 bg-slate-800 text-slate-400 hover:text-white hover:bg-slate-700";
    if (viewResidents) viewResidents.classList.remove("hidden");
    if (viewSessions) viewSessions.classList.add("hidden");
    if (toolbarResidents) toolbarResidents.classList.remove("hidden");
    if (toolbarSessions) toolbarSessions.classList.add("hidden");
    loadVehicles();
  }
}

async function loadVehicles() {
  try {
    const res = await fetch("/api/vehicles");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    allVehicles = data.vehicles || [];
    const badge = document.getElementById("badge-resident-count");
    if (badge) badge.textContent = allVehicles.length;
    renderResidentsTable(allVehicles);
  } catch (err) {
    console.error("Loi fetch vehicles:", err);
    const badge = document.getElementById("badge-resident-count");
    if (badge && allVehicles.length === 0) badge.textContent = "–";
    const tbody = document.getElementById("residents-tbody");
    if (tbody && allVehicles.length === 0) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 7;
      cell.className = "p-6 text-center text-rose-300 font-sans";
      cell.textContent = "Không tải được danh sách cư dân và thẻ. Bấm Làm Mới để thử lại.";
      row.appendChild(cell);
      tbody.replaceChildren(row);
    }
  }
}

function renderResidentsTable(vehicles) {
  const tbody = document.getElementById("residents-tbody");
  if (!tbody) return;
  tbody.replaceChildren();

  if (!vehicles || vehicles.length === 0) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 7;
    cell.className = "p-6 text-center text-slate-400 font-sans";
    cell.textContent = "Chưa có cư dân hoặc thẻ nào được đăng ký trước. Bấm 'Đăng Ký Mới' để thêm.";
    row.appendChild(cell);
    tbody.appendChild(row);
    return;
  }

  vehicles.forEach((v, idx) => {
    const row = document.createElement("tr");
    row.className = "hover:bg-slate-900/60 transition";

    // 1. STT
    appendTextCell(row, idx + 1, "p-3 text-center text-slate-500 font-sans");
    // 2. Họ tên cư dân
    appendTextCell(row, v.owner_name || "--", "p-3 font-bold text-white font-sans");
    // 3. Biển số xe
    appendTextCell(row, v.license_plate || "--", "p-3 font-mono font-bold text-cyan-400");
    // 4. Mã UID
    appendTextCell(row, v.rfid_uid || "--", "p-3 font-mono text-emerald-300");

    // 5. Đối tượng (Cư dân / Thuê ngoài)
    const typeCell = document.createElement("td");
    typeCell.className = "p-3 font-sans";
    const typeBadge = document.createElement("span");
    typeBadge.className = v.is_resident
      ? "px-2 py-0.5 rounded text-[11px] font-semibold bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
      : "px-2 py-0.5 rounded text-[11px] font-semibold bg-amber-500/15 text-amber-300 border border-amber-500/30";
    typeBadge.textContent = v.is_resident ? "Cư Dân" : "Khách Thuê";
    typeCell.appendChild(typeBadge);
    row.appendChild(typeCell);

    // 6. Trạng thái (Hoạt động / Đã khóa)
    const statusCell = document.createElement("td");
    statusCell.className = "p-3 font-sans";
    const statusBadge = document.createElement("span");
    statusBadge.className = v.enabled
      ? "px-2 py-0.5 rounded text-[11px] font-semibold bg-cyan-500/15 text-cyan-300 border border-cyan-500/30"
      : "px-2 py-0.5 rounded text-[11px] font-semibold bg-rose-500/15 text-rose-300 border border-rose-500/30";
    statusBadge.textContent = v.enabled ? "Hoạt Động" : "Bị Khóa";
    statusCell.appendChild(statusBadge);
    row.appendChild(statusCell);

    // 7. Thao tác (Khóa/Mở, Sửa, Xóa)
    const actionsCell = document.createElement("td");
    actionsCell.className = "p-3 text-center space-x-1.5 whitespace-nowrap";

    // Nút Khóa / Mở
    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = v.enabled
      ? "p-1.5 rounded-lg bg-amber-500/15 hover:bg-amber-500 text-amber-300 hover:text-white border border-amber-500/30 transition text-xs"
      : "p-1.5 rounded-lg bg-emerald-500/15 hover:bg-emerald-500 text-emerald-300 hover:text-white border border-emerald-500/30 transition text-xs";
    toggleBtn.title = v.enabled ? "Khóa thẻ (Không cho qua cổng)" : "Kích hoạt lại thẻ";
    toggleBtn.innerHTML = v.enabled ? '<i class="fa-solid fa-lock"></i>' : '<i class="fa-solid fa-lock-open"></i>';
    toggleBtn.addEventListener("click", () => toggleVehicleStatus(v.vehicle_id, v.enabled, v.owner_name));
    actionsCell.appendChild(toggleBtn);

    // Nút Sửa
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "p-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500 text-cyan-300 hover:text-white border border-cyan-500/30 transition text-xs";
    editBtn.title = "Sửa thông tin cư dân";
    editBtn.innerHTML = '<i class="fa-solid fa-pen-to-square"></i>';
    editBtn.addEventListener("click", () => openEditResidentModal(v));
    actionsCell.appendChild(editBtn);

    // Nút Xóa
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "p-1.5 rounded-lg bg-rose-500/15 hover:bg-rose-500 text-rose-300 hover:text-white border border-rose-500/30 transition text-xs";
    delBtn.title = "Xóa thẻ cư dân khỏi hệ thống";
    delBtn.innerHTML = '<i class="fa-solid fa-trash"></i>';
    delBtn.addEventListener("click", () => deleteVehicle(v.vehicle_id, v.owner_name, v.license_plate));
    actionsCell.appendChild(delBtn);

    row.appendChild(actionsCell);
    tbody.appendChild(row);
  });
}

function filterResidents() {
  const query = (document.getElementById("resident-search-input").value || "").toLowerCase().trim();
  if (!query) {
    renderResidentsTable(allVehicles);
    return;
  }
  const filtered = allVehicles.filter(v => {
    const owner = (v.owner_name || "").toLowerCase();
    const plate = (v.license_plate || "").toLowerCase();
    const uid = (v.rfid_uid || "").toLowerCase();
    return owner.includes(query) || plate.includes(query) || uid.includes(query);
  });
  renderResidentsTable(filtered);
}

async function toggleVehicleStatus(vehicleId, currentEnabled, ownerName) {
  try {
    const res = await fetch(`/api/vehicles/${vehicleId}/toggle`, {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "X-Token": dashboardToken,
      },
      body: JSON.stringify({ enabled: !currentEnabled }),
    });
    if (res.ok) {
      const act = !currentEnabled ? "kích hoạt" : "khóa";
      showToast(`Đã ${act} thẻ cư dân ${ownerName}!`, "success");
      await loadVehicles();
    } else {
      showToast("Lỗi khi thay đổi trạng thái thẻ!", "error");
    }
  } catch (err) {
    showToast(`Lỗi: ${err.message}`, "error");
  }
}

function openEditResidentModal(v) {
  document.getElementById("edit-resident-id").value = v.vehicle_id;
  document.getElementById("edit-resident-owner").value = v.owner_name || "";
  document.getElementById("edit-resident-plate").value = v.license_plate || "";
  document.getElementById("edit-resident-uid").value = v.rfid_uid || "";
  document.getElementById("edit-resident-type").value = v.is_resident ? "1" : "0";
  document.getElementById("edit-resident-modal").classList.remove("hidden");
  document.getElementById("edit-resident-owner").focus();
}

function closeEditResidentModal() {
  document.getElementById("edit-resident-modal").classList.add("hidden");
}

async function submitEditResidentForm(e) {
  e.preventDefault();
  const vehicleId = document.getElementById("edit-resident-id").value;
  const owner = document.getElementById("edit-resident-owner").value.trim();
  const plate = document.getElementById("edit-resident-plate").value.trim().toUpperCase();
  const isResident = document.getElementById("edit-resident-type").value === "1";

  if (!owner || !plate) {
    showToast("Vui lòng nhập họ tên và biển số xe", "error");
    return;
  }

  try {
    const res = await fetch(`/api/vehicles/${vehicleId}`, {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "X-Token": dashboardToken,
      },
      body: JSON.stringify({
        owner_name: owner,
        license_plate: plate,
        is_resident: isResident,
      }),
    });

    if (res.ok) {
      showToast(`Đã cập nhật cư dân ${owner} thành công!`, "success");
      closeEditResidentModal();
      await loadVehicles();
    } else {
      const err = await res.json().catch(() => ({}));
      showToast(`Lỗi: ${err.detail || res.statusText}`, "error");
    }
  } catch (err) {
    showToast(`Lỗi kết nối: ${err.message}`, "error");
  }
}

async function deleteVehicle(vehicleId, ownerName, plate) {
  if (!confirm(`Xác nhận xóa thẻ cư dân "${ownerName}" (Biển số: ${plate}) khỏi hệ thống?\nThao tác này sẽ gỡ thẻ khỏi Whitelist của ESP32.`)) {
    return;
  }
  try {
    const res = await fetch(`/api/vehicles/${vehicleId}`, {
      method: "DELETE",
      headers: {
        "X-Token": dashboardToken,
      },
    });
    if (res.ok) {
      showToast(`Đã xóa thẻ cư dân ${ownerName} thành công!`, "success");
      await loadVehicles();
    } else {
      const err = await res.json().catch(() => ({}));
      showToast(`Lỗi xóa thẻ: ${err.detail || res.statusText}`, "error");
    }
  } catch (err) {
    showToast(`Lỗi kết nối: ${err.message}`, "error");
  }
}

// ==============================================================================
// QUẢN LÝ BIỂU PHÍ (TARIFF MANAGEMENT)
// ==============================================================================

const tariffUnits = {
  HOUR: { label: "giờ", example: "61 phút" },
  DAY: { label: "ngày", example: "25 giờ" },
  WEEK: { label: "tuần", example: "8 ngày" },
  MONTH: { label: "tháng", example: "31 ngày" },
};
let tariffPresets = {};
let tariffLoadSequence = 0;

function selectedTariffUnit() {
  return Object.keys(tariffUnits).find(unit => document.getElementById(`tariff-${unit}`).checked);
}

function tariffMoney(price) {
  return `${Number(price).toLocaleString("vi-VN")} đ`;
}

function validTariffPrice(price) {
  return Number.isSafeInteger(price) && price >= 1 && price <= 100000000;
}

function updateTariffExample() {
  const unit = tariffUnits[selectedTariffUnit()];
  const price = Number(document.getElementById("tariff-price").value);
  document.getElementById("tariff-example").textContent = unit && validTariffPrice(price)
    ? `Ví dụ gửi ${unit.example}, tính 2 ${unit.label} × ${tariffMoney(price)} = ${tariffMoney(price * 2)}.`
    : "";
}

async function openTariffModal() {
  const loadSequence = ++tariffLoadSequence;
  const result = document.getElementById("tariff-result");
  const current = document.getElementById("tariff-current");
  const effective = document.getElementById("tariff-effective");
  const options = document.getElementById("tariff-options");
  const price = document.getElementById("tariff-price");
  const save = document.getElementById("tariff-save");
  const history = document.getElementById("tariff-history");
  result.textContent = "";
  effective.textContent = "";
  current.textContent = "Đang tải…";
  history.replaceChildren();
  document.getElementById("tariff-versions").open = false;
  price.value = "";
  for (const unit of Object.keys(tariffUnits)) {
    document.getElementById(`tariff-${unit}`).checked = false;
    document.getElementById(`tariff-preset-${unit}`).textContent = "";
  }
  updateTariffExample();
  save.disabled = options.disabled = price.disabled = true;
  document.body?.classList.remove("sidebar-open");
  document.getElementById("nav-toggle")?.setAttribute("aria-expanded", "false");
  document.getElementById("tariff-modal").classList.remove("hidden");

  try {
    const res = await fetch("/api/tariff", {
      headers: { "X-Token": dashboardToken || DEFAULT_DASHBOARD_TOKEN },
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (loadSequence !== tariffLoadSequence) return;
    const rate = data.current;
    if (!tariffUnits[rate?.unit] || !validTariffPrice(rate.price_vnd) ||
        !Object.keys(tariffUnits).every(unit => validTariffPrice(data.presets?.[unit]))) {
      throw new Error("Dữ liệu đơn giá chưa hợp lệ");
    }
    tariffPresets = data.presets;
    for (const unit of Object.keys(tariffUnits)) {
      document.getElementById(`tariff-preset-${unit}`).textContent = tariffMoney(tariffPresets[unit]);
    }
    document.getElementById(`tariff-${rate.unit}`).checked = true;
    price.value = rate.price_vnd;
    current.textContent = `${tariffMoney(rate.price_vnd)}/${tariffUnits[rate.unit].label}`;
    effective.textContent = rate.effective_at ? `Từ ${formatVnDateTime(rate.effective_at)}` : "";
    updateTariffExample();
    for (const item of data.history || []) {
      const li = document.createElement("li");
      const value = document.createElement("strong");
      const time = document.createElement("span");
      value.textContent = `v${item.version_id} · ${tariffMoney(item.price_vnd)}/${tariffUnits[item.unit]?.label || item.unit}`;
      time.textContent = item.effective_at ? formatVnDateTime(item.effective_at) : "";
      li.appendChild(value);
      li.appendChild(time);
      history.appendChild(li);
    }
    save.disabled = options.disabled = price.disabled = false;
  } catch (err) {
    if (loadSequence !== tariffLoadSequence) return;
    current.textContent = "Chưa tải được";
    result.textContent = `Lỗi tải biểu phí: ${err.message}`;
    result.className = "text-sm text-rose-400";
  }
}

function closeTariffModal() {
  ++tariffLoadSequence;
  const modal = document.getElementById("tariff-modal");
  if (modal) modal.classList.add("hidden");
}

async function submitTariff() {
  const unit = selectedTariffUnit();
  const price = Number(document.getElementById("tariff-price").value);
  const resultEl = document.getElementById("tariff-result");
  const saveBtn = document.getElementById("tariff-save");

  if (!unit || !validTariffPrice(price)) {
    if (resultEl) {
      resultEl.textContent = "Đơn giá không hợp lệ (từ 1 đến 100.000.000 VNĐ)";
      resultEl.className = "text-sm text-rose-400";
    }
    return;
  }

  if (saveBtn) saveBtn.disabled = true;
  if (resultEl) {
    resultEl.textContent = "Đang lưu biểu phí...";
    resultEl.className = "text-sm text-amber-300";
  }

  try {
    const res = await fetch("/api/tariff", {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "X-Token": dashboardToken || DEFAULT_DASHBOARD_TOKEN,
      },
      body: JSON.stringify({ unit, price_vnd: price }),
    });

    if (res.ok) {
      if (resultEl) {
        resultEl.textContent = "Lưu biểu phí thành công!";
        resultEl.className = "text-sm text-emerald-400";
      }
      showToast(`Đã lưu biểu phí ${tariffMoney(price)}/${tariffUnits[unit].label}`, "success");
      closeTariffModal();
    } else {
      const err = await res.json().catch(() => ({}));
      if (resultEl) {
        resultEl.textContent = `Lỗi: ${err.detail || res.statusText}`;
        resultEl.className = "text-sm text-rose-400";
      }
    }
  } catch (err) {
    if (resultEl) {
      resultEl.textContent = `Lỗi kết nối: ${err.message}`;
      resultEl.className = "text-sm text-rose-400";
    }
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

function handleTariffUpdated(msg) {
  if (msg.tariff) {
    showToast(`Biểu phí mới v${msg.tariff.version_id} · ${tariffMoney(msg.tariff.price_vnd)}/${tariffUnits[msg.tariff.unit]?.label || msg.tariff.unit}`, "info");
  }
}

// ==============================================================================
// THỐNG KÊ, CHẨN ĐOÁN THIẾT BỊ, ĐỐI SOÁT OFFLINE, ĐÓNG PHIÊN THỦ CÔNG
// ==============================================================================
let lastIrFree = null;

// Số chỗ còn nhận lấy từ Backend (cùng con số quyết định LOT_FULL), không tự tính 4 - IR.
// Mất kết nối ESP32 thì không có dữ liệu ô đỗ thật, nên không hiển thị con số.
function renderAvailable(irFree) {
  lastIrFree = irFree;
  const free = document.getElementById("stat-available");
  const note = document.getElementById("stat-available-note");
  const usable = deviceConnected && backendAvailable !== null;
  if (free) free.textContent = usable ? String(backendAvailable) : "—";
  if (!note) return;
  if (!deviceConnected) note.textContent = "ESP32 mất kết nối";
  else if (irFree !== null && usable && irFree > backendAvailable) {
    note.textContent = `IR thấy ${irFree} ô trống; ${irFree - backendAvailable} xe vừa vào chưa đỗ`;
  } else note.textContent = "Backend tính, trừ xe vừa vào chưa đỗ";
}

async function loadConfig() {
  try {
    const res = await fetch("/api/config");
    if (!res.ok) return;
    const config = await res.json();
    if (Number.isInteger(config.total_slots) && config.total_slots > 0) {
      totalSlots = config.total_slots;
      const totalEl = document.getElementById("stat-total");
      if (totalEl) totalEl.textContent = String(totalSlots);
    }
  } catch (error) {
    console.warn("Khong tai duoc /api/config:", error);
  }
}

async function fetchStats() {
  try {
    const res = await fetch("/api/stats", { credentials: "same-origin" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const stats = await res.json();
    const revenue = document.getElementById("stat-revenue");
    const note = document.getElementById("stat-revenue-note");
    if (revenue) revenue.textContent = `${Number(stats.revenue_vnd || 0).toLocaleString("vi-VN")}đ`;
    if (note) note.textContent = `${stats.exits || 0} lượt ra · ${stats.entries || 0} lượt vào hôm nay`;
    if (typeof stats.available === "number") {
      backendAvailable = stats.available;
      renderAvailable(lastIrFree);
    }
    updateReconcileCount(Number(stats.to_reconcile || 0));
  } catch (error) {
    console.warn("Khong tai duoc thong ke:", error);
  }
}

function formatUptime(ms) {
  const totalMinutes = Math.floor(ms / 60000);
  const days = Math.floor(totalMinutes / 1440);
  const hours = Math.floor((totalMinutes % 1440) / 60);
  const minutes = totalMinutes % 60;
  if (days > 0) return `${days} ngày ${hours} giờ`;
  if (hours > 0) return `${hours} giờ ${minutes} phút`;
  return `${minutes} phút`;
}

function describeRssi(rssi) {
  if (rssi >= -60) return "mạnh";
  if (rssi >= -72) return "khá";
  if (rssi >= -82) return "yếu";
  return "rất yếu";
}

function updateDeviceDiagnostics(info) {
  const rssiEl = document.getElementById("device-rssi");
  const uptimeEl = document.getElementById("device-uptime");
  const queuedEl = document.getElementById("device-queued");
  const online = deviceConnected && info;
  const rssi = online && Number.isFinite(info.rssi) && info.rssi > -127 ? info.rssi : null;
  if (rssiEl) rssiEl.textContent = rssi === null ? "—" : `${rssi} dBm (${describeRssi(rssi)})`;
  if (uptimeEl) uptimeEl.textContent = online && Number.isFinite(info.uptime_ms) ? formatUptime(info.uptime_ms) : "—";
  if (queuedEl) {
    const queued = online && Number.isFinite(info.queued_events) ? info.queued_events : null;
    queuedEl.textContent = queued === null ? "—" : String(queued);
    queuedEl.classList?.toggle("diag-warn", Boolean(queued));
  }
}

function updateReconcileCount(count) {
  const badge = document.getElementById("nav-reconcile-count");
  if (!badge) return;
  badge.textContent = String(count);
  badge.classList.toggle("hidden", !count);
}

// Chuyển ISO có múi giờ sang giá trị cho <input type="datetime-local"> theo giờ máy này.
function toLocalInputValue(iso) {
  const date = iso ? new Date(iso) : null;
  if (!date || Number.isNaN(date.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function formatDateTime(iso) {
  const date = iso ? new Date(iso) : null;
  return date && !Number.isNaN(date.getTime())
    ? date.toLocaleString("vi-VN", { hour12: false }) : "chưa rõ";
}

async function loadReconcile() {
  const list = document.getElementById("reconcile-list");
  try {
    const res = await fetch("/api/reconcile", { credentials: "same-origin" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    reconcileSessions = Array.isArray(data.sessions) ? data.sessions : [];
    renderReconcile();
    updateReconcileCount(reconcileSessions.length);
  } catch (error) {
    console.warn("Khong tai duoc danh sach doi soat:", error);
    if (list) {
      const p = document.createElement("p");
      p.className = "reconcile-empty";
      p.textContent = "Không tải được danh sách đối soát. Kiểm tra kết nối Backend.";
      list.replaceChildren(p);
    }
  }
}

function renderReconcile() {
  const list = document.getElementById("reconcile-list");
  if (!list) return;
  if (!reconcileSessions.length) {
    const p = document.createElement("p");
    p.className = "reconcile-empty";
    p.textContent = "Không có phiên nào cần đối soát.";
    list.replaceChildren(p);
    return;
  }
  list.replaceChildren(...reconcileSessions.map(buildReconcileItem));
}

function buildReconcileItem(session) {
  const item = document.createElement("div");
  item.className = "reconcile-item";

  const info = document.createElement("div");
  info.className = "ri-info";
  const uid = document.createElement("b");
  uid.textContent = session.uid || "--";
  const plate = document.createElement("span");
  plate.textContent = `Biển vào: ${session.entry_plate || "không có"}`;
  const id = document.createElement("span");
  id.textContent = session.session_id;
  info.append(uid, plate, id);

  const makeField = (labelText, value) => {
    const label = document.createElement("label");
    label.textContent = labelText;
    const input = document.createElement("input");
    input.type = "datetime-local";
    input.value = value;
    label.appendChild(input);
    return { label, input };
  };
  const entry = makeField("Giờ vào thực tế", toLocalInputValue(session.entry_time));
  const exit = makeField("Giờ ra thực tế", toLocalInputValue(session.offline_received_at));

  const button = document.createElement("button");
  button.type = "button";
  button.className = "primary-button";
  button.textContent = "Tính phí & đóng";
  button.addEventListener("click", () => submitReconcile(session, entry.input, exit.input, button));

  const hint = document.createElement("div");
  hint.className = "ri-hint";
  hint.textContent = session.offline_received_at
    ? `ESP32 gửi bù sự kiện ra lúc ${formatDateTime(session.offline_received_at)}; giờ ra thực tế không muộn hơn mốc này.`
    : "Không có mốc gửi bù: nhập giờ ra theo camera/nhật ký bảo vệ.";

  item.append(info, entry.label, exit.label, button, hint);
  return item;
}

async function submitReconcile(session, entryInput, exitInput, button) {
  if (!entryInput.value || !exitInput.value) {
    showToast("Cần nhập đủ giờ vào và giờ ra", "error");
    return;
  }
  const entry = new Date(entryInput.value);
  const exit = new Date(exitInput.value);
  if (Number.isNaN(entry.getTime()) || Number.isNaN(exit.getTime()) || exit < entry) {
    showToast("Giờ ra phải sau giờ vào", "error");
    return;
  }
  if (!confirm(`Đối soát phiên ${session.session_id}?\n\nVào: ${entry.toLocaleString("vi-VN")}\nRa: ${exit.toLocaleString("vi-VN")}\n\nPhí tính theo biểu phí lúc xe vào.`)) return;
  button.disabled = true;
  try {
    const res = await fetch(`/api/sessions/${encodeURIComponent(session.session_id)}/reconcile`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Token": dashboardToken },
      body: JSON.stringify({ entry_time: entry.toISOString(), exit_time: exit.toISOString() }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    showToast(`Đã đối soát, phí ${Number(data.session.fee || 0).toLocaleString("vi-VN")}đ`, "success");
    loadReconcile();
    fetchLogs();
    fetchStats();
  } catch (error) {
    showToast(`Không đối soát được: ${error.message}`, "error");
  } finally {
    button.disabled = false;
  }
}

function openForceCloseDialog(session) {
  if (document.getElementById("force-close-dialog")) return;
  const overlay = document.createElement("div");
  overlay.id = "force-close-dialog";
  overlay.className = "modal-backdrop";
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");

  const card = document.createElement("form");
  card.className = "dialog-card";
  const title = document.createElement("h2");
  title.textContent = "Đóng phiên gửi xe";
  const desc = document.createElement("p");
  desc.textContent = `Phiên ${session.session_id} · thẻ ${session.uid || "--"} · biển ${session.entry_plate || "không có"}. Dùng khi xe đã ra bằng mở cổng tay hoặc phiên bị tạo nhầm.`;

  const makeChoice = (value, text, checked) => {
    const label = document.createElement("label");
    label.className = "choice";
    const input = document.createElement("input");
    input.type = "radio";
    input.name = "close-mode";
    input.value = value;
    input.checked = checked;
    const span = document.createElement("span");
    span.textContent = text;
    label.append(input, span);
    return label;
  };
  const canCharge = Boolean(session.entry_time);
  const chargeChoice = makeChoice("charge", canCharge
    ? "Xe đã ra: thu phí tới thời điểm hiện tại (EXITED)"
    : "Thu phí: không khả dụng vì phiên không có giờ vào", canCharge);
  chargeChoice.querySelector("input").disabled = !canCharge;
  const cancelChoice = makeChoice("cancel", "Hủy phiên, không tính phí (đóng cưỡng bức)", !canCharge);

  const reason = document.createElement("textarea");
  reason.placeholder = "Lý do (bắt buộc, được ghi vào nhật ký)";
  reason.required = true;
  reason.minLength = 3;
  reason.maxLength = 200;

  const actions = document.createElement("div");
  actions.className = "dialog-actions";
  const cancelButton = document.createElement("button");
  cancelButton.type = "button";
  cancelButton.className = "secondary";
  cancelButton.textContent = "Quay lại";
  const submitButton = document.createElement("button");
  submitButton.type = "submit";
  submitButton.className = "danger";
  submitButton.textContent = "Đóng phiên";
  actions.append(cancelButton, submitButton);

  card.append(title, desc, chargeChoice, cancelChoice, reason, actions);
  overlay.appendChild(card);
  document.body.appendChild(overlay);
  reason.focus();

  const close = () => overlay.remove();
  cancelButton.addEventListener("click", close);
  overlay.addEventListener("click", (event) => { if (event.target === overlay) close(); });
  card.addEventListener("submit", async (event) => {
    event.preventDefault();
    const mode = card.querySelector("input[name=close-mode]:checked")?.value;
    if (!mode || reason.value.trim().length < 3) {
      showToast("Chọn cách đóng và nhập lý do (ít nhất 3 ký tự)", "error");
      return;
    }
    submitButton.disabled = true;
    try {
      const res = await fetch(`/api/sessions/${encodeURIComponent(session.session_id)}/close`, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Token": dashboardToken },
        body: JSON.stringify({ charge_fee: mode === "charge", reason: reason.value.trim() }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      const fee = data.session?.fee;
      showToast(mode === "charge"
        ? `Đã đóng phiên, phí ${Number(fee || 0).toLocaleString("vi-VN")}đ`
        : "Đã hủy phiên, không tính phí", "success");
      close();
      fetchLogs();
      fetchStats();
    } catch (error) {
      showToast(`Không đóng được phiên: ${error.message}`, "error");
      submitButton.disabled = false;
    }
  });
}
