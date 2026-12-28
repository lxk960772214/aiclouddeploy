# src/deployment/

`--new-cli` 模式用的模块化执行框架。常规的 `--step` / `--phase` 流程（`src/main.py` → `src/steps/`）**不经过这里**。

## 组成

| 文件 | 内容 |
|------|------|
| `core.py` | `DeployModule`（模块基类）、`ModuleRegistry`（注册表）、`ModuleMetadata`、`ModuleResult` |
| `module_manager.py` | `ModuleManager`：注册、按分类取模块、执行与回滚计划 |
| `execution_plan.py` | `ExecutionPlanSerializer`（YAML/JSON 导入导出）、`PlanBuilder` |
| `step_adapter.py` | 把现有 `BaseStep` 包装成 `DeployModule`，并给步骤分类 |
| `../models/module.py` | `ExecutionPlan`、`ModuleDefinition`、`ModuleGroup`、`ExecutionResult` |

## 怎么触发

```bash
python src/main.py --new-cli --config config/cluster-xxx.yaml --category gpu
python src/main.py --new-cli --config config/cluster-xxx.yaml --module disk_mount --module nvidia_driver
python src/main.py --new-cli --config config/cluster-xxx.yaml --plan config/plans/gpu-only.yaml
```

其余参数（`--parallel`、`--max-parallel`、`--continue-on-error`、`--output`、`list` / `validate` / `export` 子命令）见 `python -m src.cli.main --help`。执行计划文件的格式看 `config/plans/` 里的现成例子。

## 现状

- 步骤分类以 `src/steps/__init__.py` 的 `STEP_METADATA` 为准；`step_adapter.py` 里另有一张 `STEP_CATEGORY_MAP`，两者在 step 5 和 40 到 45 上不一致。
- 框架自建 `BatchExecutor`，它的批次不计入 `main.py` 收尾的执行汇总。
- 测试：`tests/test_module_manager.py`、`tests/integration/`。
