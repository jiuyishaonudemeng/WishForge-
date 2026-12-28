"""
测试案例一：555呼吸灯板 — 带真实断言

验证重点：基础全流程（需求拆解→选型→工程→原理图→PCB→网表→DRC→打包）+ 增量改版
复杂度：低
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


def test_case_1():
    print("=" * 60)
    print("测试案例一：555呼吸灯板")
    print("=" * 60)

    work_dir = os.path.join(os.path.dirname(__file__), "work")
    orchestrator = WishForgeOrchestrator(work_dir=work_dir)

    try:
        result = orchestrator.run(
            user_input="做一块锂电池供电的555呼吸灯板，要能Type-C充电",
            project_name="555_breathing_led",
        )
        print(f"工作流结果：{'成功' if result.success else '失败'} / 阶段: {result.stage.value}")
        assert result.success, f"工作流失败于 {result.stage.value}: {result.errors}"

        manifest = assert_wish_engine_run(work_dir, "555_breathing_led", orchestrator=orchestrator)
        zip_path = os.path.join(work_dir, "555_breathing_led.zip")
        func_rep = assert_functional_connectivity(zip_path=zip_path, manifest=manifest)
        print(f"初次生成功能网表断言通过：{func_rep['summary']}，实连脚={func_rep['metrics']['total_connected_pins']}")
        dfm = manifest.get("dfm_summary") or {}
        print(
            f"严格交付校验通过：UUID={manifest['project_uuid'][:12]}..., "
            f"wired={dfm.get('wired_count')}, poured={dfm.get('poured_count')}, pcbIssues={dfm.get('pcb_issues')}"
        )

        mv = assert_model_validation(result.context.model_validation)
        print(f"跨模型验证：{mv['status']}（真实通过 {mv['passed']}/{mv['total']}，mock={mv['mock_count']} 不计入通过）")

        print("--- 增量改版测试 ---")
        revision = orchestrator.revise("增加过充保护电路 C12345，充电电流限制500mA")
        print(f"改版结果：{'成功' if revision.success else '失败'} / {revision.message}")
        applied = assert_revision(orchestrator, revision)
        print(f"改版应用：新增{len(applied['components_added'])}个器件，网表已更新")
        rev_func_rep = assert_functional_connectivity(zip_path=zip_path)
        print(f"改版后功能网表断言通过：{rev_func_rep['summary']}，实连脚={rev_func_rep['metrics']['total_connected_pins']}")
    finally:
        orchestrator.eda_cli.close_session()

    print("=" * 60)
    print(f"测试案例一：硬件/DRC断言通过（模型跨验证：{mv['status']}）")
    print("=" * 60)
    return True


if __name__ == "__main__":
    test_case_1()
