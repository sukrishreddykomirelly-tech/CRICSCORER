// camera_scoring.js - Mandatory landscape Camera Scoring + DRS integration with existing CricScorer APIs

(function () {
    const cfg = window.CAMERA_SCORING_CONFIG;
    const matchId = cfg.matchId;

    let matchState = null;
    let activeExtra = null;
    let isScoringInProgress = false;
    let hasBatterLeft = true;
    let sessionStarted = false;

    const gateEl = document.getElementById("cs-orientation-gate");
    const gateTitleEl = document.getElementById("cs-gate-title");
    const gateDescEl = document.getElementById("cs-gate-desc");
    const gateErrEl = document.getElementById("cs-gate-error");
    const btnStartSession = document.getElementById("btn-start-camera-session");

    const previewEl = document.getElementById("cs-camera-preview");
    const cameraSelectEl = document.getElementById("cs-camera-select");
    const recPillEl = document.getElementById("cs-rec-pill");
    const recLabelEl = document.getElementById("cs-rec-label");
    const memoryPillEl = document.getElementById("cs-memory-pill");
    const storagePillEl = document.getElementById("cs-storage-pill");
    const warnStripEl = document.getElementById("cs-storage-warning");

    const teamTitleEl = document.getElementById("cs-team-title");
    const runsWktsEl = document.getElementById("cs-runs-wkts");
    const oversEl = document.getElementById("cs-overs");
    const crrEl = document.getElementById("cs-crr");
    const chaseLineEl = document.getElementById("cs-chase-line");
    const strikerNameEl = document.getElementById("cs-striker-name");
    const strikerFigEl = document.getElementById("cs-striker-fig");
    const nonStrikerNameEl = document.getElementById("cs-nonstriker-name");
    const nonStrikerFigEl = document.getElementById("cs-nonstriker-fig");
    const bowlerNameEl = document.getElementById("cs-bowler-name");
    const bowlerFigEl = document.getElementById("cs-bowler-fig");
    const overChipsEl = document.getElementById("cs-over-chips");
    const matchMetaEl = document.getElementById("cs-match-meta");

    const extraBtns = document.querySelectorAll(".cs-extra-btn");
    const runBtns = document.querySelectorAll(".cs-run-btn[data-runs]");
    const btnWicket = document.getElementById("btn-cs-wicket");
    const btnUndo = document.getElementById("btn-cs-undo");
    const btnSwap = document.getElementById("btn-cs-swap");
    const btnBowler = document.getElementById("btn-cs-bowler");
    const btnInn2 = document.getElementById("btn-cs-inn2");
    const btnEnd = document.getElementById("btn-cs-end");
    const btnDrs = document.getElementById("btn-drs-replay");
    const drsLabelEl = document.getElementById("btn-drs-label");

    const processingOverlay = document.getElementById("cs-processing-overlay");
    const overlayTitleEl = document.getElementById("cs-overlay-title");
    const overlaySubEl = document.getElementById("cs-overlay-sub");

    // Modals
    const wicketModal = document.getElementById("cs-wicket-modal");
    const wicketTypeSelect = document.getElementById("cs-wicket-type");
    const playerDismissedSelect = document.getElementById("cs-player-dismissed");
    const fielderField = document.getElementById("cs-fielder-field");
    const fielderSelect = document.getElementById("cs-fielder-select");
    const runoutRunsField = document.getElementById("cs-runout-runs-field");
    const runoutRunsSelect = document.getElementById("cs-runout-runs");
    const newBatterSelect = document.getElementById("cs-new-batter");
    const nextStrikerSelect = document.getElementById("cs-next-striker");

    const bowlerModal = document.getElementById("cs-bowler-modal");
    const bowlerSelect = document.getElementById("cs-bowler-select");

    const inn2Modal = document.getElementById("cs-inn2-modal");
    const inn2Striker = document.getElementById("cs-inn2-striker");
    const inn2NonStriker = document.getElementById("cs-inn2-nonstriker");
    const inn2Bowler = document.getElementById("cs-inn2-bowler");

    const endModal = document.getElementById("cs-end-modal");
    const endOutcomeSelect = document.getElementById("cs-end-outcome");
    const endCustomDiv = document.getElementById("cs-end-custom");
    const endWinnerSelect = document.getElementById("cs-end-winner");
    const endMarginInput = document.getElementById("cs-end-margin");

    function showWarning(msg) {
        if (!warnStripEl) return;
        warnStripEl.textContent = msg;
        warnStripEl.classList.add("visible");
    }

    function clearWarning() {
        if (!warnStripEl) return;
        warnStripEl.classList.remove("visible");
    }

    const videoMemory = new window.DeliveryVideoMemory({
        onStateChange: (memState) => {
            if (memoryPillEl) {
                memoryPillEl.textContent = memState.drsFrozen
                    ? `LOCKED (${memState.completedCount}/2 + Active)`
                    : `Memory: ${memState.completedCount}/2`;
                memoryPillEl.classList.toggle("frozen", memState.drsFrozen);
            }
            if (drsLabelEl) {
                drsLabelEl.textContent = `DRS / REPLAY (${memState.completedCount}/2)`;
            }
        },
        onStorageWarning: (msg) => showWarning(msg),
        onStorageFailure: (err) => {
            showWarning(`Storage error: ${(err && err.message) || err}. Existing footage preserved.`);
        },
    });

    const recorder = new window.CameraRecorderController({
        videoMemory,
        previewEl,
        cameraSelectEl,
        onStatusChange: (status, label) => {
            if (recLabelEl) recLabelEl.textContent = label;
            if (recPillEl) {
                recPillEl.classList.toggle("rec", status === "recording");
                recPillEl.classList.toggle("frozen", status === "paused" || status === "interrupted");
            }
        },
        onStorageUpdate: (st) => {
            if (storagePillEl) {
                storagePillEl.textContent = `Free: ${st.freeMb.toFixed(0)} MB`;
            }
        },
        onError: (msg) => showWarning(msg),
    });

    const drsReplay = new window.DrsReplayController({
        videoMemory,
        recorder,
        onDecisionComplete: async () => {
            await loadMatchState();
        },
        onOverturnDelivery: async (choice) => {
            await applyDrsOverturn(choice);
        },
    });

    function isLandscapeViewport() {
        return window.innerWidth > window.innerHeight;
    }

    function setScoringControlsEnabled(enabled) {
        const disabled = !enabled || isScoringInProgress;
        runBtns.forEach((b) => (b.disabled = disabled));
        extraBtns.forEach((b) => (b.disabled = disabled));
        if (btnWicket) btnWicket.disabled = disabled;
        if (btnUndo) btnUndo.disabled = disabled;
        if (btnSwap) btnSwap.disabled = disabled;
        if (btnBowler) btnBowler.disabled = disabled;
        if (btnEnd) btnEnd.disabled = disabled;
        if (btnDrs) btnDrs.disabled = !sessionStarted || !isLandscapeViewport();
    }

    function updateOrientationGate() {
        const landscape = isLandscapeViewport();
        if (!landscape) {
            if (gateTitleEl) gateTitleEl.textContent = "Rotate Phone to Landscape";
            if (gateDescEl) {
                gateDescEl.textContent =
                    "Landscape orientation is mandatory for Camera Scoring + DRS. Please rotate your phone horizontally to continue.";
            }
            if (gateEl) gateEl.classList.remove("hidden");
            setScoringControlsEnabled(false);
            return false;
        }

        if (!sessionStarted) {
            if (gateTitleEl) gateTitleEl.textContent = "Start Camera Scoring + DRS";
            if (gateDescEl) {
                gateDescEl.textContent =
                    "Landscape ready. Tap below to lock landscape fullscreen, grant camera permission, and start continuous two-delivery recording.";
            }
            if (gateEl) gateEl.classList.remove("hidden");
            setScoringControlsEnabled(false);
            return false;
        }

        if (gateEl) gateEl.classList.add("hidden");
        setScoringControlsEnabled(true);
        return true;
    }

    async function requestLandscapeAndStartSession() {
        if (gateErrEl) {
            gateErrEl.style.display = "none";
            gateErrEl.textContent = "";
        }

        try {
            if (document.documentElement.requestFullscreen && !document.fullscreenElement) {
                await document.documentElement.requestFullscreen().catch(() => {});
            }
            if (screen.orientation && typeof screen.orientation.lock === "function") {
                await screen.orientation.lock("landscape").catch(() => {});
            }
        } catch (_) {}

        if (!isLandscapeViewport()) {
            if (gateErrEl) {
                gateErrEl.textContent =
                    "Your browser could not auto-rotate to landscape. Please turn on auto-rotate and rotate your phone horizontally, then tap Start again.";
                gateErrEl.style.display = "block";
            }
            updateOrientationGate();
            return;
        }

        try {
            btnStartSession.disabled = true;
            await recorder.startCameraAndRecording(matchId);
            sessionStarted = true;
            clearWarning();
            updateOrientationGate();
            await loadMatchState();
        } catch (err) {
            sessionStarted = false;
            if (gateErrEl) {
                gateErrEl.textContent = `Camera startup failed: ${err.message || err}`;
                gateErrEl.style.display = "block";
            }
            updateOrientationGate();
        } finally {
            btnStartSession.disabled = false;
        }
    }

    function showProcessing(title = "Scoring ball...", sub = "Please wait...") {
        if (isScoringInProgress) return false;
        isScoringInProgress = true;
        if (overlayTitleEl) overlayTitleEl.textContent = title;
        if (overlaySubEl) overlaySubEl.textContent = sub;
        if (processingOverlay) processingOverlay.classList.add("visible");
        setScoringControlsEnabled(false);
        return true;
    }

    function hideProcessing() {
        isScoringInProgress = false;
        if (processingOverlay) processingOverlay.classList.remove("visible");
        setScoringControlsEnabled(sessionStarted && isLandscapeViewport());
    }

    function getActiveInnings() {
        if (!matchState || matchState.current_innings_idx === -1) return null;
        return matchState.innings[matchState.current_innings_idx];
    }

    function getBattingSquad(inn) {
        if (!matchState || !inn) return [];
        const batId = Number(inn.batting_team_id);
        return Number(matchState.team1_id) === batId
            ? matchState.team1_squad || []
            : matchState.team2_squad || [];
    }

    function getBowlingSquad(inn) {
        if (!matchState || !inn) return [];
        const bowlId = Number(inn.bowling_team_id);
        return Number(matchState.team1_id) === bowlId
            ? matchState.team1_squad || []
            : matchState.team2_squad || [];
    }

    async function loadMatchState() {
        const res = await fetch(`/api/match/${matchId}/state`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        matchState = await res.json();
        renderScoreUI();
        return matchState;
    }

    function renderScoreUI() {
        if (!matchState) return;
        const inn = getActiveInnings();
        if (matchMetaEl) {
            matchMetaEl.textContent = `${matchState.team1_name} vs ${matchState.team2_name} • ${matchState.match_format} (${matchState.overs_limit} ov)`;
        }

        if (matchState.status === "completed") {
            window.location.href = `/match/${matchId}`;
            return;
        }
        if (!inn) return;

        if (teamTitleEl) {
            teamTitleEl.textContent = `${inn.batting_team_name} vs ${inn.bowling_team_name}`;
        }
        if (runsWktsEl) {
            runsWktsEl.textContent = `${inn.total_runs}/${inn.total_wickets}`;
        }
        if (oversEl) {
            oversEl.textContent = `(${inn.overs}/${matchState.overs_limit})`;
        }
        const crr = inn.balls_bowled > 0 ? ((inn.total_runs * 6) / inn.balls_bowled).toFixed(2) : "0.00";
        if (crrEl) crrEl.textContent = `CRR ${crr}`;

        if (chaseLineEl) {
            if (inn.target) {
                const need = Math.max(0, inn.target - inn.total_runs);
                const rem = Math.max(0, matchState.overs_limit * 6 - inn.balls_bowled);
                const rrr = rem > 0 ? ((need * 6) / rem).toFixed(2) : "0.00";
                chaseLineEl.textContent = `TARGET ${inn.target} • NEED ${need} OFF ${rem} • RRR ${rrr}`;
                chaseLineEl.style.display = "block";
            } else {
                chaseLineEl.style.display = "none";
            }
        }

        if (inn.striker) {
            strikerNameEl.textContent = `▶ ${inn.striker.name}`;
            strikerFigEl.textContent = `${inn.striker.runs} (${inn.striker.balls})`;
        } else {
            strikerNameEl.textContent = "▶ -";
            strikerFigEl.textContent = "0 (0)";
        }

        if (inn.non_striker) {
            nonStrikerNameEl.textContent = inn.non_striker.name;
            nonStrikerFigEl.textContent = `${inn.non_striker.runs} (${inn.non_striker.balls})`;
        } else {
            nonStrikerNameEl.textContent = "-";
            nonStrikerFigEl.textContent = "0 (0)";
        }

        if (inn.bowler) {
            bowlerNameEl.textContent = `Bowler: ${inn.bowler.name}`;
            bowlerFigEl.textContent = `${inn.bowler.wickets}-${inn.bowler.runs} (${inn.bowler.overs})`;
        } else {
            bowlerNameEl.textContent = "Bowler: Select";
            bowlerFigEl.textContent = "0-0 (0.0)";
        }

        if (overChipsEl) {
            overChipsEl.innerHTML = "";
            (inn.over_balls_log || []).slice(-6).forEach((b) => {
                const s = document.createElement("span");
                let cls = "cs-chip";
                if (b === "W") cls += " w";
                else if (b === "4") cls += " b4";
                else if (b === "6") cls += " b6";
                else if (b.includes("Wd") || b.includes("Nb") || b.includes("B") || b.includes("Lb")) cls += " ex";
                s.className = cls;
                s.textContent = b;
                overChipsEl.appendChild(s);
            });
        }

        // Check Innings 1 completed -> offer Start Innings 2
        const inn1Complete = inn.innings_number === 1 && inn.status === "completed";
        if (btnInn2) {
            btnInn2.style.display = inn1Complete ? "inline-flex" : "none";
        }
        if (inn1Complete && !inn2Modal.classList.contains("open")) {
            openInnings2Modal();
        } else if (
            inn.status === "ongoing" &&
            !inn.bowler &&
            inn.balls_bowled > 0 &&
            inn.balls_bowled % 6 === 0 &&
            !bowlerModal.classList.contains("open")
        ) {
            openBowlerModal();
        }
    }

    function generateCommentary(runsBat, runsExt, extraType, isWicket, wicketType, strikerName, bowlerName, dismissedName) {
        if (isWicket) {
            const dStr = dismissedName ? ` (${dismissedName} dismissed)` : "";
            return `${bowlerName} to ${strikerName}, WICKET! ${String(wicketType || "").replace(/_/g, " ").toUpperCase()}${dStr}`;
        }
        if (extraType === "wide") return `${bowlerName} to ${strikerName}, WIDE!`;
        if (extraType === "noball") return `${bowlerName} to ${strikerName}, NO BALL!`;
        if (extraType === "bye") return `${bowlerName} to ${strikerName}, BYES! ${runsExt} runs`;
        if (extraType === "legbye") return `${bowlerName} to ${strikerName}, LEG BYES! ${runsExt} runs`;
        if (runsBat === 4) return `${bowlerName} to ${strikerName}, FOUR!`;
        if (runsBat === 6) return `${bowlerName} to ${strikerName}, SIX!`;
        if (runsBat === 0) return `${bowlerName} to ${strikerName}, dot ball.`;
        return `${bowlerName} to ${strikerName}, ${runsBat} run(s).`;
    }

    function formatDeliveryLabel(inn, reqData) {
        const ov = `${reqData.over_number - 1}.${reqData.ball_of_over}`;
        if (reqData.is_wicket) return `Ov ${ov} • WICKET (${reqData.wicket_type || "out"})`;
        if (reqData.extra_type === "wide") return `Ov ${ov} • ${1 + (reqData.runs_extras || 0)}Wd`;
        if (reqData.extra_type === "noball") return `Ov ${ov} • ${1 + (reqData.runs_batter || 0) + (reqData.runs_extras || 0)}Nb`;
        if (reqData.extra_type === "bye") return `Ov ${ov} • ${reqData.runs_extras}B`;
        if (reqData.extra_type === "legbye") return `Ov ${ov} • ${reqData.runs_extras}Lb`;
        return `Ov ${ov} • ${reqData.runs_batter} run(s)`;
    }

    async function submitDeliveryPayload(reqData, inn) {
        const res = await fetch(`/api/match/${matchId}/delivery`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(reqData),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (data && data.error) throw new Error(data.error);

        // Flush boundary chunks and complete the rolling video delivery segment
        await recorder.flushForBoundary();
        await videoMemory.completeDelivery({
            label: formatDeliveryLabel(inn, reqData),
            over_number: reqData.over_number,
            ball_of_over: reqData.ball_of_over,
            extra_type: reqData.extra_type,
            is_wicket: reqData.is_wicket,
            runs_batter: reqData.runs_batter,
            runs_extras: reqData.runs_extras,
        });

        activeExtra = null;
        extraBtns.forEach((b) => b.classList.remove("selected"));
        await loadMatchState();
    }

    async function handleRunClick(runs) {
        if (!sessionStarted || !isLandscapeViewport() || isScoringInProgress) return;
        const inn = getActiveInnings();
        if (!inn) return;

        let runsBatter = 0;
        let runsExtras = 0;
        const extraType = activeExtra;
        let isLegal = 1;

        if (extraType === "wide") {
            isLegal = 0;
            runsExtras = runs;
        } else if (extraType === "noball") {
            isLegal = 0;
            const isOffBat = confirm("Were these runs scored off the bat?\n(OK = Batter runs, Cancel = Byes)");
            if (isOffBat) runsBatter = runs;
            else runsExtras = runs;
        } else if (extraType === "bye" || extraType === "legbye") {
            runsExtras = runs;
        } else {
            runsBatter = runs;
        }

        if (!showProcessing("Saving ball & video segment...", "Please wait...")) return;
        try {
            const overNumber = Math.floor(inn.balls_bowled / 6) + 1;
            const ballOfOver = (inn.balls_bowled % 6) + 1;
            const deliveryCount = (inn.over_balls_log ? inn.over_balls_log.length : 0) + 1;
            const reqData = {
                innings_id: inn.innings_id,
                over_number: overNumber,
                ball_of_over: ballOfOver,
                delivery_count: deliveryCount,
                striker_id: inn.striker ? inn.striker.id : null,
                non_striker_id: inn.non_striker ? inn.non_striker.id : null,
                bowler_id: inn.bowler ? inn.bowler.id : null,
                runs_batter: runsBatter,
                runs_extras: runsExtras,
                extra_type: extraType,
                is_legal: isLegal,
                is_wicket: 0,
                wicket_type: null,
                player_dismissed_id: null,
                fielder_id: null,
                is_bowler_wicket: 0,
                commentary: generateCommentary(
                    runsBatter,
                    runsExtras,
                    extraType,
                    false,
                    null,
                    inn.striker ? inn.striker.name : "",
                    inn.bowler ? inn.bowler.name : ""
                ),
            };
            await submitDeliveryPayload(reqData, inn);
        } catch (err) {
            alert(`Unable to save ball: ${err.message || err}`);
        } finally {
            hideProcessing();
        }
    }

    function openWicketModal() {
        if (!sessionStarted || !isLandscapeViewport() || isScoringInProgress) return;
        const inn = getActiveInnings();
        if (!inn) return;

        let dHtml = "";
        if (inn.striker && inn.striker.id) {
            dHtml += `<option value="${inn.striker.id}">${inn.striker.name} (Striker)</option>`;
        }
        if (inn.non_striker && inn.non_striker.id) {
            dHtml += `<option value="${inn.non_striker.id}">${inn.non_striker.name} (Non-Striker)</option>`;
        }
        playerDismissedSelect.innerHTML = dHtml;

        const bowlSquad = getBowlingSquad(inn);
        fielderSelect.innerHTML =
            `<option value="">Select Fielder (optional)...</option>` +
            bowlSquad.map((f) => `<option value="${f.id}">${f.name}</option>`).join("");

        const batSquad = getBattingSquad(inn);
        const battedIds = (inn.batting_scorecard || []).map((b) => parseInt(b.id, 10));
        if (inn.striker && inn.striker.id) battedIds.push(inn.striker.id);
        if (inn.non_striker && inn.non_striker.id) battedIds.push(inn.non_striker.id);

        const disabledIds = new Set();
        (matchState.substitutions || []).forEach((s) => {
            if (battedIds.includes(s.outgoing_id)) disabledIds.add(s.incoming_id);
        });

        const yetToBat = batSquad.filter((b) => !battedIds.includes(b.id) && !disabledIds.has(b.id));
        hasBatterLeft = yetToBat.length > 0;

        newBatterSelect.innerHTML =
            `<option value="">Select incoming batter...</option>` +
            yetToBat.map((b) => `<option value="${b.id}">${b.name}</option>`).join("");

        const refreshNextStriker = () => {
            const inBat = newBatterSelect.value;
            const disId = parseInt(playerDismissedSelect.value, 10);
            const sId = inn.striker ? inn.striker.id : null;
            const nsId = inn.non_striker ? inn.non_striker.id : null;
            const remId = disId === sId ? nsId : sId;
            const remName = disId === sId ? (inn.non_striker ? inn.non_striker.name : "") : (inn.striker ? inn.striker.name : "");

            let html = "";
            if (inBat) {
                const found = yetToBat.find((b) => Number(b.id) === Number(inBat));
                if (found) html += `<option value="${inBat}">${found.name} (Incoming)</option>`;
            }
            if (remId && remName) {
                html += `<option value="${remId}">${remName}</option>`;
            }
            nextStrikerSelect.innerHTML = html;
        };

        newBatterSelect.onchange = refreshNextStriker;
        playerDismissedSelect.onchange = refreshNextStriker;
        refreshNextStriker();

        wicketTypeSelect.value = "bowled";
        fielderField.style.display = "none";
        runoutRunsField.style.display = "none";
        playerDismissedSelect.disabled = true;
        wicketModal.classList.add("open");
    }

    async function confirmWicket() {
        if (isScoringInProgress) return;
        const inn = getActiveInnings();
        if (!inn) return;

        const wType = wicketTypeSelect.value;
        const dismissedId = parseInt(playerDismissedSelect.value, 10) || (inn.striker ? inn.striker.id : null);
        const fielderId = parseInt(fielderSelect.value, 10) || null;
        const newBatId = parseInt(newBatterSelect.value, 10) || null;
        const nextStrikerId = parseInt(nextStrikerSelect.value, 10) || null;
        const runoutRuns = parseInt(runoutRunsSelect.value, 10) || 0;

        if (!newBatId && hasBatterLeft) {
            alert("Please select the incoming batter.");
            return;
        }

        let isLegal = 1;
        let extraType = null;
        let runsExtras = 0;
        let runsBatter = 0;
        if (wType === "run_out") {
            extraType = activeExtra;
            if (extraType === "wide") {
                isLegal = 0;
                runsExtras = runoutRuns;
            } else if (extraType === "noball") {
                isLegal = 0;
                runsBatter = runoutRuns;
            } else {
                runsBatter = runoutRuns;
            }
        }

        wicketModal.classList.remove("open");
        if (!showProcessing("Recording wicket...", "Please wait...")) return;
        try {
            const overNumber = Math.floor(inn.balls_bowled / 6) + 1;
            const ballOfOver = (inn.balls_bowled % 6) + 1;
            const deliveryCount = (inn.over_balls_log ? inn.over_balls_log.length : 0) + 1;
            const isBowlerWkt = ["bowled", "caught", "lbw", "stumped", "hit_wicket"].includes(wType) ? 1 : 0;
            const disName =
                dismissedId === (inn.striker ? inn.striker.id : null)
                    ? (inn.striker ? inn.striker.name : "")
                    : (inn.non_striker ? inn.non_striker.name : "");

            const reqData = {
                innings_id: inn.innings_id,
                over_number: overNumber,
                ball_of_over: ballOfOver,
                delivery_count: deliveryCount,
                striker_id: inn.striker ? inn.striker.id : null,
                non_striker_id: inn.non_striker ? inn.non_striker.id : null,
                bowler_id: inn.bowler ? inn.bowler.id : null,
                runs_batter: runsBatter,
                runs_extras: runsExtras,
                extra_type: extraType,
                is_legal: isLegal,
                is_wicket: 1,
                wicket_type: wType,
                player_dismissed_id: dismissedId,
                fielder_id: fielderId,
                new_batter_id: newBatId,
                next_striker_id: nextStrikerId,
                is_bowler_wicket: isBowlerWkt,
                commentary: generateCommentary(
                    runsBatter,
                    runsExtras,
                    extraType,
                    true,
                    wType,
                    inn.striker ? inn.striker.name : "",
                    inn.bowler ? inn.bowler.name : "",
                    disName
                ),
            };
            await submitDeliveryPayload(reqData, inn);
        } catch (err) {
            alert(`Unable to save wicket: ${err.message || err}`);
        } finally {
            hideProcessing();
        }
    }

    function openBowlerModal() {
        const inn = getActiveInnings();
        if (!inn) return;
        const squad = getBowlingSquad(inn);
        const lastId = inn.last_bowler_id;
        let available = squad.filter((b) => Number(b.id) !== Number(lastId));
        if (!available.length) available = squad;

        bowlerSelect.innerHTML = available
            .map((b) => `<option value="${b.id}">${b.name}</option>`)
            .join("");
        bowlerModal.classList.add("open");
    }

    function openInnings2Modal() {
        if (!matchState || !matchState.innings.length) return;
        const inn1 = matchState.innings[0];
        const batSquad =
            Number(inn1.bowling_team_id) === Number(matchState.team1_id)
                ? matchState.team1_squad || []
                : matchState.team2_squad || [];
        const bowlSquad =
            Number(inn1.batting_team_id) === Number(matchState.team1_id)
                ? matchState.team1_squad || []
                : matchState.team2_squad || [];

        inn2Striker.innerHTML = batSquad.map((p) => `<option value="${p.id}">${p.name}</option>`).join("");
        inn2NonStriker.innerHTML = batSquad
            .map((p, idx) => `<option value="${p.id}" ${idx === 1 ? "selected" : ""}>${p.name}</option>`)
            .join("");
        inn2Bowler.innerHTML = bowlSquad.map((p) => `<option value="${p.id}">${p.name}</option>`).join("");
        inn2Modal.classList.add("open");
    }

    async function applyDrsOverturn(choice) {
        const inn = getActiveInnings();
        if (!inn) throw new Error("No active innings.");

        const undoRes = await fetch(`/api/match/${matchId}/undo`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ innings_id: inn.innings_id }),
        });
        if (!undoRes.ok) throw new Error(`Undo failed (${undoRes.status})`);

        const restoredState = await loadMatchState();
        const restoredInn =
            restoredState && restoredState.current_innings_idx !== -1
                ? restoredState.innings[restoredState.current_innings_idx]
                : null;

        if (choice === "undo_only" || !restoredInn) {
            return;
        }

        let runsBatter = 0;
        let runsExtras = 0;
        let extraType = null;
        let isLegal = 1;

        if (choice.startsWith("runs_")) {
            runsBatter = parseInt(choice.split("_")[1], 10) || 0;
        } else if (choice === "wide") {
            extraType = "wide";
            isLegal = 0;
        } else if (choice === "noball") {
            extraType = "noball";
            isLegal = 0;
        } else if (choice === "bye_1") {
            extraType = "bye";
            runsExtras = 1;
        } else if (choice === "legbye_1") {
            extraType = "legbye";
            runsExtras = 1;
        }

        const overNumber = Math.floor(restoredInn.balls_bowled / 6) + 1;
        const ballOfOver = (restoredInn.balls_bowled % 6) + 1;
        const deliveryCount = (restoredInn.over_balls_log ? restoredInn.over_balls_log.length : 0) + 1;

        const reqData = {
            innings_id: restoredInn.innings_id,
            over_number: overNumber,
            ball_of_over: ballOfOver,
            delivery_count: deliveryCount,
            striker_id: restoredInn.striker ? restoredInn.striker.id : null,
            non_striker_id: restoredInn.non_striker ? restoredInn.non_striker.id : null,
            bowler_id: restoredInn.bowler ? restoredInn.bowler.id : null,
            runs_batter: runsBatter,
            runs_extras: runsExtras,
            extra_type: extraType,
            is_legal: isLegal,
            is_wicket: 0,
            wicket_type: null,
            player_dismissed_id: null,
            fielder_id: null,
            is_bowler_wicket: 0,
            commentary: `[DRS Overturned] ${generateCommentary(
                runsBatter,
                runsExtras,
                extraType,
                false,
                null,
                restoredInn.striker ? restoredInn.striker.name : "",
                restoredInn.bowler ? restoredInn.bowler.name : ""
            )}`,
        };

        const delRes = await fetch(`/api/match/${matchId}/delivery`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(reqData),
        });
        if (!delRes.ok) throw new Error(`Replacement delivery failed (${delRes.status})`);

        // Update label on latest completed segment without altering video chunks
        if (videoMemory.completedSegments.length > 0) {
            const latest = videoMemory.completedSegments[videoMemory.completedSegments.length - 1];
            latest.deliveryMeta = {
                ...(latest.deliveryMeta || {}),
                label: `[Overturned] ${formatDeliveryLabel(restoredInn, reqData)}`,
            };
        }
        await loadMatchState();
    }

    // Bind keypad & UI listeners
    extraBtns.forEach((btn) => {
        btn.addEventListener("click", () => {
            const val = btn.getAttribute("data-extra");
            if (activeExtra === val) {
                activeExtra = null;
                btn.classList.remove("selected");
            } else {
                activeExtra = val;
                extraBtns.forEach((b) => b.classList.toggle("selected", b === btn));
            }
        });
    });

    runBtns.forEach((btn) => {
        btn.addEventListener("click", () => {
            const runs = parseInt(btn.getAttribute("data-runs"), 10);
            handleRunClick(runs);
        });
    });

    if (btnWicket) btnWicket.addEventListener("click", openWicketModal);

    if (wicketTypeSelect) {
        wicketTypeSelect.addEventListener("change", () => {
            const val = wicketTypeSelect.value;
            fielderField.style.display = ["caught", "stumped", "run_out"].includes(val) ? "flex" : "none";
            runoutRunsField.style.display = val === "run_out" ? "flex" : "none";
            playerDismissedSelect.disabled = val !== "run_out";
        });
    }

    document.getElementById("btn-cs-cancel-wicket").addEventListener("click", () => {
        wicketModal.classList.remove("open");
    });
    document.getElementById("btn-cs-confirm-wicket").addEventListener("click", confirmWicket);

    if (btnUndo) {
        btnUndo.addEventListener("click", async () => {
            if (!sessionStarted || !isLandscapeViewport() || isScoringInProgress) return;
            const inn = getActiveInnings();
            if (!inn) return;
            if (!confirm("Undo the last delivery?")) return;
            if (!showProcessing("Undoing delivery...", "Please wait...")) return;
            try {
                const res = await fetch(`/api/match/${matchId}/undo`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ innings_id: inn.innings_id }),
                });
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                await loadMatchState();
            } catch (err) {
                alert(`Unable to undo: ${err.message || err}`);
            } finally {
                hideProcessing();
            }
        });
    }

    if (btnSwap) {
        btnSwap.addEventListener("click", async () => {
            if (!sessionStarted || !isLandscapeViewport() || isScoringInProgress) return;
            const inn = getActiveInnings();
            if (!inn || !inn.striker || !inn.non_striker) return;
            if (!showProcessing("Swapping strike...", "Please wait...")) return;
            try {
                const res = await fetch(`/api/match/${matchId}/change_batsman`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        innings_id: inn.innings_id,
                        striker_id: inn.non_striker.id,
                        non_striker_id: inn.striker.id,
                    }),
                });
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                await loadMatchState();
            } catch (err) {
                alert(`Unable to swap strike: ${err.message || err}`);
            } finally {
                hideProcessing();
            }
        });
    }

    if (btnBowler) btnBowler.addEventListener("click", openBowlerModal);
    document.getElementById("btn-cs-cancel-bowler").addEventListener("click", () => {
        bowlerModal.classList.remove("open");
    });
    document.getElementById("btn-cs-confirm-bowler").addEventListener("click", async () => {
        const inn = getActiveInnings();
        const bowlerId = parseInt(bowlerSelect.value, 10);
        if (!inn || !bowlerId) return;
        bowlerModal.classList.remove("open");
        if (!showProcessing("Updating bowler...", "Please wait...")) return;
        try {
            const res = await fetch(`/api/match/${matchId}/change_bowler`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ innings_id: inn.innings_id, bowler_id: bowlerId }),
            });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            await loadMatchState();
        } catch (err) {
            alert(`Unable to change bowler: ${err.message || err}`);
        } finally {
            hideProcessing();
        }
    });

    if (btnInn2) btnInn2.addEventListener("click", openInnings2Modal);
    document.getElementById("btn-cs-cancel-inn2").addEventListener("click", () => {
        inn2Modal.classList.remove("open");
    });
    document.getElementById("btn-cs-confirm-inn2").addEventListener("click", async () => {
        const sId = parseInt(inn2Striker.value, 10);
        const nsId = parseInt(inn2NonStriker.value, 10);
        const bId = parseInt(inn2Bowler.value, 10);
        if (!sId || !nsId || !bId || sId === nsId) {
            alert("Select distinct Striker, Non-Striker, and Bowler.");
            return;
        }
        inn2Modal.classList.remove("open");
        if (!showProcessing("Starting Innings 2...", "Please wait...")) return;
        try {
            const res = await fetch(`/api/match/${matchId}/start_second_innings`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ striker_id: sId, non_striker_id: nsId, bowler_id: bId }),
            });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            await loadMatchState();
        } catch (err) {
            alert(`Unable to start Innings 2: ${err.message || err}`);
        } finally {
            hideProcessing();
        }
    });

    if (btnEnd) {
        btnEnd.addEventListener("click", () => {
            if (matchState) {
                endWinnerSelect.innerHTML =
                    `<option value="${matchState.team1_id}">${matchState.team1_name}</option>` +
                    `<option value="${matchState.team2_id}">${matchState.team2_name}</option>` +
                    `<option value="none">No Winner / Draw</option>`;
            }
            endModal.classList.add("open");
        });
    }
    if (endOutcomeSelect) {
        endOutcomeSelect.addEventListener("change", () => {
            endCustomDiv.style.display = endOutcomeSelect.value === "custom" ? "block" : "none";
        });
    }
    document.getElementById("btn-cs-cancel-end").addEventListener("click", () => {
        endModal.classList.remove("open");
    });
    document.getElementById("btn-cs-confirm-end").addEventListener("click", async () => {
        endModal.classList.remove("open");
        if (!showProcessing("Ending match...", "Please wait...")) return;
        try {
            const payload = { outcome_type: endOutcomeSelect.value };
            if (endOutcomeSelect.value === "custom") {
                payload.winner_id = endWinnerSelect.value;
                payload.result_margin = endMarginInput.value;
            }
            const res = await fetch(`/api/match/${matchId}/end_match`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            await recorder.stopAll();
            await loadMatchState();
        } catch (err) {
            alert(`Unable to end match: ${err.message || err}`);
        } finally {
            hideProcessing();
        }
    });

    if (btnDrs) {
        btnDrs.addEventListener("click", () => {
            if (!sessionStarted) return;
            drsReplay.openDRS().catch((err) => {
                alert(`Unable to open DRS Replay: ${err.message || err}`);
            });
        });
    }

    if (cameraSelectEl) {
        cameraSelectEl.addEventListener("change", () => {
            if (sessionStarted && cameraSelectEl.value) {
                recorder.switchCamera(cameraSelectEl.value);
            }
        });
    }

    if (btnStartSession) {
        btnStartSession.addEventListener("click", requestLandscapeAndStartSession);
    }

    window.addEventListener("resize", updateOrientationGate);
    window.addEventListener("orientationchange", updateOrientationGate);
    document.addEventListener("visibilitychange", () => {
        if (document.hidden && sessionStarted) {
            showWarning("Page backgrounded: Android/browser OS may suspend camera recording while screen is off or tab is hidden.");
        }
    });
    window.addEventListener("pagehide", () => {
        recorder.stopAll();
    });

    // Expose controller hooks for deterministic browser verification
    window.__cricCameraDrs = {
        videoMemory,
        recorder,
        drsReplay,
        getMatchState: () => matchState,
    };

    updateOrientationGate();
    loadMatchState().catch(() => {});
})();
