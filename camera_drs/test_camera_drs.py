"""Automated backend + real-Chrome browser tests for Camera Scoring + DRS Replay."""

import os
import socket
import subprocess
import sys
import tempfile
import time

import pytest
import requests

from camera_drs.certs import ensure_local_tls_cert


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_camera_scoring_routes_and_button(tmp_path):
    os.environ["TESTING"] = "1"
    os.environ["SQLITE_DB_PATH"] = str(tmp_path / "route_test.db")
    import database
    import app as cric_app

    database.init_db()
    conn = database.get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO teams (name, logo_url) VALUES ('Alpha', ''), ('Beta', '')")
    cur.execute("SELECT id FROM teams ORDER BY id ASC")
    tids = [r["id"] for r in cur.fetchall()]
    cur.execute("INSERT INTO players (name) VALUES ('Bat1'), ('Bat2'), ('Bowl1'), ('Bowl2')")
    cur.execute("SELECT id FROM players ORDER BY id ASC")
    pids = [r["id"] for r in cur.fetchall()]
    cur.execute(
        """
        INSERT INTO matches (team1_id, team2_id, match_format, overs_limit, ground, match_date, match_time, status)
        VALUES (?, ?, 'T20', 20, 'Test Ground', '2026-12-15', '18:00', 'live')
        """,
        (tids[0], tids[1]),
    )
    mid = cur.lastrowid
    for i, (tid, pid) in enumerate([(tids[0], pids[0]), (tids[0], pids[1]), (tids[1], pids[2]), (tids[1], pids[3])], start=1):
        cur.execute("INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)", (mid, tid, pid, i))
    cur.execute(
        """
        INSERT INTO innings (match_id, innings_number, batting_team_id, bowling_team_id, status, current_striker_id, current_non_striker_id, current_bowler_id)
        VALUES (?, 1, ?, ?, 'ongoing', ?, ?, ?)
        """,
        (mid, tids[0], tids[1], pids[0], pids[1], pids[2]),
    )
    iid = cur.lastrowid
    cur.execute("UPDATE matches SET current_innings_id = ? WHERE id = ?", (iid, mid))
    conn.commit()
    conn.close()

    client = cric_app.app.test_client()
    scoring_resp = client.get(f"/match/{mid}/score")
    assert scoring_resp.status_code == 200
    assert b"CAMERA SCORING" in scoring_resp.data

    cam_resp = client.get(f"/match/{mid}/camera_scoring")
    assert cam_resp.status_code == 200
    assert b"DRS / REPLAY" in cam_resp.data
    assert b"Landscape Orientation Required" in cam_resp.data

    assert client.get("/match/999999/camera_scoring").status_code == 404


def test_https_cert_generation(tmp_path):
    cert, key = ensure_local_tls_cert(str(tmp_path / "c.pem"), str(tmp_path / "k.pem"))
    assert os.path.isfile(cert) and os.path.getsize(cert) > 0
    assert os.path.isfile(key) and os.path.getsize(key) > 0


def test_real_chrome_landscape_rolling_memory_and_drs(tmp_path):
    """End-to-end real-Chrome test of landscape gate, 2-delivery video memory, gap preservation, and DRS."""
    playwright = pytest.importorskip("playwright.sync_api")

    db_path = str(tmp_path / "e2e_camera_drs.db")
    port = _free_port()

    # Seed isolated SQLite database for live Flask subprocess
    env = os.environ.copy()
    env["TESTING"] = "1"
    env["SQLITE_DB_PATH"] = db_path
    env["PORT"] = str(port)
    env["CRICSCORER_HTTPS"] = "0"

    seed_code = """
import os, database
database.init_db()
conn = database.get_db_connection()
cur = conn.cursor()
cur.execute("INSERT INTO teams (name, logo_url) VALUES ('Strikers', ''), ('Royals', '')")
cur.execute("SELECT id FROM teams ORDER BY id ASC")
tids = [r['id'] for r in cur.fetchall()]
cur.execute("INSERT INTO players (name) VALUES ('Opener1'), ('Opener2'), ('ReserveBat'), ('Bowler1'), ('Bowler2')")
cur.execute("SELECT id FROM players ORDER BY id ASC")
pids = [r['id'] for r in cur.fetchall()]
cur.execute("INSERT INTO matches (team1_id, team2_id, match_format, overs_limit, ground, match_date, match_time, status) VALUES (?, ?, 'T20', 20, 'DRS Ground', '2026-12-15', '20:00', 'live')", (tids[0], tids[1]))
mid = cur.lastrowid
for i, (tid, pid) in enumerate([(tids[0], pids[0]), (tids[0], pids[1]), (tids[0], pids[2]), (tids[1], pids[3]), (tids[1], pids[4])], start=1):
    cur.execute("INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)", (mid, tid, pid, i))
cur.execute("INSERT INTO innings (match_id, innings_number, batting_team_id, bowling_team_id, status, current_striker_id, current_non_striker_id, current_bowler_id) VALUES (?, 1, ?, ?, 'ongoing', ?, ?, ?)", (mid, tids[0], tids[1], pids[0], pids[1], pids[3]))
iid = cur.lastrowid
cur.execute("UPDATE matches SET current_innings_id = ? WHERE id = ?", (iid, mid))
conn.commit()
conn.close()
print("SEEDED_MATCH_ID=" + str(mid))
"""
    seed_res = subprocess.run(
        [sys.executable, "-c", seed_code],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    match_id = int(seed_res.stdout.strip().split("SEEDED_MATCH_ID=")[1])

    proc = subprocess.Popen(
        [sys.executable, "-u", "app.py"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
    )
    try:
        with requests.Session() as sess:
            sess.trust_env = False
            healthy = False
            for _ in range(40):
                try:
                    if sess.get(f"http://127.0.0.1:{port}/health", timeout=1.0).status_code == 200:
                        healthy = True
                        break
                except Exception:
                    time.sleep(0.2)
            assert healthy, "Flask server did not start"

        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(
                channel="chrome",
                headless=True,
                args=[
                    "--use-fake-device-for-media-stream",
                    "--use-fake-ui-for-media-stream",
                    "--autoplay-policy=no-user-gesture-required",
                ],
            )
            # 1. Start in PORTRAIT to verify mandatory landscape gate blocks scoring
            context = browser.new_context(viewport={"width": 412, "height": 915})
            page = context.new_page()
            console_msgs = []
            page.on("console", lambda m: console_msgs.append(f"[{m.type}] {m.text}"))
            page.on("pageerror", lambda e: console_msgs.append(f"[pageerror] {e}"))
            page.on("dialog", lambda d: (console_msgs.append(f"[dialog:{d.type}] {d.message}"), d.accept()))
            page.goto(f"http://localhost:{port}/match/{match_id}/camera_scoring", wait_until="domcontentloaded")
            page.wait_for_selector("#cs-orientation-gate")
            assert "hidden" not in (page.get_attribute("#cs-orientation-gate", "class") or "")
            assert page.is_disabled(".cs-run-btn[data-runs='1']") is True

            # 2. Switch to LANDSCAPE and start session
            page.set_viewport_size({"width": 915, "height": 412})
            page.wait_for_function("() => window.innerWidth > window.innerHeight")
            page.click("#btn-start-camera-session")
            page.wait_for_function("() => document.getElementById('cs-orientation-gate').classList.contains('hidden')", timeout=15000)
            page.wait_for_function("() => document.getElementById('cs-rec-label').textContent === 'REC'", timeout=15000)

            # Check zero horizontal overflow in landscape
            overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
            assert overflow is False

            # Let initial segment record ~2.2 seconds
            time.sleep(2.2)

            # 3. Delivery #1: 1 run
            try:
                page.click(".cs-run-btn[data-runs='1']")
                page.wait_for_function("() => document.getElementById('cs-runs-wkts').textContent === '1/0'", timeout=10000)
            except Exception:
                print("\n[DEBUG CONSOLE]", "\n".join(console_msgs))
                print("[DEBUG UI]", page.evaluate("() => ({score: document.getElementById('cs-runs-wkts').textContent, warn: document.getElementById('cs-storage-warning').textContent, rec: document.getElementById('cs-rec-label').textContent, matchState: Boolean(window.__cricCameraDrs.getMatchState())})"))
                raise
            mem1 = page.evaluate("() => window.__cricCameraDrs.videoMemory.getSessionStats()")
            assert mem1["completedCount"] == 1

            # 4. Simulate long gap / lost-ball search / waiting (~3.2 seconds) -> must NOT drop footage
            time.sleep(3.2)

            # 5. Delivery #2: Wide + 0 (extra delivery attempt)
            page.click(".cs-extra-btn[data-extra='wide']")
            page.click(".cs-run-btn[data-runs='0']")
            page.wait_for_function("() => document.getElementById('cs-runs-wkts').textContent === '2/0'", timeout=10000)
            mem2 = page.evaluate("() => window.__cricCameraDrs.videoMemory.getSessionStats()")
            assert mem2["completedCount"] == 2

            # Record Delivery #3 footage (~2.2s)
            time.sleep(2.2)

            # 6. Delivery #3: No-Ball + 4 off bat (confirm dialog accepted)
            page.click(".cs-extra-btn[data-extra='noball']")
            page.click(".cs-run-btn[data-runs='4']")
            page.wait_for_function("() => document.getElementById('cs-runs-wkts').textContent === '7/0'", timeout=10000)

            # Verify rolling memory retains ONLY the latest TWO completed deliveries (#2 and #3),
            # discarded Delivery #1 chunks before #2, and preserved lost-ball gap inside Delivery #2!
            mem_info = page.evaluate("""async () => {
                const vm = window.__cricCameraDrs.videoMemory;
                const segs = vm.completedSegments.map(s => ({
                    segmentId: s.segmentId,
                    deliveryNumber: s.deliveryNumber,
                    startChunkSeq: s.startChunkSeq,
                    endChunkSeq: s.endChunkSeq,
                    durationMs: s.endTs - s.startTs,
                    label: s.deliveryMeta && s.deliveryMeta.label
                }));
                const tx = vm.db.transaction(['chunks'], 'readonly');
                const keys = await new Promise((res, rej) => {
                    const r = tx.objectStore('chunks').getAllKeys();
                    r.onsuccess = () => res(r.result);
                    r.onerror = () => rej(r.error);
                });
                const seqs = keys.map(k => k[1]).sort((a, b) => a - b);
                const blobs = [];
                for (const s of vm.completedSegments) {
                    const b = await vm.buildReplayBlob(s);
                    blobs.push({ segmentId: s.segmentId, chunkCount: b.chunkCount, byteSize: b.byteSize });
                }
                return { segs, seqs, blobs, hasInit: Boolean(vm.initSegmentBytes) };
            }""")
            assert len(mem_info["segs"]) == 2
            assert [s["deliveryNumber"] for s in mem_info["segs"]] == [2, 3]
            # Delivery #2 included the ~3.2s lost-ball wait
            assert mem_info["segs"][0]["durationMs"] >= 2800
            assert mem_info["hasInit"] is True
            assert all(b["chunkCount"] >= 1 and b["byteSize"] > 1000 for b in mem_info["blobs"])
            # Oldest chunks strictly before Delivery #2 safe start were cleaned up
            assert min(mem_info["seqs"]) <= mem_info["segs"][0]["startChunkSeq"]

            # 7. Storage failure safety check: simulated failure must NOT delete retained segments
            safe_check = page.evaluate("""async () => {
                const vm = window.__cricCameraDrs.videoMemory;
                vm.storageFailed = true;
                await vm._rotateRetentionSafely();
                return vm.completedSegments.map(s => s.deliveryNumber);
            }""")
            assert safe_check == [2, 3]
            page.evaluate("() => { window.__cricCameraDrs.videoMemory.storageFailed = false; }")

            # 8. Open DRS / REPLAY -> verify freeze, 2 completed + 1 active protected, real <video> playback
            time.sleep(1.5)
            page.click("#btn-drs-replay")
            page.wait_for_function("() => document.getElementById('cs-drs-modal').classList.contains('open')", timeout=10000)
            page.wait_for_function(
                "() => { const v = document.getElementById('drs-video'); return v.dataset.drsTimelineReady === '1' && v.readyState >= 1 && v.videoWidth > 0 && Number.isFinite(v.duration) && v.duration > 0; }",
                timeout=10000,
            )

            drs_state = page.evaluate("""() => {
                const vm = window.__cricCameraDrs.videoMemory;
                const v = document.getElementById('drs-video');
                return {
                    frozen: vm.drsFrozen,
                    protectedSegments: vm.activeSnapshot.segments.map(s => s.deliveryNumber),
                    videoWidth: v.videoWidth,
                    videoHeight: v.videoHeight,
                    duration: v.duration,
                    timeLabel: document.getElementById('drs-time-label').textContent,
                    tabsCount: document.querySelectorAll('.drs-seg-tab').length
                };
            }""")
            assert drs_state["frozen"] is True
            assert drs_state["protectedSegments"] == [2, 3, 4]  # 2 completed + 1 active incomplete
            assert drs_state["tabsCount"] == 3
            assert drs_state["videoWidth"] > 0
            assert drs_state["duration"] > 0
            assert not drs_state["timeLabel"].endswith("/ 00:00")

            # Switch to Previous delivery (#2), verify finite duration + interactive seek timeline works
            page.click("#btn-drs-prev")
            page.wait_for_function("() => document.getElementById('drs-segment-label').textContent.includes('Wd')", timeout=8000)
            page.wait_for_function(
                "() => { const v = document.getElementById('drs-video'); return v.dataset.drsTimelineReady === '1' && v.readyState >= 1 && v.videoWidth > 0 && Number.isFinite(v.duration) && v.duration > 0; }",
                timeout=10000,
            )
            seek_result = page.evaluate("""async () => {
                const v = document.getElementById('drs-video');
                const slider = document.getElementById('drs-seek-slider');
                v.pause();
                slider.value = '50';
                const waitSeeked = new Promise(r => { v.addEventListener('seeked', r, { once: true }); setTimeout(r, 800); });
                slider.dispatchEvent(new Event('input', { bubbles: true }));
                slider.dispatchEvent(new Event('change', { bubbles: true }));
                await waitSeeked;
                return {
                    duration: v.duration,
                    currentTime: v.currentTime,
                    sliderVal: Number(slider.value),
                    readyState: v.readyState,
                    seeking: v.seeking,
                    skStart: v.seekable && v.seekable.length ? v.seekable.start(0) : null,
                    skEnd: v.seekable && v.seekable.length ? v.seekable.end(v.seekable.length - 1) : null,
                };
            }""")
            assert abs(seek_result["currentTime"] - (seek_result["duration"] * 0.5)) <= 1.2, f"seek mismatch: {seek_result}"
            page.click("#btn-drs-next")
            page.wait_for_function("() => document.getElementById('drs-video').readyState >= 1 && document.getElementById('drs-video').videoWidth > 0", timeout=10000)
            page.click("#btn-drs-prev")
            page.wait_for_function("() => document.getElementById('drs-segment-label').textContent.includes('Wd')", timeout=8000)
            page.click(".drs-speed-btn[data-speed='0.5']")
            assert page.evaluate("() => document.getElementById('drs-video').playbackRate") == 0.5

            # Test Cancel Review (explicit confirm) -> score remains 7/0, freeze released
            page.click("#btn-drs-cancel-review")
            page.wait_for_function("() => !document.getElementById('cs-drs-modal').classList.contains('open')", timeout=8000)
            assert page.evaluate("() => window.__cricCameraDrs.videoMemory.drsFrozen") is False
            assert page.text_content("#cs-runs-wkts") == "7/0"

            # Re-open DRS & test Confirm Original Decision -> score remains 7/0, freeze released
            page.click("#btn-drs-replay")
            page.wait_for_function("() => document.getElementById('cs-drs-modal').classList.contains('open')", timeout=10000)
            page.click("#btn-drs-confirm-original")
            page.wait_for_function("() => !document.getElementById('cs-drs-modal').classList.contains('open')", timeout=8000)
            assert page.evaluate("() => window.__cricCameraDrs.videoMemory.drsFrozen") is False
            assert page.text_content("#cs-runs-wkts") == "7/0"

            # Re-open DRS & test Overturn Decision (overturn 5-run No-Ball+4 -> 1 run)
            page.click("#btn-drs-replay")
            page.wait_for_function("() => document.getElementById('cs-drs-modal').classList.contains('open')", timeout=10000)
            page.click("#btn-drs-open-overturn")
            page.select_option("#drs-overturn-type", "runs_1")
            page.click("#btn-drs-apply-overturn")
            page.wait_for_function("() => !document.getElementById('cs-drs-modal').classList.contains('open')", timeout=12000)
            # Score updated cleanly via existing /undo + /delivery APIs: 2/0 (after undo) + 1 = 3/0!
            assert page.text_content("#cs-runs-wkts") == "3/0"
            assert page.evaluate("() => window.__cricCameraDrs.videoMemory.drsFrozen") is False

            # Verify recording still active after DRS confirmation and post-DRS Wicket + Undo work
            assert page.text_content("#cs-rec-label") == "REC"
            time.sleep(1.5)
            page.click("#btn-cs-wicket")
            page.wait_for_function("() => document.getElementById('cs-wicket-modal').classList.contains('open')", timeout=5000)
            page.evaluate("""() => {
                const sel = document.getElementById('cs-new-batter');
                if (sel.options.length > 1) {
                    sel.selectedIndex = 1;
                    sel.dispatchEvent(new Event('change'));
                }
            }""")
            page.click("#btn-cs-confirm-wicket")
            page.wait_for_function("() => document.getElementById('cs-runs-wkts').textContent === '3/1'", timeout=10000)
            mem_after_wicket = page.evaluate("() => window.__cricCameraDrs.videoMemory.getSessionStats()")
            assert mem_after_wicket["completedCount"] == 2

            # Test Undo from Camera Scoring UI
            page.click("#btn-cs-undo")
            page.wait_for_function("() => document.getElementById('cs-runs-wkts').textContent === '3/0'", timeout=10000)

            # Verify existing backend state + scorecard reflect identical score
            with requests.Session() as sess:
                sess.trust_env = False
                st = sess.get(f"http://127.0.0.1:{port}/api/match/{match_id}/state", timeout=5).json()
                inn = st["innings"][st["current_innings_idx"]]
                assert inn["total_runs"] == 3
                assert inn["total_wickets"] == 0
                sc_resp = sess.get(f"http://127.0.0.1:{port}/match/{match_id}", timeout=5)
                assert sc_resp.status_code == 200

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_webm_ebml_parser_and_chrome_replay_edge_cases():
    """Regression tests in real Chrome for EBML parsing, missing keyframes, false Clusters, incomplete headers, and valid/invalid replay."""
    import http.server
    import threading
    from pathlib import Path
    from playwright.sync_api import sync_playwright

    js_dir = Path(__file__).resolve().parent / "static" / "js"
    video_memory_js = (js_dir / "video_memory.js").read_text(encoding="utf-8")
    drs_replay_js = (js_dir / "drs_replay.js").read_text(encoding="utf-8")

    harness_html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>DRS Replay Harness</title></head>
<body>
  <div id="cs-drs-modal">
    <div id="drs-segments-tabs"></div>
    <div id="drs-segment-label"></div>
    <video id="drs-video" playsinline controls></video>
    <div id="drs-empty-msg" style="display:none;"></div>
    <input id="drs-seek-slider" type="range" min="0" max="100" step="0.1" value="0" />
    <span id="drs-time-label">00:00 / 00:00</span>
    <button id="btn-drs-play" type="button">Play</button>
    <button id="btn-drs-prev" type="button">Prev</button>
    <button id="btn-drs-next" type="button">Next</button>
    <button class="drs-speed-btn active" data-speed="1" type="button">1x</button>
    <button class="drs-speed-btn" data-speed="0.5" type="button">0.5x</button>
    <button id="btn-drs-confirm-original" type="button">Confirm</button>
    <button id="btn-drs-open-overturn" type="button">Overturn</button>
    <button id="btn-drs-cancel-review" type="button">Cancel</button>
    <div id="drs-overturn-drawer"></div>
  </div>
  <script src="/static/video_memory.js"></script>
  <script src="/static/drs_replay.js"></script>
</body>
</html>"""

    class HarnessHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/harness.html":
                body = harness_html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            elif self.path == "/static/video_memory.js":
                body = video_memory_js.encode("utf-8")
                ctype = "application/javascript; charset=utf-8"
            elif self.path == "/static/drs_replay.js":
                body = drs_replay_js.encode("utf-8")
                ctype = "application/javascript; charset=utf-8"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HarnessHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                channel="chrome",
                headless=True,
                args=["--autoplay-policy=no-user-gesture-required"],
            )
            context = browser.new_context(viewport={"width": 960, "height": 540})
            page = context.new_page()
            page.on("dialog", lambda d: d.accept())
            page.goto(f"http://localhost:{port}/harness.html", wait_until="load")

            # 1. Pure EBML & WebM binary parser tests inside Chrome
            ebml_results = page.evaluate("""() => {
                const u = window.CricVideoMemoryUtils;

                // Encode unsigned VINT size (1 or 2 byte)
                function vintSize(n) {
                    if (n < 127) return [0x80 | n];
                    return [0x40 | ((n >> 8) & 0x3F), n & 0xFF];
                }
                function elem(idBytes, payload) {
                    const sz = vintSize(payload.length);
                    return new Uint8Array([...idBytes, ...sz, ...payload]);
                }
                function concat(parts) {
                    const total = parts.reduce((a, b) => a + b.length, 0);
                    const out = new Uint8Array(total);
                    let o = 0;
                    for (const p of parts) { out.set(p, o); o += p.length; }
                    return out;
                }
                function uintElem(idBytes, val) {
                    return elem(idBytes, [val]);
                }
                function simpleBlock(trackNum, relMs, flags, payloadBytes) {
                    const hi = (relMs >> 8) & 0xFF;
                    const lo = relMs & 0xFF;
                    const body = new Uint8Array([0x80 | trackNum, hi, lo, flags, ...payloadBytes]);
                    return elem([0xA3], body);
                }
                function clusterWith(timecodeMs, blocks) {
                    const tcHi = (timecodeMs >> 8) & 0xFF;
                    const tcLo = timecodeMs & 0xFF;
                    const tcElem = elem([0xE7], new Uint8Array([tcHi, tcLo]));
                    const body = concat([tcElem, ...blocks]);
                    return elem([0x1F, 0x43, 0xB6, 0x75], body);
                }

                // Test A: Track 1 = Audio (TrackType=2), Track 2 = Video (TrackType=1)
                const trackAudio = elem([0xAE], concat([uintElem([0xD7], 1), uintElem([0x83], 2)]));
                const trackVideo = elem([0xAE], concat([uintElem([0xD7], 2), uintElem([0x83], 1)]));
                const tracks = elem([0x16, 0x54, 0xAE, 0x6B], concat([trackAudio, trackVideo]));
                const ebmlHdr = elem([0x1A, 0x45, 0xDF, 0xA3], new Uint8Array([0x42, 0x86, 0x81, 0x01]));
                const fakeInit = concat([ebmlHdr, [0x18, 0x53, 0x80, 0x67, 0x01, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF], tracks]);
                const detectedTrack = u.parseWebmVideoTrackNumber(fakeInit);

                // Test B: False WEBM_CLUSTER_ID (0x1F 0x43 0xB6 0x75) inside SimpleBlock compressed payload
                const falseClusterBytes = [0x1F, 0x43, 0xB6, 0x75, 0x01, 0x00, 0xAA, 0xBB];
                const clusterA = clusterWith(5000, [
                    simpleBlock(2, 0, 0x80, [0x11, ...falseClusterBytes, 0x22]),
                ]);
                const clusterB = clusterWith(5500, [
                    simpleBlock(2, 10, 0x00, [0x33, 0x44]),
                ]);
                const combinedClusters = concat([clusterA, clusterB]);
                const scanned = u.scanWebmClusters(combinedClusters, 2, 0);
                const naiveHits = u.findPatternIndices(combinedClusters, [0x1F, 0x43, 0xB6, 0x75]).length;
                const rebased = u.rebaseWebmClusterTimecodes(combinedClusters, 2);
                const scannedAfterRebase = u.scanWebmClusters(combinedClusters, 2, 0);

                // Test C: Mid-GOP Cluster with leading delta video frame + later video keyframe
                const midGopCluster = clusterWith(9000, [
                    simpleBlock(2, 0, 0x00, [0x55, 0x56]),   // delta video frame -> should be trimmed
                    simpleBlock(2, 400, 0x80, [0x77, 0x78]), // keyframe video frame -> kept as first
                    simpleBlock(2, 450, 0x00, [0x99]),       // trailing delta -> kept
                ]);
                const midScan = u.scanWebmClusters(midGopCluster, 2, 0);
                const trimRes = u.trimLeadingPreKeyframeFrames(midGopCluster, midScan[0], 2);
                const postTrimScan = u.scanWebmClusters(trimRes.trimmed, 2, 0);

                return {
                    detectedTrack,
                    scannedCount: scanned.length,
                    naiveHits,
                    clusterATimecode: scannedAfterRebase[0] ? scannedAfterRebase[0].timecodeMs : -1,
                    clusterBTimecode: scannedAfterRebase[1] ? scannedAfterRebase[1].timecodeMs : -1,
                    midFirstIsKfBeforeTrim: midScan[0].firstVideoIsKeyframe,
                    trimmedRelMs: trimRes.trimmedRelMs,
                    postTrimClusterCount: postTrimScan.length,
                    postTrimFirstIsKf: postTrimScan[0] ? postTrimScan[0].firstVideoIsKeyframe : false,
                    falseBytesPreserved: combinedClusters.slice(0, clusterA.length).includes(0x1F),
                };
            }""")

            assert ebml_results["detectedTrack"] == 2
            assert ebml_results["naiveHits"] == 3  # 2 real + 1 false match in frame bytes
            assert ebml_results["scannedCount"] == 2
            assert ebml_results["clusterATimecode"] == 0
            assert ebml_results["clusterBTimecode"] == 500
            assert ebml_results["midFirstIsKfBeforeTrim"] is False
            assert ebml_results["trimmedRelMs"] == 400
            assert ebml_results["postTrimClusterCount"] == 1
            assert ebml_results["postTrimFirstIsKf"] is True
            assert ebml_results["falseBytesPreserved"] is True

            # 2. Incomplete header & no-keyframe segment rejection + DRS UI error protection
            rejection_results = page.evaluate("""async () => {
                function elem(idBytes, payload) {
                    const n = payload.length;
                    const sz = n < 127 ? [0x80 | n] : [0x40 | ((n >> 8) & 0x3F), n & 0xFF];
                    return new Uint8Array([...idBytes, ...sz, ...payload]);
                }
                function concat(parts) {
                    const total = parts.reduce((a, b) => a + b.length, 0);
                    const out = new Uint8Array(total);
                    let o = 0;
                    for (const p of parts) { out.set(p, o); o += p.length; }
                    return out;
                }
                function uintElem(idBytes, val) { return elem(idBytes, [val]); }
                function simpleBlock(trackNum, relMs, flags, payloadBytes) {
                    return elem([0xA3], new Uint8Array([0x80 | trackNum, (relMs >> 8) & 0xFF, relMs & 0xFF, flags, ...payloadBytes]));
                }
                function clusterWith(timecodeMs, blocks) {
                    return elem([0x1F, 0x43, 0xB6, 0x75], concat([elem([0xE7], new Uint8Array([(timecodeMs >> 8) & 0xFF, timecodeMs & 0xFF])), ...blocks]));
                }

                // Case 1: 1-byte incomplete header chunk -> incomplete_header
                const mem1 = new window.DeliveryVideoMemory({});
                await mem1.initSession("match-incomplete-" + Date.now(), "video/webm;codecs=vp8");
                mem1.enqueueChunk(new Blob([new Uint8Array([0x1A])], { type: "video/webm" }), 1000);
                await mem1.flushWrites();
                await mem1.completeDelivery({ label: "Ball 1" });
                const snap1 = await mem1.freezeForDRS();
                const resIncomplete = await mem1.buildReplayBlob(snap1.segments[0]);
                await mem1.releaseDRS();

                // Case 2: Valid init header + delta-only cluster (no keyframe) -> no_video_keyframe
                const mem2 = new window.DeliveryVideoMemory({});
                await mem2.initSession("match-nokf-" + Date.now(), "video/webm;codecs=vp8");
                const trackVideo = elem([0xAE], concat([uintElem([0xD7], 1), uintElem([0x83], 1)]));
                const tracks = elem([0x16, 0x54, 0xAE, 0x6B], concat([trackVideo]));
                const ebmlHdr = elem([0x1A, 0x45, 0xDF, 0xA3], new Uint8Array([0x42, 0x86, 0x81, 0x01]));
                const initChunk = concat([ebmlHdr, [0x18, 0x53, 0x80, 0x67, 0x01, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF], tracks]);
                const deltaCluster = clusterWith(100, [simpleBlock(1, 0, 0x00, [0xAA, 0xBB, 0xCC])]);
                mem2.enqueueChunk(new Blob([initChunk], { type: "video/webm" }), 1000);
                mem2.enqueueChunk(new Blob([deltaCluster], { type: "video/webm" }), 1500);
                await mem2.flushWrites();
                await mem2.completeDelivery({ label: "Ball 1 (no KF)" });

                const replayCtrl = new window.DrsReplayController({ videoMemory: mem2 });
                await replayCtrl.openDRS();
                const emptyText = document.getElementById("drs-empty-msg").textContent;
                const emptyVisible = document.getElementById("drs-empty-msg").style.display;
                const readyFlag = document.getElementById("drs-video").dataset.drsTimelineReady;
                const statsFrozen = await mem2.getSessionStats();
                await replayCtrl._releaseAndClose("cancelled");

                return {
                    incompleteBlobNull: resIncomplete.blob === null,
                    incompleteReason: resIncomplete.reason,
                    emptyText,
                    emptyVisible,
                    readyFlag,
                    statsAfterRejectCompleted: statsFrozen.completedCount,
                    statsFrozen: statsFrozen.drsFrozen,
                };
            }""")

            assert rejection_results["incompleteBlobNull"] is True
            assert rejection_results["incompleteReason"] == "incomplete_header"
            assert "keyframe" in rejection_results["emptyText"].lower()
            assert rejection_results["emptyVisible"] == "block"
            assert rejection_results["readyFlag"] != "1"
            assert rejection_results["statsAfterRejectCompleted"] == 1
            assert rejection_results["statsFrozen"] is True

            # 3. Real Chrome MediaRecorder recording -> Rolling 2-delivery + valid & corrupt UI playback
            live_results = page.evaluate("""async () => {
                const canvas = document.createElement("canvas");
                canvas.width = 640;
                canvas.height = 360;
                const ctx = canvas.getContext("2d");
                let frameIdx = 0;
                const drawTimer = setInterval(() => {
                    frameIdx++;
                    ctx.fillStyle = "#112233";
                    ctx.fillRect(0, 0, canvas.width, canvas.height);
                    ctx.fillStyle = "#ff4422";
                    ctx.beginPath();
                    ctx.arc((frameIdx * 18) % 600 + 20, 180, 24, 0, Math.PI * 2);
                    ctx.fill();
                }, 40);

                const stream = canvas.captureStream(24);
                const mimeType = MediaRecorder.isTypeSupported("video/webm;codecs=vp8")
                    ? "video/webm;codecs=vp8"
                    : "video/webm";
                const matchId = "match-real-webm-" + Date.now();
                const mem = new window.DeliveryVideoMemory({});
                await mem.initSession(matchId, mimeType);

                const rec = new MediaRecorder(stream, { mimeType, videoBitsPerSecond: 700000 });
                rec.ondataavailable = (ev) => {
                    if (ev.data && ev.data.size > 0) {
                        mem.enqueueChunk(ev.data, Date.now());
                    }
                };
                rec.start(400);

                await new Promise((r) => setTimeout(r, 1400));
                if (typeof rec.requestData === "function") rec.requestData();
                await new Promise((r) => setTimeout(r, 200));
                await mem.flushWrites();
                await mem.completeDelivery({ label: "0.1 (0 runs)" });

                await new Promise((r) => setTimeout(r, 1400));
                if (typeof rec.requestData === "function") rec.requestData();
                await new Promise((r) => setTimeout(r, 200));
                await mem.flushWrites();
                await mem.completeDelivery({ label: "0.2 (4 runs)" });

                rec.stop();
                clearInterval(drawTimer);
                stream.getTracks().forEach((t) => t.stop());
                await new Promise((r) => setTimeout(r, 250));
                await mem.flushWrites();

                const ctrl = new window.DrsReplayController({ videoMemory: mem });
                await ctrl.openDRS();

                const video = document.getElementById("drs-video");
                const readyBeforePlay = video.dataset.drsTimelineReady;
                const widthBeforePlay = video.videoWidth;
                const readyStateBeforePlay = video.readyState;
                const errBeforePlay = video.error ? video.error.code : null;
                const durValid = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : 0;

                if (video.paused) {
                    try { await video.play(); } catch (_) {}
                }
                const t0 = video.currentTime;
                await new Promise((r) => setTimeout(r, 450));
                const t1 = video.currentTime;
                video.pause();

                // Seek to ~50% via slider
                const slider = document.getElementById("drs-seek-slider");
                slider.value = "50";
                slider.dispatchEvent(new Event("input"));
                slider.dispatchEvent(new Event("change"));
                await new Promise((r) => setTimeout(r, 250));
                const tSeek = video.currentTime;

                // Simulate a corrupt playable blob error inside DRS without unfreezing/deleting protected chunks
                async function countSessionChunks() {
                    const tx = mem.db.transaction(["chunks"], "readonly");
                    const idx = tx.objectStore("chunks").index("by_session");
                    const keys = await new Promise((res, rej) => {
                        const r = idx.getAllKeys(mem.sessionId);
                        r.onsuccess = () => res(r.result || []);
                        r.onerror = () => rej(r.error);
                    });
                    return keys.length;
                }
                const chunksCountBeforeCorrupt = await countSessionChunks();
                const origBuild = mem.buildReplayBlob.bind(mem);
                mem.buildReplayBlob = async () => ({
                    blob: new Blob([new Uint8Array([0x1A, 0x45, 0xDF, 0xA3, 0x00, 0x00])], { type: "video/webm" }),
                    durationSec: 2,
                    deliveryStartOffsetSec: 0,
                    reason: "ok",
                });
                await ctrl.loadSegmentAt(0);
                await new Promise((r) => setTimeout(r, 200));
                const corruptReadyFlag = video.dataset.drsTimelineReady;
                const corruptErrMsg = document.getElementById("drs-empty-msg").textContent;
                const chunksCountAfterCorrupt = await countSessionChunks();

                mem.buildReplayBlob = origBuild;
                await ctrl._releaseAndClose("confirmed");

                return {
                    readyBeforePlay,
                    widthBeforePlay,
                    readyStateBeforePlay,
                    errBeforePlay,
                    durValid,
                    t0,
                    t1,
                    tSeek,
                    corruptReadyFlag,
                    corruptErrMsg,
                    chunksCountBeforeCorrupt,
                    chunksCountAfterCorrupt,
                };
            }""")

            assert live_results["readyBeforePlay"] == "1"
            assert live_results["widthBeforePlay"] == 640
            assert live_results["readyStateBeforePlay"] >= 2
            assert live_results["errBeforePlay"] is None
            assert live_results["durValid"] > 0.5
            assert live_results["t1"] > live_results["t0"]
            assert abs(live_results["tSeek"] - (live_results["durValid"] * 0.5)) <= 1.2
            assert live_results["corruptReadyFlag"] != "1"
            assert "protected drs footage remains intact" in live_results["corruptErrMsg"].lower()
            assert live_results["chunksCountAfterCorrupt"] == live_results["chunksCountBeforeCorrupt"]

            browser.close()
    finally:
        server.shutdown()
        server.server_close()
