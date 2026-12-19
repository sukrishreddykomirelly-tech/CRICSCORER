// video_memory.js - Chunked IndexedDB video store + 2-completed-delivery rolling memory + DRS freeze protection

(function (global) {
    const DB_NAME = "cricscorer_drs_video_v1";
    const DB_VERSION = 1;

    // WebM EBML Element IDs
    const WEBM_EBML_ID = 0x1a45dfa3;
    const WEBM_SEGMENT_ID = 0x18538067;
    const WEBM_TRACKS_ID = 0x1654ae6b;
    const WEBM_CLUSTER_ID_NUM = 0x1f43b675;
    const WEBM_CLUSTER_ID = [0x1f, 0x43, 0xb6, 0x75];

    const VALID_CLUSTER_CHILD_IDS = new Set([
        0xe7,   // Timestamp / Timecode
        0xa7,   // Position
        0xab,   // PrevSize
        0x5854, // SilentTracks
        0xa3,   // SimpleBlock
        0xa0,   // BlockGroup
        0xec,   // Void
        0xbf,   // CRC-32
    ]);

    function readEbmlVintWidth(firstByte) {
        if (!firstByte) return 0;
        for (let len = 1; len <= 8; len++) {
            if (firstByte & (1 << (8 - len))) {
                return len;
            }
        }
        return 0;
    }

    function readEbmlElementId(bytes, pos) {
        if (!bytes || pos < 0 || pos >= bytes.length) return null;
        const idLen = readEbmlVintWidth(bytes[pos]);
        if (idLen < 1 || idLen > 4 || pos + idLen > bytes.length) return null;
        let id = 0;
        for (let i = 0; i < idLen; i++) {
            id = id * 256 + bytes[pos + i];
        }
        return { id, idLen };
    }

    function readEbmlDataSize(bytes, pos) {
        if (!bytes || pos < 0 || pos >= bytes.length) return null;
        const sizeLen = readEbmlVintWidth(bytes[pos]);
        if (sizeLen < 1 || sizeLen > 8 || pos + sizeLen > bytes.length) return null;
        const mask = (1 << (8 - sizeLen)) - 1;
        const firstVal = bytes[pos] & mask;
        let allOnes = firstVal === mask;
        let size = firstVal;
        for (let i = 1; i < sizeLen; i++) {
            const b = bytes[pos + i];
            if (b !== 0xff) allOnes = false;
            size = size * 256 + b;
        }
        return { size, sizeLen, isUnknown: allOnes };
    }

    function readEbmlUint(bytes, pos, len) {
        if (len <= 0 || len > 8 || pos + len > bytes.length) return 0;
        let val = 0;
        for (let i = 0; i < len; i++) {
            val = val * 256 + bytes[pos + i];
        }
        return val;
    }

    function writeEbmlDataSizeFixed(bytes, pos, sizeLen, newValue) {
        if (sizeLen < 1 || sizeLen > 8 || pos + sizeLen > bytes.length) return false;
        const marker = 1 << (8 - sizeLen);
        let rem = Math.max(0, Math.floor(newValue));
        for (let i = sizeLen - 1; i >= 1; i--) {
            bytes[pos + i] = rem & 0xff;
            rem = Math.floor(rem / 256);
        }
        const mask = marker - 1;
        if (rem > mask) return false;
        bytes[pos] = marker | (rem & mask);
        return true;
    }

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

    function parseTracksElementForVideoTrack(bytes, tracksBodyStart, tracksBodyEnd) {
        let pos = tracksBodyStart;
        while (pos < tracksBodyEnd) {
            const idInfo = readEbmlElementId(bytes, pos);
            if (!idInfo) break;
            const szInfo = readEbmlDataSize(bytes, pos + idInfo.idLen);
            if (!szInfo || szInfo.isUnknown) break;
            const childStart = pos + idInfo.idLen + szInfo.sizeLen;
            const childEnd = Math.min(tracksBodyEnd, childStart + szInfo.size);
            if (idInfo.id === 0xae) {
                let trackNum = null;
                let trackType = null;
                let tp = childStart;
                while (tp < childEnd) {
                    const tid = readEbmlElementId(bytes, tp);
                    if (!tid) break;
                    const tsz = readEbmlDataSize(bytes, tp + tid.idLen);
                    if (!tsz || tsz.isUnknown) break;
                    const vStart = tp + tid.idLen + tsz.sizeLen;
                    const vEnd = Math.min(childEnd, vStart + tsz.size);
                    if (tid.id === 0xd7) {
                        trackNum = readEbmlUint(bytes, vStart, vEnd - vStart);
                    } else if (tid.id === 0x83) {
                        trackType = readEbmlUint(bytes, vStart, vEnd - vStart);
                    }
                    tp = vEnd;
                }
                if (trackType === 1 && trackNum !== null) {
                    return trackNum;
                }
            }
            pos = childEnd;
        }
        return null;
    }

    /**
     * Parse the WebM Tracks element (TrackType == 1) from initSegmentBytes
     * so audio packets (e.g. Opus Track 1/2) are never mistaken for video keyframes.
     */
    function parseWebmVideoTrackNumber(initBytes) {
        if (!initBytes || initBytes.length < 8) return null;
        let pos = 0;
        if (initBytes.length >= 4 && initBytes[0] === 0x1a && initBytes[1] === 0x45) {
            while (pos < initBytes.length) {
                const idInfo = readEbmlElementId(initBytes, pos);
                if (!idInfo) break;
                const szInfo = readEbmlDataSize(initBytes, pos + idInfo.idLen);
                if (!szInfo) break;
                const bodyStart = pos + idInfo.idLen + szInfo.sizeLen;
                if (idInfo.id === WEBM_SEGMENT_ID) {
                    pos = bodyStart;
                    continue;
                }
                if (szInfo.isUnknown) break;
                const bodyEnd = Math.min(initBytes.length, bodyStart + szInfo.size);
                if (idInfo.id === WEBM_TRACKS_ID) {
                    const found = parseTracksElementForVideoTrack(initBytes, bodyStart, bodyEnd);
                    if (found !== null) return found;
                }
                pos = bodyEnd;
            }
        }
        // Fallback scan for Tracks (0x1654AE6B) in truncated headers
        const hits = findPatternIndices(initBytes, [0x16, 0x54, 0xae, 0x6b]);
        for (const h of hits) {
            const szInfo = readEbmlDataSize(initBytes, h + 4);
            if (!szInfo || szInfo.isUnknown || h + 4 + szInfo.sizeLen + szInfo.size > initBytes.length) {
                continue;
            }
            const bodyStart = h + 4 + szInfo.sizeLen;
            const found = parseTracksElementForVideoTrack(initBytes, bodyStart, bodyStart + szInfo.size);
            if (found !== null) return found;
        }
        return null;
    }

    function blockGroupHasReference(bytes, bgStart, bgEnd) {
        let p = bgStart;
        while (p < bgEnd) {
            const cid = readEbmlElementId(bytes, p);
            if (!cid) break;
            const csz = readEbmlDataSize(bytes, p + cid.idLen);
            if (!csz || csz.isUnknown) break;
            const cBodyStart = p + cid.idLen + csz.sizeLen;
            const cBodyEnd = Math.min(bgEnd, cBodyStart + csz.size);
            if (cid.id === 0xfb) return true;
            p = cBodyEnd;
        }
        return false;
    }

    function blockGroupVideoInfo(bytes, bgStart, bgEnd) {
        let p = bgStart;
        let trackNum = null;
        let hasRef = false;
        let relTime = 0;
        while (p < bgEnd) {
            const cid = readEbmlElementId(bytes, p);
            if (!cid) break;
            const csz = readEbmlDataSize(bytes, p + cid.idLen);
            if (!csz || csz.isUnknown) break;
            const cBodyStart = p + cid.idLen + csz.sizeLen;
            const cBodyEnd = Math.min(bgEnd, cBodyStart + csz.size);
            if (cid.id === 0xfb) {
                hasRef = true;
            } else if (cid.id === 0xa1 && cBodyEnd - cBodyStart >= 4) {
                const tr = readEbmlDataSize(bytes, cBodyStart);
                if (tr && cBodyStart + tr.sizeLen + 3 <= cBodyEnd) {
                    trackNum = tr.size;
                    const rawRel = (bytes[cBodyStart + tr.sizeLen] << 8) | bytes[cBodyStart + tr.sizeLen + 1];
                    relTime = rawRel >= 0x8000 ? rawRel - 0x10000 : rawRel;
                }
            }
            p = cBodyEnd;
        }
        return trackNum === null ? null : { trackNum, isKeyframe: !hasRef, relTime };
    }

    function inspectSimpleBlockHeader(bytes, bodyStart, bodyEnd) {
        if (bodyEnd - bodyStart < 4) return null;
        const tr = readEbmlDataSize(bytes, bodyStart);
        if (!tr || bodyStart + tr.sizeLen + 3 > bodyEnd) return null;
        const rawRel = (bytes[bodyStart + tr.sizeLen] << 8) | bytes[bodyStart + tr.sizeLen + 1];
        const relTime = rawRel >= 0x8000 ? rawRel - 0x10000 : rawRel;
        const flags = bytes[bodyStart + tr.sizeLen + 2];
        return {
            trackNum: tr.size,
            relTime,
            isKeyframe: Boolean(flags & 0x80),
        };
    }

    /**
     * Validate and inspect a single WebM Cluster at cOff using EBML sizes.
     * Rejects random 0x1F43B675 matches inside compressed video/audio payloads.
     */
    function parseWebmClusterAt(bytes, cOff, videoTrackNumber = 1, maxScanEnd = bytes.length) {
        if (!bytes || cOff < 0 || cOff + 6 > maxScanEnd) return null;
        if (
            bytes[cOff] !== 0x1f ||
            bytes[cOff + 1] !== 0x43 ||
            bytes[cOff + 2] !== 0xb6 ||
            bytes[cOff + 3] !== 0x75
        ) {
            return null;
        }
        const szInfo = readEbmlDataSize(bytes, cOff + 4);
        if (!szInfo) return null;
        const bodyStart = cOff + 4 + szInfo.sizeLen;
        if (!szInfo.isUnknown && szInfo.size < 3) return null;
        const bodyEnd = szInfo.isUnknown
            ? maxScanEnd
            : Math.min(maxScanEnd, bodyStart + szInfo.size);

        let pos = bodyStart;
        let timecodeOffset = null;
        let timecodeLen = 0;
        let timecodeMs = null;
        let validChildren = 0;
        let videoBlocks = 0;
        let videoKeyframes = 0;
        let firstVideoIsKeyframe = false;
        let firstVideoKeyframeOffset = null;
        let firstVideoKeyframeRelMs = 0;
        let clusterEnd = bodyEnd;
        let lastChildEnd = bodyStart;

        while (pos < bodyEnd) {
            const idInfo = readEbmlElementId(bytes, pos);
            if (!idInfo) break;
            if (idInfo.id === WEBM_CLUSTER_ID_NUM) {
                clusterEnd = pos;
                break;
            }
            if (!VALID_CLUSTER_CHILD_IDS.has(idInfo.id)) {
                if (validChildren === 0) return null;
                break;
            }
            const csz = readEbmlDataSize(bytes, pos + idInfo.idLen);
            if (!csz || csz.isUnknown) {
                if (validChildren === 0) return null;
                break;
            }
            const cBodyStart = pos + idInfo.idLen + csz.sizeLen;
            const cBodyEnd = cBodyStart + csz.size;
            if (cBodyEnd > bodyEnd) {
                // Element extends past current chunk/buffer; valid only if Timecode was already seen cleanly
                if (timecodeMs === null) return null;
                lastChildEnd = cBodyEnd;
                validChildren++;
                break;
            }

            validChildren++;
            if (idInfo.id === 0xe7) {
                const len = cBodyEnd - cBodyStart;
                if (len < 1 || len > 8) return null;
                timecodeOffset = cBodyStart;
                timecodeLen = len;
                timecodeMs = readEbmlUint(bytes, cBodyStart, len);
            } else if (idInfo.id === 0xa3) {
                const sb = inspectSimpleBlockHeader(bytes, cBodyStart, cBodyEnd);
                if (!sb) return null;
                if (sb.trackNum === videoTrackNumber) {
                    if (videoBlocks === 0) {
                        firstVideoIsKeyframe = sb.isKeyframe;
                    }
                    videoBlocks++;
                    if (sb.isKeyframe) {
                        videoKeyframes++;
                        if (firstVideoKeyframeOffset === null) {
                            firstVideoKeyframeOffset = pos;
                            firstVideoKeyframeRelMs = sb.relTime;
                        }
                    }
                }
            } else if (idInfo.id === 0xa0) {
                const bg = blockGroupVideoInfo(bytes, cBodyStart, cBodyEnd);
                if (bg && bg.trackNum === videoTrackNumber) {
                    if (videoBlocks === 0) {
                        firstVideoIsKeyframe = bg.isKeyframe;
                    }
                    videoBlocks++;
                    if (bg.isKeyframe) {
                        videoKeyframes++;
                        if (firstVideoKeyframeOffset === null) {
                            firstVideoKeyframeOffset = pos;
                            firstVideoKeyframeRelMs = bg.relTime;
                        }
                    }
                }
            }

            pos = cBodyEnd;
            lastChildEnd = cBodyEnd;
            // Cluster header check: Timecode (0xE7) must appear within the first few metadata elements
            if (timecodeMs === null && validChildren >= 5) {
                return null;
            }
        }

        if (timecodeMs === null || validChildren === 0) {
            return null;
        }
        return {
            offset: cOff,
            sizeLen: szInfo.sizeLen,
            isUnknownSize: szInfo.isUnknown,
            bodyStart,
            endOffset: szInfo.isUnknown ? clusterEnd : Math.min(maxScanEnd, bodyStart + szInfo.size),
            nextElemHint: lastChildEnd,
            timecodeOffset,
            timecodeLen,
            timecodeMs,
            videoBlocks,
            videoKeyframes,
            firstVideoIsKeyframe,
            firstVideoKeyframeOffset,
            firstVideoKeyframeRelMs,
        };
    }

    /**
     * EBML-aware scan of real WebM Clusters in a byte buffer.
     * Walks element sizes cleanly from offset 0 (when EBML header is present) or
     * skips frame payloads between validated Clusters so compressed bytes never trigger false Clusters.
     */
    function scanWebmClusters(bytes, videoTrackNumber = 1, startHint = 0) {
        const clusters = [];
        if (!bytes || bytes.length < 8) return clusters;

        let pos = Math.max(0, startHint);
        if (pos === 0 && bytes.length >= 4 && bytes[0] === 0x1a && bytes[1] === 0x45) {
            while (pos < bytes.length) {
                const idInfo = readEbmlElementId(bytes, pos);
                if (!idInfo) break;
                const szInfo = readEbmlDataSize(bytes, pos + idInfo.idLen);
                if (!szInfo) break;
                const bodyStart = pos + idInfo.idLen + szInfo.sizeLen;
                if (idInfo.id === WEBM_SEGMENT_ID) {
                    pos = bodyStart;
                    continue;
                }
                if (idInfo.id === WEBM_CLUSTER_ID_NUM) {
                    break;
                }
                if (szInfo.isUnknown) break;
                pos = bodyStart + szInfo.size;
            }
        }

        while (pos <= bytes.length - 6) {
            if (
                bytes[pos] === 0x1f &&
                bytes[pos + 1] === 0x43 &&
                bytes[pos + 2] === 0xb6 &&
                bytes[pos + 3] === 0x75
            ) {
                const c = parseWebmClusterAt(bytes, pos, videoTrackNumber, bytes.length);
                if (c) {
                    clusters.push(c);
                    pos = Math.max(pos + 4, c.endOffset);
                    continue;
                }
            }
            pos++;
        }
        return clusters;
    }

    /**
     * Strip leading non-keyframe video frames (and earlier audio packets) from the very first
     * Cluster when splicing mid-GOP so Chromium's decoder always starts on a Video Keyframe.
     */
    function trimLeadingPreKeyframeFrames(clusterBytes, firstCluster, videoTrackNumber) {
        if (
            !firstCluster ||
            firstCluster.firstVideoIsKeyframe ||
            firstCluster.firstVideoKeyframeOffset === null
        ) {
            return { trimmed: clusterBytes, trimmedRelMs: 0 };
        }
        const cStart = firstCluster.offset;
        const cEnd = firstCluster.endOffset;
        const kfRelMs = firstCluster.firstVideoKeyframeRelMs || 0;
        const outParts = [];
        // Keep Cluster ID + Size VINT + metadata up to first SimpleBlock/BlockGroup
        let pos = firstCluster.bodyStart;
        let seenVideoKf = false;
        let cutAny = false;
        let headerEnd = firstCluster.bodyStart;

        while (pos < cEnd) {
            const idInfo = readEbmlElementId(clusterBytes, pos);
            if (!idInfo || idInfo.id === WEBM_CLUSTER_ID_NUM) break;
            const csz = readEbmlDataSize(clusterBytes, pos + idInfo.idLen);
            if (!csz || csz.isUnknown) break;
            const cBodyStart = pos + idInfo.idLen + csz.sizeLen;
            const cBodyEnd = Math.min(cEnd, cBodyStart + csz.size);
            if (idInfo.id === 0xa3 || idInfo.id === 0xa0) {
                break;
            }
            headerEnd = cBodyEnd;
            pos = cBodyEnd;
        }
        outParts.push(clusterBytes.slice(cStart, headerEnd));

        pos = headerEnd;
        let keptBodyLen = headerEnd - firstCluster.bodyStart;
        while (pos < cEnd) {
            const idInfo = readEbmlElementId(clusterBytes, pos);
            if (!idInfo || idInfo.id === WEBM_CLUSTER_ID_NUM) break;
            const csz = readEbmlDataSize(clusterBytes, pos + idInfo.idLen);
            if (!csz || csz.isUnknown) break;
            const cBodyStart = pos + idInfo.idLen + csz.sizeLen;
            const cBodyEnd = Math.min(cEnd, cBodyStart + csz.size);
            if (cBodyEnd > cEnd) break;

            let keepElem = true;
            if (!seenVideoKf && (idInfo.id === 0xa3 || idInfo.id === 0xa0)) {
                const info =
                    idInfo.id === 0xa3
                        ? inspectSimpleBlockHeader(clusterBytes, cBodyStart, cBodyEnd)
                        : blockGroupVideoInfo(clusterBytes, cBodyStart, cBodyEnd);
                if (info && info.trackNum === videoTrackNumber) {
                    if (info.isKeyframe) {
                        seenVideoKf = true;
                    } else {
                        keepElem = false;
                        cutAny = true;
                    }
                } else if (info && info.relTime < kfRelMs - 40) {
                    keepElem = false;
                    cutAny = true;
                }
            }

            if (keepElem) {
                outParts.push(clusterBytes.slice(pos, cBodyEnd));
                keptBodyLen += cBodyEnd - pos;
            }
            pos = cBodyEnd;
        }

        if (!cutAny || !seenVideoKf) {
            return { trimmed: clusterBytes, trimmedRelMs: 0 };
        }

        const tailAfterFirst = clusterBytes.slice(cEnd);
        let firstLen = 0;
        for (const p of outParts) firstLen += p.length;
        const result = new Uint8Array(firstLen + tailAfterFirst.length);
        let wp = 0;
        for (const p of outParts) {
            result.set(p, wp);
            wp += p.length;
        }
        if (!firstCluster.isUnknownSize) {
            writeEbmlDataSizeFixed(result, cStart + 4, firstCluster.sizeLen, keptBodyLen);
        }
        result.set(tailAfterFirst, wp);
        return { trimmed: result, trimmedRelMs: Math.max(0, kfRelMs) };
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

    /**
     * Rebase WebM Cluster Timecode (0xE7) in-place across EBML-validated Clusters
     * so every replay segment starts cleanly at 00:00 while preserving exact duration.
     * Returns { clusterCount, maxRebasedMs, baseTimecodeMs }.
     */
    function rebaseWebmClusterTimecodes(clusterBytes, videoTrackNumber = 1) {
        const clusters = scanWebmClusters(clusterBytes, videoTrackNumber);
        if (!clusters.length) return { clusterCount: 0, maxRebasedMs: 0, baseTimecodeMs: null };

        let baseTimecodeMs = null;
        let maxRebasedMs = 0;
        for (const c of clusters) {
            if (c.timecodeOffset === null || c.timecodeMs === null) continue;
            if (baseTimecodeMs === null) {
                baseTimecodeMs = c.timecodeMs;
            }
            const rebased = Math.max(0, c.timecodeMs - baseTimecodeMs);
            if (rebased > maxRebasedMs) {
                maxRebasedMs = rebased;
            }
            let rem = rebased;
            for (let b = c.timecodeLen - 1; b >= 0; b--) {
                clusterBytes[c.timecodeOffset + b] = rem & 0xff;
                rem = Math.floor(rem / 256);
            }
        }
        return { clusterCount: clusters.length, maxRebasedMs, baseTimecodeMs };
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
            this.videoTrackNumber = 1;
            this.initSegmentBytes = null;
            this._initHeaderComplete = false;
            this._initPendingParts = [];
            this._ebmlSkipRemaining = 0;
            this._lastClusterTimecodeMs = null;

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
            this.videoTrackNumber = 1;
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
            this._ebmlSkipRemaining = 0;
            this._lastClusterTimecodeMs = null;

            const tx = this.db.transaction(["sessions", "segments"], "readwrite");
            tx.objectStore("sessions").put({
                sessionId: this.sessionId,
                matchId: this.matchId,
                mimeType: this.mimeType,
                containerKind: this.containerKind,
                videoTrackNumber: this.videoTrackNumber,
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
                startBoundaryTimecodeMs: 0,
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
            let keyframeClusterOffsets = [];
            let clustersMeta = [];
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
                    const parsedTrack = parseWebmVideoTrackNumber(accum);
                    const vTrack = parsedTrack !== null ? parsedTrack : this.videoTrackNumber;
                    const foundClusters = scanWebmClusters(accum, vTrack, 0);
                    if (foundClusters.length > 0) {
                        const firstClusterOff = foundClusters[0].offset;
                        this.initSegmentBytes = accum.slice(0, firstClusterOff);
                        const finalTrack = parseWebmVideoTrackNumber(this.initSegmentBytes);
                        this.videoTrackNumber = finalTrack !== null ? finalTrack : vTrack;
                        this._initHeaderComplete = true;
                        this._initPendingParts = [];
                        justCompletedInit = true;

                        // Re-scan Clusters inside accum using exact videoTrackNumber
                        const verifiedClusters = scanWebmClusters(accum, this.videoTrackNumber, firstClusterOff);
                        const prevLen = totalInitLen - bytes.length;
                        for (const c of verifiedClusters) {
                            if (c.offset >= prevLen) {
                                const relOff = c.offset - prevLen;
                                clusterOffsets.push(relOff);
                                if (c.videoKeyframes > 0) {
                                    keyframeClusterOffsets.push(relOff);
                                }
                                clustersMeta.push({
                                    offset: relOff,
                                    timecodeMs: c.timecodeMs,
                                    videoKeyframes: c.videoKeyframes,
                                    firstVideoIsKeyframe: c.firstVideoIsKeyframe,
                                });
                            }
                            if (c.timecodeMs !== null) {
                                this._lastClusterTimecodeMs = c.timecodeMs;
                            }
                        }
                        if (verifiedClusters.length > 0) {
                            const lastC = verifiedClusters[verifiedClusters.length - 1];
                            if (lastC.nextElemHint > accum.length) {
                                this._ebmlSkipRemaining = lastC.nextElemHint - accum.length;
                            }
                        }
                    } else {
                        // Still accumulating EBML/Tracks header before first validated Cluster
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
                        if (moofOff >= prevLen) {
                            clusterOffsets = [moofOff - prevLen];
                            keyframeClusterOffsets = [moofOff - prevLen];
                        }
                    } else {
                        this.initSegmentBytes = accum;
                    }
                }
            } else if (this.containerKind === "webm") {
                if (this._ebmlSkipRemaining >= bytes.length) {
                    this._ebmlSkipRemaining -= bytes.length;
                } else {
                    const scanStart = Math.max(0, this._ebmlSkipRemaining);
                    this._ebmlSkipRemaining = 0;
                    const foundClusters = scanWebmClusters(bytes, this.videoTrackNumber, scanStart);
                    for (const c of foundClusters) {
                        clusterOffsets.push(c.offset);
                        if (c.videoKeyframes > 0) {
                            keyframeClusterOffsets.push(c.offset);
                        }
                        clustersMeta.push({
                            offset: c.offset,
                            timecodeMs: c.timecodeMs,
                            videoKeyframes: c.videoKeyframes,
                            firstVideoIsKeyframe: c.firstVideoIsKeyframe,
                        });
                        if (c.timecodeMs !== null) {
                            this._lastClusterTimecodeMs = c.timecodeMs;
                        }
                    }
                    if (foundClusters.length > 0) {
                        const lastC = foundClusters[foundClusters.length - 1];
                        if (lastC.nextElemHint > bytes.length) {
                            this._ebmlSkipRemaining = lastC.nextElemHint - bytes.length;
                        }
                    }
                }
            } else {
                const moofOff = findFirstMp4MoofOffset(bytes);
                if (moofOff >= 0) {
                    clusterOffsets = [moofOff];
                    keyframeClusterOffsets = [moofOff];
                }
            }

            const chunkRecord = {
                sessionId: this.sessionId,
                seq,
                ts,
                size: blob.size,
                blob,
                clusterOffsets,
                keyframeClusterOffsets,
                hasVideoKeyframe: keyframeClusterOffsets.length > 0,
                clustersMeta,
                lastTimecodeMs: this._lastClusterTimecodeMs,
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
                        existing.videoTrackNumber = this.videoTrackNumber;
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
                hasCompleteInit: this._initHeaderComplete,
                endTimecodeMs: this._lastClusterTimecodeMs,
                deliveryMeta,
            };

            // If init header hasn't completed yet, keep nextActive starting from 0 so it retains the full header + Cluster 0
            const nextStartSeq =
                this._initHeaderComplete && this.lastPersistedSeq >= 0 ? this.lastPersistedSeq : 0;
            const nextActive = {
                sessionId: this.sessionId,
                segmentId: this.nextSegmentId++,
                deliveryNumber: finished.deliveryNumber + 1,
                status: "active",
                startTs: now,
                endTs: null,
                startChunkSeq: nextStartSeq,
                endChunkSeq: this.lastPersistedSeq >= 0 ? this.lastPersistedSeq : null,
                startBoundaryTimecodeMs: this._lastClusterTimecodeMs,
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

        async _findClusterSafeStartSeq(targetSeq, requireKeyframe = true, maxForwardSeq = null) {
            if (targetSeq < 0) return 0;
            if (this.containerKind !== "webm") return targetSeq;
            const tx = this.db.transaction(["chunks"], "readonly");
            const chunkStore = tx.objectStore("chunks");

            // 1. Walk backward from targetSeq to find the nearest chunk with a Video Keyframe Cluster (or any Cluster)
            for (let s = targetSeq; s >= 0; s--) {
                const rec = await idbRequest(chunkStore.get([this.sessionId, s]));
                if (!rec) continue;
                if (requireKeyframe) {
                    if (rec.hasVideoKeyframe) return s;
                } else if (Array.isArray(rec.clusterOffsets) && rec.clusterOffsets.length > 0) {
                    return s;
                }
            }

            // 2. If no preceding keyframe exists (e.g. chunk 0 was partial header), search forward within segment
            if (maxForwardSeq !== null && maxForwardSeq > targetSeq) {
                for (let s = targetSeq + 1; s <= maxForwardSeq; s++) {
                    const rec = await idbRequest(chunkStore.get([this.sessionId, s]));
                    if (!rec) continue;
                    if (requireKeyframe && rec.hasVideoKeyframe) return s;
                    if (!requireKeyframe && Array.isArray(rec.clusterOffsets) && rec.clusterOffsets.length > 0) {
                        return s;
                    }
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
                return {
                    blob: null,
                    mimeType: this.mimeType,
                    chunkCount: 0,
                    byteSize: 0,
                    durationSec: 0,
                    deliveryStartOffsetSec: 0,
                    reason: "no_chunks",
                };
            }
            await this.flushWrites();

            let initBytes = this.initSegmentBytes;
            let videoTrackNum = this.videoTrackNumber || 1;
            let initComplete = this._initHeaderComplete;
            if (!initBytes || !initComplete) {
                const sTx = this.db.transaction(["sessions"], "readonly");
                const sRec = await idbRequest(sTx.objectStore("sessions").get(this.sessionId));
                if (sRec && sRec.initSegmentBytes) {
                    initBytes = new Uint8Array(sRec.initSegmentBytes);
                    if (sRec.videoTrackNumber) videoTrackNum = sRec.videoTrackNumber;
                }
            }

            if (this.containerKind === "webm") {
                const parsedTrack = parseWebmVideoTrackNumber(initBytes);
                if (parsedTrack !== null) videoTrackNum = parsedTrack;
                if (!initComplete || !initBytes || initBytes.length === 0) {
                    return {
                        blob: null,
                        mimeType: this.mimeType,
                        chunkCount: 0,
                        byteSize: 0,
                        durationSec: 0,
                        deliveryStartOffsetSec: 0,
                        reason: "incomplete_header",
                    };
                }
            }

            const safeStartSeq = await this._findClusterSafeStartSeq(
                segment.startChunkSeq,
                true,
                segment.endChunkSeq
            );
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
                return {
                    blob: null,
                    mimeType: this.mimeType,
                    chunkCount: 0,
                    byteSize: 0,
                    durationSec: 0,
                    deliveryStartOffsetSec: 0,
                    reason: "no_chunks",
                };
            }

            const partArrays = [];
            for (let i = 0; i < chunks.length; i++) {
                const rec = chunks[i];
                const buf = new Uint8Array(await rec.blob.arrayBuffer());
                if (i === 0 && this.containerKind === "webm") {
                    const kfOffs = Array.isArray(rec.keyframeClusterOffsets) ? rec.keyframeClusterOffsets : [];
                    const clOffs = Array.isArray(rec.clusterOffsets) ? rec.clusterOffsets : [];
                    if (kfOffs.length > 0) {
                        partArrays.push(buf.slice(kfOffs[0]));
                    } else if (clOffs.length > 0) {
                        partArrays.push(buf.slice(clOffs[0]));
                    } else if (rec.seq === 0 && initBytes && buf.length > initBytes.length) {
                        partArrays.push(buf.slice(initBytes.length));
                    } else {
                        partArrays.push(buf);
                    }
                } else if (i === 0 && Array.isArray(rec.clusterOffsets) && rec.clusterOffsets.length > 0) {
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
            let deliveryStartOffsetSec = 0;

            if (this.containerKind === "webm") {
                const clusters = scanWebmClusters(merged, videoTrackNum, 0);
                if (!clusters.length) {
                    return {
                        blob: null,
                        mimeType: this.mimeType,
                        chunkCount: chunks.length,
                        byteSize: 0,
                        durationSec: 0,
                        deliveryStartOffsetSec: 0,
                        reason: "no_clusters",
                    };
                }

                // Ensure merged begins at the first Cluster containing a Video Keyframe
                const firstKfIdx = clusters.findIndex((c) => c.videoKeyframes > 0);
                if (firstKfIdx < 0) {
                    return {
                        blob: null,
                        mimeType: this.mimeType,
                        chunkCount: chunks.length,
                        byteSize: 0,
                        durationSec: 0,
                        deliveryStartOffsetSec: 0,
                        reason: "no_video_keyframe",
                    };
                }

                let activeClusters = clusters;
                if (firstKfIdx > 0 || clusters[0].offset > 0) {
                    merged = merged.slice(clusters[firstKfIdx].offset);
                    activeClusters = scanWebmClusters(merged, videoTrackNum, 0);
                }
                if (!activeClusters.length || activeClusters[0].videoKeyframes <= 0) {
                    return {
                        blob: null,
                        mimeType: this.mimeType,
                        chunkCount: chunks.length,
                        byteSize: 0,
                        durationSec: 0,
                        deliveryStartOffsetSec: 0,
                        reason: "no_video_keyframe",
                    };
                }

                const trimRes = trimLeadingPreKeyframeFrames(merged, activeClusters[0], videoTrackNum);
                merged = trimRes.trimmed;
                const trimmedRelMs = trimRes.trimmedRelMs || 0;

                const info = rebaseWebmClusterTimecodes(merged, videoTrackNum);
                if (!info || info.clusterCount === 0) {
                    return {
                        blob: null,
                        mimeType: this.mimeType,
                        chunkCount: chunks.length,
                        byteSize: 0,
                        durationSec: 0,
                        deliveryStartOffsetSec: 0,
                        reason: "no_clusters",
                    };
                }

                if (info.maxRebasedMs > 0) {
                    const estStep =
                        info.clusterCount > 1
                            ? info.maxRebasedMs / (info.clusterCount - 1)
                            : 1000;
                    durationSec = (info.maxRebasedMs + estStep) / 1000;
                }

                // Compute delivery-start offset inside the pre-roll aligned replay
                let preRollMs = 0;
                if (
                    safeStartSeq <= segment.startChunkSeq &&
                    typeof segment.startBoundaryTimecodeMs === "number" &&
                    info.baseTimecodeMs !== null
                ) {
                    preRollMs = Math.max(0, segment.startBoundaryTimecodeMs - (info.baseTimecodeMs + trimmedRelMs));
                } else if (safeStartSeq < segment.startChunkSeq && chunks[0].ts && segment.startTs) {
                    preRollMs = Math.max(0, segment.startTs - chunks[0].ts - trimmedRelMs);
                }
                const minKeyframeStartSec = trimmedRelMs > 0 ? trimmedRelMs / 1000 : 0;
                const rawStartSec = Math.max(minKeyframeStartSec, (preRollMs + trimmedRelMs) / 1000);
                deliveryStartOffsetSec =
                    durationSec > 0.4
                        ? Math.max(0, Math.min(rawStartSec, durationSec - 0.25))
                        : 0;
            } else {
                const moofOff = findFirstMp4MoofOffset(merged);
                if (moofOff < 0) {
                    return {
                        blob: null,
                        mimeType: this.mimeType,
                        chunkCount: chunks.length,
                        byteSize: 0,
                        durationSec: 0,
                        deliveryStartOffsetSec: 0,
                        reason: "no_clusters",
                    };
                }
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
                deliveryStartOffsetSec,
                reason: null,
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
        parseWebmVideoTrackNumber,
        parseWebmClusterAt,
        scanWebmClusters,
        trimLeadingPreKeyframeFrames,
        rebaseWebmClusterTimecodes,
    };
})(window);
