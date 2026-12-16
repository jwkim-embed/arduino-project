import json
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from arduino.app_utils import App, Bridge

# ===================== 판정 기준(ms) =====================
PERFECT_MS = 75
GOOD_MS = 160
BAD_MS = 260
LEAD_IN_MS = 1800
# 정확히 쳐도 판정이 늘 +로 치우치면 그 평균값(ms)을 넣어 보정
INPUT_OFFSET_MS = 0

NOTE_FREQ = {
    "C5": 523, "D5": 587, "E5": 659, "F5": 698,
    "G5": 784, "A5": 880, "B5": 988, "C6": 1047,
}

SONGS = {
    "demo": {
        "title": "Demo Melody (100 BPM)",
        "bpm": 100,
        "notes": [
            (0.0, 1, "C5"), (1.0, 1, "D5"), (2.0, 1, "E5"), (3.0, 1, "C5"),
            (4.0, 0, "E5"), (5.0, 0, "F5"), (6.0, 2, "G5"), (7.0, 2, "G5"),
            (8.0, 1, "A5"), (9.0, 1, "G5"), (10.0, 0, "F5"), (11.0, 2, "E5"),
            (12.0, 1, "D5"), (13.0, 0, "C5"), (14.0, 2, "D5"), (15.0, 1, "C5"),
        ],
    },
    "upbeat": {
        "title": "Upbeat Step (120 BPM)",
        "bpm": 120,
        "notes": [
            (0.0, 0, "C5"), (0.5, 1, "E5"), (1.0, 2, "G5"), (1.5, 1, "E5"),
            (2.0, 0, "F5"), (2.5, 1, "A5"), (3.0, 2, "C6"), (4.0, 2, "B5"),
            (4.5, 1, "G5"), (5.0, 0, "A5"), (5.5, 1, "F5"), (6.0, 2, "G5"),
            (7.0, 1, "E5"), (7.5, 0, "D5"), (8.0, 1, "C5"),
        ],
    },
}


def build_chart(song_key):
    song = SONGS.get(song_key, SONGS["demo"])
    beat_ms = 60000.0 / song["bpm"]
    notes = []
    for idx, (beat, lane, note_name) in enumerate(song["notes"]):
        freq = NOTE_FREQ.get(note_name, 523)
        notes.append({
            "id": idx,
            "t_ms": int(round(beat * beat_ms)),
            "lane": int(lane),
            "note": note_name,
            "freq": freq,
            "state": "wait",  # wait / hit / bad
        })
    duration_ms = (notes[-1]["t_ms"] + 1500) if notes else 5000
    return {
        "song_key": song_key if song_key in SONGS else "demo",
        "title": song["title"],
        "bpm": song["bpm"],
        "duration_ms": duration_ms,
        "notes": notes,
    }


state_lock = threading.RLock()  # 판정과 점수 반영을 한 번에 처리하려고 재진입 가능한 락 사용
events = queue.Queue()

game_state = {
    "playing": False,
    "run_id": 0,  # 곡을 시작할 때마다 1 증가 (브라우저가 새 판인지 구분)
    "song_key": "demo",
    "title": SONGS["demo"]["title"],
    "start_perf": 0.0,
    "lead_in_ms": LEAD_IN_MS,
    "duration_ms": 0,
    "bpm": SONGS["demo"]["bpm"],
    "cur_lane": 1,
    "score": 0,
    "combo": 0,
    "max_combo": 0,
    "counts": {"PERFECT": 0, "GOOD": 0, "BAD": 0},
    "last_judge": None,  # {"grade": ..., "lane": ..., "diff_ms": ..., "seq": ...}
    "judge_seq": 0,
    "notes": [],
}


def call_mcu_tone(grade):
    try:
        Bridge.call("play_judge_tone", grade)
    except Exception as exc:
        print(f"[경고] 피에조 호출 실패({grade}): {exc}")


def on_lane(lane):
    events.put(("lane", int(lane)))


def on_hit(lane, mcu_ms):
    events.put(("hit", int(lane), time.perf_counter()))


Bridge.provide("on_lane", on_lane)
Bridge.provide("on_hit", on_hit)


def start_song(song_key):
    chart = build_chart(song_key)
    now_perf = time.perf_counter()
    with state_lock:
        game_state["playing"] = True
        game_state["run_id"] += 1
        game_state["song_key"] = chart["song_key"]
        game_state["title"] = chart["title"]
        game_state["start_perf"] = now_perf + (LEAD_IN_MS / 1000.0)
        game_state["lead_in_ms"] = LEAD_IN_MS
        game_state["duration_ms"] = chart["duration_ms"]
        game_state["bpm"] = chart["bpm"]
        game_state["score"] = 0
        game_state["combo"] = 0
        game_state["max_combo"] = 0
        game_state["counts"] = {"PERFECT": 0, "GOOD": 0, "BAD": 0}
        game_state["last_judge"] = None
        game_state["notes"] = chart["notes"]


def current_song_ms(now_perf=None):
    if now_perf is None:
        now_perf = time.perf_counter()
    with state_lock:
        if not game_state["playing"]:
            return 0
        return int((now_perf - game_state["start_perf"]) * 1000.0)


def apply_judge(grade, lane, diff_ms):
    with state_lock:
        game_state["judge_seq"] += 1
        seq = game_state["judge_seq"]
        game_state["counts"][grade] += 1
        if grade == "PERFECT":
            game_state["combo"] += 1
            game_state["max_combo"] = max(game_state["max_combo"], game_state["combo"])
            game_state["score"] += 100 + min(game_state["combo"] * 5, 50)
        elif grade == "GOOD":
            game_state["combo"] += 1
            game_state["max_combo"] = max(game_state["max_combo"], game_state["combo"])
            game_state["score"] += 50
        else:
            game_state["combo"] = 0
            game_state["score"] = max(0, game_state["score"] - 10)

        game_state["last_judge"] = {
            "grade": grade,
            "lane": lane,
            "diff_ms": diff_ms,
            "seq": seq,
        }
    threading.Thread(target=call_mcu_tone, args=(grade,), daemon=True).start()


def process_events_and_misses():
    try:
        while True:
            ev = events.get_nowait()
            if ev[0] == "lane":
                with state_lock:
                    game_state["cur_lane"] = max(0, min(2, ev[1]))
            elif ev[0] == "hit":
                _, lane, hit_perf = ev
                with state_lock:
                    if not game_state["playing"]:
                        continue
                    song_ms = int((hit_perf - game_state["start_perf"]) * 1000.0) - INPUT_OFFSET_MS
                    if song_ms < -BAD_MS:
                        continue  # 카운트다운 중이거나 시작 전에 눌린 입력은 무시
                    best_note = None
                    best_abs = 10**9
                    best_diff = 0
                    for n in game_state["notes"]:
                        if n["state"] != "wait" or n["lane"] != lane:
                            continue
                        diff = song_ms - n["t_ms"]
                        ad = abs(diff)
                        if ad < best_abs:
                            best_abs = ad
                            best_note = n
                            best_diff = diff

                    if best_note is not None and best_abs <= BAD_MS:
                        if best_abs <= PERFECT_MS:
                            grade = "PERFECT"
                            best_note["state"] = "hit"
                        elif best_abs <= GOOD_MS:
                            grade = "GOOD"
                            best_note["state"] = "hit"
                        else:
                            grade = "BAD"
                            best_note["state"] = "bad"
                    else:
                        grade = "BAD"
                        best_diff = 0

                    apply_judge(grade, lane, best_diff)
    except queue.Empty:
        pass

    missed_to_notify = 0
    with state_lock:
        now_ms = current_song_ms()
        if game_state["playing"]:
            for n in game_state["notes"]:
                if n["state"] == "wait" and (now_ms - n["t_ms"]) > BAD_MS + max(0, INPUT_OFFSET_MS):
                    n["state"] = "bad"
                    missed_to_notify += 1
            if now_ms > game_state["duration_ms"]:
                game_state["playing"] = False

            for _ in range(missed_to_notify):
                apply_judge("BAD", -1, BAD_MS)


HTML_PAGE = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>UNO Q Rhythm Game</title>
<style>
  :root {
    --bg: #1a1424; --panel: #251c33; --line: #3d3052;
    --text: #fff3df; --sub: #b9a9c9;
    --l0: #ff7a66; --l1: #ffc94a; --l2: #4fd8a4; --bad: #ff5d73;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body {
    margin: 0; height: 100vh; height: 100dvh; padding: 20px;
    background: var(--bg); color: var(--text);
    font-family: Pretendard, "Malgun Gothic", "Apple SD Gothic Neo", sans-serif;
    display: grid; gap: 20px; justify-content: center;
    grid-template-columns: 250px minmax(0, 520px) 250px;
    grid-template-rows: minmax(0, 1fr);
  }
  button { font: inherit; color: inherit; cursor: pointer; }
  button:focus-visible { outline: 3px solid var(--text); outline-offset: 3px; }
  aside { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
  h1 { margin: 0 0 8px; font-size: 30px; line-height: 1.15; font-weight: 800; }
  .song {
    text-align: left; padding: 14px 16px; border-radius: 12px;
    background: var(--panel); border: 2px solid transparent;
  }
  .song b { display: block; font-size: 18px; }
  .song span { color: var(--sub); font-size: 15px; }
  .song[aria-pressed="true"] { border-color: var(--l1); }
  .go {
    padding: 16px; border: 0; border-radius: 12px; font-size: 19px; font-weight: 800;
    background: var(--l1); color: #2a1d05;
  }
  .go:hover { background: #ffd874; }
  .help { margin: auto 0 0; padding: 0; list-style: none; color: var(--sub); font-size: 15px; line-height: 1.7; }
  .help b { color: var(--text); }
  #net { color: var(--bad); font-size: 15px; font-weight: 700; }

  #stage { position: relative; min-height: 0; border-radius: 16px; overflow: hidden; background: #120d1a; }
  canvas { position: absolute; inset: 0; width: 100%; height: 100%; display: block; }
  #bar { position: absolute; left: 0; top: 0; height: 6px; width: 100%; background: var(--text); transform: scaleX(0); transform-origin: left; }

  .num { font-variant-numeric: tabular-nums; font-weight: 800; line-height: 1; }
  .label { color: var(--sub); font-size: 15px; }
  #score { font-size: 56px; margin-top: 6px; }
  #combo { font-size: 40px; margin-top: 6px; }
  .counts { margin-top: auto; display: grid; gap: 10px; }
  .counts div { display: flex; justify-content: space-between; align-items: baseline; font-size: 17px; font-weight: 700; }
  .counts .num { font-size: 28px; color: var(--text); }
  .p { color: var(--l1); } .g { color: var(--l2); } .b { color: var(--bad); }

  #result {
    position: absolute; inset: 0; padding: 24px; background: rgba(18, 13, 26, .93);
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; text-align: center;
  }
  #rank { font-size: 130px; color: var(--l1); }
  #rScore { font-size: 44px; }
  #result p { margin: 0; font-size: 18px; color: var(--sub); }
  #result .go { margin-top: 18px; padding: 14px 34px; }

  @media (max-width: 860px) {
    body { padding: 12px; gap: 10px; grid-template-columns: minmax(0, 1fr); grid-template-rows: auto minmax(0, 1fr) auto; }
    #stats { order: 1; flex-direction: row; align-items: flex-end; justify-content: space-between; }
    #stage { order: 2; }
    #menu { order: 3; display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    #menu .go, #net { grid-column: 1 / -1; }
    h1, .help { display: none; }
    .song { padding: 10px 12px; } .song b { font-size: 16px; }
    .go { padding: 13px; }
    .label { font-size: 13px; }
    #score { font-size: 34px; } #combo { font-size: 26px; }
    .counts { margin: 0; grid-template-columns: repeat(3, auto); gap: 12px; }
    .counts div { flex-direction: column-reverse; align-items: center; font-size: 12px; gap: 4px; }
    .counts .num { font-size: 20px; }
    #rank { font-size: 100px; }
  }
</style>
</head>
<body>
  <aside id="menu">
    <h1>UNO Q<br />리듬 게임</h1>
    <button class="song" data-song="demo" aria-pressed="true"><b>Demo Melody</b><span>100 BPM, 기본</span></button>
    <button class="song" data-song="upbeat" aria-pressed="false"><b>Upbeat Step</b><span>120 BPM, 빠름</span></button>
    <button class="go" id="startBtn">곡 시작</button>
    <div id="net" hidden>보드와 연결이 끊겼습니다. 다시 연결하는 중...</div>
    <ul class="help">
      <li><b>조이스틱</b> 한 번 밀면 한 칸 이동</li>
      <li><b>버튼</b> 노트가 선에 닿을 때 누르기</li>
    </ul>
  </aside>

  <main id="stage">
    <canvas id="gameCanvas"></canvas>
    <div id="bar"></div>
    <div id="result" hidden>
      <div class="num" id="rank">S</div>
      <div class="num" id="rScore">0</div>
      <p id="rInfo"></p>
      <button class="go" id="againBtn">다시 하기</button>
    </div>
  </main>

  <aside id="stats">
    <div><div class="label">점수</div><div class="num" id="score">0</div></div>
    <div><div class="label">콤보</div><div class="num" id="combo">0</div></div>
    <div class="counts">
      <div><span class="p">PERFECT</span><span class="num" id="pCnt">0</span></div>
      <div><span class="g">GOOD</span><span class="num" id="gCnt">0</span></div>
      <div><span class="b">BAD</span><span class="num" id="bCnt">0</span></div>
    </div>
  </aside>

<script>
const $ = (id) => document.getElementById(id);
const canvas = $("gameCanvas");
const ctx = canvas.getContext("2d");
const FONT = getComputedStyle(document.body).fontFamily;
const LANE = ["#ff7a66", "#ffc94a", "#4fd8a4"];
const GRADE = { PERFECT: "#ffc94a", GOOD: "#4fd8a4", BAD: "#ff5d73" };
const fallWindowMs = 1300;   // 노트가 위에서 판정선까지 내려오는 시간
const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;

let W = 0, H = 0;
let audioCtx = null;
let st = null;               // 서버에서 받은 최신 상태
let song = "demo";
let curRunId = null;
let lastPlayedNoteId = -1;
let lastJudgeSeq = null;
let clock = 0;               // 곡 시각 - 브라우저 시각
let wasPlaying = false;
let fails = 0;
let judge = null;            // 화면 가운데 판정 표시
let bursts = [];             // 타격 효과

new ResizeObserver(() => {
  const r = canvas.getBoundingClientRect();
  const d = window.devicePixelRatio || 1;
  W = r.width; H = r.height;
  canvas.width = Math.round(W * d);
  canvas.height = Math.round(H * d);
  ctx.setTransform(d, 0, 0, d, 0, 0);
}).observe(canvas);

function ensureAudio() {
  if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  if (audioCtx.state === "suspended") audioCtx.resume();
}

function playNoteTone(freq, sec = 0.16) {
  if (!audioCtx || !freq) return;
  const osc = audioCtx.createOscillator();
  const gain = audioCtx.createGain();
  osc.type = "triangle";
  osc.frequency.value = freq;
  gain.gain.setValueAtTime(0.14, audioCtx.currentTime);
  gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + sec);
  osc.connect(gain);
  gain.connect(audioCtx.destination);
  osc.start();
  osc.stop(audioCtx.currentTime + sec);
}

async function startSong() {
  ensureAudio();
  try {
    await fetch("/api/start?song=" + encodeURIComponent(song), { method: "POST" });
  } catch (e) {}
}

$("startBtn").addEventListener("click", startSong);
$("againBtn").addEventListener("click", startSong);
const songBtns = document.querySelectorAll(".song");
songBtns.forEach((b) => b.addEventListener("click", () => {
  song = b.dataset.song;
  songBtns.forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
}));

function showResult() {
  const c = st.counts;
  const total = c.PERFECT + c.GOOD + c.BAD;
  const acc = total ? Math.round((c.PERFECT + c.GOOD * 0.5) / total * 100) : 0;
  $("rank").textContent = acc >= 95 ? "S" : acc >= 85 ? "A" : acc >= 70 ? "B" : acc >= 50 ? "C" : "D";
  $("rScore").textContent = st.score.toLocaleString() + "점";
  $("rInfo").textContent = "정확도 " + acc + "%, 최대 콤보 " + st.max_combo;
  $("result").hidden = false;
}

function onState(next) {
  const now = performance.now();
  const measured = next.song_ms - now;
  if (next.run_id !== curRunId) {        // 새 판 시작
    curRunId = next.run_id;
    lastPlayedNoteId = -1;
    judge = null;
    bursts = [];
    clock = measured;
    $("result").hidden = true;
  } else if (Math.abs(measured - clock) > 120) {
    clock = measured;
  } else {
    clock += (measured - clock) * 0.1;   // 통신 지연의 흔들림을 부드럽게
  }
  st = next;

  const j = st.last_judge;
  if (lastJudgeSeq === null) {
    lastJudgeSeq = j ? j.seq : 0;        // 접속 전에 나온 판정은 표시하지 않음
  } else if (j && j.seq !== lastJudgeSeq) {
    lastJudgeSeq = j.seq;
    const missed = j.lane < 0;
    let sub = "";
    if (!missed && j.diff_ms) sub = Math.abs(j.diff_ms) + "ms " + (j.diff_ms > 0 ? "늦음" : "빠름");
    judge = { text: missed ? "MISS" : j.grade, sub: sub, color: GRADE[j.grade], at: now };
    if (!missed && j.grade !== "BAD") bursts.push({ lane: j.lane, at: now, big: j.grade === "PERFECT" });
  }

  $("score").textContent = st.score.toLocaleString();
  $("combo").textContent = st.combo;
  $("pCnt").textContent = st.counts.PERFECT;
  $("gCnt").textContent = st.counts.GOOD;
  $("bCnt").textContent = st.counts.BAD;
  $("startBtn").textContent = st.playing ? "처음부터 다시" : "곡 시작";
  if (wasPlaying && !st.playing) showResult();
  wasPlaying = st.playing;
}

async function pollState() {
  try {
    const res = await fetch("/api/state", { cache: "no-store" });
    const next = await res.json();
    fails = 0;
    onState(next);
  } catch (e) {
    fails++;
  }
  $("net").hidden = fails < 5;
  setTimeout(pollState, fails ? 300 : 30);
}

function box(x, y, w, h, r) {
  ctx.beginPath();
  ctx.roundRect(x, y, w, h, r);
}

function text(str, x, y, size, color, weight = 800) {
  ctx.font = weight + " " + size + "px " + FONT;
  ctx.fillStyle = color;
  ctx.fillText(str, x, y);
}

function draw() {
  requestAnimationFrame(draw);
  if (!W || !H) return;
  const now = performance.now();
  const laneW = W / 3;
  const hitY = H - Math.max(64, H * 0.13);
  const noteH = Math.max(24, Math.min(34, H * 0.05));
  const pad = laneW * 0.09;
  const playing = !!(st && st.playing);
  const nowMs = playing ? now + clock : 0;
  const yOf = (t) => hitY - ((t - nowMs) / fallWindowMs) * (hitY + noteH);
  const cur = st ? st.cur_lane : 1;

  ctx.clearRect(0, 0, W, H);
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";

  // 현재 레인
  const glow = ctx.createLinearGradient(0, 0, 0, hitY);
  glow.addColorStop(0, LANE[cur] + "00");
  glow.addColorStop(1, LANE[cur] + "4d");
  ctx.fillStyle = glow;
  ctx.fillRect(cur * laneW, 0, laneW, hitY);
  ctx.fillStyle = "#33283f";
  ctx.fillRect(laneW - 1, 0, 2, H);
  ctx.fillRect(laneW * 2 - 1, 0, 2, H);

  // 박자선
  if (playing) {
    const beat = 60000 / st.bpm;
    ctx.fillStyle = "#33283f";
    for (let t = Math.max(0, Math.ceil(nowMs / beat) * beat); t < nowMs + fallWindowMs; t += beat) {
      ctx.fillRect(0, yOf(t) - 1, W, 2);
    }
  }

  // 판정선과 레인별 패드
  ctx.fillStyle = "#fff3df";
  ctx.fillRect(0, hitY - 2, W, 4);
  for (let l = 0; l < 3; l++) {
    box(l * laneW + pad, hitY - noteH / 2 - 5, laneW - pad * 2, noteH + 10, 12);
    ctx.fillStyle = l === cur ? LANE[l] + "59" : "#120d1a";
    ctx.fill();
    ctx.lineWidth = l === cur ? 4 : 2;
    ctx.strokeStyle = l === cur ? LANE[l] : "#5b4a70";
    ctx.stroke();
  }
  // 조이스틱 위치 표시
  const cx = (cur + 0.5) * laneW, ay = hitY + noteH / 2 + 18;
  ctx.fillStyle = LANE[cur];
  ctx.beginPath();
  ctx.moveTo(cx, ay);
  ctx.lineTo(cx + 13, ay + 17);
  ctx.lineTo(cx - 13, ay + 17);
  ctx.fill();

  // 노트와 멜로디
  if (playing) {
    for (const n of st.notes) {
      if (n.t_ms <= nowMs && n.id > lastPlayedNoteId) {
        lastPlayedNoteId = n.id;
        if (nowMs - n.t_ms < 250) playNoteTone(n.freq, 0.16);
      }
      if (n.state !== "wait") continue;
      const y = yOf(n.t_ms);
      if (y < -noteH || y > H + noteH) continue;
      const x = n.lane * laneW + pad + 6, w = laneW - pad * 2 - 12;
      box(x, y - noteH / 2, w, noteH, 8);
      ctx.fillStyle = LANE[n.lane];
      ctx.fill();
      box(x + 10, y - 2, w - 20, 4, 2);
      ctx.fillStyle = "rgba(26, 20, 36, .45)";
      ctx.fill();
    }
  }

  // 타격 효과
  bursts = bursts.filter((b) => now - b.at < 320);
  for (const b of bursts) {
    const k = (now - b.at) / 320;
    const grow = calm ? 0 : k * (b.big ? 30 : 16);
    ctx.globalAlpha = 1 - k;
    box(b.lane * laneW + pad - grow / 2, hitY - noteH / 2 - 5 - grow / 2, laneW - pad * 2 + grow, noteH + 10 + grow, 14);
    ctx.lineWidth = b.big ? 7 : 4;
    ctx.strokeStyle = "#fff3df";
    ctx.stroke();
  }
  ctx.globalAlpha = 1;

  // 판정, 콤보, 카운트다운
  const big = Math.min(W * 0.14, 64);
  if (playing && nowMs < 0) {
    text(String(Math.min(3, Math.ceil(-nowMs / 600))), W / 2, H * 0.4, big * 2, "#fff3df");
  } else if (judge && now - judge.at < 650) {
    const age = now - judge.at;
    const pop = calm ? 1 : 1 + Math.max(0, 1 - age / 110) * 0.22;
    ctx.globalAlpha = Math.min(1, (650 - age) / 200);
    // 노트와 겹쳐도 글자가 읽히도록 테두리를 먼저 그림
    ctx.font = "800 " + big * pop + "px " + FONT;
    ctx.lineJoin = "round";
    ctx.lineWidth = 12;
    ctx.strokeStyle = "#120d1a";
    ctx.strokeText(judge.text, W / 2, H * 0.4);
    text(judge.text, W / 2, H * 0.4, big * pop, judge.color);
    const sub = st.combo >= 2 && judge.text !== "MISS" ? st.combo + " 콤보" + (judge.sub ? ", " + judge.sub : "") : judge.sub;
    if (sub) {
      ctx.font = "700 " + big * 0.36 + "px " + FONT;
      ctx.lineWidth = 8;
      ctx.strokeText(sub, W / 2, H * 0.4 + big * 0.85);
      text(sub, W / 2, H * 0.4 + big * 0.85, big * 0.36, "#fff3df", 700);
    }
    ctx.globalAlpha = 1;
  } else if (!playing && $("result").hidden) {
    text("곡을 고르고 시작하세요", W / 2, H * 0.4, Math.min(W * 0.06, 28), "#fff3df", 700);
  }

  const p = playing && st.duration_ms ? Math.max(0, Math.min(1, nowMs / st.duration_ms)) : 0;
  $("bar").style.transform = "scaleX(" + p + ")";
}

pollState();
draw();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/state":
            with state_lock:
                now_ms = current_song_ms()
                payload = {
                    "playing": game_state["playing"],
                    "run_id": game_state["run_id"],
                    "song_key": game_state["song_key"],
                    "title": game_state["title"],
                    "song_ms": now_ms,
                    "duration_ms": game_state["duration_ms"],
                    "bpm": game_state["bpm"],
                    "cur_lane": game_state["cur_lane"],
                    "score": game_state["score"],
                    "combo": game_state["combo"],
                    "max_combo": game_state["max_combo"],
                    "counts": dict(game_state["counts"]),
                    "last_judge": game_state["last_judge"],
                    "notes": [dict(n) for n in game_state["notes"]],
                }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/start":
            q = parsed.query
            song_key = "demo"
            if "song=" in q:
                song_key = q.split("song=", 1)[1].split("&", 1)[0]
            start_song(song_key)
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class WebServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # 브라우저를 닫거나 새로고침해서 끊긴 연결은 오류로 기록하지 않음
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def run_web_server():
    server = WebServer(("0.0.0.0", 8080), Handler)
    server.serve_forever()


threading.Thread(target=run_web_server, daemon=True).start()


def loop():
    process_events_and_misses()
    time.sleep(0.005)


App.run(user_loop=loop)