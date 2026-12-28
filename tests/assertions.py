"""WishForge 测试共享断言 — 校验交付物真实内容与严格闭环指标，拒绝假绿灯。"""

import json
import os
import zipfile


def assert_deliverables(work_dir: str, project_name: str) -> dict:
    """基础交付 ZIP 校验，返回 manifest（建议优先使用 assert_wish_engine_run）。"""
    zip_path = os.path.join(work_dir, f"{project_name}.zip")
    assert os.path.exists(zip_path), f"交付 ZIP 不存在: {zip_path}"
    assert os.path.getsize(zip_path) > 0, "交付 ZIP 为空"

    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        assert "manifest.json" in names, f"ZIP 缺 manifest.json: {names}"
        assert "design_tables.json" in names, f"ZIP 缺设计表: {names}"
        netlist_names = [n for n in names if n.startswith("netlist")]
        assert netlist_names, f"ZIP 缺网表: {names}"

        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest.get("project_uuid"), "manifest 缺 project_uuid（非真实工程）"
        netlist = zf.read(netlist_names[0]).decode("utf-8", errors="replace")
        assert len(netlist.encode("utf-8", errors="replace")) > 10240, (
            f"网表过短({len(netlist)}字节 <= 10KB)，疑似空/残缺网表"
        )
    return manifest


def assert_wish_engine_run(
    work_dir: str,
    project_name: str,
    orchestrator=None,
    min_netlist_bytes: int = 10240,
) -> dict:
    """
    严格校验 WishEngine / Orchestrator 全流程真实产出：
    - 网表真实导出且 > 10KB
    - wiring.wiredCount > 0
    - pcb.pouredCount > 0
    - drc 严格通过且 pcbIssues == 0（含无原理图/PCB违规降级）
    - 每个 placed 器件均有非空 primitiveId
    """
    zip_path = os.path.join(work_dir, f"{project_name}.zip")
    if not os.path.exists(zip_path):
        wish_zip = os.path.join(work_dir, f"{project_name}_wish.zip")
        if os.path.exists(wish_zip):
            zip_path = wish_zip
    assert os.path.exists(zip_path), f"交付 ZIP 不存在: {zip_path}"
    assert os.path.getsize(zip_path) > 0, "交付 ZIP 为空"

    is_wish_zip = zip_path.endswith("_wish.zip")
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        assert "manifest.json" in names, f"ZIP 缺 manifest.json: {names}"
        if not is_wish_zip:
            assert "design_tables.json" in names, f"ZIP 缺 design_tables.json: {names}"
        netlist_names = [n for n in names if n.startswith("netlist")]
        assert netlist_names, f"ZIP 缺网表文件: {names}"

        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        netlist_bytes = len(zf.read(netlist_names[0]))
        assert netlist_bytes > min_netlist_bytes, (
            f"网表体积不足({netlist_bytes}B <= {min_netlist_bytes}B)，疑似空网表或未连线"
        )

    assert manifest.get("project_uuid") or manifest.get("project_path"), (
        "manifest 缺 project_uuid/project_path（非真实工程）"
    )

    docs = getattr(getattr(orchestrator, "eda_cli", None), "_docs", None) or {}
    wiring = manifest.get("wiring") or docs.get("wiring") or {}
    pcb = manifest.get("pcb") or docs.get("pcb_build") or {}
    drc = manifest.get("drc") or docs.get("drc") or {}
    placed = manifest.get("placed") or (docs.get("placement") or {}).get("placed") or []

    wired_count = int(wiring.get("wiredCount", 0) or 0)
    assert wired_count > 0, f"原理图 wiredCount={wired_count}，未完成真实连线"

    poured_count = int(pcb.get("pouredCount", 0) or 0)
    assert poured_count > 0, f"PCB pouredCount={poured_count}，未完成覆铜"

    assert placed, "placed 器件列表为空"
    missing_pid = [
        item.get("ref") or item.get("name") or f"idx_{idx}"
        for idx, item in enumerate(placed)
        if not str((item or {}).get("primitiveId", "")).strip()
    ]
    assert not missing_pid, f"以下 placed 器件缺少真实 primitiveId: {missing_pid[:10]}"

    pcb_violations = list(drc.get("pcbViolations") or [])
    pcb_issues = int(drc.get("pcbTotalCount", len(pcb_violations)) or 0)
    assert drc.get("ok") is True, (
        f"DRC 未通过: errors={drc.get('errors')}, pcbIssues={pcb_issues}, "
        f"pcbViolations={pcb_violations[:5]}, schWarnings={drc.get('schWarnings')}"
    )
    assert pcb_issues == 0 and not pcb_violations, (
        f"PCB 存在 {pcb_issues} 个 DRC 违规: {pcb_violations[:8]}"
    )
    assert drc.get("pcbPass") is True, f"pcbPass={drc.get('pcbPass')}，非明确通过"
    assert not drc.get("schErrors"), f"原理图存在 DRC 错误: {drc.get('schErrors')}"
    assert not drc.get("schWarnings"), f"原理图存在 DRC 警告（严格模式不放行）: {drc.get('schWarnings')}"

    # 网表级功能连通性硬断言（即使 DRC=0，若 LED/矩阵/核心器件未连也必须失败）
    assert_functional_connectivity(zip_path=zip_path, manifest=manifest)

    return manifest


def assert_functional_connectivity(
    zip_path: str = "",
    manifest: dict = None,
    wish=None,
    components: list = None,
    nets: list = None,
    netlist_json: dict = None,
    wiring: dict = None,
) -> dict:
    """
    网表级功能连通性断言（按器件类型逐脚验通，独立于 DRC）：
    - 所有 LED 两脚必须都接互异有效网络、严禁 NC
    - 矩阵驱动芯片（如 HT16K33A）必须输出有效 ROW/COM，且完整覆盖矩阵交叉点
    - 多片 HT16K33A 不得共用同一 I2C 产生地址冲突
    - 功能验证失败 -> 整体失败，不管 DRC 是否通过
    """
    from src.wish_engine import assert_functional_connectivity as _engine_assert_func

    parsed_nl = netlist_json
    pads_refs = None
    m_data = manifest
    if zip_path and os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            if m_data is None and "manifest.json" in names:
                m_data = json.loads(zf.read("manifest.json").decode("utf-8"))
            # 优先读 PADS 文本网表（含真实引脚连接）。
            # 改版后 ZIP 内会同时有 netlist_pads.net 与各次 netlist_revN_pads.net，
            # 必须取编号最大的最新网表，否则改版新增器件会被误判为悬空。
            pads_candidates = [n for n in names if n.endswith("_pads.net") or n.endswith(".net")]
            if pads_candidates:
                from src.pads_netlist import latest_pads_name, pads_rev_key, parse_pads_netlist
                picked_pads = latest_pads_name(pads_candidates) or sorted(pads_candidates, key=pads_rev_key)[-1]
                try:
                    _p = parse_pads_netlist(zf.read(picked_pads).decode("utf-8", errors="replace"))
                    if _p.get("ok"):
                        pads_refs = _p["ref_pins"]
                except Exception:
                    pads_refs = None
            if parsed_nl is None:
                nl_names = [n for n in names if n.startswith("netlist") and n.endswith(".txt")]
                if nl_names:
                    raw_nl = zf.read(nl_names[0]).decode("utf-8", errors="replace")
                    if raw_nl.lstrip().startswith("{"):
                        try:
                            parsed_nl = json.loads(raw_nl)
                        except json.JSONDecodeError:
                            parsed_nl = None

    comps_in = components
    nets_in = nets
    wiring_in = wiring
    if isinstance(m_data, dict):
        if comps_in is None:
            comps_in = m_data.get("components_wished") or m_data.get("components")
        if nets_in is None:
            nets_in = m_data.get("nets_planned") or m_data.get("nets")
        if wiring_in is None:
            wiring_in = m_data.get("wiring")

    return _engine_assert_func(
        wish=wish,
        components=comps_in,
        nets=nets_in,
        netlist_json=parsed_nl,
        wiring=wiring_in,
        netlist_ref_pins=pads_refs,
    )


def assert_model_validation(
    validation: dict,
    min_passed: int = 1,
    require_real: bool = False,
) -> dict:
    """
    校验跨模型验证结果：
    - mock 响应绝不计入通过数
    - 无真实 API Key（全部 mock）时明确标记为 '未验证' 而非 pass
    - 当存在真实 API 调用或 require_real=True 时，真实通过数必须 >= min_passed
    """
    req = (validation or {}).get("requirement") or {}
    total = len(req)
    real_passed = 0
    mock_count = 0
    real_attempted = 0

    for entry in req.values():
        if isinstance(entry, dict):
            is_mock = bool(entry.get("is_mock"))
            if is_mock:
                mock_count += 1
            else:
                real_attempted += 1
                if entry.get("verified") is True:
                    real_passed += 1
        else:
            # 旧格式裸 bool 无法证明非 mock，不计入真实通过
            mock_count += 1

    if total > 0 and real_attempted == 0:
        if require_real or os.environ.get("WISHFORGE_REQUIRE_REAL_MODELS") == "1":
            raise AssertionError(
                f"跨模型验证 [未验证]: 0/{total} 家真实响应通过（{mock_count} 家为 mock，不计入通过）"
            )
        return {
            "status": "未验证",
            "passed": 0,
            "total": total,
            "mock_count": mock_count,
            "real_attempted": 0,
        }

    assert real_passed >= min_passed, (
        f"跨模型真实验证通过数不足: {real_passed}/{total} (mock={mock_count}, require>={min_passed})"
    )
    return {
        "status": "已验证",
        "passed": real_passed,
        "total": total,
        "mock_count": mock_count,
        "real_attempted": real_attempted,
    }


def assert_revision(orchestrator, revision_result, check_components: bool = True) -> dict:
    """校验增量改版真实生效：工程被修改 + 网表更新 + 重打包。"""
    assert revision_result.success, f"改版失败: {revision_result.message}"
    history = orchestrator.context.revision_history
    assert history, "改版历史为空"
    applied = history[-1].get("applied", {})
    assert applied, "改版未记录 applied 详情（疑似模拟改版）"
    assert applied.get("netlist_export_ok"), "改版后未重新导出网表"
    assert applied.get("repackaged"), "改版后未重新打包交付物"
    if check_components:
        assert "components_added" in applied, "改版未记录器件变更"
    work_dir = getattr(orchestrator, "work_dir", "")
    proj_name = getattr(getattr(orchestrator, "context", None), "project_name", "")
    zip_p = os.path.join(work_dir, f"{proj_name}.zip") if (work_dir and proj_name) else ""
    if zip_p and os.path.isfile(zip_p):
        assert_functional_connectivity(zip_path=zip_p)
    return applied
