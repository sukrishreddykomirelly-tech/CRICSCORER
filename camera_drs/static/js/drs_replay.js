// drs_replay.js - Full-screen DRS Replay viewer, freeze/protection, slow-mo & decision confirmation

(function (global) {
    function formatTimeSec(sec) {
        if (!Number.isFinite(sec) || sec < 0) return "00:00";
        const m = Math.floor(sec / 60);
        const s = Math.floor(sec % 60);
        return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    }

    function formatSegmentLabel(seg) {
        if (!seg) return "Delivery";
        if (seg.deliveryMeta && seg.deliveryMeta.label) {
            return seg.deliveryMeta.label;
        }
        if (seg.endTs === null || seg.deliveryMeta === null) {
            return `Active / Live (#${seg.deliveryNumber})`;
        }
        return `Delivery #${seg.deliveryNumber}`;
    }

    class DrsReplayController {
        constructor(options = {}) {
            this.videoMemory = options.videoMemory;
            this.recorder = options.recorder;
            this.onDecisionComplete = options.onDecisionComplete || (async () => {});
            this.onOverturnDelivery = options.onOverturnDelivery || (async () => {});

            this.modalEl = document.getElementById("cs-drs-modal");
            this.tabsEl = document.getElementById("drs-segments-tabs");
            this.segLabelEl = document.getElementById("drs-segment-label");
            this.videoEl = document.getElementById("drs-video");
            this.emptyMsgEl = document.getElementById("drs-empty-msg");
            this.seekSlider = document.getElementById("drs-seek-slider");
            this.timeLabel = document.getElementById("drs-time-label");
            this.btnPlay = document.getElementById("btn-drs-play");
            this.btnPrev = document.getElementById("btn-drs-prev");
            this.btnNext = document.getElementById("btn-drs-next");
            this.speedBtns = document.querySelectorAll(".drs-speed-btn");

            this.btnConfirmOriginal = document.getElementById("btn-drs-confirm-original");
            this.btnOpenOverturn = document.getElementById("btn-drs-open-overturn");
            this.btnCancelReview = document.getElementById("btn-drs-cancel-review");
            this.overturnDrawer = document.getElementById("drs-overturn-drawer");
            this.overturnTypeSelect = document.getElementById("drs-overturn-type");
            this.btnApplyOverturn = document.getElementById("btn-drs-apply-overturn");
            this.btnCancelOverturn = document.getElementById("btn-drs-cancel-overturn");

            this.snapshot = null;
            this.currentIdx = 0;
            this.currentObjectUrl = null;
            this.currentSpeed = 1;
            this.estimatedDurationSec = 0;
            this._isBusy = false;
            this._isSeeking = false;
            this._loadToken = 0;
            this._rafId = null;

            this._bindEvents();
        }

        _startRafSync() {
            this._stopRafSync();
            const tick = () => {
                this._syncTimeUi();
                if (this.videoEl && !this.videoEl.paused && !this.videoEl.ended) {
                    this._rafId = global.requestAnimationFrame(tick);
                } else {
                    this._rafId = null;
                }
            };
            this._rafId = global.requestAnimationFrame(tick);
        }

        _stopRafSync() {
            if (this._rafId !== null) {
                global.cancelAnimationFrame(this._rafId);
                this._rafId = null;
            }
        }

        _getTimeRange() {
            let start = 0;
            let end = 0;
            if (this.videoEl) {
                const sk = this.videoEl.seekable;
                if (sk && sk.length > 0) {
                    const skStart = sk.start(0);
                    const skEnd = sk.end(sk.length - 1);
                    if (Number.isFinite(skStart) && skStart > 0.25) {
                        start = skStart;
                    }
                    if (Number.isFinite(skEnd) && skEnd > start) {
                        end = skEnd;
                    }
                }
                if (Number.isFinite(this.videoEl.duration) && this.videoEl.duration > start) {
                    end = this.videoEl.duration;
                }
            }
            if (end <= start && this.estimatedDurationSec > 0) {
                end = start + this.estimatedDurationSec;
            }
            return { start, end, span: Math.max(0, end - start) };
        }

        _getDuration() {
            return this._getTimeRange().span;
        }

        _bindEvents() {
            if (this.btnPlay) {
                this.btnPlay.addEventListener("click", () => {
                    if (!this.videoEl) return;
                    if (this.videoEl.paused) {
                        this.videoEl.play().catch(() => {});
                    } else {
                        this.videoEl.pause();
                    }
                });
            }

            if (this.videoEl) {
                this.videoEl.addEventListener("play", () => {
                    this._updatePlayButton();
                    this._startRafSync();
                });
                this.videoEl.addEventListener("pause", () => {
                    this._stopRafSync();
                    this._updatePlayButton();
                    this._syncTimeUi();
                });
                this.videoEl.addEventListener("ended", () => {
                    this._stopRafSync();
                    this._updatePlayButton();
                    this._syncTimeUi();
                });
                this.videoEl.addEventListener("timeupdate", () => this._syncTimeUi());
                this.videoEl.addEventListener("durationchange", () => this._syncTimeUi());
                this.videoEl.addEventListener("seeked", () => {
                    this._syncTimeUi();
                });
                this.videoEl.addEventListener("loadedmetadata", () => {
                    this.videoEl.playbackRate = this.currentSpeed;
                    this._syncTimeUi();
                });
            }

            if (this.seekSlider) {
                const startSeekDrag = () => {
                    if (!this._isSeeking && this.videoEl) {
                        this._wasPlayingBeforeSeek = !this.videoEl.paused && !this.videoEl.ended;
                        if (this._wasPlayingBeforeSeek) {
                            this.videoEl.pause();
                        }
                    }
                    this._isSeeking = true;
                };
                const endSeekDrag = () => {
                    if (!this._isSeeking) return;
                    this._isSeeking = false;
                    if (this._wasPlayingBeforeSeek && this.videoEl) {
                        this._wasPlayingBeforeSeek = false;
                        this.videoEl.play().catch(() => {});
                    }
                    this._syncTimeUi();
                };
                const applySliderSeek = (releaseDrag) => {
                    if (!this.videoEl) return;
                    const range = this._getTimeRange();
                    if (range.span <= 0) return;
                    const frac = Math.max(0, Math.min(1, Number(this.seekSlider.value) / 100));
                    const targetTime = range.start + frac * range.span;
                    if (this.timeLabel) {
                        this.timeLabel.textContent = `${formatTimeSec(frac * range.span)} / ${formatTimeSec(range.span)}`;
                    }
                    try {
                        this.videoEl.currentTime = targetTime;
                    } catch (_) {}
                    if (releaseDrag) {
                        endSeekDrag();
                    }
                };
                this.seekSlider.addEventListener("pointerdown", startSeekDrag);
                this.seekSlider.addEventListener("touchstart", startSeekDrag, { passive: true });
                this.seekSlider.addEventListener("mousedown", startSeekDrag);
                this.seekSlider.addEventListener("input", () => {
                    startSeekDrag();
                    applySliderSeek(false);
                });
                this.seekSlider.addEventListener("change", () => applySliderSeek(true));
                this.seekSlider.addEventListener("pointerup", endSeekDrag);
                this.seekSlider.addEventListener("touchend", endSeekDrag);
                this.seekSlider.addEventListener("mouseup", endSeekDrag);
            }

            if (this.btnPrev) {
                this.btnPrev.addEventListener("click", () => {
                    if (this.currentIdx > 0) this.loadSegmentAt(this.currentIdx - 1);
                });
            }

            if (this.btnNext) {
                this.btnNext.addEventListener("click", () => {
                    if (this.snapshot && this.currentIdx < this.snapshot.segments.length - 1) {
                        this.loadSegmentAt(this.currentIdx + 1);
                    }
                });
            }

            this.speedBtns.forEach((btn) => {
                btn.addEventListener("click", () => {
                    const spd = Number(btn.getAttribute("data-speed") || "1");
                    this.currentSpeed = spd;
                    if (this.videoEl) this.videoEl.playbackRate = spd;
                    this.speedBtns.forEach((b) => b.classList.toggle("active", b === btn));
                });
            });

            if (this.btnConfirmOriginal) {
                this.btnConfirmOriginal.addEventListener("click", async () => {
                    if (this._isBusy) return;
                    this._isBusy = true;
                    try {
                        await this._releaseAndClose("confirmed_original");
                    } finally {
                        this._isBusy = false;
                    }
                });
            }

            if (this.btnOpenOverturn) {
                this.btnOpenOverturn.addEventListener("click", () => {
                    if (this.overturnDrawer) this.overturnDrawer.classList.add("open");
                });
            }

            if (this.btnCancelOverturn) {
                this.btnCancelOverturn.addEventListener("click", () => {
                    if (this.overturnDrawer) this.overturnDrawer.classList.remove("open");
                });
            }

            if (this.btnApplyOverturn) {
                this.btnApplyOverturn.addEventListener("click", async () => {
                    if (this._isBusy) return;
                    const choice = this.overturnTypeSelect ? this.overturnTypeSelect.value : "runs_0";
                    if (!confirm("Apply overturned decision to the official match scorecard and release DRS lock?")) {
                        return;
                    }
                    this._isBusy = true;
                    try {
                        await this.onOverturnDelivery(choice);
                        await this._releaseAndClose("overturned");
                    } catch (err) {
                        alert(`Failed to apply overturn: ${err.message || err}`);
                    } finally {
                        this._isBusy = false;
                    }
                });
            }

            if (this.btnCancelReview) {
                this.btnCancelReview.addEventListener("click", async () => {
                    if (this._isBusy) return;
                    if (!confirm("Cancel DRS review and release protected replay lock without changing the score?")) {
                        return;
                    }
                    this._isBusy = true;
                    try {
                        await this._releaseAndClose("cancelled");
                    } finally {
                        this._isBusy = false;
                    }
                });
            }
        }

        _updatePlayButton() {
            if (!this.btnPlay || !this.videoEl) return;
            this.btnPlay.innerHTML = this.videoEl.paused
                ? '<i class="fa-solid fa-play"></i> Play'
                : '<i class="fa-solid fa-pause"></i> Pause';
        }

        _syncTimeUi() {
            if (!this.videoEl) return;
            const range = this._getTimeRange();
            const rawCur = this.videoEl.currentTime || 0;
            const relCur = range.span > 0 ? Math.max(0, Math.min(range.span, rawCur - range.start)) : Math.max(0, rawCur);
            if (this.seekSlider && !this._isSeeking && range.span > 0) {
                this.seekSlider.value = String(Math.max(0, Math.min(100, (relCur / range.span) * 100)));
            }
            if (this.timeLabel) {
                this.timeLabel.textContent = `${formatTimeSec(relCur)} / ${formatTimeSec(range.span)}`;
            }
        }

        async openDRS() {
            if (this.recorder) {
                await this.recorder.flushForBoundary();
            }
            this.snapshot = await this.videoMemory.freezeForDRS();
            if (this.overturnDrawer) this.overturnDrawer.classList.remove("open");
            if (this.modalEl) this.modalEl.classList.add("open");

            this._renderTabs();
            const segs = this.snapshot.segments || [];
            // Default to the latest completed delivery if present, else the active segment
            let defaultIdx = Math.max(0, segs.length - 1);
            for (let i = segs.length - 1; i >= 0; i--) {
                if (segs[i].deliveryMeta) {
                    defaultIdx = i;
                    break;
                }
            }
            await this.loadSegmentAt(defaultIdx);
        }

        _renderTabs() {
            if (!this.tabsEl || !this.snapshot) return;
            this.tabsEl.innerHTML = "";
            this.snapshot.segments.forEach((seg, idx) => {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = `drs-seg-tab ${idx === this.currentIdx ? "active" : ""}`;
                btn.textContent = formatSegmentLabel(seg);
                btn.addEventListener("click", () => this.loadSegmentAt(idx));
                this.tabsEl.appendChild(btn);
            });
        }

        async loadSegmentAt(idx) {
            if (!this.snapshot || !this.snapshot.segments.length) {
                this._showEmpty("No recorded delivery segments available yet.");
                return;
            }
            this.currentIdx = Math.max(0, Math.min(idx, this.snapshot.segments.length - 1));
            const seg = this.snapshot.segments[this.currentIdx];

            if (this.tabsEl) {
                Array.from(this.tabsEl.children).forEach((el, i) => {
                    el.classList.toggle("active", i === this.currentIdx);
                });
            }
            if (this.segLabelEl) {
                this.segLabelEl.textContent = formatSegmentLabel(seg);
            }
            if (this.btnPrev) this.btnPrev.disabled = this.currentIdx <= 0;
            if (this.btnNext) this.btnNext.disabled = this.currentIdx >= this.snapshot.segments.length - 1;

            this._stopRafSync();
            this._isSeeking = false;
            const token = ++this._loadToken;
            this._revokeVideoUrl();
            const res = await this.videoMemory.buildReplayBlob(seg);
            if (token !== this._loadToken) return;
            if (!res.blob) {
                this.estimatedDurationSec = 0;
                this._showEmpty("No video chunks recorded for this segment.");
                return;
            }

            this.estimatedDurationSec = res.durationSec || 0;
            if (this.seekSlider) this.seekSlider.value = "0";
            if (this.timeLabel) {
                this.timeLabel.textContent = `00:00 / ${formatTimeSec(this.estimatedDurationSec)}`;
            }
            if (this.emptyMsgEl) this.emptyMsgEl.style.display = "none";
            this.currentObjectUrl = URL.createObjectURL(res.blob);
            if (this.videoEl) {
                this.videoEl.dataset.drsTimelineReady = "0";
                this.videoEl.pause();
                this.videoEl.src = this.currentObjectUrl;
                this.videoEl.playbackRate = this.currentSpeed;
                this.videoEl.load();

                // Wait for metadata, and resolve Chrome/Android WebM Infinity duration before playback
                await new Promise((resolve) => {
                    if (this.videoEl.readyState >= 1) {
                        resolve();
                        return;
                    }
                    let done = false;
                    const finish = () => {
                        if (done) return;
                        done = true;
                        this.videoEl.removeEventListener("loadedmetadata", finish);
                        this.videoEl.removeEventListener("error", finish);
                        resolve();
                    };
                    this.videoEl.addEventListener("loadedmetadata", finish);
                    this.videoEl.addEventListener("error", finish);
                    setTimeout(finish, 800);
                });
                if (token !== this._loadToken) return;

                if (!Number.isFinite(this.videoEl.duration) || this.videoEl.duration <= 0) {
                    const prevMuted = this.videoEl.muted;
                    this.videoEl.muted = true;
                    await new Promise((resolve) => {
                        let done = false;
                        const finish = () => {
                            if (done) return;
                            done = true;
                            this.videoEl.removeEventListener("seeked", finish);
                            this.videoEl.removeEventListener("durationchange", onDur);
                            resolve();
                        };
                        const onDur = () => {
                            if (Number.isFinite(this.videoEl.duration) && this.videoEl.duration > 0) {
                                this._syncTimeUi();
                            }
                        };
                        this.videoEl.addEventListener("seeked", finish);
                        this.videoEl.addEventListener("durationchange", onDur);
                        setTimeout(finish, 500);
                        try {
                            this.videoEl.currentTime = 1e101;
                        } catch (_) {
                            finish();
                        }
                    });
                    if (token !== this._loadToken) {
                        this.videoEl.muted = prevMuted;
                        return;
                    }
                    const startAt = this._getTimeRange().start;
                    await new Promise((resolve) => {
                        let done = false;
                        const finish = () => {
                            if (done) return;
                            done = true;
                            this.videoEl.removeEventListener("seeked", finish);
                            resolve();
                        };
                        this.videoEl.addEventListener("seeked", finish);
                        setTimeout(finish, 300);
                        try {
                            this.videoEl.currentTime = startAt;
                        } catch (_) {
                            finish();
                        }
                    });
                    this.videoEl.muted = prevMuted;
                } else {
                    const startAt = this._getTimeRange().start;
                    try {
                        this.videoEl.currentTime = startAt;
                    } catch (_) {}
                }
                if (token !== this._loadToken) return;

                this.videoEl.dataset.drsTimelineReady = "1";
                this.videoEl.playbackRate = this.currentSpeed;
                this._syncTimeUi();
                try {
                    await this.videoEl.play();
                } catch (_) {}
            }
            this._updatePlayButton();
        }

        _showEmpty(msg) {
            this._stopRafSync();
            this._revokeVideoUrl();
            if (this.videoEl) {
                this.videoEl.removeAttribute("src");
                this.videoEl.load();
            }
            if (this.emptyMsgEl) {
                this.emptyMsgEl.textContent = msg;
                this.emptyMsgEl.style.display = "block";
            }
        }

        _revokeVideoUrl() {
            if (this.currentObjectUrl) {
                URL.revokeObjectURL(this.currentObjectUrl);
                this.currentObjectUrl = null;
            }
        }

        async _releaseAndClose(outcome) {
            this._loadToken++;
            this._stopRafSync();
            this._isSeeking = false;
            if (this.videoEl) {
                this.videoEl.pause();
            }
            this._revokeVideoUrl();
            if (this.overturnDrawer) this.overturnDrawer.classList.remove("open");
            if (this.modalEl) this.modalEl.classList.remove("open");
            await this.videoMemory.releaseDRS();
            this.snapshot = null;
            await this.onDecisionComplete(outcome);
        }
    }

    global.DrsReplayController = DrsReplayController;
})(window);
