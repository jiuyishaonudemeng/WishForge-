#!/usr/bin/env python3
"""
WishForge — 许愿式硬件设计

用法:
    python wish.py wish.md                          # 读许愿文件执行
    python wish.py --text "做一块555呼吸灯板"        # 直接许愿
    python wish.py --demo badge                     # 跑教程里的提示符徽章案例
    python wish.py --revise "增加状态指示LED"       # 基于上次工程增量改版
    python wish.py --report                         # 查看自愈引擎报告
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.self_healer import SelfHealer
from src.wish_engine import WishEngine, WishResult, parse_wish_smart, read_wish_file


# 教程案例（来自 https://oshwhub.com/article/article_lbarnkya）
BADGE_WISH = """做一块「提示符徽章」：32×8 红色 LED 点阵（0402，256 颗），
两颗 HT16K33A 各管半屏，各走一路 I²C 上拉接 5V；
主控 CH32V203C8T6 + 12MHz 晶振；USB-C 供电兼通信，
0.75A 自恢复保险丝，ME6211 出 3V3；
LSM6DS3TR-C 六轴 IMU 走 SPI；RESET/BOOT/MODE 三个按键；1×4 SWD 排针；
四层板 96.5×49.5mm：L1信号 / In1 GND / In2 5V / L4信号；
每颗料都要有立创编号，选嘉立创贴片库有货的。"""

DEMOS = {"badge": BADGE_WISH}


def print_result(result: WishResult) -> None:
    print("\n" + "=" * 60)
    print(f"结果: {'成功' if result.success else '失败'}")
    print(result.message)
    if result.placed:
        print(f"\n放置的官方库器件 ({len(result.placed)}):")
        for p in result.placed[:15]:
            lcsc = f" [{p['lcsc']}]" if p.get("lcsc") else ""
            print(f"  {p.get('ref', '?'):6s} {p.get('actualName', p.get('wishName', '?'))}{lcsc}")
        if len(result.placed) > 15:
            print(f"  ... 另有 {len(result.placed) - 15} 个")
    if result.skipped:
        print(f"\n跳过的器件 ({len(result.skipped)}):")
        for s in result.skipped[:8]:
            print(f"  {s.get('name', '?')}: {s.get('reason', '')[:60]}")
    if result.wiring:
        nets = result.wiring.get("wiredNets") or []
        print(
            f"\n原理图连线: 已连 {result.wiring.get('wiredCount', 0)} 引脚 / "
            f"{len(nets)} 条网络 / NC={result.wiring.get('ncCount', 0)} / "
            f"原理图DRC={'通过' if result.wiring.get('drcPassed') else '有警告'}"
        )
        for n in nets[:10]:
            pins_str = ", ".join(f"{p['ref']}.{p['pinNumber']}" for p in (n.get("pins") or [])[:6])
            print(f"  [{n.get('type', 'sig'):6s}] {n.get('name', '?')}: {pins_str}")
    if result.pcb:
        stats = result.pcb.get("routeStats") or {}
        adj = " (已按器件封装自动扩框)" if result.pcb.get("boardSizeAdjusted") else ""
        cu = result.pcb.get("copperWeight", "")
        cu_rule = result.pcb.get("appliedCopperRule", "")
        mh = result.pcb.get("mountingHolesPlaced", 0)
        pwr_cls = result.pcb.get("powerNetClassNets") or []
        print(
            f"\nPCB 生成: {result.pcb.get('boardSize', '?')}{adj} ({result.pcb.get('layers', '?')}层"
            f"{', 铜厚=' + cu if cu else ''}"
            f"{' [' + cu_rule + ']' if cu_rule else ''}"
            f", 安装孔={mh}), "
            f"导入 {result.pcb.get('importedCount', 0)} 器件, "
            f"布线={result.pcb.get('routeState', 'n/a')} "
            f"{stats.get('routability', '')} (traces={stats.get('addedTraces', 0)}), "
            f"覆铜={result.pcb.get('pouredCount', 0)} 区 ({result.pcb.get('pouredNets', [])}), "
            f"POWER_RAILS={pwr_cls}"
        )
    if result.exports:
        print(f"\n制造文件 ({len(result.exports)}):")
        for e in result.exports:
            size = f" / {e.get('bytes')} bytes" if e.get("bytes") else ""
            print(f"  {e.get('type', '?'):10s} {'OK' if e.get('ok') else 'FAIL'}{size}")
    if result.drc:
        print(
            f"\nDRC: ok={result.drc.get('ok')} "
            f"(PCB={result.drc.get('pcbPass')}, SCH={result.drc.get('schPass')}, "
            f"pcbIssues={result.drc.get('pcbTotalCount', 0)})"
        )
    if result.dfm_summary:
        dfm = result.dfm_summary
        jlc = dfm.get("jlcpcb_dfm") or {}
        phys = dfm.get("physical_audit") or {}
        pcba_note = f", JLCPCB_PCBA={jlc.get('pcba_ready')}" if jlc else ""
        phys_note = f", 物理电气={phys.get('ok')}({phys.get('summary', '')})" if phys else ""
        print(
            f"DFM自检: ready={dfm.get('all_exports_ready')} "
            f"(BOM={dfm.get('bom_rows')}行, PnP={dfm.get('pnp_rows')}行, "
            f"netlist={dfm.get('netlist_nets')}网/{dfm.get('netlist_bytes')}B, "
            f"Gerber={dfm.get('gerber_layer_files')}层{pcba_note}{phys_note})"
        )
    if result.errors:
        print(f"\n错误: {result.errors}")
    if result.zip_path:
        print(f"\n交付包: {result.zip_path}")
    if result.state_path:
        print(f"工程状态: {result.state_path}")
    print("=" * 60)


def main() -> None:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(
        description="WishForge — 许愿式硬件设计（一句话 → 真实电路 + PCB + 制造文件）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python wish.py wish.md
  python wish.py --text "做一块555呼吸灯板，Type-C 充电"
  python wish.py --demo badge
  python wish.py --revise "增加电源指示LED"
  python wish.py --report
        """,
    )
    parser.add_argument("wish_file", nargs="?", help="许愿文件（默认 wish.md）")
    parser.add_argument("--text", help="直接传入愿望文本")
    parser.add_argument("--demo", choices=list(DEMOS), help="运行内置示例")
    parser.add_argument("--revise", metavar="需求", help="基于已有工程执行增量改版")
    parser.add_argument("--state", default="", help="增量改版使用的状态文件（默认 <work-dir>/wish_state.json）")
    parser.add_argument("--project", default="wishforge_board", help="工程名")
    parser.add_argument("--work-dir", default="./work", help="工作目录")
    parser.add_argument("--log-dir", default="./logs", help="自愈日志目录")
    parser.add_argument("--eda-path", default="", help="嘉立创EDA专业版安装目录或cli路径（可选）")
    parser.add_argument("--api-keys", default=None, help="api_keys.json 路径（可选）")
    parser.add_argument("--strict-board-size", action="store_true", help="严格锁定板尺寸，封装超框时直接报错而非自动扩框")
    parser.add_argument("--dry-run", action="store_true", help="仅解析愿望、对账与电力电路体检，不启动 EDA 流程")
    parser.add_argument("--report", action="store_true", help="查看自愈引擎报告")

    args = parser.parse_args()

    if args.report:
        SelfHealer(log_dir=args.log_dir).print_report()
        return

    engine = WishEngine(
        work_dir=args.work_dir,
        log_dir=args.log_dir,
        eda_path=args.eda_path,
        api_keys_file=args.api_keys,
    )

    if args.revise:
        print(f"增量改版需求: {args.revise}")
        result = engine.revise(args.revise, state_path=args.state)
        print_result(result)
        sys.exit(0 if result.success else 1)

    proj_override = args.project if args.project != "wishforge_board" else ""
    if args.demo:
        wish = parse_wish_smart(
            DEMOS[args.demo],
            proj_override or args.demo,
            key_file=args.api_keys,
            healer=engine.healer,
        )
        print(f"运行内置示例: {args.demo}")
    elif args.text:
        wish = parse_wish_smart(
            args.text,
            args.project,
            key_file=args.api_keys,
            healer=engine.healer,
        )
    else:
        wish_file = args.wish_file or "wish.md"
        wish = read_wish_file(
            wish_file,
            project_name=proj_override,
            use_model=True,
            key_file=args.api_keys,
            healer=engine.healer,
        )
        print(f"读取许愿文件: {wish_file}")

    if args.strict_board_size:
        wish.strict_board_size = True

    print(f"愿望: {wish.raw[:100]}{'...' if len(wish.raw) > 100 else ''}")
    print(f"解析模式: {wish.parse_mode}")
    print(f"解析出 {len(wish.components)} 个器件: {[c.get('ref', '') + ':' + c['name'] for c in wish.components]}")
    if getattr(wish, "reconciliation", None):
        rec_str = ", ".join(
            f"{r.get('requested_name', r.get('matched_name', '?'))}->{r.get('matched_name', '?')}×{r.get('planned_qty', 1)}"
            for r in wish.reconciliation[:12]
        )
        print(f"名称数量核对 ({len(wish.reconciliation)}项): {rec_str}")
    print(f"规划网络 ({len(wish.nets)}): {[n['name'] for n in wish.nets]}")
    print(f"约束: {wish.board_size}, {wish.layers}层, 铜厚={wish.copper_weight}, 安装孔={wish.mounting_holes}, {wish.constraints}")
    if getattr(wish, "electrical_audit", None):
        ea = wish.electrical_audit
        failed_chks = [c["name"] for c in (ea.get("checks") or []) if not c.get("passed")]
        print(f"电力电路规范体检: ok={ea.get('ok')} ({ea.get('summary', '')}, warnings={len(ea.get('warnings', []))}, failed={failed_chks})")

    if args.dry_run:
        if getattr(wish, "electrical_audit", None):
            for chk in (wish.electrical_audit.get("checks") or []):
                tag = "PASS" if chk.get("passed") else "FAIL"
                print(f"  [{tag}] {chk.get('name')}: {chk.get('detail')}")
        print("[dry-run] 已跳过 EDA 执行。")
        sys.exit(0 if (wish.electrical_audit or {}).get("ok", True) else 1)

    result = engine.run(wish)
    print_result(result)
    sys.exit(0 if result.success else 1)


if __name__ == "__main__":
    main()
