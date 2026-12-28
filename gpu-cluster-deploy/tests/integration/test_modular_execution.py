#!/usr/bin/env python3
"""
模块化执行集成测试
测试模块注册、按分类检索、执行计划构建与导入导出的完整流程

对应 src/deployment/ 的现行接口：ModuleRegistry.register(类)、ModuleManager.register_module(类)、
PlanBuilder、ExecutionPlanSerializer。该框架只在 --new-cli 模式下使用。
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, List
from unittest.mock import MagicMock

import pytest
import yaml

project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

from src.deployment.core import (
    DeployModule,
    ModuleCategory,
    ModuleMetadata,
    ModuleRegistry,
    ModuleResult,
)
from src.deployment.module_manager import ModuleManager
from src.deployment.execution_plan import ExecutionPlanSerializer, PlanBuilder
from src.deployment.step_adapter import StepAdapter, StepAdapterFactory, get_step_category
from src.steps.base import BaseStep, StepResult, StepStatus


def make_module(name: str, category: ModuleCategory) -> type:
    """造一个注册名和分类都指定好的测试模块类"""
    def execute(self, node_config: Any, **kwargs) -> ModuleResult:
        return ModuleResult(success=True, module_name=self.metadata.name, message="ok")

    return type(
        f"{name.capitalize()}_Module",
        (DeployModule,),
        {
            "metadata": ModuleMetadata(name=name, category=category, description=f"{name} module"),
            "execute": execute,
        },
    )


class MockRdmaRenameStep(BaseStep):
    """给 StepAdapter 包装用的假步骤（step_id=26，与真实的 RDMA 重命名步骤同号）"""

    step_id = "26"
    step_name = "Mock RDMA Rename"
    step_description = "用于测试适配器的假步骤"
    requires_sudo = False

    def __init__(self, config=None, ssh_manager=None, batch_executor=None, logger=None):
        self.config = config
        self.ssh_manager = ssh_manager
        self.batch_executor = batch_executor
        self.logger = logger or MagicMock()
        self._status = StepStatus.PENDING
        self._retry_count = 0

    def execute(self, hosts: List[str]) -> StepResult:
        return StepResult(
            step_id=self.step_id,
            step_name=self.step_name,
            status=StepStatus.SUCCESS,
            message="ok",
        )


class TestModularExecutionIntegration:
    """模块化执行集成测试"""

    def setup_method(self):
        """全局注册表是类级共享的，每个用例前后都清空，避免用例之间互相污染"""
        ModuleRegistry.clear()

    def teardown_method(self):
        ModuleRegistry.clear()

    def test_module_registry_registration(self):
        """测试模块注册"""
        test_module = make_module("test_module", ModuleCategory.SYSTEM)
        ModuleRegistry.register(test_module)

        module_class = ModuleRegistry.get("test_module")
        assert module_class is test_module
        assert module_class.get_metadata().name == "test_module"
        assert module_class.get_metadata().category == ModuleCategory.SYSTEM

    def test_module_manager_initialization(self):
        """测试模块管理器初始化：干净的注册表里没有模块"""
        manager = ModuleManager()

        assert manager is not None
        assert manager.list_modules() == []
        assert manager.get_module_instance("not_registered") is None

    def test_list_modules_by_category(self):
        """测试按分类列出模块，返回的是可直接执行的实例"""
        manager = ModuleManager()
        manager.register_module(make_module("network_1", ModuleCategory.NETWORK))
        manager.register_module(make_module("network_2", ModuleCategory.NETWORK))
        manager.register_module(make_module("storage_1", ModuleCategory.STORAGE))

        network_modules = manager.get_modules_by_category(ModuleCategory.NETWORK)
        storage_modules = manager.get_modules_by_category(ModuleCategory.STORAGE)

        assert {m.metadata.name for m in network_modules} == {"network_1", "network_2"}
        assert {m.metadata.name for m in storage_modules} == {"storage_1"}
        assert set(manager.list_categories()[ModuleCategory.NETWORK]) == {"network_1", "network_2"}
        assert network_modules[0].execute(None).success is True

    def test_build_plan_by_category(self):
        """测试构建按分类组织的执行计划"""
        plan = (
            PlanBuilder("network_plan")
            .with_description("network modules only")
            .add_module("network_rdma", "NetworkRdma", category="network")
            .add_module("network_eth", "NetworkEth", category="network")
            .build()
        )

        assert plan.name == "network_plan"
        assert plan.description == "network modules only"
        assert [m.name for m in plan.get_modules_by_category("network")] == ["network_rdma", "network_eth"]
        assert plan.get_modules_by_category("storage") == []

    def test_build_plan_from_module_list(self):
        """测试从模块列表构建执行计划，依赖关系决定执行顺序"""
        plan = (
            PlanBuilder("mixed_plan")
            .add_module("module_b", "ModuleB", category="storage", depends_on=["module_a"])
            .add_module("module_a", "ModuleA", category="system")
            .build()
        )

        assert len(plan.modules) == 2
        # 声明时 b 在前，但 b 依赖 a，解析后 a 必须排在前面
        assert plan.resolve_dependencies() == ["module_a", "module_b"]

    def test_execution_plan_export_yaml(self):
        """测试执行计划导出为 YAML（格式按扩展名推断）"""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = PlanBuilder("gpu_plan").add_module("test_module", "TestModule", category="gpu").build()
            output_file = os.path.join(tmpdir, "plan.yaml")

            ExecutionPlanSerializer.save(plan, output_file)

            assert os.path.exists(output_file)
            with open(output_file, "r", encoding="utf-8") as f:
                content = yaml.safe_load(f)

            assert content["name"] == "gpu_plan"
            assert len(content["modules"]) == 1
            assert content["modules"][0]["name"] == "test_module"
            assert content["modules"][0]["module_class"] == "TestModule"
            assert content["modules"][0]["category"] == "gpu"

    def test_execution_plan_export_json(self):
        """测试执行计划导出为 JSON"""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = PlanBuilder("gpu_plan").add_module("test_module", "TestModule", category="gpu").build()
            output_file = os.path.join(tmpdir, "plan.json")

            ExecutionPlanSerializer.save(plan, output_file)

            assert os.path.exists(output_file)
            with open(output_file, "r", encoding="utf-8") as f:
                content = json.load(f)

            assert content["name"] == "gpu_plan"
            assert [m["name"] for m in content["modules"]] == ["test_module"]
            assert content["modules"][0]["category"] == "gpu"

    def test_execution_plan_load(self):
        """测试从 YAML 文件加载执行计划"""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan_file = os.path.join(tmpdir, "test-plan.yaml")
            with open(plan_file, "w", encoding="utf-8") as f:
                f.write("""\
name: test-plan
description: Test execution plan
modules:
  - name: gpu_driver
    module_class: GpuDriver
    category: gpu
  - name: cuda_toolkit
    module_class: CudaToolkit
    category: gpu
""")

            plan = ExecutionPlanSerializer.load(plan_file)

            assert plan.name == "test-plan"
            assert [m.name for m in plan.modules] == ["gpu_driver", "cuda_toolkit"]
            assert plan.get_module("gpu_driver").module_class == "GpuDriver"
            assert len(plan.get_modules_by_category("gpu")) == 2

    def test_execution_plan_roundtrip(self):
        """测试导出再导入，内容不变"""
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = (
                PlanBuilder("roundtrip")
                .add_module("module_a", "ModuleA", category="system")
                .add_module("module_b", "ModuleB", category="storage", depends_on=["module_a"])
                .build()
            )
            path = os.path.join(tmpdir, "plan.yaml")
            ExecutionPlanSerializer.save(plan, path)

            loaded = ExecutionPlanSerializer.load(path)

            assert loaded.to_dict() == plan.to_dict()

    def test_step_adapter_integration(self):
        """测试步骤适配器：步骤按 ID 归到正确的分类，BaseStep 能包装成模块"""
        # 调用方传的是 BaseStep.step_id（不带 step_ 前缀）；26 是 RDMA 重命名，属于网络
        assert get_step_category("26") == ModuleCategory.NETWORK
        assert get_step_category("06") == ModuleCategory.STORAGE

        adapter = StepAdapterFactory.create_adapter(MockRdmaRenameStep, config=None, ssh_manager=None)

        assert isinstance(adapter, StepAdapter)
        assert adapter.metadata.name == "26"
        assert adapter.metadata.category == ModuleCategory.NETWORK

    def test_full_execution_workflow(self):
        """测试完整工作流：注册多个分类的模块 → 构建计划 → 按分类取模块 → 依赖排序"""
        manager = ModuleManager()
        modules = [
            ("system_update", ModuleCategory.SYSTEM),
            ("network_config", ModuleCategory.NETWORK),
            ("storage_setup", ModuleCategory.STORAGE),
            ("gpu_driver", ModuleCategory.GPU),
        ]
        for name, category in modules:
            assert manager.register_module(make_module(name, category)) is True

        # 每个分类下正好是自己注册的那一个模块
        for name, category in modules:
            assert [m.metadata.name for m in manager.get_modules_by_category(category)] == [name]

        plan = (
            PlanBuilder("workflow")
            .add_module("system_update", "System_update_Module", category="system")
            .add_module("network_config", "Network_config_Module", category="network",
                        depends_on=["system_update"])
            .build()
        )

        assert [m.name for m in plan.get_enabled_modules()] == ["system_update", "network_config"]
        assert plan.resolve_dependencies() == ["system_update", "network_config"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
