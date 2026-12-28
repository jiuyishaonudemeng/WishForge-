const a = __CLI__.args || {};
const dir = a.dir;
const out = { dir: dir, exports: [] };
try {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  const boards = (Array.isArray(info.data) ? info.data : []).filter(d => d.itemType === 'Board');
  const schBoard = boards.find(b => b.schematic && b.schematic.page && b.schematic.page.length) || boards[0];
  const pcbBoard = boards.find(b => b.pcb && b.pcb.uuid);
  if (schBoard && schBoard.schematic) {
    // 先打开原理图文档（BOM/网表 API 需要画布上下文）
    const schPage = (schBoard.schematic.page || [])[0];
    if (schPage) {
      const st = await eda.dmt_EditorControl.openDocument(schPage.uuid);
      await eda.dmt_EditorControl.waitForDocumentReady(st || schPage.uuid, 60000);
      await eda.sch_Document.save().catch(() => {});
    }
    // BOM
    const bom = await eda.sch_ManufactureData.getBomFile('WishForge_BOM', 'csv');
    if (bom) {
      const text = await bom.text();
      const ok = await eda.sys_FileSystem.saveFileToFileSystem(dir + '/BOM.csv', new Blob([text], {type:'text/csv'}));
      out.exports.push({type:'BOM', ok: !!ok, bytes: text.length});
    }
    const netlist = await eda.sch_ManufactureData.getNetlistFile('WishForge_Netlist');
    if (netlist) {
      const text = await netlist.text();
      const ok = await eda.sys_FileSystem.saveFileToFileSystem(dir + '/netlist.txt', new Blob([text], {type:'text/plain'}));
      out.exports.push({type:'netlist', ok: !!ok, bytes: text.length});
    }
    // 同步导出 PADS 文本网表（含真实 *NET*/*SIGNAL* 引脚连接，用于功能连通性复核）
    try {
      const pads = String(await eda.sch_Netlist.getNetlist('PADS') || '');
      if (pads) {
        const padsOk = await eda.sys_FileSystem.saveFileToFileSystem(dir + '/netlist_pads.net', new Blob([pads], {type:'text/plain'}));
        out.exports.push({type:'netlist_pads', ok: !!padsOk, bytes: pads.length});
      }
    } catch (pe) {}
  }
  if (pcbBoard && pcbBoard.pcb) {
    const tab = await eda.dmt_EditorControl.openDocument(pcbBoard.pcb.uuid);
    await eda.dmt_EditorControl.waitForDocumentReady(tab || pcbBoard.pcb.uuid, 60000);
    if (eda.dmt_EditorControl.activateDocument && tab) {
      await eda.dmt_EditorControl.activateDocument(tab).catch(() => {});
    }
    await eda.pcb_Document.save().catch(() => {});
    const gerber = await eda.pcb_ManufactureData.getGerberFile('WishForge_Gerber');
    if (gerber) {
      const ok = await eda.sys_FileSystem.saveFileToFileSystem(dir + '/gerber.zip', gerber);
      out.exports.push({type:'gerber', ok: !!ok});
    }
    const pnp = await eda.pcb_ManufactureData.getPickAndPlaceFile('WishForge_PnP', 'csv');
    if (pnp) {
      const text = await pnp.text();
      const ok = await eda.sys_FileSystem.saveFileToFileSystem(dir + '/PnP.csv', new Blob([text], {type:'text/csv'}));
      out.exports.push({type:'PnP', ok: !!ok, bytes: text.length});
    }
  }
  return {ok: true, exports: out.exports};
} catch (e) {
  return {ok: false, error: String(e && e.message ? e.message : e), exports: out.exports};
}
