const state = {
  profileId: null,
  sessionId: 'web-' + Math.random().toString(36).slice(2, 8),
  liveRunning: false,
  pollTimer: null,
  busy: false,
  lastAlertKey: '',
  seenEvents: new Set(),
};

const el = (id) => document.getElementById(id);

const profileSelect = el('profile-select');
const engineSelect = el('engine-select');
const chatLog = el('chat-log');
const chatForm = el('chat-form');
const chatInput = el('chat-input');
const sendBtn = el('send-btn');
const pendingBanner = el('pending-banner');
const pendingPlanId = el('pending-plan-id');

function fmtTime(iso) {
  if (!iso) return '--';
  return String(iso).replace('T', ' ').slice(0, 19);
}

function updateSessionUI(sessionState, pendingId) {
  el('session-badge').textContent = `会话：${state.sessionId}`;
  document.querySelectorAll('.sm-step').forEach((node) => {
    node.classList.toggle('active', node.dataset.state === sessionState);
  });
  if (pendingId) {
    pendingPlanId.textContent = pendingId;
    pendingBanner.classList.remove('hidden');
  } else {
    pendingBanner.classList.add('hidden');
  }
}

function appendAlert(title, detail) {
  const box = document.createElement('div');
  box.className = 'msg msg-alert';
  box.textContent = `【异常主动提醒】${title}：${detail}`;
  chatLog.appendChild(box);
  chatLog.scrollTop = chatLog.scrollHeight;
}

function updateAlertBanner(st, sys) {
  const banner = el('anomaly-alert-banner');
  const titleEl = el('alert-banner-title');
  const detailEl = el('alert-banner-detail');
  const anomalies = st.anomalies || [];
  const isPaused = sys.controller_mode === 'paused';
  const isBad = isPaused || st.decision_readiness !== 'ready' || anomalies.length > 0;

  if (!isBad) {
    banner.classList.add('hidden');
    state.lastAlertKey = '';
    return;
  }

  const isDanger = isPaused || st.decision_readiness === 'blocked';
  banner.className = `alert-banner ${isDanger ? '' : 'warn'}`;
  const title = isPaused
    ? '控制器已自动保护暂停'
    : (st.decision_readiness === 'blocked' ? '传感器数据不可靠（已阻断规划）' : '检测到数据异常需核查');
  const parts = [];
  if (anomalies.length) parts.push(`异常项：${anomalies.join('、')}`);
  if (sys.paused_reason) parts.push(`原因：${sys.paused_reason}`);
  const detail = parts.join(' ｜ ') || '请及时让 Agent 排查原因';

  titleEl.textContent = title;
  detailEl.textContent = detail;

  const key = `${state.profileId}|${sys.controller_mode}|${st.decision_readiness}|${anomalies.join(',')}|${sys.paused_reason || ''}`;
  if (key !== state.lastAlertKey) {
    state.lastAlertKey = key;
    appendAlert(title, detail);
    const autoTriage = el('live-auto-triage')?.checked;
    if (autoTriage && state.liveRunning && engineSelect.value === 'llm' && !state.busy) {
      setTimeout(() => {
        if (!state.busy && state.lastAlertKey === key) {
          sendChat(`系统刚触发异常告警（${detail}），请立即调用工具核验传感器、残差漂移与回执冲突，给出故障归因和处置建议。`);
        }
      }, 0);
    }
  }
}

function appendMessage(role, text, meta = null) {
  const box = document.createElement('div');
  box.className = `msg ${role === 'user' ? 'msg-user' : 'msg-agent'}`;
  box.textContent = text;

  if (meta) {
    const metaBar = document.createElement('div');
    metaBar.className = 'msg-meta';
    const parts = [
      `引擎: ${meta.engine}`,
      `状态: ${meta.session_state}`,
      `耗时: ${(meta.latency_s * 1000).toFixed(0)} ms`,
    ];
    if (meta.degraded_reason) {
      parts.push(`降级: ${meta.degraded_reason}`);
    }
    metaBar.textContent = parts.join(' · ');
    box.appendChild(metaBar);

    if (Array.isArray(meta.trace) && meta.trace.length > 0) {
      const details = document.createElement('details');
      details.className = 'trace-details';
      const summary = document.createElement('summary');
      summary.textContent = `工具调用链（${meta.trace.length} 次）`;
      details.appendChild(summary);

      const ul = document.createElement('ul');
      ul.className = 'trace-list';
      for (const step of meta.trace) {
        const li = document.createElement('li');
        const statusText = step.ok ? 'ok' : `失败(${step.code})`;
        li.textContent = `${step.tool} → ${statusText} (${step.ms} ms)`;
        ul.appendChild(li);
      }
      details.appendChild(ul);
      box.appendChild(details);
    }
  }

  chatLog.appendChild(box);
  chatLog.scrollTop = chatLog.scrollHeight;
}

async function apiJson(url, options = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  if (!res.ok) {
    const txt = await res.text();
    throw new Error(`${res.status}: ${txt}`);
  }
  return res.json();
}

async function loadProfiles() {
  const list = await apiJson('/v1/profiles');
  profileSelect.innerHTML = '';
  for (const item of list) {
    const opt = document.createElement('option');
    opt.value = item.case_id;
    const s = item.data_summary;
    opt.textContent = `${item.case_id} (${s.soil_or_substrate_type} / ${s.growth_stage})`;
    profileSelect.appendChild(opt);
  }
  if (list.length > 0 && !state.profileId) {
    state.profileId = list[0].case_id;
  }
  profileSelect.value = state.profileId;
}

async function loadProfileDetail() {
  if (!state.profileId) return;
  const data = await apiJson(`/v1/profiles/${state.profileId}`);
  const s = data.data_summary;
  const items = [
    ['参数组 ID', s.case_id],
    ['地点状态', s.location_known ? '已知' : '未知（不推断地区）'],
    ['栽培 / 设施', `${s.cultivation_type} · ${s.greenhouse_type} (${s.area_m2} m²)`],
    ['作物 / 生育期', `${s.crop} · ${s.growth_stage}（根深 ${s.root_depth_m} m）`],
    ['土壤 / 基质', `${s.soil_or_substrate_type}（${s.texture}）`],
    ['田持 / 凋萎点', `${s.field_capacity_vwc} / ${s.wilting_point_vwc}`],
    ['目标含水率', `${s.target_vwc_range[0]} ~ ${s.target_vwc_range[1]}`],
    ['灌溉设备', `${s.irrigation_method} · ${s.total_flow_lph} L/h`],
  ];
  const grid = el('profile-summary');
  grid.innerHTML = items
    .map(([k, v]) => `<div class="kv-item"><dt>${k}</dt><dd>${v}</dd></div>`)
    .join('');
  el('metric-target').textContent = `目标区间 ${s.target_vwc_range[0]} ~ ${s.target_vwc_range[1]}`;
}

async function loadStatus() {
  if (!state.profileId) return;
  const data = await apiJson(`/v1/status/${state.profileId}`);
  const st = data.recent_state;
  const sys = data.system_status;

  const latestVwc = st.latest_moisture ?? st.latest_moisture_vwc;
  el('metric-moisture').textContent =
    latestVwc != null ? Number(latestVwc).toFixed(4) : '缺失';

  const readinessEl = el('metric-readiness');
  readinessEl.textContent = st.decision_readiness;
  readinessEl.className = 'metric-value ' + (
    st.decision_readiness === 'ready' ? 'text-ok' :
    st.decision_readiness === 'degraded' ? 'text-warn' : 'text-danger'
  );
  el('metric-anomalies').textContent =
    st.anomalies && st.anomalies.length ? `异常：${st.anomalies.join(', ')}` : '异常：无';

  const ctrlEl = el('metric-controller');
  const mode = sys.controller_mode || 'unknown';
  ctrlEl.textContent = `${mode} / 阀门 ${sys.valve_open ? '开' : '关'}`;
  ctrlEl.className = 'metric-value ' + (mode === 'auto' ? 'text-ok' : 'text-danger');
  const reason = sys.paused_reason ?? sys.pause_reason;
  el('metric-pause-reason').textContent = reason
    ? `暂停：${reason}`
    : (mode === 'paused' ? '已暂停（模拟）' : '运行正常（模拟）');

  el('metric-sim-now').textContent = fmtTime(data.simulation_now);
  updateAlertBanner(st, sys);
}

function renderChart(seriesData) {
  const svg = el('moisture-chart');
  const empty = el('chart-empty');
  const raw = seriesData.readings || [];
  const valid = raw.filter((r) => r.v != null);
  if (valid.length < 2) {
    svg.innerHTML = '';
    empty.classList.remove('hidden');
    return;
  }
  empty.classList.add('hidden');

  const W = 600;
  const H = 220;
  const pad = { l: 42, r: 16, t: 18, b: 24 };
  const innerW = W - pad.l - pad.r;
  const innerH = H - pad.t - pad.b;

  const low = seriesData.lower;
  const high = seriesData.upper;
  const vals = valid.map((p) => p.v).concat([low, high]);
  if (seriesData.true_vwc != null) vals.push(seriesData.true_vwc);
  const minV = Math.max(0, Math.min(...vals) - 0.02);
  const maxV = Math.min(1, Math.max(...vals) + 0.02);
  const spanV = Math.max(0.05, maxV - minV);

  const times = raw.map((r) => Date.parse(r.t));
  const tMin = times[0];
  const tMax = Math.max(tMin + 60000, times[times.length - 1]);
  const xAtMs = (ms) => pad.l + ((ms - tMin) / (tMax - tMin)) * innerW;
  const yAt = (v) => pad.t + (1 - (v - minV) / spanV) * innerH;

  const bandTop = yAt(high);
  const bandBottom = yAt(low);

  // Build polyline path with breaks across missing readings.
  let pathD = '';
  let penUp = true;
  raw.forEach((p, i) => {
    if (p.v == null) {
      penUp = true;
      return;
    }
    const cmd = penUp ? 'M' : 'L';
    pathD += `${cmd}${xAtMs(times[i]).toFixed(1)},${yAt(p.v).toFixed(1)} `;
    penUp = false;
  });

  // Vertical dashed blue lines for executed irrigations.
  const irrLines = (seriesData.irrigations || [])
    .map((irr) => {
      const ms = Date.parse(irr.t);
      if (Number.isNaN(ms) || ms < tMin || ms > tMax) return '';
      const x = xAtMs(ms).toFixed(1);
      return `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="#2563eb" stroke-width="1.4" stroke-dasharray="3 3" stroke-opacity="0.75" />`;
    })
    .join('');

  // Red markers for spike / stuck / missing readings.
  const anomalyMarkers = raw
    .map((p, i) => {
      const x = xAtMs(times[i]).toFixed(1);
      if (p.v == null || p.flag === 'missing') {
        return `<line x1="${x}" y1="${H - pad.b - 6}" x2="${x}" y2="${H - pad.b}" stroke="#b91c1c" stroke-width="2" />`;
      }
      if (p.flag === 'spike' || p.flag === 'stuck' || p.q !== 'ok') {
        return `<circle cx="${x}" cy="${yAt(p.v).toFixed(1)}" r="3.6" fill="#b91c1c" />`;
      }
      return '';
    })
    .join('');

  // Optional true-moisture reference when probe bias drifts away from physical truth.
  const latestV = valid[valid.length - 1].v;
  let trueLine = '';
  if (seriesData.true_vwc != null && Math.abs(latestV - seriesData.true_vwc) >= 0.004) {
    const ty = yAt(seriesData.true_vwc).toFixed(1);
    trueLine = `
      <line x1="${pad.l}" y1="${ty}" x2="${W - pad.r}" y2="${ty}" stroke="#d97706" stroke-width="1.4" stroke-dasharray="5 3" />
      <text x="${pad.l + 4}" y="${Math.max(pad.t + 10, Number(ty) - 4)}" font-size="10" fill="#b45309">真实含水率 ≈ ${seriesData.true_vwc.toFixed(4)}（探头已漂移）</text>
    `;
  }

  svg.innerHTML = `
    <rect x="${pad.l}" y="${bandTop.toFixed(1)}" width="${innerW}" height="${Math.max(1, bandBottom - bandTop).toFixed(1)}" fill="#147a52" fill-opacity="0.12" />
    <line x1="${pad.l}" y1="${bandTop.toFixed(1)}" x2="${W - pad.r}" y2="${bandTop.toFixed(1)}" stroke="#147a52" stroke-dasharray="4 3" stroke-opacity="0.5" />
    <line x1="${pad.l}" y1="${bandBottom.toFixed(1)}" x2="${W - pad.r}" y2="${bandBottom.toFixed(1)}" stroke="#147a52" stroke-dasharray="4 3" stroke-opacity="0.5" />
    ${irrLines}
    ${trueLine}
    <path d="${pathD}" fill="none" stroke="#147a52" stroke-width="2.2" />
    ${anomalyMarkers}
    <text x="4" y="${pad.t + 10}" font-size="10" fill="#5c6f65">${maxV.toFixed(2)}</text>
    <text x="4" y="${H - pad.b}" font-size="10" fill="#5c6f65">${minV.toFixed(2)}</text>
    <text x="${pad.l}" y="${H - 6}" font-size="10" fill="#5c6f65">${fmtTime(raw[0].t).slice(5, 16)}</text>
    <text x="${W - pad.r - 70}" y="${H - 6}" font-size="10" fill="#5c6f65">${fmtTime(raw[raw.length - 1].t).slice(5, 16)}</text>
  `;
}

async function loadSeries() {
  if (!state.profileId) return;
  const data = await apiJson(`/v1/live/series/${state.profileId}?hours=6`);
  renderChart(data);
}

async function loadAudit() {
  if (!state.profileId) return;
  const events = await apiJson(`/v1/audit/${state.profileId}?limit=20`);
  const box = el('audit-log');
  if (!events.length) {
    box.innerHTML = '<div class="audit-row">暂无审计事件</div>';
    return;
  }
  box.innerHTML = [...events]
    .reverse()
    .map(
      (ev) => `
      <div class="audit-row">
        <div class="audit-row-top">
          <span>${ev.event_type}</span>
          <span>${ev.actor}</span>
        </div>
        <div class="audit-row-sub">${fmtTime(ev.timestamp)} · ${ev.decision} · ${ev.reason}</div>
      </div>`
    )
    .join('');
}

async function syncLiveStatus() {
  const snap = await apiJson('/v1/live/status');
  state.liveRunning = Boolean(snap.running);
  const btn = el('live-toggle-btn');
  btn.textContent = state.liveRunning ? '暂停仿真' : '开始仿真';
  btn.className = `btn btn-sm ${state.liveRunning ? 'btn-danger' : 'btn-primary'}`;
  el('metric-live-state').textContent = state.liveRunning
    ? `实时仿真：运行中（${snap.config.step_min} 分/步）`
    : '实时仿真：已暂停';
  el('live-auto-ctrl').checked = Boolean(snap.config.auto_controller);
  el('live-sensor-fault').checked = Boolean(snap.config.anomalies);
  el('live-pump-fault').checked = Boolean(snap.config.pump_fault);
  el('live-drift').checked = Number(snap.config.sensor_drift_per_hour) > 0;
  el('live-auto-protect').checked = Boolean(snap.config.auto_protect);

  for (const ev of [...(snap.events || [])].reverse()) {
    const key = `${ev.t}|${ev.msg}`;
    if (state.seenEvents.has(key)) continue;
    state.seenEvents.add(key);
    const isAlert = /异常|故障|突变|卡住|掉线|冲突|自动保护|暂停/.test(ev.msg);
    const matchesProfile = !state.profileId || !ev.msg.includes('_case_') || ev.msg.startsWith(state.profileId);
    if (isAlert && matchesProfile && state.liveRunning) {
      appendAlert(`实时仿真事件 (${ev.t})`, ev.msg);
    }
  }
}

async function refreshAll() {
  await syncLiveStatus();
  await Promise.all([loadStatus(), loadSeries(), loadAudit()]);
}

async function sendChat(message) {
  if (!message.trim() || state.busy || !state.profileId) return;
  state.busy = true;
  sendBtn.disabled = true;
  appendMessage('user', message);
  try {
    const res = await apiJson('/v1/agent/chat', {
      method: 'POST',
      body: JSON.stringify({
        profile_id: state.profileId,
        session_id: state.sessionId,
        message,
        engine: engineSelect.value,
        user_id: 'operator-demo',
      }),
    });
    appendMessage('agent', res.reply, res);
    updateSessionUI(res.session_state, res.pending_plan_id);
    await refreshAll();
  } catch (err) {
    appendMessage('agent', `请求失败：${err.message}`);
  } finally {
    state.busy = false;
    sendBtn.disabled = false;
  }
}

function getLivePatch() {
  return {
    step_min: Number(el('live-speed').value),
    auto_controller: el('live-auto-ctrl').checked,
    anomalies: el('live-sensor-fault').checked,
    pump_fault: el('live-pump-fault').checked,
    auto_protect: el('live-auto-protect').checked,
    sensor_drift_per_hour: el('live-drift').checked ? 0.0006 : 0,
  };
}

chatForm.addEventListener('submit', (e) => {
  e.preventDefault();
  const msg = chatInput.value;
  chatInput.value = '';
  sendChat(msg);
});

document.querySelectorAll('.chip').forEach((btn) => {
  btn.addEventListener('click', () => sendChat(btn.dataset.msg));
});

el('confirm-yes-btn').addEventListener('click', () => sendChat('确认'));
el('confirm-no-btn').addEventListener('click', () => sendChat('取消'));
el('alert-investigate-btn').addEventListener('click', () =>
  sendChat('系统刚发出异常告警，帮我全面排查传感器、漂移和回执冲突，并说明原因')
);

el('new-session-btn').addEventListener('click', () => {
  state.sessionId = 'web-' + Math.random().toString(36).slice(2, 8);
  chatLog.innerHTML = '';
  updateSessionUI('诊断中', null);
  appendMessage('agent', '已开启新会话。请点击快捷指令或输入需求（如“现在温室状态怎么样？”）。');
});

profileSelect.addEventListener('change', async () => {
  state.profileId = profileSelect.value;
  await loadProfileDetail();
  await refreshAll();
});

el('refresh-audit-btn').addEventListener('click', loadAudit);

el('live-toggle-btn').addEventListener('click', async () => {
  try {
    if (state.liveRunning) {
      await apiJson('/v1/live/stop', { method: 'POST' });
    } else {
      await apiJson('/v1/live/start', { method: 'POST', body: JSON.stringify(getLivePatch()) });
    }
    await refreshAll();
  } catch (err) {
    appendMessage('agent', `仿真操作失败：${err.message}`);
  }
});

['live-auto-ctrl', 'live-sensor-fault', 'live-pump-fault', 'live-drift', 'live-auto-protect', 'live-speed'].forEach((id) => {
  el(id).addEventListener('change', async () => {
    try {
      await apiJson('/v1/live/config', { method: 'POST', body: JSON.stringify(getLivePatch()) });
      await syncLiveStatus();
    } catch (err) {
      appendMessage('agent', `仿真参数更新失败：${err.message}`);
    }
  });
});

(async function init() {
  engineSelect.value = 'llm';
  updateSessionUI('诊断中', null);
  await loadProfiles();
  await loadProfileDetail();
  await refreshAll();
  appendMessage('agent', '控制台就绪。当前为模拟环境，所有执行操作均需用户明确确认。');
  state.pollTimer = setInterval(() => {
    if (state.liveRunning) refreshAll();
  }, 1500);
})();
