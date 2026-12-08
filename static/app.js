"use strict";
const $ = id => document.getElementById(id);
let token = document.querySelector('meta[name="local-token"]').content;
const state = { stream: null, mode: "attendance", scanning: false, enrolling: false, savingEnrollment: false, ready: false, people: [], activeAttendance: null, viewedAttendance: null, attendanceBusy: false, scanSessionId: null, phoneCapture: null, streak: 0, candidate: null, generation: 0, cameraGeneration: 0, cameraStarting: false, scanAbort: null, attendanceSessionCount: 0, movementMode: "check_in" };
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let toastTimer;
const captureCanvas = document.createElement('canvas');
const trackingCanvas = document.createElement('canvas');
const liveTracker = new FaceTracker({
  video: $("video"), canvas: $("overlay"), capture: () => frame(trackingCanvas, 640, state.mode === 'enroll' ? .82 : .62),
  request: image => apiFrame("/api/analyze", { image, group: state.mode === 'attendance' || state.mode === 'verify' && !$("person-select").value }), onUpdate: updateCaptureControl, guide: () => state.mode === "attendance" && state.activeAttendance && state.movementMode === "automatic" ? { axis: $("crossing-axis").value, direction: $("entry-direction").value } : null, pause: () => document.hidden || state.savingEnrollment || state.scanning
});
let cancelEnrollment = false;
const recentCheckIns = new Map();
const enrollmentFilters = new window.EnrollmentFilters({ onChange: () => selectEnrollment() });

function toast(message) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4500);
}

const connectionIssues = new Set();
let offlineQueueCount = 0, offlineSyncing = false, lastOfflineCaptureAt = 0;
function renderConnectionStatus() {
  const banner = $('connection-status'); banner.hidden = !connectionIssues.size && !offlineQueueCount;
  if (offlineQueueCount) {
    banner.textContent = `${navigator.onLine === false ? 'Network offline.' : 'Connection restored.'} ${offlineQueueCount} recent attendance frame${offlineQueueCount === 1 ? ' is' : 's are'} held briefly on this tablet; expired frames are discarded.`;
  } else banner.textContent = navigator.onLine === false ? 'Network offline. Scanning will resume when the connection returns.' : 'Connection interrupted. Reconnecting automatically…';
}
function connectionStatus(channel, failed) {
  if (failed) connectionIssues.add(channel); else connectionIssues.delete(channel);
  renderConnectionStatus();
}
const transientError = error => window.IdentiqNetwork.transient(error);
async function refreshOfflineQueue() {
  try { offlineQueueCount = await window.IdentiqOfflineAttendance.count(); renderConnectionStatus(); } catch (error) { }
}
async function saveOfflineAttendance(payload) {
  if (!window.IdentiqOfflineAttendance || Date.now() - lastOfflineCaptureAt < 1000) return false;
  lastOfflineCaptureAt = Date.now();
  try {
    if (payload.image instanceof Blob) {
      const started = performance.now();
      const image = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(payload.image);
      });
      const capture_age_ms = payload.capture_age_ms + performance.now() - started;
      if (capture_age_ms > 1500) return false;
      payload = { ...payload, image, capture_age_ms };
    }
    offlineQueueCount = await window.IdentiqOfflineAttendance.add(payload); renderConnectionStatus();
    return true;
  } catch (error) { return false; }
}
async function syncOfflineAttendance() {
  if (offlineSyncing || state.scanning || navigator.onLine === false || !window.IdentiqOfflineAttendance) return;
  offlineSyncing = true; let synced = 0;
  try {
    for (const item of await window.IdentiqOfflineAttendance.entries()) {
      try {
        const queuedFor = Date.now() - item.queued_at, initialAge = item.payload.capture_age_ms;
        if (!Number.isFinite(queuedFor) || queuedFor < 0 || !Number.isFinite(initialAge) || initialAge < 0 || initialAge + queuedFor > 1500) {
          await window.IdentiqOfflineAttendance.remove([item.id]); continue;
        }
        await apiFrame('/api/recognize/group', { ...item.payload, capture_age_ms: initialAge + queuedFor });
        await window.IdentiqOfflineAttendance.remove([item.id]); synced++;
      } catch (error) {
        if (transientError(error)) break;
        // A finished session or expired sign-in must not leave biometric frames
        // on the tablet indefinitely.
        await window.IdentiqOfflineAttendance.remove([item.id]);
      }
    }
  } finally {
    offlineSyncing = false; await refreshOfflineQueue();
    if (synced) { await refreshAttendance().catch(() => { }); toast(`${synced} offline attendance capture${synced === 1 ? '' : 's'} verified.`); }
  }
}
let refreshingToken = null, signingOut = false;
async function refreshClientToken() {
  if (!refreshingToken) refreshingToken = api('/api/client-context').then(context => { token = context.token; return token; }).finally(() => refreshingToken = null);
  return refreshingToken;
}
function expiredSession() {
  if (signingOut) return; signingOut = true; window.sharedRoom?.shutdown(); stopCamera(); window.location.assign('/?expired=1');
}
function compactFrameForm(data) {
  const { image, images, ...metadata } = data;
  const form = new FormData();
  form.append('payload', JSON.stringify(metadata));
  for (const frame of images || [image]) {
    if (frame instanceof Blob) {
      form.append('image', frame, 'frame.jpg');
      continue;
    }
    const raw = atob(frame.slice(frame.indexOf(',') + 1));
    const bytes = new Uint8Array(raw.length);
    for (let index = 0; index < raw.length; index++) bytes[index] = raw.charCodeAt(index);
    form.append('image', new Blob([bytes], { type: 'image/jpeg' }), 'frame.jpg');
  }
  return form;
}
function apiFrame(path, data, signal, onScan) { return api(path, 'POST', data, signal, false, true, onScan); }
async function api(path, method = "GET", data, signal, refreshed = false, frameUpload = false, onScan) {
  try {
    const headers = { "X-Local-Token": token };
    let upload = data;
    if (frameUpload && data.image instanceof Blob && !data.images) {
      const { image, ...metadata } = data;
      upload = image;
      headers['Content-Type'] = image.type === 'application/vnd.identiq.vp9' ? image.type : 'image/jpeg';
      headers['X-Identiq-Frame'] = JSON.stringify(metadata);
    } else if (frameUpload && onScan && data.images?.every(image => image instanceof Blob)) {
      const { images, ...metadata } = data;
      upload = new Blob(images);
      headers['Content-Type'] = 'application/vnd.identiq.jpeg-burst';
      headers['X-Identiq-Frame'] = JSON.stringify({...metadata, image_sizes: images.map(image => image.size)});
    } else if (frameUpload) {
      upload = compactFrameForm(data);
    }
    const body = await window.IdentiqNetwork.request(path, { method, body: upload, rawBody: frameUpload, signal, onScan, headers, timeoutMs: path.startsWith("/api/enroll") ? 60000 : 10000 });
    connectionStatus('api', false); return body;
  } catch (error) {
    if (error.status === 401) { expiredSession(); throw error; }
    if (error.status === 403 && error.code === 'invalid_token' && !refreshed) {
      await refreshClientToken();
      if (signal?.aborted) throw Object.assign(new Error('Scan cancelled.'), { code: 'cancelled' });
      return api(path, method, data, signal, true, frameUpload, onScan);
    }
    if (transientError(error)) connectionStatus('api', true);
    throw error;
  }
}

function updateCaptureControl() {
  $("capture").disabled = !state.stream || !state.ready || state.enrolling || liveTracker.readyStreak < 2 || !$("enroll-person").value;
}

let rosterButtonsBusy = false, rosterSelectsBusy = false;
function updateRosterControls() {
  const buttonsBusy = !!state.attendanceBusy;
  const selectsBusy = buttonsBusy || !!state.enrolling;
  if (buttonsBusy !== rosterButtonsBusy) {
    rosterButtonsBusy = buttonsBusy;
    document.querySelectorAll('#attendance-roster button').forEach(button => {
      button.disabled = buttonsBusy || button.dataset.unavailable === 'true';
    });
  }
  if (selectsBusy !== rosterSelectsBusy) {
    rosterSelectsBusy = selectsBusy;
    document.querySelectorAll('#attendance-roster select').forEach(select => { select.disabled = selectsBusy; });
  }
}

function updateControls() {
  $("attendance-flow").disabled = $("fullscreen-flow").disabled = state.enrolling || state.attendanceBusy;
  $("fullscreen-flow").value = $("attendance-flow").value = state.movementMode;
  $("direction-settings").hidden = state.movementMode !== "automatic";
  $("movement-instructions").textContent = state.movementMode === "automatic" ? "Keep your face clear while crossing the line. Movement requires a confirmed identity and a clear crossing." : state.movementMode === "check_out" ? "Exit camera mode: confirm your face across fresh frames to check out after a recorded arrival." : "Entry camera mode: a clear, high-confidence match can check you in immediately. Hold still if more frames are needed.";
  updateRosterControls();
  $("delete-attendance").disabled = state.attendanceBusy || state.enrolling || !state.attendanceSessionCount;
  $("fullscreen-scan").hidden = state.mode !== "attendance" || !state.activeAttendance;
  $("fullscreen-scan").disabled = state.attendanceBusy || state.enrolling || !state.stream || !state.ready;
  $("fullscreen-scan").textContent = state.scanning && state.scanSessionId ? "Pause attendance scan" : "Start movement scan";
  $("start-session").disabled = state.attendanceBusy || state.enrolling || !!state.activeAttendance || !state.people.length;
  $("session-name").disabled = state.attendanceBusy || !!state.activeAttendance;
  $("attendance-scan").disabled = state.attendanceBusy || state.enrolling || !state.stream || !state.ready || !state.activeAttendance;
  $("end-session").disabled = state.attendanceBusy || state.enrolling;
  $("attendance-tab").disabled = state.enrolling;
  $("recognize").disabled = !state.stream || !state.ready || !state.people.some(person => person.compatible_samples > 0) || state.enrolling;
  updateCaptureControl();
  $("stop-camera").disabled = !state.stream && !state.cameraStarting;
  $("stop-camera").textContent = state.cameraStarting && !state.stream ? "Cancel connection" : "Turn off camera";
  $("start-camera").disabled = !!state.stream || state.cameraStarting;
  const switchCamera = $("switch-camera");
  switchCamera.disabled = !state.stream || state.cameraStarting || state.enrolling || state.savingEnrollment;
  switchCamera.textContent = state.cameraFacing === "environment" ? "Use front camera" : "Use rear camera";
  $("person-select").disabled = state.scanning;
  $("verify-tab").disabled = state.enrolling;
  $("enroll-tab").disabled = state.enrolling;
  $("person-name").disabled = $("enroll-person").disabled = state.enrolling;
  for (const id of ["enroll-grade", "enroll-section", "enroll-search"]) $(id).disabled = state.enrolling;
  $("consent").disabled = state.enrolling;
  $("add-person").disabled = state.enrolling;
  $("laptop-source").disabled = $("iphone-source").disabled = state.enrolling;
  $("iphone-file").disabled = $("iphone-target").disabled = $("iphone-consent").disabled = state.enrolling;
  $("import-iphone").disabled = state.enrolling || !state.ready || !state.phoneCapture || !$("iphone-target").value;
  window.sharedRoom?.renderControls();
}

function result(title, detail, kind = "", score = null) {
  for (const prefix of ["result", "attendance-result"]) {
    const panel = $(prefix), heading = $(`${prefix}-title`), description = $(`${prefix}-detail`), icon = $(`${prefix}-icon`);
    const classes = `result ${kind}`, symbol = kind === "matched" ? "✓" : kind === "warning" ? "!" : "⌁";
    if (panel.className !== classes) panel.className = classes;
    if (heading.textContent !== title) heading.textContent = title;
    if (description.textContent !== detail) description.textContent = detail;
    if (icon.textContent !== symbol) icon.textContent = symbol;
  }
  const scoreRow = $("score-row");
  if (scoreRow.hidden !== (score === null)) scoreRow.hidden = score === null;
  if (score !== null) $("score-value").textContent = `${score.toFixed(3)}${Number.isFinite(state.matchThreshold) ? ` / threshold ${state.matchThreshold.toFixed(3)}` : ''}`;
}

function clearBox() {
  recentCheckIns.clear();
  $("camera-names").replaceChildren(); $("camera-names").hidden = true;
  liveTracker.highlight(null, false);
}

function drawBox(box, matched, name) {
  liveTracker.highlightGroup([{ box, matched, label: name }]);
  showCameraNames(name ? [{ name, detail: matched ? "Verified" : "Confirming match", matched }] : []);
}

function frame(canvas = captureCanvas, maxSide = 960, jpegQuality = .86, binary = false, encoder = null, cameraFrame = null) {
  const video = $("video");
  if (!state.stream || !cameraFrame && (!video.videoWidth || video.readyState < 2)) throw new Error("The camera is not ready yet.");
  const source = cameraFrame || video;
  const sourceWidth = cameraFrame?.displayWidth || video.videoWidth;
  const sourceHeight = cameraFrame?.displayHeight || video.videoHeight;
  const ratio = Math.min(1, maxSide / sourceWidth, maxSide / sourceHeight);
  const width = Math.round(sourceWidth * ratio), height = Math.round(sourceHeight * ratio);
  if (binary && encoder) {
    return encoder(source, width, height, jpegQuality, () => encodeCanvasFrame(canvas, source, width, height, jpegQuality, true));
  }
  return encodeCanvasFrame(canvas, source, width, height, jpegQuality, binary);
}

function encodeCanvasFrame(canvas, video, width, height, jpegQuality, binary) {
  if (canvas.width !== width || canvas.height !== height) { canvas.width = width; canvas.height = height; }
  canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
  if (binary && typeof canvas.toBlob === 'function') {
    return new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", jpegQuality));
  }
  const image = canvas.toDataURL("image/jpeg", jpegQuality);
  return image.length > 1900000 ? canvas.toDataURL("image/jpeg", .70) : image;
}

async function startCamera(switchTo) {
  if (state.cameraStarting || state.stream) return;
  state.cameraStarting = true; const cameraGeneration = ++state.cameraGeneration;
  $("camera-label").textContent = "CONNECTING"; updateControls();
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error("Camera capture requires localhost or HTTPS. Open http://localhost:8080 on the laptop to share its camera.");
    const preferred = state.cameraFacing || (state.mode === "attendance" ? "environment" : "user");
    const openCamera = facingMode => navigator.mediaDevices.getUserMedia({
      audio: false,
      video: { facingMode, width: { ideal: 1920 }, height: { ideal: 1080 }, frameRate: { ideal: state.attendanceCaptureIntervalMs === 17 ? 60 : 30 } }
    });
    let stream;
    let requested = switchTo || preferred;
    try {
      stream = await openCamera(switchTo ? { exact: switchTo } : { ideal: preferred });
    } catch (error) {
      if (!switchTo || cameraGeneration !== state.cameraGeneration) throw error;
      requested = preferred;
      stream = await openCamera({ ideal: preferred });
      if (cameraGeneration === state.cameraGeneration) toast("Could not switch cameras. The previous camera has been restored.");
    }
    if (cameraGeneration !== state.cameraGeneration) { stream.getTracks().forEach(track => track.stop()); return; }
    state.cameraFacing = stream.getVideoTracks()[0]?.getSettings?.().facingMode || requested;
    state.stream = stream; $("video").srcObject = stream;
    await $("video").play();
    if (cameraGeneration !== state.cameraGeneration) return;
    $("video").classList.add("on");
    $("camera-empty").hidden = true;
    $("viewfinder").classList.add("live");
    $("camera-dot").classList.remove("off");
    $("camera-label").textContent = "CAMERA CONNECTED";
    $("feed-resolution").textContent = `${$("video").videoWidth} × ${$("video").videoHeight}`;
    $("enroll-message").textContent = "Select a school record, confirm permission, then capture five samples.";
    result(state.people.length ? "Camera ready" : "No enrolled faces yet", !state.people.length ? "Open Enroll to save your first face." : state.mode === "attendance" ? state.activeAttendance ? "Start attendance scan to mark people present." : "Start a session to take attendance." : "Choose a person or recognize anyone enrolled.");
    for (const track of state.stream.getVideoTracks()) track.onended = () => stopCamera();
    liveTracker.start();
  } catch (error) {
    if (cameraGeneration !== state.cameraGeneration) return;
    const messages = { NotAllowedError: "Camera access was denied. Allow camera access in your browser’s site settings, then try again.", NotFoundError: "No camera found. Connect a webcam and try again.", NotReadableError: "Your camera is busy. Close other apps using it and try again." };
    if (state.stream) stopCamera();
    const message = messages[error.name] || error.message;
    toast(message); result("Camera unavailable", message, "warning");
  } finally { if (cameraGeneration === state.cameraGeneration) state.cameraStarting = false; updateControls(); }
}

function stopScan() {
  state.scanAbort?.abort(); state.scanAbort = null;
  state.scanning = false; cameraWakeLock?.release().catch(() => { }); cameraWakeLock = null;
  state.scanSessionId = null;
  showGroupResults.lastPass = null;
  state.generation++;
  state.streak = 0;
  state.candidate = null;
  $("recognize").textContent = "Start recognition";
  $("attendance-scan").textContent = "Start movement scan";
  $("feed-label").textContent = "LIVE PREVIEW";
  clearBox(); updateControls();
  $("scan-face-results").replaceChildren(); $("scan-face-results").hidden = true;
  window.sharedRoom?.localStopped();
  setTimeout(() => syncOfflineAttendance(), 0);
}

function stopCamera() {
  window.sharedRoom?.release();
  state.cameraGeneration++; state.cameraStarting = false;
  cancelEnrollment = true;
  liveTracker.stop();
  stopScan();
  if (state.stream) state.stream.getTracks().forEach(track => track.stop());
  state.stream = null;
  $("video").srcObject = null;
  $("video").classList.remove("on");
  $("camera-empty").hidden = false;
  $("viewfinder").classList.remove("live");
  $("camera-label").textContent = "CAMERA OFF";
  $("camera-dot").classList.add("off");
  $("feed-resolution").textContent = "— × —";
  result("Ready when you are", "Enable your camera to begin.");
  updateControls();
}

function setMode(mode) {
  if (state.enrolling) return;
  stopScan(); state.mode = mode; liveTracker.invalidate();
  if (mode !== "attendance") window.sharedRoom?.release();
  for (const current of ["attendance", "verify", "enroll"]) {
    $(`${current}-panel`).hidden = current !== mode;
    $(`${current}-tab`).classList.toggle("active", current === mode);
    $(`${current}-tab`).setAttribute("aria-selected", String(current === mode));
  }
  $("camera-hint").textContent = mode === "enroll" ? "One person only. Look forward, then turn slightly between samples." : `Up to ${$("camera-hint").dataset.maxFaces} faces together. Keep every face clear and facing the camera.`;
  updateControls();
}

async function refreshPeople() {
  const selected = $("person-select").value;
  state.people = (await api("/api/people")).people;
  document.dispatchEvent(new CustomEvent('people-refreshed', { detail: state.people }));
  $("people-count").textContent = state.people.length;
  const chosenClass = $('session-class').value;
  $('session-class').replaceChildren(new Option('All registered classes', ''));
  for (const name of [...new Set(state.people.map(p => p.class_name).filter(Boolean))].sort()) $('session-class').add(new Option(name, name));
  $('session-class').value = chosenClass;
  enrollmentFilters.refresh(state.people);
  const year = $("session-year").value; $("session-year").replaceChildren(new Option("All years", ""));
  for (const value of [...new Set(state.people.map(person => person.academic_year).filter(Boolean))].sort()) $("session-year").add(new Option(value, value));
  $("session-year").value = year;
  $("person-select").replaceChildren(new Option("Recognize anyone enrolled", ""));
  state.people.filter(person => person.compatible_samples > 0).forEach(person => $("person-select").add(new Option(person.name, person.id)));
  if (state.people.some(person => String(person.id) === selected)) $("person-select").value = selected;
  $("people-list").replaceChildren();
  if (!state.people.length) {
    const empty = document.createElement("div"); empty.className = "directory-empty";
    empty.innerHTML = "<strong>No school records yet.</strong><p>Add a school record, then enroll their face.</p>";
    $("people-list").append(empty);
  }
  for (const person of state.people) {
    const row = document.createElement("div"); row.className = "person-row";
    const avatar = document.createElement("div"); avatar.className = "avatar";
    avatar.textContent = person.name.split(/\s+/u).slice(0, 2).map(part => Array.from(part)[0]).join("").toUpperCase();
    const info = document.createElement("div"); info.className = "person-info";
    const name = document.createElement("strong"); name.textContent = person.name;
    const meta = document.createElement("p");
    const enrollment = person.compatible_samples ? `${person.compatible_samples} ArcFace samples` : person.samples ? 'Re-enroll for ArcFace' : 'No face samples';
    meta.textContent = `ID ${String(person.id).padStart(3, "0")} · ${enrollment}${person.iphone_samples ? " · iPhone added" : ""} · Added ${new Date(person.created_at).toLocaleDateString(undefined, { month: "short", day: "numeric" })}`;
    info.append(name, meta);
    const school = document.createElement('p'); school.textContent = [person.person_type === 'staff' ? `Staff · ${person.employee_code}` : person.student_id && `Admission: ${person.student_id}`, person.class_name, person.academic_year].filter(Boolean).join(' · '); info.append(school);
    const edit = document.createElement('button'); edit.className = 'text-button'; edit.textContent = 'Edit details'; edit.setAttribute('aria-label', `Edit details for ${person.name}`); edit.onclick = () => openStudentProfile(person);
    const status = document.createElement("span"); status.className = "person-status"; status.textContent = person.compatible_samples ? 'FACE ENROLLED' : person.samples ? 'RE-ENROLL REQUIRED' : 'AWAITING FACE';
    const remove = document.createElement("button"); remove.className = "text-button"; remove.textContent = "Remove"; remove.setAttribute("aria-label", `Remove ${person.name}`);
    remove.onclick = () => askDelete(person);
    const capture = document.createElement('button'); capture.className = 'text-button'; capture.textContent = person.compatible_samples ? 'Enroll face' : person.samples ? 'Re-enroll face' : 'Enroll face'; capture.hidden = person.compatible_samples > 0; capture.onclick = () => { setMode('enroll'); setSource('laptop'); enrollmentFilters.select(person); $('enroll-panel').scrollIntoView({ behavior: 'smooth', block: 'center' }); };
    row.append(avatar, info, status, capture, edit, remove); $("people-list").append(row);
  }
  updateControls();
}
window.addEventListener('database-merged', () => refreshPeople().catch(error => toast(error.message)));

function createWalkbyLog() {
  const list = $("walkby-events");
  const clock = new Intl.DateTimeFormat(undefined, {
    hour: '2-digit', minute: '2-digit', second: '2-digit', fractionalSecondDigits: 3,
  });
  let session, pass = 0, previous = '', firstCapture = 0;
  return {
    start(id) {
      if (session !== id) {
        list.replaceChildren();
        session = id;
        pass = 0;
      }
      previous = '';
    },
    record(capturedAt, lines, movementSaved = false, timing = {}) {
      const message = lines.join(' · ');
      if (message === previous) return;
      if (!previous) {
        pass++;
        firstCapture = capturedAt;
      }
      previous = message;
      const row = document.createElement('li');
      const time = clock.format(performance.timeOrigin + capturedAt);
      row.textContent = `${time} · Pass ${pass} · ${message || 'No face in frame'}`;
      if (movementSaved) {
        const captureMs = Math.round(capturedAt - firstCapture);
        const responseMs = Math.round(performance.now() - firstCapture);
        row.textContent += ` · matching frame +${captureMs} ms, saved response +${responseMs} ms from first detected frame`;
        if (Number.isFinite(timing.captureWaitMs) && Number.isFinite(timing.processingMs)) {
          row.textContent += ` · held before upload ${Math.round(timing.captureWaitMs)} ms · server request ${Math.round(timing.processingMs)} ms`;
          if (Number.isFinite(timing.uploadMs)) row.textContent += ` including ${Math.round(timing.uploadMs)} ms upload`;
        }
      }
      list.prepend(row);
      if (list.children.length > 100) list.lastElementChild.remove();
    },
  };
}
const walkbyLog = createWalkbyLog();

function videoConfig(width, height) {
  return {codec:'vp09.00.40.08', width, height, bitrateMode:'quantizer', framerate:30, latencyMode:'realtime'};
}
async function supportsVideo(config) {
  if (typeof VideoEncoder !== 'function' || typeof VideoFrame !== 'function' ||
      Math.min(config.width, config.height) < 80 || Math.max(config.width,config.height) > 1920)
    return false;
  try { return (await VideoEncoder.isConfigSupported(config)).supported; }
  catch (error) { return false; }
}
function sharedVideoEncoder(signal) {
  let encoder = null, pending = null, sequence = 0, width, height;
  const frames = new Map();
  let useJpeg = false;
  function release(frame) {
    clearTimeout(frames.get(frame));
    if (frames.delete(frame)) frame.close();
  }
  function finish(value, error) {
    if (!pending) return;
    const current = pending;
    pending = null;
    clearTimeout(current.timer);
    if (error) current.reject(error);
    else current.resolve(value);
  }
  function reset(error) {
    finish(undefined, error || new Error('Video encoding reset.'));
    if (encoder && encoder.state !== 'closed') encoder.close();
    encoder = null;
  }
  signal.addEventListener('abort', () => {
    reset();
    for (const frame of frames.keys()) release(frame);
  }, {once:true});

  function jpeg(frame) {
    const canvas = document.createElement('canvas');
    const scale = Math.min(1, 1920 / Math.max(frame.displayWidth, frame.displayHeight));
    const width = Math.round(frame.displayWidth * scale), height = Math.round(frame.displayHeight * scale);
    return encodeCanvasFrame(canvas, frame, width, height, .78, true);
  }

  return {
    get sequence() { return sequence; },
    get enabled() { return !useJpeg; },
    has(frame) { return frames.has(frame); },
    disable() { useJpeg = true; reset(); },
    jpeg,
    reset,
    capture(source, capturedAt) {
      const frame = new VideoFrame(source, {timestamp:Math.round(capturedAt*1000)});
      if (frames.size === 12) release(frames.keys().next().value);
      frames.set(frame, setTimeout(() => release(frame), 1500));
      return frame;
    },
    async encode(frame) {
      if (!frames.has(frame) || signal.aborted) return;
      clearTimeout(frames.get(frame));
      frames.delete(frame);
      const keyFrame = !encoder || frame.displayWidth !== width || frame.displayHeight !== height;
      try {
        if (useJpeg) return await jpeg(frame);
        if (keyFrame) {
          reset();
          width = frame.displayWidth;
          height = frame.displayHeight;
          encoder = new VideoEncoder({
            output(chunk) {
              const bytes = new Uint8Array(chunk.byteLength);
              chunk.copyTo(bytes);
              finish(new Blob([bytes], {type:'application/vnd.identiq.vp9'}));
            },
            error: reset
          });
          const config = videoConfig(width, height);
          if (!await supportsVideo(config))
            throw new Error('Video encoder configuration is unsupported.');
          encoder.configure(config);
        }
        const output = new Promise((resolve,reject) => {
          pending = {resolve,reject,timer:setTimeout(() => reset(new Error('Video packet timed out.')),750)};
        });
        try {
          encoder.encode(frame,{keyFrame,vp9:{quantizer:80}});
        } catch (error) {
          reset(error);
        }
        sequence++;
        return await output;
      } catch (error) {
        reset();
        if (signal.aborted) throw error;
        useJpeg = true;
        return await jpeg(frame);
      } finally {
        frame.close();
      }
    }
  };
}

async function scan(attendanceSessionId = null, sharedExecution = false) {
  if (attendanceSessionId && !sharedExecution && window.sharedRoom) return window.sharedRoom.toggleScan();
  if (state.scanning) { const attendanceScan = !!state.scanSessionId; stopScan(); result(attendanceScan ? "Attendance scan paused" : "Recognition paused", "Start again when you’re ready."); return; }
  state.scanning = true; maintainCameraAwake();
  const scanAbort = new AbortController(); state.scanAbort = scanAbort;
  state.scanSessionId = attendanceSessionId;
  if (attendanceSessionId) walkbyLog.start(attendanceSessionId);
  const scannerId = sharedExecution ? window.sharedRoom.snapshot.scanner_id : crypto.randomUUID();
  const sharedContext = sharedExecution ? window.sharedRoom.scanContext() : {};
  const group = !!attendanceSessionId || !$("person-select").value;
  const groupStreaks = new Map();
  const generation = ++state.generation;
  let failures = 0;
  const attendancePayload = (image, captureAgeMs) => ({ image, capture_age_ms: captureAgeMs, person_id: null, ...sharedContext, attendance_session_id: attendanceSessionId, scanner_id: scannerId, attendance_action: state.movementMode, crossing_axis: $("crossing-axis").value, entry_direction: $("entry-direction").value });
  // Retain camera detail for smaller faces; frame() never upscales the source.
  const rapidCheckIn = !!attendanceSessionId && state.attendanceCaptureIntervalMs === 17 && state.movementMode === 'check_in';
  const camera = $('video');
  const videoSupported = sharedExecution && rapidCheckIn && state.sharedVideo &&
    await supportsVideo(videoConfig(camera.videoWidth, camera.videoHeight));
  if (scanAbort.signal.aborted || generation !== state.generation) return;
  const videoEncoder = videoSupported ? sharedVideoEncoder(scanAbort.signal) : null;
  const jpegEncoder = rapidCheckIn ? window.IdentiqScan.adaptiveJpeg(scanAbort.signal) : null;
  const captureSize = window.IdentiqScan.captureSize(rapidCheckIn);
  // Capture while inference runs so a walking person can still be confirmed.
  // Keep a small, chronological, in-memory buffer and discard old images.
  const latestIdle = videoEncoder !== null;
  let verifiedEmpty = false;
  const pendingFrames = window.IdentiqScan.faceBuffer(); let lastCapturedAt = -Infinity;
  const uploadBudget = window.IdentiqScan.uploadBudget();
  const video = $('video');
  const frameClock = window.IdentiqScan.frameClock(video, scanAbort.signal, attendanceSessionId ? bufferFrame : null);
  const maxCaptureAgeMs = 1500;
  let lastVideoTime = -1;
  let lastMediaTime, lastCameraTimestamp;
  const cameraFrames = rapidCheckIn && window.IdentiqScan.cameraFrames(state.stream.getVideoTracks?.()[0], scanAbort.signal,
    () => bufferFrame(undefined, 'track'));
  let compactCanvas, lastSubmittedAt = -Infinity;
  const isNewFrame = (mediaTime, videoTime = video.currentTime) => {
    const cameraFrame = cameraFrames && cameraFrames.current(performance.now());
    if (cameraFrame) return cameraFrame.timestamp !== lastCameraTimestamp;
    return Number.isFinite(mediaTime)
      ? mediaTime !== lastMediaTime : !Number.isFinite(videoTime) || videoTime !== lastVideoTime;
  };
  const captureFresh = mediaTime => {
    const now = performance.now();
    const cameraFrame = cameraFrames && cameraFrames.current(now);
    const capturedAt = cameraFrame ? cameraFrames.arrivedAt : now;
    const maxSide = captureSize.next(capturedAt, video, cameraFrame, uploadBudget.constrained || latestIdle);
    frameClock?.captured();
    lastCapturedAt = capturedAt;
    lastVideoTime = video.currentTime;
    if (cameraFrame) lastCameraTimestamp = cameraFrame.timestamp;
    if (Number.isFinite(mediaTime)) lastMediaTime = mediaTime;
    // Keep sampling each camera frame for motion while a confirmed empty
    // scene is stable. Periodic compact and full-frame checks still run.
    if (captureSize.stillEmpty && !connectionIssues.has('api')) {
      if (frameClock && maxSide === 512 && capturedAt - lastSubmittedAt < 100) return null;
      if (uploadBudget.constrained && pendingFrames.hasRecentIdle(capturedAt, maxSide)) return null;
    }
    lastSubmittedAt = capturedAt;
    if (sharedExecution && captureSize.enteredScene) window.sharedRoom?.prioritizeEntry?.(now);
    // Preserve the full-size backing buffer when capture briefly goes compact.
    const canvas = maxSide < 1920 && Math.max(video.videoWidth, video.videoHeight) > maxSide
      ? (compactCanvas ??= document.createElement('canvas')) : captureCanvas;
    if (videoEncoder) {
      const image = videoEncoder.capture(cameraFrame || video, capturedAt);
      return {image, capturedAt, maxSide:1920, enteredScene:captureSize.enteredScene, stillEmpty:captureSize.stillEmpty, sampledStill:captureSize.sampledStill};
    }
    const jpeg = frame(canvas, maxSide, captureSize.jpegQuality(), true, jpegEncoder, cameraFrame);
    const image = attendanceSessionId && jpeg instanceof Promise ? new Promise((resolve, reject) => {
      // A stalled encoder must not hold up the scan beyond the server's
      // capture-age limit. Abort also releases an outstanding encode wait.
      const finish = (callback, value) => {
        clearTimeout(timer);
        scanAbort.signal.removeEventListener('abort', expire);
        callback(value);
      };
      const expire = () => finish(resolve, undefined);
      const timer = setTimeout(expire, Math.max(0, capturedAt + maxCaptureAgeMs - performance.now()));
      scanAbort.signal.addEventListener('abort', expire, {once:true});
      jpeg.then(data => finish(resolve, data), error => finish(reject, error));
    }) : jpeg;
    return {image, capturedAt, maxSide, enteredScene:captureSize.enteredScene, stillEmpty:captureSize.stillEmpty};
  };
  let bufferEncodings = 0, prioritizeEntryUntil = -Infinity;
  let idleRequestInFlight = false, wakeForEntry = null;
  const captureIntervalMs = state.attendanceCaptureIntervalMs || 205;
  async function bufferFrame(mediaTime, origin = 'display') {
    if (!state.scanning || generation !== state.generation || !state.stream || connectionIssues.has('api')) return;
    const now = performance.now();
    // One queued frame can confirm a provisional entry. Leave CPU time for
    // the entry already being recognized before encoding further backups.
    if (now < prioritizeEntryUntil && pendingFrames.has(now)) return;
    const sinceCapture = now - lastCapturedAt;
    const late = rapidCheckIn && sinceCapture >= captureIntervalMs * 2;
    const watchEntry = origin === 'track' && rapidCheckIn && captureSize.watchingEntry(now);
    if (bufferEncodings >= (late || watchEntry ? 2 : 1)) return;
    if (!watchEntry && sinceCapture < captureIntervalMs - Math.min(15, captureIntervalMs / 4)) return;
    const videoTime = video.currentTime;
    if (!isNewFrame(mediaTime, videoTime)) return;
    if (origin === 'timer' && (!late || !Number.isFinite(videoTime))) return;
    try {
      const captured = captureFresh(mediaTime);
      if (!captured) return;
      captured.encoding = captured.image instanceof Promise;
      pendingFrames.push(captured);
      if (origin !== 'display') frameClock?.buffered();
      if (captured.encoding) {
        bufferEncodings++;
        try {
          captured.image = await captured.image;
        } finally {
          captured.encoding = false;
          bufferEncodings--;
        }
      }
      if (captured.image && (captured.enteredScene || captured.entryFollowup)) wakeForEntry?.();
    } catch (error) { }
  }
  // Some browsers advance the video without delivering a timely frame callback.
  const bufferTimer = attendanceSessionId && (!frameClock || rapidCheckIn)
    ? setInterval(frameClock ? () => bufferFrame(undefined, 'timer') : bufferFrame, captureIntervalMs) : null;
  const offlineTimer = attendanceSessionId && !sharedExecution ? setInterval(async () => {
    if (!connectionIssues.has('api')) return;
    try {
      const captured = captureFresh();
      const image = await captured?.image;
      if (image && generation === state.generation) await saveOfflineAttendance(attendancePayload(image, Math.max(0, performance.now() - captured.capturedAt)));
    } catch (error) { }
  }, 1000) : null;
  $("recognize").textContent = "Pause recognition";
  if (attendanceSessionId) $("attendance-scan").textContent = "Pause attendance scan";
  $("feed-label").textContent = attendanceSessionId ? "TAKING ATTENDANCE" : "RECOGNIZING";
  updateControls();
  let deferredFrame = null;
  try {
    while (state.scanning && generation === state.generation && state.stream) {
      let recognitionPayload = null;
      let retryFrame = null;
      let capturedAt = null;
      let nextScanDelay = attendanceSessionId ? 40 : 100;
      try {
        const selected = $("person-select").value;
        let captured = deferredFrame && performance.now() - deferredFrame.capturedAt <= maxCaptureAgeMs ? deferredFrame : null;
        deferredFrame = null;
        if (attendanceSessionId && !captured) captured = pendingFrames.take(performance.now(), false, latestIdle && verifiedEmpty);
        if (!captured) {
          const mediaTime = await frameClock?.ready();
          if (!state.scanning || generation !== state.generation) break;
          captured = pendingFrames.take(performance.now(), false, latestIdle && verifiedEmpty);
          // A notification can arrive after a timer capture or with the same
          // media timestamp. Wait for another frame before encoding again.
          if (!captured && frameClock && !isNewFrame(mediaTime)) {
            frameClock.captured();
            continue;
          }
          captured ??= captureFresh(mediaTime);
          if (!captured) continue;
        }
        capturedAt = captured.capturedAt;
        const dequeueAt = performance.now();
        const captures = [captured];
        const quietSharedProbe = sharedExecution && rapidCheckIn && verifiedEmpty && !videoEncoder &&
          captured.stillEmpty && !captured.entryFollowup;
        if (attendanceSessionId && !videoEncoder) {
          // Send a fresh entry immediately. If it already waited behind an
          // earlier scan, send one ready backup with it on an uncongested link.
          // The server can recognize both while returning results in capture order.
          let burstLimit = 3;
          if (quietSharedProbe)
            burstLimit = 1;
          else if (rapidCheckIn && captured.enteredScene)
            burstLimit = !uploadBudget.constrained && dequeueAt - capturedAt >= 75 ? 2 : 1;
          while (captures.length < burstLimit) {
            const next = pendingFrames.take(dequeueAt, true);
            if (!next) break;
            if (rapidCheckIn && !uploadBudget.allows(captures.map(item => item.image), next.image)) {
              deferredFrame = next;
              break;
            }
            captures.push(next);
            if (rapidCheckIn && next.enteredScene) break;
          }
        }
        if (videoEncoder?.enabled && videoEncoder.has(captured.image))
          retryFrame = captured.image.clone();
        const images = videoEncoder ? [await videoEncoder.encode(captured.image)]
          : await Promise.all(captures.map(frame => frame.image));
        if (!state.scanning || generation !== state.generation) break;
        const requestStarted = performance.now();
        if (attendanceSessionId) {
          for (let index = captures.length - 1; index >= 0; index--) {
            if (images[index] === undefined || requestStarted - captures[index].capturedAt > maxCaptureAgeMs) {
              captures.splice(index, 1);
              images.splice(index, 1);
            }
          }
          if (!captures.length) continue;
          captured = captures[0];
          capturedAt = captured.capturedAt;
        }
        if (images.some(image => !image)) throw Object.assign(new Error('The camera could not capture a frame.'), { code: 'quality' });
        const image = images[0];
        let submittedAt = requestStarted;
        const captureAge = frame => Math.max(0, submittedAt - frame.capturedAt);
        recognitionPayload = attendanceSessionId ? attendancePayload(image, captureAge(captured)) : { image, person_id: selected ? Number(selected) : null };
        let upload = videoEncoder && image.type === 'application/vnd.identiq.vp9' ? {...recognitionPayload, video_sequence:videoEncoder.sequence} : recognitionPayload;
        if (captures.length > 1) {
          const { image, capture_age_ms, ...metadata } = recognitionPayload;
          upload = { ...metadata, images, capture_ages_ms: captures.map(captureAge) };
        }
        let rendered = 0;
        const renderScan = async (scan, index) => {
          if (!state.scanning || generation !== state.generation || !captures[index]) return;
          const frame = captures[index];
          liveTracker.accept(scan, images[index], frame.capturedAt, false);
          await showGroupResults(scan, groupStreaks, attendanceSessionId, frame.capturedAt, captureAge(frame));
        };
        let onScan;
        if (captures.length > 1 && rapidCheckIn) {
          onScan = async (scan, index) => {
            recognitionPayload = null;
            await renderScan(scan, index);
            rendered++;
          };
        }
        if (rapidCheckIn && captures.some(frame => frame.enteredScene))
          prioritizeEntryUntil = performance.now() + 80;
        let response;
        try {
          const endpoint = group ? "/api/recognize/group" : "/api/recognize";
          if (quietSharedProbe && !idleRequestInFlight) {
            deferredFrame = pendingFrames.readyEntry(performance.now(), true);
            if (deferredFrame) continue;
            // A periodic empty-doorway probe can still be in inference when a
            // walk-by arrives. Allow one entry ahead of it. The server checks
            // capture order before applying either result.
            idleRequestInFlight = true;
            const settled = apiFrame(endpoint, upload, scanAbort.signal)
              .then(data => ({data}), error => ({error}))
              .finally(() => { idleRequestInFlight = false; });
            const entry = new Promise(resolve => {
              wakeForEntry = () => {
                if (pendingFrames.readyEntry(performance.now())) resolve({entered: true});
              };
            });
            let first;
            try {
              wakeForEntry();
              first = await Promise.race([settled, entry]);
            } finally {
              wakeForEntry = null;
            }
            if (first.entered) {
              deferredFrame = pendingFrames.readyEntry(performance.now(), true);
              if (deferredFrame) continue;
              first = await settled;
            }
            if (first.error) throw first.error;
            response = first.data;
          } else {
            response = await apiFrame(endpoint, upload, scanAbort.signal, onScan);
          }
        } catch (error) {
          if (!retryFrame || error.code !== 'video_unavailable' ||
              generation !== state.generation || scanAbort.signal.aborted) {
            videoEncoder?.reset();
            throw error;
          }
          // The decoder rejected the packet before it reached attendance.
          // Reuse the captured pixels while their original timestamp is fresh.
          videoEncoder.disable();
          const jpeg = await videoEncoder.jpeg(retryFrame);
          submittedAt = performance.now();
          const age = captureAge(captured);
          if (!jpeg || age > maxCaptureAgeMs || generation !== state.generation) continue;
          images[0] = jpeg;
          response = await apiFrame('/api/recognize/group', attendancePayload(jpeg, age), scanAbort.signal);
        }
        if (!state.scanning || generation !== state.generation) break;
        prioritizeEntryUntil = -Infinity;
        const scans = response.scans || [response];
        const data = scans.at(-1);
        if (attendanceSessionId) uploadBudget.observe(data.upload_ms, images);
        verifiedEmpty = data.code === 'no_face' && data.faces?.length === 0;
        captureSize.observe(data, $("video"), captures.at(-1).maxSide, scans.length, uploadBudget.constrained || latestIdle);
        window.IdentiqScan?.record(data, performance.now() - requestStarted);
        nextScanDelay = window.IdentiqScan?.delay(data, !!attendanceSessionId, performance.now() - captures.at(-1).capturedAt, !!frameClock) ?? nextScanDelay;
        state.matchThreshold = data.threshold;
        failures = 0;
        if (group) {
          for (let index = rendered; index < scans.length; index++) {
            if (!state.scanning || generation !== state.generation) break;
            await renderScan(scans[index], index);
          }
          if (!state.scanning || generation !== state.generation) break;
          if (attendanceSessionId) pendingFrames.accept(data.faces, performance.now());
          const delay = attendanceSessionId && (deferredFrame || pendingFrames.has(performance.now())) ? 0 : nextScanDelay;
          if (delay) await sleep(delay);
          continue;
        }
        liveTracker.accept({status: 'ready', face_count: 1, box: data.box, landmarks: data.landmarks,
          quality: data.quality, message: data.message}, image, capturedAt, false);
        if (data.status === "matched") {
          state.streak = state.candidate === data.person.id ? state.streak + 1 : 1;
          state.candidate = data.person.id;
          const confirmed = state.streak >= 3;
          const detail = confirmed ? `Identity verified · Database ID ${data.person.id}` :
            `Provisional match · ${state.streak} of 3 consecutive matches`;
          result(data.person.name, detail, confirmed ? "matched" : "", data.similarity);
          drawBox(data.box, confirmed, data.person.name);
        } else {
          state.streak = 0; state.candidate = null;
          result({ unknown: "Unknown face", ambiguous: "Uncertain match", mismatch: "Identity mismatch", empty: "No enrolled faces" }[data.status] || "Try again", data.message, "warning", data.similarity ?? null);
          drawBox(data.box, false);
        }
      } catch (error) {
        if (!state.scanning || generation !== state.generation) break;
        deferredFrame = null;
        pendingFrames.clear();
        captureSize.reset();
        if (transientError(error)) {
          if (attendanceSessionId && recognitionPayload && !sharedExecution) {
            recognitionPayload.capture_age_ms = Math.max(0, performance.now() - capturedAt);
            const saved = recognitionPayload.capture_age_ms <= maxCaptureAgeMs && await saveOfflineAttendance(recognitionPayload);
            if (saved) result('Offline capture held briefly', 'Expired frames will be discarded if the connection does not return in time.');
          }
          clearBox(); groupStreaks.clear(); result('Reconnecting…', 'Scan remains enabled. Waiting for the server.');
          await sleep(Math.min(15000, 500 * 2 ** Math.min(++failures, 5))); continue;
        }
        if (error.code === 'shared_scan_stopped') { stopScan(); result("Shared scan paused", "Shared controls paused or changed the scan."); break; }
        state.streak = 0; state.candidate = null; clearBox();
        groupStreaks.clear(); showCameraNames([]); $("scan-face-results").replaceChildren(); $("scan-face-results").hidden = true;
        if (!group && capturedAt !== null)
          liveTracker.accept({status: 'adjust', face_count: 0, message: error.message}, null, capturedAt);
        result("Adjust your camera view", error.message, "warning");
        if (frameClock) nextScanDelay = 0;
        if (!["no_face", "multiple_faces", "blurry", "low_light", "too_small", "uncertain_detection", "quality"].includes(error.code)) { stopScan(); toast(error.message); break; }
      } finally {
        retryFrame?.close();
      }
      if (nextScanDelay) await sleep(nextScanDelay);
    }
  } finally {
    scanAbort.abort();
    frameClock?.close();
    if (bufferTimer) clearInterval(bufferTimer);
    if (offlineTimer) clearInterval(offlineTimer);
    pendingFrames.clear();
  }
}

async function showGroupResults(data, streaks, sessionId, capturedAt, captureWaitMs) {
  const seen = new Set(data.faces.filter(face => face.status === 'matched').map(face => face.person.id));
  for (const id of streaks.keys()) if (!seen.has(id)) streaks.delete(id);
  let confirmed = 0, confirming = 0; const newlyPresent = [], alreadyPresent = [], provisional = [], highlights = [], cameraNames = [];
  const logLines = [];
  const labels = {
    low_light: 'Low light', blurry: 'Blurry face', too_small: 'Face too far away',
    uncertain_detection: 'Face unclear', ambiguous: 'Uncertain match',
    unknown: 'Unknown face', empty: 'No face enrollments',
  };
  for (const face of data.faces) {
    let name = labels[face.code || face.status] || 'Face needs review';
    let detail = face.message || 'No attendance marked.', matched = false;
    if (face.status === 'unknown' && face.quality?.brightness < 40)
      detail = 'Low light. Face the camera with light in front of you.';
    if (face.status === 'matched') {
      name = face.person.name; streaks.set(face.person.id, (streaks.get(face.person.id) || 0) + 1);
      matched = sessionId ? ['present', 'checked_out'].includes(face.attendance.status) || face.attendance.campus_state === 'on_campus' && face.attendance.status === 'tracking' : streaks.get(face.person.id) >= 3;
      if (matched) { confirmed++; detail = sessionId ? face.attendance.status === 'manual_override' ? 'Present · staff correction' : face.attendance.campus_state === 'checked_out' ? 'Checked out' : 'Checked in' : 'Recognized'; }
      else if (!sessionId || face.attendance.status === 'confirming') { confirming++; }
      else detail = face.attendance.status === 'manual_override' ? `Staff marked ${face.attendance.attendance_status}. Camera status kept unchanged.` : face.attendance.message;
      if (!matched) {
        if (sessionId && face.attendance?.status === 'confirming') {
          detail = `Provisional match · ${face.attendance.confirmations} of ${face.attendance.required_confirmations} confirmations · ${face.attendance.attendance_status === 'present' ? 'already marked present in this session' : 'waiting to confirm'}`;
          provisional.push({name, count:face.attendance.confirmations,
            required:face.attendance.required_confirmations, present:face.attendance.attendance_status === 'present'});
        } else if (sessionId && face.attendance?.status === 'tracking') {
          detail = 'Identity confirmed · cross the line to record movement';
        } else if (!sessionId) {
          detail = `Provisional match · ${streaks.get(face.person.id)} of 3 fresh matches`;
        } else name = 'Face needs review';
      }
      if (sessionId && face.attendance.status === 'present' && !face.attendance.newly_moved &&
          face.attendance.campus_state === 'on_campus') {
        detail = 'Already checked in for this session';
        alreadyPresent.push(name);
      }
      if (face.attendance?.newly_moved || face.attendance?.newly_present) newlyPresent.push(`${name} ${face.attendance.action === 'check_out' ? 'checked out' : 'checked in'}`);
    }
    if (sessionId) {
      const movement = face.attendance;
      const outcome = movement?.newly_moved || movement?.newly_present
        ? (movement.action === 'check_out' ? 'Check-out saved' : 'Check-in saved')
        : movement?.status === 'confirming' ? detail : movement?.message || detail;
      logLines.push(face.person ? `${face.person.name} · ${outcome}` : name);
    }
    cameraNames.push({ id: face.person?.id, name, detail, matched, status: face.status });
    highlights.push({ box: face.box, matched, status: face.status, label: name });
  }
  if (sessionId) walkbyLog.record(capturedAt, logLines, newlyPresent.length > 0, {
    captureWaitMs, processingMs:data.processing_ms, uploadMs:data.upload_ms,
  });
  renderFaceRows($("scan-face-results"), cameraNames,
    person => `scan-face-row ${person.matched ? 'confirmed' : person.status === 'matched' ? 'confirming' : 'warning'}`);
  showCameraNames(cameraNames, sessionId);
  liveTracker.highlightGroup(highlights);
  const visible = cameraNames.length;
  if (newlyPresent.length || alreadyPresent.length) {
    showGroupResults.lastPass = {
      sessionId, at: performance.now(),
      text: newlyPresent.length ? newlyPresent.join(', ') : alreadyPresent.join(', '),
      detail: newlyPresent.length ? 'Attendance saved. Ready for the next person.' : 'Already checked in for this session.',
    };
  }
  if (!newlyPresent.length && !alreadyPresent.length && provisional.length === 1) {
    const pass = provisional[0];
    showGroupResults.lastPass = {
      sessionId, at: performance.now(), text: pass.name, incomplete: true,
      detail: `Last pass had ${pass.count} of ${pass.required} confirming frames. ${pass.present ? 'Already marked present in this session.' : 'No check-in saved.'}`,
    };
  } else if (seen.size && !newlyPresent.length && !alreadyPresent.length) {
    showGroupResults.lastPass = null;
  }
  const lastPass = showGroupResults.lastPass;
  if (sessionId && (!visible || newlyPresent.length || alreadyPresent.length) &&
      lastPass?.sessionId === sessionId && performance.now() - lastPass.at < 5000)
    result(lastPass.text, lastPass.detail, lastPass.incomplete ? 'warning' : 'matched');
  else
    result(visible ? `${confirmed} ${sessionId ? 'confirmed' : 'recognized'}` : 'Ready for the next person', visible ? `${confirming} confirming · ${visible - confirmed - confirming} need review` : state.movementMode === 'automatic' ? 'Waiting for an enrolled person to cross the line.' : 'Waiting for an enrolled person.', confirmed ? 'matched' : '');
  if (newlyPresent.length) {
    toast(newlyPresent.join(', '));
    const room = window.sharedRoom;
    // The server's shared-camera update refreshes this roster.
    const sharedRoster = room?.connected && room.source && state.viewedAttendance?.id === sessionId;
    if (!sharedRoster) refreshAttendance(sessionId).catch(error => { if (!transientError(error)) toast(error.message); });
  }
}

function renderFaceRows(holder, people, rowClass) {
  // Face boxes move every frame, but their result labels often stay the same.
  if (holder.hidden !== !people.length) holder.hidden = !people.length;
  if (holder.children.length === people.length && people.every((person, index) => {
    const row = holder.children[index];
    return row.className === rowClass(person) && row.children.length === 2 && row.children[0].textContent === person.name &&
      row.children[1].textContent === (person.detail ?? '');
  })) return;
  holder.replaceChildren(...people.map(person => {
    const row = document.createElement('div');
    row.className = rowClass(person);
    const name = document.createElement('strong'), detail = document.createElement('span');
    name.textContent = person.name;
    detail.textContent = person.detail;
    row.append(name, detail);
    return row;
  }));
}

async function enroll(event) {
  event.preventDefault();
  if (state.enrolling || !state.stream) return;
  const name = $("person-name").value.trim();
  const personId = Number($("enroll-person").value);
  if (!name || !personId || !$("consent").checked) return;
  stopScan(); state.enrolling = true; cancelEnrollment = false; $("cancel-capture").hidden = false; updateControls();
  const samples = [];
  const markers = [...document.querySelectorAll(".samples span")];
  markers.forEach((marker, i) => { marker.classList.remove("done"); marker.textContent = i + 1; });
  $("enroll-message").classList.remove("error");
  let completed = false;
  try {
    let lastAccepted = 0, lastSampleId = -1;
    let lastIssue = "Waiting for a stable face.";
    const deadline = performance.now() + 90000;
    while (samples.length < 5 && performance.now() < deadline) {
      if (cancelEnrollment || !state.stream) throw Object.assign(new Error("Capture cancelled. Your face patterns were not saved."), { code: "cancelled" });
      const current = liveTracker.analysis;
      if (!current) lastIssue = $("tracking-detail").textContent;
      if (current && performance.now() - current.time < 1400) {
        lastIssue = current.data.message;
        if (current.data.status === "ready" && liveTracker.readyStreak >= 2 && current.id !== lastSampleId && performance.now() - lastAccepted >= 800) {
          samples.push(current.image); lastSampleId = current.id; lastAccepted = performance.now();
          markers[samples.length - 1].classList.add("done"); markers[samples.length - 1].textContent = "✓";
        }
      }
      $("enroll-message").textContent = `${samples.length} / 5 samples captured. ${lastIssue} ${samples.length < 2 ? "Look straight ahead." : "Keep facing the camera; a slight turn is enough."}`;
      await sleep(100);
    }
    if (samples.length !== 5) throw new Error(`${samples.length} / 5 samples captured. ${lastIssue} Capture timed out; adjust the camera view and try again.`);
    if (cancelEnrollment || !state.stream) throw Object.assign(new Error("Capture cancelled. Your face patterns were not saved."), { code: "cancelled" });
    $("cancel-capture").hidden = true;
    state.savingEnrollment = true;
    $("enroll-message").textContent = "Saving face patterns to your local database. Keep this page open…";
    const saved = await api("/api/enroll", "POST", { name, person_id: personId, consent: true, images: samples });
    await refreshPeople();
    $("person-name").value = ""; $("consent").checked = false;
    $("enroll-message").textContent = `${saved.person.name} is enrolled. You can now recognize their face.`;
    toast(`${saved.person.name} enrolled successfully.`); completed = true;
  } catch (error) {
    $("enroll-message").textContent = error.message + (transientError(error) ? " Check this school record before capturing again; the server may have saved it." : ""); $("enroll-message").classList.add("error");

  } finally {
    samples.length = 0; state.enrolling = false; state.savingEnrollment = false; $("cancel-capture").hidden = true; clearBox(); updateControls();
    if (completed) { setMode("verify"); result("Enrollment complete", "Start recognition to retrieve the saved name."); }
  }
}

let deletePerson = null;
function askDelete(person) {
  if (state.enrolling) return;
  stopScan(); deletePerson = person;
  $("delete-description").textContent = `This removes ${person.name} and all their saved face patterns from this device. Saved attendance keeps their name and status.`;
  $("delete-dialog").showModal();
}
$("cancel-delete").onclick = () => $("delete-dialog").close();
$("confirm-delete").onclick = async () => {
  if (!deletePerson) return;
  $("confirm-delete").disabled = true;
  try { await api(`/api/people/${deletePerson.id}`, "DELETE"); await refreshPeople(); $("delete-dialog").close(); result("Directory updated", "Start recognition when you’re ready."); toast("Person and face patterns removed."); }
  catch (error) { toast(error.message); } finally { $("confirm-delete").disabled = false; }
};
function showCameraNames(people, sessionId = null) {
  if (sessionId) {
    const now = performance.now();
    for (const [id, item] of recentCheckIns) if (now - item.time > 3000) recentCheckIns.delete(id);
    for (const person of people) if (person.matched) recentCheckIns.set(person.id, { ...person, time: now });
    const current = new Set(people.map(person => person.id));
    people = [...people, ...Array.from(recentCheckIns.values()).filter(person => !current.has(person.id))];
  }
  renderFaceRows($("camera-names"), people.map(person => ({ ...person, name: displayName(person.name) })), person => `camera-name ${person.matched ? 'confirmed' : 'review'}`);
}
let nativeCameraFullscreen = false;
function cameraFullscreenElement() { return document.fullscreenElement || document.webkitFullscreenElement; }
function setCameraFullscreen(expanded) {
  document.querySelectorAll('.console > :not(#camera-card)').forEach(element => element.inert = expanded);
  $('camera-card').classList.toggle('camera-expanded', expanded); document.body.classList.toggle('camera-expanded-open', expanded);
  $('camera-fullscreen').textContent = expanded ? 'Exit fullscreen' : 'Fullscreen camera';
  $('camera-fullscreen').setAttribute('aria-pressed', String(expanded));
  requestAnimationFrame(() => liveTracker.render());
  if (!expanded) $('camera-fullscreen').focus();
}
async function closeCameraFullscreen() {
  if (cameraFullscreenElement() === $('camera-card')) {
    const exit = document.exitFullscreen || document.webkitExitFullscreen;
    try { if (exit) await exit.call(document); } catch (error) {/* The browser may already have exited. */ }
  }
  nativeCameraFullscreen = false; setCameraFullscreen(false);
}
$('camera-fullscreen').onclick = async () => {
  const card = $('camera-card');
  if (card.classList.contains('camera-expanded')) { await closeCameraFullscreen(); return; }
  setCameraFullscreen(true);
  try {
    if (card.requestFullscreen) { await card.requestFullscreen({ navigationUI: 'hide' }); nativeCameraFullscreen = true; }
    else if (card.webkitRequestFullscreen) { await card.webkitRequestFullscreen(); nativeCameraFullscreen = true; }
    else toast('This browser supports an expanded camera view only.');
  } catch (error) { toast('Browser fullscreen was unavailable. The camera view is expanded.'); }
  requestAnimationFrame(() => liveTracker.render());
};
for (const event of ['fullscreenchange', 'webkitfullscreenchange']) document.addEventListener(event, () => {
  if (cameraFullscreenElement() === $('camera-card')) { nativeCameraFullscreen = true; setCameraFullscreen(true); }
  else if (nativeCameraFullscreen) { nativeCameraFullscreen = false; setCameraFullscreen(false); }
});
document.addEventListener('keydown', event => { if (event.key === 'Escape' && $('camera-card').classList.contains('camera-expanded')) closeCameraFullscreen(); });
new ResizeObserver(() => liveTracker.render()).observe($("viewfinder"));
$("fullscreen-scan").onclick = () => { if (state.activeAttendance) scan(state.activeAttendance.id); };
$("start-camera").onclick = () => startCamera();
$("switch-camera").onclick = () => {
  if ($("switch-camera").disabled) return;
  const facing = state.cameraFacing === "environment" ? "user" : "environment";
  stopCamera();
  startCamera(facing);
};
$("stop-camera").onclick = stopCamera;
$("recognize").onclick = () => scan();
$("attendance-scan").onclick = () => { if (state.activeAttendance) scan(state.activeAttendance.id); };
$("attendance-tab").onclick = () => setMode("attendance");
$("enroll-form").onsubmit = enroll;
$("verify-tab").onclick = () => setMode("verify");
$("enroll-tab").onclick = () => setMode("enroll");
for (const mode of ["attendance", "verify", "enroll"]) {
  $(`${mode}-tab`).addEventListener("keydown", event => {
    if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      const modes = ["attendance", "verify", "enroll"];
      const target = event.key === "Home" ? "attendance" : event.key === "End" ? "enroll" : modes[(modes.indexOf(mode) + (event.key === "ArrowLeft" ? 2 : 1)) % 3];
      setMode(target); $(`${target}-tab`).focus();
    }
  });
}
$("person-select").onchange = () => { stopScan(); result("Ready to verify", "Start recognition to check the selected identity."); };
$("add-person").onclick = () => openStudentProfile();
function selectEnrollment() { const person = state.people.find(person => String(person.id) === $("enroll-person").value); $("person-name").value = person?.name || ""; updateControls(); }
$("enroll-person").onchange = selectEnrollment;

window.addEventListener("pagehide", stopCamera);
let cameraWakeLock = null;
async function maintainCameraAwake() {
  if (!navigator.wakeLock || document.hidden || !state.scanning || cameraWakeLock) return;
  try { cameraWakeLock = await navigator.wakeLock.request('screen'); cameraWakeLock.addEventListener('release', () => cameraWakeLock = null); } catch (error) { }
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) maintainCameraAwake(); });
async function initializeApp() {
  $("camera-dot").classList.add("off");
  try {
    const [status] = await Promise.all([
      api("/api/status"), refreshPeople(), refreshAttendance(), refreshOfflineQueue(),
    ]);
    state.ready = status.models_ready;
    state.sharedVideo = status.shared_video === true;
    state.attendanceCaptureIntervalMs = status.attendance_capture_interval_ms;
    if (!state.ready) { toast("Face models are missing. Run python scripts/download_models.py."); result("Setup needed", "Download the face models, then reload this page.", "warning"); }
    else if (status.reenrollment_required) { result("Re-enrollment required", `${status.reenrollment_required} profile${status.reenrollment_required === 1 ? '' : 's'} still use the previous model. Select each profile and enroll new face samples before scanning.`, "warning"); }
    else if (state.activeAttendance) result("Session in progress", "Enable the camera and start attendance scan to continue.");
    else if (state.people.length) result("Ready to take attendance", "Name your session, then click Start session.");
  } catch (error) {
    if (transientError(error)) { result('Reconnecting…', 'Waiting for the attendance laptop.'); setTimeout(initializeApp, 5000); }
    else { toast(error.message); result('Setup needs attention', error.message, 'warning'); }
  }
  updateControls();
}
window.addEventListener('online', () => { renderConnectionStatus(); setTimeout(() => syncOfflineAttendance(), 500); });
window.addEventListener('offline', renderConnectionStatus);

function setSource(source) {
  if (state.enrolling) return;
  stopScan();
  $("laptop-enroll").hidden = source !== "laptop";
  $("iphone-enroll").hidden = source !== "iphone";
  for (const current of ["laptop", "iphone"]) {
    $(`${current}-source`).classList.toggle("selected", current === source);
    $(`${current}-source`).setAttribute("aria-pressed", String(current === source));
  }
}
$("laptop-source").onclick = () => setSource("laptop");
$("iphone-source").onclick = () => setSource("iphone");
$("iphone-file").onchange = async () => {
  state.phoneCapture = null;
  $("iphone-message").classList.remove("error");
  try {
    const file = $("iphone-file").files[0];
    if (!file) { $("iphone-file-detail").textContent = "Uses the front TrueDepth camera."; return; }
    if (file.size > 11 * 1024 * 1024) throw new Error("Capture file is too large (maximum 11 MB).");
    const capture = JSON.parse(await file.text());
    if (capture?.format !== "identiq.capture" || capture.version !== 1 || typeof capture.name !== "string") throw new Error("Choose a capture file exported by the Identiq iPhone app.");
    state.phoneCapture = capture;
    $("iphone-file-detail").textContent = `${capture.name.slice(0, 80)} · ${Array.isArray(capture.samples) ? capture.samples.length : 0} samples`;
    $("iphone-message").textContent = "Ready to import. Select their school record to save phone samples.";
  } catch (error) {
    $("iphone-file-detail").textContent = "No valid file selected.";
    $("iphone-message").textContent = error.message;
    $("iphone-message").classList.add("error");
  } finally { updateControls(); }
};
$("iphone-form").onsubmit = async event => {
  event.preventDefault();
  if (!state.phoneCapture || !$("iphone-target").value || !$("iphone-consent").checked || state.enrolling) return;
  stopScan(); state.enrolling = true; state.savingEnrollment = true; updateControls();
  $("iphone-message").classList.remove("error");
  $("iphone-message").textContent = "Checking face samples and saving patterns…";
  let completed = false;
  try {
    const selected = $("iphone-target").value;
    const saved = await api("/api/enroll/iphone", "POST", { capture: state.phoneCapture, consent: true, person_id: selected ? Number(selected) : null });
    await refreshPeople();
    state.phoneCapture = null; $("iphone-file").value = ""; $("iphone-consent").checked = false;
    $("iphone-file-detail").textContent = "Uses the front TrueDepth camera.";
    $("iphone-message").textContent = "Phone samples saved.";
    toast(`Phone samples saved for ${saved.person.name}.`); completed = true;
  } catch (error) {
    $("iphone-message").textContent = error.message; $("iphone-message").classList.add("error");
  } finally {
    state.enrolling = false; state.savingEnrollment = false; updateControls();
    if (completed) { setMode("verify"); result("Phone enrollment saved", "Enable the laptop camera and start recognition."); }
  }
};

$("cancel-capture").onclick = () => { cancelEnrollment = true; };
$("show-mesh").onchange = () => liveTracker.render();

let attendanceRequest = 0, attendanceSignature = '', historySignature = '', rosterSignature = '', attendancePolling = false;
function mergeAttendanceRoster(previous, snapshot) {
  if (!snapshot?.roster_changes) return snapshot;
  const { roster_changes, movement_changes, ...detail } = snapshot;
  const changes = new Map(roster_changes.map(person => [person.id, person]));
  const roster = changes.size ? previous.roster.map(person => changes.get(person.id) ?? person) : previous.roster;
  if (movement_changes) {
    detail.movements = movement_changes.length ? [...movement_changes, ...previous.movements].slice(0, 200) : previous.movements;
  }
  return { ...detail, roster };
}

async function refreshAttendance(preferredId = null) {
  const requestId = ++attendanceRequest;
  const previous = state.viewedAttendance;
  const viewedId = preferredId ?? previous?.id;
  const base = previous?.id === viewedId ? previous?.roster_revision ?? '' : '';
  const latestMovement = previous?.movements?.[0]?.id ?? 0;
  const movementQuery = base && Number.isSafeInteger(latestMovement) ? `&movement_after=${latestMovement}` : '';
  const { sessions, session } = await api('/api/attendance/overview?history=compact&roster_base=' +
    encodeURIComponent(base) + (viewedId ? `&session_id=${viewedId}` : '') + movementQuery);
  if (requestId !== attendanceRequest) return;
  const detail = mergeAttendanceRoster(previous, session);
  state.attendanceSessionCount = sessions.length;
  state.activeAttendance = sessions.find(session => session.status === 'active') || null;
  const comparable = detail && { ...detail, roster: undefined, roster_revision: undefined };
  const signature = JSON.stringify(comparable);
  const nextHistorySignature = JSON.stringify(sessions);
  const sameHistory = nextHistorySignature === historySignature;
  const changes = session?.roster_changes;
  const nextRosterSignature = changes ? null : JSON.stringify(detail?.roster);
  const sameRoster = changes ? !changes.length : nextRosterSignature === rosterSignature;
  rosterSignature = nextRosterSignature;
  state.viewedAttendance = detail;
  if (signature === attendanceSignature && sameHistory && sameRoster) { updateControls(); return; }
  attendanceSignature = signature;
  const history = $('session-history');
  if (!sameHistory) {
    historySignature = nextHistorySignature;
    history.replaceChildren();
    if (!sessions.length) history.add(new Option('No sessions yet', ''));
    for (const item of sessions) {
      const date = new Date(item.started_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
      history.add(new Option(`${item.name} · ${date} · ${item.status === 'active' ? 'In progress' : 'Ended'}`, item.id));
    }
  }
  if (detail && history.value !== String(detail.id)) history.value = String(detail.id);
  $('session-form').hidden = !!state.activeAttendance;
  $('active-session').hidden = !state.activeAttendance;
  $('active-session-name').textContent = state.activeAttendance?.name || '';
  if (!$('session-name').value) $('session-name').value = `Attendance ${new Date().toLocaleDateString()}`;
  $('attendance-counts').hidden = $('roster-note').hidden = $('export-attendance').hidden = !detail;
  $('attendance-session-state').textContent = detail ? detail.status === 'active' ? 'IN PROGRESS' : 'ENDED' : '';
  $('roster-tools').hidden = $('campus-counts').hidden = $('movement-log').hidden = !detail;
  if (detail) { $('count-on-campus').textContent = detail.movement_counts.on_campus; $('count-checked-out').textContent = detail.movement_counts.checked_out; $('count-location-unknown').textContent = detail.movement_counts.unknown; }
  renderMovementLog(detail);
  renderRoster(detail, changes);
}

const rosterTime = new Intl.DateTimeFormat(undefined, {hour:'2-digit', minute:'2-digit', second:'2-digit'});
function rosterRow(session, person) {
  const row = document.createElement('tr'); row.dataset.recordId = person.id;
  const name = document.createElement('td'); name.textContent = person.name;
  const source = document.createElement('span'); source.className = 'attendance-source'; source.textContent = person.method === 'manual' ? 'Staff recorded' : person.method === 'camera' ? 'Camera check-in' : person.person_id === null ? 'Enrollment removed' : '';
  const school = document.createElement('span'); school.className = 'attendance-source'; school.textContent = [person.student_id || person.employee_code, person.class_name, person.academic_year].filter(Boolean).join(' · '); name.append(school, source);
  const status = document.createElement('td'); const select = document.createElement('select'); select.className = person.status; select.setAttribute('aria-label', `Attendance for ${person.name}`);
  for (const [value, label] of [['present', 'Present'], ['absent', 'Absent'], ...(session.status === 'active' ? [['pending', 'Not seen yet']] : [])]) select.add(new Option(label, value));
  select.value = person.status;
  select.disabled = state.attendanceBusy || state.enrolling;
  select.onchange = () => {
    const requested = select.value;
    select.value = person.status;
    correctAttendance(session.id, person.id, requested);
  };
  status.append(select);
  const seen = timestamp => timestamp ? rosterTime.format(new Date(timestamp)) : '—';
  const first = document.createElement('td'); first.className = 'attendance-time'; first.textContent = seen(person.checked_in_at);
  const last = document.createElement('td'); last.className = 'attendance-time'; last.textContent = seen(person.checked_out_at);
  const campus = document.createElement('td'); campus.textContent = ({ on_campus: 'Checked in', checked_out: 'Checked out', unknown: 'Not recorded', not_arrived: 'Not arrived' })[person.campus_state];
  const actions = document.createElement('td'); actions.className = 'movement-actions';
  for (const [action, label] of [['check_in', 'Check in'], ['check_out', 'Check out']]) { const button = document.createElement('button'); button.className = 'text-button'; button.textContent = label; button.setAttribute('aria-label', `${label} ${person.name}`); button.dataset.unavailable = String(session.status !== 'active' || (action === 'check_in' ? person.campus_state === 'on_campus' : person.campus_state !== 'on_campus')); button.disabled = state.attendanceBusy || button.dataset.unavailable === 'true'; button.onclick = () => askStaffMovement(session, person, action); actions.append(button); }
  row.append(name, status, first, last, campus, actions);
  return row;
}

function refreshRosterRow(session, person, row) {
  const signature = JSON.stringify([session.name, session.status, person]);
  if (row?.rosterSignature === signature) return row;
  const replacement = rosterRow(session, person);
  replacement.rosterSignature = signature;
  row?.replaceWith(replacement);
  return replacement;
}

function renderRoster(detail = state.viewedAttendance, changes) {
  const holder = $('attendance-roster');
  if (!detail) {
    holder.replaceChildren();
    const empty = document.createElement('p'); empty.className = 'directory-empty'; empty.textContent = 'Start a session to see the attendance roster.'; $('attendance-roster').append(empty);
  } else {
    for (const status of ['present', 'pending', 'absent']) $(`count-${status}`).textContent = detail.counts[status];
    $('export-attendance').href = `/api/attendance/sessions/${detail.id}/export.csv`;
    let body = holder.querySelector('tbody');
    if (!body || body.dataset.sessionId !== String(detail.id)) {
      const table = document.createElement('table'); table.className = 'attendance-table'; table.setAttribute('aria-label', 'Attendance roster');
      const head = document.createElement('thead'); head.innerHTML = '<tr><th>Person</th><th>Status</th><th>Check-in</th><th>Check-out</th><th>Campus record</th><th>Staff action</th></tr>'; table.append(head);
      body = document.createElement('tbody');
      body.dataset.sessionId = detail.id;
      table.append(body);
      holder.replaceChildren(table);
    }
    const query = $('roster-search').value.trim().toLocaleLowerCase(), filter = $('roster-filter').value;
    const session = {id: detail.id, name: detail.name, status: detail.status};
    if (changes && !query && !filter && body.rosterRows?.size === detail.roster.length &&
        body.rosterSession?.name === session.name && body.rosterSession?.status === session.status &&
        changes.every(person => body.rosterRows.has(String(person.id)))) {
      for (const person of changes) {
        const id = String(person.id);
        body.rosterRows.set(id, refreshRosterRow(session, person, body.rosterRows.get(id)));
      }
      updateControls();
      return;
    }
    const visible = detail.roster.filter(person => (!query || [person.name, person.student_id, person.employee_code, person.class_name, person.academic_year].join(' ').toLocaleLowerCase().includes(query)) && (!filter || person.status === filter));
    $('roster-matches').textContent = `${visible.length} of ${detail.roster.length} people`;
    const previous = new Map(Array.from(body.rows, row => [row.dataset.recordId, row]));
    const visibleIds = new Set(visible.map(person => String(person.id)));
    for (const [id, row] of previous) if (!visibleIds.has(id)) {
      row.remove();
      previous.delete(id);
    }
    let next = body.firstElementChild;
    for (const person of visible) {
      const id = String(person.id);
      const oldRow = previous.get(id);
      const row = refreshRosterRow(session, person, oldRow);
      if (oldRow === next) next = row;
      if (row !== next) body.insertBefore(row, next);
      next = row.nextElementSibling;
      previous.set(id, row);
    }
    body.rosterRows = previous;
    body.rosterSession = session;
    if (!visible.length) {
      const row = body.insertRow(), cell = row.insertCell();
      cell.colSpan = 6;
      cell.textContent = 'No people match your filters.';
    }
  }
  updateControls();
}
$('roster-search').oninput = () => renderRoster();
$('roster-filter').onchange = () => renderRoster();

$('session-form').onsubmit = async event => {
  event.preventDefault();
  if (state.attendanceBusy || state.activeAttendance) return;
  state.attendanceBusy = true; updateControls();
  try {
    const started = (await api('/api/attendance/sessions', 'POST', { name: $('session-name').value.trim(), class_name: $('session-class').value, person_type: $('session-type').value, academic_year: $('session-year').value })).session;
    await refreshAttendance(started.id);
    result('Attendance started', state.stream ? 'Start attendance scan to mark people present.' : 'Enable the camera, then start attendance scan.');
    toast(`${started.name} started.`);
  } catch (error) { toast(error.message); await refreshAttendance().catch(() => { }); }
  finally { state.attendanceBusy = false; updateControls(); }
};

$('session-history').onchange = async () => {
  stopScan();
  try { await refreshAttendance(Number($('session-history').value)); }
  catch (error) { toast(error.message); }
};

async function correctAttendance(sessionId, recordId, status) {
  if (state.attendanceBusy) return;
  state.attendanceBusy = true; updateControls();
  try {
    await api(`/api/attendance/sessions/${sessionId}/records/${recordId}`, 'PATCH', { status });
    await refreshAttendance(sessionId); toast('Attendance corrected.');
  } catch (error) { toast(error.message); await refreshAttendance(sessionId).catch(() => { }); }
  finally { state.attendanceBusy = false; updateControls(); }
}

$('end-session').onclick = async () => {
  if (!state.activeAttendance || state.attendanceBusy) return;
  stopScan();
  try {
    await refreshAttendance(state.activeAttendance.id);
    const current = state.viewedAttendance;
    if (!current || current.status !== 'active') return;
    $('end-session-description').textContent = `End “${current.name}”? ${current.counts.present} present. ${current.counts.pending} not seen yet will be marked Absent. You can correct the saved record afterwards. ${current.movement_counts.on_campus} check-ins have no departure recorded. Ending the session will not create check-outs.`;
    $('end-session-dialog').showModal();
  } catch (error) { toast(error.message); }
};
$('cancel-end-session').onclick = () => $('end-session-dialog').close();
$('confirm-end-session').onclick = async () => {
  if (!state.activeAttendance || state.attendanceBusy) return;
  const sessionId = state.activeAttendance.id; state.attendanceBusy = true; $('confirm-end-session').disabled = true; updateControls();
  try {
    const saved = (await api(`/api/attendance/sessions/${sessionId}/finish`, 'POST', {})).session;
    await refreshAttendance(sessionId); $('session-name').value = ''; $('end-session-dialog').close();
    result('Attendance saved', `${saved.counts.present} present · ${saved.counts.absent} absent. Review the roster or export CSV.`);
    toast('Session ended and attendance saved.');
  } catch (error) { toast(error.message); }
  finally { state.attendanceBusy = false; $('confirm-end-session').disabled = false; updateControls(); }
};
setInterval(() => {
  if (!window.sharedRoom?.connected && !document.hidden && !attendancePolling && !state.attendanceBusy && !state.enrolling && !document.activeElement?.matches('#attendance-roster select, #session-history, #summary-session-history')) { attendancePolling = true; refreshAttendance().catch(() => { }).finally(() => attendancePolling = false); }
}, 15000);

$('delete-attendance').onclick = () => {
  if (state.attendanceBusy || state.enrolling) return;
  stopScan(); $('delete-attendance-error').hidden = true; $('delete-attendance-dialog').showModal();
};
$('cancel-delete-attendance').onclick = () => $('delete-attendance-dialog').close();
$('confirm-delete-attendance').onclick = async () => {
  if (state.attendanceBusy) return;
  state.attendanceBusy = true; $('confirm-delete-attendance').disabled = true; $('cancel-delete-attendance').disabled = true; updateControls();
  try {
    await api('/api/attendance/sessions', 'DELETE', { confirmed: true });
    ++attendanceRequest; attendanceSignature = ''; historySignature = ''; rosterSignature = ''; state.viewedAttendance = null; state.activeAttendance = null; state.attendanceSessionCount = 0;
    $('roster-search').value = ''; $('roster-filter').value = ''; $('session-name').value = '';
    $('delete-attendance-dialog').close();
    await refreshAttendance(); result('Attendance cleared', 'Start a new session when you are ready.'); toast('All attendance deleted.');
  } catch (error) { $('delete-attendance-error').textContent = error.message; $('delete-attendance-error').hidden = false; }
  finally { state.attendanceBusy = false; $('confirm-delete-attendance').disabled = false; $('cancel-delete-attendance').disabled = false; updateControls(); }
};
$('delete-attendance-dialog').addEventListener('cancel', event => { if (state.attendanceBusy) event.preventDefault(); });

function setMovementMode(mode) { if (window.sharedRoom?.snapshot?.source_id) { window.sharedRoom.configure(mode, $('crossing-axis').value, $('entry-direction').value); return; } stopScan(); recentCheckIns.clear(); state.movementMode = mode; updateControls(); liveTracker.render(); result('Movement mode changed', 'Start the scan when the entry/exit direction is correct.'); }
$('attendance-flow').onchange = event => setMovementMode(event.target.value);
$('fullscreen-flow').onchange = event => setMovementMode(event.target.value);
for (const id of ['crossing-axis', 'entry-direction']) $(id).onchange = () => {
  if (window.sharedRoom?.snapshot?.source_id) { window.sharedRoom.configure(state.movementMode, $('crossing-axis').value, $('entry-direction').value); return; }
  stopScan(); if (id === 'crossing-axis') { const vertical = $('crossing-axis').value === 'y'; $('entry-direction').options[0].textContent = vertical ? 'Top → bottom' : 'Left → right'; $('entry-direction').options[1].textContent = vertical ? 'Bottom → top' : 'Right → left'; } liveTracker.render();
};
function renderMovementLog(detail) {
  const holder = $('movement-log');
  if (!detail) {
    holder.replaceChildren();
    holder.movementRows = null;
    return;
  }
  if (!holder.movementRows || !detail.movements.length) {
    const heading = document.createElement('h3');
    heading.textContent = 'Movement history';
    holder.replaceChildren(heading);
    holder.movementRows = new Map();
    if (!detail.movements.length) {
      const empty = document.createElement('p');
      empty.className = 'message';
      empty.textContent = 'No arrivals or departures recorded yet.';
      holder.append(empty);
      holder.movementRows = null;
      return;
    }
  }
  const previous = holder.movementRows, rows = new Map();
  let next = holder.firstElementChild.nextElementSibling;
  for (const event of detail.movements) {
    const signature = JSON.stringify([event.name, event.action, event.source, event.occurred_at, event.note]);
    let row = previous.get(event.id);
    if (row?.movementSignature !== signature) {
      const replacement = document.createElement('p');
      replacement.className = 'movement-log-row';
      replacement.movementSignature = signature;
      const name = document.createElement('strong'), text = document.createElement('span');
      name.textContent = event.name;
      text.textContent = `${event.action.replaceAll('_', ' ')} · ${event.source} · ${new Date(event.occurred_at).toLocaleString()}${event.note ? ' · ' + event.note : ''}`;
      replacement.append(name, text);
      if (row === next) next = replacement;
      row?.replaceWith(replacement);
      row = replacement;
    }
    if (row !== next) holder.insertBefore(row, next);
    next = row.nextElementSibling;
    rows.set(event.id, row);
  }
  for (const [id, row] of previous) if (!rows.has(id)) row.remove();
  holder.movementRows = rows;
}
let staffMovement = null;
function askStaffMovement(session, person, action) { stopScan(); staffMovement = { session: session.id, record: person.id, action }; $('staff-movement-heading').textContent = action === 'check_out' ? 'Record check-out' : 'Record check-in'; $('staff-movement-description').textContent = `${person.name} · ${session.name}. Verify the movement before saving.`; $('staff-movement-note').value = ''; $('staff-movement-error').hidden = true; $('staff-movement-dialog').showModal(); }
$('cancel-staff-movement').onclick = () => $('staff-movement-dialog').close();
$('staff-movement-form').onsubmit = async event => {
  event.preventDefault(); if (!staffMovement || state.attendanceBusy) return; state.attendanceBusy = true; $('confirm-staff-movement').disabled = true; updateControls();
  try { await api(`/api/attendance/sessions/${staffMovement.session}/records/${staffMovement.record}/movement`, 'POST', { action: staffMovement.action, note: $('staff-movement-note').value.trim() }); await refreshAttendance(staffMovement.session); $('staff-movement-dialog').close(); toast('Student movement recorded.'); }
  catch (error) { $('staff-movement-error').textContent = error.message; $('staff-movement-error').hidden = false; }
  finally { state.attendanceBusy = false; $('confirm-staff-movement').disabled = false; updateControls(); }
};

$('iphone-target').onchange = updateControls;
$('session-type').onchange = () => { const staff = $('session-type').value === 'staff'; $('session-class').disabled = $('session-year').disabled = staff; if (staff) { $('session-class').value = ''; $('session-year').value = ''; } };

initializeApp();
