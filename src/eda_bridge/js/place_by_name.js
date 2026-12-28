const a = __CLI__.args || {};
try {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('no current project');
  const data = Array.isArray(info.data) ? info.data : [];
  const board = data.find(d => d.itemType === 'Board' && d.schematic);
  if (!board) throw new Error('no schematic');
  const pages = Array.isArray(board.schematic.page) ? board.schematic.page : [];
  const page = pages[0];
  if (!page) throw new Error('no page');
  const tab = await eda.dmt_EditorControl.openDocument(page.uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab || page.uuid, 60000);
  if (eda.dmt_EditorControl.activateDocument && tab) {
    await eda.dmt_EditorControl.activateDocument(tab).catch(() => {});
  }

  const ctx = { projectId: info.uuid, schematicName: board.schematic.name, pageName: page.name };
  const LIB = '0819f05c4eef4c71ace90d822a990e87';

  // 若要求全新放置，先清理页面上旧图元
  if (a.clearExisting) {
    try {
      const oldComps = await eda.sch_PrimitiveComponent.getAll(undefined, false).catch(() => []);
      if (Array.isArray(oldComps) && oldComps.length) {
        await eda.sch_PrimitiveComponent.delete(oldComps.map(c => c.getState_PrimitiveId())).catch(() => {});
      }
    } catch (e) {}
    try {
      if (eda.sch_PrimitiveWire && eda.sch_PrimitiveWire.getAll) {
        const oldWires = await eda.sch_PrimitiveWire.getAll().catch(() => []);
        if (Array.isArray(oldWires) && oldWires.length) {
          await eda.sch_PrimitiveWire.delete(oldWires.map(w => w.getState_PrimitiveId())).catch(() => {});
        }
      }
    } catch (e) {}
    try {
      if (eda.sch_PrimitiveAttribute && eda.sch_PrimitiveAttribute.getAll) {
        const oldAttrs = await eda.sch_PrimitiveAttribute.getAll().catch(() => []);
        if (Array.isArray(oldAttrs) && oldAttrs.length) {
          await eda.sch_PrimitiveAttribute.delete(oldAttrs.map(t => t.getState_PrimitiveId())).catch(() => {});
        }
      }
    } catch (e) {}
  }

  // 读取已有器件与包围盒，避免增量追加时位号或导线/网络符号碰撞
  const usedRefs = new Set();
  const occupiedBoxes = [];
  const boxPad = 85; // 给引脚、引出线与网络标签预留的安全边距

  function addOccupiedBox(minX, minY, maxX, maxY) {
    occupiedBoxes.push({
      x1: minX - boxPad,
      y1: minY - boxPad,
      x2: maxX + boxPad,
      y2: maxY + boxPad,
    });
  }

  function boxesOverlap(b1, b2) {
    return b1.x1 < b2.x2 && b1.x2 > b2.x1 && b1.y1 < b2.y2 && b1.y2 > b2.y1;
  }

  if (!a.clearExisting) {
    try {
      const existing = await eda.sch_PrimitiveComponent.getAll('part', false).catch(() => []);
      for (const c of (existing || [])) {
        const d = c.getState_Designator ? c.getState_Designator() : '';
        if (d) usedRefs.add(String(d).toUpperCase());
        const pid = c.getState_PrimitiveId ? c.getState_PrimitiveId() : '';
        let addedBox = false;
        if (pid) {
          try {
            const geo = await eda.sch_SourcePin.getGeometry({ ...ctx, primitiveId: pid });
            if (geo && geo.ok !== false && Array.isArray(geo.value) && geo.value.length && geo.value[0].bodyBBox) {
              const bb = geo.value[0].bodyBBox;
              addOccupiedBox(bb.minX, bb.minY, bb.maxX, bb.maxY);
              addedBox = true;
            }
          } catch (ge) {}
        }
        if (!addedBox && c.getState_X && c.getState_Y) {
          const cx = Number(c.getState_X() || 0);
          const cy = Number(c.getState_Y() || 0);
          addOccupiedBox(cx - 80, cy - 60, cx + 80, cy + 60);
        }
      }
    } catch (e) {}
  }

  async function searchWithRetry(keyword) {
    for (let attempt = 0; attempt < 8; attempt++) {
      try {
        const res = await eda.lib_Device.search(keyword, undefined, undefined, undefined, 30, 1);
        return Array.isArray(res) ? res : [];
      } catch (e) {
        if (/尚未初始化|NOT_READY/i.test(String(e))) {
          await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-lib-' + Math.random(), 1000, r));
          continue;
        }
        throw e;
      }
    }
    return [];
  }

  function pickBestDevice(arr, query, role) {
    const q = String(query || '').toLowerCase();
    let pool = arr;
    if (role === 'passive' || role === 'led') {
      const single = arr.filter(d => {
        const n = String(d.name || '');
        const fp = d.footprint ? String(d.footprint.name || '') : '';
        return !/排阻|幸压|ARRAY|16P|8P/i.test(n + ' ' + fp);
      });
      if (single.length) pool = single;
    }
    let best = null;
    let bestScore = -999999;
    for (const d of pool) {
      if (!d || !d.name) continue;
      const n = String(d.name || '').toLowerCase();
      const fp = d.footprint ? String(d.footprint.name || '') : '';
      const props = d.otherProperty || {};
      const cls = String(props['JLCPCB Part Class'] || '');
      const lcsc = String(props['Supplier Part'] || props.supplierId || '');
      let sc = 0;
      if (n === q) sc += 1000;
      else if (q && n.startsWith(q)) sc += 500;
      else if (q && n.includes(q)) sc += 300;
      if (role !== 'passive' && role !== 'led') {
        if (/(?:SOIC|SOP|TSSOP|SSOP|MSOP|LQFP|TQFP|QFP|SOT-|DIP|PDIP|TO-2|TO-9)/i.test(fp)) sc += 150;
        else if (/(?:QFN|WQFN|VQFN|LGA|LCC)/i.test(fp)) sc += 40;
        if (/(?:BGA|TFBGA|FBGA|WLCSP|CSP)/i.test(fp) && !/(?:BGA|CSP)/i.test(String(query || ''))) sc -= 450;
      }
      if (/Basic Part/i.test(cls)) sc += 60;
      else if (/Extended Part/i.test(cls)) sc += 15;
      if (lcsc) sc += 20;
      if (sc > bestScore) { bestScore = sc; best = d; }
    }
    return best || pool[0];
  }

  function nextUniqueRef(desired, prefixFallback) {
    let candidate = desired || prefixFallback;
    if (!usedRefs.has(candidate.toUpperCase())) {
      usedRefs.add(candidate.toUpperCase());
      return candidate;
    }
    const m = /^([A-Za-z]+)(\d*)$/.exec(candidate);
    const stem = m ? m[1] : 'W';
    let idx = m && m[2] ? parseInt(m[2], 10) + 1 : 1;
    while (usedRefs.has((stem + idx).toUpperCase())) idx++;
    const finalRef = stem + idx;
    usedRefs.add(finalRef.toUpperCase());
    return finalRef;
  }

  function pickFreeSpot(prefX, prefY, halfW, halfH) {
    const cand0 = { x1: prefX - halfW, y1: prefY - halfH, x2: prefX + halfW, y2: prefY + halfH };
    if (!occupiedBoxes.some(b => boxesOverlap(cand0, b))) {
      return { x: prefX, y: prefY };
    }
    // 在标准 A4 安全图框内搜索无碰撞空位（避免触发 OBJECTOUTSIDESHEET / FLAGTONET）
    for (let gy = 140; gy <= 680; gy += 90) {
      for (let gx = 160; gx <= 940; gx += 130) {
        const box = { x1: gx - halfW, y1: gy - halfH, x2: gx + halfW, y2: gy + halfH };
        if (!occupiedBoxes.some(b => boxesOverlap(box, b))) {
          return { x: gx, y: gy };
        }
      }
    }
    // 若 A4 首屏已满，向右侧扩展空白区
    let maxX = 960;
    for (const b of occupiedBoxes) maxX = Math.max(maxX, b.x2);
    return { x: maxX + halfW + 60, y: prefY };
  }

  const plan = a.plan || [];
  const placed = [], skipped = [];
  const maxPerBatch = 300;
  const spacingX = Number(a.spacingX || 230);
  const spacingY = Number(a.spacingY || 155);

  for (let idx = 0; idx < plan.length; idx++) {
    const item = plan[idx];
    try {
      let dev = null;
      const cNum = String(item.cNumber || item.c_number || '').trim();
      if (cNum) {
        try {
          const byId = await eda.lib_Device.getByLcscIds([cNum]);
          const arr = Array.isArray(byId) ? byId : (byId ? [byId] : []);
          if (arr.length && arr[0] && arr[0].name) dev = arr[0];
        } catch (e) {}
      }
      if (!dev) {
        const arr = await searchWithRetry(item.name);
        if (arr.length) {
          dev = pickBestDevice(arr, item.name, item.role);
        } else if (item.fallbackName) {
          const arr2 = await searchWithRetry(item.fallbackName);
          if (arr2.length) dev = pickBestDevice(arr2, item.fallbackName, item.role);
        }
      }
      if (!dev) {
        skipped.push({ name: item.name, cNumber: cNum, reason: 'not found' });
        continue;
      }

      const qty = Math.min(Math.max(Number(item.quantity || 1), 1), maxPerBatch);
      const cols = qty === 256 ? 32 : (qty > 1 ? Math.ceil(Math.sqrt(qty)) : 1);
      // 大批量阵列（如 32x8 LED 点阵）预留充足横向/纵向引线与网络标签安全间距，防止实连 512 根线时相邻器件引线短路
      const cellSpacingX = qty > 12 ? 160 : 180;
      const cellSpacingY = qty > 12 ? 100 : 180;
      let baseX = Math.round((item.x || (180 + (idx % 3) * spacingX)) / 10) * 10;
      let baseY = Math.round((item.y || (150 + Math.floor(idx / 3) * spacingY)) / 10) * 10;
      if (qty > 12) {
        let maxY = 120;
        for (const b of occupiedBoxes) maxY = Math.max(maxY, b.y2);
        baseX = 140;
        baseY = Math.round((maxY + 100) / 10) * 10;
      }
      const baseRef = item.ref || ('W' + (placed.length + 1));

      for (let k = 0; k < qty; k++) {
        let x = Math.round((baseX + (k % cols) * cellSpacingX) / 10) * 10;
        let y = Math.round((baseY + Math.floor(k / cols) * cellSpacingY) / 10) * 10;
        if (qty === 1) {
          const free = pickFreeSpot(x, y, 75, 55);
          x = Math.round(free.x / 10) * 10;
          y = Math.round(free.y / 10) * 10;
        }
        const desiredRef = qty > 1 ? (baseRef.replace(/\d+$/, '') + (k + 1)) : baseRef;
        const ref = nextUniqueRef(desiredRef, 'W' + (placed.length + 1));
        const r = await eda.sch_SourcePrimitiveComponent.add({
          ...ctx,
          libraryUuid: dev.libraryUuid || LIB,
          name: dev.name,
          x: x,
          y: y,
          designator: ref,
          rotation: 0,
          mirror: false,
        });
        if (r && r.ok === false) {
          skipped.push({ name: item.name, ref: ref, reason: JSON.stringify(r.error || r).slice(0, 120) });
          continue;
        }
        const pid = (r && r.value && r.value.primitiveId) ? r.value.primitiveId : (r && r.primitiveId ? r.primitiveId : '');
        // 登记真实占用包围盒（单件模式精确查询，大批量阵列按单元格登记避免逐脚慢查询）
        if (qty === 1 && pid) {
          let recorded = false;
          try {
            const geo = await eda.sch_SourcePin.getGeometry({ ...ctx, primitiveId: pid });
            if (geo && geo.ok !== false && Array.isArray(geo.value) && geo.value.length && geo.value[0].bodyBBox) {
              const bb = geo.value[0].bodyBBox;
              addOccupiedBox(bb.minX, bb.minY, bb.maxX, bb.maxY);
              recorded = true;
            }
          } catch (ge) {}
          if (!recorded) addOccupiedBox(x - 60, y - 45, x + 60, y + 45);
        }
        const lcsc = (dev.otherProperty && (dev.otherProperty['Supplier Part'] || dev.otherProperty.supplierId)) || cNum || '';
        placed.push({
          wishName: item.name,
          actualName: dev.name,
          lcsc: lcsc,
          ref: ref,
          role: item.role || '',
          x: x,
          y: y,
          primitiveId: pid,
        });
      }
    } catch (e) {
      skipped.push({ name: item.name, reason: String(e && e.message ? e.message : e).slice(0, 120) });
    }
  }

  await eda.sch_Document.save();
  try { await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 }); } catch (e) {}
  try { await eda.sch_SourceDocument.waitForPersistReady({ projectId: info.uuid }).catch(() => {}); } catch (e) {}
  return { ok: true, placed: placed, skipped: skipped };
} catch (e) {
  return { ok: false, error: String(e && e.message ? e.message : e) };
}
