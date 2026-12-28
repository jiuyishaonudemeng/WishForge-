const a = __CLI__.args || {};
try {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('no current project');
  const data = Array.isArray(info.data) ? info.data : [];
  const board = data.find(d => d.itemType === 'Board' && d.pcb);
  if (!board || !board.pcb) throw new Error('no PCB in project');

  const pcbUuid = board.pcb.uuid;
  const tab = await eda.dmt_EditorControl.openDocument(pcbUuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab || pcbUuid, 60000);
  if (eda.dmt_EditorControl.activateDocument && tab) {
    await eda.dmt_EditorControl.activateDocument(tab).catch(() => {});
  }

  // 1) 解析目标板框尺寸（mm -> mil）与工艺参数
  const sizeStr = String(a.boardSize || '100x100mm');
  const m = /^([\d.]+)\s*[x×]\s*([\d.]+)\s*mm$/i.exec(sizeStr);
  let wMm = m ? parseFloat(m[1]) : 100;
  let hMm = m ? parseFloat(m[2]) : 100;
  if (!Number.isFinite(wMm) || wMm <= 5) wMm = 100;
  if (!Number.isFinite(hMm) || hMm <= 5) hMm = 100;
  let wMil = Math.round(wMm / 25.4 * 1000);
  let hMil = Math.round(hMm / 25.4 * 1000);
  const preserveExisting = !!a.preserveExistingPositions;
  const strictBoardSize = !!a.strictBoardSize;
  const copperWeight = String(a.copperWeight || '1oz');
  const mountingHoles = Number(a.mountingHoles || 0);

  // 2) 应用铜厚与线宽/间距设计规则（1oz / 2oz 同步应用到 Physics.Track 与 Safe Spacing）
  let appliedCopperRule = '';
  try {
    const ruleCfg = await eda.pcb_Drc.getCurrentRuleConfiguration();
    const cfg = ruleCfg && ruleCfg.config ? ruleCfg.config : null;
    const trackRules = cfg && cfg.Physics ? cfg.Physics.Track : null;
    const spaceRules = cfg && cfg.Spacing ? cfg.Spacing['Safe Spacing'] : null;
    const want2oz = /2\s*oz/i.test(copperWeight);
    let dirty = false;
    if (trackRules && trackRules.copperThickness1oz && trackRules.copperThickness2oz) {
      trackRules.copperThickness1oz.isSetDefault = !want2oz;
      trackRules.copperThickness2oz.isSetDefault = want2oz;
      if (want2oz && trackRules.copperThickness2oz.form && trackRules.copperThickness2oz.form.data && trackRules.copperThickness2oz.form.data['1']) {
        // 2oz 默认线宽保持 10mil (0.254mm)，既发挥 70um 双倍铜厚载流优势，又避免 0.5mm 间距 Type-C/LQFP 焊盘被 20mil 粗线横向溢出引发间距违规
        trackRules.copperThickness2oz.form.data['1'].defaultValue = Math.min(
          0.305, Math.max(0.254, Number(trackRules.copperThickness2oz.form.data['1'].defaultValue || 0.254))
        );
      }
      appliedCopperRule = want2oz ? 'copperThickness2oz' : 'copperThickness1oz';
      dirty = true;
    }
    if (spaceRules && spaceRules.copperThickness1oz && spaceRules.copperThickness2oz) {
      spaceRules.copperThickness1oz.isSetDefault = !want2oz;
      spaceRules.copperThickness2oz.isSetDefault = want2oz;
      dirty = true;
    }
    if (dirty) {
      await eda.pcb_Drc.overwriteCurrentRuleConfiguration(cfg);
    }
  } catch (e) {}

  // 3) 清理旧板框/旧覆铜/旧走线/旧孤立定位孔，从原理图同步器件与网络
  const oldOutlines = await eda.pcb_PrimitivePolyline.getAll(undefined, 11).catch(() => []);
  if (Array.isArray(oldOutlines) && oldOutlines.length) {
    await eda.pcb_PrimitivePolyline.delete(oldOutlines.map(p => p.getState_PrimitiveId())).catch(() => {});
  }
  const oldPours = await eda.pcb_PrimitivePour.getAll().catch(() => []);
  if (Array.isArray(oldPours) && oldPours.length) {
    await eda.pcb_PrimitivePour.delete(oldPours.map(p => p.getState_PrimitiveId())).catch(() => {});
  }
  try {
    const oldPads = await eda.pcb_PrimitivePad.getAll(12).catch(() => []);
    const oldMh = (Array.isArray(oldPads) ? oldPads : []).filter(p => /^MH\d+$/i.test(String(p.getState_PadNumber ? p.getState_PadNumber() : '')));
    if (oldMh.length) await eda.pcb_PrimitivePad.delete(oldMh.map(p => p.getState_PrimitiveId())).catch(() => {});
  } catch (e) {}
  await eda.pcb_Document.clearRouting().catch(() => {});
  try {
    if (eda.pcb_PrimitiveVia && eda.pcb_PrimitiveVia.getAll && eda.pcb_PrimitiveVia.delete) {
      const oldVias = await eda.pcb_PrimitiveVia.getAll().catch(() => []);
      const viaIds = (Array.isArray(oldVias) ? oldVias : []).map(v => v && v.getState_PrimitiveId ? v.getState_PrimitiveId() : '').filter(Boolean);
      if (viaIds.length) await eda.pcb_PrimitiveVia.delete(viaIds).catch(() => {});
    }
  } catch (e) {}

  await eda.dmt_Project.waitForReady(undefined, 30000).catch(() => {});
  const schUuid = board.schematic ? board.schematic.uuid : undefined;
  let imported = await eda.pcb_Document.importChanges(schUuid, true).catch(() => false);
  let rawPcbComps = await eda.pcb_PrimitiveComponent.getAll().catch(() => []);
  let pcbComps = (Array.isArray(rawPcbComps) ? rawPcbComps : []).filter(c => c && c.getState_PrimitiveId);
  if (!imported && !pcbComps.length) {
    await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-imp-' + Math.random(), 1500, r));
    imported = await eda.pcb_Document.importChanges(schUuid, true).catch(() => false);
    rawPcbComps = await eda.pcb_PrimitiveComponent.getAll().catch(() => []);
    pcbComps = (Array.isArray(rawPcbComps) ? rawPcbComps : []).filter(c => c && c.getState_PrimitiveId);
  }
  const diodeCount = pcbComps.filter(c => /^D\d+$/i.test(String(c.getState_Designator ? c.getState_Designator() : ''))).length;
  const margin = Math.min(200, Math.max(120, Math.round(Math.min(wMil, hMil) * 0.08)));

  const compInfos = [];
  for (const c of pcbComps) {
    const pid = c.getState_PrimitiveId();
    const ref = String(c.getState_Designator() || '');
    const name = String(c.getState_Name() || '');
    const curX = Number(c.getState_X ? c.getState_X() : 0);
    const curY = Number(c.getState_Y ? c.getState_Y() : 0);
    let sigNets = [];
    let pwrNets = [];
    let pinOffsetsByNet = {};
    // 0402 LED 阵列避让盒：必须大于焊盘实际外缘跨度，否则相邻 LED 焊盘物理重叠
    // （实测 minDistance=0 / 要求 clearance=0.6mm → 684 处 SMD Pad 间距违规）。
    // 0402 焊盘外缘约 70mil，取 90x70mil 留裕量。
    let minDx = -45, maxDx = 45, minDy = -35, maxDy = 35;
    // 大批量 LED 阵列使用 0402 紧凑盒以提速，主控/接口/辅助芯片始终获取真实焊盘包围盒与信号网络
    if (pcbComps.length <= 40 || !/^D\d+$/i.test(ref)) {
      minDx = -60; maxDx = 60; minDy = -60; maxDy = 60;
      try {
        const pins = await c.getAllPins();
        if (Array.isArray(pins) && pins.length) {
          let loX = Infinity, hiX = -Infinity, loY = Infinity, hiY = -Infinity;
          const netSet = new Set();
          const pwrSet = new Set();
          for (const p of pins) {
            const px = Number(p.getState_X());
            const py = Number(p.getState_Y());
            const hasXY = Number.isFinite(px) && Number.isFinite(py);
            if (p.getState_Net) {
              const nn = String(p.getState_Net() || '').trim().toUpperCase();
              if (nn && /^(?:VCC|VDD|VBUS|VBAT|VIN|VOUT|AVDD|DVDD|PVDD|1V1_CORE|\+?5V|\+?3V3|\+?3\.3V|\+?12V|\+?24V)$/.test(nn)) pwrSet.add(nn);
              else if (nn && !/^(?:GND|VSS|AGND|PGND|DGND|NC)$/.test(nn)) netSet.add(nn);
              if (nn && hasXY && !/^(?:GND|VSS|AGND|PGND|DGND|NC)$/.test(nn)) {
                if (!pinOffsetsByNet[nn]) pinOffsetsByNet[nn] = [];
                if (pinOffsetsByNet[nn].length < 8) pinOffsetsByNet[nn].push({ dx: px - curX, dy: py - curY });
              }
            }
            if (hasXY) {
              loX = Math.min(loX, px - curX);
              hiX = Math.max(hiX, px - curX);
              loY = Math.min(loY, py - curY);
              hiY = Math.max(hiY, py - curY);
            }
          }
          sigNets = [...netSet];
          pwrNets = [...pwrSet];
          if (Number.isFinite(loX)) {
            const isCompact2Pin = pins.length <= 2 && !/^(?:J|SW|K|U|L|BT)/i.test(ref) && (hiX - loX) <= 120 && (hiY - loY) <= 120;
            const isBattery = /^BT/i.test(ref) || /18650|battery|电池/i.test(name);
            const isPowerInd = /^L/i.test(ref) && ((hiX - loX) >= 150 || /swpa|cdrh|470|6045|8040|1040/i.test(name));
            const isPowerDiode = /^D/i.test(ref) && /ss[1-5]|sma|smb|smc|m7|1n58|sr[1-5]/i.test(name);
            const padPad = isPowerInd ? 185 : (isBattery ? 155 : (isPowerDiode ? 105 : (isCompact2Pin ? 42 : ((/^(?:J|SW|K|U)/i.test(ref) || pins.length >= 6) ? 105 : 70))));
            minDx = loX - padPad; maxDx = hiX + padPad;
            minDy = loY - padPad; maxDy = hiY + padPad;
          }
        }
      } catch (e) {}
    }
    compInfos.push({
      comp: c, pid, ref, name, curX, curY, sigNets, pwrNets, pinOffsetsByNet,
      minDx, maxDx, minDy, maxDy,
      spanW: maxDx - minDx,
      spanH: maxDy - minDy,
    });
  }

  let boardSizeAdjusted = false;
  if (!preserveExisting) {
    const maxCompW = compInfos.reduce((mx, ci) => Math.max(mx, ci.spanW), 0);
    const maxCompH = compInfos.reduce((mx, ci) => Math.max(mx, ci.spanH), 0);
    const needW = Math.ceil(maxCompW + margin * 2 + 240);
    const needH = Math.ceil(maxCompH + margin * 2 + 240);
    if (strictBoardSize && (needW > wMil || needH > hMil)) {
      return {
        ok: false,
        error: `器件封装尺寸(${Math.round(maxCompW * 0.0254)}x${Math.round(maxCompH * 0.0254)}mm)超出严格锁定板框 ${wMm}x${hMm}mm`,
      };
    }
    if (needW > wMil) { wMil = needW; wMm = Math.round(wMil * 25.4 / 100) / 10; boardSizeAdjusted = true; }
    const hasGiant = compInfos.some(ci => ci.spanW > 1800);
    if (hasGiant && hMil < 1800) { hMil = 1800; hMm = Math.round(hMil * 25.4 / 100) / 10; boardSizeAdjusted = true; }
    else if (needH > hMil) { hMil = needH; hMm = Math.round(hMil * 25.4 / 100) / 10; boardSizeAdjusted = true; }
    const expandScale = Number(a.boardExpandScale || 1.0);
    if (!strictBoardSize && Number.isFinite(expandScale) && expandScale > 1.01) {
      wMil = Math.round(wMil * Math.min(1.25, expandScale));
      hMil = Math.round(hMil * Math.min(1.25, expandScale));
      wMm = Math.round(wMil * 25.4 / 100) / 10;
      hMm = Math.round(hMil * 25.4 / 100) / 10;
      boardSizeAdjusted = true;
    }
  }

  // 绘制最终板框（层 11 = BOARD_OUTLINE）
  const outlinePoly = eda.pcb_MathPolygon.createPolygon([0, 0, 'L', wMil, 0, wMil, hMil, 0, hMil, 0, 0]);
  if (!outlinePoly) throw new Error('createPolygon for board outline failed');
  const outlinePrim = await eda.pcb_PrimitivePolyline.create('', 11, outlinePoly, 10, false);
  if (!outlinePrim) throw new Error('board outline polyline create failed');

  const usableW = Math.max(200, wMil - 2 * margin);
  const usableH = Math.max(200, hMil - 2 * margin);

  const placedCoords = [];
  const placedBoxes = [];
  let edgeZoneRightX = margin;

  // 5) 放置四角定位孔（在覆铜之前放置，使覆铜重建自动让出安全间距）
  let placedHoles = 0;
  if (mountingHoles >= 4 && wMil >= 1200 && hMil >= 1000) {
    const mhInset = 150;
    const corners = [
      [mhInset, mhInset],
      [wMil - mhInset, mhInset],
      [mhInset, hMil - mhInset],
      [wMil - mhInset, hMil - mhInset],
    ];
    for (let idx = 0; idx < corners.length; idx++) {
      const [hx, hy] = corners[idx];
      try {
        const pad = await eda.pcb_PrimitivePad.create(
          12, 'MH' + (idx + 1), hx, hy, 0, ['ELLIPSE', 140, 140], '', ['ROUND', 110], 0, 0, 0, false, 0
        );
        if (pad) {
          placedHoles++;
          placedBoxes.push({ x1: hx - 110, x2: hx + 110, y1: hy - 110, y2: hy + 110 });
        }
      } catch (e) {}
    }
  }

  function isGiantComp(ci) { return ci.spanW > usableW * 0.65 || ci.spanH > usableH * 0.55; }
  function isEdgeComp(ci) {
    return /^(J|P|USB|CON)/i.test(ci.ref) || /TYPE-C|USB|HDMI|SWD/i.test(ci.name);
  }
  function isCoreIc(ci) {
    return /^U/i.test(ci.ref) && !/LED/i.test(ci.name);
  }
  function isInsideWithPads(ci) {
    return (ci.curX + ci.minDx >= margin * 0.5)
        && (ci.curX + ci.maxDx <= wMil - margin * 0.5)
        && (ci.curY + ci.minDy >= margin * 0.5)
        && (ci.curY + ci.maxDy <= hMil - margin * 0.5);
  }
  function clampCoord(ci, tx, ty) {
    const minX = margin - ci.minDx;
    const maxX = Math.max(minX, wMil - margin - ci.maxDx);
    const minY = margin - ci.minDy;
    const maxY = Math.max(minY, hMil - margin - ci.maxDy);
    return {
      x: Math.round(Math.min(maxX, Math.max(minX, tx))),
      y: Math.round(Math.min(maxY, Math.max(minY, ty))),
    };
  }
  function boxesOverlap(aBox, bBox) {
    return aBox.x1 < bBox.x2 && aBox.x2 > bBox.x1 && aBox.y1 < bBox.y2 && aBox.y2 > bBox.y1;
  }
  function placeNonOverlapping(ci, prefX, prefY, zone) {
    const pos0 = clampCoord(ci, prefX, prefY);
    if (!placedBoxes.length) {
      placedBoxes.push({ x1: pos0.x + ci.minDx, x2: pos0.x + ci.maxDx, y1: pos0.y + ci.minDy, y2: pos0.y + ci.maxDy });
      placedCoords.push({ ref: ci.ref, name: ci.name, x: pos0.x, y: pos0.y, zone });
      return pos0;
    }
    const cand0 = { x1: pos0.x + ci.minDx, x2: pos0.x + ci.maxDx, y1: pos0.y + ci.minDy, y2: pos0.y + ci.maxDy };
    if (!placedBoxes.some(b => boxesOverlap(cand0, b)) && (zone === 'edge' || zone === 'bulk' || cand0.x1 >= edgeZoneRightX)) {
      placedBoxes.push(cand0);
      placedCoords.push({ ref: ci.ref, name: ci.name, x: pos0.x, y: pos0.y, zone });
      return pos0;
    }
    const step = Math.max(75, Math.min(180, Math.round(Math.min(ci.spanW, ci.spanH) * 0.45)));
    let bestP = null;
    let bestCost = Infinity;
    for (let gy = margin - ci.minDy; gy <= hMil - margin - ci.maxDy; gy += step) {
      for (let gx = margin - ci.minDx; gx <= wMil - margin - ci.maxDx; gx += step) {
        const p = clampCoord(ci, gx, gy);
        const box = { x1: p.x + ci.minDx, x2: p.x + ci.maxDx, y1: p.y + ci.minDy, y2: p.y + ci.maxDy };
        if (!placedBoxes.some(b => boxesOverlap(box, b))) {
          const edgePenalty = (zone !== 'edge' && zone !== 'bulk' && box.x1 < edgeZoneRightX) ? 9000000 : 0;
          const cost = edgePenalty + (p.x - pos0.x) * (p.x - pos0.x) + (p.y - pos0.y) * (p.y - pos0.y);
          if (cost < bestCost) { bestCost = cost; bestP = p; }
        }
      }
    }
    const chosen = bestP || pos0;
    placedBoxes.push({ x1: chosen.x + ci.minDx, x2: chosen.x + ci.maxDx, y1: chosen.y + ci.minDy, y2: chosen.y + ci.maxDy });
    placedCoords.push({ ref: ci.ref, name: ci.name, x: chosen.x, y: chosen.y, zone });
    return chosen;
  }
  function placeNearAnchor(ci, anchor, zone, maxYLimit, anchorCi, targetNet, targetPin) {
    if (!anchor) return null;
    let dirs = [];
    if (anchorCi && Number.isFinite(anchorCi.minDx) && Number.isFinite(anchorCi.maxDx)
        && Number.isFinite(anchorCi.minDy) && Number.isFinite(anchorCi.maxDy)) {
      const aL = anchor.x + anchorCi.minDx;
      const aR = anchor.x + anchorCi.maxDx;
      const aB = anchor.y + anchorCi.minDy;
      const aT = anchor.y + anchorCi.maxDy;
      const halfSpanX = Math.max(0, Math.round((anchorCi.maxDx - anchorCi.minDx) * 0.35));
      const halfSpanY = Math.max(0, Math.round((anchorCi.maxDy - anchorCi.minDy) * 0.35));
      const xShifts = [0, -halfSpanX, halfSpanX];
      const yShifts = [0, -halfSpanY, halfSpanY];
      const pinOffsets = targetPin
        ? [targetPin]
        : ((targetNet && anchorCi.pinOffsetsByNet && anchorCi.pinOffsetsByNet[targetNet]) || null);
      for (const gap of [20, 58]) {
        const ring = [];
        for (const ys of yShifts) {
          ring.push([aR - ci.minDx + gap - anchor.x, ys]);
          ring.push([aL - ci.maxDx - gap - anchor.x, ys]);
        }
        for (const xs of xShifts) {
          ring.push([xs, aT - ci.minDy + gap - anchor.y]);
          ring.push([xs, aB - ci.maxDy - gap - anchor.y]);
        }
        if (pinOffsets && pinOffsets.length) {
          ring.sort((d1, d2) => {
            const p1x = anchor.x + d1[0], p1y = anchor.y + d1[1];
            const p2x = anchor.x + d2[0], p2y = anchor.y + d2[1];
            let m1 = Infinity, m2 = Infinity;
            for (const po of pinOffsets) {
              const tx = anchor.x + po.dx, ty = anchor.y + po.dy;
              m1 = Math.min(m1, (p1x - tx) * (p1x - tx) + (p1y - ty) * (p1y - ty));
              m2 = Math.min(m2, (p2x - tx) * (p2x - tx) + (p2y - ty) * (p2y - ty));
            }
            return m1 - m2;
          });
        }
        dirs.push(...ring);
      }
    } else {
      dirs.push(
        [125, 0], [-125, 0], [0, 125], [0, -125],
        [115, 85], [-115, 85], [115, -85], [-115, -85],
        [175, 0], [-175, 0], [0, 175], [0, -175]
      );
    }
    for (const [dx, dy] of dirs) {
      const p = clampCoord(ci, anchor.x + dx, anchor.y + dy);
      if (maxYLimit !== undefined && p.y + ci.maxDy > maxYLimit) continue;
      const box = { x1: p.x + ci.minDx, x2: p.x + ci.maxDx, y1: p.y + ci.minDy, y2: p.y + ci.maxDy };
      if ((zone === 'edge' || zone === 'bulk' || box.x1 >= edgeZoneRightX) && !placedBoxes.some(b => boxesOverlap(box, b))) {
        placedBoxes.push(box);
        placedCoords.push({ ref: ci.ref, name: ci.name, x: p.x, y: p.y, zone });
        return p;
      }
    }
    return null;
  }

  function pickDecouplingAnchor(icList, pn, assignedMap, cursorMap) {
    if (!icList || !icList.length) return null;
    // Phase 1: 每个 IC 至少分配 1 颗去耦电容
    let chosen = icList.find(it => (assignedMap.get(`${it.ci.ref}:${pn}`) || []).length === 0);
    // Phase 2: 对仍有未覆盖电源脚的 IC，选覆盖数最少者并按最远点采样(FPS)覆盖对侧脚
    if (!chosen) {
      let bestCount = Infinity;
      for (const it of icList) {
        const pins = (it.ci.pinOffsetsByNet && it.ci.pinOffsetsByNet[pn]) || [];
        const used = assignedMap.get(`${it.ci.ref}:${pn}`) || [];
        if (used.length < pins.length && used.length < bestCount) {
          bestCount = used.length;
          chosen = it;
        }
      }
    }
    if (!chosen) {
      const idx = cursorMap.get(pn) || 0;
      chosen = icList[idx % icList.length];
      cursorMap.set(pn, idx + 1);
    }
    const key = `${chosen.ci.ref}:${pn}`;
    const used = assignedMap.get(key) || [];
    const pins = (chosen.ci.pinOffsetsByNet && chosen.ci.pinOffsetsByNet[pn]) || [];
    let targetPin = null;
    if (pins.length) {
      if (!used.length) {
        targetPin = pins[0];
      } else {
        let bestDist = -1;
        for (const p of pins) {
          let minD = Infinity;
          for (const u of used) {
            minD = Math.min(minD, (p.dx - u.dx) * (p.dx - u.dx) + (p.dy - u.dy) * (p.dy - u.dy));
          }
          if (minD > bestDist) { bestDist = minD; targetPin = p; }
        }
      }
      if (targetPin) {
        used.push(targetPin);
        assignedMap.set(key, used);
      }
    } else {
      used.push({ dx: 0, dy: 0 });
      assignedMap.set(key, used);
    }
    return { anchorObj: chosen, targetPin };
  }

  function isLedMatrixComp(ci) {
    return (/LED/i.test(ci.name) || (diodeCount > 24 && /^D\d+$/i.test(ci.ref))) && !isEdgeComp(ci) && !isCoreIc(ci);
  }
  const toPlace = [];
  for (const ci of compInfos) {
    const keepMatrixLed = preserveExisting && diodeCount > 24 && isLedMatrixComp(ci) && !(ci.curX === 0 && ci.curY === 0);
    if (keepMatrixLed || (preserveExisting && isInsideWithPads(ci) && !(ci.curX === 0 && ci.curY === 0))) {
      placedCoords.push({ ref: ci.ref, name: ci.name, x: ci.curX, y: ci.curY, kept: true });
      placedBoxes.push({ x1: ci.curX + ci.minDx, x2: ci.curX + ci.maxDx, y1: ci.curY + ci.minDy, y2: ci.curY + ci.maxDy });
    } else {
      toPlace.push(ci);
    }
  }
  const giantComps = toPlace.filter(isGiantComp);
  const normalPool = toPlace.filter(ci => !isGiantComp(ci));
  const edgeComps = normalPool.filter(isEdgeComp);
  const icComps = normalPool.filter(ci => !isEdgeComp(ci) && isCoreIc(ci));
  const ledMatrixComps = normalPool.filter(isLedMatrixComp).sort((a, b) => {
    const na = parseInt(String(a.ref || '').replace(/\D+/g, ''), 10) || 0;
    const nb = parseInt(String(b.ref || '').replace(/\D+/g, ''), 10) || 0;
    return na - nb;
  });
  const supportComps = normalPool.filter(ci => !isEdgeComp(ci) && !isCoreIc(ci) && !isLedMatrixComp(ci));
  const hasLedMatrix = ledMatrixComps.length > 24;

  let circuitBottomY = margin;
  for (let i = 0; i < giantComps.length; i++) {
    const ci = giantComps[i];
    const pos = placeNonOverlapping(ci, wMil / 2, circuitBottomY - ci.minDy + i * (ci.spanH + 120), 'bulk');
    await eda.pcb_PrimitiveComponent.modify(ci.pid, { x: pos.x, y: pos.y, rotation: 0 });
    circuitBottomY = Math.max(circuitBottomY, pos.y + ci.maxDy + 180);
  }

  const remH = Math.max(400, hMil - margin - circuitBottomY);

  if (hasLedMatrix) {
    // 32x8 点阵专布局：点阵紧凑占上方 ~37% 区域，控制芯片与辅料（大器件优先占行，0603紧跟补空）稳固放在下半区
    const matReservedY = hMil - margin - Math.min(610, Math.round(remH * 0.37));
    const matrixBarrier = { x1: 0, x2: wMil, y1: matReservedY - 25, y2: hMil };
    placedBoxes.push(matrixBarrier);

    let curCtrlX = margin + 25;
    let curCtrlY = circuitBottomY + 25;
    let rowMaxH = 0;
    let ctrlTopY = circuitBottomY;
    const matNetAnchor = new Map();
    const matIcPwrAnchor = new Map();
    const matIcPwrCursor = new Map();
    const matIcAssigned = new Map();
    const recordMatAnchor = (ci, pos) => {
      for (const sn of (ci.sigNets || [])) {
        if (!matNetAnchor.has(sn) || /^Y/i.test(ci.ref)) matNetAnchor.set(sn, { pos, ci });
      }
      if (/^U/i.test(ci.ref)) {
        for (const pn of (ci.pwrNets || [])) {
          if (!matIcPwrAnchor.has(pn)) matIcPwrAnchor.set(pn, []);
          matIcPwrAnchor.get(pn).push({ pos, ci });
        }
      }
    };
    const sortedSupport = [...supportComps].sort((a, b) => {
      // 晶振优先靠近主控，去耦/负载电容紧跟晶振与 IC（避免被尺寸排序甩到板边 50mm 外）
      const pa = /^Y/i.test(a.ref) ? 0 : (/^C/i.test(a.ref) ? 1 : 2);
      const pb = /^Y/i.test(b.ref) ? 0 : (/^C/i.test(b.ref) ? 1 : 2);
      if (pa !== pb) return pa - pb;
      return (b.spanW * b.spanH) - (a.spanW * a.spanH);
    });
    for (const ci of [...edgeComps, ...icComps, ...sortedSupport]) {
      const isCompact = ci.spanW <= 165 && ci.spanH <= 145;
      const gapX = isCompact ? 30 : 65;
      const gapY = rowMaxH <= 130 ? 32 : 45;
      const bw = Math.max(95, ci.spanW + 15);
      const bh = Math.max(90, ci.spanH + 15);
      let anchorObj = null;
      let anchorNet = null;
      let anchorPin = null;
      if (/^(?:Y|C)/i.test(ci.ref)) {
        for (const sn of (ci.sigNets || [])) {
          if (matNetAnchor.has(sn)) { anchorObj = matNetAnchor.get(sn); anchorNet = sn; break; }
        }
        if (!anchorObj && /^C/i.test(ci.ref) && ci.pwrNets && ci.pwrNets.length) {
          for (const pn of ci.pwrNets) {
            const picked = pickDecouplingAnchor(matIcPwrAnchor.get(pn), pn, matIcAssigned, matIcPwrCursor);
            if (picked) {
              anchorObj = picked.anchorObj;
              anchorNet = pn;
              anchorPin = picked.targetPin;
              break;
            }
          }
        }
      }
      const anchor = anchorObj ? anchorObj.pos : null;
      const anchorCi = anchorObj ? anchorObj.ci : null;
      if (!anchor && curCtrlX - ci.minDx + bw > wMil - margin && curCtrlX > margin + 50) {
        curCtrlX = margin + 25;
        curCtrlY += rowMaxH + gapY;
        rowMaxH = 0;
      }
      const maxCtrlY = matReservedY - 35 - ci.maxDy;
      const minCtrlY = circuitBottomY - ci.minDy + 10;
      const prefX = anchor ? Math.max(margin - ci.minDx + 10, anchor.x + 120) : Math.max(margin - ci.minDx + 10, curCtrlX - ci.minDx);
      const prefY = anchor ? Math.min(maxCtrlY, Math.max(minCtrlY, anchor.y + 60)) : Math.min(maxCtrlY, curCtrlY - ci.minDy);
      const zoneTag = isEdgeComp(ci) ? 'edge' : (isCoreIc(ci) ? 'core' : 'support');
      const pos = (anchor && placeNearAnchor(ci, anchor, zoneTag, matReservedY - 35, anchorCi, anchorNet, anchorPin))
        || placeNonOverlapping(ci, prefX, prefY, zoneTag);
      recordMatAnchor(ci, pos);
      await eda.pcb_PrimitiveComponent.modify(ci.pid, { x: pos.x, y: pos.y, rotation: 0 });
      if (!anchor) {
        curCtrlX = pos.x + ci.maxDx + gapX;
        rowMaxH = Math.max(rowMaxH, bh);
      }
      ctrlTopY = Math.max(ctrlTopY, pos.y + ci.maxDy + 30);
    }

    const barrierIdx = placedBoxes.indexOf(matrixBarrier);
    if (barrierIdx >= 0) placedBoxes.splice(barrierIdx, 1);

    const matBottomY = Math.max(ctrlTopY + 20, matReservedY);
    const matH = Math.max(300, hMil - margin - matBottomY);
    const cols = ledMatrixComps.length === 256 ? 32 : Math.ceil(Math.sqrt(ledMatrixComps.length * (usableW / matH)));
    const rows = Math.ceil(ledMatrixComps.length / cols);
    const stepX = Math.max(62, Math.floor((usableW - 60) / Math.max(cols - 1, 1)));
    const stepY = Math.max(50, Math.floor((matH - 60) / Math.max(rows - 1, 1)));
    for (let i = 0; i < ledMatrixComps.length; i++) {
      const ci = ledMatrixComps[i];
      const tx = margin + 30 + (i % cols) * stepX;
      const ty = matBottomY + 30 + Math.floor(i / cols) * stepY;
      const pos = clampCoord(ci, tx, ty);
      placedCoords.push({ ref: ci.ref, name: ci.name, x: pos.x, y: pos.y, zone: 'matrix' });
      placedBoxes.push({ x1: pos.x + ci.minDx, x2: pos.x + ci.maxDx, y1: pos.y + ci.minDy, y2: pos.y + ci.maxDy });
      await eda.pcb_PrimitiveComponent.modify(ci.pid, { x: pos.x, y: pos.y, rotation: 0 });
    }
    placedBoxes.push({ x1: 0, x2: wMil, y1: matBottomY - 30, y2: hMil });
  } else {
    const netAnchorPos = new Map();
    const icPwrAnchors = new Map();
    const icPwrCursor = new Map();
    const icPwrAssigned = new Map();
    const recordAnchors = (ci, pos) => {
      for (const sn of (ci.sigNets || [])) {
        if (!netAnchorPos.has(sn) || /^Y/i.test(ci.ref)) netAnchorPos.set(sn, { pos, ci });
      }
      if (/^U/i.test(ci.ref)) {
        for (const pn of (ci.pwrNets || [])) {
          if (!icPwrAnchors.has(pn)) icPwrAnchors.set(pn, []);
          icPwrAnchors.get(pn).push({ pos, ci });
        }
      }
    };

    for (let i = 0; i < edgeComps.length; i++) {
      const ci = edgeComps[i];
      const ty = circuitBottomY + 120 + i * Math.min(360, Math.floor(remH / Math.max(edgeComps.length, 1)));
      const pos = placeNonOverlapping(ci, margin - ci.minDx + 40, ty, 'edge');
      edgeZoneRightX = Math.max(edgeZoneRightX, pos.x + ci.maxDx + 60);
      recordAnchors(ci, pos);
      await eda.pcb_PrimitiveComponent.modify(ci.pid, { x: pos.x, y: pos.y, rotation: 0 });
    }

    const icStartX = margin + Math.round(usableW * (edgeComps.length ? 0.34 : 0.18));
    const icStepX = 560;
    const icStepY = 500;
    const icCols = Math.max(1, Math.min(icComps.length, Math.max(1, Math.floor(usableW * 0.52 / icStepX))));
    for (let i = 0; i < icComps.length; i++) {
      const ci = icComps[i];
      const tx = icStartX + (i % icCols) * icStepX;
      const ty = circuitBottomY + 180 + Math.floor(i / icCols) * icStepY;
      const pos = placeNonOverlapping(ci, tx, ty, 'core');
      recordAnchors(ci, pos);
      await eda.pcb_PrimitiveComponent.modify(ci.pid, { x: pos.x, y: pos.y, rotation: 0 });
    }

    // 伴随器件优先（晶振 -> 晶振负载电容 -> Buck 开关热回路 -> 去耦电容 -> 电感/开关/MOSFET -> 其他阻容 LED）
    const isXtalCap = (c) => /^C/i.test(c.ref) && (c.sigNets || []).some(n => /^(?:HSE|LSE|OSC|XTAL)/i.test(n));
    const isBuckHotLoop = (c) => /^(?:L|D)/i.test(c.ref) && (c.sigNets || []).some(n => /^(?:BUCK_SW|SW)$/i.test(n));
    const passivePriority = (c) => {
      if (/^Y/i.test(c.ref)) return 0;
      if (isXtalCap(c)) return 1;
      if (isBuckHotLoop(c)) return 1.5;
      if (/^C/i.test(c.ref)) return 2;
      if (/^(?:L|Q|K|F|BZ)/i.test(c.ref)) return 3;
      return 4;
    };
    const passiveComps = [...supportComps, ...ledMatrixComps].sort((a, b) => passivePriority(a) - passivePriority(b));
    const rightStartX = margin + Math.round(usableW * (icComps.length || edgeComps.length ? 0.60 : 0.12));
    const rightW = Math.max(240, wMil - margin - rightStartX);
    const cols = Math.max(1, Math.floor(rightW / 240));
    const stepX = Math.min(280, Math.max(200, Math.floor(rightW / cols)));
    const rows = Math.ceil(passiveComps.length / cols);
    const stepY = Math.min(240, Math.max(160, Math.floor(remH / Math.max(rows, 1))));
    for (let i = 0; i < passiveComps.length; i++) {
      const ci = passiveComps[i];
      let anchorObj = null;
      let anchorNet = null;
      let anchorPin = null;
      let isCapAnchor = false;
      for (const sn of (ci.sigNets || [])) {
        if (netAnchorPos.has(sn)) { anchorObj = netAnchorPos.get(sn); anchorNet = sn; isCapAnchor = /^C/i.test(ci.ref); break; }
      }
      // 无信号网的去耦电容按电源轨最远点采样(FPS)逐脚贴靠对应的 U* 芯片各侧（ST AN2586）
      if (!anchorObj && /^C/i.test(ci.ref) && ci.pwrNets && ci.pwrNets.length) {
        for (const pn of ci.pwrNets) {
          const picked = pickDecouplingAnchor(icPwrAnchors.get(pn), pn, icPwrAssigned, icPwrCursor);
          if (picked) {
            anchorObj = picked.anchorObj;
            anchorNet = pn;
            anchorPin = picked.targetPin;
            isCapAnchor = true;
            break;
          }
        }
      }
      const anchor = anchorObj ? anchorObj.pos : null;
      const anchorCi = anchorObj ? anchorObj.ci : null;
      const gridX = rightStartX + (i % cols) * stepX;
      const gridY = circuitBottomY + 80 + Math.floor(i / cols) * stepY;
      const offX = isCapAnchor ? 130 : 190;
      const offY = isCapAnchor ? 70 : 90;
      const prefX = anchor ? anchor.x + offX : gridX;
      const prefY = anchor ? anchor.y + offY : gridY;
      const nearZone = (anchorCi && (/^Y/i.test(anchorCi.ref) || isXtalCap(ci) || isBuckHotLoop(ci) || /^C/i.test(ci.ref))) ? 'bulk' : 'peripheral';
      const pos = (anchor && placeNearAnchor(ci, anchor, nearZone, undefined, anchorCi, anchorNet, anchorPin))
        || placeNonOverlapping(ci, prefX, prefY, 'peripheral');
      recordAnchors(ci, pos);
      await eda.pcb_PrimitiveComponent.modify(ci.pid, { x: pos.x, y: pos.y, rotation: 0 });
    }
  }

  // 6) 创建电源网络类 POWER_RAILS（区分电源地与信号网）
  const powerNetClassNets = [];
  try {
    const allNetNames = await eda.pcb_Net.getAllNetsName().catch(() => []);
    for (const n of (Array.isArray(allNetNames) ? allNetNames : [])) {
      if (/^(vcc|vdd|vbus|vbat|vin|5v|3v3|3\.3v|12v|24v|gnd|vss|agnd|pgnd)$/i.test(String(n).trim())) {
        powerNetClassNets.push(String(n));
      }
    }
    if (powerNetClassNets.length) {
      await eda.pcb_Drc.createNetClass('POWER_RAILS', powerNetClassNets, { r: 255, g: 120, b: 0, alpha: 1 }).catch(() => {});
    }
  } catch (e) {}

  async function clearManagedPours() {
    const existingPours = await eda.pcb_PrimitivePour.getAll().catch(() => []);
    const staleIds = [];
    for (const ep of (Array.isArray(existingPours) ? existingPours : [])) {
      try {
        const eid = ep.getState_PrimitiveId ? String(ep.getState_PrimitiveId() || '') : '';
        const eName = ep.getState_PourName ? String(ep.getState_PourName() || '') : (ep.getState_Name ? String(ep.getState_Name() || '') : '');
        if (eid && (!eName || /_(?:TOP|BOT|IN1|INPWR)$/i.test(eName))) staleIds.push(eid);
      } catch (e) {}
    }
    if (staleIds.length && eda.pcb_PrimitivePour.delete) {
      await eda.pcb_PrimitivePour.delete(staleIds).catch(() => {});
    }
  }

  // 先清理旧布线与旧覆铜区，避免保位置改版重布时旧铺铜阻挡自动布线器
  try {
    await clearManagedPours();
    if (preserveExisting) {
      await eda.pcb_Document.clearRouting().catch(() => {});
    }
  } catch (e) {}

  await eda.pcb_Document.save();
  try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}

  // 7) 自动布线（默认 COMPLETION=1 保证布通率）
  let routed = false;
  let routeState = 'skipped';
  let routeStats = {};
  const opt = Number(a.routeOptimization !== undefined ? a.routeOptimization : 1);

  async function runAutoRoute(modeOpt) {
    const props = { optimization: modeOpt, existingPrimitiveMode: 'remove' };
    if (modeOpt === 2) {
      const allLayers = await eda.pcb_Layer.getAllLayers().catch(() => []);
      const sigLayers = (Array.isArray(allLayers) ? allLayers : []).filter(l => l.type === 'SIGNAL' && l.layerStatus === 1);
      if (sigLayers.length) props.engineConfig = { layers: sigLayers.map(l => ({ id: l.id })) };
    }
    const job = await eda.pcb_Document.startAutoRouting(props);
    let st = null;
    let logs = [];
    const waitSec = modeOpt === 1 ? 180 : 120;
    if (job && job.jobId) {
      for (let i = 0; i < waitSec; i++) {
        await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-rt-' + Math.random(), 1000, r));
        st = await eda.pcb_Document.getAutoJobStatus(job.jobId).catch(() => null);
        if (st && /completed|failed|cancelled|error/i.test(String(st.state))) break;
      }
      if (st && !/completed|failed|cancelled|error/i.test(String(st.state)) && eda.pcb_Document.cancelAutoJob) {
        await eda.pcb_Document.cancelAutoJob(job.jobId).catch(() => {});
      }
      const logSnap = await eda.pcb_Document.getAutoJobLog(job.jobId).catch(() => null);
      if (logSnap && Array.isArray(logSnap.logs)) logs = logSnap.logs.map(l => String(l.message || ''));
    }
    return { st, logs };
  }

  try {
    const r1 = await runAutoRoute(opt);
    let st = r1.st;
    let logs = r1.logs;
    if (!st || String(st.state).toLowerCase() !== 'completed') {
      const fallbackOpt = opt === 2 ? 1 : 2;
      const r2 = await runAutoRoute(fallbackOpt);
      st = r2.st;
      logs = r2.logs;
    }
    if (st) {
      routeState = String(st.state || 'unknown');
      routed = routeState.toLowerCase() === 'completed';
    }
    for (const line of logs) {
      const mRt = /Routabitity:\s*([\d.]+%)/i.exec(line);
      if (mRt) routeStats.routability = mRt[1];
      const mTr = /Added traces:\s*(\d+)/i.exec(line);
      if (mTr) routeStats.addedTraces = Number(mTr[1]);
      const mVia = /Added vars:\s*(\d+)/i.exec(line);
      if (mVia) routeStats.addedVias = Number(mVia[1]);
    }
  } catch (e) {
    routeState = 'error: ' + String(e && e.message ? e.message : e).slice(0, 120);
  }

  // 8) 覆铜（2层在顶/底层铺 GND；4层额外在内电层15铺 GND，并在内电层16铺主电源轨）
  let pouredCount = 0;
  let pouredNets = [];
  async function applyCopperPours() {
    const curNets = [];
    let curCount = 0;
    const netNames = await eda.pcb_Net.getAllNetsName().catch(() => []);
    const netSet = new Map();
    for (const n of (Array.isArray(netNames) ? netNames : [])) {
      netSet.set(String(n).toUpperCase(), String(n));
    }
    const targets = Array.isArray(a.pourNets) && a.pourNets.length ? a.pourNets : ['GND'];
    const pourMargin = 35;
    if (wMil > pourMargin * 4 && hMil > pourMargin * 4) {
      const pourPoly = eda.pcb_MathPolygon.createPolygon([
        'R', pourMargin, hMil - pourMargin, wMil - 2 * pourMargin, hMil - 2 * pourMargin, 0, 0
      ]);
      let innerGndLayerId = 15;
      let innerPwrLayerId = 16;
      if (Number(a.layers || 2) >= 4) {
        try {
          const allL = await eda.pcb_Layer.getAllLayers().catch(() => []);
          const copperInners = (Array.isArray(allL) ? allL : [])
            .filter(l => l && l.layerStatus === 1 && (/inner/i.test(String(l.name || '')) || Number(l.id) >= 15))
            .sort((x, y) => Number(x.id) - Number(y.id));
          const gndIn = copperInners.find(l => /gnd/i.test(String(l.name || '')) || String(l.type || '').toUpperCase() === 'GND');
          const pwrIn = copperInners.find(l => /pwr|power/i.test(String(l.name || '')) || String(l.type || '').toUpperCase() === 'POWER')
            || copperInners[copperInners.length - 1];
          if (gndIn && gndIn.id) innerGndLayerId = Number(gndIn.id);
          if (pwrIn && pwrIn.id && Number(pwrIn.id) !== innerGndLayerId) innerPwrLayerId = Number(pwrIn.id);
          else if (copperInners.length >= 2) innerPwrLayerId = Number(copperInners[copperInners.length - 1].id);
        } catch (le) {}
      }
      await clearManagedPours();
      for (const target of targets) {
        const actualNet = netSet.get(String(target).toUpperCase());
        if (!actualNet || !pourPoly) continue;
        await eda.pcb_PrimitivePour.create(actualNet, 2, pourPoly, 'solid', false, actualNet + '_BOT', 0, 10, false).catch(() => {});
        await eda.pcb_PrimitivePour.create(actualNet, 1, pourPoly, 'solid', false, actualNet + '_TOP', 1, 10, false).catch(() => {});
        if (Number(a.layers || 2) >= 4 && /^GND$/i.test(actualNet)) {
          await eda.pcb_PrimitivePour.create(actualNet, innerGndLayerId, pourPoly, 'solid', false, actualNet + '_IN1', 1, 10, false).catch(() => {});
        }
        curNets.push(actualNet);
      }
      if (Number(a.layers || 2) >= 4 && pourPoly) {
        const pwrPriority = ['5V', 'VCC', 'VBAT', 'VBUS', '3V3'];
        const innerPwr = pwrPriority.map(k => netSet.get(k)).find(Boolean);
        if (innerPwr && !curNets.includes(innerPwr)) {
          await eda.pcb_PrimitivePour.create(innerPwr, innerPwrLayerId, pourPoly, 'solid', false, innerPwr + '_INPWR', 1, 10, false).catch(() => {});
          curNets.push(innerPwr);
        }
      }
      if (curNets.length) {
        const rebuilt = await eda.pcb_PrimitivePour.rebuildAllCopperRegions().catch(() => []);
        curCount = Array.isArray(rebuilt) ? rebuilt.length : 0;
      }
    }
    return { pouredCount: curCount, pouredNets: curNets };
  }
  try {
    const pRes = await applyCopperPours();
    pouredCount = pRes.pouredCount;
    pouredNets = pRes.pouredNets;
  } catch (e) {}

  // 8.5) 去耦电容就近 GND 过孔（EMC DC-003）+ 周边安全 GND 过孔缝合（遇 DRC 违规逐孔自动回滚）
  let stitchedGndVias = 0;
  try {
    const wantStitch = a.stitchGndVias !== false && !preserveExisting && !hasLedMatrix && pcbComps.length <= 60;
    const gndPourNet = pouredNets.find(n => /^GND$/i.test(n));
    if (wantStitch && gndPourNet && wMil >= 1600 && hMil >= 1200 && eda.pcb_PrimitiveVia && eda.pcb_PrimitiveVia.create) {
      const candidates = [
        [Math.round(wMil * 0.5), margin + 75],
        [Math.round(wMil * 0.5), hMil - margin - 75],
        [wMil - margin - 75, Math.round(hMil * 0.5)],
      ];
      const createdStitchIds = [];
      for (const [vx, vy] of candidates) {
        const safe = !placedBoxes.some(b => vx >= b.x1 - 75 && vx <= b.x2 + 75 && vy >= b.y1 - 75 && vy <= b.y2 + 75);
        if (!safe) continue;
        try {
          const via = await eda.pcb_PrimitiveVia.create(gndPourNet, vx, vy, 12, 24);
          const vid = via && via.getState_PrimitiveId ? via.getState_PrimitiveId() : '';
          if (vid) createdStitchIds.push(String(vid));
        } catch (ve) {}
      }
      // EMC DC-003: 为每颗接 GND 的电容在 GND 焊盘外侧 ~1.45mm(58mil) 处打本地回流过孔，压低去耦回路电感
      for (const c of pcbComps) {
        const refC = String(c.getState_Designator ? c.getState_Designator() : '');
        if (!/^C\d+$/i.test(refC)) continue;
        try {
          const pinsC = await c.getAllPins();
          if (!Array.isArray(pinsC) || pinsC.length < 2) continue;
          const gPin = pinsC.find(p => p.getState_Net && /^(?:GND|VSS|AGND|PGND|DGND)$/i.test(String(p.getState_Net() || '').trim()));
          const oPin = pinsC.find(p => p !== gPin);
          if (!gPin || !oPin) continue;
          const gx = Number(gPin.getState_X()), gy = Number(gPin.getState_Y());
          const ox = Number(oPin.getState_X()), oy = Number(oPin.getState_Y());
          if (![gx, gy, ox, oy].every(Number.isFinite)) continue;
          const dlen = Math.hypot(gx - ox, gy - oy);
          if (dlen < 1) continue;
          const vx = Math.round(gx + ((gx - ox) / dlen) * 58);
          const vy = Math.round(gy + ((gy - oy) / dlen) * 58);
          if (vx < 60 || vx > wMil - 60 || vy < 60 || vy > hMil - 60) continue;
          const via = await eda.pcb_PrimitiveVia.create(gndPourNet, vx, vy, 12, 24);
          const vid = via && via.getState_PrimitiveId ? via.getState_PrimitiveId() : '';
          if (vid) createdStitchIds.push(String(vid));
        } catch (ce) {}
      }
      if (createdStitchIds.length) {
        const stitchSet = new Set(createdStitchIds);
        await eda.pcb_PrimitivePour.rebuildAllCopperRegions().catch(() => []);
        const drcStitch = await eda.pcb_Drc.check(true, true, true).catch(() => []);
        const hasConnErrStitch = (Array.isArray(drcStitch) ? drcStitch : []).some(g => /Connection/i.test(String(g.name || '')) && (g.count || 0) > 0);
        const badStitchIds = [];
        for (const grp of (Array.isArray(drcStitch) ? drcStitch : [])) {
          for (const sub of (grp.list || [])) {
            for (const item of (sub.list || [])) {
              const ed = item.explanation && item.explanation.errData;
              if (!ed) continue;
              if (ed.obj1 && stitchSet.has(String(ed.obj1))) badStitchIds.push(String(ed.obj1));
              if (ed.obj2 && stitchSet.has(String(ed.obj2))) badStitchIds.push(String(ed.obj2));
            }
          }
        }
        if (hasConnErrStitch) {
          await eda.pcb_PrimitiveVia.delete(createdStitchIds).catch(() => {});
          await eda.pcb_PrimitivePour.rebuildAllCopperRegions().catch(() => []);
          stitchedGndVias = 0;
        } else if (badStitchIds.length) {
          const rmIds = [...new Set(badStitchIds)];
          await eda.pcb_PrimitiveVia.delete(rmIds).catch(() => {});
          await eda.pcb_PrimitivePour.rebuildAllCopperRegions().catch(() => []);
          stitchedGndVias = createdStitchIds.length - rmIds.length;
        } else {
          stitchedGndVias = createdStitchIds.length;
        }
      }
    }
  } catch (e) {}

  // 9A) 通用 Slot Region 冗余 GND 线段清理（实心 GND 铺铜已导通焊盘时，删除穿过连接器定位槽孔的冗余 GND 线段并重铺验证）
  let prunedSlotGndTracks = 0;
  async function pruneSlotGndTracks() {
    await eda.pcb_Document.save();
    const drcPre = await eda.pcb_Drc.check(true, true, true).catch(() => []);
    const hasConnErrPre = (drcPre || []).some(g => /Connection/i.test(String(g.name || '')) && (g.count || 0) > 0);
    if (hasConnErrPre || !pouredNets.some(n => /^GND$/i.test(n))) return 0;
    const delIds = [];
    for (const g of (Array.isArray(drcPre) ? drcPre : [])) {
      if (!/Clearance/i.test(String(g.name || ''))) continue;
      for (const s of (g.list || [])) {
        if (!/Slot Region to Track/i.test(String(s.name || ''))) continue;
        for (const it of (s.list || [])) {
          const ed = it.explanation && it.explanation.errData;
          if (!ed) continue;
          if (ed.obj1Type === 'Track' && /\(GND\)/i.test(String(ed.obj1Suffix || ''))) delIds.push(ed.obj1);
          if (ed.obj2Type === 'Track' && /\(GND\)/i.test(String(ed.obj2Suffix || ''))) delIds.push(ed.obj2);
        }
      }
    }
    if (!delIds.length) return 0;
    const uniqDel = [...new Set(delIds)];
    await eda.pcb_PrimitiveLine.delete(uniqDel).catch(() => {});
    await eda.pcb_PrimitivePour.rebuildAllCopperRegions().catch(() => []);
    await eda.pcb_Document.save();
    return uniqDel.length;
  }
  try {
    prunedSlotGndTracks += await pruneSlotGndTracks();
  } catch (e) {}

  // 9B) 覆铜后非点阵板 Clearance 自愈：若异形模块隐藏槽孔与周围被动件发生冲突，自动迁出重布
  let selfHealedClearances = 0;
  try {
    const ciByRef = new Map();
    for (const ci of compInfos) ciByRef.set(ci.ref.toUpperCase(), ci);
    for (let healTry = 0; healTry < 2 && !preserveExisting && !hasLedMatrix; healTry++) {
      await eda.pcb_Document.save();
      const drcGroups = await eda.pcb_Drc.check(true, true, true).catch(() => []);
      const clearanceRefs = [];
      const clearanceZones = [];
      for (const grp of (Array.isArray(drcGroups) ? drcGroups : [])) {
        if (!/Clearance/i.test(String(grp.name || ''))) continue;
        for (const sub of (grp.list || [])) {
          for (const item of (sub.list || [])) {
            const s1 = String((item.obj1 && item.obj1.suffix) || '');
            const s2 = String((item.obj2 && item.obj2.suffix) || '');
            for (const s of [s1, s2]) {
              const m = /(?:^|[:\s])([A-Z]+\d+)_/i.exec(s);
              if (m) clearanceRefs.push(m[1].toUpperCase());
            }
            const p = item.pos || (item.explanation && item.explanation.errData && item.explanation.errData.position);
            if (p && Number.isFinite(Number(p.x)) && Number.isFinite(Number(p.y))) {
              clearanceZones.push({ x: Number(p.x) * 10, y: Number(p.y) * 10 });
            }
          }
        }
      }
      if (!clearanceRefs.length) break;
      let moved = false;
      for (const cz of clearanceZones) {
        placedBoxes.push({ x1: cz.x - 220, x2: cz.x + 220, y1: cz.y - 220, y2: cz.y + 220 });
      }
      for (const badRef of [...new Set(clearanceRefs)]) {
        const ci = ciByRef.get(badRef);
        if (!ci || isEdgeComp(ci) || isCoreIc(ci) || isGiantComp(ci) || isLedMatrixComp(ci)) continue;
        const pos = placeNonOverlapping(ci, wMil * 0.72, hMil * 0.72, 'peripheral_healed');
        await eda.pcb_PrimitiveComponent.modify(ci.pid, { x: pos.x, y: pos.y, rotation: 0 });
        moved = true;
        selfHealedClearances++;
      }
      if (!moved) break;
      await eda.pcb_Document.clearRouting().catch(() => {});
      await eda.pcb_Document.save();
      try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
      const rHeal = await runAutoRoute(opt);
      if (rHeal.st) {
        routeState = String(rHeal.st.state || routeState);
        routed = routeState.toLowerCase() === 'completed';
      }
      if (pouredNets.length) {
        const rebuilt = await eda.pcb_PrimitivePour.rebuildAllCopperRegions().catch(() => []);
        pouredCount = Array.isArray(rebuilt) ? rebuilt.length : pouredCount;
      }
    }
  } catch (e) {}

  // 覆铜与连接性最终复核：若出现瞬态未连通 (Connection Error)，清理铺铜并切换布线策略重布一次
  if (pouredNets.length) {
    const rebuiltFinal = await eda.pcb_PrimitivePour.rebuildAllCopperRegions().catch(() => []);
    if (Array.isArray(rebuiltFinal) && rebuiltFinal.length) pouredCount = rebuiltFinal.length;
  }
  try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
  await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-rat-' + Math.random(), 1000, r));
  await eda.pcb_Document.save();

  try {
    const detChk = await eda.pcb_Drc.checkDetailed({ includeGroups: true }).catch(() => null);
    const hasConnFail = detChk && Array.isArray(detChk.violations)
      && detChk.violations.some(v => /Connection/i.test(String(v && v.errorType || '')));
    if (hasConnFail) {
      await clearManagedPours();
      await eda.pcb_Document.clearRouting().catch(() => {});
      await eda.pcb_Document.save();
      try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
      const retryOpt = opt === 1 ? 2 : 1;
      const rRetry = await runAutoRoute(retryOpt);
      if (rRetry.st) {
        routeState = String(rRetry.st.state || routeState);
        routed = routeState.toLowerCase() === 'completed';
      }
      for (const line of (rRetry.logs || [])) {
        const mRt = /Routabitity:\s*([\d.]+%)/i.exec(line);
        if (mRt) routeStats.routability = mRt[1];
        const mTr = /Added traces:\s*(\d+)/i.exec(line);
        if (mTr) routeStats.addedTraces = Number(mTr[1]);
        const mVia = /Added vars:\s*(\d+)/i.exec(line);
        if (mVia) routeStats.addedVias = Number(mVia[1]);
      }
      const pRetry = await applyCopperPours();
      pouredCount = pRetry.pouredCount;
      pouredNets = pRetry.pouredNets;
      try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
      await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-rat2-' + Math.random(), 1000, r));
      await eda.pcb_Document.save();
      prunedSlotGndTracks += await pruneSlotGndTracks();
      try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
      await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-rat3-' + Math.random(), 600, r));
      await eda.pcb_Document.save();
    }
  } catch (e) {}
  if (!routeStats.addedTraces) {
    try {
      const actualLines = await eda.pcb_PrimitiveLine.getAll().catch(() => []);
      if (Array.isArray(actualLines)) routeStats.addedTraces = actualLines.length;
    } catch (e) {}
  }
  try { await eda.pcb_Document.zoomToBoardOutline(); } catch (e) {}

  return {
    ok: true,
    outline: true,
    boardSize: `${wMm}x${hMm}mm`,
    boardSizeAdjusted,
    wMil,
    hMil,
    layers: Number(a.layers || 2),
    copperWeight,
    appliedCopperRule,
    mountingHolesPlaced: placedHoles,
    powerNetClassNets,
    imported: !!imported,
    importedCount: pcbComps.length,
    placedComponents: placedCoords,
    routed,
    routeState,
    routeStats,
    pouredNets,
    pouredCount,
    stitchedGndVias,
    prunedSlotGndTracks,
    selfHealedClearances,
  };
} catch (e) {
  return { ok: false, error: String(e && e.message ? e.message : e) };
}
