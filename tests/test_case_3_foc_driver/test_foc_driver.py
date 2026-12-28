"""
测试案例三：FOC驱动板 — 带真实断言

验证重点：高复杂度——FOC模块、保护策略、逐脚引脚、四层PCB + 连续两次增量改版
复杂度：高
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.orchestrator import WishForgeOrchestrator
from tests.assertions import (
    assert_wish_engine_run,
    assert_functional_connectivity,
    assert_model_validation,
    assert_revision,
)


def test_case_3():
    print("=" * 60)
    print("测试案例三：FOC驱动板")
    print("=" * 60)

    work_dir = os.path.join(os.path.dirname(__file__), "work")
    orchestrator = WishForgeOrchestrator(work_dir=work_dir)

    try:
        result = orchestrator.run(
            user_input="从零设计一块用于840型永磁同步电机的24V有感FOC驱动板",
            project_name="foc_driver_840",
        )
        print(f"工作流结果：{'成功' if result.success else '失败'} / 阶段: {result.stage.value}")
        assert result.success, f"工作流失败于 {result.stage.value}: {result.errors}"

        manifest = assert_wish_engine_run(work_dir, "foc_driver_840", orchestrator=orchestrator)
        zip_path = os.path.join(work_dir, "foc_driver_840.zip")
        func_rep = assert_functional_connectivity(zip_path=zip_path, manifest=manifest)
        print(f"初次生成功能网表断言通过：{func_rep['summary']}，实连脚={func_rep['metrics']['total_connected_pins']}")
        dfm = manifest.get("dfm_summary") or {}
        print(
            f"严格交付校验通过：UUID={manifest['project_uuid'][:12]}..., "
            f"wired={dfm.get('wired_count')}, poured={dfm.get('poured_count')}, pcbIssues={dfm.get('pcb_issues')}"
        )

        mv = assert_model_validation(result.context.model_validation)
        print(f"跨模型验证：{mv['status']}（真实通过 {mv['passed']}/{mv['total']}，mock={mv['mock_count']} 不计入通过）")

        print("--- 第一次增量改版 ---")
        revision1 = orchestrator.revise("增加CAN总线通信接口 C12345，支持与上位机实时通信")
        print(f"改版结果：{'成功' if revision1.success else '失败'} / {revision1.message}")
        applied1 = assert_revision(orchestrator, revision1)
        print(f"改版1：新增{len(applied1['components_added'])}个器件")

        print("--- 第二次增量改版 ---")
        revision2 = orchestrator.revise("增加过温保护 C33333，阈值85°C，自动降频")
        print(f"改版结果：{'成功' if revision2.success else '失败'} / {revision2.message}")
        applied2 = assert_revision(orchestrator, revision2)
        print(f"改版2：新增{len(applied2['components_added'])}个器件")

        history = orchestrator.context.revision_history
        assert len(history) >= 2, f"改版历史应至少含2次改版记录，实际{len(history)}"
        assert all(h.get("applied", {}).get("repackaged") for h in history[-2:]), "存在未重打包的改版"
        print(f"累计改版：{len(history)} 次记录")
        rev_func_rep = assert_functional_connectivity(zip_path=zip_path)
        print(f"两次改版后功能网表断言通过：{rev_func_rep['summary']}，实连脚={rev_func_rep['metrics']['total_connected_pins']}")
    finally:
        orchestrator.eda_cli.close_session()

    print("=" * 60)
    print(f"测试案例三：硬件/DRC断言通过（模型跨验证：{mv['status']}）")
    print("=" * 60)
    return True


if __name__ == "__main__":
    test_case_3()
