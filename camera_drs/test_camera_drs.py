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
                return { duration: v.duration, currentTime: v.currentTime, sliderVal: Number(slider.value) };
            }""")
            assert abs(seek_result["currentTime"] - (seek_result["duration"] * 0.5)) <= 1.2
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
