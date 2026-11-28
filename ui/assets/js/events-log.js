/* Events & Logs page: toolbar (search, severity, source, start time) and the live events table.

   Data: GET /api/events?since=<last id>  (server/events/events.py)
   Every second the page asks only for events newer than the last one it has, keeps
   them here, and filters them in the browser, so changing a filter is instant.

   Start time: POST /api/events/start {"start": "YYYY-MM-DDTHH:MM:SS"} (UTC). The server
   reads every source again from COSMOS from that time; this page then starts over.

   The toolbar and table live in one element that this file owns and puts into
   #events-log. If the page re-renders, it is put back, so typing in the search box
   and the open menus are never interrupted.
*/
(function () {
  const POLL_MS = 1000;            // How often new events are requested
  const MAX_EVENTS = 20000;        // Events kept in the browser (oldest dropped)
  const PAGE_SIZE = 500;           // Rows per page (page 1 = newest)
  const API_HEADERS = { 'X-COS3': '1' };   // Required by the server for every /api/ call

  const SEVERITIES = [
    { key: 'debug', label: 'DEBUG', ico: 'i i-info', style: 'border-style:dotted;opacity:.75;' },
    { key: 'info', label: 'INFO', ico: 'i i-info', style: 'border-style:dashed;' },
    { key: 'warning', label: 'WARNING', ico: 'i i-warn', style: '' },
    { key: 'error', label: 'ERROR', ico: 'i i-error', style: 'background:var(--accent);color:var(--on-accent);' },
    { key: 'critical', label: 'CRITICAL', ico: 'i i-error', style: 'background:var(--accent);color:var(--on-accent);outline:2px solid var(--accent);outline-offset:1px;' }
  ];
  const SEV = Object.fromEntries(SEVERITIES.map((s) => [s.key, s]));

  const SOURCES = [
    { key: 'flight', label: 'Flight', title: 'Flight software events (cFE EVS)' },
    { key: 'ground', label: 'Ground', title: 'COSMOS log messages' },
    { key: 'limits', label: 'Limits', title: 'Telemetry limits changes' }
  ];
  const SRC = Object.fromEntries(SOURCES.map((s) => [s.key, s]));

  const state = {
    events: [],                   // Sorted by time, oldest first
    since: 0,                     // Last event id received
    generation: null,             // Server's start-time generation; a change = start over
    startTime: '',                // Current start time on the server, "YYYY/MM/DD HH:MM:SS.mmm"
    status: null,                 // Per source: { ok, error } from the server
    fetchError: '',               // The server itself didn't answer
    startError: '',               // Last start time change refused
    search: '',
    source: 'all',
    sevOff: {},                   // Severity key -> true when hidden
    page: 0                       // 0 = newest PAGE_SIZE events, 1 = the next ones...
  };

  let root, tbody, statusLine, countLine, startInput, scroller, pager, pageInfo, prevBtn, nextBtn;

  // --- Helpers ---------------------------------------------------------------

  const esc = (x) => String(x ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function timeOnly(t) {          // "2026/11/27 23:10:00.123" -> "23:10:00.123"
    return t ? String(t).split(' ')[1] || t : '—';
  }

  function dateOnly(t) {          // "2026/11/27 23:10:00.123" -> "2026/11/27"
    return t ? String(t).split(' ')[0] : '—';
  }

  function toInputValue(t) {      // "2026/11/27 23:10:00.123" -> "2026-11-27T23:10:00"
    if (!t) return '';
    const [d, h] = String(t).split(' ');
    return `${d.replaceAll('/', '-')}T${(h || '00:00:00').slice(0, 8)}`;
  }

  function byTime(a, b) {         // Times are UTC "YYYY/MM/DD HH:MM:SS.mmm": text order = time order
    return a.time < b.time ? -1 : a.time > b.time ? 1 : a.id - b.id;
  }

  function resetEvents() {
    state.events = [];
    state.since = 0;
    state.page = 0;
  }

  // --- Building the page -------------------------------------------------------

  function build() {
    root = document.createElement('div');
    root.style.cssText = 'flex:1;min-height:0;display:flex;flex-direction:column;gap:16px';
    root.innerHTML = `
      <div class="box" style="padding:14px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <span class="srch" style="width:260px"><span class="i i-search"></span><input type="search" class="ev-search" placeholder="Search…" aria-label="Search events"></span>
        <div class="row ev-sevs" role="group" aria-label="Severity">
          ${SEVERITIES.map((s) => `<button type="button" class="btn sm on" data-sev="${s.key}" aria-pressed="true"><span class="${s.ico}"></span>${s.label}</button>`).join('')}
        </div>
        <select class="ev-source" aria-label="Source" style="width:140px">
          <option value="all">All sources</option>
          ${SOURCES.map((s) => `<option value="${s.key}">${s.label}</option>`).join('')}
        </select>
        <label style="display:flex;align-items:center;gap:8px;font-size:12px;color:var(--txt-2);white-space:nowrap">
          From (UTC)
          <input type="datetime-local" class="ev-start mono" step="1" aria-label="Show events from (UTC)" style="width:210px">
        </label>
        <div style="flex:1"></div>
        <span class="ev-count" style="font-size:12px;color:var(--txt-2)"></span>
      </div>
      <div class="ev-status" style="display:none;font-size:12px;color:#E5484D;padding:0 2px"></div>
      <section class="box" style="flex:1;min-height:0;display:flex;flex-direction:column;overflow:hidden">
        <div class="ev-scroll" style="flex:1;min-height:0;overflow:auto">
          <!-- separate + spacing 0: each cell draws its own line, so no line is lost
               when the window is resized (collapsed 1 px borders can vanish at odd widths) -->
          <table style="width:100%;border-collapse:separate;border-spacing:0;table-layout:fixed">
            <thead><tr>
              <th style="width:90px" title="cFE event ID (flight events only)">Event ID</th>
              <th style="width:110px">Date (UTC)</th>
              <th style="width:120px">Time (UTC)</th>
              <th style="width:120px">Severity</th>
              <th style="width:230px">Source</th>
              <th>Message</th>
            </tr></thead>
            <tbody class="ev-rows"></tbody>
          </table>
        </div>
        <div class="ev-pager" style="flex:none;display:none;align-items:center;justify-content:flex-end;gap:12px;padding:10px 14px;border-top:1px solid var(--line);font-size:12px;color:var(--txt-2)">
          <span class="ev-page-info"></span>
          <button type="button" class="btn sm ev-prev">‹ Newer</button>
          <button type="button" class="btn sm ev-next">Older ›</button>
        </div>
      </section>`;

    tbody = root.querySelector('.ev-rows');
    statusLine = root.querySelector('.ev-status');
    countLine = root.querySelector('.ev-count');
    startInput = root.querySelector('.ev-start');
    scroller = root.querySelector('.ev-scroll');
    pager = root.querySelector('.ev-pager');
    pageInfo = root.querySelector('.ev-page-info');
    prevBtn = root.querySelector('.ev-prev');
    nextBtn = root.querySelector('.ev-next');

    // Any filter change goes back to the newest page
    const refilter = () => { state.page = 0; draw(); scroller.scrollTop = 0; };

    root.querySelector('.ev-search').addEventListener('input', (e) => {
      state.search = e.target.value.trim().toLowerCase();
      refilter();
    });
    root.querySelector('.ev-source').addEventListener('change', (e) => {
      state.source = e.target.value;
      refilter();
    });
    root.querySelectorAll('[data-sev]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const key = btn.dataset.sev;
        state.sevOff[key] = !state.sevOff[key];
        btn.classList.toggle('on', !state.sevOff[key]);
        btn.setAttribute('aria-pressed', String(!state.sevOff[key]));
        refilter();
      });
    });
    const goTo = (page) => { state.page = page; draw(); scroller.scrollTop = 0; };
    prevBtn.addEventListener('click', () => goTo(Math.max(0, state.page - 1)));
    nextBtn.addEventListener('click', () => goTo(state.page + 1));
    // "change" fires once the date/time is complete, not on every keystroke
    startInput.addEventListener('change', () => setStart(startInput.value));
  }

  function attach() {
    const slot = document.getElementById('events-log');
    if (slot && root.parentNode !== slot) slot.appendChild(root);
  }

  // --- Drawing -----------------------------------------------------------------

  function visible(e) {
    if (state.sevOff[e.severity]) return false;
    if (state.source !== 'all' && e.source !== state.source) return false;
    if (state.search) {
      const text = `${e.message} ${e.origin} ${e.source} ${e.severity} ${e.event_id ?? ''}`.toLowerCase();
      if (!text.includes(state.search)) return false;
    }
    return true;
  }

  function row(e) {
    const sev = SEV[e.severity] || SEV.info;
    const src = SRC[e.source] || { label: e.source, title: '' };
    return `<tr>
      <td class="mono">${e.event_id != null ? esc(e.event_id) : '—'}</td>
      <td class="mono">${esc(dateOnly(e.time))}</td>
      <td class="mono">${esc(timeOnly(e.time))}</td>
      <td><span class="sev" style="${sev.style}"><span class="${sev.ico}"></span>${sev.label}</span></td>
      <td title="${esc(src.title)}" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
        <span style="font-weight:600">${esc(src.label)}</span>
        <span class="mono" style="font-size:12px;color:var(--txt-2)"> ${esc(e.origin)}</span>
      </td>
      <td style="word-break:break-word">${esc(e.message)}</td>
    </tr>`;
  }

  function draw() {
    const matched = [];
    for (let i = state.events.length - 1; i >= 0; i--) {     // Newest first
      if (visible(state.events[i])) matched.push(state.events[i]);
    }
    const pages = Math.max(1, Math.ceil(matched.length / PAGE_SIZE));
    state.page = Math.min(state.page, pages - 1);
    const first = state.page * PAGE_SIZE;
    const shown = matched.slice(first, first + PAGE_SIZE);

    if (shown.length) {
      tbody.innerHTML = shown.map(row).join('');
    } else {
      const since = state.startTime ? ` since ${esc(state.startTime.slice(0, 19))} UTC` : '';
      const msg = state.events.length ? 'No events match the filters.'
        : state.fetchError ? 'Waiting for the server…' : `No events${since} yet.`;
      tbody.innerHTML = `<tr><td colspan="6" style="color:var(--txt-2);padding:16px 14px">${msg}</td></tr>`;
    }

    countLine.textContent = `${matched.length} of ${state.events.length} events`;

    // Pager: only when there is more than one page
    pager.style.display = pages > 1 ? 'flex' : 'none';
    pageInfo.textContent = shown.length
      ? `Events ${first + 1}–${first + shown.length} of ${matched.length} (newest first) · page ${state.page + 1} of ${pages}`
      : '';
    prevBtn.disabled = state.page === 0;
    nextBtn.disabled = state.page >= pages - 1;

    const problems = [];
    if (state.startError) problems.push(state.startError);
    if (state.fetchError) problems.push(`Could not load events: ${state.fetchError}`);
    else if (state.status) {
      for (const s of SOURCES) {
        const st = state.status[s.key];
        if (st && !st.ok && st.error !== 'Not started') problems.push(`${s.label} source unavailable: ${st.error}`);
      }
    }
    statusLine.style.display = problems.length ? '' : 'none';
    statusLine.textContent = problems.join('   •   ');
  }

  // --- Data --------------------------------------------------------------------

  async function setStart(value) {
    if (!value) return;
    try {
      const res = await fetch('/api/events/start', {
        method: 'POST',
        headers: { ...API_HEADERS, 'Content-Type': 'application/json' },
        body: JSON.stringify({ start: value })
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      state.startError = '';
      state.generation = data.generation;
      state.startTime = data.start_time;
      resetEvents();
    } catch (err) {
      state.startError = `Could not change the start time: ${err.message || err}`;
      startInput.value = toInputValue(state.startTime);     // Back to the time in use
    }
    draw();
  }

  async function poll() {
    try {
      const res = await fetch(`/api/events?since=${state.since}`, { headers: API_HEADERS });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);

      // Start time changed (other tab) or server restarted (ids start over): start over
      if (data.generation !== state.generation || data.last_id < state.since) {
        const first = state.generation === null;
        state.generation = data.generation;
        if (!first || data.last_id < state.since) {
          resetEvents();
          return poll();
        }
      }
      if (data.start_time !== state.startTime) {
        state.startTime = data.start_time;
        if (document.activeElement !== startInput) startInput.value = toInputValue(data.start_time);
      }

      const changed = data.events.length > 0 || state.fetchError
        || JSON.stringify(data.sources) !== JSON.stringify(state.status);
      if (data.events.length) {
        state.events.push(...data.events);
        state.events.sort(byTime);      // History and live events of 3 sources arrive mixed
        if (state.events.length > MAX_EVENTS) state.events.splice(0, state.events.length - MAX_EVENTS);
      }
      state.since = data.last_id;
      state.status = data.sources;
      state.fetchError = '';
      if (changed) draw();
    } catch (err) {
      const msg = err.message || String(err);
      if (msg !== state.fetchError) {
        state.fetchError = msg;
        draw();
      }
    }
  }

  window.EventsLog = {
    init() {
      build();
      attach();
      draw();
      new MutationObserver(attach).observe(document.getElementById('app'), { childList: true, subtree: true });
      poll();
      setInterval(poll, POLL_MS);
    }
  };
})();