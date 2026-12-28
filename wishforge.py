#!/usr/bin/env python3
"""
WishForge — AI Agent 驱动的嘉立创EDA自动化硬件设计平台

一句话产品构想 → 全套可编辑硬件工程（自愈引擎全程守护）

用法:
  python wishforge.py "做一块锂电池供电的555呼吸灯板，要能Type-C充电"
  python wishforge.py --revise "增加过充保护电路"
  python wishforge.py --list-models
  python wishforge.py --report
"""

from __future__ import annotations

import argparse
import json
import os
import sys

# 确保能导入src模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.config import load_vendor_api_keys
from src.orchestrator import WishForgeOrchestrator
from src.wish_engine import parse_wish_smart


def main():
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(
        description="WishForge — 一句话产品构想 → 全套硬件工程（自愈引擎守护）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python wishforge.py "做一块锂电池供电的555呼吸灯板，要能Type-C充电"
  python wishforge.py --revise "增加USB-C PD充电支持"
  python wishforge.py --list-models
  python wishforge.py --report
        """,
    )
    parser.add_argument("input", nargs="?", help="一句话产品构想")
    parser.add_argument("--revise", metavar="需求", help="增量改版（在原工程上精准修改）")
    parser.add_argument("--project-name", default="wishforge_project", help="工程名称")
    parser.add_argument("--work-dir", default="./work", help="工作目录")
    parser.add_argument("--list-models", action="store_true", help="列出已注册模型")
    parser.add_argument("--dry-run", action="store_true", help="仅运行愿望解析、名称数量核对与电力体检（不启动EDA）")
    parser.add_argument("--report", action="store_true", help="查看自愈引擎报告")
    parser.add_argument("--api-keys", help="API密钥JSON文件路径（可选）")

    args = parser.parse_args()

    # 统一加载 API 密钥（兼容多厂商字典、扁平格式与环境变量）
    api_keys = load_vendor_api_keys(args.api_keys)

    orchestrator = WishForgeOrchestrator(
        work_dir=args.work_dir,
        api_keys=api_keys,
    )

    # 列出模型
    if args.list_models:
        models = orchestrator.get_registered_models()
        print(f"\n已注册模型：{len(models)}家")
        for m in models:
            print(f"  {m['vendor']:12s} | {m['model_name']:30s} | {m['tier']}")
        return

    # 查看自愈报告
    if args.report:
        orchestrator.healer.print_report()
        return

    try:
        # 增量改版
        if args.revise:
            print(f"\n增量改版：{args.revise}")
            result = orchestrator.revise(args.revise)
            print(f"结果：{'成功' if result.success else '失败'}")
            print(f"消息：{result.message}")
            if result.errors:
                print(f"错误：{result.errors}")
            sys.exit(0 if result.success else 1)

        # 全流程执行
        if not args.input:
            parser.print_help()
            return

        if args.dry_run:
            wish = parse_wish_smart(args.input, args.project_name, key_file=args.api_keys, healer=orchestrator.healer)
            print(f"愿望: {wish.raw}")
            print(f"器件 ({len(wish.components)}): {[c.get('ref', '') + ':' + c['name'] for c in wish.components]}")
            if wish.reconciliation:
                rec_str = ", ".join(f"{r.get('requested_name')}->{r.get('matched_name')}×{r.get('planned_qty', 1)}" for r in wish.reconciliation)
                print(f"名称数量核对 ({len(wish.reconciliation)}项): {rec_str}")
            print(f"网络 ({len(wish.nets)}): {[n['name'] for n in wish.nets]}")
            print(f"PCB 约束: {wish.board_size}, {wish.layers}层, 铜厚={wish.copper_weight}, 安装孔={wish.mounting_holes}")
            ea = wish.electrical_audit or {}
            print(f"电力电路体检: ok={ea.get('ok')} ({ea.get('summary', '')})")
            for chk in (ea.get("checks") or []):
                print(f"  [{'PASS' if chk.get('passed') else 'FAIL'}] {chk.get('name')}: {chk.get('detail')}")
            sys.exit(0 if ea.get("ok", True) else 1)

        print("=" * 60)
        print(f"输入：{args.input}")
        print("=" * 60)

        result = orchestrator.run(
            user_input=args.input,
            project_name=args.project_name,
        )

        print(f"\n工作流结果：{'成功' if result.success else '失败'}")
        print(f"最终阶段：{result.stage.value}")
        print(f"消息：{result.message}")

        if result.errors:
            print(f"错误：{result.errors}")

        # 交付物检查
        if result.success:
            zip_path = os.path.join(args.work_dir, f"{args.project_name}.zip")
            print(f"\n交付物检查：")
            print(f"  工程ZIP：{'存在' if os.path.exists(zip_path) else '不存在'} ({zip_path})")

            validation = result.context.model_validation
            if "requirement" in validation:
                req_vals = validation["requirement"].values()
                passed = sum(1 for v in req_vals if (isinstance(v, dict) and v.get("verified")) or (v is True))
                mocked = sum(1 for v in req_vals if isinstance(v, dict) and v.get("is_mock"))
                total = len(validation["requirement"])
                status_note = "未验证(mock不计入通过)" if (mocked == total and total > 0) else f"{passed}/{total}家真实通过"
                print(f"  需求拆解模型验证：{status_note} (mock={mocked})")
            if "cross_model" in validation:
                cm_vals = validation["cross_model"].values()
                passed = sum(1 for v in cm_vals if isinstance(v, dict) and v.get("verified"))
                mocked = sum(1 for v in cm_vals if isinstance(v, dict) and v.get("is_mock"))
                total = len(validation["cross_model"])
                status_note = "未验证(mock不计入通过)" if (mocked == total and total > 0) else f"{passed}/{total}家真实通过"
                print(f"  交叉验证模型验证：{status_note} (mock={mocked})")

            print(f"  已锁定约束：{len(result.context.locked_constraints)}项")
            print(f"  器件清单：{len(result.context.components)}个")
            m_path = os.path.join(args.work_dir, "work", "manifest.json")
            if os.path.isfile(m_path):
                try:
                    m_data = json.loads(open(m_path, "r", encoding="utf-8").read())
                    dfm = m_data.get("dfm_summary") or {}
                    if dfm:
                        print(
                            f"  DFM自检：ready={dfm.get('all_exports_ready')} "
                            f"(BOM={dfm.get('bom_rows')}行, PnP={dfm.get('pnp_rows')}行, "
                            f"Gerber={dfm.get('gerber_layer_files')}层)"
                        )
                except Exception as e:
                    print(f"  DFM自检读取失败 {m_path}: {e}", file=sys.stderr)

            ea = (result.context.requirements or {}).get("electrical_audit") if isinstance(result.context.requirements, dict) else None
            if ea:
                print(f"  电力体检：ok={ea.get('ok')} ({ea.get('summary', '')})")

        sys.exit(0 if result.success else 1)
    finally:
        try:
            orchestrator.eda_cli.close_session()
        except Exception as e:
            print(f"[wishforge] 关闭会话失败: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
