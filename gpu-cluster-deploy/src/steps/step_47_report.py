"""
步骤47: 性能测试报告

汇总步骤 40~46 在各节点上写出的测试结果，生成报告。默认是内部口径：与理论参考值、验收线逐项对比；
配置成客户口径时每项只列实测值和结论，结论由实测值与参照数据的差距得出（见 src/report/customer.py）。参照数据
默认是工具里记录的 A100 测试结果（customer.RECORDED_BASELINES），只测一台节点也能出报告；参照数据里没有的项
以本次报告里的其它节点为参照。口径由 versions.yaml 的 test_packages.report_audience 或命令行 --report-audience
选择；也可以用以前的测试数据作参照，由 test_packages.report_baseline 或命令行 --report-baseline 指定。
生成在控制机的 report/ 目录下：

    performance_report_<时间>.md     Markdown
    performance_report_<时间>.html   自包含的 HTML，用浏览器打开即可阅读或打印成 PDF
    bundle_<时间>.tar.gz             采集到的原始数据（硬件信息 + 测试结果文件），旁边附 .md5

排版只依赖 Python 标准库，目标机器不能联网也可以直接输出。要把报告拿到别的机器上出，用压缩包
重新生成即可：python src/report/render.py bundle_xxx.tar.gz -o report [--audience customer]
手工拷来的结果文件放在同一个目录里，也可以直接出报告。
"""

import os
import shutil
import time
from typing import Any, Dict, List

from src.report import analyze, collect, customer, render
from src.steps.base import BaseStep, StepResult, StepStatus


class PerfReport(BaseStep):
    """性能测试报告"""

    step_id = "47"
    step_name = "性能测试报告"
    step_description = "汇总各节点的测试结果生成报告：内部口径对照理论参考值和验收线，客户口径与参照数据比较"
    requires_sudo = False
    supports_batch = True
    timeout = 1800                 # 要把各节点的结果文件读回来（gpu_burn 的日志有几 MB）
    skip_if_configured = False     # 每次运行都重新采集和生成
    report_dir = "report"          # 报告和原始数据包的输出目录（相对路径基于控制机的当前目录）

    def execute(self, hosts: List[str]) -> StepResult:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_dir = (self.report_dir if os.path.isabs(self.report_dir)
                   else os.path.join(os.getcwd(), self.report_dir))
        bundle_dir = os.path.join(out_dir, "bundle_" + stamp)

        meta = collect.collect(self, hosts, bundle_dir)
        for host in meta.get("failed_hosts", []):
            self.logger.error(f"[{host}] 没有采集到数据，报告里不会有这台节点")
        if not meta["nodes"]:
            shutil.rmtree(bundle_dir, ignore_errors=True)        # 不留一个空的采集目录
            return StepResult(step_id=self.step_id, step_name=self.step_name, status=StepStatus.FAILED,
                              message="所有节点都采集失败，没有生成报告")

        # 先把原始数据打包留档：报告口径不适用时（例如被测的不是 A100），数据还在，可以换一种口径重新生成
        archive = collect.write_bundle(bundle_dir, os.path.join(out_dir, "bundle_%s.tar.gz" % stamp))
        audience = self._report_audience()
        try:
            report = render.build(bundle_dir, config=self._stream_overrides(), audience=audience,
                                  baseline=getattr(self._test_config(), "report_baseline", None))
        except ValueError as error:
            message = "没有生成报告：%s" % error
            self.logger.error(message)
            return StepResult(step_id=self.step_id, step_name=self.step_name, status=StepStatus.FAILED,
                              message=message, errors=[str(error)], details={"bundle": os.path.abspath(archive)})
        paths = render.save(report["markdown"], report["html"], out_dir, stamp)
        self.logger.info("报告口径: %s" % ("客户（与参照数据比较，只列实测值和结论）" if audience == customer.AUDIENCE_CUSTOMER
                                         else "内部（对照理论参考值和验收线）"))

        warnings = []
        for hostname, node in report["nodes"]:
            for key, title in analyze.TEST_TITLES.items():
                result = node["tests"].get(key) or {}
                label = analyze.VERDICT_LABELS.get(result.get("verdict"), "未采集")
                self.logger.info(f"[{hostname}] {title}: {label}")
            warnings += ["%s：%s" % (hostname, issue) for issue in node.get("issues", [])]
        for issue in warnings:
            self.logger.warning(issue)
        self.logger.info(f"报告已生成: {os.path.abspath(paths['markdown'])}")
        self.logger.info(f"            {os.path.abspath(paths['html'])}（用浏览器打开可直接打印成 PDF）")
        self.logger.info(f"原始数据已打包: {os.path.abspath(archive)}")

        return StepResult(
            step_id=self.step_id, step_name=self.step_name, status=StepStatus.SUCCESS,
            message="报告已生成: %d 台节点，%d 项需要关注" % (len(report["nodes"]), len(warnings)),
            warnings=warnings,
            host_results={hostname: {"tests": {key: {"verdict": value.get("verdict")}
                                                 for key, value in node["tests"].items()}}
                                  for hostname, node in report["nodes"]},
            details={"markdown": os.path.abspath(paths["markdown"]),
                     "html": os.path.abspath(paths["html"]), "bundle": os.path.abspath(archive)}
        )

    def _test_config(self):
        """versions.yaml 里 test_packages 一节的配置对象；没有版本配置时为 None"""
        return getattr(getattr(self, "versions", None), "test_packages", None)

    def _report_audience(self) -> str:
        """报告的口径：命令行 --report-audience 或 versions.yaml 的 test_packages.report_audience，都不指定时是内部口径"""
        config = getattr(getattr(self, "versions", None), "test_packages", None)
        return getattr(config, "report_audience", None) or customer.AUDIENCE_INTERNAL

    def _stream_overrides(self) -> Dict[str, Any]:
        """versions.yaml 里手工指定的内存通道数和速率，优先于在节点上探测的值"""
        config = getattr(getattr(self, "versions", None), "test_packages", None)
        return {key: getattr(config, key) for key in ("stream_channels", "stream_mtps") if getattr(config, key, None)}

    def post_check(self, hosts: List[str]) -> bool:
        """报告文件已经写出就算完成"""
        return True
