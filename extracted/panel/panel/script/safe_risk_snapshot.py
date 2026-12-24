# coding: utf-8

import os
import sys


PANEL_PATH = "/www/server/panel"
os.chdir(PANEL_PATH)
sys.path.insert(0, PANEL_PATH)
sys.path.insert(0, os.path.join(PANEL_PATH, "class"))

import public
from mod.project.safe.comMod import main


def run():
    """保存当天待处理风险总数及各风险等级数量。"""
    if not main().save_daily_risk_count():
        public.print_log("安全风险数量快照任务执行失败")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
