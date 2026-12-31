const { createApp, ref, computed, onMounted, onActivated, onDeactivated, onUnmounted, watch, nextTick } = Vue

/* ── Session token ───────────────────────────────────────────────────────── */
// `rkd gui` prints the URL with `?token=...`; kept in the URL (not stripped
// after reading it) so a page refresh or a duplicated tab keeps working.
//
// Mirrored into sessionStorage because the URL is not the only way in: the
// VSCode port notification and its Ports panel both open the bare
// `http://localhost:8070/`, with no query at all. Remembering the last good
// token lets that arrival recover by itself instead of dead-ending. Per tab
// and cleared when the tab closes, which matches how long a token is good
// for -- every `rkd gui` restart invalidates the previous one.
const TOKEN_KEY = 'rkd_token'

function rememberedToken() {
  try {
    return sessionStorage.getItem(TOKEN_KEY) || ''
  } catch (e) {
    return ''
  }
}

function rememberToken(value) {
  try {
    sessionStorage.setItem(TOKEN_KEY, value)
  } catch (e) {
    // Private windows and blocked site data throw here. The token still works
    // for this page load; only the remembering is lost.
  }
}

let TOKEN = new URLSearchParams(location.search).get('token') || ''
if (TOKEN) {
  rememberToken(TOKEN)
} else {
  TOKEN = rememberedToken()
}
const authError = ref(!TOKEN)
const tokenEntry = ref('')

// Sets the pasted token and re-runs the load that failed. No round trip to
// validate it first: every call already reports a 401 by flipping authError,
// so a wrong paste lands back on this same screen.
function useTypedToken(reload) {
  const value = tokenEntry.value.trim()
  if (!value) return
  TOKEN = value
  rememberToken(TOKEN)
  tokenEntry.value = ''
  authError.value = false
  reload()
}

/* ── Router (hash) ───────────────────────────────────────────────────────── */
// The hash never reaches the server and does not mix with `?token=`.
const TABS = ['summary', 'containers', 'modules', 'services', 'instances', 'deploy', 'history', 'share', 'settings']

function parseHash() {
  const parts = location.hash.replace(/^#\/?/, '').split('/')
  try {
    if (parts[0] === 'p' && parts[1]) {
      return { name: 'project', project: decodeURIComponent(parts[1]), tab: TABS.includes(parts[2]) ? parts[2] : 'summary' }
    }
  } catch (e) { /* malformed escape: fall through to home */ }
  if (parts[0] === 'new') return { name: 'new' }
  if (parts[0] === 'help') return { name: 'help' }
  return { name: 'home' }
}
function formatHash(r) {
  if (r.name === 'project') return '#/p/' + encodeURIComponent(r.project) + '/' + (r.tab || 'summary')
  if (r.name === 'new') return '#/new'
  if (r.name === 'help') return '#/help'
  return '#/'
}
function go(r) { location.hash = formatHash(r) }

const route = ref(parseHash())
window.addEventListener('hashchange', () => {
  route.value = parseHash()
  if (typeof dialog !== 'undefined' && dialog.value) { const d = dialog.value; dialog.value = null; d.resolve(false) }
})
const currentProject = computed(() => route.value.project || '')

/* ── API ─────────────────────────────────────────────────────────────────── */
// Endpoints that act on no project; every other path carries the project named by the route.
const GLOBAL_PATHS = ['/workspace', '/version', '/docker/logs', '/ws/logs', '/setup/ssh-keys', '/setup/profiles', '/setup/port', '/help']

function withProject(path, project) {
  if (!project || GLOBAL_PATHS.some(p => path.startsWith(p))) return path
  return path + (path.includes('?') ? '&' : '?') + 'project=' + encodeURIComponent(project)
}

function wsUrl(path, project = currentProject.value) {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws'
  const full = withProject(path, project)
  const sep = full.includes('?') ? '&' : '?'
  return `${proto}://${location.host}${full}${sep}token=${TOKEN}`
}

async function request(method, p, body, project) {
  const init = { method, headers: { 'X-RKD-Token': TOKEN } }
  if (method !== 'GET') {
    init.headers['Content-Type'] = 'application/json'
    init.body = JSON.stringify(body)
  }
  const r = await fetch('/api' + withProject(p, project), init)
  if (r.status === 401) authError.value = true
  return r
}
const api = {
  async get(p, project = currentProject.value) {
    return (await request('GET', p, null, project)).json()
  },
  async post(p, b = {}, project = currentProject.value) {
    return (await request('POST', p, b, project)).json()
  },
  async del(p, project = currentProject.value) {
    return (await request('DELETE', p, null, project)).json()
  },
  async patch(p, b = {}, project = currentProject.value) {
    return (await request('PATCH', p, b, project)).json()
  },
  async probe(p, project = currentProject.value) {
    const r = await request('GET', p, null, project)
    return { status: r.status, data: await r.json() }
  },
}

/* ── i18n ────────────────────────────────────────────────────────────────── */

function readLang() {
  try { return localStorage.getItem('rkd-lang') } catch (e) { return null }
}
function writeLang(value) {
  try { localStorage.setItem('rkd-lang', value) } catch (e) { /* private window, etc. */ }
}
function detectLang() {
  const nav = (navigator.language || '').toLowerCase()
  return nav.startsWith('es') ? 'es' : 'en'
}
const lang = ref(readLang() || detectLang())
document.documentElement.lang = lang.value
watch(lang, (value) => {
  writeLang(value)
  document.documentElement.lang = value
})
function toggleLang() {
  lang.value = lang.value === 'es' ? 'en' : 'es'
}
function t(key, vars) {
  const dict = L[lang.value] || L.en
  const value = dict[key] ?? L.en[key] ?? key
  if (!vars) return value
  return Object.keys(vars).reduce((acc, k) => acc.split('{'+k+'}').join(vars[k]), value)
}

/* ── Module-level reactive state ─────────────────────────────────────────── */
const notifs = ref([])
const dialog = ref(null)
const SCAN_KEY = 'rkd_scan_dirs'
function readScanDirs() {
  try {
    const value = JSON.parse(localStorage.getItem(SCAN_KEY) || '[]')
    return Array.isArray(value) ? value.filter(v => typeof v === 'string' && v) : []
  } catch (e) { return [] }
}
function writeScanDirs(value) {
  try { localStorage.setItem(SCAN_KEY, JSON.stringify(value)) } catch (e) { /* private window, etc. */ }
}
const scanDirs = ref(readScanDirs())
const workspace = ref({ loaded: false, initial_project: '', default_scan: '', home: '' })
const cards = ref([])
const scanning = ref(false)
// Resolves once the folder scans that fill the project registry have finished.
let discovery = Promise.resolve()
let inflight = null

async function loadWorkspace() {
  if (workspace.value.loaded) return workspace.value
  const w = await api.get('/workspace')
  if (!w || w.default_scan === undefined) return workspace.value
  workspace.value = { ...w, loaded: true }
  return workspace.value
}
function addScanDir(path) {
  const current = scanDirs.value.length ? scanDirs.value : effectiveDirs()
  if (current.includes(path)) return
  scanDirs.value = [...current, path]
  writeScanDirs(scanDirs.value)
}
function effectiveDirs() {
  if (scanDirs.value.length) return scanDirs.value
  return workspace.value.default_scan ? [workspace.value.default_scan] : []
}
async function discoverDirs(dirs) {
  const results = await Promise.all(dirs.map(d =>
    api.post('/workspace/discover', { base_dir: d }).catch(() => ({ projects: [], error: d }))))
  const failed = results.filter(r => r.error).map(r => r.base_dir || '')
  if (failed.length) notify(t('scanFolderFailed', { dir: failed.join(', ') }), 'err')
  return results.flatMap(r => r.projects || [])
}
function mergeCards(found) {
  const byPath = new Map(cards.value.map(c => [c.path, c]))
  for (const c of found) byPath.set(c.path, c)
  cards.value = [...byPath.values()].sort((a, b) => a.name.toLowerCase().localeCompare(b.name.toLowerCase()))
}
async function scanAll() {
  scanning.value = true
  try {
    await loadWorkspace()
    cards.value = []
    mergeCards(await discoverDirs(effectiveDirs()))
    const initial = workspace.value.initial_project
    if (initial && !cards.value.some(c => c.path === initial)) {
      const summary = await api.get('/project/summary', initial)
      if (summary && !summary.error && !summary.detail) mergeCards([{ ...summary, path: initial, name: summary.name || initial.split('/').pop(), summary_error: '' }])
    }
  } catch (e) { notify(t('loadFailed') + ': ' + e.message, 'err') }
  finally { scanning.value = false }
}
function refreshCards() {
  if (!inflight) inflight = scanAll().finally(() => { inflight = null })
  return inflight
}

// Card state, derived on the client from the summary of each project.
function cardState(c) {
  if (c.summary_error) return 'nodata'
  if (c.docker_error) return 'nodocker'
  const services = c.services || []
  if (services.length && services.every(s => s.running)) return 'running'
  if (!services.length ? !c.running : !services.some(s => s.running)) return 'stopped'
  return 'partial'
}

function projectHash(path) {
  return formatHash({ name: 'project', project: path, tab: 'summary' })
}

let _nid = 0
function dismiss(id) { notifs.value = notifs.value.filter(n => n.id !== id) }
function notify(msg, type='ok') {
  const id = ++_nid
  notifs.value.push({ id, msg, type })
  setTimeout(() => dismiss(id), type === 'err' ? 8000 : 4500)
}

/* ── Icons SVG strings ───────────────────────────────────────────────────── */
const I = {
  rocket:     `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 00-2.91-.09z"/><path d="M12 15l-3-3a22 22 0 012-3.95A12.88 12.88 0 0122 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 01-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/></svg>`,
  dashboard:  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>`,
  containers: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M21 16V8a2 2 0 00-1-1.73l-7-4a2 2 0 00-2 0l-7 4A2 2 0 003 8v8a2 2 0 001 1.73l7 4a2 2 0 002 0l7-4A2 2 0 0021 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>`,
  modules:    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5"/></svg>`,
  instances:  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/></svg>`,
  services:   `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="3"/><path d="M19.07 4.93a10 10 0 010 14.14M4.93 4.93a10 10 0 000 14.14M15.54 8.46a5 5 0 010 7.07M8.46 8.46a5 5 0 000 7.07"/></svg>`,
  refresh:    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0114.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0020.49 15"/></svg>`,
  play:       `<svg viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>`,
  stop:       `<svg viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>`,
  restart:    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 102.13-9.36L1 10"/></svg>`,
  logs:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>`,
  ext:        `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 13v6a2 2 0 01-2 2H5a2 2 0 01-2-2V8a2 2 0 012-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>`,
  deploy:     `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polyline points="16 16 12 12 8 16"/><line x1="12" y1="12" x2="12" y2="21"/><path d="M20.39 18.39A5 5 0 0018 9h-1.26A8 8 0 103 16.3"/></svg>`,
  mail:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22,6 12,13 2,6"/></svg>`,
  globe:      `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 014 10 15.3 15.3 0 01-4 10 15.3 15.3 0 01-4-10 15.3 15.3 0 014-10z"/></svg>`,
  check:      `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>`,
  x:          `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`,
  warn:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`,
  spin:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 11-6.219-8.56"/></svg>`,
  build:      `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14.7 6.3a1 1 0 000 1.4l1.6 1.6a1 1 0 001.4 0l3.77-3.77a6 6 0 01-7.94 7.94l-6.91 6.91a2.12 2.12 0 01-3-3l6.91-6.91a6 6 0 017.94-7.94l-3.76 3.76z"/></svg>`,
  setup:      `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 15a3 3 0 100-6 3 3 0 000 6z"/><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 012.83-2.83l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 2.83l-.06.06A1.65 1.65 0 0019.4 9a1.65 1.65 0 001.51 1H21a2 2 0 010 4h-.09a1.65 1.65 0 00-1.51 1z"/></svg>`,
  pack:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>`,
  folder:     `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/></svg>`,
  search:     `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>`,
  compass:    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="10"/><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/></svg>`,
  plus:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
  link:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M10 13a5 5 0 007.54.54l3-3a5 5 0 00-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 00-7.54-.54l-3 3a5 5 0 007.07 7.07l1.71-1.71"/></svg>`,
  terminal:   `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>`,
  sun:        `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>`,
  moon:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z"/></svg>`,
  help:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 015.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`,
  book:       `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 19.5A2.5 2.5 0 016.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 014 19.5v-15A2.5 2.5 0 016.5 2z"/></svg>`,
}

// Resolves true on confirm and false on cancel, Escape or a click outside. With `typed`, the
// confirm button stays disabled until that exact text is entered.
function ask({ title, message, confirm, danger = false, typed = '' }) {
  if (dialog.value) dialog.value.resolve(false)
  return new Promise(resolve => { dialog.value = { title, message, confirm, danger, typed, resolve } })
}

function trapTab(e, root) {
  if (e.key !== 'Tab' || !root) return
  const items = [...root.querySelectorAll('button:not([disabled]), input, select, a[href]')]
  if (!items.length) return
  const first = items[0], last = items[items.length - 1]
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus() }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus() }
}

/* ── Helpers ─────────────────────────────────────────────────────────────── */
function cstatus(s) {
  const v = (s||'').toLowerCase()
  if (v.includes('running')||v.includes(' up')) return 'running'
  if (v.includes('exited')||v.includes('stopped')) return 'stopped'
  if (v.includes('paused')) return 'paused'
  return 'unknown'
}
function dotClass(s) {
  const m = {running:'dot-green', stopped:'dot-red', paused:'dot-yellow'}
  return m[cstatus(s)] || 'dot-gray'
}
function statusBadgeClass(s) {
  const m = {running:'badge-green', stopped:'badge-red', paused:'badge-yellow'}
  return m[cstatus(s)] || 'badge-gray'
}
function statusVar(s) {
  const m = {running:'--ok', stopped:'--er', paused:'--wn'}
  return 'var(' + (m[cstatus(s)] || '--gy') + ')'
}
function statusLabel(s) {
  const v = cstatus(s)
  if (v === 'running') return t('statusRunning')
  if (v === 'stopped') return t('statusStopped')
  if (v === 'paused') return t('statusPaused')
  return t('statusUnknown')
}

/* ── Shared project/container context (RF11: the top bar reads this on every
   screen, not just the Dashboard) ──────────────────────────────────────── */
const proj = ref(null)
const ctrs = ref([])
const projBusy = ref(true)
const psummary = ref(null)
// The one Docker operation that recreates or execs into the web container: 'rebuild',
// 'update' or ''. A rebuild recreates the container an update is running inside.
const dockerOps = ref({})
function releaseProjectOp(key) {
  const { [key]: _, ...rest } = dockerOps.value
  dockerOps.value = rest
}
function projectOp() {
  const key = currentProject.value
  return computed({
    get: () => dockerOps.value[key] || '',
    set: v => { dockerOps.value = { ...dockerOps.value, [key]: v } },
  })
}
// M7: `projBusy` used to gate the whole Dashboard/Containers content behind a `v-if`, so every
// background refresh (a row action, a project switch) unmounted `ServiceTable` — closing any
// open log viewer and its WebSocket. `projLoaded` gates that full-page spinner instead: true
// after the *first* successful load, so later refreshes keep the existing content mounted while
// they run, the same way `Modules`/`Instances`/etc. already behave with their own `busy`.
const projLoaded = ref(false)
const running = computed(() => ctrs.value.filter(c => cstatus(c.State||c.Status)==='running').length)
// I1: the primary-action toggle (top bar "Open Odoo" vs. the Dashboard's "Start All") has to
// track the container that actually serves Odoo, not the raw running count — with only `db`
// up, `running` is already 1 even though there is nothing listening on `odoo_port` yet.
const odooUp = computed(() => {
  const name = proj.value && proj.value.odoo_container
  const c = ctrs.value.find(c => name && c.Name === name) || ctrs.value.find(c => c.Service === 'web')
  return !!c && cstatus(c.State||c.Status) === 'running'
})

async function loadProjectContext() {
  const project = currentProject.value
  projBusy.value = true
  try {
    const [p, c, sm] = await Promise.all([api.get('/project'), api.get('/project/containers'), api.get('/project/summary')])
    if (currentProject.value !== project) return
    proj.value = p; ctrs.value = c.containers||[]; psummary.value = sm.error ? null : sm
  } catch(e) {
    if (currentProject.value === project) notify(t('loadFailed')+': '+e.message, 'err')
  } finally {
    if (currentProject.value === project) { projBusy.value = false; projLoaded.value = true }
  }
}
function openOdoo() {
  if (proj.value && proj.value.odoo_port) window.open('http://localhost:'+proj.value.odoo_port, '_blank', 'noopener')
}

/* ══════════════════════════════════════════════════════════════════════════
   LOG VIEWER COMPONENT
══════════════════════════════════════════════════════════════════════════ */
const LogViewer = {
  props: { name: String },
  setup(props) {
    const lines = ref([])
    const live  = ref(false)
    const el    = ref(null)
    let ws      = null
    let pending = []
    let raf     = null

    function lineClass(l) {
      const lc = l.toLowerCase()
      if (/error|traceback|exception|critical/.test(lc)) return 'log-err'
      if (/warn/.test(lc)) return 'log-warn'
      return ''
    }

    function flush() {
      raf = null
      if (!pending.length) return
      lines.value.push(...pending.splice(0))
      if (lines.value.length > 1500) lines.value.splice(0, lines.value.length - 1300)
      nextTick(() => { if (el.value) el.value.scrollTop = el.value.scrollHeight })
    }

    function connect() {
      if (ws) ws.close()
      if (raf) { cancelAnimationFrame(raf); raf = null }
      pending = []
      lines.value = []
      live.value = true
      ws = new WebSocket(wsUrl(`/ws/logs/${props.name}`))
      ws.onmessage = e => {
        pending.push(e.data)
        if (!raf) raf = requestAnimationFrame(flush)
      }
      ws.onclose = () => {
        live.value = false
        if (raf) { cancelAnimationFrame(raf); raf = null }
        if (pending.length) flush()
      }
      ws.onerror = () => { live.value = false; lines.value.push(t('connectionError')) }
    }
    function stop() {
      if (raf) { cancelAnimationFrame(raf); raf = null }
      if (ws) ws.close()
      live.value = false
    }

    onMounted(connect)
    onUnmounted(stop)
    onDeactivated(stop)
    watch(() => props.name, connect)

    return { lines, live, el, connect, stop, lineClass, I }
  },
  template: `
    <div>
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;">
        <span style="font-size:12px;font-weight:600;color:var(--tx);">{{ name }}</span>
        <span v-if="live" style="display:flex;align-items:center;gap:5px;font-size:11px;color:var(--ok);">
          <span class="dot dot-green" style="width:6px;height:6px;"></span> {{ $t('live') }}
        </span>
        <div style="margin-left:auto;display:flex;gap:6px;">
          <button @click="live?stop():connect()" class="btn btn-ghost btn-sm" v-html="(live?I.stop:I.play)+' '+(live?$t('stop'):$t('connect'))"></button>
          <button @click="lines=[]" class="btn btn-ghost btn-sm">{{ $t('clear') }}</button>
        </div>
      </div>
      <div ref="el" class="log-term">
        <div v-if="!lines.length" style="color:var(--term-t);font-style:italic;">{{ $t('waitingForOutput') }}</div>
        <div v-for="(l,i) in lines" :key="i" :class="lineClass(l)">{{ l }}</div>
      </div>
    </div>
  `
}

/* ══════════════════════════════════════════════════════════════════════════
   DOCKER TERMINAL — streaming WebSocket output for compose commands
══════════════════════════════════════════════════════════════════════════ */
const DockerTerminal = {
  props: { url: String, label: String, project: String, compact: Boolean },
  emits: ['done', 'close'],
  setup(props, { emit }) {
    const lines    = ref([])
    const running  = ref(true)
    const exitCode = ref(null)
    const el       = ref(null)
    let ws      = null
    let pending = []   // non-reactive line buffer
    let raf     = null // requestAnimationFrame handle

    // Flush the buffer into reactive state in one batch — max 60 updates/sec
    function flush() {
      raf = null
      if (!pending.length) return
      lines.value.push(...pending.splice(0))
      if (lines.value.length > 2000) lines.value.splice(0, lines.value.length - 1700)
      nextTick(() => { if (el.value) el.value.scrollTop = el.value.scrollHeight })
    }

    onMounted(() => {
      ws = new WebSocket(wsUrl(props.url, props.project))
      ws.onmessage = e => {
        const txt = e.data
        if (txt.startsWith('\x00exit:')) {
          // Drain any buffered lines before showing the exit banner
          if (raf) { cancelAnimationFrame(raf); raf = null }
          if (pending.length) flush()
          exitCode.value = parseInt(txt.slice(6))
          running.value  = false
          emit('done', exitCode.value)
        } else {
          if (txt.trim()) pending.push(txt)
          if (!raf) raf = requestAnimationFrame(flush)
        }
      }
      ws.onclose = () => {
        running.value = false
        if (raf) { cancelAnimationFrame(raf); raf = null }
        if (pending.length) flush()
        // Some server-side failures (missing query param, unhandled exception)
        // close the socket without ever sending the \x00exit: banner — without
        // this, callers waiting on @done would be stuck forever.
        if (exitCode.value === null) {
          exitCode.value = 1
          lines.value.push(t('connectionClosedUnexpectedly'))
          emit('done', 1)
        }
      }
      ws.onerror = () => {
        running.value = false
        lines.value.push(t('webSocketError'))
      }
    })
    onUnmounted(() => {
      if (raf) cancelAnimationFrame(raf)
      if (ws) ws.close()
    })

    function lineClass(l) {
      const lc = l.toLowerCase()
      if (/\berror\b|failed|traceback|exception|no such/.test(lc)) return 'log-err'
      if (/\bwarn(ing)?\b/.test(lc)) return 'log-warn'
      return ''
    }

    const lastLine = computed(() => lines.value.length ? lines.value[lines.value.length - 1] : '')

    return { lines, running, exitCode, el, lineClass, lastLine, I }
  },
  template: `
    <div v-if="compact" class="term-compact">
      <span v-if="running" v-html="I.spin" class="spin" style="width:12px;height:12px;color:var(--lk);flex-shrink:0;"></span>
      <span v-else-if="exitCode===0" v-html="I.check" style="width:12px;height:12px;color:var(--ok);flex-shrink:0;"></span>
      <span v-else v-html="I.warn" style="width:12px;height:12px;color:var(--er);flex-shrink:0;"></span>
      <code class="term-compact-line" :title="lastLine">{{ lastLine || label }}</code>
      <button v-if="!running" @click="$emit('close')" class="btn btn-ghost btn-sm" style="padding:1px 6px;" :title="$t('closeTerminal')" :aria-label="$t('closeTerminal')">✕</button>
    </div>
    <div v-else class="card-flat" style="border-color:rgba(var(--br-rgb),0.2);">
      <div style="display:flex;align-items:center;gap:9px;padding:9px 16px;border-bottom:1px solid var(--ln);background:var(--s);">
        <span v-if="running" v-html="I.spin" class="spin" style="width:13px;height:13px;color:var(--lk);display:inline-block;flex-shrink:0;"></span>
        <span v-else-if="exitCode===0" v-html="I.check" style="width:13px;height:13px;color:var(--ok);flex-shrink:0;"></span>
        <span v-else v-html="I.warn" style="width:13px;height:13px;color:var(--er);flex-shrink:0;"></span>
        <code style="font-size:12px;color:var(--tx);flex:1;font-family:monospace;">{{ label }}</code>
        <span v-if="running" style="font-size:11px;color:var(--mu);">{{ $t('runningEllipsis') }}</span>
        <span v-else-if="exitCode===0" style="font-size:11px;color:var(--ok);">{{ $t('completed') }}</span>
        <span v-else style="font-size:11px;color:var(--er);">{{ $t('exitCode', {code: exitCode}) }}</span>
        <button @click="$emit('close')" class="btn btn-ghost btn-sm" style="padding:2px 8px;margin-left:8px;" :title="$t('closeTerminal')" :aria-label="$t('closeTerminal')">✕</button>
      </div>
      <div ref="el" class="log-term" style="height:320px;">
        <div v-if="!lines.length" style="color:var(--term-t);font-style:italic;">{{ $t('connectingTo', {label: label}) }}</div>
        <div v-for="(l,i) in lines" :key="i" :class="lineClass(l)">{{ l }}</div>
      </div>
    </div>
  `
}

/* ══════════════════════════════════════════════════════════════════════════
   SERVICE TABLE — per-row status/image/ports/time + start/stop/restart/logs,
   shared by the Dashboard's project card and the Containers page so the two
   don't drift into two different row layouts for the same data.
══════════════════════════════════════════════════════════════════════════ */
const ServiceTable = {
  components: { LogViewer },
  props: { containers: { type: Array, default: () => [] } },
  emits: ['changed'],
  setup(props, { emit }) {
    const acts  = ref({})
    const logOf = ref(null)

    async function action(svc, cmd) {
      const key = svc+cmd; acts.value[key] = true
      try {
        const r = await api.post('/docker/service/'+cmd, { service: svc })
        if (r.ok) { notify(svc+': '+cmd); setTimeout(() => emit('changed'), 1500) }
        else notify(r.stderr||t('failed'),'err')
      } catch(e) { notify(e.message,'err') }
      finally { delete acts.value[key] }
    }

    return { acts, logOf, action, dotClass, statusBadgeClass, statusVar, statusLabel, I }
  },
  template: `
  <div style="overflow-x:auto;">
  <table class="table">
    <thead>
      <tr>
        <th>{{ $t('status') }}</th><th>{{ $t('service') }}</th><th class="col-secondary">{{ $t('image') }}</th><th class="col-secondary">{{ $t('ports') }}</th><th>{{ $t('time') }}</th><th style="text-align:right">{{ $t('actions') }}</th>
      </tr>
    </thead>
    <tbody>
      <template v-for="c in containers" :key="c.Name||c.Service">
        <tr>
          <td :style="{borderLeft: '3px solid ' + statusVar(c.State||c.Status)}">
            <span class="badge" :class="statusBadgeClass(c.State||c.Status)">
              <span class="dot" :class="dotClass(c.State||c.Status)" style="width:6px;height:6px;"></span>{{ statusLabel(c.State||c.Status) }}
            </span>
          </td>
          <td style="max-width:140px;">
            <div :title="c.Service||c.Name" style="font-size:14px;font-weight:600;color:var(--tx);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{{ c.Service||c.Name }}</div>
            <div :title="c.Name" style="font-size:11px;color:var(--su);font-family:monospace;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{{ c.Name }}</div>
          </td>
          <td class="col-secondary" :title="c.Image||'—'" style="font-family:monospace;font-size:12px;color:var(--mu);max-width:130px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{{ (c.Image||'—').split('/').pop() }}</td>
          <td class="col-secondary" style="font-family:monospace;font-size:11px;color:var(--mu);max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{{ c.Ports||'—' }}</td>
          <td :title="c.Status||'—'" style="font-size:11px;color:var(--su);max-width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{{ c.Status||'—' }}</td>
          <td style="text-align:right;">
            <div style="display:flex;gap:5px;justify-content:flex-end;">
              <button @click="action(c.Service||c.Name,'start')" class="btn btn-ghost btn-sm" :title="$t('start')" :aria-label="$t('start')" :disabled="acts[(c.Service||c.Name)+'start']">
                <span v-html="acts[(c.Service||c.Name)+'start']?I.spin:I.play" :class="acts[(c.Service||c.Name)+'start']?'spin':''"></span>
              </button>
              <button @click="action(c.Service||c.Name,'stop')" class="btn btn-ghost btn-sm" :title="$t('stop')" :aria-label="$t('stop')" :disabled="acts[(c.Service||c.Name)+'stop']">
                <span v-html="acts[(c.Service||c.Name)+'stop']?I.spin:I.stop" :class="acts[(c.Service||c.Name)+'stop']?'spin':''"></span>
              </button>
              <button @click="action(c.Service||c.Name,'restart')" class="btn btn-ghost btn-sm" :title="$t('restart')" :aria-label="$t('restart')" :disabled="acts[(c.Service||c.Name)+'restart']">
                <span v-html="acts[(c.Service||c.Name)+'restart']?I.spin:I.restart" :class="acts[(c.Service||c.Name)+'restart']?'spin':''"></span>
              </button>
              <button @click="logOf=logOf===(c.Name||c.Service)?null:(c.Name||c.Service)"
                      class="btn btn-ghost btn-sm" :title="$t('logs')" :aria-label="$t('logs')"
                      :aria-expanded="logOf===(c.Name||c.Service)"
                      :style="logOf===(c.Name||c.Service)?'color:var(--lk);border-color:var(--lk);':''">
                <span v-html="I.logs"></span>
              </button>
            </div>
          </td>
        </tr>
        <tr v-if="logOf===(c.Name||c.Service)" :key="(c.Name||c.Service)+'-log'">
          <td colspan="6" style="background:var(--s);padding:14px 18px;">
            <LogViewer :name="c.Name||c.Service" />
          </td>
        </tr>
      </template>
    </tbody>
  </table>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   PROJECT HEADER — fixed under the top bar: state, chips and the docker actions
══════════════════════════════════════════════════════════════════════════ */
const ProjectHeader = {
  components: { DockerTerminal },
  setup() {
    const act        = ref('')
    const termAction = ref(null)
    const dockerOp = projectOp()
    const state = computed(() => psummary.value ? cardState(psummary.value) : 'nodata')
    const STATE_BADGE = { running: 'badge-green', partial: 'badge-yellow', stopped: 'badge-gray', nodocker: 'badge-red', nodata: 'badge-gray' }
    const stateText = computed(() => ({
      running: t('statusRunning'), partial: t('statePartial'), stopped: t('statusStopped'),
      nodocker: t('stateNoDocker'), nodata: t('stateNoData'),
    }[state.value]))
    const releaseKey = currentProject.value
    onUnmounted(() => releaseProjectOp(releaseKey))
    const name = computed(() => (proj.value && proj.value.project_name) || currentProject.value.split('/').filter(Boolean).pop() || '')
    const termLabel = a => 'docker compose ' + (a === 'rebuild' ? 'up -d --build' : a)

    async function docker(cmd) {
      if (cmd === 'stop') {
        const ok = await ask({ title: t('stopProjectTitle', { name: name.value }), message: t('stopProjectMessage'), confirm: t('stop') })
        if (!ok) return
      }
      act.value = cmd
      termAction.value = cmd
      if (cmd === 'rebuild') dockerOp.value = 'rebuild'
    }
    function onTermDone(code) {
      act.value = ''
      if (termAction.value === 'rebuild') dockerOp.value = ''
      if (code === 0) {
        setTimeout(() => { termAction.value = null; loadProjectContext() }, 1800)
      } else {
        setTimeout(loadProjectContext, 1000)
      }
    }
    function closeTerminal() {
      if (termAction.value === 'rebuild') dockerOp.value = ''
      termAction.value = null
      act.value = ''
      loadProjectContext()
    }
    return {
      proj, state, stateText, STATE_BADGE, name, act, termAction, termLabel, dockerOp, odooUp,
      docker, onTermDone, closeTerminal, openOdoo, project: currentProject, I,
    }
  },
  template: `
  <section class="proj-header" :aria-label="name">
    <div class="proj-header-main">
      <div style="min-width:0;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <h1 class="proj-title">{{ name }}</h1>
          <span class="badge" :class="STATE_BADGE[state]">{{ stateText }}</span>
          <template v-if="proj && proj.exists">
            <span class="badge badge-blue">Odoo {{ proj.odoo_version }}</span>
            <span class="badge" :class="proj.odoo_edition==='Enterprise'?'badge-purple':'badge-gray'">{{ proj.odoo_edition }}</span>
            <span class="badge badge-gray" v-if="proj.db_version">PG {{ proj.db_version }}</span>
            <span class="badge badge-gray" v-if="proj.odoo_port">:{{ proj.odoo_port }}</span>
          </template>
        </div>
        <div class="proj-path" :title="project">{{ project }}</div>
      </div>
      <div class="proj-header-actions">
        <button v-if="state!=='running'" type="button" @click="docker('up')" class="btn btn-primary btn-sm" :disabled="act!=='' || state==='nodocker'" :aria-label="$t('start')">
          <span v-html="act==='up'?I.spin:I.play" :class="act==='up'?'spin':''"></span><span class="btn-label">{{ $t('start') }}</span>
        </button>
        <button v-if="state==='running' || state==='partial'" type="button" @click="docker('stop')" class="btn btn-ghost btn-sm" :disabled="act!==''" :aria-label="$t('stop')">
          <span v-html="act==='stop'?I.spin:I.stop" :class="act==='stop'?'spin':''"></span><span class="btn-label">{{ $t('stop') }}</span>
        </button>
        <button v-if="state==='running' || state==='partial'" type="button" @click="docker('restart')" class="btn btn-ghost btn-sm" :disabled="act!==''" :aria-label="$t('restart')">
          <span v-html="act==='restart'?I.spin:I.restart" :class="act==='restart'?'spin':''"></span><span class="btn-label">{{ $t('restart') }}</span>
        </button>
        <button type="button" @click="docker('rebuild')" class="btn btn-ghost btn-sm" :disabled="act!=='' || dockerOp!==''" :aria-label="$t('rebuild')" :title="dockerOp==='update' ? $t('rebuildBlockedByUpdate') : $t('rebuildHint')">
          <span v-html="act==='rebuild'?I.spin:I.build" :class="act==='rebuild'?'spin':''"></span><span class="btn-label">{{ $t('rebuild') }}</span>
        </button>
        <button v-if="proj && proj.odoo_port" type="button" @click="openOdoo" :class="odooUp ? 'btn btn-primary btn-sm' : 'btn btn-ghost btn-sm'" :disabled="!odooUp"
                :title="odooUp ? null : $t('odooNotRunning')" :aria-label="$t('openOdoo')">
          <span v-html="I.ext"></span><span class="btn-label">{{ $t('openOdoo') }}</span>
        </button>
      </div>
    </div>
    <div v-if="termAction" class="proj-header-term">
      <DockerTerminal :url="'/ws/docker/'+termAction" :label="termLabel(termAction)" @done="onTermDone" @close="closeTerminal" />
    </div>
  </section>`
}

/* ══════════════════════════════════════════════════════════════════════════
   SUMMARY TAB
══════════════════════════════════════════════════════════════════════════ */
const SummaryTab = {
  setup() {
    const fmt = v => v ? new Date(v).toLocaleString(lang.value) : ''
    const scopeLabel = scope => scope === 'instance' ? t('scopeInstance') : t('scopeModules')
    const dbs = ref([])
    const hasAccess = computed(() => !!(proj.value && (proj.value.odoo_port || proj.value.vsc_port)) || dbs.value.length > 0)
    async function load() {
      await loadProjectContext()
      try { dbs.value = odooUp.value ? ((await api.get('/odoo/databases')).databases || []) : [] }
      catch (e) { dbs.value = [] }
    }
    onActivated(load)
    return { psummary, proj, fmt, scopeLabel, openOdoo, odooUp, dbs, hasAccess, I }
  },
  template: `
  <div class="page fade-in">
    <div v-if="!psummary" class="card empty" style="border-style:dashed;"><h3>{{ $t('stateNoData') }}</h3></div>
    <template v-else>
      <div class="card" style="margin-bottom:20px;">
        <h2 class="section-title">{{ $t('summaryServices') }}</h2>
        <div v-if="psummary.docker_error" style="color:var(--er);font-size:13px;">{{ psummary.docker_error }}</div>
        <div v-else-if="!psummary.services.length" style="color:var(--su);font-size:13px;">{{ $t('noContainersRunning') }}</div>
        <table v-else class="table">
          <thead><tr><th>{{ $t('service') }}</th><th>{{ $t('status') }}</th></tr></thead>
          <tbody>
            <tr v-for="s in psummary.services" :key="s.name">
              <td style="font-weight:600;">{{ s.name }}</td>
              <td><span class="badge" :class="s.running ? 'badge-green' : 'badge-gray'">{{ s.running ? $t('statusRunning') : $t('notRunning') }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="card" style="margin-bottom:20px;">
        <h2 class="section-title">{{ $t('summaryDeployments') }}</h2>
        <div v-if="!psummary.deployments.length" style="color:var(--su);font-size:13px;">{{ $t('noDeploymentTargets') }}</div>
        <table v-else class="table">
          <thead><tr><th>{{ $t('deployScope') }}</th><th>{{ $t('deployTarget') }}</th><th>{{ $t('status') }}</th><th>{{ $t('deployWhen') }}</th><th>{{ $t('deployCommit') }}</th></tr></thead>
          <tbody>
            <tr v-for="d in psummary.deployments" :key="d.scope+d.name">
              <td>{{ scopeLabel(d.scope) }}</td>
              <td style="font-weight:600;">{{ d.name }}</td>
              <td v-if="d.outcome"><span class="badge" :class="d.outcome==='success' ? 'badge-green' : d.outcome==='failed' ? 'badge-red' : 'badge-yellow'">{{ d.outcome }}</span></td>
              <td v-else style="color:var(--su);">{{ $t('neverDeployed') }}</td>
              <td style="font-size:12px;color:var(--mu);">{{ fmt(d.started_at) }}</td>
              <td style="font-family:monospace;font-size:12px;color:var(--mu);">{{ (d.commit||'').slice(0,8) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="hasAccess" class="card">
        <h2 class="section-title">{{ $t('accessLinks') }}</h2>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <button v-if="proj && proj.odoo_port" type="button" class="btn btn-ghost btn-sm" :disabled="!odooUp" @click="openOdoo">
            <span v-html="I.ext"></span> {{ 'http://localhost:' + proj.odoo_port }}
          </button>
          <span v-if="proj && proj.vsc_port" class="badge badge-gray">{{ $t('vscodeDebugPortLabel') }} {{ proj.vsc_port }}</span>
          <span v-for="d in dbs" :key="d" class="badge badge-gray">{{ d }}</span>
          <span v-if="psummary.mailpit" class="badge badge-gray">Mailpit</span>
          <span v-if="psummary.traefik" class="badge badge-gray">Traefik</span>
        </div>
      </div>
    </template>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   CONTAINERS
══════════════════════════════════════════════════════════════════════════ */
const Containers = {
  components: { ServiceTable, DockerTerminal },
  setup() {
    const termAction = ref('')
    const termLabels = { down: 'docker compose down', 'down-volumes': 'docker compose down -v', pull: 'docker compose pull' }
    async function bringDown() {
      const ok = await ask({
        title: t('downTitle'), message: t('downMessage'), confirm: t('down'), danger: true,
      })
      if (ok) termAction.value = 'down'
    }
    function projectFolder() { return String(currentProject.value || '').split(/[\\/]/).filter(Boolean).pop() || '' }
    async function bringDownWithVolumes() {
      if (!(psummary.value && psummary.value.name) && !projectFolder()) return
      const ok = await ask({
        title: t('downVolumesTitle'), message: t('downVolumesMessage'), confirm: t('downVolumes'), danger: true,
        typed: (psummary.value && psummary.value.name) || projectFolder(),
      })
      if (ok) termAction.value = 'down-volumes'
    }
    function pullImages() { termAction.value = 'pull' }
    function termDone() { loadProjectContext() }
    function closeTerm() { termAction.value = ''; loadProjectContext() }
    onActivated(loadProjectContext)
    return { ctrs, busy: projBusy, loaded: projLoaded, load: loadProjectContext, termAction, termLabels, bringDown, bringDownWithVolumes,
             pullImages, termDone, closeTerm, I }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div><h2 class="page-title">{{ $t('containersTitle') }}</h2><div class="page-sub">{{ $t('containersSubtitle') }}</div></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn btn-ghost" @click="pullImages" :disabled="!!termAction">
          <span v-html="I.deploy"></span> {{ $t('pullImages') }}
        </button>
        <button class="btn btn-danger" @click="bringDown" :disabled="!!termAction">
          <span v-html="I.x"></span> {{ $t('down') }}
        </button>
        <button class="btn btn-danger" @click="bringDownWithVolumes" :disabled="!!termAction">
          <span v-html="I.x"></span> {{ $t('downVolumes') }}
        </button>
        <button class="btn btn-ghost" @click="load" :disabled="busy">
          <span v-html="I.refresh" :class="busy?'spin':''"></span> {{ $t('refresh') }}
        </button>
      </div>
    </div>

    <div v-if="termAction" style="margin-bottom:20px;">
      <DockerTerminal :key="termAction" :url="'/ws/docker/'+termAction" :label="termLabels[termAction]" @done="termDone" @close="closeTerm" />
    </div>

    <div v-if="busy && !loaded" style="text-align:center;padding:80px 0;color:var(--mu);">
      <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
    </div>

    <template v-else>
      <div v-if="!ctrs.length" class="card empty" style="border-style:dashed;">
        <div v-html="I.containers"></div>
        <h3>{{ $t('noContainersFoundTitle') }}</h3>
        <p v-html="$t('noContainersFoundDesc')"></p>
      </div>

      <div v-else class="card-flat">
        <ServiceTable :containers="ctrs" @changed="load" />
      </div>
    </template>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   MODULES
══════════════════════════════════════════════════════════════════════════ */
const Modules = {
  components: { DockerTerminal },
  setup() {
    // ── Local addons ─────────────────────────────────────────────────────
    const mods     = ref([])
    const busy     = ref(true)
    const all      = ref(false)
    const q        = ref('')
    const filtered = computed(() => mods.value.filter(m =>
      !q.value || m.name.toLowerCase().includes(q.value.toLowerCase())
    ))

    async function load() {
      busy.value = true
      try {
        const r = await api.get('/modules?include_all='+all.value)
        mods.value = r.modules || []
        if (r.error) notify(t('scanLabel')+': '+r.error, 'err')
      } catch(e) { notify(t('scanFailed'),'err') }
      finally { busy.value = false }
      loadGitman()
    }

    // ── Databases & module states ────────────────────────────────────────
    const dbs     = ref([])
    const dbError = ref('')
    const db      = ref('')
    const states  = ref({})

    async function loadDbs() {
      try {
        const r = await api.get('/odoo/databases')
        dbs.value = r.databases || []
        dbError.value = r.error || ''
      } catch(e) { dbs.value = []; dbError.value = e.message }
      let saved = null
      try { saved = localStorage.getItem('rkd-db') } catch (e) { /* private window, etc. */ }
      db.value = dbs.value.includes(saved) ? saved : (dbs.value[0] || '')
    }

    async function loadStates() {
      if (!db.value) { states.value = {}; return }
      try {
        const r = await api.get('/odoo/module-states?db='+encodeURIComponent(db.value))
        states.value = r.states || {}
        if (r.error) notify(t('moduleStatesLabel')+': '+r.error, 'err')
      } catch(e) { states.value = {} }
    }

    function stateOf(m) { return states.value[m.name] || '—' }
    function stateBadgeClass(s) {
      if (s === 'installed') return 'badge-green'
      if (s && s.startsWith('to ')) return 'badge-yellow'
      return 'badge-gray'
    }

    watch(db, v => {
      if (v) { try { localStorage.setItem('rkd-db', v) } catch (e) { /* private window, etc. */ } }
      loadStates()
    })

    // ── Module update ─────────────────────────────────────────────────────
    const updating = ref(null) // name of the module currently updating, or null
    const updateUrl   = computed(() => updating.value
      ? '/ws/odoo/update?module='+encodeURIComponent(updating.value)+'&db='+encodeURIComponent(db.value)
      : '')
    const updateLabel = computed(() => `odoo -u ${updating.value} -d ${db.value}`)

    function canUpdate(m) {
      return !!db.value && stateOf(m) === 'installed' && !updating.value && dockerOp.value !== 'rebuild'
    }
    function updateReason(m) {
      if (updating.value) return t('updateReasonBusy')
      if (dockerOp.value === 'rebuild') return t('updateReasonRebuild')
      if (!db.value) return t('updateReasonNoDb')
      if (stateOf(m) !== 'installed') return t('updateReasonNotInstalled')
      return ''
    }
    let updateProject = ''
    async function startUpdate(m) {
      if (!canUpdate(m)) return
      const ok = await ask({
        title: t('moduleUpdateTitle'), message: t('confirmModuleUpdate', { module: m.name, db: db.value }),
        confirm: t('update'),
      })
      if (!ok || !canUpdate(m)) return
      updateProject = currentProject.value
      updating.value = m.name
    }
    async function onUpdateDone() {
      try {
        const r = await api.post('/docker/service/restart', { service: 'web' }, updateProject)
        notify(r.ok ? t('webRestarted') : (r.stderr || t('restartFailed')), r.ok ? 'ok' : 'err')
      } catch(e) { notify(e.message, 'err') }
      await loadStates()
      updating.value = null
    }

    // ── Gitman repos ──────────────────────────────────────────────────────
    const gitSources  = ref([])
    const gitOriginal = ref([])
    const gitExists   = ref(false)
    const gitBusy     = ref(false)
    const gitSaving   = ref(false)
    const rebuilding  = ref(false)
    const rebuildOpen = ref(false)
    const dockerOp = projectOp()
    watch(updating, v => {
      if (v) dockerOp.value = 'update'
      else if (dockerOp.value === 'update') dockerOp.value = ''
    })
    watch(rebuilding, v => {
      if (v) dockerOp.value = 'rebuild'
      else if (dockerOp.value === 'rebuild') dockerOp.value = ''
    })
    const gitForm     = ref(null)
    const gitDirty    = computed(() =>
      JSON.stringify(gitSources.value) !== JSON.stringify(gitOriginal.value)
    )

    async function loadGitman() {
      gitBusy.value = true
      try {
        const r = await api.get('/gitman')
        gitExists.value   = r.exists || false
        gitSources.value  = r.sources || []
        gitOriginal.value = JSON.parse(JSON.stringify(r.sources || []))
      } catch {}
      finally { gitBusy.value = false }
    }

    function reportGitmanSync(r) {
      const changes = (r.changes || []).filter(c => c !== 'collapsed to a single line')
      if (r.action === 'updated' && changes.length) notify(t('addonsPathUpdated', { changes: changes.join(', ') }))
      if (r.dockerfile === 'manual') notify(t('dockerfileGitmanManual'), 'err')
    }

    async function initGitman() {
      gitSaving.value = true
      try {
        const r = await api.post('/gitman', { sources: [] })
        if (r.ok) {
          gitExists.value   = true
          gitOriginal.value = []
          notify(t('gitmanYamlCreated'))
          reportGitmanSync(r)
        } else notify(r.error || t('gitmanCreateFailed'), 'err')
      } catch(e) { notify(e.message, 'err') }
      finally { gitSaving.value = false }
    }

    function addGitRepo() {
      gitForm.value = { idx: -1, name: '', repo: '', rev: '18.0', type: 'git' }
    }
    function editGitRepo(idx) {
      const s = gitSources.value[idx]
      gitForm.value = { idx, name: s.name, repo: s.repo, rev: s.rev, type: s.type }
    }
    function deleteGitRepo(idx) {
      gitSources.value.splice(idx, 1)
    }
    function autoName() {
      if (gitForm.value && !gitForm.value.name && gitForm.value.repo) {
        gitForm.value.name = gitForm.value.repo.split('/').pop().replace(/\.git$/, '')
      }
    }
    function confirmGitForm() {
      const f = gitForm.value
      if (!f.name.trim() || !f.repo.trim()) { notify(t('nameAndUrlRequired'),'err'); return }
      const entry = { name: f.name.trim(), repo: f.repo.trim(), rev: f.rev.trim() || 'main', type: 'git' }
      if (f.idx === -1) { gitSources.value.push(entry) }
      else              { gitSources.value[f.idx] = entry }
      gitForm.value = null
    }
    async function saveGitman() {
      gitSaving.value = true
      try {
        const r = await api.post('/gitman', { sources: gitSources.value })
        if (r.ok) {
          gitOriginal.value = JSON.parse(JSON.stringify(gitSources.value))
          notify(t('gitmanYamlSaved'))
          reportGitmanSync(r)
        } else notify(r.error || t('saveFailed'), 'err')
      } catch(e) { notify(e.message,'err') }
      finally { gitSaving.value = false }
    }
    function onRebuildClosed() {
      rebuilding.value = false
      rebuildOpen.value = false
      loadProjectContext()
    }

    watch(all, load)
    onActivated(() => { load(); loadDbs() })
    return {
      mods, busy, all, q, filtered, load,
      dbs, dbError, db, stateOf, stateBadgeClass,
      updating, updateUrl, updateLabel, canUpdate, updateReason, startUpdate, onUpdateDone,
      gitSources, gitExists, gitBusy, gitSaving, rebuilding, rebuildOpen, dockerOp, gitForm, gitDirty,
      addGitRepo, editGitRepo, deleteGitRepo, autoName, confirmGitForm,
      saveGitman, onRebuildClosed, initGitman, I
    }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div><h2 class="page-title">{{ $t('modulesTitle') }}</h2><div class="page-sub">{{ $t('modulesSubtitle') }}</div></div>
      <div style="display:flex;gap:10px;align-items:center;">
        <div v-if="dbs.length" style="display:flex;align-items:center;gap:6px;">
          <label style="font-size:11px;color:var(--mu);">{{ $t('dbLabel') }}</label>
          <select v-model="db" class="input" style="width:auto;padding:5px 8px;font-size:12px;">
            <option v-for="d in dbs" :key="d" :value="d">{{ d }}</option>
          </select>
        </div>
        <div v-else style="font-size:12px;color:var(--er);" :title="dbError">{{ dbError || $t('noDatabasesFound') }}</div>
        <label style="display:flex;align-items:center;gap:7px;font-size:13px;color:var(--su);cursor:pointer;">
          <input type="checkbox" v-model="all" style="accent-color:var(--br);"> {{ $t('showAll') }}
        </label>
        <button class="btn btn-ghost" @click="load" :disabled="busy">
          <span v-html="I.refresh" :class="busy?'spin':''"></span> {{ $t('scan') }}
        </button>
      </div>
    </div>

    <!-- ── Local Addons ────────────────────────────────────────────────── -->
    <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:var(--su);margin-bottom:14px;display:flex;align-items:center;gap:8px;">
      {{ $t('localAddons') }} <span class="badge badge-blue">{{ mods.length }}</span>
    </div>

    <div style="margin-bottom:18px;">
      <input v-model="q" class="input" :placeholder="$t('searchModulesPlaceholder')" style="max-width:340px;" />
    </div>

    <div v-if="busy" style="text-align:center;padding:60px 0;color:var(--mu);">
      <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
    </div>

    <template v-else>
      <div v-if="!filtered.length" class="card empty" style="border-style:dashed;">
        <div v-html="I.modules"></div>
        <h3>{{ mods.length ? $t('noMatches') : $t('noModulesFound') }}</h3>
        <p>{{ mods.length ? $t('tryDifferentSearch') : $t('addModulesHint') }}</p>
      </div>
      <div v-else class="card-flat">
        <table class="table">
          <thead>
            <tr><th>{{ $t('module') }}</th><th>{{ $t('path') }}</th><th>{{ $t('version') }}</th><th>{{ $t('installable') }}</th><th>{{ $t('state') }}</th><th>{{ $t('depends') }}</th><th></th></tr>
          </thead>
          <tbody>
            <tr v-for="m in filtered" :key="m.name">
              <td>
                <div style="font-family:monospace;font-size:13px;font-weight:600;color:var(--tx);">{{ m.name }}</div>
                <div v-if="m.has_invalid_name" style="font-size:11px;color:var(--wn);margin-top:2px;">⚠ {{ $t('invalidName') }}</div>
              </td>
              <td style="font-family:monospace;font-size:11px;color:var(--mu);">{{ m.path }}</td>
              <td style="font-size:12px;color:var(--mu);">{{ m.version||'—' }}</td>
              <td><span class="badge" :class="m.installable?'badge-green':'badge-gray'">{{ m.installable?$t('installable'):$t('disabled') }}</span></td>
              <td><span class="badge" :class="stateBadgeClass(stateOf(m))">{{ stateOf(m) }}</span></td>
              <td style="font-size:11px;color:var(--su);max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" :title="m.depends.join(', ')">{{ m.depends.join(', ')||'—' }}</td>
              <td style="text-align:right;">
                <button @click="startUpdate(m)" class="btn btn-ghost btn-sm" :disabled="!canUpdate(m)" :title="updateReason(m)">
                  <span v-html="updating===m.name?I.spin:I.refresh" :class="updating===m.name?'spin':''"></span>
                  {{ $t('update') }}{{ db ? ' ('+db+')' : '' }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- Terminal lives OUTSIDE v-if="busy" so a refresh never destroys/remounts it -->
    <div v-if="updating" style="margin-top:20px;">
      <DockerTerminal :url="updateUrl" :label="updateLabel" @done="onUpdateDone" @close="updating=null" />
    </div>

    <!-- ── External Repos (Gitman) ────────────────────────────────────── -->
    <div style="margin-top:36px;padding-top:24px;border-top:1px solid var(--ln);">
      <div style="display:flex;align-items:flex-start;justify-content:space-between;margin-bottom:16px;gap:12px;flex-wrap:wrap;">
        <div>
          <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:var(--su);">{{ $t('externalReposGitman') }}</div>
          <div style="font-size:12px;color:var(--mu);margin-top:3px;" v-html="$t('managedViaGitman')"></div>
        </div>
        <div style="display:flex;gap:8px;flex-shrink:0;">
          <button v-if="gitDirty && gitExists" @click="saveGitman" class="btn btn-primary btn-sm" :disabled="gitSaving">
            <span v-html="gitSaving?I.spin:I.check" :class="gitSaving?'spin':''"></span>
            {{ gitSaving ? $t('savingEllipsis') : $t('saveChanges') }}
          </button>
          <button v-if="gitExists" @click="rebuilding=true; rebuildOpen=true" class="btn btn-ghost btn-sm" :disabled="rebuildOpen || dockerOp!==''" :title="dockerOp==='update' ? $t('rebuildBlockedByUpdate') : $t('rebuildDockerHint')">
            <span v-html="rebuilding?I.spin:I.build" :class="rebuilding?'spin':''"></span>
            {{ $t('rebuild') }}
          </button>
          <button v-if="gitExists" @click="addGitRepo" class="btn btn-ghost btn-sm" :disabled="gitForm!==null">
            <span v-html="I.plus"></span> {{ $t('addRepo') }}
          </button>
        </div>
      </div>

      <!-- Inline Add/Edit form -->
      <div v-if="gitForm" class="card" style="margin-bottom:14px;border-color:rgba(var(--br-rgb),0.4);">
        <div style="font-size:13px;font-weight:600;color:var(--tx);margin-bottom:14px;">
          {{ gitForm.idx === -1 ? $t('addRepository') : $t('editRepository') }}
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:10px;">
          <div>
            <label style="font-size:11px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('repositoryUrl') }}</label>
            <input v-model="gitForm.repo" @blur="autoName" class="input" placeholder="https://github.com/org/repo.git" />
          </div>
          <div>
            <label style="font-size:11px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('folderName') }}</label>
            <input v-model="gitForm.name" class="input" :placeholder="$t('autoFilledFromUrl')" />
          </div>
        </div>
        <div style="display:grid;grid-template-columns:140px 1fr;gap:10px;margin-bottom:14px;align-items:end;">
          <div>
            <label style="font-size:11px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('branchRev') }}</label>
            <input v-model="gitForm.rev" class="input" placeholder="18.0" />
          </div>
          <div style="font-size:12px;color:var(--mu);padding-bottom:9px;">
            {{ $t('clonesInto') }} <code style="color:var(--lk);">external_addons/{{ gitForm.name || '&lt;name&gt;' }}</code>
          </div>
        </div>
        <div style="display:flex;gap:8px;">
          <button @click="confirmGitForm" class="btn btn-primary btn-sm">
            <span v-html="I.check"></span> {{ gitForm.idx === -1 ? $t('add') : $t('applyEdit') }}
          </button>
          <button @click="gitForm=null" class="btn btn-ghost btn-sm">
            <span v-html="I.x"></span> {{ $t('cancel') }}
          </button>
        </div>
      </div>

      <div v-if="gitBusy" style="text-align:center;padding:36px 0;color:var(--mu);">
        <span v-html="I.spin" class="spin" style="width:22px;height:22px;display:inline-block;"></span>
      </div>

      <template v-else>
        <!-- gitman.yaml does not exist yet -->
        <div v-if="!gitExists && !gitForm" class="card" style="border-style:dashed;text-align:center;padding:32px 20px;">
          <div v-html="I.link" style="width:32px;height:32px;color:var(--su);margin:0 auto 12px;"></div>
          <div style="font-size:15px;font-weight:700;color:var(--tx);margin-bottom:6px;">{{ $t('gitmanYamlNotFound') }}</div>
          <div style="font-size:12px;color:var(--su);margin-bottom:18px;" v-html="$t('gitmanYamlNotFoundDesc')"></div>
          <button @click="initGitman" class="btn btn-primary btn-sm" :disabled="gitSaving">
            <span v-html="gitSaving ? I.spin : I.plus" :class="gitSaving ? 'spin' : ''"></span>
            {{ gitSaving ? $t('creatingEllipsis') : $t('initializeGitmanYaml') }}
          </button>
        </div>
        <!-- gitman.yaml exists but has no repos yet -->
        <div v-else-if="gitExists && !gitSources.length && !gitForm" class="card" style="border-style:dashed;text-align:center;padding:28px 20px;">
          <div v-html="I.link" style="width:30px;height:30px;color:var(--su);margin:0 auto 10px;"></div>
          <div style="font-size:14px;font-weight:600;color:var(--mu);margin-bottom:5px;">{{ $t('noExternalReposConfigured') }}</div>
          <div style="font-size:12px;color:var(--su);" v-html="$t('noExternalReposConfiguredDesc')"></div>
        </div>
        <div v-else-if="gitSources.length" class="card-flat">
          <table class="table">
            <thead>
              <tr><th>{{ $t('name') }}</th><th>{{ $t('repositoryUrl') }}</th><th>{{ $t('branch') }}</th><th style="text-align:right">{{ $t('actions') }}</th></tr>
            </thead>
            <tbody>
              <tr v-for="(s, idx) in gitSources" :key="idx">
                <td style="font-family:monospace;font-size:13px;font-weight:600;color:var(--tx);">{{ s.name }}</td>
                <td style="font-family:monospace;font-size:11px;color:var(--mu);max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" :title="s.repo">{{ s.repo }}</td>
                <td><span class="badge badge-blue">{{ s.rev }}</span></td>
                <td style="text-align:right;">
                  <div style="display:flex;gap:5px;justify-content:flex-end;">
                    <button @click="editGitRepo(idx)" class="btn btn-ghost btn-sm" :disabled="gitForm!==null">{{ $t('edit') }}</button>
                    <button @click="deleteGitRepo(idx)" class="btn btn-danger btn-sm">{{ $t('delete') }}</button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <div v-if="rebuildOpen" style="margin-top:14px;">
        <DockerTerminal url="/ws/docker/rebuild" label="docker compose up -d --build" @done="rebuilding=false" @close="onRebuildClosed" />
      </div>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   INSTANCES
══════════════════════════════════════════════════════════════════════════ */
const ENV_FIELDS = [
  'type', 'host', 'port', 'user', 'auth_method', 'ssh_key', 'password_ref', 'odoo_version', 'odoo_tag', 'domain', 'email',
  'db_user', 'db_name', 'db_version', 'pg_profile', 'use_enterprise', 'use_gitman', 'gitman_config', 'proxy_mode', 'remote_path',
]

const EnvForm = {
  props: { env: { type: String, required: true }, initial: { type: Object, default: null } },
  emits: ['saved', 'close'],
  setup(props, { emit }) {
    const blank = {
      type: 'docker', host: '', port: 22, user: 'ubuntu', auth_method: 'ssh_key', ssh_key: '', password_ref: '',
      odoo_version: (psummary.value && psummary.value.odoo_version) || '17.0', odoo_tag: '', domain: '', email: '',
      db_user: '', db_name: '', db_version: (psummary.value && psummary.value.db_version) || '16', pg_profile: 'small',
      use_enterprise: false, use_gitman: false, gitman_config: '', proxy_mode: false, remote_path: '',
    }
    const form = ref(Object.fromEntries(ENV_FIELDS.map(k => [k, props.initial ? props.initial[k] : blank[k]])))
    const sshKeys = ref([])
    const busy = ref(false)
    const passwordPlaceholder = '$' + '{INSTANCE_' + props.env.toUpperCase() + '_PASSWORD}'
    const docker = computed(() => form.value.type === 'docker')

    function changes() {
      const out = {}
      for (const k of ENV_FIELDS) {
        const value = k === 'port' ? Number(form.value[k]) : form.value[k]
        if (value !== (k === 'port' ? Number(props.initial[k]) : props.initial[k])) out[k] = value
      }
      const unused = form.value.auth_method === 'password' ? 'ssh_key' : 'password_ref'
      if (out.auth_method) out[unused] = ''
      else delete out[unused]
      return out
    }

    function newEnvironment() {
      const unused = form.value.auth_method === 'password' ? 'ssh_key' : 'password_ref'
      return { ...form.value, port: Number(form.value.port), [unused]: '' }
    }

    async function save() {
      let r
      busy.value = true
      try {
        if (!props.initial) {
          r = await api.post('/instances/init', { environments: { [props.env]: newEnvironment() } })
        } else {
          const diff = changes()
          if (!Object.keys(diff).length) { notify(t('nothingToChange')); return }
          r = await api.patch('/instances/' + encodeURIComponent(props.env), diff)
        }
      } catch (e) { notify(e.message, 'err'); return } finally { busy.value = false }
      if (!r.ok) { notify(r.error || t('loadFailed'), 'err'); return }
      notify(t('envSaved', { env: props.env }))
      const missing = Array.isArray(r.incomplete) ? r.incomplete : Object.values(r.incomplete || {}).flat()
      if (missing.length) notify(t('envIncomplete', { fields: missing.join(', ') }), 'err')
      emit('saved')
    }

    onMounted(async () => {
      try { sshKeys.value = (await api.get('/setup/ssh-keys')).keys || [] } catch (e) { sshKeys.value = [] }
      if (!props.initial && sshKeys.value.length) form.value.ssh_key = '~/.ssh/' + sshKeys.value[0]
    })
    return { form, sshKeys, busy, docker, passwordPlaceholder, save, I }
  },
  template: `
  <div class="card" style="margin-bottom:18px;">
    <h3 class="section-title">{{ initial ? $t('envEditTitle', { env: env }) : $t('envAddTitle', { env: env }) }}</h3>
    <div class="form-grid">
      <div><label class="form-label" for="ef-type">{{ $t('deploymentLabel') }}</label>
        <select id="ef-type" v-model="form.type" class="input"><option value="docker">docker</option><option value="native">native</option></select></div>
      <div><label class="form-label" for="ef-host">{{ $t('hostIpLabel') }}</label><input id="ef-host" v-model="form.host" class="input" type="text"></div>
      <div><label class="form-label" for="ef-port">{{ $t('sshPortLabel') }}</label><input id="ef-port" v-model.number="form.port" class="input" type="number" min="1" max="65535"></div>
      <div><label class="form-label" for="ef-user">{{ $t('userLabel') }}</label><input id="ef-user" v-model="form.user" class="input" type="text"></div>
      <div><label class="form-label" for="ef-auth">{{ $t('authMethodLabel') }}</label>
        <select id="ef-auth" v-model="form.auth_method" class="input">
          <option value="ssh_key">{{ $t('authSshKey') }}</option><option value="password">{{ $t('authPassword') }}</option>
        </select></div>
      <div v-if="form.auth_method==='ssh_key'">
        <label class="form-label" for="ef-key">{{ $t('sshKeyFromDir') }}</label>
        <select v-if="sshKeys.length" id="ef-key" v-model="form.ssh_key" class="input">
          <option v-for="k in sshKeys" :key="k" :value="'~/.ssh/' + k">{{ k }}</option>
          <option v-if="form.ssh_key && !sshKeys.some(k => '~/.ssh/' + k === form.ssh_key)" :value="form.ssh_key">{{ form.ssh_key }}</option>
        </select>
        <input v-else id="ef-key" v-model="form.ssh_key" class="input" type="text" :placeholder="$t('sshKeyPathPlaceholder')">
      </div>
      <div v-else><label class="form-label" for="ef-pass">{{ $t('passwordRefLabel') }}</label>
        <input id="ef-pass" v-model="form.password_ref" class="input" type="text" :placeholder="passwordPlaceholder"></div>
      <div><label class="form-label" for="ef-odoo">{{ $t('odooVersionLabel') }}</label><input id="ef-odoo" v-model="form.odoo_version" class="input" type="text"></div>
      <div v-if="docker"><label class="form-label" for="ef-tag">{{ $t('odooTagLabel') }}</label><input id="ef-tag" v-model="form.odoo_tag" class="input" type="text"></div>
      <div v-if="docker"><label class="form-label" for="ef-domain">{{ $t('domain') }}</label><input id="ef-domain" v-model="form.domain" class="input" type="text"></div>
      <div v-if="docker"><label class="form-label" for="ef-email">{{ $t('letsEncryptEmail') }}</label><input id="ef-email" v-model="form.email" class="input" type="text"></div>
      <div><label class="form-label" for="ef-path">{{ $t('remotePathLabel') }}</label><input id="ef-path" v-model="form.remote_path" class="input" type="text"></div>
      <div><label class="form-label" for="ef-dbuser">{{ $t('dbUserLabel') }}</label><input id="ef-dbuser" v-model="form.db_user" class="input" type="text"></div>
      <div><label class="form-label" for="ef-dbname">{{ $t('dbNameLabel') }}</label><input id="ef-dbname" v-model="form.db_name" class="input" type="text"></div>
      <div v-if="docker"><label class="form-label" for="ef-dbver">{{ $t('postgresqlVersionLabel') }}</label><input id="ef-dbver" v-model="form.db_version" class="input" type="text"></div>
      <div v-if="docker"><label class="form-label" for="ef-profile">{{ $t('pgProfileLabel') }}</label>
        <select id="ef-profile" v-model="form.pg_profile" class="input"><option v-for="p in ['small', 'medium', 'large']" :key="p" :value="p">{{ p }}</option></select></div>
      <div v-if="form.use_gitman"><label class="form-label" for="ef-gitman">{{ $t('gitmanConfigLabel') }}</label><input id="ef-gitman" v-model="form.gitman_config" class="input" type="text" placeholder="gitman.yaml"></div>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:18px;margin:14px 0;font-size:13px;color:var(--mu);">
      <label style="display:flex;align-items:center;gap:6px;"><input type="checkbox" v-model="form.use_enterprise" style="accent-color:var(--br);"> {{ $t('useEnterpriseLabel') }}</label>
      <label style="display:flex;align-items:center;gap:6px;"><input type="checkbox" v-model="form.use_gitman" style="accent-color:var(--br);"> {{ $t('useGitmanLabel') }}</label>
      <label v-if="!docker" style="display:flex;align-items:center;gap:6px;"><input type="checkbox" v-model="form.proxy_mode" style="accent-color:var(--br);"> {{ $t('proxyModeLabel') }}</label>
    </div>
    <div style="display:flex;gap:10px;border-top:1px solid var(--ln);padding-top:12px;">
      <button type="button" class="btn btn-primary" :disabled="busy" @click="save">
        <span v-html="busy?I.spin:I.check" :class="busy?'spin':''"></span> {{ $t('saveChanges') }}
      </button>
      <button type="button" class="btn btn-ghost" :disabled="busy" @click="$emit('close')">{{ $t('cancel') }}</button>
    </div>
  </div>`
}

const Instances = {
  setup() {
    const inst  = ref([])
    const busy  = ref(true)
    const dry   = ref({})
    const deploying = ref(null)
    const deployUrl = ref('')
    const dbs   = ref([])
    const dbsError = ref('')
    const importSrc  = ref({})
    const importPath = ref({})
    const importing  = ref(null)
    const importUrl  = ref('')
    const installing = ref(null)
    const installUrl = ref('')
    const backupFirst = ref({})
    const logService = ref({})
    const backingUp = ref(null)
    const backupUrl = ref('')
    const opEnv = ref(null)
    const opUrl = ref('')
    const opLabel = ref('')
    const opRun = ref(0)
    const formEnv = ref('')
    const formInitial = ref(null)
    const missingEnvs = computed(() => ['stage', 'prod'].filter(e => !inst.value.some(i => i.env === e)))
    function openForm(env, initial) { formEnv.value = env; formInitial.value = initial }
    function closeForm() { formEnv.value = ''; formInitial.value = null }
    function onSaved() { closeForm(); load() }

    async function load() {
      busy.value = true
      try { const r = await api.get('/instances'); inst.value = r.instances||[] }
      catch(e) { notify(t('loadFailed'),'err') }
      try { const d = await api.get('/odoo/databases'); dbs.value = d.databases||[]; dbsError.value = d.error||'' }
      catch(e) { dbs.value = []; dbsError.value = e.message }
      finally { busy.value = false }
    }

    async function setSeed(i, db) {
      try {
        const r = await api.post('/instances/seed', { env: i.env, seed_database: db })
        if (r.ok) { i.seed_database = db; notify(t('seedSaved', { env: i.env })) }
        else notify(r.error||t('deployFailed'),'err')
      } catch(e) { notify(e.message,'err') }
      await load()
    }

    async function deploy(i) {
      const env = i.env
      const strict = !!i.seed_database || env === 'prod'
      if (!dry.value[env] &&
          !await ask({
            title: t('deployConfirmTitle', { env: env }),
            message: i.seed_database ? t('seedConfirmTyped', { db: i.seed_database, env: env })
              : strict ? t('prodDeployConfirm') : t('stageDeployConfirm', { env: env }),
            confirm: t('deploy'), danger: strict, typed: strict ? env : '',
          })) return
      deployUrl.value = '/ws/instance/deploy?env=' + encodeURIComponent(env) + '&dry_run=' + (dry.value[env] ? 'true' : 'false')
      deploying.value = env
      if (!dry.value[env]) window.addEventListener('beforeunload', warnBeforeUnload)
    }
    function onDeployDone(code) {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      const env = deploying.value
      if (code !== 0) notify(t('deployFailed'), 'err')
      else notify(dry.value[env] ? t('instanceDryRunCompleted', { env: env }) : t('instanceDeployCompleted', { env: env }))
      load()
    }
    function closeDeploy() {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      deploying.value = null; deployUrl.value = ''
    }

    const others = i => inst.value.filter(o => o.env !== i.env)
    function importSource(i) {
      if (i.env in importSrc.value) return importSrc.value[i.env]
      return others(i).length ? others(i)[0].env : ''
    }
    function canImport(i) {
      return !importing.value && !deploying.value && !installing.value && !backingUp.value && (importSource(i) !== '' || !!(importPath.value[i.env] || '').trim())
    }
    async function importDb(i) {
      const env = i.env
      const from = importSource(i)
      const file = (importPath.value[env] || '').trim()
      if (!dry.value[env] &&
          !await ask({
            title: t('importConfirmTitle', { env: env }), message: t('importConfirmTyped', { source: from || file, env: env }),
            confirm: t('importDatabase'), danger: true, typed: env,
          })) return
      const source = from ? 'from_env=' + encodeURIComponent(from) : 'file=' + encodeURIComponent(file)
      importUrl.value = '/ws/instance/import-db?env=' + encodeURIComponent(env) + '&' + source +
        '&dry_run=' + (dry.value[env] ? 'true' : 'false') + (backupFirst.value[env] ? '&backup=true' : '')
      importing.value = env
      if (!dry.value[env]) window.addEventListener('beforeunload', warnBeforeUnload)
    }
    async function installTraefik(i) {
      if (!await ask({
        title: t('traefikInstallTitle', { env: i.env }),
        message: t('traefikInstallConfirm', { host: i.host }),
        confirm: t('traefikInstall'),
      })) return
      installUrl.value = '/ws/instance/traefik?env=' + encodeURIComponent(i.env)
      installing.value = i.env
    }
    function onInstallDone(code) {
      notify(code === 0 ? t('traefikInstalled', { env: installing.value }) : t('traefikInstallFailed', { env: installing.value }), code === 0 ? 'ok' : 'err')
    }
    function closeInstall() { installing.value = null; installUrl.value = '' }
    function runOp(env, url, label) {
      opEnv.value = env; opUrl.value = url; opLabel.value = label; opRun.value++
    }
    function checkHealth(i) {
      runOp(i.env, '/ws/instance/health?env=' + encodeURIComponent(i.env), 'rkd instance health --env ' + i.env)
    }
    function showLogs(i) {
      const service = logService.value[i.env] || 'odoo'
      runOp(i.env, '/ws/instance/logs?env=' + encodeURIComponent(i.env) + '&service=' + service,
        'rkd instance logs --env ' + i.env + ' --service ' + service)
    }
    function closeOp() { opEnv.value = null; opUrl.value = '' }
    async function backup(i) {
      if (!await ask({
        title: t('instanceBackupTitle', { env: i.env }),
        message: t('instanceBackupConfirm', { env: i.env, host: i.host }),
        confirm: t('instanceBackup'),
      })) return
      backupUrl.value = '/ws/instance/backup?env=' + encodeURIComponent(i.env)
      backingUp.value = i.env
      window.addEventListener('beforeunload', warnBeforeUnload)
    }
    function onBackupDone(code) {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      notify(code === 0 ? t('instanceBackupDone', { env: backingUp.value }) : t('instanceBackupFailed', { env: backingUp.value }), code === 0 ? 'ok' : 'err')
    }
    function closeBackup() {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      backingUp.value = null; backupUrl.value = ''
    }
    function warnBeforeUnload(e) { e.preventDefault(); e.returnValue = '' }
    function onImportDone(code) {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      notify(code === 0 ? t('importCompleted', { env: importing.value }) : t('importFailed', { env: importing.value }), code === 0 ? 'ok' : 'err')
      load()
    }
    function closeImport() {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      importing.value = null; importUrl.value = ''
    }

    onUnmounted(() => window.removeEventListener('beforeunload', warnBeforeUnload))
    onActivated(load)
    return { inst, busy, deploying, deployUrl, onDeployDone, closeDeploy, dry, dbs, dbsError, load, deploy, setSeed, I,
             installing, installUrl, installTraefik, onInstallDone, closeInstall,
             formEnv, formInitial, missingEnvs, openForm, closeForm, onSaved,
             backupFirst, logService, backingUp, backupUrl, backup, onBackupDone, closeBackup,
             opEnv, opUrl, opLabel, opRun, checkHealth, showLogs, closeOp,
             importSrc, importPath, importing, importUrl, others, importSource, canImport, importDb, onImportDone, closeImport }
  },
  components: { DockerTerminal, EnvForm },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div><h2 class="page-title">{{ $t('instancesTitle') }}</h2><div class="page-sub">{{ $t('instancesSubtitle') }}</div></div>
      <div style="display:flex;gap:10px;">
        <button v-for="e in missingEnvs" :key="e" type="button" class="btn btn-primary" :disabled="!!formEnv" @click="openForm(e, null)">
          <span v-html="I.plus"></span> {{ $t('addEnvironment', { env: e }) }}
        </button>
        <button class="btn btn-ghost" @click="load" :disabled="busy">
          <span v-html="I.refresh" :class="busy?'spin':''"></span> {{ $t('refresh') }}
        </button>
      </div>
    </div>

    <EnvForm v-if="formEnv" :key="formEnv" :env="formEnv" :initial="formInitial" @saved="onSaved" @close="closeForm" />

    <div v-if="busy" style="text-align:center;padding:80px 0;color:var(--mu);">
      <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
    </div>

    <template v-else>
      <div v-if="!inst.length && !formEnv" class="card empty" style="border-style:dashed;">
        <div v-html="I.instances"></div>
        <h3>{{ $t('noInstancesConfigured') }}</h3>
        <p>{{ $t('configureDeploymentTargets') }}</p>
      </div>

      <div v-else style="display:grid;grid-template-columns:repeat(auto-fill,minmax(350px,1fr));gap:18px;">
        <div v-for="i in inst" :key="i.env" class="card" :style="{borderColor:i.env==='prod'?'rgba(var(--er-rgb),0.25)':'rgba(var(--br-rgb),0.3)'}">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;">
            <div style="display:flex;align-items:center;gap:9px;">
              <span v-html="I.instances" style="width:18px;height:18px;color:var(--lk);"></span>
              <span style="font-size:16px;font-weight:700;color:var(--tx);text-transform:capitalize;">{{ i.env }}</span>
            </div>
            <div style="display:flex;align-items:center;gap:8px;">
              <span class="badge" :class="i.env==='prod'?'badge-red':'badge-blue'">{{ i.env==='prod'?$t('production'):$t('staging') }}</span>
              <button type="button" class="btn btn-ghost btn-sm" :disabled="!!formEnv" @click="openForm(i.env, i)">{{ $t('edit') }}</button>
            </div>
          </div>

          <div style="display:grid;gap:7px;margin-bottom:18px;font-size:12px;">
            <div style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">{{ $t('host') }}</span><span style="color:var(--tx);font-family:monospace;">{{ i.host||'—' }}</span></div>
            <div v-if="i.domain" style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">{{ $t('domain') }}</span>
              <a :href="'https://'+i.domain" target="_blank" style="color:var(--lk);text-decoration:none;font-family:monospace;display:flex;align-items:center;gap:4px;">
                {{ i.domain }} <span v-html="I.ext" style="width:10px;height:10px;"></span>
              </a>
            </div>
            <div style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">Odoo</span><span style="color:var(--tx);">{{ i.odoo_version||'—' }}</span></div>
            <div style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">{{ $t('type') }}</span><span class="badge badge-gray">{{ i.type }}</span></div>
            <div style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">{{ $t('path') }}</span><span style="color:var(--mu);font-family:monospace;font-size:11px;">{{ i.remote_path||'—' }}</span></div>
            <div style="display:flex;gap:10px;align-items:center;">
              <label :for="'seed-'+i.env" style="color:var(--su);min-width:72px;">{{ $t('seedDatabase') }}</label>
              <select :id="'seed-'+i.env" class="input" :value="i.seed_database" @change="setSeed(i, $event.target.value)">
                <option value="">{{ $t('seedNone') }}</option>
                <option v-if="i.seed_database && !dbs.includes(i.seed_database)" :value="i.seed_database">{{ i.seed_database }}</option>
                <option v-for="d in dbs" :key="d" :value="d">{{ d }}</option>
              </select>
            </div>
            <div v-if="dbsError" :title="dbsError" style="color:var(--mu);font-size:11px;margin-left:82px;">{{ $t('startProjectToListDbs') }}</div>
          </div>

          <div style="border-top:1px solid var(--ln);padding-top:14px;display:flex;align-items:center;gap:10px;">
            <button @click="deploy(i)" class="btn btn-primary" :disabled="!!deploying || !!importing || !!installing || !!backingUp">
              <span v-html="deploying===i.env?I.spin:I.deploy" :class="deploying===i.env?'spin':''"></span>
              {{ deploying===i.env?$t('deployingEllipsis'):$t('deploy') }}
            </button>
            <label style="display:flex;align-items:center;gap:6px;font-size:12px;color:var(--mu);cursor:pointer;">
              <input type="checkbox" v-model="dry[i.env]" style="accent-color:var(--br);"> {{ $t('dryRun') }}
            </label>
            <button v-if="i.type==='docker'" type="button" class="btn btn-ghost" style="margin-left:auto;" :disabled="!!deploying || !!importing || !!installing || !!backingUp" @click="installTraefik(i)">
              <span v-html="installing===i.env?I.spin:I.globe" :class="installing===i.env?'spin':''"></span> {{ $t('traefikInstall') }}
            </button>
          </div>

          <div style="border-top:1px solid var(--ln);margin-top:14px;padding-top:14px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <button type="button" class="btn btn-ghost" @click="checkHealth(i)">{{ $t('instanceHealth') }}</button>
            <select class="input" style="width:auto;" :aria-label="$t('instanceLogsService')" :value="logService[i.env]||'odoo'" @change="logService[i.env] = $event.target.value">
              <option v-for="s in ['odoo', 'db']" :key="s" :value="s">{{ s }}</option>
            </select>
            <button type="button" class="btn btn-ghost" @click="showLogs(i)">{{ $t('instanceLogs') }}</button>
            <button type="button" class="btn btn-ghost" style="margin-left:auto;" :disabled="!!deploying || !!importing || !!installing || !!backingUp" @click="backup(i)">
              <span v-if="backingUp===i.env" v-html="I.spin" class="spin"></span> {{ $t('instanceBackup') }}
            </button>
          </div>

          <div style="border-top:1px solid var(--ln);margin-top:14px;padding-top:14px;display:grid;gap:8px;">
            <div style="display:flex;align-items:center;gap:10px;">
              <select :id="'import-src-'+i.env" class="input" :value="importSource(i)" @change="importSrc[i.env] = $event.target.value" :disabled="!!importing">
                <option value="">{{ $t('importFromFile') }}</option>
                <option v-for="o in others(i)" :key="o.env" :value="o.env">{{ $t('importFromEnv', { env: o.env }) }}</option>
              </select>
              <button @click="importDb(i)" class="btn btn-ghost" :disabled="!canImport(i)">
                <span v-html="importing===i.env?I.spin:I.deploy" :class="importing===i.env?'spin':''"></span>
                {{ $t('importDatabase') }}
              </button>
            </div>
            <input v-if="importSource(i)===''" v-model="importPath[i.env]" class="input" type="text" :aria-label="$t('importFilePath')" :placeholder="$t('importFilePath')" :disabled="!!importing">
            <label style="display:flex;align-items:center;gap:6px;font-size:12px;color:var(--mu);cursor:pointer;">
              <input type="checkbox" v-model="backupFirst[i.env]" :disabled="!!importing" style="accent-color:var(--br);"> {{ $t('importBackupFirst') }}
            </label>
          </div>
        </div>
      </div>
    </template>

    <div v-if="deploying" style="margin-top:14px;">
      <DockerTerminal :key="deployUrl" :url="deployUrl" :label="'rkd instance deploy --env '+deploying" @done="onDeployDone" @close="closeDeploy" />
    </div>
    <div v-if="importing" style="margin-top:14px;">
      <DockerTerminal :key="importUrl" :url="importUrl" :label="'rkd instance import-db --env '+importing" @done="onImportDone" @close="closeImport" />
    </div>
    <div v-if="installing" style="margin-top:14px;">
      <DockerTerminal :key="installUrl" :url="installUrl" :label="'rkd instance traefik --env '+installing" @done="onInstallDone" @close="closeInstall" />
    </div>
    <div v-if="backingUp" style="margin-top:14px;">
      <DockerTerminal :key="backupUrl" :url="backupUrl" :label="'rkd instance backup create --env '+backingUp" @done="onBackupDone" @close="closeBackup" />
    </div>
    <div v-if="opEnv" style="margin-top:14px;">
      <DockerTerminal :key="opRun" :url="opUrl" :label="opLabel" @close="closeOp" />
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   SERVICES
══════════════════════════════════════════════════════════════════════════ */
const Services = {
  setup() {
    const mail = ref({ enabled:false, running:false, smtp_port:null, web_port:null })
    const traefik = ref({ enabled:false, mode:null, domain:null, override_exists:false })
    const busy = ref(true)
    const mailBusy = ref(false)
    const traefikBusy = ref(false)
    const dbs = ref([])
    const mailDb = ref('')
    const dbQuery = () => mailDb.value ? '?db=' + encodeURIComponent(mailDb.value) : ''

    async function loadMail() {
      try { mail.value = await api.get('/mail/status' + dbQuery()) } catch (e) { notify(t('loadFailed'), 'err') }
    }

    async function load() {
      busy.value = true
      try {
        try { dbs.value = (await api.get('/odoo/databases')).databases || [] } catch (e) { dbs.value = [] }
        if (!dbs.value.includes(mailDb.value)) mailDb.value = ''
        const [m,t] = await Promise.all([api.get('/mail/status' + dbQuery()), api.get('/traefik/status')])
        mail.value = m; traefik.value = t
      } catch(e) { notify(t('loadFailed'),'err') }
      finally { busy.value = false }
    }

    async function toggleMail() {
      mailBusy.value = true
      try {
        const r = await api.post((mail.value.enabled ? '/mail/off' : '/mail/on') + dbQuery())
        if (r.ok) { notify(mail.value.enabled ? t('mailpitDisabled') : t('mailpitEnabled')); await load() }
        else notify(r.error||t('failed'),'err')
      } catch(e) { notify(e.message,'err') }
      finally { mailBusy.value = false; loadProjectContext() }
    }

    async function traefikOff() {
      traefikBusy.value = true
      try {
        const r = await api.post('/traefik/off')
        if (r.ok) { notify(t('traefikDisabled')); await load() }
        else notify(r.error||t('failed'),'err')
      } catch(e) { notify(e.message,'err') }
      finally { traefikBusy.value = false; loadProjectContext() }
    }

    const traefikForm = ref({ mode: 'local', domain: 'myodoo.local', email: '' })
    const traefikOnBusy = ref(false)

    async function traefikOn() {
      traefikOnBusy.value = true
      try {
        const r = await api.post('/traefik/on', traefikForm.value)
        if (r.ok) { notify(t('traefikEnabled')); await load() }
        else notify(r.error||t('failed'),'err')
      } catch(e) { notify(e.message,'err') }
      finally { traefikOnBusy.value = false; loadProjectContext() }
    }

    onActivated(load)
    return { mail, traefik, busy, mailBusy, traefikBusy, traefikForm, traefikOnBusy, dbs, mailDb, loadMail, load, toggleMail, traefikOff, traefikOn, I }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div><h2 class="page-title">{{ $t('servicesTitle') }}</h2><div class="page-sub">{{ $t('servicesSubtitle') }}</div></div>
      <button class="btn btn-ghost" @click="load" :disabled="busy">
        <span v-html="I.refresh" :class="busy?'spin':''"></span> {{ $t('refresh') }}
      </button>
    </div>

    <div v-if="busy" style="text-align:center;padding:80px 0;color:var(--mu);">
      <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
    </div>

    <div v-else style="display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:18px;">

      <!-- Mailpit -->
      <div class="card" :style="{borderColor:mail.enabled?'rgba(var(--ok-rgb),0.3)':''}">
        <div style="display:flex;align-items:flex-start;justify-content:space-between;margin-bottom:16px;">
          <div style="display:flex;align-items:center;gap:10px;">
            <div style="width:38px;height:38px;background:rgba(var(--br-rgb),0.15);border-radius:10px;display:flex;align-items:center;justify-content:center;">
              <span v-html="I.mail" style="width:18px;height:18px;color:var(--lk);"></span>
            </div>
            <div>
              <div style="font-size:15px;font-weight:700;color:var(--tx);">Mailpit</div>
              <div style="font-size:12px;color:var(--mu);">{{ $t('localSmtpTesting') }}</div>
            </div>
          </div>
          <label class="toggle" :style="mailBusy?'opacity:.5;pointer-events:none':''">
            <input type="checkbox" :checked="mail.enabled" @change="toggleMail">
            <span class="toggle-track"></span>
          </label>
        </div>

        <div style="display:grid;gap:7px;margin-bottom:16px;font-size:12px;">
          <div style="display:flex;gap:10px;align-items:center;"><span style="color:var(--su);min-width:72px;">{{ $t('service') }}</span><span class="badge" :class="mail.enabled?'badge-green':'badge-gray'">{{ mail.enabled?$t('enabled'):$t('disabled') }}</span></div>
          <div style="display:flex;gap:10px;align-items:center;"><span style="color:var(--su);min-width:72px;">{{ $t('container') }}</span>
            <div style="display:flex;align-items:center;gap:6px;"><span class="dot" :class="mail.running?'dot-green':'dot-red'"></span><span style="color:var(--mu);">{{ mail.running?$t('runningState'):$t('stoppedState') }}</span></div>
          </div>
          <div style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">SMTP</span><span style="color:var(--tx);font-family:monospace;">{{ mail.enabled && mail.smtp_port ? ':' + mail.smtp_port : '—' }}</span></div>
          <div style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">{{ $t('webUiLabel') }}</span><span style="color:var(--tx);font-family:monospace;">{{ mail.enabled && mail.web_port ? ':' + mail.web_port : '—' }}</span></div>
          <div v-if="dbs.length > 1" style="display:flex;gap:10px;align-items:center;">
            <label for="mail-db" style="color:var(--su);min-width:72px;">{{ $t('mailDatabase') }}</label>
            <select id="mail-db" v-model="mailDb" class="input" @change="loadMail">
              <option value="">{{ $t('mailChooseDatabase') }}</option>
              <option v-for="d in dbs" :key="d" :value="d">{{ d }}</option>
            </select>
          </div>
          <div v-if="mail.mail_server" style="display:flex;gap:10px;align-items:center;"><span style="color:var(--su);min-width:72px;">{{ $t('mailServerLabel') }}</span>
            <span class="badge" :class="mail.mail_server==='active'?'badge-green':'badge-gray'">{{ mail.mail_server==='active' ? $t('mailServerActive') : mail.mail_server==='archived' ? $t('mailServerArchived') : $t('mailServerMissing') }}</span></div>
          <div v-else-if="mail.db_error" style="color:var(--mu);">{{ mail.db_error }}</div>
          <div v-if="mail.outranking && mail.outranking.length" role="alert"><span class="badge badge-yellow" style="white-space:normal;text-transform:none;letter-spacing:0;font-size:12px;">{{ $t('mailOutranked', { names: mail.outranking.join(', ') }) }}</span></div>
          <div v-else-if="mail.other_servers && mail.other_servers.length" style="color:var(--mu);">{{ $t('mailFromFilterNote') }}</div>
        </div>

        <div style="border-top:1px solid var(--ln);padding-top:12px;">
          <a v-if="mail.running && mail.web_port" :href="'http://localhost:' + mail.web_port" target="_blank" class="btn btn-ghost" style="text-decoration:none;">
            <span v-html="I.ext"></span> {{ $t('openMailpit') }}
          </a>
        </div>
      </div>

      <!-- Traefik -->
      <div class="card" :style="{borderColor:traefik.enabled?'rgba(var(--br-rgb),0.35)':''}">
        <div style="display:flex;align-items:flex-start;justify-content:space-between;margin-bottom:16px;">
          <div style="display:flex;align-items:center;gap:10px;">
            <div style="width:38px;height:38px;background:rgba(var(--br-rgb),0.15);border-radius:10px;display:flex;align-items:center;justify-content:center;">
              <span v-html="I.globe" style="width:18px;height:18px;color:var(--lk);"></span>
            </div>
            <div>
              <div style="font-size:15px;font-weight:700;color:var(--tx);">Traefik</div>
              <div style="font-size:12px;color:var(--mu);">{{ $t('reverseProxyHttps') }}</div>
            </div>
          </div>
          <span class="badge" :class="traefik.enabled?'badge-green':'badge-gray'">{{ traefik.enabled?$t('active'):$t('inactive') }}</span>
        </div>

        <div style="display:grid;gap:7px;margin-bottom:16px;font-size:12px;">
          <div style="display:flex;gap:10px;align-items:center;"><span style="color:var(--su);min-width:72px;">{{ $t('mode') }}</span>
            <span v-if="traefik.mode" class="badge" :class="traefik.mode==='production'?'badge-purple':'badge-blue'">{{ traefik.mode }}</span>
            <span v-else style="color:var(--su);">{{ $t('notConfigured') }}</span>
          </div>
          <div v-if="traefik.domain" style="display:flex;gap:10px;"><span style="color:var(--su);min-width:72px;">{{ $t('domain') }}</span><span style="color:var(--tx);font-family:monospace;">{{ traefik.domain }}</span></div>
          <div style="display:flex;gap:10px;align-items:center;"><span style="color:var(--su);min-width:72px;">{{ $t('override') }}</span><span class="badge" :class="traefik.override_exists?'badge-green':'badge-gray'">{{ traefik.override_exists?$t('present'):$t('notFound') }}</span></div>
        </div>

        <div v-if="traefik.enabled && traefik.mode==='local' && traefik.guide" style="margin-bottom:16px;font-size:12px;display:grid;gap:6px;">
          <div style="color:var(--mu);">{{ $t('guideIntro', { domain: traefik.guide.domain }) }}</div>
          <div style="color:var(--su);">{{ $t('guideStepLinux') }}</div>
          <div class="code-block" style="margin-top:0;display:block;padding:8px 12px;font-size:12px;white-space:pre-wrap;word-break:break-all;">{{ traefik.guide.linux }}</div>
          <template v-if="traefik.guide.wsl">
            <div style="color:var(--su);">{{ $t('guideStepWindows', { path: traefik.guide.windows_hosts }) }}</div>
            <div class="code-block" style="margin-top:0;display:block;padding:8px 12px;font-size:12px;white-space:pre-wrap;word-break:break-all;">{{ traefik.guide.windows }}</div>
          </template>
          <div style="color:var(--su);">{{ $t('guideVerify', { domain: traefik.guide.domain }) }}</div>
        </div>

        <div style="border-top:1px solid var(--ln);padding-top:12px;">
          <button v-if="traefik.enabled" @click="traefikOff" class="btn btn-danger" :disabled="traefikBusy">
            <span v-html="traefikBusy?I.spin:I.x" :class="traefikBusy?'spin':''"></span> {{ $t('disableTraefik') }}
          </button>
          <div v-else style="font-size:12px;">
            <div style="display:grid;gap:9px;margin-bottom:12px;">
              <div>
                <label style="color:var(--mu);display:block;margin-bottom:4px;">{{ $t('mode') }}</label>
                <select v-model="traefikForm.mode" class="input" style="width:auto;">
                  <option value="local">{{ $t('localHttpOption') }}</option>
                  <option value="production">{{ $t('productionHttpsOption') }}</option>
                </select>
              </div>
              <div>
                <label style="color:var(--mu);display:block;margin-bottom:4px;">{{ $t('domain') }}</label>
                <input v-model="traefikForm.domain" class="input" placeholder="myodoo.local" />
              </div>
              <div v-if="traefikForm.mode==='production'">
                <label style="color:var(--mu);display:block;margin-bottom:4px;">{{ $t('letsEncryptEmail') }}</label>
                <input v-model="traefikForm.email" type="email" class="input" placeholder="you@example.com" />
              </div>
            </div>
            <button @click="traefikOn" class="btn btn-primary btn-sm" :disabled="traefikOnBusy">
              <span v-html="traefikOnBusy?I.spin:I.globe" :class="traefikOnBusy?'spin':''"></span>
              {{ traefikOnBusy ? $t('enablingEllipsis') : $t('enableTraefik') }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   DEPLOY
══════════════════════════════════════════════════════════════════════════ */
const Deploy = {
  components: { DockerTerminal },
  setup() {
    const targets    = ref([])
    const busy       = ref(true)
    const depBusy    = ref({})
    const running    = ref(null)
    const runUrl     = ref('')
    const valBusy    = ref(false)
    const validation = ref(null)
    const output     = ref('')
    const initForm   = ref({ target_name:'', host:'', user:'ubuntu', ssh_port:22, ssh_key:'', deployment_type:'docker' })
    const adding     = ref(false)
    const initBusy   = ref(false)
    const sshKeys    = ref([])
    const available  = ref([])
    const picking    = ref('')
    const selected   = ref({})
    const skipBackup = ref({})
    const skipValidation = ref({})

    async function togglePicker(target) {
      picking.value = picking.value === target ? '' : target
      if (!selected.value[target]) selected.value[target] = []
      if (!picking.value || available.value.length) return
      try { available.value = ((await api.get('/modules')).modules || []).filter(m => m.installable).map(m => m.name) }
      catch (e) { notify(t('loadFailed'), 'err') }
    }

    function defaultName() {
      return ['production', 'staging'].find(n => !targets.value.some(x => x.name === n)) || ''
    }
    function openAdd() { initForm.value.target_name = defaultName(); adding.value = true }

    async function load() {
      busy.value = true
      try {
        const [t,k] = await Promise.all([api.get('/deploy/targets'), api.get('/setup/ssh-keys')])
        targets.value = t.targets||[]; sshKeys.value = k.keys||[]
        if (!initForm.value.target_name) initForm.value.target_name = defaultName()
        if (!initForm.value.ssh_key && sshKeys.value.length) initForm.value.ssh_key = '~/.ssh/' + sshKeys.value[0]
      } catch { notify(t('loadFailed'),'err') }
      finally { busy.value = false }
    }
    async function deployTarget(target) {
      const names = selected.value[target] || []
      const ok = await ask({
        title: t('deployConfirmTitle', { env: target }),
        message: names.length ? t('deployModulesConfirm', { target: target, modules: names.join(', ') }) : t('deployTargetConfirm', { target: target }),
        confirm: t('deploy'),
      })
      if (!ok) return
      output.value = ''
      runUrl.value = '/ws/deploy/run?target=' + encodeURIComponent(target) + '&modules=' + encodeURIComponent(names.join(',')) +
        '&skip_backup=' + !!skipBackup.value[target] + '&skip_validation=' + !!skipValidation.value[target]
      running.value = target
      window.addEventListener('beforeunload', warnBeforeUnload)
    }
    function warnBeforeUnload(e) { e.preventDefault(); e.returnValue = '' }
    function onRunDone(code) {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      notify(code === 0 ? t('deployTargetDone', { target: running.value }) : t('failed'), code === 0 ? 'ok' : 'err')
    }
    function closeRun() {
      window.removeEventListener('beforeunload', warnBeforeUnload)
      running.value = null; runUrl.value = ''
    }
    async function checkTarget(target) {
      const k = target; depBusy.value[k] = true; output.value = ''
      try {
        const r = await api.post('/deploy/check', { target })
        output.value = r.ok ? '✓ '+t('dryRunPrefixOutput')+t('deployDoneOutput')+(r.message||'') : '✗ '+(r.error||t('failed'))
        r.ok ? notify(t('dryRunTargetDone', { target: target })) : notify(r.error||t('failed'),'err')
      } catch(e) { notify(e.message,'err'); output.value = '✗ '+e.message }
      finally { delete depBusy.value[k] }
    }
    async function validate() {
      valBusy.value = true; validation.value = null
      try {
        const r = await api.post('/deploy/validate')
        validation.value = r
        r.ok ? notify(t('allModulesValid', {count: r.total})) : notify(t('validationErrorsFound'),'err')
      } catch(e) { notify(e.message,'err') }
      finally { valBusy.value = false }
    }
    async function addTarget() {
      initBusy.value = true
      try {
        const name = initForm.value.target_name
        const r = await api.post('/deploy/targets', { ...initForm.value, ssh_port: Number(initForm.value.ssh_port) })
        if (r.ok) { notify(t('targetAdded', { target: name })); adding.value = false; initForm.value.target_name = ''; await load() }
        else notify(r.error||t('failed'),'err')
      } catch(e) { notify(e.message,'err') }
      finally { initBusy.value = false }
    }
    async function removeTarget(name) {
      const ok = await ask({
        title: t('removeTargetTitle', { target: name }),
        message: t('removeTargetConfirm', { target: name }),
        confirm: t('removeTarget'),
        danger: true,
        typed: name,
      })
      if (!ok) return
      try {
        const r = await api.del('/deploy/targets/' + encodeURIComponent(name))
        if (r.ok) { notify(t('targetRemoved', { target: name })); await load() }
        else notify(r.error||t('failed'),'err')
      } catch(e) { notify(e.message,'err') }
    }
    onActivated(load)
    onUnmounted(() => window.removeEventListener('beforeunload', warnBeforeUnload))
    return { targets, busy, depBusy, valBusy, validation, output, initForm, initBusy, sshKeys, load,
             available, picking, selected, skipBackup, skipValidation, togglePicker, deployTarget, checkTarget, running, runUrl, onRunDone, closeRun, validate, addTarget, removeTarget, adding, openAdd, I }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div><h2 class="page-title">{{ $t('deployTitle') }}</h2><div class="page-sub">{{ $t('deploySubtitle') }}</div></div>
      <div style="display:flex;gap:10px;">
        <button v-if="targets.length && !adding" class="btn btn-primary" @click="openAdd">{{ $t('addTarget') }}</button>
        <button class="btn btn-ghost" @click="validate" :disabled="valBusy">
          <span v-html="valBusy?I.spin:I.check" :class="valBusy?'spin':''"></span> {{ $t('validateModules') }}
        </button>
        <button class="btn btn-ghost" @click="load" :disabled="busy">
          <span v-html="I.refresh" :class="busy?'spin':''"></span> {{ $t('refresh') }}
        </button>
      </div>
    </div>

    <div v-if="validation" class="card" :style="{borderColor:validation.ok?'rgba(var(--ok-rgb),0.3)':'rgba(var(--er-rgb),0.3)',marginBottom:'20px'}">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">
        <span v-html="validation.ok?I.check:I.warn" :style="{width:'16px',height:'16px',color:validation.ok?'var(--ok)':'var(--er)',flexShrink:0}"></span>
        <span style="font-size:14px;font-weight:600;color:var(--tx);">{{ validation.ok ? $t('allModulesValid', {count: validation.total}) : $t('validationErrors') }}</span>
      </div>
      <div v-if="!validation.ok" style="font-size:12px;color:var(--er);">
        <div v-for="(errs,mod) in validation.errors" :key="mod" style="margin-bottom:3px;">
          <span style="color:var(--wn);font-family:monospace;">{{ mod }}</span>: <span v-for="e in errs" :key="e">{{ e }} </span>
        </div>
      </div>
    </div>

    <div v-if="busy" style="text-align:center;padding:80px 0;color:var(--mu);">
      <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
    </div>

    <template v-else>
      <div v-if="!targets.length || adding" class="card" style="max-width:600px;margin-bottom:20px;">
        <div style="font-size:14px;font-weight:700;color:var(--tx);margin-bottom:14px;display:flex;align-items:center;gap:8px;">
          <span v-html="I.deploy" style="width:16px;height:16px;color:var(--lk);flex-shrink:0;"></span> {{ $t('addTargetTitle') }}
        </div>
        <div style="font-size:12px;color:var(--mu);margin-bottom:14px;" v-html="$t('addTargetDesc')"></div>
        <div style="display:grid;gap:11px;">
          <div><label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('targetNameLabel') }}</label>
            <input v-model="initForm.target_name" class="input" :placeholder="$t('targetNamePlaceholder')" /></div>
          <div style="display:grid;grid-template-columns:1fr 80px;gap:10px;">
            <div><label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('hostIpLabel') }}</label>
              <input v-model="initForm.host" class="input" :placeholder="$t('hostIpPlaceholder')" /></div>
            <div><label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('sshPortLabel') }}</label>
              <input v-model="initForm.ssh_port" type="number" class="input" placeholder="22" /></div>
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
            <div><label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('userLabel') }}</label>
              <input v-model="initForm.user" class="input" :placeholder="$t('userPlaceholder')" /></div>
            <div><label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('deploymentLabel') }}</label>
              <select v-model="initForm.deployment_type" class="input"><option value="docker">docker</option><option value="native">native</option></select></div>
          </div>
          <div v-if="sshKeys.length"><label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('sshKeyFromDir') }}</label>
            <select v-model="initForm.ssh_key" class="input">
              <option v-for="k in sshKeys" :key="k" :value="'~/.ssh/' + k">{{ k }}</option>
              <option v-if="initForm.ssh_key && !sshKeys.some(k => '~/.ssh/' + k === initForm.ssh_key)" :value="initForm.ssh_key">{{ initForm.ssh_key }}</option>
            </select></div>
          <div v-else><label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">{{ $t('sshKeyPathLabel') }}</label>
            <input v-model="initForm.ssh_key" class="input" :placeholder="$t('sshKeyPathPlaceholder')" />
            <div style="font-size:11px;color:var(--mu);margin-top:5px;" v-html="$t('noSshKeysFoundHint')"></div></div>
        </div>
        <div style="margin-top:14px;border-top:1px solid var(--ln);padding-top:12px;">
          <button @click="addTarget" class="btn btn-primary" :disabled="initBusy">
            <span v-html="initBusy?I.spin:I.play" :class="initBusy?'spin':''"></span>
            {{ initBusy ? $t('creatingEllipsis') : $t('addTargetButton') }}
          </button>
          <button v-if="adding" type="button" class="btn btn-ghost" style="margin-left:8px;" :disabled="initBusy" @click="adding = false">{{ $t('cancel') }}</button>
        </div>
      </div>

      <div v-if="targets.length" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:18px;margin-bottom:20px;">
        <div v-for="t in targets" :key="t.name" class="card" style="border-color:rgba(var(--br-rgb),0.3);">
          <div style="display:flex;align-items:center;gap:9px;margin-bottom:12px;">
            <span v-html="I.deploy" style="width:17px;height:17px;color:var(--lk);flex-shrink:0;"></span>
            <span style="font-size:15px;font-weight:700;color:var(--tx);">{{ t.name }}</span>
            <span class="badge badge-blue" style="margin-left:auto;">{{ t.type }}</span>
          </div>
          <div style="font-size:12px;margin-bottom:14px;">
            <div style="display:flex;gap:10px;"><span style="color:var(--su);min-width:48px;">{{ $t('host') }}</span><span style="color:var(--tx);font-family:monospace;">{{ t.host||'—' }}</span></div>
          </div>
          <div style="border-top:1px solid var(--ln);padding-top:12px;display:flex;flex-wrap:wrap;gap:8px;">
            <button @click="deployTarget(t.name)" class="btn btn-primary btn-sm" :disabled="!!running">
              <span v-html="running===t.name?I.spin:I.deploy" :class="running===t.name?'spin':''"></span> {{ $t('deploy') }}
            </button>
            <button @click="checkTarget(t.name)" class="btn btn-ghost btn-sm" :disabled="depBusy[t.name]">
              <span v-html="depBusy[t.name]?I.spin:I.play" :class="depBusy[t.name]?'spin':''"></span> {{ $t('dryRun') }}
            </button>
            <button type="button" class="btn btn-ghost btn-sm" :aria-expanded="picking===t.name" @click="togglePicker(t.name)">
              {{ $t('chooseModules') }}<template v-if="(selected[t.name]||[]).length"> ({{ selected[t.name].length }})</template>
            </button>
            <button type="button" class="btn btn-ghost btn-sm" style="margin-left:auto;" :disabled="targets.length===1"
                    :title="targets.length===1 ? $t('removeLastTargetHint') : ''" @click="removeTarget(t.name)">{{ $t('removeTarget') }}</button>
          </div>
          <div v-if="picking===t.name" style="margin-top:12px;display:grid;gap:6px;font-size:13px;">
            <div style="color:var(--mu);font-size:12px;">{{ $t('chooseModulesHint') }}</div>
            <div v-if="!available.length" style="color:var(--su);">{{ $t('noModulesFound') }}</div>
            <div style="display:grid;gap:4px;max-height:180px;overflow-y:auto;">
              <label v-for="m in available" :key="m" style="display:flex;align-items:center;gap:7px;color:var(--tx);">
                <input type="checkbox" :value="m" v-model="selected[t.name]" style="accent-color:var(--br);"> <span style="font-family:monospace;">{{ m }}</span>
              </label>
            </div>
          </div>
          <div style="margin-top:12px;display:flex;flex-wrap:wrap;gap:14px;font-size:12px;color:var(--mu);">
            <label style="display:flex;align-items:center;gap:6px;"><input type="checkbox" v-model="skipBackup[t.name]" style="accent-color:var(--br);"> {{ $t('skipBackup') }}</label>
            <label style="display:flex;align-items:center;gap:6px;"><input type="checkbox" v-model="skipValidation[t.name]" style="accent-color:var(--br);"> {{ $t('skipValidation') }}</label>
          </div>
        </div>
      </div>

      <div v-if="running" style="margin-bottom:20px;">
        <DockerTerminal :key="runUrl" :url="runUrl" :label="'rkd deploy run -t '+running" @done="onRunDone" @close="closeRun" />
      </div>

      <div v-if="output" class="card-flat">
        <div class="log-term" style="height:auto;min-height:60px;max-height:260px;overflow-y:auto;white-space:pre-wrap;">{{ output }}</div>
      </div>
    </template>
  </div>`
}

const HistoryTab = {
  setup() {
    const entries = ref([])
    const limit = ref(20)
    const target = ref('')
    const busy = ref(true)
    const targets = computed(() => [...new Set(entries.value.map(e => e.target).filter(Boolean))].sort())
    const shown = computed(() => target.value ? entries.value.filter(e => e.target === target.value) : entries.value)
    const fmt = v => v ? new Date(v).toLocaleString(lang.value) : ''
    const outcomeClass = o => o === 'success' ? 'badge-green' : o === 'failed' ? 'badge-red' : o === 'partial' ? 'badge-yellow' : 'badge-gray'
    async function load() {
      busy.value = true
      try { entries.value = (await api.get('/deploy/history?limit=' + limit.value)).entries || [] }
      catch (e) { notify(t('loadFailed'), 'err') }
      finally { busy.value = false }
    }
    watch(limit, load)
    onActivated(load)
    return { limit, target, busy, targets, shown, fmt, outcomeClass, load, I }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div><h2 class="page-title">{{ $t('tabHistory') }}</h2><div class="page-sub">{{ $t('historySubtitle') }}</div></div>
      <div style="display:flex;gap:10px;align-items:center;">
        <select class="input" style="width:auto;" v-model="target" :aria-label="$t('deployTarget')">
          <option value="">{{ $t('historyAllTargets') }}</option>
          <option v-for="x in targets" :key="x" :value="x">{{ x }}</option>
        </select>
        <select class="input" style="width:auto;" v-model.number="limit" :aria-label="$t('historyShow')">
          <option :value="20">{{ $t('historyLast', { count: 20 }) }}</option>
          <option :value="50">{{ $t('historyLast', { count: 50 }) }}</option>
          <option :value="0">{{ $t('historyAll') }}</option>
        </select>
        <button type="button" class="btn btn-ghost" @click="load" :disabled="busy">
          <span v-html="I.refresh" :class="busy?'spin':''"></span> {{ $t('refresh') }}
        </button>
      </div>
    </div>
    <div v-if="!busy && !shown.length" class="card empty" style="border-style:dashed;">
      <div v-html="I.logs"></div>
      <h3>{{ $t('historyEmpty') }}</h3>
    </div>
    <div v-else-if="shown.length" class="card" style="overflow-x:auto;">
      <table class="table">
        <thead><tr>
          <th>{{ $t('deployWhen') }}</th><th>{{ $t('deployScope') }}</th><th>{{ $t('deployTarget') }}</th><th>{{ $t('status') }}</th>
          <th>{{ $t('historyModules') }}</th><th>{{ $t('deployCommit') }}</th><th>{{ $t('historyMessage') }}</th>
        </tr></thead>
        <tbody>
          <tr v-for="(e, n) in shown" :key="n">
            <td style="font-size:12px;color:var(--mu);white-space:nowrap;">{{ fmt(e.started_at) }}</td>
            <td>{{ e.kind }}</td>
            <td style="font-weight:600;">{{ e.target }}</td>
            <td><span class="badge" :class="outcomeClass(e.outcome)">{{ e.outcome }}</span></td>
            <td>{{ (e.modules || []).length }}</td>
            <td style="font-family:monospace;font-size:12px;color:var(--mu);">{{ (e.commit||'').slice(0,8) }}</td>
            <td style="font-size:12px;color:var(--mu);">{{ e.message }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   SHARE — pack the project into a ZIP
══════════════════════════════════════════════════════════════════════════ */
const Share = {
  setup() {
    const status   = ref({ project_exists: false, shared_json_found: false })
    const packForm = ref({ include_db: true, output_path: '', db_name: '' })
    const packBusy = ref(false)
    const output   = ref('')
    const busy     = ref(true)
    const dbs      = ref([])

    async function load() {
      busy.value = true
      try { status.value = await api.get('/pack/status') }
      catch (e) { /* the status cards stay at their defaults */ }
      try { dbs.value = (await api.get('/odoo/databases')).databases || [] }
      catch (e) { dbs.value = [] }
      finally { busy.value = false }
    }
    async function pack() {
      packBusy.value = true; output.value = ''
      try {
        const body = { include_db: packForm.value.include_db }
        if (packForm.value.output_path) body.output_path = packForm.value.output_path
        if (packForm.value.db_name) body.db_name = packForm.value.db_name
        const r = await api.post('/pack/pack', body)
        output.value = [r.stdout, r.stderr].filter(Boolean).join('\n')
        if (!r.ok) notify(r.stderr || t('packFailed'), 'err')
        else if (r.stderr) notify(r.stderr.split('\n')[0], 'err')
        else notify(t('packCompleted'))
        if (r.ok) await load()
      } finally { packBusy.value = false }
    }
    onActivated(load)
    return { status, packForm, packBusy, output, busy, dbs, pack, I }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div><h2 class="page-title">{{ $t('packTitle') }}</h2><div class="page-sub">{{ $t('packSubtitle') }}</div></div>
    </div>

    <div v-if="busy" style="text-align:center;padding:80px 0;color:var(--mu);">
      <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
    </div>

    <div v-else style="display:grid;gap:20px;max-width:680px;">
      <div class="card">
        <div style="font-size:14px;font-weight:700;color:var(--tx);margin-bottom:14px;display:flex;align-items:center;gap:8px;">
          <span v-html="I.pack" style="width:16px;height:16px;color:var(--lk);flex-shrink:0;"></span> {{ $t('packEnvironment') }}
        </div>
        <div style="font-size:12px;color:var(--mu);margin-bottom:12px;">{{ $t('packEnvironmentDesc') }}</div>
        <div style="display:grid;gap:11px;margin-bottom:14px;">
          <label style="display:flex;align-items:center;gap:7px;font-size:13px;color:var(--mu);cursor:pointer;">
            <input type="checkbox" v-model="packForm.include_db" style="accent-color:var(--br);"> {{ $t('includeDbBackup') }}
          </label>
          <div>
            <label for="pack-output" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('outputPathLabel') }}</label>
            <input id="pack-output" v-model="packForm.output_path" class="input" :placeholder="$t('outputPathPlaceholder')" />
          </div>
          <div v-if="packForm.include_db && dbs.length > 1">
            <label for="pack-db" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('databaseNameLabel') }}</label>
            <select id="pack-db" v-model="packForm.db_name" class="input">
              <option value="">{{ $t('selectDatabase') }}</option>
              <option v-for="d in dbs" :key="d" :value="d">{{ d }}</option>
            </select>
          </div>
        </div>
        <button @click="pack" class="btn btn-primary" :disabled="packBusy || !status.project_exists || (packForm.include_db && dbs.length > 1 && !packForm.db_name)">
          <span v-html="packBusy?I.spin:I.pack" :class="packBusy?'spin':''"></span>
          {{ packBusy ? $t('packingEllipsis') : $t('packButton') }}
        </button>
      </div>

      <div v-if="output" class="card-flat">
        <div class="log-term" style="height:auto;min-height:80px;max-height:280px;overflow-y:auto;white-space:pre-wrap;">{{ output }}</div>
      </div>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   DIR PICKER — pick a folder on the host (modal over /api/workspace/browse)
══════════════════════════════════════════════════════════════════════════ */
const DirPicker = {
  props: { start: { type: String, default: '' } },
  emits: ['choose', 'close'],
  setup(props, { emit }) {
    const path = ref('')
    const parent = ref('')
    const dirs = ref([])
    const busy = ref(false)
    const box = ref(null)

    async function open(target) {
      busy.value = true
      try {
        const r = await api.post('/workspace/browse', { path: target })
        if (r.error) { notify(r.error, 'err'); return }
        path.value = r.path; parent.value = r.parent || ''; dirs.value = r.dirs || []
      } catch (e) { notify(e.message, 'err') }
      finally { busy.value = false }
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); emit('close') }
    }
    onMounted(() => { open(props.start); nextTick(() => box.value && box.value.focus()) })
    return { path, parent, dirs, busy, box, open, onKey, name: p => p.split('/').filter(Boolean).pop() || p, I }
  },
  template: `
  <div class="dialog-backdrop" @mousedown.self="$emit('close')" @keydown="onKey">
    <div ref="box" tabindex="-1" class="dialog card" role="dialog" aria-modal="true" aria-labelledby="picker-title" style="max-width:520px;">
      <h2 id="picker-title" class="dialog-title">{{ $t('chooseFolder') }}</h2>
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px;">
        <button type="button" class="btn btn-ghost btn-sm" :disabled="busy || !parent || parent===path" @click="open(parent)">{{ $t('parentFolder') }}</button>
        <code style="font-size:12px;color:var(--tx);word-break:break-all;">{{ path }}</code>
      </div>
      <div class="picker-list">
        <button type="button" v-for="d in dirs" :key="d" class="picker-item" @click="open(d)">
          <span v-html="I.folder" style="width:14px;height:14px;color:var(--lk);flex-shrink:0;"></span>{{ name(d) }}
        </button>
        <div v-if="!dirs.length && !busy" style="color:var(--su);font-size:12px;padding:10px;">{{ $t('noSubfolders') }}</div>
      </div>
      <div class="dialog-actions">
        <button type="button" class="btn btn-ghost" @click="$emit('close')">{{ $t('cancel') }}</button>
        <button type="button" class="btn btn-primary" :disabled="!path" @click="$emit('choose', path)">{{ $t('chooseThisFolder') }}</button>
      </div>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   OPEN SHARED ZIP — extract a packed environment into a new folder and restore it
══════════════════════════════════════════════════════════════════════════ */
const OpenZip = {
  components: { DirPicker },
  emits: ['close'],
  setup(props, { emit }) {
    const zipPath = ref('')
    const baseDir = ref('')
    const name = ref('')
    const picking = ref(false)
    const busy = ref(false)
    const dest = ref('')
    const info = ref(null)
    const useSsh = ref(false)
    const sshKey = ref('')
    const noRestore = ref(false)
    const rebuild = ref(false)
    const error = ref('')

    const stem = computed(() => (zipPath.value.split('/').pop() || '').replace(/\.zip$/i, ''))
    const target = computed(() => name.value.trim() || stem.value)
    onMounted(async () => {
      const w = await loadWorkspace().catch(() => null)
      baseDir.value = effectiveDirs()[0] || (w && w.home) || ''
    })

    async function extract() {
      busy.value = true; error.value = ''
      try {
        const r = await api.post('/workspace/extract', { zip_path: zipPath.value.trim(), base_dir: baseDir.value, name: name.value.trim() })
        if (!r.ok) { error.value = r.error || t('failed'); return }
        dest.value = r.path
        info.value = await api.get('/pack/unpack-info', r.path)
        useSsh.value = !!(info.value.meta && info.value.meta.uses_private_repos)
        sshKey.value = (info.value.ssh_keys && info.value.ssh_keys.length) ? info.value.ssh_keys[0] : ''
      } catch (e) { error.value = e.message }
      finally { busy.value = false }
    }
    async function restore() {
      const ok = await ask({ title: t('restoreTitle'), message: t('restoreMessage', { name: target.value }), confirm: t('startUnpack') })
      if (!ok) return
      busy.value = true; error.value = ''
      try {
        const r = await api.post('/pack/unpack', {
          use_ssh: useSsh.value, ssh_key: useSsh.value && sshKey.value ? sshKey.value : null,
          restore: !noRestore.value, build: rebuild.value,
        }, dest.value)
        if (!r.ok) { error.value = [r.stdout, r.stderr].filter(Boolean).join('\n') || t('unpackFailed'); return }
        notify(t('unpackCompleted'))
        addScanDir(baseDir.value)
        emit('close')
        go({ name: 'project', project: dest.value, tab: 'summary' })
      } catch (e) { error.value = e.message }
      finally { busy.value = false }
    }
    function onKey(e) { if (e.key === 'Escape' && !picking.value) { e.preventDefault(); emit('close') } }
    return { zipPath, baseDir, name, picking, busy, info, useSsh, sshKey, noRestore, rebuild, error, stem, extract, restore, onKey, I }
  },
  template: `
  <div class="dialog-backdrop" @keydown="onKey">
    <div class="dialog card" role="dialog" aria-modal="true" aria-labelledby="openzip-title" style="max-width:560px;max-height:90vh;overflow-y:auto;">
      <h2 id="openzip-title" class="dialog-title">{{ $t('openSharedZip') }}</h2>
      <template v-if="!info">
        <div style="display:grid;gap:12px;">
          <div>
            <label for="zip-path" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('zipPathLabel') }}</label>
            <input id="zip-path" v-model="zipPath" class="input" style="font-family:monospace;font-size:12px;" :placeholder="$t('zipPathPlaceholder')" />
          </div>
          <div>
            <label for="zip-base" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('destinationFolder') }}</label>
            <div style="display:flex;gap:8px;">
              <input id="zip-base" v-model="baseDir" class="input" style="font-family:monospace;font-size:12px;" />
              <button type="button" class="btn btn-ghost btn-sm" @click="picking=true">{{ $t('chooseFolder') }}</button>
            </div>
          </div>
          <div>
            <label for="zip-name" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('projectNameLabel') }}</label>
            <input id="zip-name" v-model="name" class="input" :placeholder="stem" />
          </div>
        </div>
        <div v-if="error" role="alert" style="color:var(--er);font-size:12px;margin-top:12px;white-space:pre-wrap;">{{ error }}</div>
        <div class="dialog-actions">
          <button type="button" class="btn btn-ghost" @click="$emit('close')">{{ $t('cancel') }}</button>
          <button type="button" class="btn btn-primary" :disabled="busy || !zipPath.trim() || !baseDir" @click="extract">
            <span v-html="busy?I.spin:I.pack" :class="busy?'spin':''"></span> {{ $t('extractZip') }}
          </button>
        </div>
      </template>
      <template v-else>
        <div v-if="info.meta && info.meta.project_name" style="font-size:12px;color:var(--mu);display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:12px;">
          <div>{{ $t('project') }}: <span style="color:var(--tx);">{{ info.meta.project_name }}</span></div>
          <div>Odoo: <span style="color:var(--tx);">{{ info.meta.odoo_version }}</span></div>
          <div>{{ $t('editionLabel') }}: <span style="color:var(--tx);">{{ info.meta.odoo_edition||'Community' }}</span></div>
          <div>{{ $t('dbBackupLabel') }}: <span :style="{color: info.meta.has_db_backup?'var(--ok)':'var(--gy)'}">{{ info.meta.has_db_backup?$t('included'):$t('notIncluded') }}</span></div>
        </div>
        <div style="font-size:13px;color:var(--mu);line-height:1.7;">
          <div>{{ $t('odooPortLabel') }}: <code>{{ info.suggested_ports.odoo_port }}</code> <span v-if="info.port_conflicts.odoo_port" class="badge badge-yellow">{{ $t('portMoved') }}</span></div>
          <div>{{ $t('vscodeDebugPortLabel') }}: <code>{{ info.suggested_ports.vsc_port }}</code> <span v-if="info.port_conflicts.vsc_port" class="badge badge-yellow">{{ $t('portMoved') }}</span></div>
          <div v-if="info.project && info.project.conflict">{{ $t('projectRenamed', { name: info.project.suggested_name }) }}</div>
        </div>
        <div v-if="info.meta && info.meta.uses_private_repos" style="margin-top:12px;">
          <label style="display:flex;align-items:center;gap:8px;font-size:13px;color:var(--tx);margin-bottom:8px;">
            <input type="checkbox" v-model="useSsh" style="accent-color:var(--br);"> {{ $t('usesPrivateRepositories') }}
          </label>
          <select v-if="useSsh" v-model="sshKey" class="input" :aria-label="$t('sshKeyFromDirShort')">
            <option value="">{{ $t('selectAKeyOption') }}</option>
            <option v-for="k in info.ssh_keys" :key="k" :value="k">{{ k }}</option>
          </select>
        </div>
        <div style="margin-top:12px;display:grid;gap:6px;font-size:13px;color:var(--tx);">
          <label style="display:flex;align-items:center;gap:8px;"><input type="checkbox" v-model="noRestore" style="accent-color:var(--br);"> {{ $t('unpackNoRestore') }}</label>
          <label style="display:flex;align-items:center;gap:8px;"><input type="checkbox" v-model="rebuild" style="accent-color:var(--br);"> {{ $t('unpackRebuild') }}</label>
        </div>
        <div v-if="error" role="alert" style="color:var(--er);font-size:12px;margin-top:12px;white-space:pre-wrap;">{{ error }}</div>
        <div class="dialog-actions">
          <button type="button" class="btn btn-ghost" :disabled="busy" @click="$emit('close')">{{ $t('cancel') }}</button>
          <button type="button" class="btn btn-primary" :disabled="busy || (useSsh && !sshKey)" @click="restore">
            <span v-html="busy?I.spin:I.play" :class="busy?'spin':''"></span> {{ busy ? $t('unpackingEllipsis') : $t('startUnpack') }}
          </button>
        </div>
      </template>
      <DirPicker v-if="picking" :start="baseDir" @choose="p => { baseDir = p; picking = false }" @close="picking=false" />
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   NEW PROJECT WIZARD — four steps over the home screen
══════════════════════════════════════════════════════════════════════════ */
const NewProjectWizard = {
  components: { DirPicker },
  setup() {
    const step = ref(1)
    const baseDir = ref('')
    const rawName = ref('')
    const picking = ref(false)
    const catalog = ref({ profiles: [], releases: [] })
    const selected = ref('')
    const values = ref({ odoo_version: '', odoo_edition: 'Community', db_version: '' })
    const options = ref({ odoo_port: 8069, vsc_port: 8888, admin_passwd: 'admin', restart: 'unless-stopped', ssh_key_name: '' })
    const portOk = ref({})
    const sshKeys = ref([])
    const busy = ref(false)
    const error = ref('')
    const createdDir = ref('')
    const box = ref(null)

    const name = computed(() => rawName.value.trim().toLowerCase().replace(/\s+/g, '-'))
    const nameChanged = computed(() => name.value !== rawName.value.trim() && !!name.value)
    const nameValid = computed(() => /^[a-z0-9][a-z0-9._-]*$/.test(name.value))
    const profile = computed(() => catalog.value.profiles.find(p => p.name === selected.value))
    const release = computed(() => catalog.value.releases.find(r => r.odoo_version === values.value.odoo_version))
    const pgOptions = computed(() => release.value ? release.value.postgres_supported : [])
    const canNext = computed(() => {
      if (step.value === 1) return !!baseDir.value && nameValid.value
      if (step.value === 2) return !!selected.value && !!values.value.odoo_version && !!values.value.db_version
      return true
    })
    const files = ['Dockerfile', 'docker-compose.yaml', 'config/odoo.conf', '.vscode/launch.json', '.gitignore']

    function pick(p) {
      selected.value = p.name
      values.value = { odoo_version: p.odoo_version, odoo_edition: p.edition, db_version: p.db_version }
      options.value = { ...options.value, odoo_port: p.odoo_port, vsc_port: p.vsc_port, restart: p.restart }
    }
    function pickCustom() {
      selected.value = 'custom'
      const first = catalog.value.releases[0]
      if (first && !values.value.odoo_version) values.value = { ...values.value, odoo_version: first.odoo_version, db_version: first.postgres_recommended }
    }
    function syncPostgres() {
      if (release.value && !release.value.postgres_supported.includes(values.value.db_version)) values.value.db_version = release.value.postgres_recommended
    }
    async function checkPort(field) {
      try { portOk.value = { ...portOk.value, [field]: (await api.get('/setup/port/check?port=' + Number(options.value[field]))).available } }
      catch (e) { portOk.value = { ...portOk.value, [field]: null } }
    }
    async function suggestPort(field) {
      try { options.value[field] = (await api.get('/setup/port/suggest?start=' + Number(options.value[field]))).port } catch (e) { /* keeps the typed port */ }
      await checkPort(field)
    }
    async function next() {
      error.value = ''
      if (step.value === 2 && !sshKeys.value.length) {
        try { sshKeys.value = (await api.get('/setup/ssh-keys')).keys || [] } catch (e) { /* optional */ }
      }
      step.value += 1
      if (step.value === 3) { checkPort('odoo_port'); checkPort('vsc_port') }
      nextTick(() => { if (box.value) box.value.focus() })
    }
    function back() { error.value = ''; step.value -= 1 }
    function close() { go({ name: 'home' }) }
    function onKey(e) {
      if (e.key === 'Escape' && !picking.value) { e.preventDefault(); close(); return }
      trapTab(e, box.value)
    }

    async function create() {
      busy.value = true; error.value = ''
      try {
        if (!createdDir.value) {
          const made = await api.post('/workspace/mkdir', { name: name.value, base_dir: baseDir.value })
          if (!made.ok) { error.value = made.error || t('failedToCreateDirectory'); return }
          createdDir.value = made.path
        }
        const dir = createdDir.value
        const sc = await api.post('/setup/scaffold', { template: 'basic', force: true }, dir)
        if (!sc.ok) { error.value = t('wizardFailedAt', { dir: dir, reason: sc.error || '' }); return }
        const r = await api.post('/setup/init', {
          project_name: name.value, odoo_version: values.value.odoo_version, odoo_edition: values.value.odoo_edition,
          db_version: values.value.db_version, admin_passwd: options.value.admin_passwd,
          odoo_port: Number(options.value.odoo_port), vsc_port: Number(options.value.vsc_port), restart: options.value.restart,
          use_private_repos: !!options.value.ssh_key_name, ssh_key_name: options.value.ssh_key_name || null,
        }, dir)
        if (!r.ok) { error.value = t('wizardFailedAt', { dir: dir, reason: r.error || '' }); return }
        addScanDir(baseDir.value)
        notify(t('projectInitialized'))
        go({ name: 'project', project: dir, tab: 'summary' })
      } catch (e) { error.value = e.message }
      finally { busy.value = false }
    }

    onMounted(async () => {
      const w = await loadWorkspace().catch(() => null)
      baseDir.value = effectiveDirs()[0] || (w && w.home) || ''
      try { catalog.value = await api.get('/setup/profiles') } catch (e) { notify(t('loadFailed'), 'err') }
      nextTick(() => { if (box.value) box.value.focus() })
    })

    return {
      step, baseDir, rawName, name, nameChanged, nameValid, picking, catalog, selected, values, options, portOk, sshKeys, busy, error,
      box, profile, pgOptions, canNext, files, pick, pickCustom, syncPostgres, checkPort, suggestPort, next, back,
      close, onKey, create, I,
    }
  },
  template: `
  <div class="dialog-backdrop" @keydown="onKey">
    <div ref="box" tabindex="-1" class="dialog card wizard" role="dialog" aria-modal="true" aria-labelledby="wizard-title">
      <h1 id="wizard-title" class="dialog-title">{{ $t('newProject') }}</h1>
      <ol class="wizard-steps" :aria-label="$t('wizardSteps')">
        <li v-for="n in 4" :key="n" :class="{ active: step===n, done: step>n }" :aria-current="step===n ? 'step' : null">{{ n }}. {{ [$t('wizardStepLocation'), $t('wizardStepProfile'), $t('wizardStepOptions'), $t('wizardStepSummary')][n-1] }}</li>
      </ol>

      <div v-if="step===1" style="display:grid;gap:12px;">
        <div>
          <label for="wiz-base" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('destinationFolder') }}</label>
          <div style="display:flex;gap:8px;">
            <input id="wiz-base" v-model="baseDir" class="input" style="font-family:monospace;font-size:12px;" />
            <button type="button" class="btn btn-ghost btn-sm" @click="picking=true">{{ $t('chooseFolder') }}</button>
          </div>
        </div>
        <div>
          <label for="wiz-name" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('projectNameLabel') }}</label>
          <input id="wiz-name" v-model="rawName" class="input" style="font-family:monospace;" :placeholder="$t('newProjectNamePlaceholder')" />
          <div v-if="nameChanged" style="font-size:11px;color:var(--wn);margin-top:4px;">{{ $t('nameNormalized', { name: name }) }}</div>
          <div v-if="name && !nameValid" role="alert" style="font-size:11px;color:var(--er);margin-top:4px;">{{ $t('nameInvalid') }}</div>
        </div>
        <div v-if="name && nameValid" style="font-size:11px;color:var(--su);">{{ $t('willCreate') }} <code>{{ baseDir }}/{{ name }}</code></div>
      </div>

      <div v-else-if="step===2">
        <div class="profile-grid" role="group" :aria-label="$t('wizardStepProfile')">
          <button type="button" v-for="p in catalog.profiles" :key="p.name" class="profile-opt" :class="{ on: selected===p.name }" :aria-pressed="selected===p.name" @click="pick(p)">
            <span style="font-weight:700;">{{ p.name }}</span>
            <span style="font-size:11px;color:var(--mu);">{{ 'Odoo ' + p.odoo_version + ' · ' + p.edition + ' · PG ' + p.db_version }}</span>
            <span v-if="p.golden" class="badge badge-green" style="align-self:flex-start;">{{ $t('profileGolden') }}</span>
          </button>
          <button type="button" class="profile-opt" :class="{ on: selected==='custom' }" :aria-pressed="selected==='custom'" @click="pickCustom">
            <span style="font-weight:700;">{{ $t('profileCustom') }}</span>
            <span style="font-size:11px;color:var(--mu);">{{ $t('profileCustomDesc') }}</span>
          </button>
        </div>
        <div v-if="selected==='custom'" style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;margin-top:14px;">
          <div>
            <label for="wiz-odoo" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('odooVersionLabel') }}</label>
            <select id="wiz-odoo" v-model="values.odoo_version" class="input" @change="syncPostgres">
              <option v-for="r in catalog.releases" :key="r.odoo_version" :value="r.odoo_version">{{ r.odoo_version }}</option>
            </select>
          </div>
          <div>
            <label for="wiz-edition" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('editionLabel') }}</label>
            <select id="wiz-edition" v-model="values.odoo_edition" class="input">
              <option v-for="ed in ['Community', 'Enterprise']" :key="ed" :value="ed">{{ ed }}</option>
            </select>
          </div>
          <div>
            <label for="wiz-pg" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('postgresqlVersionLabel') }}</label>
            <select id="wiz-pg" v-model="values.db_version" class="input">
              <option v-for="v in pgOptions" :key="v" :value="v">{{ v }}</option>
            </select>
          </div>
        </div>
        <ul v-if="profile && profile.notes.length" style="margin-top:12px;font-size:12px;color:var(--mu);padding-left:18px;line-height:1.6;">
          <li v-for="n in profile.notes" :key="n">{{ n }}</li>
        </ul>
      </div>

      <div v-else-if="step===3" style="display:grid;gap:12px;">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
          <div v-for="f in ['odoo_port','vsc_port']" :key="f">
            <label :for="'wiz-'+f" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ f==='odoo_port' ? $t('odooPortLabel') : $t('vscodeDebugPortLabel') }}</label>
            <div style="display:flex;gap:6px;">
              <input :id="'wiz-'+f" v-model="options[f]" type="number" class="input" @blur="checkPort(f)" />
              <button type="button" class="btn btn-ghost btn-sm" @click="suggestPort(f)">{{ $t('suggestPort') }}</button>
            </div>
            <div v-if="portOk[f]===false" style="font-size:11px;color:var(--er);margin-top:3px;">{{ $t('portInUse') }}</div>
            <div v-if="portOk[f]===true" style="font-size:11px;color:var(--ok);margin-top:3px;">{{ $t('available') }}</div>
          </div>
        </div>
        <div>
          <label for="wiz-pass" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('masterPasswordLabel') }}</label>
          <input id="wiz-pass" v-model="options.admin_passwd" type="password" class="input" autocomplete="new-password" />
        </div>
        <div>
          <label for="wiz-restart" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('restartPolicyLabel') }}</label>
          <select id="wiz-restart" v-model="options.restart" class="input">
            <option value="unless-stopped">{{ $t('restartUnlessStoppedOption') }}</option>
            <option value="always">{{ $t('restartAlwaysOption') }}</option>
            <option value="no">{{ $t('restartNoOption') }}</option>
          </select>
        </div>
        <div v-if="sshKeys.length">
          <label for="wiz-ssh" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('sshKeyFromDir') }}</label>
          <select id="wiz-ssh" v-model="options.ssh_key_name" class="input">
            <option value="">{{ $t('noneOption') }}</option>
            <option v-for="k in sshKeys" :key="k" :value="k">{{ k }}</option>
          </select>
        </div>
      </div>

      <div v-else>
        <dl class="wizard-summary">
          <dt>{{ $t('destinationFolder') }}</dt><dd><code>{{ baseDir }}/{{ name }}</code></dd>
          <dt>Odoo</dt><dd>{{ values.odoo_version }} · {{ values.odoo_edition }}</dd>
          <dt>{{ 'PostgreSQL' }}</dt><dd>{{ values.db_version }}</dd>
          <dt>{{ $t('odooPortLabel') }}</dt><dd>{{ options.odoo_port }}</dd>
          <dt>{{ $t('vscodeDebugPortLabel') }}</dt><dd>{{ options.vsc_port }}</dd>
          <dt>{{ $t('restartPolicyLabel') }}</dt><dd>{{ options.restart }}</dd>
          <dt>{{ $t('sshKeyFromDir') }}</dt><dd>{{ options.ssh_key_name || $t('noneOption') }}</dd>
        </dl>
        <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:var(--su);margin:12px 0 6px;">{{ $t('wizardFiles') }}</div>
        <ul style="font-family:monospace;font-size:12px;color:var(--mu);padding-left:18px;line-height:1.7;">
          <li v-for="f in files" :key="f">{{ f }}</li>
        </ul>
      </div>

      <div v-if="error" role="alert" style="color:var(--er);font-size:12px;margin-top:12px;white-space:pre-wrap;">{{ error }}</div>
      <div class="dialog-actions">
        <button type="button" class="btn btn-ghost" :disabled="busy" @click="close">{{ $t('cancel') }}</button>
        <button v-if="step>1" type="button" class="btn btn-ghost" :disabled="busy" @click="back">{{ $t('wizardBack') }}</button>
        <button v-if="step<4" type="button" class="btn btn-primary" :disabled="!canNext" @click="next">{{ $t('wizardNext') }}</button>
        <button v-else type="button" class="btn btn-primary" :disabled="busy" @click="create">
          <span v-html="busy?I.spin:I.rocket" :class="busy?'spin':''"></span> {{ busy ? $t('creatingEllipsis') : $t('wizardCreate') }}
        </button>
      </div>
      <DirPicker v-if="picking" :start="baseDir" @choose="p => { baseDir = p; picking = false }" @close="picking=false" />
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   HOME — one card per project found in the scanned folders
══════════════════════════════════════════════════════════════════════════ */
const Home = {
  components: { DockerTerminal, DirPicker, OpenZip },
  setup() {
    const filter = ref('all')
    const query = ref('')
    const picking = ref(false)
    const zipOpen = ref(false)
    const ops = ref({})

    const visible = computed(() => {
      const q = query.value.trim().toLowerCase()
      return cards.value.filter(c => {
        const state = cardState(c)
        if (filter.value === 'running' && state !== 'running' && state !== 'partial') return false
        if (filter.value === 'stopped' && state !== 'stopped') return false
        return !q || c.name.toLowerCase().includes(q) || c.path.toLowerCase().includes(q)
      })
    })
    const filters = computed(() => [
      { id: 'all', label: t('filterAll') }, { id: 'running', label: t('filterRunning') }, { id: 'stopped', label: t('filterStopped') },
    ])
    const dirs = computed(() => effectiveDirs())

    const STATE_BADGE = { running: 'badge-green', partial: 'badge-yellow', stopped: 'badge-gray', nodocker: 'badge-red', nodata: 'badge-gray' }
    function stateLabel(c) {
      return {
        running: t('statusRunning'), partial: t('statePartial'), stopped: t('statusStopped'),
        nodocker: t('stateNoDocker'), nodata: t('stateNoData'),
      }[cardState(c)]
    }
    function servicesLine(c) {
      const services = c.services || []
      return services.length
        ? t('servicesUpCount', { up: services.filter(s => s.running).length, total: services.length })
        : t('servicesUpCount', { up: c.running || 0, total: c.containers || 0 })
    }
    function extras(c) {
      const parts = []
      if (c.has_instances) parts.push(t('cardInstances'))
      const last = c.last_deployment
      if (last) parts.push(t('cardLastDeploy', { outcome: last.outcome, date: new Date(last.started_at).toLocaleDateString(lang.value) }))
      if (c.mailpit) parts.push('Mailpit')
      if (c.traefik) parts.push('Traefik')
      return parts.join(' · ')
    }

    function runOp(c, op) { ops.value = { ...ops.value, [c.path]: op } }
    function closeOp(c) {
      const { [c.path]: _gone, ...rest } = ops.value
      ops.value = rest
    }
    function start(c) { runOp(c, 'up') }
    async function stop(c) {
      const ok = await ask({ title: t('stopProjectTitle', { name: c.name }), message: t('stopProjectMessage'), confirm: t('stop') })
      if (ok) runOp(c, 'stop')
    }
    async function opDone(c, code) {
      const op = ops.value[c.path]
      try {
        const summary = await api.get('/project/summary', c.path)
        if (summary && !summary.error) Object.assign(c, summary, { summary_error: '' })
      } catch (e) { /* the card keeps its previous data */ }
      notify(code === 0 ? t('cardOpDone', { name: c.name, op: op }) : t('cardOpFailed', { name: c.name, op: op }), code === 0 ? 'ok' : 'err')
      if (code === 0) setTimeout(() => closeOp(c), 1800)
    }
    function openOdooOf(c) { window.open('http://localhost:' + c.odoo_port, '_blank', 'noopener') }

    async function addDir(path) {
      picking.value = false
      addScanDir(path)
      scanning.value = true
      try { mergeCards(await discoverDirs([path])) } finally { scanning.value = false }
    }
    function removeDir(path) {
      scanDirs.value = scanDirs.value.filter(d => d !== path)
      writeScanDirs(scanDirs.value)
      refreshCards()
    }

    onMounted(() => { if (!scanning.value && !cards.value.length) refreshCards() })
    return {
      cards, visible, filters, filter, query, scanning, dirs, scanDirs, picking, zipOpen, ops, workspace,
      stateLabel, servicesLine, extras, cardState, STATE_BADGE, start, stop, opDone, closeOp, openOdooOf,
      addDir, removeDir, refresh: refreshCards, hashFor: projectHash, I,
    }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header">
      <div>
        <h1 class="page-title">{{ $t('projectsTitle') }}</h1>
        <div class="page-sub">{{ $t('projectsSubtitle') }}</div>
      </div>
      <button class="btn btn-ghost" @click="refresh" :disabled="scanning">
        <span v-html="scanning?I.spin:I.refresh" :class="scanning?'spin':''"></span>
        {{ scanning ? $t('scanningEllipsis') : $t('scan') }}
      </button>
    </div>

    <div class="home-toolbar">
      <input v-model="query" type="search" class="input" style="max-width:280px;" :placeholder="$t('searchProjects')" :aria-label="$t('searchProjects')" />
      <div class="filter-group" role="group" :aria-label="$t('filterProjects')">
        <button type="button" v-for="f in filters" :key="f.id" class="btn btn-sm" :class="filter===f.id ? 'btn-primary' : 'btn-ghost'"
                :aria-pressed="filter===f.id" @click="filter=f.id">{{ f.label }}</button>
      </div>
    </div>

    <div class="scan-dirs" :aria-label="$t('scannedFolders')" role="group">
      <span v-for="d in dirs" :key="d" class="scan-chip">
        <code :title="d">{{ d }}</code>
        <button v-if="scanDirs.includes(d)" type="button" class="notif-close" :aria-label="$t('removeFolder', { dir: d })" @click="removeDir(d)">✕</button>
      </span>
      <button type="button" class="btn btn-ghost btn-sm" @click="picking=true"><span v-html="I.plus"></span> {{ $t('scanFolder') }}</button>
      <button type="button" class="btn btn-ghost btn-sm" style="margin-left:auto;" @click="zipOpen=true"><span v-html="I.pack"></span> {{ $t('openSharedZip') }}</button>
    </div>
    <OpenZip v-if="zipOpen" @close="zipOpen=false" />

    <DirPicker v-if="picking" :start="workspace.home" @choose="addDir" @close="picking=false" />

    <div v-if="scanning && !cards.length" style="text-align:center;padding:60px 0;color:var(--mu);">
      <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
    </div>

    <div v-else class="cards">
      <article v-for="c in visible" :key="c.path" class="proj-card" :aria-label="c.name">
        <div class="proj-card-head">
          <h2 class="proj-name" :title="c.name">{{ c.name }}</h2>
          <span class="badge" :class="STATE_BADGE[cardState(c)]">{{ stateLabel(c) }}</span>
        </div>
        <div class="proj-path" :title="c.path">{{ c.path }}</div>
        <div v-if="!c.summary_error" class="chips">
          <span class="badge badge-blue" v-if="c.odoo_version">Odoo {{ c.odoo_version }}</span>
          <span class="badge" :class="c.odoo_edition==='Enterprise'?'badge-purple':'badge-gray'" v-if="c.odoo_edition">{{ c.odoo_edition }}</span>
          <span class="badge badge-gray" v-if="c.db_version">PG {{ c.db_version }}</span>
          <span class="badge badge-gray" v-if="c.odoo_port">:{{ c.odoo_port }}</span>
        </div>
        <div v-if="!c.summary_error" class="proj-meta">
          <div>{{ servicesLine(c) }}</div>
          <div v-if="extras(c)">{{ extras(c) }}</div>
        </div>
        <div v-else class="proj-meta">{{ c.summary_error }}</div>
        <DockerTerminal v-if="ops[c.path]" :key="c.path+ops[c.path]" compact :project="c.path" :url="'/ws/docker/'+ops[c.path]"
                        :label="'docker compose '+ops[c.path]" @done="code => opDone(c, code)" @close="closeOp(c)" />
        <div class="proj-actions">
          <button v-if="cardState(c)!=='running'" type="button" class="btn btn-ghost btn-sm" :disabled="!!ops[c.path] || cardState(c)==='nodocker'" @click="start(c)">
            <span v-html="I.play"></span> {{ $t('start') }}
          </button>
          <button v-if="cardState(c)==='running' || cardState(c)==='partial'" type="button" class="btn btn-ghost btn-sm" :disabled="!!ops[c.path]" @click="stop(c)">
            <span v-html="I.stop"></span> {{ $t('stop') }}
          </button>
          <button v-if="c.odoo_up" type="button" class="btn btn-ghost btn-sm" @click="openOdooOf(c)">
            <span v-html="I.ext"></span> {{ $t('openOdoo') }}
          </button>
          <a :href="hashFor(c.path)" class="btn btn-primary btn-sm" style="margin-left:auto;">{{ $t('enterProject') }}</a>
        </div>
      </article>
      <a href="#/new" class="proj-card proj-new">
        <span v-html="I.plus" style="width:22px;height:22px;"></span>
        <span>{{ $t('newProject') }}</span>
      </a>
    </div>

    <div v-if="!scanning && !cards.length" class="card empty" style="border-style:dashed;margin-top:16px;">
      <div v-html="I.compass"></div>
      <h3>{{ $t('noProjectsFound') }}</h3>
      <p v-html="$t('noProjectsFoundDesc')"></p>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   HELP & QUICK GUIDE
══════════════════════════════════════════════════════════════════════════ */
let helpCommands = null

const Help = {
  setup() {
    const commands = ref(helpCommands || [])
    const search = ref('')
    const failed = ref(false)
    const guide = computed(() => [
      { id: 'home', title: t('guideHomeTitle'), desc: t('guideHomeDesc'), chips: ['rkd up -d', 'rkd stop'] },
      { id: 'new', title: t('guideNewTitle'), desc: t('guideNewDesc'), chips: ['rkd scaffold', 'rkd init'] },
      { id: 'zip', title: t('guideZipTitle'), desc: t('guideZipDesc'), chips: ['rkd unpack'] },
      { id: 'summary', title: t('guideSummaryTitle'), desc: t('guideSummaryDesc'), chips: ['rkd status', 'rkd info'] },
      { id: 'containers', title: t('guideContainersTitle'), desc: t('guideContainersDesc'), chips: ['rkd up -d', 'rkd restart', 'rkd down', 'rkd logs'] },
      { id: 'modules', title: t('guideModulesTitle'), desc: t('guideModulesDesc'), chips: ['rkd gitman init', 'rkd deploy list-modules'] },
      { id: 'services', title: t('guideServicesTitle'), desc: t('guideServicesDesc'), chips: ['rkd mail on', 'rkd mail status', 'rkd traefik on', 'rkd traefik guide'] },
      { id: 'instances', title: t('guideInstancesTitle'), desc: t('guideInstancesDesc'), chips: ['rkd instance init', 'rkd instance deploy --env ENV', 'rkd instance import-db --env ENV --from-env ENV', 'rkd instance traefik --env ENV', 'rkd instance health --env ENV', 'rkd instance logs --env ENV', 'rkd instance backup create --env ENV', 'rkd instance backup restore --env ENV'] },
      { id: 'deploy', title: t('guideDeployTitle'), desc: t('guideDeployDesc'), chips: ['rkd deploy init', 'rkd deploy run -t TARGET', 'rkd deploy validate'] },
      { id: 'history', title: t('guideHistoryTitle'), desc: t('guideHistoryDesc'), chips: ['rkd deploy history'] },
      { id: 'share', title: t('guideShareTitle'), desc: t('guideShareDesc'), chips: ['rkd pack'] },
      { id: 'settings', title: t('guideSettingsTitle'), desc: t('guideSettingsDesc'), chips: ['rkd info', 'rkd ci init', 'rkd ci prepare'] }
    ])
    const shown = computed(() => {
      const q = search.value.trim().toLowerCase()
      if (!q) return commands.value
      return commands.value.filter(c => [c.name, ...c.aliases, c.help].some(v => v.toLowerCase().includes(q)))
    })
    onMounted(async () => {
      if (helpCommands) return
      try { helpCommands = (await api.get('/help/commands')).commands || []; commands.value = helpCommands }
      catch (e) { failed.value = true }
    })
    return { commands, search, failed, guide, shown, I }
  },
  template: `
  <div class="page fade-in">
    <div class="page-header" style="margin-bottom:24px;">
      <div>
        <h1 class="page-title">{{ $t('helpTitle') }}</h1>
        <div class="page-sub">{{ $t('helpSubtitle') }}</div>
      </div>
      <a href="https://rkd-docs.readthedocs.io" target="_blank" class="btn btn-ghost" style="text-decoration:none;flex-shrink:0;">
        <span v-html="I.ext"></span> {{ $t('fullDocs') }}
      </a>
    </div>

    <h2 class="section-title">{{ $t('helpGuideTitle') }}</h2>
    <div class="card-flat" style="margin-bottom:28px;">
      <div v-for="g in guide" :key="g.id" style="display:grid;grid-template-columns:minmax(120px,170px) 1fr;gap:16px;padding:14px 20px;border-bottom:1px solid var(--ln);">
        <div style="font-size:13px;font-weight:600;color:var(--tx);">{{ g.title }}</div>
        <div>
          <div style="font-size:12px;color:var(--mu);line-height:1.5;margin-bottom:7px;">{{ g.desc }}</div>
          <div style="display:flex;flex-wrap:wrap;gap:6px;">
            <code v-for="c in g.chips" :key="c" style="font-size:11px;background:var(--term-b);border:1px solid var(--term-ln);border-radius:5px;padding:3px 8px;color:var(--term-t);font-family:monospace;">{{ c }}</code>
          </div>
        </div>
      </div>
    </div>

    <h2 class="section-title">{{ $t('helpReferenceTitle') }}</h2>
    <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px;">
      <input v-model="search" type="search" class="input" style="max-width:340px;" :aria-label="$t('commandSearch')" :placeholder="$t('commandSearch')">
      <span v-if="commands.length" style="font-size:12px;color:var(--mu);" aria-live="polite">{{ $t('commandsShown', { shown: shown.length, total: commands.length }) }}</span>
      <span style="font-size:12px;color:var(--su);">{{ $t('commandReferenceNote') }}</span>
    </div>
    <div v-if="failed" role="alert" style="color:var(--er);font-size:13px;margin-bottom:12px;">{{ $t('commandsLoadFailed') }}</div>
    <div v-else-if="commands.length && !shown.length" style="color:var(--su);font-size:13px;margin-bottom:12px;">{{ $t('commandsNone') }}</div>
    <div v-if="shown.length" class="card-flat" style="margin-bottom:8px;overflow-x:auto;">
      <table class="table">
        <thead>
          <tr><th style="width:34%;">{{ $t('command') }}</th><th>{{ $t('description') }}</th></tr>
        </thead>
        <tbody>
          <tr v-for="c in shown" :key="c.name">
            <td style="vertical-align:top;">
              <div style="font-family:monospace;font-size:12px;color:var(--lk);white-space:nowrap;">{{ ['rkd', c.name, ...c.arguments].join(' ') }}</div>
              <div v-if="c.aliases.length" style="font-size:11px;color:var(--su);margin-top:3px;">{{ $t('commandAliases', { aliases: c.aliases.join(', ') }) }}</div>
            </td>
            <td style="font-size:12px;color:var(--mu);">
              <div>{{ c.help }}</div>
              <details v-if="c.options.length" style="margin-top:6px;">
                <summary style="cursor:pointer;color:var(--lk);">{{ $t('commandOptions', { count: c.options.length }) }}</summary>
                <div v-for="o in c.options" :key="o.opts.join()" style="display:flex;gap:10px;padding:3px 0;">
                  <code style="font-family:monospace;white-space:nowrap;color:var(--tx);">{{ o.opts.join(', ') }}</code>
                  <span>{{ o.help }}</span>
                </div>
              </details>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div style="text-align:center;padding:16px 0 4px;font-size:12px;color:var(--su);" v-html="$t('runHelpFooter')">
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   APP DIALOG — the one confirmation dialog, driven by ask()
══════════════════════════════════════════════════════════════════════════ */
const AppDialog = {
  setup() {
    const box = ref(null)
    const typedValue = ref('')
    let opener = null

    const canConfirm = computed(() => !dialog.value || !dialog.value.typed || typedValue.value === dialog.value.typed)

    function focusables() {
      return box.value ? [...box.value.querySelectorAll('button:not([disabled]), input')] : []
    }
    watch(dialog, (d, previous) => {
      if (d) {
        if (!previous) opener = document.activeElement
        typedValue.value = ''
        nextTick(() => { const items = focusables(); if (items.length) (d.typed ? items[0] : items[items.length - 1]).focus() })
      } else if (opener) {
        if (opener.focus) opener.focus()
        opener = null
      }
    })
    function close(value) {
      const d = dialog.value
      if (!d) return
      dialog.value = null
      d.resolve(value)
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); close(false); return }
      trapTab(e, box.value)
    }
    function submit() { if (canConfirm.value) close(true) }
    return { dialog, box, typedValue, canConfirm, close, onKey, submit }
  },
  template: `
  <div v-if="dialog" class="dialog-backdrop" @mousedown.self="close(false)" @keydown="onKey">
    <div ref="box" class="dialog card" role="dialog" aria-modal="true" aria-labelledby="dialog-title" aria-describedby="dialog-message">
      <h2 id="dialog-title" class="dialog-title">{{ dialog.title }}</h2>
      <p id="dialog-message" class="dialog-message">{{ dialog.message }}</p>
      <div v-if="dialog.typed" style="margin-top:14px;">
        <label for="dialog-typed" style="font-size:12px;color:var(--mu);display:block;margin-bottom:5px;">{{ $t('typeToConfirm', { value: dialog.typed }) }}</label>
        <input id="dialog-typed" v-model="typedValue" class="input" autocomplete="off" @keyup.enter="submit" />
      </div>
      <div class="dialog-actions">
        <button type="button" class="btn btn-ghost" @click="close(false)">{{ $t('cancel') }}</button>
        <button type="button" class="btn" :class="dialog.danger ? 'btn-danger' : 'btn-primary'" :disabled="!canConfirm" @click="submit">{{ dialog.confirm }}</button>
      </div>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   SETTINGS — read-only view of the project's generated configuration
══════════════════════════════════════════════════════════════════════════ */
const SettingsTab = {
  setup() {
    const info = ref(null)
    const ci = ref({ workflow_exists: false, modules: [], warning: '', error: '' })
    const ciLoaded = ref(false)
    const ciForm = ref({ install_trigger: 'pull_request', force: false })
    const ciBusy = ref('')
    const ciOutput = ref('')
    const triggers = ['pull_request', 'push', 'manual', 'never']
    async function load() {
      try { info.value = await api.get('/project') } catch (e) { notify(t('loadFailed'), 'err') }
      loadCi()
    }
    async function loadCi() {
      try { ci.value = await api.get('/ci'); ciLoaded.value = true } catch (e) { notify(t('loadFailed'), 'err') }
    }
    async function runCi(action) {
      ciBusy.value = action; ciOutput.value = ''
      try {
        const r = action === 'init' ? await api.post('/ci/init', ciForm.value) : await api.post('/ci/prepare')
        ciOutput.value = r.output || r.error || ''
        notify(r.ok ? (action === 'init' ? t('ciWorkflowDone') : t('ciPrepareDone')) : (r.error || t('failed')), r.ok ? 'ok' : 'err')
      } catch (e) { notify(e.message, 'err') }
      finally { ciBusy.value = ''; loadCi() }
    }
    const rows = computed(() => {
      const p = info.value || {}
      return [
        ['projectNameLabel', p.project_name], ['odooVersionLabel', p.odoo_version], ['editionLabel', p.odoo_edition],
        ['postgresqlVersionLabel', p.db_version], ['odooPortLabel', p.odoo_port], ['vscodeDebugPortLabel', p.vsc_port],
        ['restartPolicyLabel', p.restart_policy],
      ]
    })
    onActivated(load)
    return { info, rows, ci, ciLoaded, ciForm, ciBusy, ciOutput, triggers, runCi, I }
  },
  template: `
  <div class="page fade-in">
    <h2 class="page-title" style="margin-bottom:16px;">{{ $t('tabSettings') }}</h2>
    <div class="card" v-if="info && info.exists">
      <div v-for="r in rows" :key="r[0]" style="display:flex;gap:12px;padding:7px 0;border-bottom:1px solid var(--ln);font-size:13px;">
        <span style="min-width:200px;color:var(--mu);">{{ $t(r[0]) }}</span>
        <span style="color:var(--tx);font-family:monospace;">{{ r[1] || '—' }}</span>
      </div>
    </div>
    <div class="card" style="margin-top:20px;">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">
        <h2 class="section-title" style="margin:0;">{{ $t('ciTitle') }}</h2>
        <span v-if="ciLoaded" class="badge" :class="ci.workflow_exists ? 'badge-green' : 'badge-gray'">{{ ci.workflow_exists ? $t('ciWorkflowPresent') : $t('ciWorkflowMissing') }}</span>
      </div>
      <p style="font-size:12px;color:var(--mu);margin-bottom:14px;">{{ $t('ciDesc') }}</p>
      <div style="display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin-bottom:14px;">
        <div>
          <label class="form-label" for="ci-trigger">{{ $t('ciInstallTrigger') }}</label>
          <select id="ci-trigger" v-model="ciForm.install_trigger" class="input" style="width:auto;">
            <option v-for="x in triggers" :key="x" :value="x">{{ x }}</option>
          </select>
        </div>
        <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:var(--mu);padding-bottom:9px;">
          <input type="checkbox" v-model="ciForm.force" style="accent-color:var(--br);"> {{ $t('ciForce') }}
        </label>
        <button type="button" class="btn btn-primary" :disabled="!!ciBusy" @click="runCi('init')">
          <span v-html="ciBusy==='init'?I.spin:I.play" :class="ciBusy==='init'?'spin':''"></span> {{ $t('ciGenerate') }}
        </button>
        <button type="button" class="btn btn-ghost" :disabled="!!ciBusy" @click="runCi('prepare')">
          <span v-html="ciBusy==='prepare'?I.spin:I.build" :class="ciBusy==='prepare'?'spin':''"></span> {{ $t('ciPrepare') }}
        </button>
      </div>
      <div v-if="ciOutput" class="log-term" style="height:auto;min-height:40px;max-height:200px;white-space:pre-wrap;margin-bottom:14px;">{{ ciOutput }}</div>
      <div style="font-size:12px;color:var(--mu);">
        <div style="margin-bottom:6px;">{{ $t('ciModules') }}</div>
        <div v-if="ci.modules.length" style="display:flex;flex-wrap:wrap;gap:6px;"><span v-for="m in ci.modules" :key="m" class="badge badge-gray" style="text-transform:none;">{{ m }}</span></div>
        <div v-else-if="ci.error">{{ ci.error }}</div>
        <div v-else>{{ $t('ciNoModules') }}</div>
        <div v-if="ci.warning" class="badge badge-yellow" style="margin-top:8px;white-space:pre-wrap;text-transform:none;">{{ $t('ciModulesWarning') }}: {{ ci.warning }}</div>
      </div>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   PROJECT VIEW — tabs over one project, chosen by the route
══════════════════════════════════════════════════════════════════════════ */
const TAB_COMPONENTS = {
  summary: 'SummaryTab', containers: 'Containers', modules: 'Modules', services: 'Services',
  instances: 'Instances', deploy: 'Deploy', history: 'HistoryTab', share: 'Share', settings: 'SettingsTab',
}

const ProjectView = {
  components: { ProjectHeader, SummaryTab, Containers, Modules, Services, Instances, Deploy, HistoryTab, Share, SettingsTab },
  setup() {
    const state = ref('loading')
    const tabLabels = computed(() => ({
      summary: t('tabSummary'), containers: t('tabContainers'), modules: t('tabModules'), services: t('tabServices'),
      instances: t('tabInstances'), deploy: t('tabDeploy'), history: t('tabHistory'), share: t('tabShare'), settings: t('tabSettings'),
    }))

    async function open() {
      proj.value = null; ctrs.value = []; psummary.value = null; projLoaded.value = false
      try {
        let r = await api.probe('/project/summary')
        if (r.status === 404) { await discovery; r = await api.probe('/project/summary') }
        state.value = r.status === 404 ? 'missing' : 'ready'
        if (state.value === 'ready') loadProjectContext()
      } catch (e) {
        notify(t('loadFailed') + ': ' + e.message, 'err')
        state.value = 'missing'
      }
    }
    onMounted(open)
    let first = true
    onActivated(() => {
      if (first) { first = false; return }
      if (state.value === 'ready') { proj.value = null; ctrs.value = []; psummary.value = null; projLoaded.value = false; loadProjectContext() }
    })

    function tabKey(e) {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key]
      if (!step) return
      e.preventDefault()
      const next = TABS[(TABS.indexOf(route.value.tab) + step + TABS.length) % TABS.length]
      go({ name: 'project', project: currentProject.value, tab: next })
      nextTick(() => { const el = document.getElementById('tab-' + next); if (el) el.focus() })
    }

    return {
      state, route, tabLabels, tabKey, TABS, TAB_COMPONENTS, I,
      hashFor: tab => formatHash({ name: 'project', project: currentProject.value, tab }),
    }
  },
  template: `
  <div v-if="state==='loading'" style="text-align:center;padding:80px 0;color:var(--mu);">
    <span v-html="I.spin" class="spin" style="width:26px;height:26px;display:inline-block;"></span>
  </div>
  <div v-else-if="state==='missing'" class="page">
    <div class="card empty" style="border-style:dashed;">
      <div v-html="I.compass"></div>
      <h1 style="font-size:16px;font-weight:600;color:var(--su);margin-bottom:8px;">{{ $t('projectNotFound') }}</h1>
      <p>{{ $t('projectNotFoundDesc') }}</p>
      <a href="#/" class="btn btn-primary" style="margin-top:16px;">{{ $t('backToProjects') }}</a>
    </div>
  </div>
  <div v-else>
    <ProjectHeader />
    <div class="tabbar">
      <div role="tablist" class="tablist" :aria-label="$t('projectSections')" @keydown="tabKey">
        <a v-for="tab in TABS" :key="tab" :id="'tab-'+tab" role="tab" class="tab" :class="{ active: route.tab===tab }"
           :href="hashFor(tab)" :aria-selected="route.tab===tab" :aria-controls="'panel-'+tab"
           :tabindex="route.tab===tab ? 0 : -1">{{ tabLabels[tab] }}</a>
      </div>
    </div>
    <div role="tabpanel" :id="'panel-'+route.tab" :aria-labelledby="'tab-'+route.tab">
      <keep-alive>
        <component :is="TAB_COMPONENTS[route.tab]"></component>
      </keep-alive>
    </div>
  </div>`
}

/* ══════════════════════════════════════════════════════════════════════════
   ROOT APP
══════════════════════════════════════════════════════════════════════════ */
const App = {
  components: { Home, ProjectView, NewProjectWizard, Help, AppDialog },
  setup() {
    const rkdVersion = ref('')
    // No stored choice: follow the system theme via the `prefers-color-scheme` block and
    // never stamp `data-theme` at all. Stamping only happens once the button is used, so a
    // system-theme change while the GUI is open still shows up for anyone who never chose.
    function readTheme() {
      try { return localStorage.getItem('rkd-theme') } catch (e) { return null }
    }
    function writeTheme(value) {
      try { localStorage.setItem('rkd-theme', value) } catch (e) { /* private window, etc. */ }
    }
    const systemDark = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null
    let storedTheme = readTheme()
    function currentDarkMode() {
      return storedTheme ? storedTheme === 'dark' : !!(systemDark && systemDark.matches)
    }
    const darkMode = ref(currentDarkMode())
    function applyTheme() {
      if (storedTheme) document.documentElement.setAttribute('data-theme', storedTheme)
      else document.documentElement.removeAttribute('data-theme')
      darkMode.value = currentDarkMode()
    }
    function toggleTheme() {
      storedTheme = darkMode.value ? 'light' : 'dark'
      writeTheme(storedTheme)
      applyTheme()
    }

    const projectName = computed(() => {
      if (proj.value && proj.value.project_name) return proj.value.project_name
      return currentProject.value.split('/').filter(Boolean).pop() || ''
    })

    async function init() {
      try { rkdVersion.value = (await api.get('/version')).version || '' } catch (e) { /* header only */ }
      try {
        const w = await loadWorkspace()
        discovery = refreshCards()
        if (!location.hash.replace('#', '').replace('/', '') && w.initial_project) {
          go({ name: 'project', project: w.initial_project, tab: 'summary' })
        }
      } catch (e) { /* the home view still works */ }
    }

    onMounted(() => {
      applyTheme()
      if (systemDark) {
        const onSystemChange = () => { if (!storedTheme) darkMode.value = currentDarkMode() }
        if (systemDark.addEventListener) systemDark.addEventListener('change', onSystemChange)
        else if (systemDark.addListener) systemDark.addListener(onSystemChange)
      }
      if (authError.value) return
      init()
    })
    const retryWithToken = () => useTypedToken(init)
    const okNotifs = computed(() => notifs.value.filter(n => n.type !== 'err'))
    const errNotifs = computed(() => notifs.value.filter(n => n.type === 'err'))

    return {
      route, dismiss, okNotifs, errNotifs, I, darkMode, toggleTheme, rkdVersion, projectName,
      authError, lang, toggleLang, tokenEntry, retryWithToken,
    }
  },
  template: `
  <div v-if="authError" style="min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;">
    <div class="card" style="max-width:460px;text-align:center;">
      <span v-html="I.warn" style="width:32px;height:32px;color:var(--wn);display:inline-block;margin-bottom:12px;"></span>
      <h2 style="font-size:16px;margin-bottom:8px;">{{ $t('sessionTokenRequired') }}</h2>
      <p style="color:var(--mu);font-size:13px;line-height:1.6;" v-html="$t('sessionTokenRequiredDesc')">
      </p>
      <div style="display:flex;gap:8px;margin-top:16px;">
        <input v-model="tokenEntry" class="input" style="flex:1;" :placeholder="$t('pasteTokenPlaceholder')"
               :aria-label="$t('pasteTokenLabel')" @keyup.enter="retryWithToken" />
        <button @click="retryWithToken" class="btn btn-primary" :disabled="!tokenEntry.trim()">
          {{ $t('useToken') }}
        </button>
      </div>
      <p style="color:var(--su);font-size:12px;margin-top:10px;">{{ $t('pasteTokenHint') }}</p>
    </div>
  </div>
  <div v-else class="layout">
    <header class="topbar">
      <a href="#/" class="brand" :aria-label="$t('navProjects')">
        <span class="logo-icon"><span v-html="I.rocket" style="width:16px;height:16px;color:var(--on-br);"></span></span>
        <span class="logo-text">RKD <span class="v3-badge">{{ rkdVersion ? 'v'+rkdVersion : 'v3' }}</span></span>
      </a>
      <nav class="breadcrumb" :aria-label="$t('breadcrumb')">
        <a href="#/" class="crumb-root">{{ $t('navProjects') }}</a>
        <template v-if="route.name==='project'">
          <span class="crumb-sep" aria-hidden="true">/</span>
          <span class="crumb-current" aria-current="page" :title="route.project">{{ projectName }}</span>
        </template>
        <template v-else-if="route.name==='help'">
          <span class="crumb-sep" aria-hidden="true">/</span>
          <span class="crumb-current" aria-current="page">{{ $t('navHelp') }}</span>
        </template>
      </nav>
      <div class="topbar-actions">
        <a href="#/help" class="btn btn-ghost btn-sm" :aria-label="$t('navHelp')"><span v-html="I.help"></span><span class="btn-label">{{ $t('navHelp') }}</span></a>
        <button type="button" @click="toggleLang" class="btn btn-ghost btn-sm"
                :title="$t('switchLanguage', {code: lang==='es' ? 'EN' : 'ES'})"
                :aria-label="$t('switchLanguage', {code: lang==='es' ? 'EN' : 'ES'})">
          <span v-html="I.globe" style="width:13px;height:13px;display:block;"></span>
          <span style="font-size:11px;font-weight:700;">{{ lang==='es' ? 'EN' : 'ES' }}</span>
        </button>
        <button type="button" @click="toggleTheme" class="btn btn-ghost btn-sm"
                :title="darkMode ? $t('switchToLightMode') : $t('switchToDarkMode')"
                :aria-label="darkMode ? $t('switchToLightMode') : $t('switchToDarkMode')">
          <span v-html="darkMode ? I.sun : I.moon" style="width:14px;height:14px;display:block;"></span>
        </button>
      </div>
    </header>
    <main class="main">
      <keep-alive :max="8">
        <ProjectView v-if="route.name==='project'" :key="route.project" />
      </keep-alive>
      <Help v-if="route.name==='help'" />
      <Home v-else-if="route.name!=='project'" />
      <NewProjectWizard v-if="route.name==='new'" />
    </main>

    <AppDialog />

    <div class="notif-wrap" aria-live="polite">
      <div v-for="n in okNotifs" :key="n.id" class="notif notif-ok">
        <span v-html="I.check"></span>
        {{ n.msg }}
      </div>
    </div>
    <div class="notif-wrap notif-wrap-err" role="alert" aria-live="assertive">
      <div v-for="n in errNotifs" :key="n.id" class="notif notif-err">
        <span v-html="I.warn"></span>
        <span style="flex:1;">{{ n.msg }}</span>
        <button type="button" class="notif-close" :aria-label="$t('dismiss')" @click="dismiss(n.id)">✕</button>
      </div>
    </div>
  </div>`
}

const app = createApp(App)
app.config.globalProperties.$t = t
app.mount('#app')
