const a = __CLI__.args || {};
const names = a.names || [];
const out = [];

async function searchWithRetry(keyword) {
  for (let attempt = 0; attempt < 6; attempt++) {
    try {
      const r = await eda.lib_Device.search(keyword, undefined, undefined, undefined, 30, 1);
      return Array.isArray(r) ? r : [];
    } catch (e) {
      if (/尚未初始化|NOT_READY/i.test(String(e))) {
        await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-s-' + Math.random(), 1000, r));
        continue;
      }
      throw e;
    }
  }
  return [];
}

function scoreCandidate(d, query, role) {
  if (!d || !d.name) return -99999;
  const q = String(query || '').toLowerCase();
  const n = String(d.name || '').toLowerCase();
  const fp = d.footprint ? String(d.footprint.name || '') : '';
  const props = d.otherProperty || {};
  const cls = String(props['JLCPCB Part Class'] || '');
  const lcsc = String(props['Supplier Part'] || props.supplierId || '');
  let score = 0;
  if (n === q) score += 1000;
  else if (q && n.startsWith(q)) score += 500;
  else if (q && n.includes(q)) score += 300;
  if ((role === 'passive' || role === 'led') && /排阻|ARRAY|16P|8P/i.test(n + ' ' + fp)) score -= 600;
  if (role !== 'passive' && role !== 'led') {
    if (/(?:SOIC|SOP|TSSOP|SSOP|MSOP|LQFP|TQFP|QFP|SOT-|DIP|PDIP|TO-2|TO-9)/i.test(fp)) score += 150;
    else if (/(?:QFN|WQFN|VQFN|LGA|LCC)/i.test(fp)) score += 40;
    if (/(?:BGA|TFBGA|FBGA|WLCSP|CSP)/i.test(fp) && !/(?:BGA|CSP)/i.test(query)) score -= 450;
  }
  if (/Basic Part/i.test(cls)) score += 60;
  else if (/Extended Part/i.test(cls)) score += 15;
  if (lcsc) score += 20;
  return score;
}

for (const item of names) {
  const query = typeof item === 'string' ? item : String(item.name || item.keyword || '');
  const role = typeof item === 'object' && item ? String(item.role || '') : '';
  try {
    const arr = query ? await searchWithRetry(query) : [];
    let pool = arr;
    if ((role === 'passive' || role === 'led') && arr.length) {
      const single = arr.filter(d => !/排阻|ARRAY|16P|8P/i.test(String(d.name || '')));
      if (single.length) pool = single;
    }
    let best = null;
    let bestScore = -999999;
    for (const d of pool) {
      const sc = scoreCandidate(d, query, role);
      if (sc > bestScore) { bestScore = sc; best = d; }
    }
    const props = best && best.otherProperty ? best.otherProperty : {};
    const lcsc = String(props['Supplier Part'] || props.supplierId || '');
    out.push({
      query: query,
      count: arr.length,
      first: best ? {
        name: best.name,
        uuid: best.uuid,
        libraryUuid: best.libraryUuid,
        lcsc: lcsc,
        partClass: String(props['JLCPCB Part Class'] || '')
      } : null
    });
  } catch (e) {
    out.push({ query: query, count: 0, error: String(e && e.message ? e.message : e).slice(0, 120) });
  }
}
return { ok: true, results: out };
