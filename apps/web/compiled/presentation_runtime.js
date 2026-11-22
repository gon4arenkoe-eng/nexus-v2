"use strict";
function makePresentationRuntime() {
    let scope = null;
    const isRow = (v) => !!v && typeof v === 'object' && !Array.isArray(v);
    const sessionKey = (v) => {
        if (!isRow(v) || v['authenticated'] !== true || typeof v['subject'] !== 'string' || !v['subject'])
            return null;
        const tenant = v['workspaceId'];
        if (tenant !== null && tenant !== undefined && typeof tenant !== 'string')
            return null;
        return JSON.stringify([v['subject'], tenant ?? '']);
    };
    const storageKey = (key) => scope === null ? null : `nexus:scoped:${encodeURIComponent(scope)}:${key}`;
    const storage = {
        selectSession(v) { const next = sessionKey(v); const changed = scope !== next; scope = next; return changed; },
        get(key, fallback) { try {
            const k = storageKey(key);
            return k === null ? fallback : window.localStorage.getItem(k) ?? fallback;
        }
        catch {
            return fallback;
        } },
        set(key, value) { try {
            const k = storageKey(key);
            if (k !== null)
                window.localStorage.setItem(k, value);
        }
        catch { /* Browser storage is optional. */ } },
    };
    function projectRows(input, cfg, linkedSymbol, fields, defaults, timeField, now = Date.now()) {
        let rows = Array.isArray(input) ? input.filter(isRow).slice() : [];
        const allowed = new Set(fields);
        const symbol = cfg.scope === 'linked' ? linkedSymbol : cfg.scope;
        if (symbol && symbol !== 'all')
            rows = rows.filter(r => String(r['symbol']).toUpperCase() === symbol.toUpperCase());
        for (const term of (cfg.filter ?? '').split(/[,&]/).map(v => v.trim()).filter(Boolean)) {
            const m = /^([a-z_]+)\s*(!=|>=|<=|=|>|<)\s*(.+)$/i.exec(term);
            if (!m || !allowed.has(m[1] ?? ''))
                return { rows: [], columns: [...defaults], error: 'invalidFilter' };
            const field = m[1], op = m[2], value = m[3].trim();
            if (op !== '=' && op !== '!=' && !Number.isFinite(Number(value)))
                return { rows: [], columns: [...defaults], error: 'invalidFilter' };
            rows = rows.filter(r => {
                const actual = r[field];
                if (actual === null || actual === undefined)
                    return false;
                if (op === '=' || op === '!=') {
                    const equal = String(actual).toLowerCase() === value.toLowerCase();
                    return op === '=' ? equal : !equal;
                }
                const a = Number(actual), b = Number(value);
                if (!Number.isFinite(a) || !Number.isFinite(b))
                    return false;
                return op === '>' ? a > b : op === '<' ? a < b : op === '>=' ? a >= b : a <= b;
            });
        }
        if (timeField && cfg.timeframe) {
            const durations = { '1M': 60000, '5M': 300000, '15M': 900000, '1H': 3600000, '4H': 14400000, '1D': 86400000 };
            const duration = durations[cfg.timeframe];
            if (!duration)
                return { rows: [], columns: [...defaults], error: 'invalidTimeframe' };
            rows = rows.filter(r => { const t = Date.parse(String(r[timeField])); return Number.isFinite(t) && t >= now - duration && t <= now; });
        }
        const columns = !cfg.columns || cfg.columns === 'auto' ? [...defaults] : cfg.columns.split(',').map(v => v.trim()).filter(Boolean);
        if (!columns.length || columns.some(c => !allowed.has(c)))
            return { rows: [], columns: [...defaults], error: 'invalidColumns' };
        if (cfg.sort && cfg.sort !== 'default') {
            const specs = cfg.sort.split(',').map(v => v.trim().split(':'));
            if (specs.some(([field, dir, extra]) => !allowed.has(field ?? '') || (dir !== undefined && dir !== 'asc' && dir !== 'desc') || extra !== undefined))
                return { rows: [], columns, error: 'invalidSort' };
            rows.sort((a, b) => {
                for (const [field, dir] of specs) {
                    const av = a[field], bv = b[field];
                    if (av === bv)
                        continue;
                    if (av == null)
                        return 1;
                    if (bv == null)
                        return -1;
                    const an = Number(av), bn = Number(bv);
                    const cmp = Number.isFinite(an) && Number.isFinite(bn) ? an - bn : String(av).localeCompare(String(bv));
                    if (cmp)
                        return dir === 'desc' ? -cmp : cmp;
                }
                return 0;
            });
        }
        return { rows, columns, error: null };
    }
    function refreshDelay(configs) {
        const delays = { realtime: 1000, '1s': 1000, '5s': 5000, '30s': 30000 };
        return Math.min(30000, ...configs.map(c => delays[c.refresh ?? 'realtime'] ?? 5000));
    }
    function createPoller(task, delay) {
        let timer, stopped = false, busy = false;
        const schedule = () => { if (!stopped)
            timer = window.setTimeout(() => { void tick(); }, Math.max(1000, delay())); };
        const tick = async () => {
            if (stopped || busy)
                return;
            busy = true;
            try {
                await task();
            }
            catch { /* Task reports its own unavailable state. */ }
            finally {
                busy = false;
                schedule();
            }
        };
        schedule();
        return {
            stop() { stopped = true; window.clearTimeout(timer); },
            reschedule() { window.clearTimeout(timer); if (!busy && !stopped)
                schedule(); },
        };
    }
    return { sessionKey, storage, projectRows, refreshDelay, createPoller };
}
window.nexusPresentationRuntime = makePresentationRuntime();
