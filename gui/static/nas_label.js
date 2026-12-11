/* [레이블링] > [휴먼 레이블] 탭 - 클립(NAS 원본, 로컬 샘플)을 하나씩 보며 사람이 라벨링한다.
 *
 * 서버: nas_labeling.py (/api/nl/*). index.html 의 $, $$, esc, toast,
 * opts, showModal, closeModal 을 그대로 쓴다.
 *
 * 실시간 표시: 1초마다 poll 로 (1) 그 사이 저장된 클립, (2) 누가 어느 클립을
 * 작업 중인지를 받아 목록/개수를 고친다. 작업 중 표시는 클립을 연 동안
 * 30초마다 갱신하고, 끊기면 서버에서 90초 뒤 저절로 풀린다.
 */
(() => {
const NL = {
  me: null, schema: null, datasets: [], ds: null,
  seq: 0, rows: [], offset: 0, limit: 100, total: 0, claims: {},
  cur: null,          // {uuid, rev, label, row, history, idx}
  form: null,         // 입력 중인 값
  manual: {},         // 그룹 점수를 사람이 직접 바꿨나 (아니면 클래스 최댓값을 따라간다)
  dirty: false, inited: false, booting: false,
  saving: false, humanHazardTiming: false,
  mode: 'nas',        // 고른 데이터셋 종류: nas | local
  asg: null, asgVer: -1, myTotal: 0, myLeft: 0,   // 분배 현황
  autoVer: -1,        // 오토라벨이 바뀌면 목록을 다시 받는다
  sel: new Set(), selAnchor: null,   // 목록에서 고른 클립
};
const LS_DS = 'edgegui.nl.ds', LS_LAST = 'edgegui.nl.last.';
const LS_RUB = 'edgegui.nl.rubric', LS_RUBLANG = 'edgegui.nl.rubric.lang';
const AXIS_KO = { illumination: '조도', precipitation: '강수',
  road_surface: '노면', atmospheric_obscurants: '대기 가림' };
const RSF_KO = { rain: '비', snow: '눈', fog: '안개' };
/* 데이터셋 목록에 NAS 원본 데이터셋과 로컬 샘플(pav_sample + test_label_*.json)이 함께 있다.
   고른 데이터셋의 종류가 NL.mode 이고, 로컬이면 클립 분배를 쓰지 않는다(청크가 없다). */
// [오토 레이블]과 [휴먼 레이블]이 이 화면을 같이 쓴다(index.html 의 showTab 이 #lbl-ui 를 옮긴다).
const LABEL_TAB = 'hlabel', LABEL_TABS = ['alabel', 'hlabel'];
const tabOn = () => LABEL_TABS.some(t => !$('#tab-' + t).classList.contains('hide'));
const kindOf = id => (NL.datasets.find(d => d.id === id) || {}).kind || 'nas';
/* [오토 레이블]에서는 라벨 양식이 그 클립의 오토라벨(모델 값)을 보여 주기만 한다 - 사람이
   점수를 누르거나 저장할 수 없다(고른 점수는 보라색). 사람 라벨은 [휴먼 레이블]에서. */
const autoTab = () => !$('#tab-alabel').classList.contains('hide');
let viewAuto = false;
let autoReference = '';
window.nlSetAutoReference = (data, run) => {
  if (data !== NL.ds || run === autoReference) return;
  autoReference = run;
  if (autoTab() && NL.rows.length) renderRows();
};
const formLabel = () => !NL.cur ? null
  : viewAuto ? (NL.cur.auto && NL.cur.auto.label) || null
  : NL.cur.label || (NL.cur.auto && NL.cur.auto.label);
function syncView() {
  if (!tabOn()) return;
  const a = autoTab();
  if (a === viewAuto) return;
  if (a && NL.dirty && !confirm('[휴먼 레이블]에서 저장하지 않은 라벨 변경이 있습니다. 버리고 [오토 레이블]로 갈까요?')) {
    if (typeof showTab === 'function') showTab('hlabel');
    return;
  }
  viewAuto = a;
  // 보기 전용 탭에서는 "작업 중" 표시를 풀고, [휴먼 레이블]로 돌아오면 다시 건다.
  if (NL.cur) { if (a) releaseClaim(); else claim(); }
  $('#nl-formp').classList.toggle('nl-ro', a);
  $('#nl-note').readOnly = a;
  if (NL.schema) { NL.dirty = false; fillForm(formLabel()); }
  if (NL.rows.length) renderRows();
}
const lsGet = k => { try { return localStorage.getItem(k); } catch (e) { return null; } };
const lsSet = (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} };

async function nlapi(path, body) {
  const o = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body) };
  const r = await fetch('/api/nl/' + path, o);
  let j;
  try { j = await r.json(); } catch (e) { throw new Error(`HTTP ${r.status}`); }
  if (r.status === 401 && path !== 'login') showLogin('로그인이 필요합니다');
  if (j.error) {
    const e = new Error(j.error); e.status = r.status; e.data = j; throw e;
  }
  return j;
}

/* ---------- 로그인 ---------- */
async function init() {
  if (NL.inited) return;
  NL.inited = true;
  try {
    const j = await nlapi('me');
    if (!j.me) return showLogin();
    await boot();
  } catch (e) {
    NL.inited = false;
    $('#nl-login').classList.remove('hide');
    $('#nl-login-msg').textContent = e.message;
  }
}
function showLogin(msg) {
  NL.me = null;
  $('#nl-app').classList.add('hide');
  $('#nl-login').classList.remove('hide');
  $('#nl-login-msg').textContent = msg || '';
  setTimeout(() => $('#nl-user').focus(), 0);
}
$('#nl-login-form').onsubmit = async ev => {
  ev.preventDefault();
  try {
    const j = await nlapi('login', { user: $('#nl-user').value.trim(), password: $('#nl-pw').value });
    $('#nl-pw').value = '';
    // 사내망 접속에서 관리자로 로그인하면 다른 탭도 열리므로 화면을 다시 그린다.
    const A = window.EDGE_ACCESS;
    if (A && !A.full && j.me && j.me.admin) return location.reload();
    await boot();
  } catch (e) { $('#nl-login-msg').textContent = e.message; }
};
/* 로그아웃은 머리줄의 [로그아웃] 하나로 한다(index.html). 그 전에 저장하지 않은
   라벨이 있으면 묻고, 작업 중 표시를 푼다. */
window.nlBeforeLogout = () => {
  if (!confirmLeave()) return false;
  releaseClaim();
  NL.cur = null; NL.dirty = false;
  return true;
};

async function boot() {
  if (NL.booting) return;
  NL.booting = true;
  try {
    const b = await nlapi('bootstrap');
    NL.me = b.me; NL.schema = b.schema; NL.datasets = b.datasets;
    NL.humanHazardTiming = b.human_hazard_timing === true;
    $('#nl-login').classList.add('hide');
    $('#nl-app').classList.remove('hide');
    $('#nl-me').textContent = `${NL.me.name} (${NL.me.user})${NL.me.admin ? ' · 관리자' : ''}`;
    $('#nl-assignbtn').textContent = NL.me.admin ? '클립 분배' : '분배 현황';
    buildForm();
    renderRubric();
    await enterLabeling();
  } finally { NL.booting = false; }
}

/* ---------- 데이터셋 / 목록 ---------- */
async function selectDataset(id) {
  releaseClaim();
  NL.ds = id; NL.cur = null; NL.offset = 0; NL.seq = 0; NL.dirty = false;
  autoReference = '';
  NL.sel = new Set(); NL.selAnchor = null;
  lsSet(LS_DS, id);
  applyKind(kindOf(id));
  // 추론도 이 데이터셋으로 한다 - 숨긴 추론 데이터 칸(index.html #n-data)을 맞춘다.
  const nd = $('#n-data'), dv = inferData();
  if (autoTab() && nd.value !== dv) {
    nd.value = dv;
    nd.dispatchEvent(new Event('change'));
  }
  if (autoTab()) refreshPastAutoRuns({ reset: true });
  const d = NL.datasets.find(x => x.id === id) || {};
  $('#nl-path').innerHTML = (d.kind === 'local' ? `로컬: ${esc(d.local_path)}`
    : `NAS: ${esc(d.nas_path)}<br>서버: ${esc(d.local_path)}`)
    + `<br>라벨 저장 위치: ${esc(d.label_location || d.labels_file)}`;
  renderEmptyClip();
  NL.asgVer = -1;
  await loadAssign();
  $('#nl-assignee').value = '';
  await loadList();
  // 마지막으로 보던 클립을 다시 연다(새로고침해도 이어서 작업).
  const last = lsGet(LS_LAST + id);
  if (last) openClip(last, { force: true, quiet: true });
}
$('#nl-ds').onchange = async ev => {
  if (!confirmLeave()) { ev.target.value = NL.ds; return; }
  await selectDataset(ev.target.value);
};

function listQuery() {
  return new URLSearchParams({
    ds: NL.ds, status: $('#nl-status').value, sort: $('#nl-sort').value,
    q: $('#nl-q').value.trim(), chunk: $('#nl-chunk').value.trim(),
    labeler: $('#nl-labeler').value || '', assignee: $('#nl-assignee').value || '',
    ego: egoOnly() ? '1' : '',
    offset: NL.offset, limit: NL.limit,
  }).toString();
}
/* egomotion 필터. egomotion 라벨이 있는 데이터셋(NVIDIA)에서만 보인다 - 없는
   데이터셋에서 켜 두면 목록이 비므로 그때는 꺼진 것으로 본다. 선택은 브라우저에 남긴다. */
const LS_EGO = 'edgegui.nl.ego';
const egoOnly = () => !$('#nl-ego-wrap').classList.contains('hide') && $('#nl-ego').checked;
$('#nl-ego').checked = lsGet(LS_EGO) === '1';
$('#nl-ego').onchange = ev => {
  lsSet(LS_EGO, ev.target.checked ? '1' : '0');
  NL.offset = 0; loadList(); syncNextWord();
};
function syncEgo(c) {
  const wrap = $('#nl-ego-wrap'), had = !wrap.classList.contains('hide');
  const has = !!(c && c.ego);
  wrap.classList.toggle('hide', !has);
  if (has) wrap.lastChild.textContent = ` egomotion 있는 클립만 (${Number(c.ego).toLocaleString()})`;
  // 체크된 필터가 보이게/안 보이게 바뀌면(데이터셋 전환) 목록을 그 조건으로 다시 받는다.
  if (has !== had && $('#nl-ego').checked) { NL.offset = 0; loadList(); }
  syncNextWord();
}
let listRetry = null;
async function loadList() {
  clearTimeout(listRetry);
  let j;
  try { j = await nlapi('clips?' + listQuery()); }
  catch (e) {
    if (e.data && e.data.indexing) {
      $('#nl-rows').innerHTML = `<tr><td colspan="4" class="muted">${esc(e.message)}
        - 클립 수가 많으면 처음 한 번은 수 분 걸릴 수 있습니다. 자동으로 다시 시도합니다.</td></tr>`;
      listRetry = setTimeout(loadList, 3000);
      return;
    }
    if (e.status !== 401) toast(e.message);
    return;
  }
  NL.rows = j.rows; NL.total = j.total; NL.offset = j.offset;
  const shown = new Set(NL.rows.map(r => r.uuid));
  NL.sel = new Set([...NL.sel].filter(u => shown.has(u)));
  NL.seq = Math.max(NL.seq, j.seq);
  renderCounts(j.counts);
  renderRows();
  syncEgo(j.counts);
}
['#nl-status', '#nl-sort', '#nl-labeler', '#nl-assignee'].forEach(s =>
  $(s).onchange = () => { NL.offset = 0; loadList(); });
$('#nl-reload').onclick = () => { NL.offset = 0; loadList(); };
['#nl-q', '#nl-chunk'].forEach(s => $(s).onkeydown = ev => {
  if (ev.key === 'Enter') { NL.offset = 0; loadList(); }
});
$('#nl-prevp').onclick = () => {
  if (NL.offset <= 0) return;
  NL.offset = Math.max(0, NL.offset - NL.limit); loadList();
};
$('#nl-nextp').onclick = () => {
  if (NL.offset + NL.limit >= NL.total) return;
  NL.offset += NL.limit; loadList();
};

function renderCounts(c) {
  if (!c) return;
  const pctv = c.total ? (c.labeled / c.total * 100).toFixed(c.labeled / c.total < 0.01 ? 2 : 1) : '0';
  const n = x => Number(x || 0).toLocaleString();
  $('#nl-counts').innerHTML = `
    <div><b>${n(c.total)}</b><span>전체 클립</span></div>
    <div><b>${n(c.unlabeled)}</b><span>미라벨</span></div>
    <div><b style="color:var(--ok)">${n(c.labeled)}</b><span>라벨 완료 (${pctv}%)</span></div>
    <div><b style="color:var(--warn)">${n(c.claimed)}</b><span>작업 중</span></div>
    <div><b>${n(c.mine)}</b><span>내가 라벨한</span></div>
    ${c.ego ? `<div title="egomotion 라벨이 있는 클립 / 그중 라벨 완료"><b style="color:var(--ok)">${n(c.ego_labeled)}
      <span style="font-size:12px;color:var(--muted)">/ ${n(c.ego)}</span></b><span>egomotion 있음 라벨</span></div>` : ''}
    ${c.auto_pending ? `<div title="모델 답을 라벨 양식으로 넣어 둔 클립 중 아직 사람이 검수(저장)하지 않은 것."><b style="color:#d2a8ff">${n(c.auto_pending)}</b><span>오토라벨</span></div>` : ''}
    ${c.assigned ? `<div title="나에게 할당된 청크의 클립"><b style="color:var(--accent)">${n(c.assigned_labeled)}
      <span style="font-size:12px;color:var(--muted)">/ ${n(c.assigned)}</span></b><span>내 할당 완료</span></div>` : ''}`;
  NL.myTotal = c.assigned || 0;
  NL.myLeft = (c.assigned || 0) - (c.assigned_labeled || 0);
  const sel = $('#nl-labeler'), keep = sel.value;
  const ls = Object.entries(c.labelers || {}).sort((a, b) => b[1] - a[1]);
  opts(sel, [['', '전체'], ...ls.map(([u, k]) => [u, `${u} (${k})`])]);
  sel.value = ls.some(([u]) => u === keep) ? keep : '';
}

function fmtTs(ts, full) {
  if (!ts) return '';
  const m = ts.match(/^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)/);
  if (!m) return ts;
  return full ? `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}` : `${m[2]}-${m[3]} ${m[4]}:${m[5]}`;
}
function badge(r) {
  const auto = autoTab();
  const color = auto && r.auto !== autoReference ? 'au-old' : 'au';
  let s = r.auto ? `<span class="st ${color}" title="${r.labeled ? '저장된 오토라벨'
    : '미검수 오토라벨'} · ${esc(r.auto)}">Auto</span>` : '';
  if (r.labeled) s += (s ? ' ' : '') + '<span class="st ok">Human</span>';
  const c = r.claimed_by;
  if (c) s += ` <span class="st wk" title="${esc(c)} 님이 보고 있습니다">✎ ${esc(c)}</span>`;
  return s;
}
const rowsSig = () => JSON.stringify(NL.rows.map(r => [r.uuid, r.rev, r.claimed_by, r.assignee, r.auto, r.ego]));
const egoTag = r => r.ego ? '<span class="egot" title="egomotion 라벨 있음">ego</span>' : '';
function asgTag(a) {
  if (!a) return '';
  const me = NL.me && a === NL.me.user;
  return `<span class="asg${me ? ' me' : ''}" title="할당: ${esc(a)}">@${esc(a)}</span>`;
}
function renderRows() {
  NL._sig = rowsSig();
  const cur = NL.cur && NL.cur.uuid;
  $('#nl-rows').innerHTML = NL.rows.length ? NL.rows.map(r => `
    <tr data-u="${esc(r.uuid)}" class="${r.uuid === cur ? 'cur' : ''}${NL.sel.has(r.uuid) ? ' sel' : ''}">
      <td class="num muted">${(r.idx + 1).toLocaleString()}</td>
      <td class="mono" title="${esc(r.uuid)} · chunk ${r.chunk}${r.assignee ? ' · 할당 ' + esc(r.assignee) : ''}"><span class="nl-uid">${esc(r.uuid)}</span>${asgTag(r.assignee)}${egoTag(r)}</td>
      <td>${badge(r)}</td>
      <td title="${r.labeled ? '최초 ' + esc(r.created_by) + ' ' + fmtTs(r.created_at, 1) : ''}">${r.labeled
        ? `${esc(r.updated_by)} <span class="muted">${fmtTs(r.updated_at)}${r.rev > 1 ? ` · r${r.rev}` : ''}</span>` : ''}</td>
    </tr>`).join('')
    : '<tr><td colspan="4" class="muted">조건에 맞는 클립이 없습니다.</td></tr>';
  const a = NL.total ? NL.offset + 1 : 0, b = Math.min(NL.offset + NL.limit, NL.total);
  $('#nl-pageinfo').textContent = `${a.toLocaleString()}–${b.toLocaleString()} / ${NL.total.toLocaleString()}`;
}

/* ---------- 여러 클립 고르기 ----------
   드래그: 누른 행부터 놓은 행까지 · Ctrl+클릭: 하나씩 넣고 빼기 · Shift+클릭: 마지막으로
   고른 행부터 범위. 그냥 누르면 그 클립 하나를 고르고 연다. */
let selDrag = null;
const rowPos = u => NL.rows.findIndex(r => r.uuid === u);
const selList = () => NL.rows.filter(r => NL.sel.has(r.uuid)).map(r => r.uuid);
function paintSel() {
  $$('#nl-rows tr[data-u]').forEach(tr => tr.classList.toggle('sel', NL.sel.has(tr.dataset.u)));
}
function selRange(a, b, base) {
  const i = rowPos(a), k = rowPos(b);
  NL.sel = new Set(base || []);
  if (i < 0 || k < 0) return;
  for (let x = Math.min(i, k); x <= Math.max(i, k); x++) NL.sel.add(NL.rows[x].uuid);
}
$('#nl-rows').addEventListener('mousedown', ev => {
  if (ev.button !== 0) return;
  const tr = ev.target.closest('tr[data-u]');
  if (!tr) return;
  const u = tr.dataset.u, add = ev.ctrlKey || ev.metaKey;
  if (ev.shiftKey && NL.selAnchor && rowPos(NL.selAnchor) >= 0) {
    ev.preventDefault();
    selRange(NL.selAnchor, u, add ? NL.sel : null);
    paintSel(); selDrag = { done: true };
    return;
  }
  if (add) {
    NL.sel.has(u) ? NL.sel.delete(u) : NL.sel.add(u);
    NL.selAnchor = u; paintSel(); selDrag = { done: true };
    return;
  }
  selDrag = { anchor: u, moved: false };
});
$('#nl-rows').addEventListener('mouseover', ev => {
  if (!selDrag || !selDrag.anchor || !(ev.buttons & 1)) return;
  const tr = ev.target.closest('tr[data-u]');
  if (!tr) return;
  if (tr.dataset.u !== selDrag.anchor) selDrag.moved = true;
  if (!selDrag.moved) return;
  selRange(selDrag.anchor, tr.dataset.u);
  NL.selAnchor = selDrag.anchor;
  paintSel();
});
document.addEventListener('mouseup', ev => {
  if (ev.button !== 0 || !selDrag) return;
  const d = selDrag;
  selDrag = null;
  if (d.done || d.moved) return;
  const tr = ev.target.closest && ev.target.closest('#nl-rows tr[data-u]');
  if (!tr || tr.dataset.u !== d.anchor) return;
  NL.sel = new Set([d.anchor]); NL.selAnchor = d.anchor; paintSel();
  openClip(d.anchor);
});
/* 목록의 데이터셋 -> 추론 데이터 값(index.html #n-data). 기본 NAS 데이터셋은 "nas",
   로컬 샘플은 "local", 그 밖의 NAS 데이터셋은 자기 id 다(gui_server.inference_datasets). */
function inferData() {
  if ([...$('#n-data').options].some(o => o.value === NL.ds)) return NL.ds;
  return NL.mode === 'local' ? 'local' : 'nas';
}
function hideCtx() { const m = $('#nl-ctx'); if (m) m.remove(); }
function showCtx(x, y) {
  hideCtx();
  const us = selList();
  const canInfer = autoTab() && window.EDGE_ACCESS?.full && typeof window.nlInferClips === 'function';
  const m = document.createElement('div');
  m.className = 'ctxmenu'; m.id = 'nl-ctx';
  m.innerHTML = `<div class="muted">클립 ${us.length.toLocaleString()}개 선택</div>
    ${canInfer ? '<button type="button" data-a="infer">선택한 클립 오토 레이블 실행</button>' : ''}
    <button type="button" data-a="copy">uuid 복사</button>
    <button type="button" data-a="clear">선택 해제</button>`;
  document.body.appendChild(m);
  const r = m.getBoundingClientRect();
  m.style.left = Math.max(4, Math.min(x, innerWidth - r.width - 4)) + 'px';
  m.style.top = Math.max(4, Math.min(y, innerHeight - r.height - 4)) + 'px';
  m.onclick = async ev => {
    const b = ev.target.closest('button');
    if (!b || b.disabled) return;
    hideCtx();
    if (b.dataset.a === 'infer') await window.nlInferClips(us, inferData());
    else if (b.dataset.a === 'clear') { NL.sel = new Set(); paintSel(); }
    else if (b.dataset.a === 'copy') {
      const txt = us.join('\n');
      try { await navigator.clipboard.writeText(txt); toast(`uuid ${us.length}개를 복사했습니다`); }
      catch (e) { prompt('Ctrl+C 로 복사하세요', us.join(', ')); }
    }
  };
}
$('#nl-rows').addEventListener('contextmenu', ev => {
  const tr = ev.target.closest('tr[data-u]');
  if (!tr) return;
  ev.preventDefault();
  const u = tr.dataset.u;
  if (!NL.sel.has(u)) { NL.sel = new Set([u]); NL.selAnchor = u; paintSel(); }
  showCtx(ev.clientX, ev.clientY);
});
document.addEventListener('mousedown', ev => { if (!ev.target.closest('#nl-ctx')) hideCtx(); }, true);
document.addEventListener('keydown', ev => { if (ev.key === 'Escape') hideCtx(); });
window.addEventListener('blur', hideCtx);

/* ---------- 클립 열기 ---------- */
function confirmLeave() {
  if (NL.saving) {
    toast('저장이 끝난 뒤 이동해 주세요.');
    return false;
  }
  return !NL.dirty || confirm('저장하지 않은 라벨 변경이 있습니다. 버리고 이동할까요?');
}
function renderEmptyClip() {
  $('#nl-player').innerHTML = '<p class="muted">왼쪽 목록에서 클립을 고르거나 [다음 미라벨]을 누르세요.</p>'
    + `<div class="nl-ctrl"><button class="primary" id="nl-next0">다음 ${nextWord()} 클립 열기</button></div>`;
  $('#nl-next0').onclick = () => goNext();
  $('#nl-hist').innerHTML = '클립을 열면 표시됩니다.';
  fillForm(null);
}

async function openClip(uuid, opt = {}) {
  if (NL.saving) return false;
  if (!opt.force && !confirmLeave()) return false;
  let d;
  try { d = await nlapi(`clip?ds=${encodeURIComponent(NL.ds)}&uuid=${encodeURIComponent(uuid)}`); }
  catch (e) { if (!opt.quiet) toast(e.message); return false; }
  const same = NL.cur && NL.cur.uuid === uuid;
  NL.cur = { uuid, rev: d.row.rev, label: d.label, row: d.row, history: d.history, idx: d.idx,
             auto: d.auto || null, autoTiming: d.auto_timing_available, hazardMetrics: d.hazard_metrics };
  lsSet(LS_LAST + NL.ds, uuid);
  // [오토 레이블]은 보기 전용이라 "작업 중" 표시를 하지 않는다.
  if (!same) { renderPlayer(); if (!viewAuto) claim(); }
  renderHead();
  renderAuto();
  // 사람 라벨이 없고 오토라벨이 있으면 모델 값으로 채워 둔다 - 고치거나 그대로 저장하면 검수 완료.
  fillForm(formLabel());
  renderHistory();
  $$('#nl-rows tr').forEach(tr => tr.classList.toggle('cur', tr.dataset.u === uuid));
  // scrollIntoView 는 페이지 전체까지 굴려 버린다 - 목록 상자 안에서만 맞춘다.
  const tr = $(`#nl-rows tr[data-u="${uuid}"]`), box = tr && tr.closest('.scroll');
  if (box && !same) {
    const t = tr.offsetTop, h = tr.offsetHeight;
    if (t < box.scrollTop + 30 || t + h > box.scrollTop + box.clientHeight)
      box.scrollTop = Math.max(0, t - box.clientHeight / 2);
  }
  return true;
}

function renderPlayer() {
  const u = NL.cur.uuid;
  const src = `/api/nl/video?ds=${encodeURIComponent(NL.ds)}&uuid=${encodeURIComponent(u)}`;
  const rate = lsGet('edgegui.nl.rate') || '1';
  $('#nl-player').innerHTML = `
    <div class="nl-head" id="nl-head"></div>
    <video id="nl-video" controls autoplay muted playsinline preload="auto" src="${src}"></video>
    <div id="nl-hazard" class="nl-hazard hide"></div>
    <div id="nl-hazard-editor" class="nl-hazard-editor hide"></div>
    <div class="nl-ctrl">
      <button id="nl-prev" title="목록 순서상 이전 클립">◀ 이전 클립</button>
      <button id="nl-next" title="목록 순서상 다음 클립">다음 클립 ▶</button>
      <button class="primary" id="nl-nextu" title="${NL.myTotal ? '내 할당 청크에서' : '미할당 청크에서'} 다음 ${nextWord()} 클립. 남이 작업 중인 클립은 건너뜁니다. 상태 필터가 '오토라벨(미검수)'면 미검수 오토라벨 클립으로 갑니다">다음 ${nextWord()}${NL.myTotal ? '(내 할당)' : ''} ▶▶</button>
      <label class="muted" style="margin-left:auto">속도
        <select id="nl-rate">${['0.25', '0.5', '1', '1.5', '2', '4'].map(v =>
          `<option ${v === rate ? 'selected' : ''}>${v}</option>`).join('')}</select></label>
      <label class="muted"><input type="checkbox" id="nl-loop" checked> 반복</label>
      <a class="pill" href="${src}" download="${esc(u)}.mp4">다운로드</a>
    </div>
    <div id="nl-auto"></div>
    <div class="nl-sub2"><kbd>Space</kbd> 재생/정지 · <kbd>←</kbd><kbd>→</kbd> 1프레임 이동(재생 중이면 멈춤) ·
      <kbd>Ctrl+S</kbd> 저장 · <kbd>Ctrl+Enter</kbd> 저장 후 다음</div>`;
  const v = $('#nl-video');
  bindHazardSeek($('#nl-hazard'), v);
  v.addEventListener('loadedmetadata', renderHazardTiming);
  v.addEventListener('durationchange', renderHazardTiming);
  v.addEventListener('timeupdate', updateHazardPlayhead);
  v.addEventListener('seeking', updateHazardPlayhead);
  v.playbackRate = +rate; v.loop = true;
  v.onerror = () => {
    $('#nl-hazard')?.classList.remove('seekable');
    const err = v.error && v.error.code;
    $('#nl-head').insertAdjacentHTML('afterend', `<div class="nl-warn">영상을 재생하지 못했습니다
      (code ${err}). HEVC(H.265) 영상이라 브라우저가 이 코덱을 지원해야 합니다 -
      Windows 의 Chrome/Edge 를 권장합니다. [다운로드]로 받아 볼 수도 있습니다.</div>`);
  };
  $('#nl-rate').onchange = ev => { v.playbackRate = +ev.target.value; lsSet('edgegui.nl.rate', ev.target.value); };
  $('#nl-loop').onchange = ev => { v.loop = ev.target.checked; };
  $('#nl-prev').onclick = () => goNext({ any: true, dir: 'prev' });
  $('#nl-next').onclick = () => goNext({ any: true });
  $('#nl-nextu').onclick = () => goNext();
}

function hazardDuration(video) {
  return Number.isFinite(video?.duration) && video.duration > 0
    ? video.duration : Number(video?.dataset.hazardDuration) || 0;
}

function bindHazardSeek(box, video) {
  let drag = null;
  const seek = clientX => {
    const { left, width } = drag.track.getBoundingClientRect();
    if (!width || !Number.isFinite(video.duration)) return;
    const fraction = Math.min(1, Math.max(0, (clientX - left) / width));
    video.currentTime = fraction * video.duration;
    updateHazardPlayhead();
  };
  const finish = ev => {
    if (ev.pointerId !== drag?.id) return;
    const resume = drag.resume;
    drag = null;
    box.classList.remove('scrubbing');
    if (resume && video.isConnected) video.play().catch(() => {});
  };
  box.addEventListener('pointerdown', ev => {
    const track = ev.target.closest('.nl-hazard-track');
    if (!track || drag || ev.button !== 0 || !box.classList.contains('seekable')) return;
    ev.preventDefault();
    box.setPointerCapture(ev.pointerId);
    drag = { id: ev.pointerId, track, resume: !video.paused };
    box.classList.add('scrubbing');
    video.pause();
    seek(ev.clientX);
  });
  box.addEventListener('pointermove', ev => {
    if (ev.pointerId === drag?.id) seek(ev.clientX);
  });
  box.addEventListener('pointerup', ev => {
    if (ev.pointerId !== drag?.id) return;
    seek(ev.clientX);
    finish(ev);
  });
  box.addEventListener('pointercancel', finish);
  box.addEventListener('lostpointercapture', finish);
}

function updateHazardPlayhead() {
  const video = $('#nl-video');
  const duration = hazardDuration(video);
  if (!video || !duration) return;
  $$('#nl-hazard .nl-hazard-head').forEach(head => {
    const percent = Math.min(100, Math.max(0, video.currentTime / duration * 100));
    head.style.left = `clamp(0px, ${percent}%, calc(100% - 2px))`;
  });
}

const HAZARD_COLORS = ['#e6e6e6', '#9eff0f', '#fff500', '#ff8f1f', '#ff0000'];

function hazardTrack(label, intervals, duration, empty) {
  const segments = (Array.isArray(intervals) ? intervals : []).filter(s =>
    Array.isArray(s) && Number.isFinite(s[0]) && Number.isFinite(s[1]) && s[1] > s[0])
    .map(([start, end, score]) => {
      start = Math.max(0, Math.min(duration, start));
      end = Math.min(duration, end);
      if (end <= start) return '';
      const color = Number.isInteger(score) ? HAZARD_COLORS[score] : null;
      return `<span class="nl-hazard-segment${score === 0 ? ' zero' : ''}" title="${start}–${end}초 · 위험도 ${esc(score ?? '미지정')}"
        style="left:${start / duration * 100}%;width:${(end - start) / duration * 100}%;background:${color || '#949494'}"></span>`;
    }).join('');
  return `<div class="nl-hazard-lane"><span>${esc(label)}</span>
    <div class="nl-hazard-track">${segments || (empty ? `<small>${esc(empty)}</small>` : '')}
      <span class="nl-hazard-head"></span></div></div>`;
}

function hazardComparison(metrics) {
  if (!metrics) return '';
  const percent = value => value == null ? '—' : (value * 100).toFixed(1) + '%';
  const mae = value => value == null ? '—' : value.toFixed(2);
  const duration = value => value.toFixed(2);
  if (!metrics.rows.length) return '<p class="muted">평가 범위에 비교할 위험 구간이 없습니다.</p>';
  const rows = [{ ...metrics, name: '전체' }, ...metrics.rows];
  return `<div class="scroll"><table class="nl-hazard-metrics">
    <caption>저장된 GT 대비 예측 · 시간 기준</caption>
    <thead><tr><th>클래스</th><th title="겹친 시간 ÷ GT와 예측의 합집합 시간">IoU</th>
      <th>정밀도</th><th>재현율</th><th>겹침 / 과탐 / 누락 (초)</th>
      <th title="겹친 구간에서 시간 가중 평균 절대 오차">위험도 MAE</th></tr></thead>
    <tbody>${rows.map(r => `<tr><td>${esc(r.name)}</td><td>${percent(r.iou)}</td>
      <td>${percent(r.precision)}</td><td>${percent(r.recall)}</td>
      <td>${[r.tp, r.fp, r.fn].map(duration).join(' / ')}</td><td>${mae(r.score_mae)}</td></tr>`).join('')}
    </tbody></table></div>`;
}

function renderHazardTiming() {
  const box = $('#nl-hazard'), auto = NL.cur?.auto, video = $('#nl-video');
  if (!box || !NL.cur) return;
  box.classList.toggle('seekable', !!video && !video.error && video.readyState >= 1
    && Number.isFinite(video.duration) && video.duration > 0);
  const human = viewAuto ? NL.cur.label?.time_spans : NL.form?.hazard;
  const hasGT = human != null;
  const humanClasses = Object.keys(viewAuto ? NL.cur.label?.classes || {} : NL.form?.cats || {});
  const showHuman = !viewAuto || hasGT;
  box.classList.toggle('hide', !auto && !(showHuman && humanClasses.length));
  if (box.classList.contains('hide')) { box.replaceChildren(); return; }
  const duration = hazardDuration(video);
  if (!duration) {
    box.textContent = video?.dataset.hazardError
      ? 'Hazard timing · 영상 길이를 읽지 못했습니다. 새로고침해 주세요.'
      : 'Hazard timing · 영상 길이를 확인하는 중…';
    // HEVC 등에서 브라우저가 loadedmetadata를 발생시키지 않아도 막대를 그린다.
    if (video && !video.dataset.hazardRequested) {
      video.dataset.hazardRequested = '1';
      nlapi(`video-info?ds=${encodeURIComponent(NL.ds)}&uuid=${encodeURIComponent(NL.cur.uuid)}`)
        .then(d => { video.dataset.hazardDuration = d.duration; })
        .catch(() => { video.dataset.hazardError = '1'; })
        .finally(() => { if ($('#nl-video') === video) renderHazardTiming(); });
    }
    return;
  }
  let spans = auto?.info?.time_spans || {};
  try { if (typeof spans === 'string') spans = JSON.parse(spans || '{}'); }
  catch (e) { spans = {}; }
  const autoClasses = Object.keys(auto?.label?.classes || {});
  const classes = [...new Set([...autoClasses, ...(showHuman ? humanClasses : [])])];
  const shownDuration = Math.floor(duration * 1000) / 1000;
  box.innerHTML = `<div class="nl-hazard-title">Hazard timing <span class="muted">0–${shownDuration}초</span></div>`
    + (classes.length ? classes : [null]).map(name => {
      const gtEmpty = !hasGT ? 'GT 미입력' : humanClasses.includes(name) ? '시간 구간 없음' : '';
      const predEmpty = autoClasses.includes(name)
        ? (NL.cur.autoTiming ? '시간 구간 없음' : '시간 구간 예측 없음') : '';
      return `<div class="nl-hazard-row"><span title="${esc(name || 'Normal')}">${esc(name || 'Normal')}</span><div>
        ${showHuman && humanClasses.includes(name) ? hazardTrack('GT', human?.[name], duration, gtEmpty) : ''}
        ${auto ? hazardTrack('Auto', spans?.[name], duration, predEmpty) : ''}
        </div></div>`;
    }).join('')
    + `<div class="nl-hazard-legend">위험도 ${HAZARD_COLORS.map((c, i) => `<span><i style="background:${c}"></i>${i}</span>`).join('')}</div>`
    + (NL.cur.hazardMetrics ? hazardComparison(NL.cur.hazardMetrics)
      : auto ? `<p class="muted">${!NL.cur.autoTiming ? '이번 실행의 시간 구간 예측을 확인할 수 없습니다.'
        : '위험 시간 구간 GT를 저장하면 예측과 비교할 수 있습니다.'}</p>` : '');
  updateHazardPlayhead();
}

function hazardEntries(hazard) {
  return Object.entries(hazard || {}).flatMap(([name, spans]) =>
    (Array.isArray(spans) ? spans : []).map((span, index) => ({ name, span, index })));
}

function renderHazardEditor() {
  const box = $('#nl-hazard-editor'), f = NL.form;
  if (!box) return;
  box.classList.toggle('hide', viewAuto || !NL.cur);
  if (viewAuto || !NL.cur) { box.replaceChildren(); return; }
  const classes = Object.keys(f.cats).filter(c => f.cats[c] >= 1);
  const entered = hazardEntries(f.hazard);
  const rows = entered.map(({ name, span }, i) => `<tr data-hazard-row="${i}">
    <td><div class="nl-hazard-input"><select data-hazard-class aria-label="위험 구간 클래스">
      ${classes.map(c => `<option value="${esc(c)}" ${c === name ? 'selected' : ''}>${esc(c)}</option>`).join('')}
    </select>
    <button type="button" data-hazard-copy aria-label="${esc(name)} 구간 복제">복제</button></div></td>
    ${[0, 1].map(axis => `<td><div class="nl-hazard-input">
      <input type="number" min="0" step="any" data-hazard-value="${axis}"
        aria-label="${esc(name)} ${axis ? '종료' : '시작'} 초" value="${esc(span[axis] ?? '')}"
        placeholder="${axis ? '종료 입력' : '시작 입력'}">
      <button type="button" data-hazard-now="${axis}" title="현재 재생 위치 입력">현재</button>
    </div></td>`).join('')}
    <td><select data-hazard-value="2" aria-label="${esc(name)} 구간 위험도">
      ${HAZARD_COLORS.map((_, score) => `<option ${score === span[2] ? 'selected' : ''}>${score}</option>`).join('')}
    </select></td>
    <td><button type="button" data-hazard-remove aria-label="${esc(name)} 구간 삭제">삭제</button></td></tr>`).join('');
  box.innerHTML = `<p class="muted">${rows
      ? '시작·종료 초를 입력하거나 [현재]로 영상 위치를 가져오세요. 같은 클래스에 구간을 더하려면 [복제] 후 시간을 바꾸세요.'
      : '클래스에 1점 이상을 매기면 위험 구간 행이 생깁니다.'}</p>
    ${rows ? `<div class="scroll"><table class="nl-hazard-edit-table"><thead>
      <tr><th>클래스</th><th>시작 (초)</th><th>종료 (초)</th><th>위험도</th><th></th></tr>
      </thead><tbody>${rows}</tbody></table></div>`
      : ''}`;
  const changed = () => { markDirty(); renderHazardTiming(); };
  const videoTime = () => {
    const video = $('#nl-video');
    return Math.floor((video?.currentTime || 0) * 1000) / 1000;
  };
  box.querySelectorAll('[data-hazard-row]').forEach(row => {
    const rowIndex = +row.dataset.hazardRow;
    const { name, span, index } = entered[rowIndex];
    const remove = () => {
      f.hazard[name].splice(index, 1);
      if (!f.hazard[name].length) delete f.hazard[name];
    };
    row.querySelector('[data-hazard-class]').onchange = ev => {
      const target = ev.target.value;
      if (target === name || !classes.includes(target)) return;
      remove();
      const other = Object.hasOwn(f.hazard, target) ? f.hazard[target] : [];
      f.hazard = { ...f.hazard, [target]: [...other, span] };
      changed();
      renderHazardEditor();
    };
    row.querySelector('[data-hazard-copy]').onclick = () => {
      f.hazard[name].splice(index + 1, 0, [...span]);
      changed();
      renderHazardEditor();
      const start = box.querySelector(`[data-hazard-row="${rowIndex + 1}"] [data-hazard-value="0"]`);
      start?.focus();
      start?.select();
    };
    for (const input of row.querySelectorAll('[data-hazard-value]')) {
      input.oninput = () => {
        span[+input.dataset.hazardValue] = input.value === '' ? null : Number(input.value);
        changed();
      };
    }
    for (const button of row.querySelectorAll('[data-hazard-now]')) {
      button.onclick = () => {
        if (!Number.isFinite($('#nl-video')?.duration)) return toast('영상을 재생할 수 없어 현재 위치를 가져올 수 없습니다');
        const axis = +button.dataset.hazardNow;
        row.querySelector(`[data-hazard-value="${axis}"]`).value = span[axis] = videoTime();
        changed();
      };
    }
    row.querySelector('[data-hazard-remove]').onclick = () => {
      remove();
      if (!Object.hasOwn(f.hazard, name)) {
        setField('c:' + name, null);
        return;
      }
      changed();
      renderHazardEditor();
    };
  });
}

function renderHead() {
  const c = NL.cur, r = c.row;
  const other = NL.claims[c.uuid] && NL.claims[c.uuid] !== NL.me.user ? NL.claims[c.uuid]
    : (r.claimed_by && r.claimed_by !== NL.me.user ? r.claimed_by : null);
  const info = r.labeled
    ? `최초 ${esc(r.created_by)} ${fmtTs(r.created_at, 1)} · 최종 ${esc(r.updated_by)} ${fmtTs(r.updated_at, 1)} · rev ${r.rev}`
    : (r.rev ? `라벨 삭제됨 (rev ${r.rev})` : '아직 라벨 없음');
  $('#nl-head').innerHTML = `
    <span class="mono">${esc(c.uuid)}</span>
    <button class="pill" id="nl-copy" title="uuid 복사">복사</button>
    ${badge({ labeled: r.labeled, auto: r.auto })}
    <span class="muted">#${(c.idx + 1).toLocaleString()} · chunk ${r.chunk}
      · ${r.assignee ? '할당 ' + esc(r.assignee) : '미할당'}
      ${$('#nl-ego-wrap').classList.contains('hide') ? '' : r.ego ? '· <span style="color:var(--ok)">egomotion 있음</span>'
        : '· <span style="color:var(--warn)">egomotion 없음</span>'}</span>
    <div class="nl-sub2" style="flex-basis:100%;margin:0">${info}</div>
    ${other ? `<div class="nl-warn" style="flex-basis:100%">✎ ${esc(other)} 님이 이 클립을 보고 있습니다.
      함께 저장하면 나중에 저장한 쪽이 충돌 경고를 받습니다.</div>` : ''}
    ${r.assignee && r.assignee !== NL.me.user && !r.labeled ? `<div class="nl-warn" style="flex-basis:100%">
      ${esc(r.assignee)} 님에게 할당된 클립입니다. 라벨할 수는 있지만 할당받은 사람과 겹칠 수 있습니다.</div>` : ''}
    <div id="nl-banner" style="flex-basis:100%"></div>`;
  $('#nl-copy').onclick = async () => {
    try { await navigator.clipboard.writeText(c.uuid); toast('복사했습니다'); }
    catch (e) { prompt('uuid', c.uuid); }
  };
}

async function goNext(o = {}) {
  if (!confirmLeave()) return;
  const q = new URLSearchParams({ ds: NL.ds });
  if (NL.cur) q.set('after', NL.cur.uuid);
  if (o.any) q.set('any', '1');
  if (o.dir) q.set('dir', o.dir);
  // 미라벨 이동은 할당받은 게 있으면 내 할당분에서만, 없으면 남에게 할당되지
  // 않은 청크에서만 고른다 - 서로의 몫을 건드리지 않게.
  const scope = o.any ? '' : (NL.myTotal ? 'mine' : 'free');
  if (scope) q.set('scope', scope);
  const auto = !o.any && reviewMode();
  if (auto) q.set('kind', 'auto');
  const ego = egoOnly();
  if (ego) q.set('ego', '1');
  try {
    const j = await nlapi('next?' + q);
    if (!j.uuid && ego) return toast(o.any ? 'egomotion 있는 클립이 없습니다.'
      : `egomotion 있는 클립 중 남은 ${nextWord()} 클립이 없습니다${scope === 'mine' ? ' (내 할당 청크)' : ''}.`
        + ' 필터를 끄면 나머지 클립으로 갑니다.', 5000);
    if (!j.uuid) return toast(auto
      ? (scope === 'mine' ? '내 할당 청크에 남은 미검수 오토라벨이 없습니다.'
        : '남은 미검수 오토라벨이 없습니다 (다른 라벨러에게 할당된 클립은 제외)')
      : scope === 'mine'
      ? '내게 할당된 클립을 모두 라벨링했습니다. 관리자에게 추가 분배를 요청하세요.'
      : '남은 미라벨 클립이 없습니다 (다른 라벨러에게 할당된 클립은 제외)', 5000);
    await openClip(j.uuid, { force: true });
  } catch (e) { toast(e.message); }
}

/* ---------- 작업 중 표시 ---------- */
let claimTimer = null;
function claim() {
  clearInterval(claimTimer);
  const send = () => NL.cur && nlapi('claim', { ds: NL.ds, uuid: NL.cur.uuid })
    .then(j => { NL.claims = j.claims; }).catch(() => {});
  send();
  claimTimer = setInterval(send, 30000);
}
function releaseClaim() {
  clearInterval(claimTimer);
  if (!NL.cur || !NL.me) return;
  const body = JSON.stringify({ ds: NL.ds, uuid: NL.cur.uuid, release: true });
  try { navigator.sendBeacon('/api/nl/claim', new Blob([body], { type: 'application/json' })); }
  catch (e) {}
}
window.addEventListener('beforeunload', ev => {
  releaseClaim();
  if (NL.dirty) { ev.preventDefault(); ev.returnValue = ''; }
});

/* ---------- 평가 기준 ----------
   켜고 끄기와 언어는 사람마다 다르므로 이 브라우저에만 기억한다. 끄면 블록이
   사라지므로 켜는 버튼은 라벨 블록 머리에 둔다. */
function renderRubric() {
  const on = lsGet(LS_RUB) !== '0', lang = lsGet(LS_RUBLANG) === 'en' ? 'en' : 'ko';
  $('.nl-grid').classList.toggle('rub', on);
  $('#nl-rubp').classList.toggle('hide', !on);
  const t = $('#nl-rubtoggle');
  t.textContent = `평가 기준 ${on ? 'On' : 'Off'}`;
  t.classList.toggle('on', on);
  $$('.nl-lang button').forEach(b => b.classList.toggle('on', b.dataset.l === lang));
  const R = NL.schema.rubrics;
  $('#nl-rubbody').innerHTML = !R ? '<p class="muted">서버를 재시작하면 표시됩니다.</p>'
    : R.map(r => `<div class="nl-rb"><h3>${esc(r.name)}</h3>
        ${lang === 'en' ? `<p>${esc(r.title)}</p>` : ''}
        <dl>${Object.entries(r[lang]).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl></div>`).join('')
      + rubricWeather(lang);
}
/* 날씨 4축 기준(prompts.WEATHER_SCALES / _KOR). 영어 쪽이 모델 프롬프트에 들어가는
   표 그대로다. 라벨 블록의 버튼 툴팁과 같은 원문을 쓴다. */
function rubricWeather(lang) {
  const S = NL.schema, src = lang === 'en' ? S.weather_scales : S.weather_scales_ko;
  if (!src || !(S.weather_axes || []).length) return '';
  return `<div class="nl-rb nl-rbwx"><h3>${lang === 'en' ? 'Weather / driving conditions (0-4)' : '날씨 (0~4)'}</h3>
    <p>${lang === 'en' ? 'Rate each factor on its own, judging only what that factor names.'
      : '네 요인을 따로 매깁니다. 각 요인은 그 이름이 가리키는 것만 봅니다.'}</p></div>`
    + S.weather_axes.map(a => {
      const sm = scaleMap(src[a]);
      const name = lang === 'en' ? a : `${AXIS_KO[a] || a} <span class="mono" style="font-size:11px;opacity:.7">${esc(a)}</span>`;
      return `<div class="nl-rb"><h3>${lang === 'en' ? esc(a) : name}</h3>
        <dl>${Object.entries(sm).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl></div>`;
    }).join('');
}
$('#nl-rubtoggle').onclick = () => {
  lsSet(LS_RUB, lsGet(LS_RUB) === '0' ? '1' : '0');
  renderRubric();
};
$$('.nl-lang button').forEach(b => b.onclick = () => {
  lsSet(LS_RUBLANG, b.dataset.l);
  renderRubric();
});

/* ---------- 라벨 입력 ---------- */
function scaleMap(text) {
  // prompts.WEATHER_SCALES 는 "   0 = ..." 줄들이다.
  const m = {};
  String(text || '').split('\n').forEach(l => {
    const x = l.match(/^\s*(\d)\s*=\s*(.*)$/);
    if (x) m[x[1]] = x[2];
  });
  return m;
}
function seg(key, vals) {
  return `<span class="seg" data-k="${esc(key)}">${vals.map(v =>
    `<button type="button" data-v="${v}">${v === null ? '0' : v}</button>`).join('')}</span>`;
}

/* 고를 수 있는 점수는 기준표 눈금을 따른다(서버가 constrained_tier 에서 읽어 준다). */
const groupVals = g => (NL.schema.group_values || {})[g] || [0, 1, 2, 3, 4];
const catVals = c => (NL.schema.class_values || {})[c] || [1, 2, 3, 4];

function buildForm() {
  const S = NL.schema;
  const groups = Object.entries(S.groups).map(([g, cats]) => {
    return `<div class="nl-group">
      <div class="nl-gh"><b>${esc(g)}</b>
        ${seg('g:' + g, groupVals(g))}</div>
      <div class="nl-rub" id="nl-grub-${cssKey(g)}"></div>
      ${cats.map(c => `<div class="nl-line" data-cat="${esc(c)}"><span class="nm" title="${esc(c)}">${esc(c)}</span>
          ${seg('c:' + c, [null, ...catVals(c)])}</div>`).join('')}
    </div>`;
  }).join('');
  const weather = S.weather_axes.map(a =>
    `<div class="nl-line"><span class="nm" title="${esc(a)}">${esc(AXIS_KO[a] || a)}
        <span class="muted mono" style="font-size:10px">${esc(a)}</span></span>
      ${seg('w:' + a, [0, 1, 2, 3, 4])}</div>`).join('');
  const labelActions = `<div class="nl-btns">
    <button class="primary" type="button" data-label-action="save">저장 <kbd>Ctrl+S</kbd></button>
    <button class="primary" type="button" data-label-action="next">저장 후 다음 <span class="nl-nextw">${nextWord()}</span> <kbd>Ctrl+↵</kbd></button>
    <button type="button" data-label-action="revert">되돌리기</button>
    <button class="danger" type="button" data-label-action="delete" style="margin-left:auto">라벨 삭제</button>
  </div>`;
  $('#nl-form').innerHTML = `
    ${labelActions}
    <div class="nl-sub2"><span class="hv">클래스는 나온 것만 1~4로 고릅니다(0은 없음). 그룹 점수는 클래스 최댓값이
      자동으로 들어가며, 직접 바꿀 수 있습니다.</span><span class="av">이 클립의
      오토라벨(모델이 매긴 값)을 보라색으로 보여 줍니다. 여기서는 고칠 수 없고, 사람 라벨은 [휴먼 레이블]에서 답니다.</span></div>
    ${groups}
    <div class="nl-sec">비 / 눈 / 안개</div>
    <div>${S.rain_snow_fog.map(x =>
      `<span class="pill" data-rsf="${x}">${RSF_KO[x] || x} <span class="muted">${x}</span></span>`).join(' ')}</div>
    <div class="nl-sec">날씨 4축 (0~4)</div>
    ${weather}
    <div class="nl-sec">note</div>
    <textarea id="nl-note" rows="3" placeholder="특이사항"></textarea>
    ${labelActions}`;
  $$('#nl-form .seg button').forEach(b => b.onclick = () => {
    const k = b.parentElement.dataset.k, raw = b.dataset.v;
    const v = raw === 'null' ? null : +raw;
    setField(k, v);
  });
  $$('#nl-form [data-rsf]').forEach(p => p.onclick = () => {
    if (viewAuto) return;
    const x = p.dataset.rsf, s = NL.form.rsf;
    s.has(x) ? s.delete(x) : s.add(x);
    markDirty(); renderForm();
  });
  $('#nl-note').oninput = ev => { if (viewAuto) return; NL.form.note = ev.target.value; markDirty(); };
  const actions = {
    save: () => save(false),
    next: () => save(true),
    revert: () => {
      if (!NL.cur || (NL.dirty && !confirm('입력한 내용을 버리고 저장된 상태로 되돌릴까요?'))) return;
      fillForm(formLabel());
    },
    delete: delLabel,
  };
  $$('#nl-form [data-label-action]').forEach(b => { b.onclick = actions[b.dataset.labelAction]; });
}
/* 라벨 양식의 점수 칸 키 전부(c:클래스, g:그룹, w:날씨 축). */
function formKeys() {
  const S = NL.schema;
  return [...Object.entries(S.groups).flatMap(([g, cs]) => ['g:' + g, ...cs.map(c => 'c:' + c)]),
          ...S.weather_axes.map(a => 'w:' + a)];
}
/* 양식에서 지금 그 칸의 값(문자열). 클래스는 고르지 않았으면 'null'. */
function formVal(key) {
  const f = NL.form;
  return String(key.startsWith('c:') ? f.cats[key.slice(2)] ?? null
    : key.startsWith('g:') ? f.groups[key.slice(2)] : f.weather[key.slice(2)]);
}
function cssKey(s) { return s.replace(/[^A-Za-z0-9]/g, '_'); }

function groupMax(g) {
  return Math.max(0, ...NL.schema.groups[g].map(c => NL.form.cats[c] || 0));
}
function setField(k, v) {
  const f = NL.form;
  if (viewAuto) return;
  if (!NL.cur) return toast('먼저 클립을 여세요');
  if (k.startsWith('c:')) {
    const c = k.slice(2);
    if (v === null) {
      if (f.hazard?.[c]?.length && !confirm(`${c} 클래스와 입력한 위험 구간을 삭제할까요?`)) return;
      delete f.cats[c];
      if (f.hazard) delete f.hazard[c];
    } else {
      f.cats[c] = v;
      if (v >= 1 && !Object.hasOwn(f.hazard || {}, c)) {
        f.hazard = { ...f.hazard, [c]: [[0, 0, v]] };
      }
    }
    for (const [g, cs] of Object.entries(NL.schema.groups))
      if (cs.includes(c) && !NL.manual[g]) f.groups[g] = groupMax(g);
  } else if (k.startsWith('g:')) {
    const g = k.slice(2);
    f.groups[g] = v;
    NL.manual[g] = v !== groupMax(g);
  } else if (k.startsWith('w:')) {
    f.weather[k.slice(2)] = v;
  }
  markDirty(); renderForm();
}

function fillForm(label) {
  const S = NL.schema;
  if (!S) return;
  const L = label || {};
  NL.form = {
    cats: { ...(L.classes || {}) },
    groups: Object.fromEntries(Object.keys(S.groups).map(g => [g, L[g] ?? 0])),
    rsf: new Set(L.rain_snow_fog || []),
    weather: Object.fromEntries(S.weather_axes.map(a => [a, (L.weather || {})[a] ?? 0])),
    note: L.note || '',
    hazard: NL.cur?.label?.time_spans == null ? null : structuredClone(NL.cur.label.time_spans),
  };
  NL.manual = Object.fromEntries(Object.keys(S.groups).map(g => [g, NL.form.groups[g] !== groupMax(g)]));
  // 열었을 때 값. 저장 전에 사람이 바꾼 칸을 가려낸다(그 칸의 0 은 저장 전에도 파란색).
  NL.base = Object.fromEntries(formKeys().map(k => [k, formVal(k)]));
  $('#nl-note').value = NL.form.note;
  NL.dirty = false;
  // 옛 클래스 정의 파일에만 있는 클래스는 화면에 칸이 없다 - 그대로 저장된다는 것만 알린다.
  const known = new Set(Object.values(S.groups).flat());
  const legacy = Object.keys(NL.form.cats).filter(c => !known.has(c));
  if (legacy.length) toast('현재 클래스 정의 파일에 없는 클래스(그대로 유지됨): ' + legacy.join(', '), 5000);
  renderForm();
}

function renderForm() {
  const f = NL.form, S = NL.schema;
  // 오토라벨이 있는 클립에서 모델 값과 다르게 고친 칸은 모델이 고른 버튼에 표시를 단다.
  const A = NL.cur && NL.cur.auto && NL.cur.auto.label;
  const valOf = (L, key) => !L ? undefined
    : key.startsWith('c:') ? String((L.classes || {})[key.slice(2)] ?? null)
    : key.startsWith('g:') ? String(L[key.slice(2)] ?? 0)
    : key.startsWith('w:') ? String((L.weather || {})[key.slice(2)] ?? 0) : undefined;
  const av = key => valOf(A, key);
  // 0(없음)은 평소 회색이다. 매긴 값인 0 은 색을 칠한다: [휴먼 레이블]은 저장된 라벨의 0 과
  // 사람이 이번에 직접 0 으로 바꾼 칸(저장 전이라도)을 파란색으로, [오토 레이블]은 오토라벨의 0 을 보라색으로.
  // 열었을 때부터 0 이던 기본값은 회색 그대로다.
  const SL = NL.cur && (viewAuto ? NL.cur.auto && NL.cur.auto.label : NL.cur.label);
  // [휴먼 레이블]에서도 오토라벨에서 온 값은 보라색이다 - 지금 값이 오토라벨 값과 같고, 오토라벨이
  // 들어온 뒤 사람이 그 칸을 다른 값으로 저장한 적이 없을 때. 한 번이라도 바꿔 저장했으면(되돌려
  // 오토라벨 값과 같아져도) 사람 값으로 보고 파란색이다. 저장 전 입력은 따지지 않는다.
  const touched = new Set();
  if (A && !viewAuto) {
    for (const ev of NL.cur.history || []) {
      if (!ev.after || (NL.cur.auto.ts && ev.ts < NL.cur.auto.ts)) continue;
      for (const key of formKeys()) if (valOf(ev.after, key) !== av(key)) touched.add(key);
    }
  }
  const on = (key, v) => { const m = av(key), s = valOf(SL, key);
    const picked = !viewAuto && NL.base && NL.base[key] !== undefined && NL.base[key] !== String(v);
    const fromAuto = !viewAuto && m !== undefined && m === String(v) && !touched.has(key);
    $$(`#nl-form .seg[data-k="${CSS.escape(key)}"] button`).forEach(b =>
    { const sel = b.dataset.v === String(v), zero = b.dataset.v === '0' || b.dataset.v === 'null';
      b.classList.toggle('on', sel); b.classList.toggle('zero', zero);
      b.classList.toggle('ap', sel && fromAuto);
      b.classList.toggle('zs', sel && zero && !fromAuto && (s === String(v) || picked));
      b.classList.toggle('av', m !== undefined && m !== String(v) && b.dataset.v === m); }); };
  for (const [g, cats] of Object.entries(S.groups)) {
    on('g:' + g, f.groups[g]);
    cats.forEach(c => {
      on('c:' + c, f.cats[c] ?? null);
      const line = $(`#nl-form .nl-line[data-cat="${CSS.escape(c)}"]`);
      if (line) line.classList.toggle('has', f.cats[c] != null);
    });
    const mx = groupMax(g), el = $('#nl-grub-' + cssKey(g));
    // 눈금이 바뀌기 전에 저장한 값은 누를 버튼이 없다 - 말없이 두면 빈칸처럼 보인다.
    const legal = groupVals(g).includes(f.groups[g]);
    el.className = 'nl-rub' + (f.groups[g] !== mx || !legal ? ' diff' : '');
    el.textContent = !legal
      ? `저장된 점수 ${f.groups[g]}점은 기준표에 없습니다. ${groupVals(g).join(', ')} 중에서 고르세요.`
      : f.groups[g] !== mx ? `클래스 최댓값(${mx})과 다르게 매겼습니다.` : '';
  }
  S.weather_axes.forEach(a => on('w:' + a, f.weather[a]));
  $$('#nl-form [data-rsf]').forEach(p => p.classList.toggle('on', f.rsf.has(p.dataset.rsf)));
  $$('#nl-form [data-label-action]').forEach(b => {
    b.disabled = !NL.cur || (b.dataset.labelAction === 'delete' && !NL.cur.row.labeled);
  });
  updateDirty();
  renderHazardTiming();
  renderHazardEditor();
}
function markDirty() { NL.dirty = true; updateDirty(); }
function updateDirty() {
  const r = NL.cur && NL.cur.row;
  if (viewAuto) {
    $('#nl-dirty').textContent = !NL.cur ? '' : NL.cur.auto
      ? `오토라벨 · 보기 전용 (${NL.cur.auto.run || ''})`
      : '오토라벨 없음 - 이 클립을 추론해 오토라벨로 보내면 여기에 보입니다';
    return;
  }
  $('#nl-dirty').textContent = !NL.cur ? '' : NL.dirty ? '● 저장 안 됨'
    : r.labeled ? `저장됨 · rev ${r.rev}`
    : NL.cur.auto ? '오토라벨 값 · 검수 전 (저장하면 확정)' : '아직 저장 전 (기본값: 전부 0)';
}

function collect() {
  const f = NL.form, out = { classes: { ...f.cats } };
  Object.keys(NL.schema.groups).forEach(g => { out[g] = f.groups[g]; });
  out.rain_snow_fog = NL.schema.rain_snow_fog.filter(x => f.rsf.has(x));
  out.weather = { ...f.weather };
  out.note = $('#nl-note').value;
  out.time_spans = Object.keys(f.cats).length ? f.hazard : {};
  return out;
}

async function save(next) {
  if (!NL.cur || NL.saving || viewAuto) return;
  const { uuid, rev, label: before } = NL.cur;
  const label = collect();
  const entries = hazardEntries(label.time_spans);
  const invalid = entries.findIndex(({ span: [start, end] }) =>
    !Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start);
  if (invalid !== -1) {
    const { name } = entries[invalid];
    alert(`${name}의 시작과 종료 시간이 잘못 설정되어 있습니다. 종료 시간을 시작 시간보다 크게 입력하세요.`);
    $(`#nl-hazard-editor [data-hazard-row="${invalid}"] [data-hazard-value="1"]`)?.focus();
    return;
  }
  const maxByClass = new Map();
  for (const { name, span } of entries) {
    maxByClass.set(name, Math.max(maxByClass.get(name) ?? 0, span[2]));
  }
  const mismatches = [...maxByClass].filter(([name, max]) => label.classes[name] !== max);
  if (mismatches.length) {
    const scores = mismatches.map(([name, max]) =>
      `${name}: 위험 구간 최대 점수 = ${max}점, 점수표 = ${label.classes[name]}점`);
    alert('위험 구간 최대 점수와 클래스 점수가 일치하지 않습니다.\n\n' + scores.join('\n'));
    return;
  }
  const timing = label.time_spans !== null || before?.time_spans != null;
  const updateMessage = '위험 구간 저장을 지원하는 GUI 서버가 필요합니다. 서버 재시작 후 페이지를 새로고침해 주세요.';
  if (timing && !NL.humanHazardTiming) {
    banner(updateMessage);
    toast('위험 구간을 저장하지 못했습니다.', 5000);
    return;
  }
  const sent = JSON.stringify(label);
  NL.saving = true;
  try {
    const j = await nlapi('save', { ds: NL.ds, uuid, label, base_rev: rev });
    NL.cur.rev = j.rev;
    if (timing && (j.label == null || (j.label.time_spans != null) !== (label.time_spans != null))) {
      banner(updateMessage);
      toast('서버 응답에 저장한 위험 구간이 반영되지 않았습니다.', 5000);
      return;
    }
    const editedWhileSaving = sent !== JSON.stringify(collect());
    toast(j.unchanged ? '바뀐 내용이 없습니다' : `저장했습니다 (rev ${j.rev})`);
    NL.cur.label = j.label;
    if (editedWhileSaving) return;
    NL.dirty = false;
    NL.saving = false;
    if (next) { await openClip(uuid, { force: true }); await goNext(); }
    else await openClip(uuid, { force: true });
    poll();
  } catch (e) {
    NL.saving = false;
    if (e.status === 409) {
      const c = e.data.conflict || {};
      const ok = confirm(`${c.by || '다른 사용자'} 님이 ${fmtTs(c.at, 1)}에 이 클립을 먼저 수정했습니다 (rev ${c.rev}).\n\n`
        + '[확인] 내 입력을 버리고 최신 라벨을 불러옵니다.\n'
        + '[취소] 내 입력을 유지합니다. 한 번 더 저장하면 그 수정을 덮어씁니다(이력에는 둘 다 남습니다).');
      if (ok) await openClip(uuid, { force: true });
      else { NL.cur.rev = c.rev; banner(`최신 rev ${c.rev} 기준으로 바꿨습니다. 다시 저장하면 덮어씁니다.`); }
    } else toast(e.message, 4000);
  } finally { NL.saving = false; }
}

async function delLabel() {
  if (!NL.cur || !NL.cur.row.labeled) return;
  if (!confirm('이 클립의 라벨을 삭제할까요? 미라벨 상태로 돌아가며 이력에는 남습니다.')) return;
  try {
    await nlapi('delete', { ds: NL.ds, uuid: NL.cur.uuid, base_rev: NL.cur.rev });
    toast('삭제했습니다');
    await openClip(NL.cur.uuid, { force: true });
    poll();
  } catch (e) {
    if (e.status === 409) { toast('다른 사용자가 먼저 수정했습니다 - 다시 불러옵니다', 4000); openClip(NL.cur.uuid, { force: true }); }
    else toast(e.message);
  }
}

function banner(msg, act) {
  const el = $('#nl-banner');
  if (!el) return;
  el.innerHTML = msg ? `<div class="nl-warn">${esc(msg)} ${act ? '<button id="nl-banbtn">다시 불러오기</button>' : ''}</div>` : '';
  if (act) $('#nl-banbtn').onclick = act;
}

/* ---------- 이력 ---------- */
$('#nl-hist-toggle').onclick = ev => {
  const collapsed = $('#nl-hist').classList.toggle('hide');
  ev.currentTarget.textContent = collapsed ? '펼치기' : '접기';
  ev.currentTarget.setAttribute('aria-expanded', String(!collapsed));
};

function fmtV(v) {
  if (v === null || v === undefined) return '<span class="muted">없음</span>';
  if (typeof v === 'string') return v === '' ? '<span class="muted">(빈 값)</span>' : `"${esc(v)}"`;
  return esc(typeof v === 'object' ? JSON.stringify(v) : String(v));
}
function fieldKo(f) {
  if (f.startsWith('weather.')) return '날씨·' + (AXIS_KO[f.slice(8)] || f.slice(8));
  if (f.startsWith('classes.')) return f.slice(11);
  if (f === 'rain_snow_fog') return '비/눈/안개';
  if (f === 'time_spans') return '위험 시간 구간';
  return f;
}
function renderHistory() {
  const h = NL.cur.history || [];
  if (!h.length) { $('#nl-hist').innerHTML = '<span class="muted">아직 기록이 없습니다.</span>'; return; }
  const ACT = { create: '생성', update: '수정', delete: '삭제' };
  $('#nl-hist').innerHTML = h.map(ev => {
    // 생성은 모든 칸이 "없음 → 값"이라 기본값(0, 빈 값)까지 늘어놓으면 길기만 하다.
    const ch = ev.action === 'create'
      ? ev.changes.filter(c => c.to !== 0 && c.to !== '' && c.to !== null)
      : ev.changes;
    return `<div class="nl-ev ${ev.action}">
      <div><b>${ACT[ev.action] || ev.action}</b> · rev ${ev.rev} · ${esc(ev.user)} ·
        <span class="muted">${fmtTs(ev.ts, 1)}</span>${ev.import ? ` · <span class="muted">가져오기 ${esc(ev.import)}</span>` : ''}${ev.from_auto
          ? ` · <span class="st au" title="${esc(ev.from_auto.run)}">오토라벨 검수: ${ev.from_auto.changes.length
            ? ev.from_auto.changes.length + '칸 고침' : '그대로 승인'}</span>` : ''}</div>
      <ul>${ch.length ? ch.map(c => `<li><span class="mono">${esc(fieldKo(c.field))}</span>
          ${fmtV(c.from)} → ${fmtV(c.to)}</li>`).join('')
        : `<li>${ev.action === 'create' ? '전부 0 (특이사항 없음)' : '바뀐 칸 없음'}</li>`}</ul>
    </div>`;
  }).join('');
}

/* ---------- 실시간 갱신 ---------- */
let polling = false;
async function poll() {
  if (polling || !NL.me || !NL.ds || !tabOn() || document.hidden) return;
  polling = true;
  try {
    const j = await nlapi(`poll?ds=${encodeURIComponent(NL.ds)}&since=${NL.seq}`);
    NL.claims = j.claims || {};
    if (j.counts) renderCounts(j.counts);
    if (j.auto_ver !== undefined && j.auto_ver !== NL.autoVer) {
      // 오토라벨을 보내거나 거뒀다 - 목록의 상태 표시가 달라진다.
      const first = NL.autoVer === -1;
      NL.autoVer = j.auto_ver;
      if (!first) {
        if (autoTab()) refreshPastAutoRuns();
        await loadList();
        // 열어 둔 클립의 오토라벨도 바뀌었을 수 있다(추론이 끝나 자동으로 들어옴).
        if (NL.cur && !NL.dirty) await openClip(NL.cur.uuid, { force: true, quiet: true });
      }
    }
    if (j.assign_ver !== undefined && j.assign_ver !== NL.asgVer) {
      // 분배가 바뀌었다 - 할당 표시가 달라지므로 목록을 새로 받는다.
      await loadAssign();
      await loadList();
    }
    const ch = new Map((j.changed || []).map(r => [r.uuid, r]));
    NL.rows = NL.rows.map(r => {
      const c = ch.get(r.uuid);
      const n = c ? { ...r, ...c, idx: r.idx } : { ...r };
      n.claimed_by = NL.claims[r.uuid] || null;
      return n;
    });
    // 입력 중에 표를 다시 그리면 스크롤/포커스가 흔들릴 수 있어, 바뀐 게 있을 때만.
    if (rowsSig() !== NL._sig) renderRows();
    NL.seq = j.seq;
    if (NL.cur && ch.has(NL.cur.uuid)) {
      const r = ch.get(NL.cur.uuid);
      if (r.rev !== NL.cur.rev) {
        if (!NL.dirty) await openClip(NL.cur.uuid, { force: true, quiet: true });
        else banner(`${r.updated_by || '다른 사용자'} 님이 방금 이 클립을 수정했습니다 (rev ${r.rev}).`,
          () => { NL.dirty = false; openClip(NL.cur.uuid, { force: true }); });
      }
    }
    if (NL.cur && $('#nl-head')) {
      const other = NL.claims[NL.cur.uuid];
      const was = NL._other;
      NL._other = other && other !== NL.me.user ? other : null;
      if (NL._other !== was) renderHead();
    }
  } catch (e) { /* 일시적인 네트워크 오류는 다음 주기에 */ }
  finally { polling = false; }
}
setInterval(poll, 1000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });

/* ---------- 분배 ----------
   관리자가 청크(약 100클립 그룹) 단위로 라벨러에게 나눠 준다. 같은 라벨러에게
   다시 분배하면 그 라벨러의 할당 전체가 새 청크로 바뀐다(추가가 아님). 라벨러의
   [다음 미라벨]은 자기 할당분 안에서만 움직인다. 할당은 강제가 아니다 -
   남의 클립도 열어 고칠 수 있고(재수정), 경고만 보인다. */
async function loadAssign() {
  try {
    NL.asg = await nlapi('assignments?ds=' + encodeURIComponent(NL.ds));
  } catch (e) { NL.asg = null; return; }
  NL.asgVer = NL.asg.assign_ver;
  const sel = $('#nl-assignee'), keep = sel.value;
  const name = Object.fromEntries(NL.asg.users.map(u => [u.user, u.name]));
  const others = Object.keys(NL.asg.by_user).sort();
  opts(sel, [['', '전체'], ['@me', '내 할당'], ['@none', '미할당'],
    ...others.map(u => [u, `${name[u] || u} (${u})`])]);
  sel.value = [...sel.options].some(o => o.value === keep) ? keep : '';
  if ($('#nl-asg-body')) renderAssignModal();
}

function asgPct(d, t) { return t ? Math.round(d / t * 1000) / 10 : 0; }
function renderAssignModal() {
  const A = NL.asg, admin = NL.me.admin;
  if (!A) return;
  const name = Object.fromEntries(A.users.map(u => [u.user, u.name]));
  const n = x => Number(x || 0).toLocaleString();
  const rows = Object.entries(A.by_user).sort((a, b) => a[0].localeCompare(b[0])).map(([u, s]) => `
    <tr><td><b>${esc(name[u] || u)}</b> <span class="muted mono">${esc(u)}</span></td>
      <td class="num">${n(s.n_chunks)}</td><td class="num">${n(s.clips)}</td>
      <td class="num">${n(s.labeled)}</td>
      <td style="min-width:90px"><div class="nl-bar"><i style="width:${asgPct(s.labeled, s.clips)}%"></i></div>
        <span class="muted" style="font-size:11px">${asgPct(s.labeled, s.clips)}%</span></td>
      <td class="mono" style="font-size:11px;max-width:260px;overflow-wrap:anywhere">${esc(s.chunks)}</td>
      ${admin ? `<td style="white-space:nowrap"><button class="pill" data-asg-edit="${esc(u)}">수정</button>
        <button class="pill danger" data-asg-del="${esc(u)}">해제</button></td>` : ''}</tr>`).join('');
  const labelers = A.users;
  const form = !admin ? '' : `
    <h3 style="margin-top:16px">청크 범위로 할당</h3>
    <p class="muted" style="margin:2px 0">대상 라벨러의 할당을 입력한 청크로 <b>바꿉니다</b> - 기존에 받은 청크 중
      입력에 없는 것은 해제됩니다. 청크를 더 얹어 주려면 기존 범위까지 함께 적으세요(표의 [수정]이 채워 줍니다).</p>
    <div class="nl-asg-form">
      <label>청크 (예: 0-9, 15, 20-29)<input type="text" id="nl-as-chunks" size="22"></label>
      <label>대상<select id="nl-as-user">
        ${labelers.map(u => `<option value="${esc(u.user)}">${esc(u.name)} (${esc(u.user)})</option>`).join('')}
        <option value="">(할당 해제)</option></select></label>
      <button class="primary" id="nl-as-go">적용</button>
    </div>
    <h3 style="margin-top:16px">자동 분배</h3>
    <p class="muted" style="margin:2px 0">선택한 라벨러의 할당을 각각 새 청크 N개로 <b>바꿉니다</b>. 미라벨 클립이 남은
      청크 중 미할당이거나 선택한 라벨러가 갖고 있던 것을 앞 번호부터 차례로 나눠 줍니다.</p>
    <div class="nl-asg-users">${labelers.map(u => `<label class="chk"><input type="checkbox"
      data-au="${esc(u.user)}" ${u.admin ? '' : 'checked'}> ${esc(u.name)} <span class="muted">${esc(u.user)}</span></label>`).join('')}</div>
    <div class="nl-asg-form">
      <label>1인당 청크 수<input type="number" id="nl-au-n" min="1" value="10" style="width:80px"></label>
      <span class="muted" id="nl-au-hint" style="align-self:center"></span>
      <button class="primary" id="nl-au-go">분배</button>
    </div>`;
  const log = (A.log || []).map(e => `<li><span class="muted">${fmtTs(e.ts, 1)}</span> ${esc(e.by)} →
    ${e.user ? `<b>${esc(e.user)}</b> ${e.replace ? '할당 변경' : '할당'}` : '할당 해제'}${e.mode === 'auto' ? ' (자동)' : ''}:
    <span class="mono">${esc(e.chunks || '없음')}</span> (${e.n}청크)${e.removed ? ` · 해제 <span class="mono">${esc(e.removed)}</span>` : ''}${e.replaced ? ` <span style="color:var(--warn)">(기존 할당: ${
      Object.entries(e.replaced).map(([u, k]) => `${esc(u)} ${k}청크`).join(', ')})</span>` : ''}</li>`).join('');
  $('#nl-asg-body').innerHTML = `
    <p class="muted" style="margin:0 0 8px">청크 ${n(A.n_chunks)}개 · 클립 ${n(A.clips)}개 (청크당 평균 ${Math.round(A.clips / Math.max(1, A.n_chunks))}개) ·
      미할당 청크 ${n(A.unassigned.n_chunks)}개 / 클립 ${n(A.unassigned.clips)}개</p>
    <div class="scroll" style="max-height:300px"><table>
      <thead><tr><th>라벨러</th><th class="num">청크</th><th class="num">클립</th><th class="num">완료</th><th>진행</th><th>청크 범위</th>${admin ? '<th></th>' : ''}</tr></thead>
      <tbody>${rows || `<tr><td colspan="${admin ? 7 : 6}" class="muted">아직 분배된 청크가 없습니다.</td></tr>`}</tbody></table></div>
    ${form}
    <h3 style="margin-top:16px">분배 기록</h3>
    <ul class="muted" style="font-size:12px;max-height:160px;overflow:auto;padding-left:18px;margin:4px 0">${log || '<li>없음</li>'}</ul>`;
  if (!admin) return;
  const auHint = () => {
    const k = $$('[data-au]').filter(x => x.checked).length, per = +$('#nl-au-n').value || 0;
    $('#nl-au-hint').textContent = `${k}명 × ${per}청크 = ${k * per}청크 (약 ${Math.round(k * per * A.clips / Math.max(1, A.n_chunks)).toLocaleString()}클립)`;
  };
  $$('[data-asg-edit]').forEach(btn => btn.onclick = () => {
    const u = btn.dataset.asgEdit;
    $('#nl-as-user').value = u;
    $('#nl-as-chunks').value = A.by_user[u].chunks;
    $('#nl-as-chunks').focus();
    toast(`${u} 의 현재 범위를 채웠습니다. 고친 뒤 [적용]을 누르세요`, 3500);
  });
  $$('[data-asg-del]').forEach(btn => btn.onclick = async () => {
    const u = btn.dataset.asgDel, s = A.by_user[u];
    if (!confirm(`${u} 의 할당(${s.n_chunks}청크: ${s.chunks})을 모두 해제할까요?\n이미 한 라벨은 그대로 남습니다.`)) return;
    try {
      const j = await nlapi('assign', { ds: NL.ds, chunks: s.chunks, user: '' });
      toast(`${u}: ${j.removed}개 청크를 해제했습니다`);
      await loadAssign(); loadList();
    } catch (e) { toast(e.message, 6000); }
  });
  $$('[data-au]').forEach(x => x.onchange = auHint);
  $('#nl-au-n').oninput = auHint; auHint();
  $('#nl-as-go').onclick = async () => {
    const body = { ds: NL.ds, chunks: $('#nl-as-chunks').value, user: $('#nl-as-user').value };
    try {
      let j;
      try { j = await nlapi('assign', body); }
      catch (e) {
        // 남에게 할당된 청크가 섞여 있으면 서버가 409 로 알려 준다 - 물어보고 다시 보낸다.
        if (!(e.status === 409 && e.data && e.data.assign_conflict)) throw e;
        const who = Object.entries(e.data.assign_conflict)
          .map(([u, cs]) => `${u}: 청크 ${cs}`).join('\n');
        const ok = await askYesNo('해당 청크들 중 일부는 이미 다른 라벨러에게 할당되었습니다.\n'
          + '중복된 기존 할당을 회수하여 재할당 하시겠습니까?', who);
        if (!ok) return;
        j = await nlapi('assign', { ...body, force: true });
      }
      toast(!j.changed ? '바뀐 것이 없습니다' : body.user
        ? `${body.user}: ${j.n_chunks}청크로 변경 (추가 ${j.added}, 해제 ${j.removed})`
        : `${j.removed}개 청크를 할당 해제했습니다`, 4000);
      await loadAssign(); loadList();
    } catch (e) { toast(e.message, 6000); }
  };
  $('#nl-au-go').onclick = async () => {
    const users = $$('[data-au]').filter(x => x.checked).map(x => x.dataset.au);
    const per = +$('#nl-au-n').value || 0;
    if (!users.length) return toast('라벨러를 고르세요');
    if (!confirm(`${users.join(', ')} 의 할당을 각각 새 ${per}청크로 바꿀까요?\n(기존 할당은 해제됩니다)`)) return;
    try {
      const j = await nlapi('assign_auto', { ds: NL.ds, users, per_user: per });
      const got = Object.entries(j.assigned).map(([u, c]) => `${u}: ${c || '(남은 청크 없음)'}`).join('\n');
      toast('분배했습니다', 3000);
      alert(`분배 결과\n${got}\n\n남은 미할당 청크(미라벨 있음): ${j.left}개`);
      await loadAssign(); loadList();
    } catch (e) { toast(e.message, 6000); }
  };
}
/* 예/아니오 확인 창. confirm() 은 버튼 글자를 바꿀 수 없어 직접 그린다.
   분배 창 위에 겹쳐 띄우므로 #modal 과 따로 body 에 붙인다. */
function askYesNo(msg, detail) {
  return new Promise(resolve => {
    const el = document.createElement('div');
    el.className = 'modal nl-ask';
    el.innerHTML = `<div class="box" role="dialog" aria-modal="true">
      <p style="margin:0 0 10px;line-height:1.6;white-space:pre-wrap">${esc(msg)}</p>
      ${detail ? `<pre class="mono muted" style="margin:0 0 12px;white-space:pre-wrap;font-size:12px">${esc(detail)}</pre>` : ''}
      <div class="row" style="justify-content:flex-end;gap:8px">
        <button class="primary" data-a="1">예</button><button data-a="0">아니오</button></div></div>`;
    const done = v => { document.removeEventListener('keydown', key, true); el.remove(); resolve(v); };
    const key = ev => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); done(false); }
    };
    el.onclick = ev => {
      if (ev.target === el) return done(false);
      const a = ev.target.closest('[data-a]');
      if (a) done(a.dataset.a === '1');
    };
    document.addEventListener('keydown', key, true);
    document.body.appendChild(el);
    el.querySelector('[data-a="1"]').focus();
  });
}

$('#nl-assignbtn').onclick = async () => {
  showModal(`<h2>${NL.me.admin ? '클립 분배' : '분배 현황'}</h2><div id="nl-asg-body">불러오는 중…</div>
    <div class="row" style="margin-top:14px"><button onclick="closeModal()" style="margin-left:auto">닫기</button></div>`);
  await loadAssign();
  renderAssignModal();
};

/* ---------- 계정 ----------
   버튼은 머리줄(이름 옆)에 있어 다른 탭에서도 누를 수 있다. 이 탭이 아직 부팅
   전이면 NL.me 가 없으므로 첫 화면이 받아 둔 로그인 정보를 쓴다. */
$('#nl-acct').onclick = async () => {
  const me = NL.me || (window.EDGE_ACCESS || {}).me;
  if (!me) return;
  let users = '';
  if (me.admin) {
    try {
      const j = await nlapi('users');
      // 행마다 권한 드롭다운 / 이름 변경 / 비밀번호 변경 / 계정 삭제. 자기 계정은 권한과
      // 삭제를 막는다(스스로 관리자를 내려놓거나 지워 잠기는 것을 막는다).
      users = `<h3 style="margin-top:16px">계정 목록</h3>
        <table id="nl-a-list"><thead><tr><th>아이디</th><th>이름</th><th>권한</th><th></th></tr></thead><tbody>
        ${j.users.map(u => {
          const mine = u.user === me.user;
          return `<tr data-user="${esc(u.user)}" data-name="${esc(u.name)}">
          <td class="mono">${esc(u.user)}</td><td>${esc(u.name)}</td>
          <td><select class="nl-a-role" ${mine ? 'disabled title="자기 계정의 권한은 바꿀 수 없습니다"' : ''}>
            <option value="0" ${u.admin ? '' : 'selected'}>라벨러</option>
            <option value="1" ${u.admin ? 'selected' : ''}>관리자</option></select></td>
          <td style="white-space:nowrap"><button class="nl-a-rename">이름 변경</button>
            <button class="nl-a-pw">비밀번호 변경</button>
            <button class="danger nl-a-del" style="margin-left:18px" ${mine ? 'disabled title="자기 계정은 삭제할 수 없습니다"' : ''}>계정 삭제</button></td></tr>`;
        }).join('')}</tbody></table>
        <h3 style="margin-top:16px">계정 추가</h3>
        <div class="row">
          <label>아이디<input type="text" id="nl-a-user" size="12"></label>
          <label>이름<input type="text" id="nl-a-name" size="10"></label>
          <label>비밀번호<input type="password" id="nl-a-pw" size="12"></label>
          <button class="primary" id="nl-a-go">추가</button>
        </div>
        <p class="muted" style="margin:6px 0 0">새 계정은 라벨러로 만들어집니다. 권한은 위 목록에서 바꿉니다.</p>`;
    } catch (e) { users = `<p class="muted">${esc(e.message)}</p>`; }
  }
  showModal(`<h2>계정 - ${esc(me.name)} (${esc(me.user)})</h2>
    <h3>비밀번호 변경</h3>
    <div class="row">
      <label>현재 비밀번호<input type="password" id="nl-p-old"></label>
      <label>새 비밀번호<input type="password" id="nl-p-new"></label>
      <label>새 비밀번호 확인<input type="password" id="nl-p-new2"></label>
      <button class="primary" id="nl-p-go">변경</button>
    </div>
    ${users}
    <div class="row" style="margin-top:14px"><button onclick="closeModal()" style="margin-left:auto">닫기</button></div>`);
  $('#nl-p-go').onclick = async () => {
    if ($('#nl-p-new').value !== $('#nl-p-new2').value) return toast('새 비밀번호가 서로 다릅니다');
    try {
      await nlapi('passwd', { old: $('#nl-p-old').value, new: $('#nl-p-new').value });
      toast('비밀번호를 바꿨습니다'); closeModal();
    } catch (e) { toast(e.message); }
  };
  if ($('#nl-a-go')) $('#nl-a-go').onclick = async () => {
    try {
      await nlapi('useradd', { user: $('#nl-a-user').value.trim(), name: $('#nl-a-name').value.trim(),
        password: $('#nl-a-pw').value });
      toast('계정을 추가했습니다'); closeModal(); $('#nl-acct').click();
    } catch (e) { toast(e.message); }
  };
  const list = $('#nl-a-list');
  if (list) {
    list.onchange = async ev => {
      const sel = ev.target.closest('.nl-a-role');
      if (!sel) return;
      const tr = sel.closest('tr'), admin = sel.value === '1';
      try {
        await nlapi('userrole', { user: tr.dataset.user, admin });
        toast(`${tr.dataset.user}: ${admin ? '관리자' : '라벨러'}로 바꿨습니다`);
      } catch (e) { sel.value = admin ? '0' : '1'; toast(e.message); }
    };
    list.onclick = async ev => {
      const btn = ev.target.closest('button');
      if (!btn || btn.disabled) return;
      const tr = btn.closest('tr'), who = `${tr.dataset.name} (${tr.dataset.user})`;
      if (btn.classList.contains('nl-a-rename')) {
        const name = await askNewName(who, tr.dataset.name);
        if (name == null) return;
        try {
          await nlapi('username', { user: tr.dataset.user, name });
          toast(`${tr.dataset.user}: 이름을 ${name}(으)로 바꿨습니다`);
          closeModal(); $('#nl-acct').click();
        } catch (e) { toast(e.message); }
      } else if (btn.classList.contains('nl-a-pw')) {
        const pw = await askNewPassword(who);
        if (pw == null) return;
        try {
          await nlapi('userpw', { user: tr.dataset.user, password: pw });
          toast(`${tr.dataset.user}: 비밀번호를 변경했습니다`);
        } catch (e) { toast(e.message); }
      } else if (btn.classList.contains('nl-a-del')) {
        if (!await askYesNo('이 계정을 정말 삭제하시겠습니까?',
          `${who}\n로그인할 수 없게 되고 계정 목록에서 빠집니다.\n`
          + '이 계정이 저장한 라벨은 라벨러 표시(아이디·이름)와 함께 그대로 남습니다.\n'
          + '같은 아이디는 다시 만들 수 없습니다.')) return;
        try {
          await nlapi('userdel', { user: tr.dataset.user });
          toast(`${tr.dataset.user}: 계정을 삭제했습니다`); closeModal(); $('#nl-acct').click();
        } catch (e) { toast(e.message); }
      }
    };
  }
};

// 이름 변경 창. 새 이름을 돌려준다. 취소하거나 그대로면 null.
function askNewName(who, cur) {
  return new Promise(resolve => {
    const el = document.createElement('div');
    el.className = 'modal nl-ask';
    el.innerHTML = `<div class="box" role="dialog" aria-modal="true">
      <p style="margin:0 0 10px;line-height:1.6">${esc(who)} 의 이름을 변경합니다.</p>
      <label>새 이름<input type="text" data-f="a" maxlength="32"></label>
      <p class="muted" data-f="msg" style="margin:6px 0 0;min-height:1.2em"></p>
      <div class="row" style="justify-content:flex-end;gap:8px">
        <button class="primary" data-a="1">변경</button><button data-a="0">취소</button></div></div>`;
    const inp = el.querySelector('[data-f="a"]'), msg = el.querySelector('[data-f="msg"]');
    inp.value = cur || '';
    const done = v => { document.removeEventListener('keydown', key, true); el.remove(); resolve(v); };
    const ok = () => {
      const v = inp.value.trim();
      if (!v) { msg.textContent = '이름을 입력하세요'; return; }
      done(v === cur ? null : v);
    };
    const key = ev => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); done(null); }
      else if (ev.key === 'Enter') { ev.preventDefault(); ev.stopPropagation(); ok(); }
    };
    el.onclick = ev => {
      if (ev.target === el) return done(null);
      const a = ev.target.closest('[data-a]');
      if (a) a.dataset.a === '1' ? ok() : done(null);
    };
    document.addEventListener('keydown', key, true);
    document.body.appendChild(el);
    inp.focus(); inp.select();
  });
}

// 비밀번호 변경 창. 새 비밀번호(확인 포함)를 받아 돌려준다. 취소하면 null.
function askNewPassword(who) {
  return new Promise(resolve => {
    const el = document.createElement('div');
    el.className = 'modal nl-ask';
    el.innerHTML = `<div class="box" role="dialog" aria-modal="true">
      <p style="margin:0 0 10px;line-height:1.6">${esc(who)} 의 비밀번호를 변경합니다.</p>
      <div class="row" style="flex-direction:column;align-items:stretch;gap:6px">
        <label>새 비밀번호<input type="password" data-f="a"></label>
        <label>새 비밀번호 확인<input type="password" data-f="b"></label></div>
      <p class="muted" data-f="msg" style="margin:6px 0 0;min-height:1.2em"></p>
      <div class="row" style="justify-content:flex-end;gap:8px">
        <button class="primary" data-a="1">변경</button><button data-a="0">취소</button></div></div>`;
    const f = k => el.querySelector(`[data-f="${k}"]`);
    const done = v => { document.removeEventListener('keydown', key, true); el.remove(); resolve(v); };
    const ok = () => {
      const a = f('a').value;
      if (a.length < 4) { f('msg').textContent = '비밀번호는 4자 이상이어야 합니다'; return; }
      if (a !== f('b').value) { f('msg').textContent = '두 비밀번호가 서로 다릅니다'; return; }
      done(a);
    };
    const key = ev => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); done(null); }
      else if (ev.key === 'Enter') { ev.preventDefault(); ev.stopPropagation(); ok(); }
    };
    el.onclick = ev => {
      if (ev.target === el) return done(null);
      const a = ev.target.closest('[data-a]');
      if (a) a.dataset.a === '1' ? ok() : done(null);
    };
    document.addEventListener('keydown', key, true);
    document.body.appendChild(el);
    f('a').focus();
  });
}

/* ---------- 오토라벨 검수 ----------
   상태 필터가 '오토라벨(미검수)'면 [다음]과 [저장 후 다음]이 미검수 오토라벨 클립으로
   간다. 클립의 모델 답(근거 문장, 변환하며 생긴 알림)은 영상 아래 상자에 보인다. */
const reviewMode = () => $('#nl-status').value === 'auto';
const nextWord = () => reviewMode() ? '미검수' : '미라벨';
function syncNextWord() {
  $$('.nl-nextw').forEach(e => { e.textContent = nextWord(); });
  const b = $('#nl-nextu');
  if (b) b.textContent = `다음 ${nextWord()}${NL.myTotal ? '(내 할당)' : ''}${egoOnly() ? '(ego)' : ''} ▶▶`;
  const b0 = $('#nl-next0');
  if (b0) b0.textContent = `다음 ${nextWord()} 클립 열기`;
}
$('#nl-status').addEventListener('change', syncNextWord);
function renderAuto() {
  const el = $('#nl-auto'), a = NL.cur && NL.cur.auto;
  if (!el) return;
  if (!a) { el.innerHTML = ''; return; }
  const I = a.info || {}, pending = !NL.cur.row.labeled;
  const line = (k, v) => v ? `<div><span class="muted">${k}</span> ${esc(v)}</div>` : '';
  const wr = Object.entries(I.weather_reason || {}).filter(([, v]) => v)
    .map(([k, v]) => `<li><b>${esc(AXIS_KO[k] || k)}</b> ${esc(v)}</li>`).join('');
  el.innerHTML = `<details class="nl-autobox" ${pending ? 'open' : ''}>
    <summary><span class="st au">오토라벨</span> ${pending ? '<b>검수 전</b> - 고치거나 그대로 저장하면 확정됩니다'
      : '이 클립의 모델 답 (검수 완료)'} <span class="muted mono">${esc(a.run)} · ${esc(a.model || '')}</span></summary>
    ${(a.notes || []).length ? `<div class="nl-warn">${a.notes.map(esc).join('<br>')}</div>` : ''}
    <div class="nl-autoinfo">
      ${line('판정', `${I.verdict || ''}${I.classes ? ' · ' + I.classes.split('|').join(', ') : ''}`)}
      ${line('특이 요소', I.unusual_elements)}
      ${line('점수 근거', I.score_reason)}
      ${line('장면', I.observation)}
      ${line('자차', I.ego_behavior)}
      ${wr ? `<div><span class="muted">날씨 근거</span><ul>${wr}</ul></div>` : ''}
      <div class="muted" style="font-size:11px">비/눈/안개와 note 는 모델이 내지 않아 비어 있습니다.
        모델 값과 다르게 고친 칸은 모델이 고른 버튼에 보라색 밑줄이 남습니다.</div>
    </div></details>`;
}

/* ---------- 단축키 ---------- */
document.addEventListener('keydown', ev => {
  if (!tabOn() || !NL.cur || $('#modal').innerHTML) return;
  const mod = ev.ctrlKey || ev.metaKey;
  if (mod && (ev.key === 's' || ev.key === 'S')) { ev.preventDefault(); if (!viewAuto) save(false); return; }
  if (mod && ev.key === 'Enter') { ev.preventDefault(); if (!viewAuto) save(true); return; }
  const t = ev.target.tagName;
  if (['INPUT', 'TEXTAREA', 'SELECT', 'VIDEO', 'BUTTON'].includes(t) && ev.key === ' ') return;
  if (['INPUT', 'TEXTAREA', 'SELECT', 'VIDEO'].includes(t)) return;
  const v = $('#nl-video');
  if (!v) return;
  if (ev.key === ' ') { ev.preventDefault(); v.paused ? v.play() : v.pause(); }
});

/* ←/→ 한 프레임 이동. 재생 중이면 멈추고 옮긴다 - 재생을 이어 가면 한 프레임
   (30fps 면 33ms)은 눈에 보이지 않는다. 영상을 눌러 포커스가 <video> 에 있으면
   브라우저 기본 동작(5초 이동)이 먼저 먹으므로 캡처 단계에서 가로챈다.
   프레임 경계에 정확히 맞추면 반올림 때문에 앞 프레임이 보일 수 있어 프레임
   한가운데((i+0.5)/fps)로 옮긴다. 키를 누르고 있으면 아직 이동 중인 목표
   프레임에서 이어 센다. */
function stepFrame(v, dir) {
  const d = NL.datasets.find(x => x.id === NL.ds) || {};
  const fps = d.fps > 0 ? d.fps : 30;
  if (!v.paused) v.pause();
  const last = Math.max(0, Math.ceil((v.duration || 0) * fps) - 1);
  const cur = v.seeking && v._fi != null ? v._fi : Math.floor(v.currentTime * fps + 1e-6);
  const i = Math.min(last, Math.max(0, cur + dir));
  v._fi = i;
  v.currentTime = (i + 0.5) / fps;
}
document.addEventListener('keydown', ev => {
  if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
  if (!tabOn() || !NL.cur || $('#modal').innerHTML) return;
  if (ev.ctrlKey || ev.metaKey || ev.altKey || ev.shiftKey) return;
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(ev.target.tagName)) return;
  const v = $('#nl-video');
  if (!v || !v.duration) return;
  ev.preventDefault(); ev.stopPropagation();
  stepFrame(v, ev.key === 'ArrowLeft' ? -1 : 1);
}, true);

/* ---------- 블록 폭 끌기 (VS Code 의 칸 경계처럼) ----------
   칸 경계마다 보이지 않는 막대를 깔고, 끌면 그 옆 블록의 폭을 바꾼다. 영상 칸은
   남는 폭을 차지하므로 영상 왼쪽 경계는 왼쪽 블록을, 오른쪽 경계들은 경계 오른쪽
   블록을 바꿔야 막대가 마우스를 따라간다. 폭은 사람마다 다르므로 이 브라우저에만
   기억하고, 막대를 두 번 누르면 기본 폭으로 돌아간다. 화면이 좁아 칸 수가 바뀌어도
   (평가 기준 On/Off, 2칸/1칸 배치) 같은 이름의 폭을 그대로 쓴다. */
const LS_W = 'edgegui.nl.w.', W_MIN = 200, VIDEO_MIN = 360;
function initSashes() {
  const grid = $('.nl-grid');
  const setW = (name, px) => grid.style.setProperty(`--nl-w-${name}`,
    px == null ? null : `minmax(${Math.min(160, px)}px, ${px}px)`);
  ['list', 'rub', 'form'].forEach(n => {
    const v = parseFloat(lsGet(LS_W + n));
    if (v > 0) setW(n, v);
  });
  const cols = () => {
    const t = getComputedStyle(grid).gridTemplateColumns;
    return t === 'none' ? [] : t.split(' ').map(parseFloat).filter(x => !isNaN(x));
  };
  // 칸 수 -> 각 칸의 폭 이름. 영상(1번 칸)은 이름이 없다.
  const NAMES = { 2: ['list', null], 3: ['list', null, 'form'], 4: ['list', null, 'rub', 'form'] };
  let sashes = [], drag = null;
  function layout() {
    if (drag) return;
    const w = cols(), names = NAMES[w.length], gap = parseFloat(getComputedStyle(grid).columnGap) || 0;
    const want = names && grid.offsetWidth ? w.length - 1 : 0;
    while (sashes.length > want) sashes.pop().remove();
    while (sashes.length < want) {
      const el = document.createElement('div');
      el.className = 'nl-sash';
      el.title = '끌어서 폭 조절 · 두 번 누르면 기본 폭';
      el.addEventListener('pointerdown', down);
      el.addEventListener('dblclick', reset);
      grid.appendChild(el);
      sashes.push(el);
    }
    let x = 0;
    sashes.forEach((el, i) => {
      x += w[i] + (i ? gap : 0);
      el.style.left = `${x + gap / 2}px`;
      el.dataset.i = i;
      el.dataset.name = names[i === 0 ? 0 : i + 1];
    });
  }
  function down(ev) {
    if (ev.button !== 0) return;
    ev.preventDefault();
    const el = ev.currentTarget, i = +el.dataset.i, w = cols();
    const col = i === 0 ? 0 : i + 1;
    drag = { el, name: el.dataset.name, x0: ev.clientX, w0: w[col], dir: i === 0 ? 1 : -1,
      max: w[col] + Math.max(0, w[1] - VIDEO_MIN) };
    el.setPointerCapture(ev.pointerId);
    el.classList.add('drag');
    document.body.classList.add('nl-resizing');
    el.onpointermove = e => {
      const px = Math.round(Math.max(Math.min(W_MIN, drag.w0),
        Math.min(drag.max, drag.w0 + drag.dir * (e.clientX - drag.x0))));
      drag.px = px;
      setW(drag.name, px);
      // 끄는 동안에도 막대가 칸 경계를 따라가게 한다.
      const d = drag; drag = null; layout(); drag = d;
    };
    el.onpointerup = el.onpointercancel = () => {
      el.onpointermove = el.onpointerup = el.onpointercancel = null;
      el.classList.remove('drag');
      document.body.classList.remove('nl-resizing');
      if (drag.px) lsSet(LS_W + drag.name, String(drag.px));
      drag = null;
      layout();
    };
  }
  function reset(ev) {
    const name = ev.currentTarget.dataset.name;
    setW(name, null);
    try { localStorage.removeItem(LS_W + name); } catch (e) {}
    layout();
  }
  // 창 크기, 평가 기준 On/Off, 탭 전환 모두 칸 폭을 바꾸므로 블록들의 크기를 본다.
  const ro = new ResizeObserver(() => layout());
  ro.observe(grid);
  [...grid.children].forEach(c => { if (!c.classList.contains('nl-sash')) ro.observe(c); });
  layout();
}
initSashes();

function initListHeight() {
  const header = $('header'), panel = $('.nl-listp'), list = $('.nl-scroll');
  let scheduled = false;
  function fit() {
    scheduled = false;
    if (!panel.offsetWidth) return;
    const box = panel.getBoundingClientRect();
    const visibleTop = Math.max(box.top, header.getBoundingClientRect().bottom + 12);
    const listChrome = box.height - list.getBoundingClientRect().height;
    const height = Math.max(0, Math.floor(document.documentElement.clientHeight - visibleTop - listChrome - 12));
    const next = `${height}px`;
    if (list.style.getPropertyValue('--nl-list-height') !== next) {
      list.style.setProperty('--nl-list-height', next);
    }
  }
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(fit);
  }
  // 탭 줄이나 필터 줄이 줄바꿈되거나, 목록 위의 패널이 열리면 다시 계산한다.
  const observer = new ResizeObserver(schedule);
  for (const el of [header, $('main'), panel, ...panel.querySelectorAll('.row')]) {
    observer.observe(el);
  }
  window.addEventListener('resize', schedule);
  window.addEventListener('scroll', schedule, { passive: true });
  schedule();
}
initListHeight();

/* ---------- 목록 uuid 칸 폭 ----------
   머리줄 uuid 칸의 오른쪽 끝을 끌면 칸이 넓어지며 … 로 줄였던 uuid 가 더 보인다.
   전체 uuid 보다 넓게는 늘지 않는다. 두 번 누르면 전체 uuid 와 기본 폭(앞 8자)을
   오간다. 블록 폭처럼 이 브라우저에만 기억한다. */
const LS_UW = 'edgegui.nl.uw';
function initUuidCol() {
  const tbl = $('#nl-tbl'), h = tbl && tbl.querySelector('.nl-colsash');
  if (!h) return;
  const set = px => tbl.style.setProperty('--nl-uw', px == null ? null : `${px}px`);
  const span = () => $('#nl-rows .nl-uid');
  const full = s => Math.ceil(s.scrollWidth) + 1;   // … 없이 다 보이는 폭
  const v = parseFloat(lsGet(LS_UW));
  if (v > 0) set(v);
  h.addEventListener('pointerdown', ev => {
    const s = span();
    if (ev.button !== 0 || !s) return;
    ev.preventDefault();
    const x0 = ev.clientX, w0 = s.getBoundingClientRect().width, max = full(s);
    let px = null;
    h.setPointerCapture(ev.pointerId);
    h.classList.add('drag');
    document.body.classList.add('nl-resizing');
    h.onpointermove = e => {
      px = Math.round(Math.max(24, Math.min(max, w0 + e.clientX - x0)));
      set(px);
    };
    h.onpointerup = h.onpointercancel = () => {
      h.onpointermove = h.onpointerup = h.onpointercancel = null;
      h.classList.remove('drag');
      document.body.classList.remove('nl-resizing');
      if (px) lsSet(LS_UW, String(px));
    };
  });
  h.addEventListener('dblclick', () => {
    const s = span();
    if (!s) return;
    if (s.getBoundingClientRect().width + 1 < full(s)) {
      const px = full(s);
      set(px); lsSet(LS_UW, String(px));
    } else {
      set(null);
      try { localStorage.removeItem(LS_UW); } catch (e) {}
    }
  });
}
initUuidCol();

/* 데이터셋 종류에 맞춰 화면을 고친다. 로컬은 청크가 없어 분배를 쓰지 않는다. */
function applyKind(kind) {
  NL.mode = kind;
  const local = kind === 'local';
  $('#nl-assignbtn').classList.toggle('hide', local);
  $('#nl-assignee').closest('label').classList.toggle('hide', local);
  if (local) $('#nl-assignee').value = '';
}
/* 데이터셋 목록을 만들고 마지막으로 보던 것(없으면 첫 NAS 데이터셋)을 연다.
   사내망 라벨러는 예전처럼 NAS 데이터셋만 다룬다(로컬 샘플은 관리자 화면에만). */
async function enterLabeling() {
  const A = window.EDGE_ACCESS;
  const list = NL.datasets.filter(d => !(A && !A.full) || (d.kind || 'nas') === 'nas');
  const groups = [['NAS 원본', list.filter(d => (d.kind || 'nas') === 'nas')],
                  ['로컬 샘플 (pav_sample)', list.filter(d => d.kind === 'local')]];
  $('#nl-ds').innerHTML = groups.filter(([, xs]) => xs.length).map(([g, xs]) =>
    `<optgroup label="${esc(g)}">${xs.map(d =>
      `<option value="${esc(d.id)}">${esc(d.name)}</option>`).join('')}</optgroup>`).join('');
  if (!list.length) {
    $('#nl-path').textContent = '라벨링할 데이터셋이 없습니다';
    return;
  }
  const saved = lsGet(LS_DS);
  if (saved && list.some(d => d.id === saved)) $('#nl-ds').value = saved;
  await selectDataset($('#nl-ds').value);
}
/* 탭이 처음 보일 때 시작한다(새로고침으로 이 탭이 복원된 경우 포함). */
const startIfShown = () => {
  if (!tabOn()) return;
  syncView();
  if (!NL.inited) init();
};
{
  $$('nav button').filter(x => LABEL_TABS.includes(x.dataset.tab))
    .forEach(b => b.addEventListener('click', startIfShown));
}
/* 다른 탭에서 클립 하나를 [휴먼 레이블]로 연다([씬 검색]의 "이 클립 라벨 편집").
   id 는 데이터셋 id(nas_labels/<id>). */
window.nlOpen = async (id, uuid) => {
  if (typeof showTab === 'function') showTab(LABEL_TAB);
  for (let i = 0; i < 100 && !(NL.me && NL.schema && NL.ds && !NL.booting); i++) {
    startIfShown();
    await new Promise(r => setTimeout(r, 100));
  }
  if (!NL.me) return;
  if (!NL.datasets.some(d => d.id === id)) return toast(`[휴먼 레이블]에서 다룰 수 없는 데이터셋입니다: ${id}`, 5000);
  if (NL.ds !== id) {
    if (!confirmLeave()) return;
    $('#nl-ds').value = id;
    await selectDataset(id);
  }
  await openClip(uuid, { force: true });
};
setTimeout(startIfShown, 0);
setInterval(startIfShown, 1000);
})();
