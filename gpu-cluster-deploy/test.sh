#!/bin/bash

# 测试启动脚本：跑 tests/ 下的离线单元测试，不连任何集群。
# 用法同 run.sh——改最后几行的参数，然后 bash test.sh；退出码 0 表示全部通过。

PROJECT=/Users/liuxinke/Documents/work/裸金属/aiclouddeploy/gpu-cluster-deploy

source "$PROJECT/.venv/bin/activate"

# 在临时目录里跑：项目代码一被 import 就会在当前目录的 logs/ 下建一对空的日志文件，
# 从项目根目录启动会往正式日志目录里塞空文件。临时目录在脚本退出时自动删除。
WORKDIR=$(mktemp -d)
cd "$WORKDIR"
trap 'rm -rf "$WORKDIR"' EXIT

# -p no:cacheprovider：不在项目里生成 .pytest_cache/（仓库的 .gitignore 没有忽略它）
TESTS="$PROJECT/tests"

# 全量
python -m pytest "$TESTS" -q -p no:cacheprovider

# 只跑一个文件
# python -m pytest "$TESTS/test_hosts_parser.py" -v -p no:cacheprovider

# 按用例名筛（名字里含 work_dir 或 placeholder 的）
# python -m pytest "$TESTS" -k "work_dir or placeholder" -v -p no:cacheprovider

# 排查失败：看精简的报错堆栈，并列出最慢的 10 个用例
# python -m pytest "$TESTS" -q --tb=short --durations=10 -p no:cacheprovider
