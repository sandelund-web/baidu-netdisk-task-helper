# -*- coding: utf-8 -*-
"""
百度网盘任务定时执行器（无界面，给 Windows 任务计划程序调用）
流程 = 原 exe「一键完成」的无窗口版：
  等设备 → 点亮解锁 → 打开网盘 → 进任务中心 → 展开/领取 → 看广告 → 简单任务 → 兑换 → 记日志
用法：
  python scheduled_run.py            # 正常执行一次（夜间 0-8 点自动跳过）
  python scheduled_run.py --force    # 忽略夜间静默强制执行
  python scheduled_run.py --once     # 同上（兼容写法）
"""
import os
import sys
import time
import shutil

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from bot import Ocr, Screen          # noqa: E402
from netdisk import NetdiskBot       # noqa: E402
from main import Adb, find_adb       # noqa: E402

LOG_DIR = os.path.join(BASE, "logs")
LOCK_FILE = os.path.join(BASE, "run.lock")
LOCK_STALE_SEC = 60 * 120     # 锁超过 2 小时视为残留（一轮广告可能跑 1 小时以上）
QUIET_HOURS = (0, 8)          # [0,8) 夜间静默，不执行


# ---------------------------------------------------------------- 日志
class FileLog(object):
    def __init__(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        self.path = os.path.join(LOG_DIR, time.strftime("%Y-%m-%d") + ".log")

    def __call__(self, s):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), s)
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except Exception:
            pass


# ---------------------------------------------------------------- 单实例锁
def acquire_lock():
    try:
        if os.path.isfile(LOCK_FILE):
            age = time.time() - os.path.getmtime(LOCK_FILE)
            if age < LOCK_STALE_SEC:
                return False
        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:
        return False


def release_lock():
    try:
        if os.path.isfile(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass


# ---------------------------------------------------------------- 主流程
def wait_device(log, timeout=120):
    a = Adb(find_adb(), "", lambda s: None)
    deadline = time.time() + timeout
    while time.time() < deadline:
        devs, _ = a.devices()
        ok = [d for d in devs if d[1] == "device"]
        if ok:
            return ok[0][0]
        time.sleep(5)
    return ""


def run_once(log):
    t0 = time.time()
    log("=" * 46)
    log("★ 定时任务开始：自动完成百度网盘全部可领奖励")

    serial = wait_device(log, timeout=120)
    if not serial:
        log("!! 120 秒内未检测到已授权设备（USB 线没插或未授权），本次跳过。")
        log("=" * 46)
        return
    log("设备：%s" % serial)

    a = Adb(find_adb(), serial, log)
    # 点亮屏幕、尝试解锁（无安全锁屏时有效）、USB 供电期间保持常亮
    a.shell(["input", "keyevent", "KEYCODE_WAKEUP"])
    a.shell(["wm", "dismiss-keyguard"])
    a.shell(["svc", "power", "stayon", "usb"])
    time.sleep(1)

    stop = lambda: False
    ocr = Ocr(log)
    scr = Screen(a, ocr, log)
    bot = NetdiskBot(scr, log, stop)

    try:
        if not bot.goto_task_center():
            log("第一次进入任务中心失败，唤醒屏幕+强杀重启网盘后重试 …")
            a.shell(["input", "keyevent", "KEYCODE_WAKEUP"])
            a.shell(["wm", "dismiss-keyguard"])
            time.sleep(1)
            bot.launch()
            if not bot.goto_task_center():
                log("!! 重试后仍未进入任务中心，本次跳过。")
                return
        log("已进入任务中心。")
        before = bot.current_points()
        log("当前积分：%s" % before)

        log("--- 展开/领取 ---")
        bot.expand_all()
        got = bot.claim_ready()
        log("领取类按钮点击 %d 次" % got)

        log("--- 观看广告 ---")
        ads = bot.run_ads()
        log("广告完成 %d 条" % ads)
        bot.goto_task_center()

        log("--- 简单任务（浏览/体验类）---")
        simple = bot.run_simple_tasks()
        if simple:
            log("简单任务执行 %d 项：%s" % (len(simple), "、".join(r[0][:10] for r in simple)))
            bot.goto_task_center()
            bot.claim_ready()

        log("--- 清理：卸载为拿奖励下载的极速版 App ---")
        removed = bot.uninstall_promo_apps()
        log("已卸载 %d 个：%s" % (len(removed), "、".join(removed) if removed else "无"))

        log("--- 兑换奖品 ---")
        red = bot.redeem()
        bot.goto_task_center()
        after = bot.current_points()

        log("=" * 46)
        log("★ 本次完成：领取 %d 次 / 广告 %d 条 / 简单任务 %d 项 / 兑换 %d 次" % (
            got, ads, len(simple), red))
        log("★ 积分：%s → %s（用时 %.0f 秒）" % (before, after, time.time() - t0))
        log("=" * 46)
    finally:
        try:
            ocr.close()
        except Exception:
            pass


def main():
    log = FileLog()
    force = any(x in sys.argv for x in ("--force", "--once"))
    if not force and QUIET_HOURS[0] <= time.localtime().tm_hour < QUIET_HOURS[1]:
        log("夜间静默时段（%02d:00-%02d:00 不执行），本次跳过。" % QUIET_HOURS)
        return
    if not acquire_lock():
        log("上一次任务仍在执行中（或锁残留未超时），本次跳过。")
        return
    try:
        run_once(log)
    except Exception as e:
        log("!! 执行异常：%r" % (e,))
    finally:
        release_lock()


if __name__ == "__main__":
    main()
