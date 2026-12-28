const a = __CLI__.args || {};
try {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('no current project');
  const b = (Array.isArray(info.data) ? info.data : []).find(d => d.itemType === 'Board' && d.pcb);
  if (!b) throw new Error('no PCB board');
  const tab = await eda.dmt_EditorControl.openDocument(b.pcb.uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab || b.pcb.uuid, 60000);

  const layers = Number(a.layers || 4);
  const setOk = await eda.pcb_Layer.setTheNumberOfCopperLayers(layers);
  // 层数变更是异步的，等工程树刷新后再读叠层
  await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-stack-' + Math.random(), 1500, r));
  await eda.dmt_Project.waitForReady(undefined, 30000).catch(() => {});

  // 读取铜层结构，按 zIndex 排序得到 Top / Inner... / Bottom
  const stack = await eda.pcb_Layer.getStackup().catch(() => null);
  let copper = ((stack && stack.layers) ? stack.layers : [])
    .filter(l => l.kind === 'copper')
    .sort((x, y) => x.zIndex - y.zIndex);

  // 若缓存未刷新（仍只有 2 层），从 getAllLayers 里找内层 ID
  if (copper.length < 3 && layers > 2) {
    const allLayers = await eda.pcb_Layer.getAllLayers().catch(() => []);
    const arr = Array.isArray(allLayers) ? allLayers : [];
    const inners = arr.filter(l => /inner|innerlayer/i.test(String(l.name || l.layerName || '')));
    const innerIds = inners.slice(0, layers - 2).map((l, i) => ({
      layerId: l.id || l.layerId, layerName: l.name || l.layerName || ('Inner' + (i + 1))
    }));
    // 兜底：EDA 4 层工程内层通常是 15/16
    if (innerIds.length < layers - 2) {
      for (let i = innerIds.length; i < layers - 2; i++) {
        innerIds.push({ layerId: 15 + i, layerName: 'Inner' + (i + 1) });
      }
    }
    copper = [copper[0] || {layerId:1, layerName:'Top Layer'}, ...innerIds,
              copper[copper.length-1] || {layerId:2, layerName:'Bottom Layer'}];
  }

  const changes = [];
  // 常见叠层语义：4 层 = L1信号 / In1 GND / In2 POWER / L4信号
  //                6 层 = L1信号 / In1 GND / In2信号 / In3信号 / In4 POWER / L6信号
  if (layers > 2) {
    for (let i = 1; i < copper.length - 1; i++) {
      const layer = copper[i];
      const isFirstInner = (i === 1);
      const isLastInner = (i === copper.length - 2);
      let type = 'SIGNAL';
      let name = 'In' + i + '_SIGNAL';
      if (isFirstInner) { type = 'GND'; name = 'In' + i + '_GND'; }
      else if (isLastInner) { type = 'POWER'; name = 'In' + i + '_POWER'; }
      try {
        const ok = await eda.pcb_Layer.modifyLayer(layer.layerId, { name: name, type: type });
        changes.push({ id: layer.layerId, name: name, type: type, ok: ok !== false });
      } catch (e) {
        changes.push({ id: layer.layerId, name: name, type: type, ok: false, error: String(e).slice(0, 100) });
      }
    }
  }
  await eda.pcb_Document.save().catch(() => {});
  return {
    ok: setOk !== false && changes.every(c => c.ok),
    layers: layers,
    setOk: setOk,
    copperLayers: copper.map(l => ({ id: l.layerId, name: l.layerName, type: l.layerType })),
    changes: changes
  };
} catch (e) {
  return { ok: false, error: String(e && e.message ? e.message : e) };
}
