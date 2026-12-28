const a = __CLI__.args || {};
try {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('no current project');
  const data = Array.isArray(info.data) ? info.data : [];
  const board = data.find(d => d.itemType === 'Board' && d.schematic);
  if (!board || !board.schematic) throw new Error('no schematic');
  const page = (board.schematic.page || [])[0];
  if (!page) throw new Error('no schematic page');
  const tab = await eda.dmt_EditorControl.openDocument(page.uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab || page.uuid, 60000);

  const ctx = { projectId: info.uuid, schematicName: board.schematic.name, pageName: page.name };
  const targetRefs = Array.isArray(a.refs) && a.refs.length
    ? new Set(a.refs.map(r => String(r || '').trim().toUpperCase()).filter(Boolean))
    : null;

  const comps = await eda.sch_PrimitiveComponent.getAll('part', false).catch(() => []);
  const pinsByRef = {};
  for (const c of (comps || [])) {
    const pid = c.getState_PrimitiveId ? String(c.getState_PrimitiveId() || '') : '';
    const ref = c.getState_Designator ? String(c.getState_Designator() || '').trim() : '';
    if (!pid || !ref) continue;
    if (targetRefs && !targetRefs.has(ref.toUpperCase())) continue;
    let pins = [];
    try {
      const geo = await eda.sch_SourcePin.getGeometry({ ...ctx, primitiveId: pid });
      if (geo && geo.ok !== false && Array.isArray(geo.value)) {
        pins = geo.value.map(p => ({
          pinNumber: String(p.pinNumber || '').trim(),
          pinName: String(p.pinName || '').trim(),
        }));
      }
    } catch (ge) {}
    pinsByRef[ref.toUpperCase()] = {
      ref: ref,
      name: c.getState_Name ? String(c.getState_Name() || '') : '',
      pins: pins,
    };
  }
  return { ok: true, count: Object.keys(pinsByRef).length, pinsByRef: pinsByRef };
} catch (e) {
  return { ok: false, error: String(e && e.message ? e.message : e) };
}
