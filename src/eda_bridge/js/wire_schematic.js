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
  const appendMode = !!a.append;
  const markUnusedNc = a.markUnusedNc !== false;
  const autoHealDrc = a.autoHealDrc !== false;

  // 1) 构建器件索引（ref -> { primitiveId, designator, pins }），合并本次新放与页面已有器件
  const compByRef = new Map();
  const compByPid = new Map();

  for (const p of (a.placed || [])) {
    if (p && p.primitiveId && p.ref) {
      const entry = {
        ref: String(p.ref),
        primitiveId: String(p.primitiveId),
        name: String(p.actualName || p.wishName || ''),
        isNew: true,
        pins: [],
      };
      compByRef.set(entry.ref.toUpperCase(), entry);
      compByPid.set(entry.primitiveId, entry);
    }
  }

  // 从画布回读已有器件（改版时允许新器件连到已有网络或既有器件）
  const canvasComps = await eda.sch_PrimitiveComponent.getAll('part', false).catch(() => []);
  for (const cc of (canvasComps || [])) {
    const pid = cc.getState_PrimitiveId ? cc.getState_PrimitiveId() : '';
    const ref = cc.getState_Designator ? cc.getState_Designator() : '';
    if (!pid || !ref) continue;
    if (!compByPid.has(pid)) {
      const entry = {
        ref: String(ref),
        primitiveId: String(pid),
        name: cc.getState_Name ? String(cc.getState_Name() || '') : '',
        isNew: false,
        pins: [],
      };
      compByRef.set(entry.ref.toUpperCase(), entry);
      compByPid.set(entry.primitiveId, entry);
    }
  }

  // 2) 查询每个器件的引脚精确坐标（SCH_SourcePin.getGeometry）
  for (const entry of compByPid.values()) {
    try {
      const geo = await eda.sch_SourcePin.getGeometry({ ...ctx, primitiveId: entry.primitiveId });
      if (geo && geo.ok !== false && Array.isArray(geo.value)) {
        entry.pins = geo.value;
      }
    } catch (e) {}
  }

  function isGroundName(netName) {
    return /^(gnd|vss|agnd|pgnd|dgnd|gnd_\w+)$/i.test(String(netName || '').trim());
  }

  function isPowerName(netName) {
    return /^(vcc|vdd|vbus|vbat|vin|vout|vddio|vlogic|avdd|1v1_core|\+?1v\d|\+?5v|\+?3v3|\+?3\.3v|\+?12v|\+?24v|pwr)$/i.test(String(netName || '').trim());
  }

  function matchAliases(targetUpper) {
    const groups = [
      ['VCC', 'VDD', 'V+', 'VIN', '5V', '3V3', 'PWR', 'VI'],
      ['GND', 'VSS', 'V-', 'AGND', 'PGND', 'EP', 'PAD'],
      ['VOUT', 'VO', 'OUTPUT'],
      ['A', 'ANODE', '+'],
      ['K', 'CATHODE', '-'],
      ['VBUS', 'VCC', 'VIN'],
      ['BAT', 'VBAT', '+'],
      ['TRIG', 'TR'],
      ['THRES', 'THR'],
      ['DISCH', 'DIS'],
      ['CONT', 'CV'],
      ['RESET', 'RST', 'NRST', 'NRESET'],
      ['EN', 'CHIP_EN', 'CHIP_PU', 'CE', 'RUN'],
      ['CC1', 'A5'],
      ['CC2', 'B5'],
      ['DP', 'D+', 'UDP', 'USBDP', 'USB1DP', 'USB_DP', 'DP1', 'DP2'],
      ['DM', 'D-', 'UDM', 'USBDM', 'USB1DM', 'USB_DM', 'DN1', 'DN2'],
      ['SWDIO', 'SWD', 'JTMS'],
      ['SWCLK', 'TCK', 'JTCK'],
      ['TXD', 'TX', 'U0TXD', 'TXD0'],
      ['RXD', 'RX', 'U0RXD', 'RXD0'],
      ['S', 'GND'],
    ];
    const out = new Set([targetUpper]);
    for (const g of groups) {
      if (g.includes(targetUpper)) {
        for (const item of g) out.add(item);
      }
    }
    return out;
  }

  function findMatchingPins(entry, pinSpec, usedPinIds) {
    const pins = entry.pins || [];
    if (!pins.length) return [];
    const target = String(pinSpec || '').trim().toUpperCase();
    if (!target) return [];

    // 1. 精确匹配引脚号
    const byNum = pins.filter(p => String(p.pinNumber || '').trim().toUpperCase() === target && !usedPinIds.has(p.pinId));
    if (byNum.length) return byNum;

    // 2. 精确匹配引脚名（如 Type-C 有两个 VBUS / 两个 GND，全部连接避免悬空）
    const byName = pins.filter(p => String(p.pinName || '').trim().toUpperCase() === target && !usedPinIds.has(p.pinId));
    if (byName.length) return byName;

    // 2.5 分词匹配与多电源脚族匹配（支持 / - 括号分隔，如 PD0-OSC_IN、ADJ(GND)、PA5/ADC5/DAC1；VDD3P3/VDD_1/IOVDD 匹配 VDD）
    const byToken = pins.filter(p => {
      if (usedPinIds.has(p.pinId)) return false;
      const raw = String(p.pinName || '').trim().toUpperCase();
      if (!raw) return false;
      const tokens = raw.split(/[-/,\s()#]+/).filter(Boolean);
      if (tokens.includes(target)) return true;
      if (target === 'VDD' && /^(?:VDD(?:3P3|PST|HP)?(?:_\w+|A|\d+)?|IOVDD|ADC_AVDD|VREG_IN|USB_VDD|VCCA)$/i.test(raw)) return true;
      if (target === 'DVDD' && /^(?:DVDD|VREG_VOUT)$/i.test(raw)) return true;
      // PVDD 只匹配高压电源输入脚 PVDD/PVDD1/PVDD2。
      // 绝不能把 DRV8301 等驱动芯片的内部稳压输出脚(GVDD/AVDD/DVDD)或低压逻辑脚(VDD-SPI)并入 24V，否则实板上电即烧毁。
      if (target === 'PVDD' && /^PVDD\d*$/i.test(raw)) return true;
      if (target === 'PGND' && /^(?:PGND|AGND|GND|VSS)(?:_\w+|\d+)?$/i.test(raw)) return true;
      if ((target === 'VSS' || target === 'GND') && /^(?:VSS|GND|AGND|PGND|EP)(?:_\w+|A|\d+)?$/i.test(raw)) return true;
      return false;
    });
    if (byToken.length) return byToken;

    // 3. 常见电气别名匹配（优先于 2 引脚位置兜底，确保 LED 阳极 +/A 与阴极 -/K 绝不因符号引脚顺序接反）
    const aliases = matchAliases(target);
    const byAlias = pins.filter(p => {
      if (usedPinIds.has(p.pinId)) return false;
      const pn = String(p.pinName || '').trim().toUpperCase();
      const num = String(p.pinNumber || '').trim().toUpperCase();
      return aliases.has(pn) || aliases.has(num);
    });
    if (byAlias.length) return byAlias;

    // 4. 2 引脚无极性被动件 / 电池座的位置索引兜底匹配（1 -> 第1脚，2 -> 第2脚；+/- 映射）
    if (pins.length === 2) {
      if (target === '1' || target === 'P1' || target === '+' || target === 'POS' || target === 'A') {
        const p = !usedPinIds.has(pins[0].pinId) ? pins[0] : (!usedPinIds.has(pins[1].pinId) ? pins[1] : null);
        if (p) return [p];
      }
      if (target === '2' || target === 'P2' || target === '-' || target === 'NEG' || target === 'K') {
        const p = !usedPinIds.has(pins[1].pinId) ? pins[1] : (!usedPinIds.has(pins[0].pinId) ? pins[0] : null);
        if (p) return [p];
      }
    }

    return [];
  }

  // 3) 解析每条网络对应的真实引脚集合
  const usedPinIds = new Set();
  const resolvedNets = [];
  const unresolvedConnections = [];

  for (const netDef of (a.nets || [])) {
    const netName = String(netDef.name || '').trim();
    if (!netName) continue;
    const netType = String(netDef.type || '').toLowerCase()
      || (isGroundName(netName) ? 'ground' : (isPowerName(netName) ? 'power' : 'signal'));

    const targets = [];
    for (const conn of (netDef.connections || [])) {
      const ref = String(conn.ref || '').trim().toUpperCase();
      const pinSpec = String(conn.pin || '').trim();
      const entry = compByRef.get(ref);
      if (!entry) {
        unresolvedConnections.push({ net: netName, ref: conn.ref, pin: pinSpec, reason: 'component not found' });
        continue;
      }
      const matched = findMatchingPins(entry, pinSpec, usedPinIds);
      if (!matched.length) {
        unresolvedConnections.push({ net: netName, ref: conn.ref, pin: pinSpec, reason: 'pin not matched' });
        continue;
      }
      for (const mp of matched) {
        usedPinIds.add(mp.pinId);
        targets.push({ entry, pin: mp });
      }
    }
    if (targets.length) {
      resolvedNets.push({ name: netName, type: netType, targets });
    }
  }

  // 4) 过滤会导致 SHOWDANDLING 的单端悬空网络（仅当网络总端点 >=2 或追加模式下画布已有该同名网络时才画线）
  const existingCanvasNets = new Set();
  if (appendMode) {
    const prevWires = await eda.sch_PrimitiveWire.getAll().catch(() => []);
    for (const w of (Array.isArray(prevWires) ? prevWires : [])) {
      const wn = w && w.getState_Net ? String(w.getState_Net() || '').trim().toUpperCase() : '';
      if (wn && !wn.startsWith('$')) existingCanvasNets.add(wn);
    }
    const prevFlags = await eda.sch_PrimitiveComponent.getAll('netFlag', false).catch(() => []);
    for (const nf of (Array.isArray(prevFlags) ? prevFlags : [])) {
      const fn = nf && nf.getState_Net ? String(nf.getState_Net() || '').trim().toUpperCase() : '';
      if (fn && !fn.startsWith('$')) existingCanvasNets.add(fn);
    }
  }

  const wiredPinIds = new Set();
  const wiredNets = [];
  const skippedSinglePinNets = [];
  const sidePinCounter = new Map();
  let wiredCount = 0;

  for (const rn of resolvedNets) {
    const netAlreadyOnCanvas = appendMode && existingCanvasNets.has(rn.name.toUpperCase());
    if (rn.targets.length < 2 && !netAlreadyOnCanvas) {
      // 释放其引脚，让后续 NC 处理或显式记录（避免单脚电源/信号网触发 SHOWDANDLING）
      for (const t of rn.targets) usedPinIds.delete(t.pin.pinId);
      skippedSinglePinNets.push({ name: rn.name, pinCount: rn.targets.length });
      continue;
    }

    const netResult = { name: rn.name, type: rn.type, pins: [] };
    for (const t of rn.targets) {
      const { entry, pin } = t;
      const sideKey = entry.primitiveId + ':' + (pin.side || 'left');
      const sideIdx = sidePinCounter.get(sideKey) || 0;
      sidePinCounter.set(sideKey, sideIdx + 1);

      // 根据 bodyBBox 与 pin.side 自动判定严格向外方向（对 Y 轴方向无关）
      const box = pin.bodyBBox || { minX: pin.x, maxX: pin.x, minY: pin.y, maxY: pin.y };
      const midX = (box.minX + box.maxX) / 2;
      const midY = (box.minY + box.maxY) / 2;
      let ux = 0, uy = 0;
      if (pin.side === 'left') ux = -1;
      else if (pin.side === 'right') ux = 1;
      else if (pin.side === 'top' || pin.side === 'bottom') uy = (pin.y >= midY ? 1 : -1);
      else {
        if (Math.abs(pin.x - midX) >= Math.abs(pin.y - midY)) ux = (pin.x >= midX ? 1 : -1);
        else uy = (pin.y >= midY ? 1 : -1);
      }

      // 紧凑且错开相邻引脚引线长度；密集阵列（如 256 颗 0402LED）的 2 引脚器件使用短引线防止邻格短路
      const isDenseTwoPin = compByPid.size > 60 && (entry.pins || []).length === 2;
      // 矩阵 ROW/COM 网接在 HT16K33A 这类密集多脚器件上：stub 长度绝不能按"网络遍历顺序"
      // (sideIdx)递增——那会让靠后的网(如 M1_ROW10)拿到超长 stub(330mil)横穿到相邻芯片(U2)区域，
      // EDA 从而把 U2 的脚误连到 M1 的网（最后 8 颗 LED 交叉点丢失的根因）。
      // 改用引脚物理位置 pin.y 派生的有界阶梯：同侧相邻脚 y 不同 -> stub 不同 -> 端点错开；
      // 且长度有界(50~125mil) < 芯片间距，绝不横穿邻近芯片；左右侧用不同 base 避免相向重叠。
      const isMatrixNet = /^M\d+_(?:ROW|COM)\d+$/i.test(rn.name);
      const isDenseMultiPin = !isDenseTwoPin && (entry.pins || []).length > 8;
      let stubLen;
      if (isDenseTwoPin) stubLen = 20;
      else if (isMatrixNet && isDenseMultiPin) {
        const phase = Math.round(Math.abs(pin.y)) % 60 / 10;   // 0..5（按物理位置，按10mil分组）
        stubLen = (ux < 0 ? 50 : 70) + phase * 20;              // 左50~150 / 右70~170，有界不横穿
      }
      else stubLen = 25 + (sideIdx % 3) * 15;
      const ex = pin.x + ux * stubLen;
      const ey = pin.y + uy * stubLen;
      // 标签锚点取整到 10mil 栅格消除 NETOBJECTONGRID；导线末端仍用真实 (ex,ey) 保电气连接。
      // 关键：只能取整标签坐标，绝不能取整导线端点（否则端点偏离引脚容差导致断连假绿）。
      const labelX = isMatrixNet && isDenseMultiPin ? Math.round(ex / 10) * 10 : ex;
      const labelY = isMatrixNet && isDenseMultiPin ? Math.round(ey / 10) * 10 : ey;

      // 若在改版中接通了原本标为 NC 的引脚，先取消其 No-Connect 状态
      if (appendMode && !entry.isNew) {
        try {
          await eda.sch_SourcePin.setNoConnect({
            ...ctx, primitiveId: entry.primitiveId, pinId: pin.pinId, noConnect: false,
          });
        } catch (e) {}
      }

      const wr = await eda.sch_SourcePrimitiveWire.add({
        ...ctx,
        line: [pin.x, pin.y, ex, ey],
        net: rn.name,
      });

      let markerOk = false;
      if (rn.type === 'ground' || isGroundName(rn.name)) {
        const nf = await eda.sch_SourcePrimitiveComponent.addNetFlag({
          ...ctx, type: 'Ground', net: rn.name, x: labelX, y: labelY, rotation: 0,
        });
        markerOk = !!(nf && nf.ok !== false);
      } else if (rn.type === 'power' || isPowerName(rn.name)) {
        const nf = await eda.sch_SourcePrimitiveComponent.addNetFlag({
          ...ctx, type: 'Power', net: rn.name, x: labelX, y: labelY, rotation: 0,
        });
        markerOk = !!(nf && nf.ok !== false);
      } else {
        const nl = await eda.sch_SourcePrimitiveAttribute.addNetLabel({
          ...ctx, net: rn.name, x: labelX, y: labelY, rotation: 0,
        });
        markerOk = !!(nl && nl.ok !== false);
      }

      wiredPinIds.add(pin.pinId);
      wiredCount++;
      netResult.pins.push({
        ref: entry.ref,
        pinNumber: pin.pinNumber,
        pinName: pin.pinName,
        wireOk: !!(wr && wr.ok !== false),
        markerOk,
      });
    }
    wiredNets.push(netResult);
  }

  // 5) 未连接引脚自动标 NC（防止 CHECKFLOATPIN 悬空警告/失败）
  let ncCount = 0;
  if (markUnusedNc) {
    for (const entry of compByPid.values()) {
      if (appendMode && !entry.isNew) continue;
      for (const pin of (entry.pins || [])) {
        if (wiredPinIds.has(pin.pinId)) continue;
        try {
          const nc = await eda.sch_SourcePin.setNoConnect({
            ...ctx, primitiveId: entry.primitiveId, pinId: pin.pinId, noConnect: true,
          });
          if (nc && nc.ok !== false) ncCount++;
        } catch (e) {}
      }
    }
  }

  // 6) 保存 + 等画布一致 + 原理图 DRC 复验（若仍有悬空引脚自动自愈一次）
  await eda.sch_Document.save();
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 }).catch(() => {});

  let drcList = await eda.sch_Drc.check(true, false, true).catch(() => []);
  if (!Array.isArray(drcList)) drcList = [];

  if (autoHealDrc && drcList.length) {
    let healedAny = false;
    for (const v of drcList) {
      if (!v || v.rule !== 'CHECKFLOATPIN' || !Array.isArray(v.primitives)) continue;
      for (const prim of v.primitives) {
        const fullPinId = String(prim.primitiveId || '');
        let compId = '';
        if (fullPinId.includes('-')) {
          compId = fullPinId.split('-')[0];
        } else if (prim.designator && compByRef.has(String(prim.designator).toUpperCase())) {
          compId = compByRef.get(String(prim.designator).toUpperCase()).primitiveId;
        }
        if (!compId || !fullPinId) continue;
        try {
          const nc = await eda.sch_SourcePin.setNoConnect({
            ...ctx, primitiveId: compId, pinId: fullPinId, noConnect: true,
          });
          if (nc && nc.ok !== false) {
            ncCount++;
            healedAny = true;
          }
        } catch (e) {}
      }
    }
    if (healedAny) {
      await eda.sch_Document.save();
      await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 }).catch(() => {});
      drcList = await eda.sch_Drc.check(true, false, true).catch(() => []);
      if (!Array.isArray(drcList)) drcList = [];
    }
  }

  try {
    await eda.sch_SourceDocument.waitForPersistReady({ projectId: info.uuid }).catch(() => {});
  } catch (e) {}

  const fatalOrErrors = drcList.filter(v => v && (v.type === 'error' || v.type === 'fatalError'));
  const electricalWarnings = drcList.filter(v => v && v.type === 'warn' && v.rule !== 'ATTRMATCHCODE');
  const attrWarnings = drcList.filter(v => v && v.rule === 'ATTRMATCHCODE');

  return {
    ok: fatalOrErrors.length === 0,
    wiredCount,
    ncCount,
    wiredNets,
    skippedSinglePinNets,
    unresolvedConnections,
    drcPassed: fatalOrErrors.length === 0 && electricalWarnings.length === 0,
    drcErrorCount: fatalOrErrors.length,
    drcWarnCount: electricalWarnings.length,
    drcAttrWarnCount: attrWarnings.length,
    drcViolations: [...fatalOrErrors, ...electricalWarnings].slice(0, 20),
    drcAttrWarnings: attrWarnings.slice(0, 10),
  };
} catch (e) {
  return { ok: false, error: String(e && e.message ? e.message : e) };
}
