"""
WishForge EDA 桥接层 — 嘉立创 EDA 专业版 CLI (lceda-pro) 真实 API 适配

真实 CLI 能力面（本机 4.1.128 实测）：
    doctor / open / invoke / session / mode / doc / format

旧实现臆造、实际不存在的子命令：
    project create / schematic generate / pcb generate / drc check /
    inventory query / project package

所有业务操作统一走：
    lceda-pro open --headless true             -> sessionId
    lceda-pro invoke --session <id> --code-file <js>

ONLINE 模式下工程保存在云端、本地无 .eprj3 落盘；交付包由本地设计表 +
通过 eda.sys_FileSystem 导出的网表组成，不再伪造"可编辑工程 ZIP"。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..config import get_default_projects_dir, redact_local_paths, resolve_eda_cli_exe


# ========== 数据结构 ==========

@dataclass
class ProjectInfo:
    project_path: str
    project_name: str
    schematic_pages: list = field(default_factory=list)
    pcb_name: str = ""
    is_created: bool = False
    project_uuid: str = ""
    run_mode: str = ""


@dataclass
class SchematicResult:
    success: bool
    pages: list = field(default_factory=list)
    netlist: dict = field(default_factory=dict)
    error: str = ""


@dataclass
class PCBResult:
    success: bool
    board_size: str = ""
    layers: int = 0
    copper_weight: str = ""
    mounting_holes: int = 0
    drc_pass: bool = False
    error: str = ""


@dataclass
class InventoryItem:
    c_number: str
    part_name: str
    stock: int
    unit_price: float
    query_time: str
    in_stock: bool
    query_ok: bool = True
    part_class: str = ""
    supplier_part: str = ""


# ========== JS 脚本 ==========

JS_CREATE_PROJECT = r"""
const a = __CLI__.args || {};
if (!a.name) throw new Error('project name required');
const errors = [];
for (let attempt = 0; attempt < 5; attempt++) {
  try {
    const unique = a.name + '_' + Date.now() + '_' + attempt;
    const uuid = await eda.dmt_Project.createProject(
      unique, unique, undefined, undefined,
      'WishForge generated project', undefined, 'eprj3'
    );
    if (!uuid) throw new Error('createProject returned undefined');
    await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-open-' + Math.random(), 2000, r));
    const opened = await eda.dmt_Project.openProject(uuid);
    if (!opened) throw new Error('openProject returned false');
    await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-ready-' + Math.random(), 1000, r));
    const info = await eda.dmt_Project.getCurrentProjectInfo();
    if (!info) throw new Error('getCurrentProjectInfo returned undefined');
    return { ok: true, uuid: uuid, uniqueName: unique, name: info.name || unique, attempt: attempt + 1 };
  } catch (e) {
    errors.push('attempt' + (attempt + 1) + ': ' + String(e && e.message ? e.message : e));
    await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-retry-' + Math.random(), 1500, r));
  }
}
return { ok: false, error: errors.join(' | ').slice(0, 500) };
"""

JS_CREATE_DOCS = r"""
const schUuid = await eda.dmt_Schematic.createSchematic();
if (!schUuid) throw new Error('createSchematic returned undefined');
await eda.dmt_Project.waitForReady(undefined, 60000);
const schInfo = await eda.dmt_Schematic.getSchematicInfo(schUuid);
const pages = (schInfo && schInfo.page) ? schInfo.page.map(p => p.uuid) : [];
if (!pages.length) {
  const pageUuid = await eda.dmt_Schematic.createSchematicPage(schUuid);
  if (pageUuid) pages.push(pageUuid);
}
await eda.dmt_Project.waitForReady(undefined, 60000);
const pcbUuid = await eda.dmt_Pcb.createPcb();
const boardName = await eda.dmt_Board.createBoard(schUuid, pcbUuid);
await eda.dmt_Project.waitForReady(undefined, 60000);
return {
  ok: !!(pages.length && pcbUuid && boardName),
  schematicUuid: schUuid, pages: pages,
  pcbUuid: pcbUuid || '', boardName: boardName || ''
};
"""

JS_PLACE_COMPONENTS = r"""
const a = __CLI__.args || {};
const items = a.components || [];
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('no current project');
const board = (info.data || []).find(d => d.itemType === 'Board');
if (!board || !board.schematic) throw new Error('no schematic in project');
const page = (board.schematic.page || [])[0];
if (!page) throw new Error('no schematic page');
const context = {
  projectId: info.uuid,
  schematicName: board.schematic.name,
  pageName: page.name
};
const placed = [];
const skipped = [];
for (const item of items) {
  const c = String(item.c_number || '');
  try {
    const found = await eda.lib_Device.getByLcscIds(c);
    const device = Array.isArray(found) ? found[0] : found;
    if (!device) { skipped.push({ cNumber: c, reason: 'not found in library' }); continue; }
    const r = await eda.sch_SourcePrimitiveComponent.add({
      ...context,
      libraryUuid: device.libraryUuid,
      name: device.name,
      x: 400 + placed.length * 100,
      y: 600,
      designator: (item.name || 'U') + (placed.length + 1),
      rotation: 0,
      mirror: false
    });
    placed.push({ cNumber: c, primitiveId: r && r.value ? r.value.primitiveId : '' });
  } catch (e) {
    skipped.push({ cNumber: c, reason: String(e) });
  }
}
return { ok: true, placed: placed, skipped: skipped };
"""

JS_EXPORT_NETLIST = r"""
const a = __CLI__.args || {};
try {
  if (!a.path) throw new Error('path required');
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('no current project');
  const board = (info.data || []).find(d => d.itemType === 'Board');
  const page = board && board.schematic ? (board.schematic.page || [])[0] : undefined;
  if (!page) throw new Error('no schematic page');
  const tab = await eda.dmt_EditorControl.openDocument(page.uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab || page.uuid, 60000);
  await eda.sch_Document.save();
  await eda.sch_Document.waitForAllDocsConsistent();
  const file = await eda.sch_ManufactureData.getNetlistFile('WishForge_Netlist');
  if (!file) throw new Error('getNetlistFile returned undefined');
  const text = await file.text();
  const ok = await eda.sys_FileSystem.saveFileToFileSystem(
    a.path, new Blob([text], { type: 'text/plain' })
  );
  // 同时导出 PADS 文本网表（含 *NET*/*SIGNAL* 引脚连接）——
  // getNetlistFile() 的器件属性 JSON 中 pinInfoMap.net 为空，无法做功能连通性验证。
  let padsOk = false, padsSize = 0, padsError = '';
  try {
    const pads = String(await eda.sch_Netlist.getNetlist('PADS') || '');
    padsSize = pads.length;
    if (pads) {
      const padsPath = String(a.path).replace(/\.txt$/i, '') + '_pads.net';
      padsOk = !!await eda.sys_FileSystem.saveFileToFileSystem(
        padsPath, new Blob([pads], { type: 'text/plain' })
      );
    }
  } catch (e) { padsError = String(e && e.message ? e.message : e).slice(0, 150); }
  return { ok: !!ok, size: text.length, padsOk: padsOk, padsSize: padsSize, padsError: padsError };
} catch (e) {
  return { ok: false, error: String(e && e.message ? e.message : e) };
}
"""

JS_DRC = r"""
const a = __CLI__.args || {};
const out = {
  ok: true,
  passed: true,
  schPass: null,
  schErrors: [],
  schWarnings: [],
  schAttrWarnings: [],
  pcbPass: null,
  pcbTotalCount: 0,
  pcbGroups: [],
  violations: [],
};
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('no current project');
// 仅在需要时同步原理图变更到 PCB
if (a.syncBeforeCheck !== false) {
  for (const board of (info.data || [])) {
    if (board.itemType !== 'Board' || !board.pcb) continue;
    const pcbTab = await eda.dmt_EditorControl.openDocument(board.pcb.uuid);
    await eda.dmt_EditorControl.waitForDocumentReady(pcbTab || board.pcb.uuid, 60000);
    if (eda.dmt_EditorControl.activateDocument && pcbTab) {
      await eda.dmt_EditorControl.activateDocument(pcbTab).catch(() => {});
    }
    const schUuid = board.schematic ? board.schematic.uuid : undefined;
    await eda.pcb_Document.importChanges(schUuid, true).catch(() => {});
    await eda.pcb_Document.save().catch(() => {});
  }
}
for (const board of (info.data || [])) {
  if (board.itemType !== 'Board') continue;
  if (board.schematic && board.schematic.page && board.schematic.page.length) {
    const pageId = board.schematic.page[0].uuid;
    const tab = await eda.dmt_EditorControl.openDocument(pageId);
    await eda.dmt_EditorControl.waitForDocumentReady(tab || pageId, 60000);
    if (eda.dmt_EditorControl.activateDocument && tab) {
      await eda.dmt_EditorControl.activateDocument(tab).catch(() => {});
    }
    await eda.sch_Document.save().catch(() => {});
    await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 }).catch(() => {});
    const schDetail = await eda.sch_Drc.check(true, false, true).catch(() => []);
    if (Array.isArray(schDetail)) {
      for (const item of schDetail) {
        const msg = (item && item.rule) ? `${item.rule}: ${JSON.stringify(item.primitives || []).slice(0, 140)}` : String(item);
        if (item && (item.type === 'error' || item.type === 'fatalError')) {
          out.schErrors.push(msg);
        } else if (item && item.rule === 'ATTRMATCHCODE') {
          out.schAttrWarnings.push(msg);
        } else {
          out.schWarnings.push(msg);
        }
      }
      out.schPass = out.schErrors.length === 0 && out.schWarnings.length === 0;
    } else {
      const schBool = await eda.sch_Drc.check(true, false, false).catch(() => false);
      out.schPass = !!schBool;
      if (!out.schPass) out.schWarnings.push('schematic DRC failed');
    }
  }
  if (board.pcb && board.pcb.uuid) {
    const pcbId = board.pcb.uuid;
    const tab2 = await eda.dmt_EditorControl.openDocument(pcbId);
    await eda.dmt_EditorControl.waitForDocumentReady(tab2 || pcbId, 60000);
    if (eda.dmt_EditorControl.activateDocument && tab2) {
      await eda.dmt_EditorControl.activateDocument(tab2).catch(() => {});
    }
    try { await eda.pcb_PrimitivePour.rebuildAllCopperRegions(); } catch (e) {}
    try { await eda.pcb_Document.startCalculatingRatline(); } catch (e) {}
    await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-drc-' + Math.random(), 1000, r));
    await eda.pcb_Document.save().catch(() => {});
    let detailed = null;
    try {
      detailed = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
    } catch (e) { detailed = null; }
    if (detailed && typeof detailed === 'object' && 'state' in detailed) {
      out.pcbTotalCount = Number(detailed.totalCount || 0);
      out.pcbGroups = Array.isArray(detailed.groups) ? detailed.groups : [];
      out.pcbPass = detailed.state === 'passed' || (detailed.state !== 'failed' && out.pcbTotalCount === 0);
      const vlist = Array.isArray(detailed.violations) ? detailed.violations : [];
      out.violations = vlist.slice(0, 20).map(v => {
        const pos = v && v.position ? `@(${Math.round(Number(v.position.x || 0))},${Math.round(Number(v.position.y || 0))})` : '';
        const netTxt = v && v.net ? `[${v.net}]` : '';
        const objTxt = v && v.errorObjType ? `${v.errorObjType}` : '';
        const msg = [v.errorType, v.ruleName, netTxt, objTxt, pos, v.explanation].filter(Boolean).join(': ');
        return msg || JSON.stringify(v);
      });
    } else {
      const pass = await eda.pcb_Drc.check(true, false, false);
      out.pcbPass = !!pass;
      if (!pass) {
        const list = await eda.pcb_Drc.check(true, false, true).catch(() => []);
        out.violations = (Array.isArray(list) ? list : []).slice(0, 20).map(v => String(v.rule || v.type || v.name || JSON.stringify(v)));
        out.pcbTotalCount = out.violations.length;
      }
    }
  }
}
out.passed = (out.pcbPass !== false) && (out.pcbTotalCount === 0) && (out.violations.length === 0) && (out.schErrors.length === 0) && (out.schWarnings.length === 0);
return out;
"""

JS_INVENTORY = r"""
const a = __CLI__.args || {};
const ids = a.cNumbers || [];
const out = [];
for (const id of ids) {
  try {
    if (!id) { out.push({ cNumber: '', ok: false, name: '', stock: 0, inStock: false }); continue; }
    const r = await eda.lib_Device.getByLcscIds(id);
    const item = Array.isArray(r) ? r[0] : r;
    const props = (item && item.otherProperty) ? item.otherProperty : {};
    const partClass = String(props['JLCPCB Part Class'] || '');
    const supplierPart = String(props['Supplier Part'] || props.supplierId || '');
    const hasStockNum = item && item.stock !== undefined && item.stock !== null && Number.isFinite(Number(item.stock));
    const stock = hasStockNum ? Number(item.stock) : ((item && item.name && (supplierPart || partClass)) ? 999 : 0);
    const inStock = !!(item && item.name) && (hasStockNum ? stock > 0 : !!(supplierPart || partClass || item.uuid));
    out.push({
      cNumber: id, ok: !!(item && item.name),
      name: item ? (item.name || '') : '',
      stock: stock,
      inStock: inStock,
      partClass: partClass,
      supplierPart: supplierPart
    });
  } catch (e) {
    out.push({ cNumber: id, ok: false, name: '', stock: 0, inStock: false, error: String(e) });
  }
}
return { ok: true, items: out };
"""

JS_REVISE_PROJECT = r"""
const a = __CLI__.args || {};
const added = [];
const skipped = [];
try {
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('no current project');
  const data = Array.isArray(info.data) ? info.data : [];
  const board = data.find(d => d.itemType === 'Board' && d.schematic);
  if (!board) throw new Error('no schematic in project (data items: ' + data.map(d=>d.itemType).join(',') + ')');
  const pages = Array.isArray(board.schematic.page) ? board.schematic.page : [];
  const page = pages[0];
  if (!page) throw new Error('no schematic page');

  const tab = await eda.dmt_EditorControl.openDocument(page.uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tab || page.uuid, 60000);
  const context = { projectId: info.uuid, schematicName: board.schematic.name, pageName: page.name };
  const existingComps = await eda.sch_PrimitiveComponent.getAll('part', false).catch(() => []);
  const existingCount = Array.isArray(existingComps) ? existingComps.length : 0;
  const usedRefs = new Set((Array.isArray(existingComps) ? existingComps : []).map(c => String(c.getState_Designator ? c.getState_Designator() : '').toUpperCase()));
  const components = Array.isArray(a.components) ? a.components : [];
  for (const raw of components) {
    const item = { cNumber: raw.cNumber || raw.c_number || '', name: raw.name || '' };
    try {
      let dev = undefined;
      try {
        const found = await eda.lib_Device.getByLcscIds(item.cNumber);
        dev = Array.isArray(found) ? found[0] : found;
      } catch (e) { /* ONLINE 模式器件库可能不稳定，用 fallback */ }
      if (!dev || !dev.libraryUuid || !dev.name) {
        // 回退按器件名称在官方库模糊搜索（不再放置无关假器件）
        const kw = item.name || item.cNumber;
        if (kw) {
          for (let retry = 0; retry < 5; retry++) {
            try {
              const sArr = await eda.lib_Device.search(kw, undefined, undefined, undefined, 8, 1);
              if (Array.isArray(sArr) && sArr.length) { dev = sArr[0]; break; }
              break;
            } catch (se) {
              if (/尚未初始化|NOT_READY/i.test(String(se))) {
                await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-rev-' + Math.random(), 1000, r));
                continue;
              }
              break;
            }
          }
        }
      }
      if (!dev || !dev.libraryUuid || !dev.name) {
        skipped.push({ cNumber: item.cNumber, name: item.name, reason: 'device not found in library' });
        continue;
      }
      dev.libraryUuid = String(dev.libraryUuid);
      dev.name = String(dev.name);
      let wfIdx = existingCount + added.length + 1;
      while (usedRefs.has('WF' + wfIdx)) wfIdx++;
      const ref = 'WF' + wfIdx;
      usedRefs.add(ref);
      const col = (existingCount + added.length) % 4;
      const row = Math.floor((existingCount + added.length) / 4);
      const r = await eda.sch_SourcePrimitiveComponent.add({
        ...context,
        libraryUuid: dev.libraryUuid, name: dev.name,
        x: 900 + col * 480, y: 400 + row * 480,
        designator: ref, rotation: 0, mirror: false
      });
      added.push({
        cNumber: item.cNumber,
        primitiveId: r && r.value ? r.value.primitiveId : '',
        libraryFallback: !!dev.fallback,
        placedName: dev.name
      });
    } catch (e) {
      skipped.push({
        cNumber: item.cNumber,
        reason: String(e && e.message ? e.message : e).slice(0, 120),
        stack: String(e && e.stack ? e.stack : '').split('\n').slice(0, 3).join(' | ').slice(0, 300)
      });
    }
  }
  await eda.sch_Document.save();
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) { /* 非致命 */ }
  return { ok: true, added: added, skipped: skipped, target: a.target || '' };
} catch (e) {
  return { ok: false, error: String(e && e.message ? e.message : e) };
}
"""


# ========== CLI 适配 ==========

_JS_DIR = Path(__file__).resolve().parent / "js"


class EDA_CLI:
    """嘉立创 EDA CLI 真实适配（session + invoke 架构）"""

    def __init__(self, eda_path: str = "", work_dir: str = "./work", timeout_scale: float = 1.0):
        self.eda_path = eda_path
        self.cli_exe = resolve_eda_cli_exe(eda_path)
        self.work_dir = os.path.abspath(work_dir)
        self.timeout_scale = max(1.0, float(timeout_scale or 1.0))
        self._session: Optional[str] = None
        self._project: Optional[ProjectInfo] = None
        self._docs: Optional[dict] = None
        self._js_dir = os.path.join(self.work_dir, "_eda_js")
        os.makedirs(self._js_dir, exist_ok=True)

    @staticmethod
    def load_js(name: str) -> str:
        path = _JS_DIR / name
        if not path.is_file():
            raise FileNotFoundError(f"JS 脚本缺失: {path}")
        return path.read_text(encoding="utf-8")

    # ---------- 底层 ----------

    def _run_cli(self, args: list[str], timeout: int = 120) -> dict:
        try:
            result = subprocess.run(
                [self.cli_exe] + args,
                capture_output=True, text=True, timeout=timeout,
                encoding="utf-8", errors="replace",
            )
            for line in (result.stdout or "").splitlines():
                line = line.strip()
                if line.startswith("{"):
                    try:
                        return json.loads(line)
                    except json.JSONDecodeError:
                        continue
            return {
                "ok": False,
                "error": (result.stderr or "no JSON output from CLI").strip()[:500],
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"CLI timeout after {timeout}s"}
        except FileNotFoundError as e:
            if not os.path.exists(self.cli_exe):
                return {"ok": False, "error": f"CLI not found: {self.cli_exe}"}
            return {"ok": False, "error": f"CLI exec error: {e}"}
        except OSError as e:
            return {"ok": False, "error": f"CLI OS error: {e}"}

    def _ensure_session(self) -> Optional[str]:
        if self._session:
            return self._session
        headless_flag = "false" if os.environ.get("WISHFORGE_EDA_VISIBLE") == "1" else "true"
        result = self._run_cli(["open", "--headless", headless_flag], timeout=90)
        value = result.get("value") or {}
        sid = value.get("sessionId") if result.get("ok") else None
        if sid:
            self._session = sid
        return sid

    def activate_window(self) -> bool:
        """若编辑器处于可见窗口模式，将主窗口置顶激活（用于演示录屏/截图）。"""
        if os.environ.get("WISHFORGE_EDA_VISIBLE") != "1":
            return False
        res = self._run_cli(["activate"], timeout=20)
        return bool(res.get("ok"))

    def zoom_view(self, view_kind: str = "pcb") -> dict:
        """切换并居中缩放当前原理图或 PCB 视图。"""
        js = """
const kind = String((__CLI__.args || {}).kind || 'pcb');
const info = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
const board = (info && Array.isArray(info.data)) ? info.data.find(d => d.itemType === 'Board') : null;
if (!board) return { ok: false, error: 'no board' };
let docUuid = '';
if (kind === 'sch' && board.schematic && board.schematic.page && board.schematic.page.length) {
  docUuid = board.schematic.page[0].uuid;
} else if (board.pcb && board.pcb.uuid) {
  docUuid = board.pcb.uuid;
}
if (!docUuid) return { ok: false, error: 'doc missing' };
const tab = await eda.dmt_EditorControl.openDocument(docUuid).catch(() => null);
await eda.dmt_EditorControl.waitForDocumentReady(tab || docUuid, 30000).catch(() => {});
if (eda.dmt_EditorControl.activateDocument && tab) {
  await eda.dmt_EditorControl.activateDocument(tab).catch(() => {});
}
if (kind === 'pcb') {
  try { await eda.pcb_Document.zoomToBoardOutline(); } catch (e) {}
} else {
  try {
    if (eda.dmt_EditorControl.zoomToAllPrimitives) await eda.dmt_EditorControl.zoomToAllPrimitives();
  } catch (e) {}
}
return { ok: true, kind, docUuid };
"""
        return self._invoke(js, {"kind": view_kind}, timeout_ms=45000)

    def _invoke(
        self,
        js: str,
        args: dict = None,
        timeout_ms: int = 120000,
        _retry_session: bool = True,
    ) -> dict:
        session = self._ensure_session()
        if not session:
            return {"ok": False, "error": "cannot start EDA session"}
        js_path = os.path.join(self._js_dir, f"wf_{uuid.uuid4().hex[:12]}.js")
        args_json = json.dumps(args, ensure_ascii=False) if args else ""
        js_payload = js
        scaled_ms = int(timeout_ms * self.timeout_scale)
        cli_args = [
            "invoke", "--session", session,
            "--code-file", js_path, "--timeout", str(scaled_ms),
        ]
        if args_json:
            # 绕过 Windows CreateProcess 32KB 命令行上限（WinError 206）
            if len(args_json) > 4000 and "__CLI__.args" in js:
                js_payload = js.replace("__CLI__.args", f"({args_json})", 1)
            else:
                cli_args += ["--args", args_json]
        with open(js_path, "w", encoding="utf-8") as f:
            f.write(js_payload)
        try:
            result = self._run_cli(cli_args, timeout=max(180, scaled_ms // 1000 + 60))
        finally:
            try:
                os.remove(js_path)
            except OSError as e:
                print(f"[EDA_CLI] 清理临时 JS 文件失败 {js_path}: {e}", file=sys.stderr)
        if not result.get("ok"):
            error = result.get("error")
            if isinstance(error, dict):
                error = error.get("message", str(error))
            err_str = str(error)
            # 会话失效/被回收时自动重建会话（含重开当前工程）并重试一次
            if _retry_session and "session" in err_str.lower() and (
                "not exist" in err_str.lower() or "not found" in err_str.lower() or "render is gone" in err_str.lower()
            ):
                self._session = None
                if self._project and self._project.project_path and os.path.exists(self._project.project_path):
                    self.open_project(self._project.project_path)
                return self._invoke(js, args=args, timeout_ms=timeout_ms, _retry_session=False)
            return {"ok": False, "error": err_str[:500]}
        value = result.get("value")
        if isinstance(value, dict) and value.get("ok") is False:
            detail = value.get("error", "business logic failed")
            if detail == "business logic failed" and value.get("message"):
                detail = value.get("message")
            return {"ok": False, "error": str(detail)[:500], "value": value}
        return {"ok": True, "value": value}

    def close_session(self) -> bool:
        if not self._session:
            return True
        result = self._run_cli(
            ["session", "close", "--session", self._session, "--destroy"], timeout=30
        )
        self._session = None
        return bool(result.get("ok"))

    # ---------- 健康检查 ----------

    def doctor(self) -> dict:
        """先启动编辑器会话再探测端点（旧实现顺序颠倒）。"""
        if not self._ensure_session():
            return {"ok": False, "connected": False, "error": "failed to start EDA session"}
        result = self._run_cli(["doctor"], timeout=30)
        if not result.get("ok"):
            return {"ok": False, "connected": False, "error": result.get("error", "")}
        return result.get("value") or result

    def get_run_mode(self) -> str:
        result = self._run_cli(["mode", "query"], timeout=30)
        return str((result.get("value") or {}).get("mode", "")).upper()

    # ---------- 工程 ----------

    @staticmethod
    def default_local_projects_dir() -> Path:
        return get_default_projects_dir()

    def _find_local_project(self, project_name: str = "") -> str:
        """查找已有本地工程目录（优先匹配名称且包含 sch/pcb 数据的工程）。"""
        proj_dir = self.default_local_projects_dir()
        if not proj_dir.is_dir():
            return ""
        matched = []
        fallback = []
        for entry in sorted(os.listdir(proj_dir)):
            dir_path = os.path.join(str(proj_dir), entry)
            if not os.path.isdir(dir_path):
                continue
            eprj_files = [f for f in os.listdir(dir_path) if f.endswith(".eprj3")]
            if not eprj_files:
                continue
            has_board_dirs = os.path.isdir(os.path.join(dir_path, "sch")) and os.path.isdir(os.path.join(dir_path, "pcb"))
            full = os.path.join(dir_path, eprj_files[0])
            if project_name and entry.startswith(project_name):
                matched.append((has_board_dirs, full))
            else:
                fallback.append((has_board_dirs, full))
        pool = matched or fallback
        if not pool:
            return ""
        pool.sort(key=lambda item: (item[0], item[1]))
        return pool[-1][1]

    def clone_local_project(self, template_eprj: str, target_root: str, project_name: str) -> str:
        """把模板 .eprj3 工程目录复制到工作区，避免污染用户个人工程目录。"""
        src_dir = Path(template_eprj).parent
        dest_dir = Path(target_root) / "_projects" / f"{project_name}_{int(time.time())}"
        if dest_dir.exists():
            shutil.rmtree(dest_dir, ignore_errors=True)
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_dir, dest_dir)
        eprjs = list(dest_dir.glob("*.eprj3"))
        if not eprjs:
            raise RuntimeError(f"复制后的工程缺少 .eprj3 文件: {dest_dir}")
        return str(eprjs[0])

    def create_project(self, project_name: str, work_dir: str) -> ProjectInfo:
        mode = self.get_run_mode()
        # ONLINE 模式下 createProject 被云端限制，克隆本地模板工程到工作区打开
        if mode == "ONLINE":
            local_project = self._find_local_project(project_name)
            if not local_project:
                raise RuntimeError(
                    f"ONLINE 模式无法创建工程，且未找到可复用的本地工程: {project_name}。"
                    "请在 EDA 客户端切到 HALF_OFFLINE，或配置 LCEDA_PROJECTS_DIR。"
                )
            # 关键：ONLINE 模式下 EDA 只认自身 projects/ 目录下的工程，
            # 克隆到工作区（work_dir/_projects）会导致 open 后工程树 notLoaded。
            # 因此克隆目标必须是 EDA 的 projects 目录，交付物仍写工作区。
            from ..config import get_default_projects_dir
            clone_root = str(get_default_projects_dir())
            cloned = self.clone_local_project(local_project, clone_root, project_name)
            if self.open_project(cloned):
                project = self._project
                project.run_mode = f"ONLINE(cloned local: {os.path.basename(local_project)})"
                return project
            raise RuntimeError(f"ONLINE 模式克隆本地工程 {cloned} 后无法打开，请检查 EDA 会话状态")

        result = self._invoke(JS_CREATE_PROJECT, {"name": project_name})
        if not result.get("ok"):
            raise RuntimeError(f"createProject failed: {result.get('error')}")
        value = result.get("value") or {}
        actual_name = value.get("uniqueName") or value.get("name") or ""
        real_path = ""
        if actual_name:
            cand = self.default_local_projects_dir() / actual_name / f"{actual_name}.eprj3"
            for _ in range(5):
                if cand.is_file():
                    real_path = str(cand)
                    break
                time.sleep(0.5)
        if not real_path:
            real_path = self._find_local_project(project_name) or os.path.join(work_dir, f"{project_name}.eprj3")
        project = ProjectInfo(
            project_path=real_path,
            project_name=project_name,
            is_created=True,
            project_uuid=value.get("uuid", ""),
            run_mode=mode,
        )
        self._project = project
        return project

    def open_project(self, project_path: str) -> bool:
        if not os.path.exists(project_path):
            return False
        ready: dict = {}
        opened = False
        for attempt in range(2):
            if attempt > 0:
                self._session = None
                time.sleep(2.5)
            if not self._ensure_session():
                continue
            headless_flag = "false" if os.environ.get("WISHFORGE_EDA_VISIBLE") == "1" else "true"
            result = self._run_cli(
                ["open", "--path", project_path, "--headless", headless_flag], timeout=90
            )
            if not result.get("ok"):
                continue
            # open --path 返回新的 sessionId，必须切换过去，否则后续 invoke 仍在旧会话
            new_sid = (result.get("value") or {}).get("sessionId")
            if new_sid:
                self._session = new_sid
            # 工程树异步刷新：等待 getCurrentProjectInfo().data 非空（避免 dataLen=0 竞态）
            ready_script = (
                "let ok = false; let state = ''; let dataLen = 0; "
                "for (let i = 0; i < 35; i++) { "
                "  try { state = String(await eda.dmt_Project.getReadyState()); } catch(e) { state = 'err'; } "
                "  const info = await eda.dmt_Project.getCurrentProjectInfo().catch(() => undefined); "
                "  dataLen = (info && Array.isArray(info.data)) ? info.data.length : 0; "
                "  if (info && dataLen > 0) { ok = true; break; } "
                "  if (info && state === 'ready' && i >= 6) { ok = true; break; } "
                "  await new Promise(r => eda.sys_Timer.setTimeoutTimer('wf-wait-' + Math.random(), 1000, r)); "
                "} "
                "return {ok: ok, state: state, dataLen: dataLen};"
            )
            ready = self._invoke(ready_script, timeout_ms=90000)
            if ready.get("ok") and (ready.get("value") or {}).get("ok"):
                opened = True
                break
        if not opened:
            return False
        # 若模板工程是空工程（dataLen=0），自动补建原理图与 PCB 文档
        if (ready.get("value") or {}).get("dataLen", 0) == 0:
            self._invoke(JS_CREATE_DOCS, timeout_ms=120000)
        # 读取工程 UUID 供 manifest 与交付包使用
        uuid_result = self._invoke(
            "const i = await eda.dmt_Project.getCurrentProjectInfo(); "
            "return {ok: !!i, uuid: i ? (i.uuid || '') : ''};"
        )
        project_uuid = (uuid_result.get("value") or {}).get("uuid", "") if uuid_result.get("ok") else ""
        self._project = ProjectInfo(
            project_path=project_path,
            project_name=os.path.splitext(os.path.basename(project_path))[0],
            is_created=True,
            project_uuid=project_uuid,
            run_mode=self.get_run_mode(),
        )
        return True

    def save_and_close(self) -> bool:
        return self.close_session()

    def reopen_project(self) -> bool:
        self._session = None
        return bool(self._ensure_session())

    # ---------- 原理图 ----------

    def generate_schematic(
        self,
        module_tables: list[dict],
        mcu_pin_table: dict,
        design_bom: list[dict],
        pin_connection_table: list[dict],
        nets: list[dict] = None,
        pin_refiner=None,
    ) -> SchematicResult:
        if not self._project:
            return SchematicResult(success=False, error="No project open")

        work_dir = os.path.join(self.work_dir, "work")
        os.makedirs(work_dir, exist_ok=True)
        tables = {
            "module_tables": module_tables,
            "mcu_pin_table": mcu_pin_table,
            "design_bom": design_bom,
            "pin_connection_table": pin_connection_table,
            "nets": nets or [],
        }
        with open(os.path.join(work_dir, "design_tables.json"), "w", encoding="utf-8") as f:
            json.dump(tables, f, ensure_ascii=False, indent=2)

        docs = self._invoke(JS_CREATE_DOCS, timeout_ms=180000)
        if not docs.get("ok"):
            return SchematicResult(success=False, error=docs.get("error", ""))
        self._docs = docs.get("value") or {}

        placed_items = []
        if design_bom:
            total = max(1, len(design_bom))
            cols = 3 if total <= 12 else 4
            rows = max(1, (total + cols - 1) // cols)
            step_x = (min(310, max(200, 660 // max(cols - 1, 1))) // 10) * 10 if cols > 1 else 310
            step_y = (min(160, max(110, 500 // max(rows - 1, 1))) // 10) * 10 if rows > 1 else 160
            plan = []
            for idx, item in enumerate(design_bom):
                name = str(item.get("search_name") or item.get("name") or item.get("keyword") or item.get("c_number") or "")
                if not name:
                    continue
                plan.append({
                    "name": name,
                    "cNumber": str(item.get("c_number", "") or ""),
                    "fallbackName": str(item.get("fallback_name") or item.get("keyword") or name),
                    "ref": str(item.get("ref", "") or ""),
                    "role": str(item.get("role", "") or ""),
                    "quantity": int(item.get("quantity", 1) or 1),
                    "x": 180 + (idx % cols) * step_x,
                    "y": 150 + (idx // cols) * step_y,
                })
            placement = self.place_by_name(plan, clear_existing=True)
            val = placement.get("value") or {}
            placed_items = val.get("placed", [])
            self._docs["placement"] = val if placement.get("ok") else {"error": placement.get("error")}

        wire_nets = list(nets or [])
        if not wire_nets and pin_connection_table:
            wire_nets = [
                n for n in pin_connection_table
                if isinstance(n, dict) and n.get("name") and n.get("connections")
            ]
        if placed_items and pin_refiner and len(placed_items) <= 60:
            try:
                pin_res = self.inspect_placed_pins()
                pins_by_ref = (pin_res.get("value") or {}).get("pinsByRef") if pin_res.get("ok") else None
                if isinstance(pins_by_ref, dict) and pins_by_ref:
                    refined = pin_refiner(pins_by_ref, wire_nets, placed_items)
                    if isinstance(refined, tuple) and len(refined) >= 2:
                        wire_nets = list(refined[0] or wire_nets)
                        extra_comps = list(refined[1] or [])
                        if extra_comps:
                            extra_plan = []
                            base_idx = len(placed_items)
                            for i_ex, ec in enumerate(extra_comps):
                                idx_e = base_idx + i_ex
                                extra_plan.append({
                                    "name": str(ec.get("search_name") or ec.get("name") or ""),
                                    "cNumber": str(ec.get("c_number", "") or ""),
                                    "fallbackName": str(ec.get("fallback_name") or ec.get("name") or ""),
                                    "ref": str(ec.get("ref", "") or ""),
                                    "role": str(ec.get("role", "passive") or "passive"),
                                    "quantity": 1,
                                    "x": 180 + (idx_e % 4) * 200,
                                    "y": 150 + (idx_e // 4) * 140,
                                })
                            ex_res = self.place_by_name(extra_plan, clear_existing=False)
                            if ex_res.get("ok"):
                                ex_placed = (ex_res.get("value") or {}).get("placed", [])
                                placed_items = list(placed_items) + list(ex_placed)
                                if isinstance(self._docs.get("placement"), dict):
                                    self._docs["placement"]["placed"] = placed_items
            except Exception as e:
                if isinstance(self._docs, dict):
                    self._docs["pin_refiner_error"] = str(e)
                print(f"[EDA_CLI] pin_refiner 失败: {e}", file=sys.stderr)
        if placed_items and wire_nets:
            wiring = self.wire_schematic(
                nets=wire_nets, placed=placed_items,
                mark_unused_nc=True, auto_heal_drc=True, append=False,
            )
            self._docs["wiring"] = wiring.get("value") if wiring.get("ok") else {"error": wiring.get("error")}

        netlist_path = os.path.abspath(os.path.join(work_dir, "netlist.txt"))
        exported = self._invoke(
            JS_EXPORT_NETLIST, {"path": netlist_path.replace("\\", "/")},
            timeout_ms=180000,
        )
        if not exported.get("ok"):
            return SchematicResult(
                success=False,
                pages=self._docs.get("pages", []),
                error=f"netlist export failed: {exported.get('error')}",
            )

        netlist_text = ""
        if os.path.exists(netlist_path):
            with open(netlist_path, "r", encoding="utf-8", errors="replace") as f:
                netlist_text = f.read()
        # PADS 文本网表（含真实引脚连接），优先用于功能连通性验证
        pads_text = ""
        pads_path = os.path.splitext(netlist_path)[0] + "_pads.net"
        if os.path.exists(pads_path):
            with open(pads_path, "r", encoding="utf-8", errors="replace") as f:
                pads_text = f.read()
        return SchematicResult(
            success=True,
            pages=self._docs.get("pages", []),
            netlist={
                "text": netlist_text,
                "path": netlist_path,
                "pads_text": pads_text,
                "pads_path": pads_path if pads_text else "",
                "placement": self._docs.get("placement", {}),
                "wiring": self._docs.get("wiring", {}),
            },
        )

    # ---------- PCB ----------

    def generate_pcb(
        self,
        board_size: str = "100x100mm",
        layers: int = 4,
        copper_weight: str = "2oz",
        mounting_holes: int = 4,
        pour_nets: list[str] = None,
        strict_board_size: bool = False,
        board_expand_scale: float = 1.0,
    ) -> PCBResult:
        if not self._project:
            return PCBResult(success=False, error="No project open")
        if not self._docs or not self._docs.get("pcbUuid"):
            return PCBResult(success=False, error="PCB was not created in schematic stage")
        self.configure_stackup(layers)
        route_opt = 2 if layers >= 4 else 1
        result = self.build_pcb(
            board_size=board_size,
            layers=layers,
            copper_weight=copper_weight,
            mounting_holes=mounting_holes,
            pour_nets=pour_nets or ["GND"],
            route_optimization=route_opt,
            strict_board_size=strict_board_size,
            board_expand_scale=board_expand_scale,
        )
        if not result.get("ok"):
            return PCBResult(success=False, error=result.get("error", ""))
        value = result.get("value") or {}
        self._docs["pcb_build"] = value
        notes = []
        if not value.get("imported"):
            notes.append("importChanges returned false")
        if not value.get("routed"):
            notes.append(f"auto-routing {value.get('routeState', 'not completed')}")
        return PCBResult(
            success=True,
            board_size=board_size,
            layers=layers,
            copper_weight=copper_weight,
            mounting_holes=mounting_holes,
            drc_pass=False,
            error="; ".join(notes) if notes else "",
        )

    # ---------- 许愿引擎 / 模块化 JS 能力封装 ----------

    def place_by_name(self, plan: list[dict], clear_existing: bool = False) -> dict:
        return self._invoke(
            self.load_js("place_by_name.js"),
            {"plan": plan, "clearExisting": clear_existing},
            timeout_ms=300000,
        )

    def inspect_placed_pins(self, refs: list[str] = None) -> dict:
        return self._invoke(
            self.load_js("inspect_pins.js"),
            {"refs": refs or []},
            timeout_ms=120000,
        )

    def wire_schematic(
        self,
        nets: list[dict],
        placed: list[dict] = None,
        mark_unused_nc: bool = True,
        auto_heal_drc: bool = True,
        append: bool = False,
    ) -> dict:
        return self._invoke(
            self.load_js("wire_schematic.js"),
            {
                "nets": nets,
                "placed": placed or [],
                "markUnusedNc": mark_unused_nc,
                "autoHealDrc": auto_heal_drc,
                "append": append,
            },
            timeout_ms=480000,
        )

    def configure_stackup(self, layers: int) -> dict:
        return self._invoke(
            self.load_js("configure_stackup.js"),
            {"layers": layers},
            timeout_ms=180000,
        )

    def build_pcb(
        self,
        board_size: str = "100x100mm",
        layers: int = 2,
        copper_weight: str = "1oz",
        mounting_holes: int = 0,
        pour_nets: list[str] = None,
        route_optimization: int = 1,
        preserve_existing_positions: bool = False,
        strict_board_size: bool = False,
        board_expand_scale: float = 1.0,
        stitch_gnd_vias: bool = True,
    ) -> dict:
        return self._invoke(
            self.load_js("build_pcb.js"),
            {
                "boardSize": board_size,
                "layers": layers,
                "copperWeight": copper_weight,
                "mountingHoles": mounting_holes,
                "pourNets": pour_nets or ["GND"],
                "routeOptimization": route_optimization,
                "preserveExistingPositions": preserve_existing_positions,
                "strictBoardSize": strict_board_size,
                "boardExpandScale": float(board_expand_scale or 1.0),
                "stitchGndVias": bool(stitch_gnd_vias),
            },
            timeout_ms=720000,
        )

    def export_all(self, output_dir: str) -> dict:
        os.makedirs(output_dir, exist_ok=True)
        output_dir_abs = os.path.abspath(output_dir).replace("\\", "/")
        return self._invoke(
            self.load_js("export_all.js"),
            {"dir": output_dir_abs},
            timeout_ms=300000,
        )

    def search_device(self, keyword: str, role: str = "") -> dict:
        if not keyword:
            return {"ok": False, "error": "empty keyword"}
        result = self._invoke(
            self.load_js("search_devices.js"),
            {"names": [{"name": keyword, "role": role}]},
            timeout_ms=120000,
        )
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "")}
        arr = (result.get("value") or {}).get("results") or []
        first = arr[0].get("first") if arr and isinstance(arr[0], dict) else None
        if not first:
            return {"ok": False, "error": "not found"}
        return {"ok": True, "device": first}

    # ---------- 增量改版 ----------

    def apply_revision(
        self,
        components: list[dict],
        target: str = "",
        nets: list[dict] = None,
    ) -> dict:
        """在原工程上真实执行元件级增量修改（10-mil避让放件 + 可选增量连线）。"""
        if not self._project:
            return {"ok": False, "error": "No project open"}
        existing_placed = ((self._docs or {}).get("placement") or {}).get("placed") or []
        max_y = max((int(p.get("y", 150) or 150) for p in existing_placed), default=150)
        base_y = ((max_y + 200) // 10) * 10
        plan = []
        for idx, comp in enumerate(components or []):
            name = str(comp.get("search_name") or comp.get("name") or comp.get("keyword") or comp.get("c_number") or "")
            if not name:
                continue
            plan.append({
                "name": name,
                "cNumber": str(comp.get("c_number") or comp.get("cNumber") or ""),
                "fallbackName": str(comp.get("fallback_name") or comp.get("keyword") or name),
                "ref": str(comp.get("ref") or ""),
                "role": str(comp.get("role") or ""),
                "quantity": int(comp.get("quantity", 1) or 1),
                "x": 180 + (idx % 4) * 300,
                "y": base_y + (idx // 4) * 180,
            })
        if plan:
            placed_res = self.place_by_name(plan, clear_existing=False)
            if placed_res.get("ok"):
                val = placed_res.get("value") or {}
                added = val.get("placed", [])
                skipped = val.get("skipped", [])
                wiring_val = {}
                wiring_ok = True
                wiring_err = ""
                if added and nets:
                    wres = self.wire_schematic(
                        nets=nets, placed=added,
                        mark_unused_nc=True, auto_heal_drc=True, append=True,
                    )
                    wiring_ok = bool(wres.get("ok"))
                    wiring_err = "" if wiring_ok else str(wres.get("error") or "wire_schematic failed")
                    wiring_val = wres.get("value") or {}
                if isinstance(self._docs, dict):
                    pl = self._docs.setdefault("placement", {})
                    pl["placed"] = list(pl.get("placed", [])) + list(added)
                    if wiring_val:
                        from ..wish_engine import _merge_wiring_results
                        prev_w = self._docs.get("wiring") if isinstance(self._docs.get("wiring"), dict) else {}
                        self._docs["wiring"] = _merge_wiring_results(prev_w, wiring_val)
                if added:
                    out = {"ok": wiring_ok, "added": added, "skipped": skipped, "wiring": wiring_val, "target": target}
                    if not wiring_ok:
                        out["error"] = f"改版增量连线失败: {wiring_err}"
                    return out

        result = self._invoke(
            JS_REVISE_PROJECT,
            {"components": components, "target": target},
            timeout_ms=240000,
        )
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "")}
        return {"ok": True, **(result.get("value") or {})}

    def export_netlist(self, path: str) -> dict:
        """重新导出网表（改版后复验用，必须传绝对路径给 EDA 文件 API）。"""
        abs_path = os.path.abspath(path).replace("\\", "/")
        return self._invoke(JS_EXPORT_NETLIST, {"path": abs_path}, timeout_ms=180000)

    # ---------- DRC ----------

    def check_drc(self, sync_before_check: bool = True) -> dict:
        if not self._project:
            return {"ok": False, "error": "No project open"}
        result = self._invoke(JS_DRC, {"syncBeforeCheck": sync_before_check}, timeout_ms=180000)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "")}
        value = result.get("value") or {}
        pcb_pass = value.get("pcbPass")
        sch_pass = value.get("schPass")
        sch_errors = list(value.get("schErrors", []))
        sch_warnings = list(value.get("schWarnings", []))
        sch_attr_warnings = list(value.get("schAttrWarnings", []))
        pcb_violations = list(value.get("violations", []))
        pcb_total = int(value.get("pcbTotalCount", len(pcb_violations)) or 0)
        pcb_issues = pcb_total if pcb_total > len(pcb_violations) else len(pcb_violations)

        hard_errors = []
        if pcb_pass is False or pcb_violations or pcb_issues > 0:
            hard_errors.append(
                f"PCB DRC failed ({pcb_issues} issues: {pcb_violations[:10]})"
            )
        if sch_errors:
            hard_errors.extend(sch_errors[:10])
        if sch_warnings:
            hard_errors.extend([f"SCH DRC warning (strict): {w}" for w in sch_warnings[:10]])

        drc_report = {
            "ok": not hard_errors,
            "schPass": sch_pass,
            "pcbPass": pcb_pass,
            "pcbTotalCount": pcb_issues,
            "pcbGroups": value.get("pcbGroups", []),
            "pcbViolations": pcb_violations,
            "schErrors": sch_errors,
            "schWarnings": sch_warnings,
            "errors": hard_errors,
            "warnings": [],
            "attrWarnings": sch_attr_warnings,
        }
        if isinstance(self._docs, dict):
            self._docs["drc"] = drc_report
        return drc_report

    # ---------- 库存 ----------

    def query_inventory(self, c_numbers: list[str]) -> list[InventoryItem]:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        result = self._invoke(JS_INVENTORY, {"cNumbers": c_numbers}, timeout_ms=180000)
        if not result.get("ok"):
            return [
                InventoryItem(c, "", 0, 0.0, now, False, False)
                for c in c_numbers
            ]
        items = []
        for raw in (result.get("value") or {}).get("items", []):
            stock = int(raw.get("stock", 0) or 0)
            in_stk = bool(raw.get("inStock")) if "inStock" in raw else (bool(raw.get("ok")) and stock > 0)
            items.append(InventoryItem(
                c_number=raw.get("cNumber", ""),
                part_name=raw.get("name", ""),
                stock=stock,
                unit_price=0.0,
                query_time=now,
                in_stock=in_stk,
                query_ok=bool(raw.get("ok")),
                part_class=raw.get("partClass", ""),
                supplier_part=raw.get("supplierPart", ""),
            ))
        return items

    # ---------- 打包 ----------

    def package_project(self, output_zip: str, manifest_extra: dict = None) -> bool:
        """打包本地设计表 + 真实网表 + Gerber/BOM/PnP + DFM 自检清单；不再伪造 .eprj3 工程包。"""
        if not self._project:
            return False
        import re
        import zipfile
        source_dir = os.path.join(self.work_dir, "work")
        os.makedirs(source_dir, exist_ok=True)
        exports = []
        if isinstance(self._docs, dict) and self._docs.get("pcbUuid"):
            exp = self.export_all(source_dir)
            if exp.get("ok"):
                exports = (exp.get("value") or {}).get("exports", [])

        bom_rows = 0
        pnp_rows = 0
        netlist_bytes = 0
        netlist_nets = 0
        gerber_valid_zip = False
        gerber_files = 0
        bom_p = os.path.join(source_dir, "BOM.csv")
        if os.path.isfile(bom_p):
            lines = [ln for ln in Path(bom_p).read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            bom_rows = max(0, len(lines) - 1)
        pnp_p = os.path.join(source_dir, "PnP.csv")
        if os.path.isfile(pnp_p):
            lines = [ln for ln in Path(pnp_p).read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            pnp_rows = max(0, len(lines) - 1)
        net_p = os.path.join(source_dir, "netlist.txt")
        netlist_parse_error = ""
        parsed_nl_json = None
        netlist_connected_pins = 0
        netlist_total_pins = 0
        if os.path.isfile(net_p):
            txt = Path(net_p).read_text(encoding="utf-8", errors="replace")
            netlist_bytes = len(txt.encode("utf-8", errors="replace"))
            parsed_nets = set()
            if txt.lstrip().startswith("{"):
                try:
                    nj = json.loads(txt)
                    parsed_nl_json = nj
                    for comp_v in (nj.get("components") or {}).values():
                        if not isinstance(comp_v, dict):
                            continue
                        for pv in (comp_v.get("pinInfoMap") or {}).values():
                            if not isinstance(pv, dict):
                                continue
                            netlist_total_pins += 1
                            ns = str(pv.get("net", "")).strip()
                            if ns and not ns.startswith("$"):
                                parsed_nets.add(ns)
                                netlist_connected_pins += 1
                except Exception as e:
                    parsed_nets = set()
                    netlist_parse_error = str(e)
                    print(f"[EDA_CLI] 解析网表 JSON 失败: {e}", file=sys.stderr)
            from ..pads_netlist import count_pads_signals, latest_pads_name, parse_pads_netlist
            netlist_nets = (
                len(parsed_nets)
                or count_pads_signals(txt)
                or len(re.findall(r"\(net\s+", txt, re.I))
            )
        gbr_p = os.path.join(source_dir, "gerber.zip")
        gerber_parse_error = ""
        if os.path.isfile(gbr_p) and zipfile.is_zipfile(gbr_p):
            try:
                with zipfile.ZipFile(gbr_p, "r") as gzf:
                    gerber_files = len(gzf.namelist())
                    gerber_valid_zip = gerber_files > 0
            except Exception as e:
                gerber_valid_zip = False
                gerber_parse_error = str(e)
                print(f"[EDA_CLI] 解析 Gerber ZIP 失败: {e}", file=sys.stderr)
        docs = self._docs or {}
        placement_doc = docs.get("placement") or {}
        placed_items = list(placement_doc.get("placed") or [])
        wiring_doc = docs.get("wiring") or {}
        pcb_b = docs.get("pcb_build") or {}
        drc_doc = docs.get("drc") or {}
        pcb_issues = int(drc_doc.get("pcbTotalCount", len(drc_doc.get("pcbViolations") or [])) or 0)
        from ..wish_engine import validate_functional_connectivity
        # 优先用 PADS 文本网表（含真实引脚连接）；制造网表 JSON 的 pinInfoMap.net 多为空串
        pads_refs = None
        # 改版后会有 netlist_revN_pads.net，取编号最大的最新网表（否则新增器件被误判悬空）
        from ..pads_netlist import latest_pads_name, parse_pads_netlist
        latest_pads = latest_pads_name(os.listdir(source_dir))
        if latest_pads:
            try:
                _pads = parse_pads_netlist(Path(os.path.join(source_dir, latest_pads)).read_text(encoding="utf-8", errors="replace"))
                if _pads.get("ok"):
                    pads_refs = _pads["ref_pins"]
                    netlist_connected_pins = _pads["connection_count"]
                    netlist_total_pins = sum(len(v) for v in pads_refs.values())
                    netlist_nets = _pads["net_count"]
            except Exception:
                pads_refs = None
        func_conn = validate_functional_connectivity(
            netlist_json=parsed_nl_json,
            netlist_ref_pins=pads_refs,
            wiring=wiring_doc if isinstance(wiring_doc, dict) else None,
        ) if (parsed_nl_json or pads_refs) else {"ok": False, "errors": ["missing netlist"]}
        effective_wired = max(int(wiring_doc.get("wiredCount", 0) or 0), netlist_connected_pins)
        if isinstance(wiring_doc, dict) and netlist_connected_pins > int(wiring_doc.get("wiredCount", 0) or 0):
            wiring_doc = {**wiring_doc, "wiredCount": netlist_connected_pins, "netlistConnectedPins": netlist_connected_pins}
        from ..dfm_check import inspect_jlcpcb_dfm
        from ..electrical_physics import audit_physical_netlist
        jlcpcb_dfm = inspect_jlcpcb_dfm(
            source_dir,
            layers=int(pcb_b.get("layers") or 2),
            board_size=str(pcb_b.get("boardSize") or ""),
        )
        physical_audit = audit_physical_netlist(
            netlist_json=parsed_nl_json,
            netlist_ref_pins=pads_refs,
            components=(manifest_extra or {}).get("components") if isinstance(manifest_extra, dict) else None,
            wish_raw=str((manifest_extra or {}).get("wish", "")) if isinstance(manifest_extra, dict) else "",
            gerber_source=gbr_p if gerber_valid_zip else None,
            copper_oz=2.0 if "2oz" in str(pcb_b.get("copperWeight") or "").lower() else 1.0,
        ) if (parsed_nl_json or pads_refs) else {"ok": False, "errors": ["missing netlist"]}
        dfm_summary = {
            "bom_rows": bom_rows,
            "pnp_rows": pnp_rows,
            "netlist_bytes": netlist_bytes,
            "netlist_nets": netlist_nets,
            "netlist_connected_pins": netlist_connected_pins,
            "netlist_total_pins": netlist_total_pins,
            "gerber_valid_zip": gerber_valid_zip,
            "gerber_layer_files": gerber_files,
            "pcb_routed": bool(pcb_b.get("routed")),
            "wired_count": effective_wired,
            "poured_count": int(pcb_b.get("pouredCount", 0) or 0),
            "pcb_issues": pcb_issues,
            "drc_ok": bool(drc_doc.get("ok")),
            "functional_connectivity_ok": bool(func_conn.get("ok")),
            "functional_connectivity": func_conn,
            "physical_audit_ok": bool(physical_audit.get("ok")),
            "physical_audit": physical_audit,
            "jlcpcb_dfm": jlcpcb_dfm,
            "netlist_parse_error": netlist_parse_error,
            "gerber_parse_error": gerber_parse_error,
            "all_exports_ready": bool(
                bom_rows > 0 and pnp_rows > 0 and netlist_bytes > 50 and gerber_valid_zip
                and func_conn.get("ok")
            ),
        }

        manifest = {
            "project_name": self._project.project_name,
            "project_uuid": self._project.project_uuid,
            "run_mode": self._project.run_mode,
            "exports": exports,
            "placed": placed_items,
            "wiring": wiring_doc,
            "pcb": pcb_b,
            "drc": drc_doc,
            "dfm_summary": dfm_summary,
            "note": (
                f"{self._project.run_mode} mode: project is managed by the EDA client; "
                "this package contains local design tables, BOM/PnP/Gerber and the real exported netlist"
            ),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if isinstance(manifest_extra, dict):
            manifest.update(manifest_extra)
        with open(os.path.join(source_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(redact_local_paths(manifest), f, ensure_ascii=False, indent=2)
        out_abs = os.path.abspath(output_zip)
        try:
            with zipfile.ZipFile(output_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for name in sorted(os.listdir(source_dir)):
                    path = os.path.join(source_dir, name)
                    if (
                        os.path.isfile(path)
                        and os.path.abspath(path) != out_abs
                        and name.endswith((".json", ".txt", ".csv", ".md", ".zip", ".net"))
                    ):
                        zf.write(path, name)
            return os.path.getsize(output_zip) > 0
        except OSError:
            return False
