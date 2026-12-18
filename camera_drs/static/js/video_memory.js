// video_memory.js - Chunked IndexedDB video store + 2-completed-delivery rolling memory + DRS freeze protection

(function (global) {
    const DB_NAME = "cricscorer_drs_video_v1";
    const DB_VERSION = 1;

    // WebM Cluster element ID: 0x1F 0x43 0xB6 0x75
    const WEBM_CLUSTER_ID = [0x1f, 0x43, 0xb6, 0x75];

    function findPatternIndices(bytes, pattern) {
        const hits = [];
        const limit = bytes.length - pattern.length;
        for (let i = 0; i <= limit; i++) {
            if (
                bytes[i] === pattern[0] &&
                bytes[i + 1] === pattern[1] &&
                bytes[i + 2] === pattern[2] &&
                bytes[i + 3] === pattern[3]
            ) {
                hits.push(i);
            }
        }
        return hits;
    }

    function findFirstMp4MoofOffset(bytes) {
        // Scan top-level MP4 boxes starting at 0; each box has 4-byte BE size + 4-byte ASCII type
        let offset = 0;
        while (offset + 8 <= bytes.length) {
            const size =
                ((bytes[offset] << 24) >>> 0) |
                (bytes[offset + 1] << 16) |
                (bytes[offset + 2] << 8) |
                bytes[offset + 3];
            const type = String.fromCharCode(
                bytes[offset + 4],
                bytes[offset + 5],
                bytes[offset + 6],
                bytes[offset + 7]
            );
            if (type === "moof") {
                return offset;
            }
            if (size < 8) break;
            offset += size;
        }
        return -1;
    }

    function readEbmlVintLength(firstByte) {
        for (let len = 1; len <= 8; len++) {
            if (firstByte & (1 << (8 - len))) {
                return len;
            }
        }
        return 1;
    }

    /**
     * Rebase WebM Cluster Timecode (0xE7) in-place across concatenated cluster bytes
     * so every replay segment starts cleanly at 00:00 while preserving byte offsets.
     * Returns { clusterCount, maxRebasedMs }.
     */
    function rebaseWebmClusterTimecodes(clusterBytes) {
        const clusterOffsets = findPatternIndices(clusterBytes, WEBM_CLUSTER_ID);
        if (!clusterOffsets.length) return { clusterCount: 0, maxRebasedMs: 0 };

        let baseTimecode = null;
        let maxRebasedMs = 0;
        for (const cOff of clusterOffsets) {
            let pos = cOff + 4; // skip Cluster ID
            if (pos >= clusterBytes.length) continue;
            const clusterSizeLen = readEbmlVintLength(clusterBytes[pos]);
            pos += clusterSizeLen;

            // Scan early child elements of Cluster for Timecode (0xE7) in case Position/PrevSize precede it
            const scanLimit = Math.min(clusterBytes.length - 2, pos + 32);
            while (pos < scanLimit) {
                const elemId = clusterBytes[pos];
                if (elemId === 0xe7) {
                    pos += 1;
                    const tcSizeByte = clusterBytes[pos];
                    const tcSizeLen = readEbmlVintLength(tcSizeByte);
                    const tcValLen = tcSizeByte & ~(1 << (8 - tcSizeLen));
                    pos += tcSizeLen;
                    if (tcValLen > 0 && tcValLen <= 8 && pos + tcValLen <= clusterBytes.length) {
                        let tc = 0;
                        for (let b = 0; b < tcValLen; b++) {
                            tc = tc * 256 + clusterBytes[pos + b];
                        }
                        if (baseTimecode === null) {
                            baseTimecode = tc;
                        }
                        const rebased = Math.max(0, tc - baseTimecode);
                        if (rebased > maxRebasedMs) {
                            maxRebasedMs = rebased;
                        }
                        let rem = rebased;
                        for (let b = tcValLen - 1; b >= 0; b--) {
                            clusterBytes[pos + b] = rem & 0xff;
                            rem = Math.floor(rem / 256);
                        }
                    }
                    break;
                }
                // Stop scanning if we reached SimpleBlock (0xA3) or BlockGroup (0xA0)
                if (elemId === 0xa3 || elemId === 0xa0) break;
                // Step past 1-byte header elements like Position (0xA7) or PrevSize (0xAB)
                if (elemId === 0xa7 || elemId === 0xab) {
                    pos += 1;
                    if (pos >= scanLimit) break;
                    const sLen = readEbmlVintLength(clusterBytes[pos]);
                    const sVal = clusterBytes[pos] & ~(1 << (8 - sLen));
                    pos += sLen + sVal;
                } else {
                    break;
                }
            }
        }
        return { clusterCount: clusterOffsets.length, maxRebasedMs };
    }

    function openVideoDb() {
        return new Promise((resolve, reject) => {
            if (!global.indexedDB) {
                reject(new Error("IndexedDB is not supported in this browser."));
                return;
            }
            const req = global.indexedDB.open(DB_NAME, DB_VERSION);
            req.onupgradeneeded = (ev) => {
                const db = ev.target.result;
                if (!db.objectStoreNames.contains("sessions")) {
                    db.createObjectStore("sessions", { keyPath: "sessionId" });
                }
                if (!db.objectStoreNames.contains("chunks")) {
                    const chunkStore = db.createObjectStore("chunks", { keyPath: ["sessionId", "seq"] });
                    chunkStore.createIndex("by_session", "sessionId", { unique: false });
                }
                if (!db.objectStoreNames.contains("segments")) {
                    const segStore = db.createObjectStore("segments", { keyPath: ["sessionId", "segmentId"] });
                    segStore.createIndex("by_session", "sessionId", { unique: false });
                }
                if (!db.objectStoreNames.contains("snapshots")) {
                    const snapStore = db.createObjectStore("snapshots", { keyPath: ["sessionId", "snapshotId"] });
                    snapStore.createIndex("by_session", "sessionId", { unique: false });
                }
            };
            req.onsuccess = () => resolve(req.result);
            req.onerror = () => reject(req.error || new Error("Failed to open IndexedDB."));
        });
    }

    function idbRequest(req) {
        return new Promise((resolve, reject) => {
            req.onsuccess = () => resolve(req.result);
            req.onerror = () => reject(req.error || new Error("IndexedDB request failed."));
        });
    }

    function idbTxDone(tx) {
        return new Promise((resolve, reject) => {
            tx.oncomplete = () => resolve();
            tx.onerror = () => reject(tx.error || new Error("IndexedDB transaction error."));
            tx.onabort = () => reject(tx.error || new Error("IndexedDB transaction aborted."));
        });
    }

    class DeliveryVideoMemory {
        constructor(options = {}) {
            this.maxCompletedDeliveries = 2;
            this.onStateChange = options.onStateChange || (() => {});
            this.onStorageWarning = options.onStorageWarning || (() => {});
            this.onStorageFailure = options.onStorageFailure || (() => {});

            this.db = null;
            this.sessionId = null;
            this.matchId = null;
            this.mimeType = "video/webm";
            this.containerKind = "webm";
            this.initSegmentBytes = null;
            this._initHeaderComplete = false;
            this._initPendingParts = [];

            this.nextChunkSeq = 0;
            this.lastPersistedSeq = -1;
            this.nextSegmentId = 1;
            this.completedSegments = []; // ordered oldest -> newest (max 2 when unfrozen)
            this.activeSegment = null;
            this.drsFrozen = false;
            this.activeSnapshot = null;
            this.storageFailed = false;
            this._writeQueue = Promise.resolve();
        }

        async initSession(matchId, mimeType) {
            this.db = await openVideoDb();
            this.matchId = matchId;
            this.mimeType = mimeType || "video/webm";
            this.containerKind = this.mimeType.includes("mp4") ? "mp4" : "webm";
            this.sessionId = `m${matchId}_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
            this.nextChunkSeq = 0;
            this.lastPersistedSeq = -1;
            this.nextSegmentId = 1;
            this.completedSegments = [];
            this.drsFrozen = false;
            this.activeSnapshot = null;
            this.storageFailed = false;
            this.initSegmentBytes = null;
            this._initHeaderComplete = false;
            this._initPendingParts = [];

            const tx = this.db.transaction(["sessions", "segments"], "readwrite");
            tx.objectStore("sessions").put({
                sessionId: this.sessionId,
                matchId: this.matchId,
                mimeType: this.mimeType,
                containerKind: this.containerKind,
                initSegmentBytes: null,
                createdAt: Date.now(),
            });

            this.activeSegment = {
                sessionId: this.sessionId,
                segmentId: this.nextSegmentId++,
                deliveryNumber: 1,
                status: "active",
                startTs: Date.now(),
                endTs: null,
                startChunkSeq: 0,
                endChunkSeq: null,
                deliveryMeta: null,
            };
            tx.objectStore("segments").put(this.activeSegment);
            await idbTxDone(tx);
            this._notify();
            return this.sessionId;
        }

        enqueueChunk(blob, ts = Date.now()) {
            const p = this._writeQueue.then(() => this._appendChunkInternal(blob, ts));
            this._writeQueue = p.catch(() => {});
            return p;
        }

        async flushWrites() {
            await this._writeQueue;
        }

        async _appendChunkInternal(blob, ts) {
            if (!this.db || !this.sessionId || !blob || blob.size === 0) return null;
            const seq = this.nextChunkSeq++;
            let arrayBuf;
            try {
                arrayBuf = await blob.arrayBuffer();
            } catch (err) {
                this.storageFailed = true;
                this.onStorageFailure(err);
                throw err;
            }

            const bytes = new Uint8Array(arrayBuf);
            let clusterOffsets = [];
            let justCompletedInit = false;

            if (!this._initHeaderComplete) {
                this._initPendingParts.push(bytes);
                let totalInitLen = 0;
                for (const p of this._initPendingParts) totalInitLen += p.length;
                const accum = new Uint8Array(totalInitLen);
                let pos = 0;
                for (const p of this._initPendingParts) {
                    accum.set(p, pos);
                    pos += p.length;
                }

                if (this.containerKind === "webm") {
                    const hits = findPatternIndices(accum, WEBM_CLUSTER_ID);
                    if (hits.length > 0) {
                        const firstCluster = hits[0];
                        this.initSegmentBytes = accum.slice(0, firstCluster);
                        this._initHeaderComplete = true;
                        this._initPendingParts = [];
                        justCompletedInit = true;
                        // Translate cluster hits that fall inside the current chunk
                        const prevLen = totalInitLen - bytes.length;
                        clusterOffsets = hits
                            .filter((h) => h >= prevLen)
                            .map((h) => h - prevLen);
                    } else {
                        // Still accumulating EBML/Tracks header before first Cluster
                        this.initSegmentBytes = accum;
                    }
                } else {
                    const moofOff = findFirstMp4MoofOffset(accum);
                    if (moofOff > 0) {
                        this.initSegmentBytes = accum.slice(0, moofOff);
                        this._initHeaderComplete = true;
                        this._initPendingParts = [];
                        justCompletedInit = true;
                        const prevLen = totalInitLen - bytes.length;
                        if (moofOff >= prevLen) clusterOffsets = [moofOff - prevLen];
                    } else {
                        this.initSegmentBytes = accum;
                    }
                }
            } else if (this.containerKind === "webm") {
                clusterOffsets = findPatternIndices(bytes, WEBM_CLUSTER_ID);
            } else {
                const moofOff = findFirstMp4MoofOffset(bytes);
                if (moofOff >= 0) clusterOffsets = [moofOff];
            }

            const chunkRecord = {
                sessionId: this.sessionId,
                seq,
                ts,
                size: blob.size,
                blob,
                clusterOffsets,
            };

            try {
                const stores = justCompletedInit || seq === 0 ? ["chunks", "sessions"] : ["chunks"];
                const tx = this.db.transaction(stores, "readwrite");
                tx.objectStore("chunks").put(chunkRecord);
                if (stores.includes("sessions")) {
                    const sStore = tx.objectStore("sessions");
                    const existing = await idbRequest(sStore.get(this.sessionId));
                    if (existing) {
                        existing.initSegmentBytes = this.initSegmentBytes;
                        sStore.put(existing);
                    }
                }
                await idbTxDone(tx);
                this.lastPersistedSeq = seq;
                if (this.activeSegment) {
                    this.activeSegment.endChunkSeq = seq;
                }
                this._notify();
                return chunkRecord;
            } catch (err) {
                this.storageFailed = true;
                this.onStorageFailure(err);
                throw err;
            }
        }

        /**
         * Mark the currently active delivery segment as completed upon a scoring submission
         * (legal ball, wide, no-ball, wicket) and rotate only if persisted, verified, and unfrozen.
         */
        async completeDelivery(deliveryMeta = {}) {
            await this.flushWrites();
            if (!this.db || !this.activeSegment) {
                throw new Error("Video memory session is not initialized.");
            }

            const now = Date.now();
            const finished = {
                ...this.activeSegment,
                status: "completed",
                endTs: now,
                endChunkSeq: Math.max(this.activeSegment.startChunkSeq, this.lastPersistedSeq),
                deliveryMeta,
            };

            // Start the next active segment overlapping the boundary chunk so zero gap can occur
            const nextStartSeq = this.lastPersistedSeq >= 0 ? this.lastPersistedSeq : 0;
            const nextActive = {
                sessionId: this.sessionId,
                segmentId: this.nextSegmentId++,
                deliveryNumber: finished.deliveryNumber + 1,
                status: "active",
                startTs: now,
                endTs: null,
                startChunkSeq: nextStartSeq,
                endChunkSeq: this.lastPersistedSeq >= 0 ? this.lastPersistedSeq : null,
                deliveryMeta: null,
            };

            try {
                const tx = this.db.transaction(["segments"], "readwrite");
                const segStore = tx.objectStore("segments");
                segStore.put(finished);
                segStore.put(nextActive);
                await idbTxDone(tx);

                // Verify finished segment was actually persisted in IndexedDB before rotation
                const verified = await this._verifySegmentPersisted(finished);
                if (!verified) {
                    throw new Error("Verification failed: completed delivery segment missing in IndexedDB.");
                }
            } catch (err) {
                // Safe failure: do not discard existing segments or advance rotation unsafely
                this.storageFailed = true;
                this.onStorageFailure(err);
                throw err;
            }

            this.completedSegments.push(finished);
            this.activeSegment = nextActive;

            if (!this.drsFrozen && !this.activeSnapshot) {
                await this._rotateRetentionSafely();
            }
            this._notify();
            return finished;
        }

        async _verifySegmentPersisted(segment) {
            const tx = this.db.transaction(["segments", "chunks"], "readonly");
            const segRec = await idbRequest(
                tx.objectStore("segments").get([this.sessionId, segment.segmentId])
            );
            if (!segRec || segRec.status !== "completed") return false;
            if (this.lastPersistedSeq >= 0) {
                const chunkRec = await idbRequest(
                    tx.objectStore("chunks").get([this.sessionId, segment.endChunkSeq])
                );
                if (!chunkRec) return false;
            }
            return true;
        }

        async _rotateRetentionSafely() {
            if (this.drsFrozen || this.activeSnapshot || this.storageFailed) {
                return;
            }

            const obsoleteSegments = [];
            while (this.completedSegments.length > this.maxCompletedDeliveries) {
                const oldest = this.completedSegments.shift();
                if (oldest) obsoleteSegments.push(oldest);
            }

            const keepSegments = [
                ...this.completedSegments,
                ...(this.activeSegment ? [this.activeSegment] : []),
            ];

            let minKeepSeq = Infinity;
            for (const seg of keepSegments) {
                if (typeof seg.startChunkSeq === "number") {
                    minKeepSeq = Math.min(minKeepSeq, seg.startChunkSeq);
                }
            }
            if (!Number.isFinite(minKeepSeq)) return;

            // Never delete chunks that could still be needed for a WebM Cluster boundary
            // just before minKeepSeq: keep 1 safety chunk if minKeepSeq > 0? No, startChunkSeq
            // is the boundary chunk; check if startChunkSeq already contains a Cluster or walk back 1.
            const safeFloorSeq = await this._findClusterSafeStartSeq(minKeepSeq);

            const tx = this.db.transaction(["segments", "chunks"], "readwrite");
            const segStore = tx.objectStore("segments");
            for (const obs of obsoleteSegments) {
                segStore.delete([this.sessionId, obs.segmentId]);
            }

            if (safeFloorSeq > 0) {
                const chunkStore = tx.objectStore("chunks");
                const range = IDBKeyRange.bound(
                    [this.sessionId, 0],
                    [this.sessionId, safeFloorSeq - 1]
                );
                chunkStore.delete(range);
            }
            await idbTxDone(tx);
        }

        async _findClusterSafeStartSeq(targetSeq) {
            if (targetSeq <= 0 || this.containerKind !== "webm") return targetSeq;
            const tx = this.db.transaction(["chunks"], "readonly");
            const chunkStore = tx.objectStore("chunks");
            for (let s = targetSeq; s >= 0; s--) {
                const rec = await idbRequest(chunkStore.get([this.sessionId, s]));
                if (rec && Array.isArray(rec.clusterOffsets) && rec.clusterOffsets.length > 0) {
                    return s;
                }
            }
            return targetSeq;
        }

        /**
         * Immediately freeze rolling-memory rotation and protect the latest two completed
         * deliveries plus the currently active incomplete delivery.
         */
        async freezeForDRS() {
            this.drsFrozen = true;
            await this.flushWrites();

            const protectedCompleted = this.completedSegments.slice(-this.maxCompletedDeliveries);
            const activeSnap = this.activeSegment
                ? {
                      ...this.activeSegment,
                      status: "protected",
                      endTs: Date.now(),
                      endChunkSeq:
                          this.lastPersistedSeq >= 0
                              ? Math.max(this.activeSegment.startChunkSeq, this.lastPersistedSeq)
                              : null,
                  }
                : null;

            const allProtected = [...protectedCompleted, ...(activeSnap ? [activeSnap] : [])];
            let minChunkSeq = Infinity;
            for (const s of allProtected) {
                if (typeof s.startChunkSeq === "number") {
                    minChunkSeq = Math.min(minChunkSeq, s.startChunkSeq);
                }
            }

            const snapshot = {
                sessionId: this.sessionId,
                snapshotId: `drs_${Date.now()}`,
                createdAt: Date.now(),
                segments: allProtected.map((s) => ({ ...s, status: "protected" })),
                minChunkSeq: Number.isFinite(minChunkSeq) ? minChunkSeq : 0,
            };

            if (this.db) {
                const tx = this.db.transaction(["snapshots"], "readwrite");
                tx.objectStore("snapshots").put({
                    sessionId: this.sessionId,
                    snapshotId: snapshot.snapshotId,
                    createdAt: snapshot.createdAt,
                    segmentIds: snapshot.segments.map((s) => s.segmentId),
                    minChunkSeq: snapshot.minChunkSeq,
                });
                await idbTxDone(tx);
            }

            this.activeSnapshot = snapshot;
            this._notify();
            return snapshot;
        }

        async releaseDRS() {
            if (this.db && this.activeSnapshot) {
                const tx = this.db.transaction(["snapshots"], "readwrite");
                tx.objectStore("snapshots").delete([
                    this.sessionId,
                    this.activeSnapshot.snapshotId,
                ]);
                await idbTxDone(tx);
            }
            this.activeSnapshot = null;
            this.drsFrozen = false;
            await this._rotateRetentionSafely();
            this._notify();
        }

        async buildReplayBlob(segment) {
            if (!this.db || !segment || segment.endChunkSeq === null || segment.endChunkSeq === undefined) {
                return { blob: null, mimeType: this.mimeType, chunkCount: 0, byteSize: 0 };
            }
            await this.flushWrites();

            let initBytes = this.initSegmentBytes;
            if (!initBytes) {
                const sTx = this.db.transaction(["sessions"], "readonly");
                const sRec = await idbRequest(sTx.objectStore("sessions").get(this.sessionId));
                if (sRec && sRec.initSegmentBytes) {
                    initBytes = new Uint8Array(sRec.initSegmentBytes);
                }
            }

            const safeStartSeq = await this._findClusterSafeStartSeq(segment.startChunkSeq);
            const tx = this.db.transaction(["chunks"], "readonly");
            const store = tx.objectStore("chunks");
            const chunks = [];
            for (let s = safeStartSeq; s <= segment.endChunkSeq; s++) {
                const rec = await idbRequest(store.get([this.sessionId, s]));
                if (rec && rec.blob) {
                    chunks.push(rec);
                }
            }

            if (!chunks.length) {
                return { blob: null, mimeType: this.mimeType, chunkCount: 0, byteSize: 0 };
            }

            const partArrays = [];
            for (let i = 0; i < chunks.length; i++) {
                const rec = chunks[i];
                const buf = new Uint8Array(await rec.blob.arrayBuffer());
                if (i === 0 && Array.isArray(rec.clusterOffsets) && rec.clusterOffsets.length > 0) {
                    // Start cleanly at the first Cluster/moof in the boundary chunk
                    partArrays.push(buf.slice(rec.clusterOffsets[0]));
                } else if (i === 0 && rec.seq === 0 && initBytes && buf.length > initBytes.length) {
                    partArrays.push(buf.slice(initBytes.length));
                } else {
                    partArrays.push(buf);
                }
            }

            let totalLen = 0;
            for (const p of partArrays) totalLen += p.length;
            let merged = new Uint8Array(totalLen);
            let offset = 0;
            for (const p of partArrays) {
                merged.set(p, offset);
                offset += p.length;
            }

            let durationSec =
                segment.endTs && segment.startTs
                    ? Math.max(0, (segment.endTs - segment.startTs) / 1000)
                    : 0;

            if (this.containerKind === "webm") {
                const hits = findPatternIndices(merged, WEBM_CLUSTER_ID);
                if (hits.length > 0 && hits[0] > 0) {
                    merged = merged.slice(hits[0]);
                }
                const info = rebaseWebmClusterTimecodes(merged);
                if (info && info.maxRebasedMs > 0) {
                    const estStep =
                        info.clusterCount > 1
                            ? info.maxRebasedMs / (info.clusterCount - 1)
                            : 1000;
                    durationSec = (info.maxRebasedMs + estStep) / 1000;
                }
            } else {
                const moofOff = findFirstMp4MoofOffset(merged);
                if (moofOff > 0) {
                    merged = merged.slice(moofOff);
                }
            }

            const parts = initBytes ? [initBytes, merged] : [merged];
            const replayBlob = new Blob(parts, { type: this.mimeType });
            return {
                blob: replayBlob,
                mimeType: this.mimeType,
                chunkCount: chunks.length,
                byteSize: replayBlob.size,
                durationSec,
            };
        }

        async getSessionStats() {
            const retainedCount = this.completedSegments.length;
            let storageInfo = null;
            if (navigator.storage && navigator.storage.estimate) {
                try {
                    storageInfo = await navigator.storage.estimate();
                } catch (_) {}
            }
            return {
                sessionId: this.sessionId,
                completedCount: retainedCount,
                maxCompletedDeliveries: this.maxCompletedDeliveries,
                activeDeliveryNumber: this.activeSegment ? this.activeSegment.deliveryNumber : 1,
                drsFrozen: this.drsFrozen,
                lastPersistedSeq: this.lastPersistedSeq,
                storageFailed: this.storageFailed,
                storage: storageInfo,
            };
        }

        _notify() {
            this.onStateChange({
                completedCount: this.completedSegments.length,
                maxCompletedDeliveries: this.maxCompletedDeliveries,
                activeDeliveryNumber: this.activeSegment ? this.activeSegment.deliveryNumber : 1,
                drsFrozen: this.drsFrozen,
                lastPersistedSeq: this.lastPersistedSeq,
                storageFailed: this.storageFailed,
            });
        }
    }

    global.DeliveryVideoMemory = DeliveryVideoMemory;
    global.CricVideoMemoryUtils = {
        findPatternIndices,
        rebaseWebmClusterTimecodes,
    };
})(window);
