// camera_recorder.js - Continuous getUserMedia + MediaRecorder + storage/lifecycle safety

(function (global) {
    const PREFERRED_MIME_TYPES = [
        "video/webm;codecs=vp8,opus",
        "video/webm;codecs=vp9,opus",
        "video/webm;codecs=h264,opus",
        "video/webm;codecs=vp8",
        "video/webm;codecs=vp9",
        "video/webm",
        "video/mp4;codecs=avc1,mp4a",
        "video/mp4",
    ];

    function pickSupportedMimeType() {
        if (typeof global.MediaRecorder === "undefined") {
            return null;
        }
        if (typeof global.MediaRecorder.isTypeSupported !== "function") {
            return "";
        }
        for (const mime of PREFERRED_MIME_TYPES) {
            if (global.MediaRecorder.isTypeSupported(mime)) {
                return mime;
            }
        }
        return "";
    }

    class CameraRecorderController {
        constructor(options = {}) {
            this.videoMemory = options.videoMemory;
            this.previewEl = options.previewEl || null;
            this.cameraSelectEl = options.cameraSelectEl || null;
            this.onStatusChange = options.onStatusChange || (() => {});
            this.onStorageUpdate = options.onStorageUpdate || (() => {});
            this.onError = options.onError || (() => {});

            this.stream = null;
            this.mediaRecorder = null;
            this.mimeType = "";
            this.isRecording = false;
            this.storageTimer = null;
            this._pendingFlushResolvers = [];
            this._lastStorageAlertLevel = "ok";
        }

        async requestPersistentStorage() {
            if (navigator.storage && typeof navigator.storage.persist === "function") {
                try {
                    return await navigator.storage.persist();
                } catch (_) {
                    return false;
                }
            }
            return false;
        }

        async startCameraAndRecording(matchId, deviceId = null) {
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                throw new Error(
                    "Camera API unavailable. On Android Chrome over LAN, open CricScorer using HTTPS."
                );
            }
            if (typeof global.MediaRecorder === "undefined") {
                throw new Error("MediaRecorder is not supported in this browser.");
            }

            await this.requestPersistentStorage();

            const videoConstraints = deviceId
                ? {
                      deviceId: { exact: deviceId },
                      width: { ideal: 1280 },
                      height: { ideal: 720 },
                      frameRate: { ideal: 24, max: 30 },
                  }
                : {
                      facingMode: { ideal: "environment" },
                      width: { ideal: 1280 },
                      height: { ideal: 720 },
                      frameRate: { ideal: 24, max: 30 },
                  };

            let stream;
            try {
                stream = await navigator.mediaDevices.getUserMedia({
                    video: videoConstraints,
                    audio: { echoCancellation: true, noiseSuppression: true },
                });
            } catch (audioErr) {
                // Retry video-only if microphone permission or hardware is unavailable
                stream = await navigator.mediaDevices.getUserMedia({
                    video: videoConstraints,
                    audio: false,
                });
            }

            this.stopStreamOnly();
            this.stream = stream;
            if (this.previewEl) {
                this.previewEl.srcObject = stream;
                try {
                    await this.previewEl.play();
                } catch (_) {}
            }

            await this.populateCameraList();

            const chosenMime = pickSupportedMimeType();
            const recorderOpts = { videoBitsPerSecond: 1800000 };
            if (chosenMime) recorderOpts.mimeType = chosenMime;

            let recorder;
            try {
                recorder = new MediaRecorder(stream, recorderOpts);
            } catch (_) {
                recorder = chosenMime
                    ? new MediaRecorder(stream, { mimeType: chosenMime })
                    : new MediaRecorder(stream);
            }

            this.mimeType = recorder.mimeType || chosenMime || "video/webm";
            await this.videoMemory.initSession(matchId, this.mimeType);

            this._bindRecorder(recorder, stream);
            recorder.start(1000);
            this.mediaRecorder = recorder;
            this.isRecording = true;
            this._startStorageMonitor();
            this.onStatusChange("recording", "REC");
        }

        _bindRecorder(recorder, stream) {
            recorder.ondataavailable = (ev) => {
                if (ev.data && ev.data.size > 0) {
                    const ts = Date.now();
                    this.videoMemory
                        .enqueueChunk(ev.data, ts)
                        .then(() => this._resolvePendingFlushes())
                        .catch((err) => {
                            this.pauseForSafety(`Storage write failed: ${err.message || err}`);
                            this._resolvePendingFlushes();
                        });
                } else {
                    this._resolvePendingFlushes();
                }
            };

            recorder.onerror = (ev) => {
                const msg = (ev && ev.error && ev.error.message) || "MediaRecorder error occurred.";
                this.isRecording = false;
                this.onStatusChange("error", "REC ERROR");
                this.onError(msg);
            };

            recorder.onstop = () => {
                this.isRecording = false;
                this._resolvePendingFlushes();
            };

            const vTrack = stream.getVideoTracks()[0];
            if (vTrack) {
                vTrack.onended = () => {
                    this.isRecording = false;
                    this.onStatusChange("interrupted", "CAM INTERRUPTED");
                    this.onError("Camera stream was interrupted by the OS or another app.");
                };
            }
        }

        _resolvePendingFlushes() {
            const list = this._pendingFlushResolvers.splice(0);
            for (const fn of list) fn();
        }

        async flushForBoundary(timeoutMs = 350) {
            if (this.mediaRecorder && this.mediaRecorder.state === "recording") {
                await new Promise((resolve) => {
                    let done = false;
                    const timer = setTimeout(() => {
                        if (!done) {
                            done = true;
                            resolve();
                        }
                    }, timeoutMs);
                    this._pendingFlushResolvers.push(() => {
                        if (!done) {
                            done = true;
                            clearTimeout(timer);
                            resolve();
                        }
                    });
                    try {
                        this.mediaRecorder.requestData();
                    } catch (_) {
                        clearTimeout(timer);
                        done = true;
                        resolve();
                    }
                });
            }
            if (this.videoMemory) {
                await this.videoMemory.flushWrites();
            }
        }

        async populateCameraList() {
            if (!this.cameraSelectEl || !navigator.mediaDevices.enumerateDevices) return;
            try {
                const devices = await navigator.mediaDevices.enumerateDevices();
                const cams = devices.filter((d) => d.kind === "videoinput");
                const activeTrack = this.stream ? this.stream.getVideoTracks()[0] : null;
                const activeDeviceId = activeTrack && activeTrack.getSettings ? activeTrack.getSettings().deviceId : null;

                this.cameraSelectEl.innerHTML = "";
                cams.forEach((cam, idx) => {
                    const opt = document.createElement("option");
                    opt.value = cam.deviceId;
                    opt.textContent = cam.label || `Camera ${idx + 1}`;
                    if (activeDeviceId && cam.deviceId === activeDeviceId) {
                        opt.selected = true;
                    }
                    this.cameraSelectEl.appendChild(opt);
                });
            } catch (_) {}
        }

        async switchCamera(deviceId) {
            if (!deviceId || !this.stream) return;
            try {
                const newStream = await navigator.mediaDevices.getUserMedia({
                    video: {
                        deviceId: { exact: deviceId },
                        width: { ideal: 1280 },
                        height: { ideal: 720 },
                        frameRate: { ideal: 24, max: 30 },
                    },
                    audio: this.stream.getAudioTracks().length > 0
                        ? { echoCancellation: true, noiseSuppression: true }
                        : false,
                });

                if (this.mediaRecorder && this.mediaRecorder.state !== "inactive") {
                    await this.flushForBoundary();
                    this.mediaRecorder.stop();
                }
                this.stopStreamOnly();
                this.stream = newStream;
                if (this.previewEl) {
                    this.previewEl.srcObject = newStream;
                    await this.previewEl.play().catch(() => {});
                }

                // Start a fresh recorder into a new session only if needed; warn if switching mid-session
                const chosenMime = pickSupportedMimeType();
                const recorder = chosenMime
                    ? new MediaRecorder(newStream, { mimeType: chosenMime, videoBitsPerSecond: 1800000 })
                    : new MediaRecorder(newStream);
                this._bindRecorder(recorder, newStream);
                recorder.start(1000);
                this.mediaRecorder = recorder;
                this.isRecording = true;
                this.onStatusChange("recording", "REC");
            } catch (err) {
                this.onError(`Unable to switch camera: ${err.message || err}`);
            }
        }

        pauseForSafety(reason) {
            if (this.mediaRecorder && this.mediaRecorder.state === "recording") {
                try {
                    this.mediaRecorder.pause();
                } catch (_) {
                    try { this.mediaRecorder.stop(); } catch (__) {}
                }
            }
            this.isRecording = false;
            this.onStatusChange("paused", "PAUSED (LOW STORAGE)");
            this.onError(reason);
        }

        _startStorageMonitor() {
            this._stopStorageMonitor();
            const check = async () => {
                if (!navigator.storage || !navigator.storage.estimate) return;
                try {
                    const est = await navigator.storage.estimate();
                    const quota = est.quota || 0;
                    const usage = est.usage || 0;
                    const freeBytes = Math.max(0, quota - usage);
                    const freeMb = freeBytes / (1024 * 1024);
                    const usedMb = usage / (1024 * 1024);
                    const pct = quota > 0 ? Math.round((usage / quota) * 100) : 0;

                    this.onStorageUpdate({ usage, quota, freeMb, usedMb, pct });

                    if (quota > 0 && freeMb < 35) {
                        if (this._lastStorageAlertLevel !== "critical") {
                            this._lastStorageAlertLevel = "critical";
                            this.pauseForSafety(
                                `Device storage critically low (${freeMb.toFixed(0)} MB free). Recording paused safely to protect retained deliveries.`
                            );
                        }
                    } else if (quota > 0 && (freeMb < 150 || pct >= 85)) {
                        if (this._lastStorageAlertLevel === "ok") {
                            this._lastStorageAlertLevel = "warn";
                            this.onError(
                                `Storage warning: ${freeMb.toFixed(0)} MB remaining (${pct}% used).`
                            );
                        }
                    } else {
                        this._lastStorageAlertLevel = "ok";
                    }
                } catch (_) {}
            };
            check();
            this.storageTimer = setInterval(check, 5000);
        }

        _stopStorageMonitor() {
            if (this.storageTimer) {
                clearInterval(this.storageTimer);
                this.storageTimer = null;
            }
        }

        stopStreamOnly() {
            if (this.stream) {
                this.stream.getTracks().forEach((t) => {
                    try { t.stop(); } catch (_) {}
                });
                this.stream = null;
            }
        }

        async stopAll() {
            this._stopStorageMonitor();
            if (this.mediaRecorder && this.mediaRecorder.state !== "inactive") {
                try {
                    await this.flushForBoundary();
                    this.mediaRecorder.stop();
                } catch (_) {}
            }
            this.stopStreamOnly();
            this.isRecording = false;
        }
    }

    global.CameraRecorderController = CameraRecorderController;
    global.pickSupportedCameraMimeType = pickSupportedMimeType;
})(window);
