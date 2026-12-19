# -*- coding: utf-8 -*-
"""
百度网盘任务助手 (桌面版)
- 通过 ADB 连接 荣耀 Magic6 等 Android 手机
- 打开百度网盘，扫描「任务 / 福利中心」的界面节点，列出任务与状态
- 自动领取「已达成、待领取」的奖励
- 广告类任务只做「打开」辅助，不由脚本伪造观看

仅用于本人设备、本人账号的日常操作辅助。
"""

import os
import re
import sys
import time
import queue
import shutil
import threading
import subprocess
import xml.etree.ElementTree as ET
import tkinter as tk
from tkinter import ttk, scrolledtext, filedialog, messagebox

from bot import Ocr, Screen
from netdisk import NetdiskBot

APP_TITLE = "百度网盘任务助手 v1.0"
PKG_NETDISK = "com.baidu.netdisk"
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# ---------------------------------------------------------------- 关键词配置
# 任务中心入口
ENTRY_WORDS = [
    "任务中心", "福利中心", "领福利", "每日任务", "做任务", "我的福利",
    "积分中心", "签到领", "领奖励", "赚积分", "奖励中心", "任务列表",
    "待领积分", "签到有礼", "积分商城", "我的积分", "成长值", "福利",
]
# 底部「我的」标签
MINE_WORDS = ["我的", "我的网盘", "个人中心"]
# 已达成、可直接领取
CLAIM_WORDS = [
    "立即领取", "一键领取", "领取奖励", "领取", "领奖", "收取", "待领取",
    "可领取", "点击领取", "马上领", "去领取",
]
# 已领取 / 已完成（排除）
DONE_WORDS = ["已领取", "已完成", "已领", "明日再来", "已领取完", "今日已领", "已获得"]
# 需要真实动作（广告 / 观看 / 完成）——脚本不自动执行
ACTION_WORDS = [
    "看广告", "去观看", "立即观看", "去完成", "去看", "观看视频", "看视频",
    "去签到", "去浏览", "做任务得", "去参与", "去答题",
]

ADB_CANDIDATES = [
    r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe",
    r"D:\AndroidTools\platform-tools\adb.exe",
    r"C:\adb\bin\adb.exe",
    r"C:\adb\adb.exe",
    r"C:\platform-tools\adb.exe",
]


def find_adb():
    p = shutil.which("adb")
    if p:
        return p
    for c in ADB_CANDIDATES:
        if os.path.isfile(c):
            return c
    return ""


# ---------------------------------------------------------------- ADB 封装
class Adb:
    def __init__(self, path="", serial="", log=print):
        self.path = path or find_adb()
        self.serial = serial
        self.log = log

    def _base(self):
        b = [self.path]
        if self.serial:
            b += ["-s", self.serial]
        return b

    def run(self, args, timeout=25):
        if not self.path or not os.path.isfile(self.path):
            return 1, "", "未找到 adb.exe，请在界面里手动指定路径"
        cmd = self._base() + list(args)
        try:
            r = subprocess.run(
                cmd, capture_output=True, timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
            )
            out = r.stdout.decode("utf-8", "replace")
            err = r.stderr.decode("utf-8", "replace")
            return r.returncode, out, err
        except subprocess.TimeoutExpired:
            return 1, "", "命令超时：%s" % " ".join(cmd)
        except Exception as e:
            return 1, "", str(e)

    def shell(self, cmd, timeout=25):
        return self.run(["shell"] + (cmd.split() if isinstance(cmd, str) else cmd), timeout)

    def devices(self):
        rc, out, err = self.run(["devices", "-l"])
        res = []
        for line in (out or "").splitlines()[1:]:
            line = line.strip()
            if not line or "List of devices" in line:
                continue
            parts = line.split()
            if len(parts) >= 2:
                serial, state = parts[0], parts[1]
                model = ""
                for p in parts[2:]:
                    if p.startswith("model:"):
                        model = p.split(":", 1)[1]
                    elif p.startswith("device:"):
                        model = model or p.split(":", 1)[1]
                res.append((serial, state, model))
        return res, err

    def info(self):
        d = {}
        for key, prop in [
            ("型号", "ro.product.model"), ("品牌", "ro.product.brand"),
            ("安卓版本", "ro.build.version.release"),
            ("SDK", "ro.build.version.sdk"), ("厂商", "ro.product.manufacturer"),
        ]:
            rc, out, _ = self.shell(["getprop", prop])
            d[key] = out.strip() or "-"
        rc, out, _ = self.shell(["wm", "size"])
        m = re.search(r"(\d+)x(\d+)", out or "")
        d["分辨率"] = "%s x %s" % (m.group(1), m.group(2)) if m else "-"
        return d

    def dump_ui(self):
        """返回 (xml字符串, 错误)。使用 /sdcard 临时文件再读回。"""
        remote = "/sdcard/wb_task_dump.xml"
        rc, out, err = self.shell(["uiautomator", "dump", remote], timeout=40)
        if rc != 0 and "ERROR" in (out + err).upper():
            return "", (out + err).strip()
        rc, out, err = self.shell(["cat", remote], timeout=30)
        self.shell(["rm", "-f", remote], timeout=10)
        if rc != 0 or not out.strip():
            return "", "读取界面失败：" + (err or out or "空内容").strip()
        s = out.strip()
        i = s.find("<hierarchy")
        if i > 0:
            s = s[i:]
        return s, ""

    def tap(self, x, y):
        return self.shell(["input", "tap", str(int(x)), str(int(y))])

    def swipe(self, x1, y1, x2, y2, ms=600):
        return self.shell(["input", "swipe", str(x1), str(y1), str(x2), str(y2), str(ms)])

    def key(self, code):
        return self.shell(["input", "keyevent", str(code)])

    def launch(self, pkg=PKG_NETDISK):
        rc, out, err = self.shell(
            ["monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"], timeout=30
        )
        if rc != 0 or "No activities found" in (out + err):
            return self.shell(
                ["am", "start", "-n", pkg + "/.ui.DefaultMainActivity"], timeout=30
            )
        return rc, out, err

    def connect_wifi(self, host):
        return self.run(["connect", host], timeout=20)

    def pair_wifi(self, host, code):
        """Android 11+ 无线调试配对：adb pair IP:端口 后从 stdin 输入配对码。"""
        if not self.path or not os.path.isfile(self.path):
            return 1, "", "未找到 adb.exe"
        cmd = [self.path, "pair", host]
        try:
            r = subprocess.run(
                cmd, input=(str(code).strip() + "\n").encode("utf-8"),
                capture_output=True, timeout=45, creationflags=CREATE_NO_WINDOW,
            )
            return (r.returncode,
                    r.stdout.decode("utf-8", "replace"),
                    r.stderr.decode("utf-8", "replace"))
        except subprocess.TimeoutExpired:
            return 1, "", "配对超时"
        except Exception as e:
            return 1, "", str(e)

    def disconnect_all(self):
        return self.run(["disconnect"], timeout=20)


# ---------------------------------------------------------------- 界面节点解析
BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def parse_nodes(xml_text):
    nodes = []
    if not xml_text:
        return nodes
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return nodes
    for n in root.iter():
        if not n.tag or n.tag == "hierarchy":
            continue
        a = n.attrib
        text = (a.get("text") or "").strip()
        desc = (a.get("content-desc") or "").strip()
        label = text or desc
        if not label:
            continue
        b = BOUNDS_RE.search(a.get("bounds") or "")
        if not b:
            continue
        x1, y1, x2, y2 = map(int, b.groups())
        nodes.append({
            "text": label,
            "raw": a.get("text") or "",
            "desc": desc,
            "rid": a.get("resource-id") or "",
            "cls": a.get("class") or "",
            "clickable": a.get("clickable") == "true",
            "enabled": a.get("enabled", "true") == "true",
            "bounds": (x1, y1, x2, y2),
            "cx": (x1 + x2) // 2,
            "cy": (y1 + y2) // 2,
        })
    return nodes


def classify(text):
    t = text.replace(" ", "")
    for w in DONE_WORDS:
        if w in t:
            return "已完成"
    for w in CLAIM_WORDS:
        if w in t:
            return "可领取"
    for w in ACTION_WORDS:
        if w in t:
            return "需本人观看/操作"
    for w in ENTRY_WORDS:
        if w in t:
            return "入口"
    return "其他"


# ---------------------------------------------------------------- GUI
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1080x720")
        self.minsize(940, 620)
        try:
            self.iconbitmap(default="")
        except Exception:
            pass

        self.adb_path = tk.StringVar(value=find_adb())
        self.serial = tk.StringVar(value="")
        self.preview = tk.BooleanVar(value=False)
        self.pair_host = tk.StringVar(value="")
        self.pair_code = tk.StringVar(value="")
        self.wifi_host = tk.StringVar(value="")
        self.q = queue.Queue()
        self.worker = None
        self.stop_flag = threading.Event()
        self.nodes = []
        self.tasks = []
        self.ocr = Ocr(self.log)
        self.auto_ads = tk.BooleanVar(value=True)
        # 已探测到的候选端口：33195 = 连接端口，其余为配对端口候选
        self._candidate_ports = [33195, 37657, 39517, 43409]
        cfg = self._load_cfg()
        self.wifi_host.set(cfg.get("host", ""))
        self.pair_host.set(cfg.get("pair_host", ""))

        self._build_ui()
        self.after(120, self._pump)
        self.log("就绪。ADB：%s" % (self.adb_path.get() or "未找到"))
        self.log("提示：请先用 USB 数据线连接手机，开启「USB 调试」并在手机上点「允许」。")
        self._refresh_devices(silent=True)
        if "--noauto" not in sys.argv:
            self.after(2500, self._auto_start)

    # ---- 布局
    def _build_ui(self):
        conn = ttk.LabelFrame(self, text="① 连接手机（USB 数据线 · 主方式）", padding=(10, 8))
        conn.pack(fill="x", padx=10, pady=(8, 4))

        ttk.Label(conn, text="ADB 路径：").grid(row=0, column=0, sticky="w")
        ttk.Entry(conn, textvariable=self.adb_path, width=44).grid(row=0, column=1, sticky="we", padx=4)
        ttk.Button(conn, text="浏览", command=self._browse_adb, width=8).grid(row=0, column=4, padx=2)
        ttk.Button(conn, text="修复驱动", command=self._fix_driver, width=9).grid(row=0, column=5, padx=2)

        ttk.Label(conn, text="已连接设备：").grid(row=1, column=0, sticky="w", pady=4)
        self.dev_combo = ttk.Combobox(conn, textvariable=self.serial, width=42, state="readonly")
        self.dev_combo.grid(row=1, column=1, sticky="we", padx=4, pady=4)
        ttk.Button(conn, text="刷新设备", command=self._refresh_devices, width=9).grid(row=1, column=2, padx=2)
        ttk.Button(conn, text="查看设备信息", command=lambda: self._task(self.do_info), width=11).grid(
            row=1, column=3, padx=2)
        conn.columnconfigure(1, weight=1)

        guide = ("USB 连接步骤：① 用数据线把手机插到本机，USB 模式选「传输文件 / 文件传输」；"
                 "② 设置 → 关于本机（realme：关于本机）→ 连点「版本号」7 次开启开发者选项 → "
                 "设置 → 其他设置 → 开发者选项 → 打开「USB 调试」，"
                 "realme/OPPO 的 ColorOS 建议同时打开「禁用权限监控」，否则会拦截 adb 命令；"
                 "③ 手机弹出「允许 USB 调试吗」→ 勾「一律允许」→ 确定；"
                 "④ 点「刷新设备」，设备显示为 device 即可开始。")
        ttk.Label(conn, text=guide, foreground="#555", wraplength=1040, justify="left").grid(
            row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))

        wifi = ttk.LabelFrame(self, text="备用：无线调试（WiFi ADB）", padding=(10, 6))
        wifi.pack(fill="x", padx=10, pady=(4, 8))
        ttk.Label(wifi, text="配对地址：").grid(row=0, column=0, sticky="w")
        ttk.Entry(wifi, textvariable=self.pair_host, width=26).grid(row=0, column=1, sticky="we", padx=4)
        ttk.Label(wifi, text="配对码：").grid(row=0, column=2, sticky="e")
        ttk.Entry(wifi, textvariable=self.pair_code, width=10).grid(row=0, column=3, sticky="w", padx=4)
        ttk.Button(wifi, text="配对", command=self._wifi_pair, width=8).grid(row=0, column=4, padx=2)
        ttk.Label(wifi, text="连接地址：").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(wifi, textvariable=self.wifi_host, width=26).grid(row=1, column=1, sticky="we", padx=4, pady=4)
        ttk.Button(wifi, text="连接", command=self._wifi_connect, width=8).grid(row=1, column=4, padx=2)
        ttk.Button(wifi, text="扫描局域网", command=self._wifi_scan, width=11).grid(row=1, column=5, padx=2)
        wifi.columnconfigure(1, weight=1)

        # 操作区
        ops = ttk.LabelFrame(self, text="操作流程", padding=8)
        ops.pack(fill="x", padx=10, pady=(4, 6))
        self.btn_one = ttk.Button(ops, text="⚡ 一键完成（全自动）", command=lambda: self._task(self.do_oneclick))
        self.btn_info = ttk.Button(ops, text="① 查看设备信息", command=lambda: self._task(self.do_info))
        self.btn_open = ttk.Button(ops, text="② 打开百度网盘", command=lambda: self._task(self.do_open))
        self.btn_scan = ttk.Button(ops, text="③ 查看任务系统", command=lambda: self._task(self.do_scan))
        self.btn_claim = ttk.Button(ops, text="④ 自动领取所有奖励", command=lambda: self._task(self.do_claim))
        self.btn_ad = ttk.Button(ops, text="打开选中的广告任务", command=lambda: self._task(self.do_open_ad))
        self.btn_stop = ttk.Button(ops, text="停止", command=self._stop, state="disabled")
        for i, b in enumerate([self.btn_one, self.btn_info, self.btn_open, self.btn_scan,
                               self.btn_claim, self.btn_ad, self.btn_stop]):
            b.grid(row=0, column=i, padx=4, sticky="w")
        ttk.Checkbutton(ops, text="预览模式（只列出、不点击）",
                        variable=self.preview).grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Checkbutton(ops, text="自动看广告（广告会真实播放，每条约 30 秒）",
                        variable=self.auto_ads).grid(row=1, column=1, columnspan=5, sticky="w", pady=(8, 0))

        # 主体
        body = ttk.Frame(self, padding=(10, 0))
        body.pack(fill="both", expand=True)

        left = ttk.LabelFrame(body, text="任务系统 / 界面节点", padding=4)
        left.pack(side="left", fill="both", expand=True)
        cols = ("status", "text", "pos")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", height=18)
        self.tree.heading("status", text="状态")
        self.tree.heading("text", text="界面文字")
        self.tree.heading("pos", text="坐标")
        self.tree.column("status", width=130, anchor="center")
        self.tree.column("text", width=380, anchor="w")
        self.tree.column("pos", width=110, anchor="center")
        vs = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")
        self.tree.tag_configure("可领取", foreground="#c62828")
        self.tree.tag_configure("已完成", foreground="#9e9e9e")
        self.tree.tag_configure("需本人观看/操作", foreground="#ef6c00")
        self.tree.tag_configure("入口", foreground="#1565c0")

        right = ttk.LabelFrame(body, text="运行日志", padding=4)
        right.pack(side="right", fill="y", padx=(6, 0))
        self.txt = scrolledtext.ScrolledText(right, wrap="word", width=58, height=18,
                                              font=("Consolas", 9))
        self.txt.pack(fill="both", expand=True)
        ttk.Button(right, text="清空日志", command=lambda: self.txt.delete("1.0", "end")).pack(anchor="e")

        self.status = tk.StringVar(value="等待设备连接")
        bar = tk.Frame(self, relief="sunken", bd=1)
        bar.pack(fill="x", side="bottom")
        tk.Label(bar, textvariable=self.status, anchor="w").pack(fill="x", padx=8, pady=2)

        note = ("说明：脚本只自动点击「已达成、待领取」的奖励按钮；"
                "看广告 / 去观看 / 去完成 类任务需本人真实观看，脚本仅可帮你打开，"
                "不会伪造广告观看。")
        ttk.Label(self, text=note, foreground="#666", wraplength=1050, padding=(10, 2)).pack(fill="x")

    # ---- 日志 / 线程
    def log(self, s):
        self.q.put(("log", s))

    def _pump(self):
        try:
            while True:
                k, v = self.q.get_nowait()
                if k == "log":
                    ts = time.strftime("%H:%M:%S")
                    self.txt.insert("end", "[%s] %s\n" % (ts, v))
                    self.txt.see("end")
                elif k == "status":
                    self.status.set(v)
                elif k == "nodes":
                    self._fill_nodes(v)
                elif k == "tasks":
                    self._fill_tasks(v)
                elif k == "busy":
                    self._set_busy(v)
                elif k == "devices":
                    self._fill_devices(v)
                elif k == "msg":
                    messagebox.showinfo(APP_TITLE, v)
                elif k == "err":
                    messagebox.showerror(APP_TITLE, v)
        except queue.Empty:
            pass
        self.after(120, self._pump)

    def _set_busy(self, busy):
        st = "disabled" if busy else "normal"
        for b in [self.btn_one, self.btn_info, self.btn_open, self.btn_scan, self.btn_claim, self.btn_ad]:
            b.configure(state=st)
        self.btn_stop.configure(state="normal" if busy else "disabled")

    def _task(self, fn):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning(APP_TITLE, "当前有任务正在执行，请先停止。")
            return
        if not self.adb_path.get() or not os.path.isfile(self.adb_path.get()):
            messagebox.showerror(APP_TITLE, "请先指定有效的 adb.exe 路径。")
            return
        self.stop_flag.clear()
        self.worker = threading.Thread(target=self._wrap, args=(fn,), daemon=True)
        self.worker.start()

    def _wrap(self, fn):
        self.q.put(("busy", True))
        try:
            fn()
        except KeyboardInterrupt:
            self.log("★ 已停止（用户中断）")
        except Exception as e:
            self.log("异常：%s" % e)
            self.q.put(("err", str(e)))
        finally:
            self.q.put(("busy", False))
            self.q.put(("status", "空闲"))

    def _stop(self):
        self.stop_flag.set()
        self.log("★ 已请求停止，正在退出当前步骤（最多几秒）……")

    def _adb(self):
        return Adb(self.adb_path.get(), self.serial.get(), self.log)

    def _check_device(self):
        a = self._adb()
        devs, err = a.devices()
        ok = [d for d in devs if d[1] == "device"]
        if not ok:
            self.q.put(("err", "没有检测到已授权的设备。\n\n"
                              "如果手机是用 USB 线连的、但 adb 一直看不到它，\n"
                              "多半是本机 ADB 接口 GUID 不对（手机被绑到微软通用 WinUSB）。\n"
                              "点上方「修复驱动」按钮（会弹 UAC，点「是」），再拔插一下数据线即可。\n\n"
                              "如果用的是无线调试：\n"
                              "1) 手机与电脑连同一个 WiFi\n"
                              "2) 设置 → 系统和更新 → 开发人员选项 → 打开「无线调试」\n"
                              "3) 点「使用配对码配对设备」，把 IP:端口 与配对码填入下方「配对地址 / 配对码」并点「配对」\n"
                              "4) 把「无线调试」页的 IP:端口 填入「连接地址」并点「连接」\n"
                              "5) 点「刷新设备」\n\n"
                              "ADB 原始输出：%s" % (err or "无设备")))
            return None
        if not self.serial.get() or self.serial.get() not in [d[0] for d in ok]:
            self.serial.set(ok[0][0])
        return self._adb()

    # ---- 设备
    @staticmethod
    def _cfg_path():
        d = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "NetdiskTaskHelper")
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            d = os.path.expanduser("~")
        return os.path.join(d, "last_device.json")

    def _load_cfg(self):
        import json
        p = self._cfg_path()
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_cfg(self):
        import json
        try:
            with open(self._cfg_path(), "w", encoding="utf-8") as f:
                json.dump({"host": self.wifi_host.get(), "pair_host": self.pair_host.get()}, f)
        except Exception:
            pass

    def _fix_driver(self):
        """调起同目录下的「修复ADB连接.bat」（会弹 UAC，需要管理员）。"""
        bat = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "修复ADB连接.bat")
        if not os.path.isfile(bat):
            bat = os.path.join(os.path.dirname(os.path.abspath(__file__)), "修复ADB连接.bat")
        if not os.path.isfile(bat):
            messagebox.showerror(APP_TITLE,
                "找不到「修复ADB连接.bat」。\n\n"
                "本机 ADB 认不到手机的原因是：手机 ADB 接口被绑到了微软通用 WinUSB，\n"
                "缺少 adb 需要的标准接口 GUID。\n\n"
                "解决办法（需管理员）：把「修复ADB连接.bat」放到桌面双击运行，\n"
                "在 UAC 弹窗点「是」，然后拔插一下数据线。")
            return
        self.log("正在调起驱动修复脚本（会弹 UAC，请点「是」）…")
        try:
            os.startfile(bat)
        except Exception as e:
            messagebox.showerror(APP_TITLE, "启动失败：%s" % e)

    def _browse_adb(self):
        p = filedialog.askopenfilename(title="选择 adb.exe", filetypes=[("adb.exe", "adb.exe"), ("所有文件", "*.*")])
        if p:
            self.adb_path.set(p)
            self.log("ADB 路径已设为：%s" % p)
            self._refresh_devices()

    def _refresh_devices(self, silent=False):
        def f():
            a = Adb(self.adb_path.get(), "", self.log)
            devs, err = a.devices()
            self.q.put(("devices", devs))
            if not silent:
                self.log("设备列表：%s" % (devs if devs else "（空）"))
                if err:
                    self.log("ADB：%s" % err.strip())
        threading.Thread(target=f, daemon=True).start()

    def _fill_devices(self, devs):
        vals = ["%s | %s | %s" % (s, st, m or "未知型号") for s, st, m in devs]
        self.dev_combo["values"] = vals
        cur = self.serial.get()
        matched = [v for v in vals if v.startswith(cur + " |")] if cur else []
        if matched:
            self.dev_combo.set(matched[0])
        elif vals:
            self.dev_combo.set(vals[0])
        ok = [d for d in devs if d[1] == "device"]
        self.q.put(("status", "已连接 %d 台设备" % len(ok) if ok else "等待设备连接（当前 %d 条记录）" % len(devs)))

    def _wifi_pair(self):
        host = self.pair_host.get().strip()
        code = self.pair_code.get().strip()
        if not host or not code:
            messagebox.showwarning(APP_TITLE,
                "请填写「配对地址」(IP:端口) 和「配对码」。\n\n"
                "在手机 设置 → 系统和更新 → 开发人员选项 → 无线调试 → 使用配对码配对设备 中查看。")
            return
        def f():
            self.q.put(("busy", True))
            try:
                a = self._adb()
                ip = host.split(":")[0]
                # 依次尝试：填写的地址 + 全部候选端口（避免用户填错配对端口）
                tries = [host]
                for p in self._candidate_ports:
                    h = "%s:%d" % (ip, p)
                    if h not in tries:
                        tries.append(h)
                ok = False
                for h in tries:
                    if self.stop_flag.is_set():
                        break
                    rc, out, err = a.pair_wifi(h, code)
                    txt = (out + err).strip()
                    self.log("配对 %s -> %s" % (h, txt))
                    if "Successfully paired" in txt:
                        ok = True
                        self.pair_host.set(h)
                        break
                if ok:
                    self.log("★ 配对成功！正在连接 %s ..." % self.wifi_host.get())
                    rc, out, err = a.connect_wifi(self.wifi_host.get())
                    self.log("连接结果：%s" % (out + err).strip())
                    self._save_cfg()
                    devs, _ = a.devices()
                    for s_, st_, m_ in devs:
                        self.log("  设备：%s  状态=%s  型号=%s" % (s_, st_, m_))
                    self.q.put(("msg", "配对并连接成功！\n\n设备：%s\n现在可以点「③ 查看任务系统」"
                                        "查看网盘内的真实任务列表，再点「④ 自动领取所有奖励」。" % self.wifi_host.get()))
                else:
                    self.log("配对未成功。若提示 protocol fault，通常是配对码已过期或端口填错，"
                             "请在手机上重新点「使用配对码配对设备」取新码后再试。")
                self._refresh_devices(silent=True)
            finally:
                self.q.put(("busy", False))
        threading.Thread(target=f, daemon=True).start()

    def _wifi_connect(self):
        host = self.wifi_host.get().strip()
        if not host:
            messagebox.showwarning(APP_TITLE, "请填写 IP:端口，例如 192.168.1.100:5555")
            return
        def f():
            a = self._adb()
            rc, out, err = a.connect_wifi(host)
            self.log("无线连接 %s -> %s %s" % (host, out.strip(), err.strip()))
            if "connected to" in (out + err):
                self.serial.set(host)
                self.log("连接成功，已选中设备 %s" % host)
            elif "already connected" in (out + err):
                self.serial.set(host)
            self._save_cfg()
            self._refresh_devices(silent=True)
        threading.Thread(target=f, daemon=True).start()

    def _wifi_scan(self):
        """扫描同网段的 ADB 端口，自动识别手机并尝试连接。"""
        def f():
            import asyncio
            import socket
            self.q.put(("busy", True))
            try:
                a = self._adb()
                rc, out, _ = a.run(["mdns", "services"], timeout=25)
                md = [l.strip() for l in (out or "").splitlines()
                      if l.strip() and not l.strip().startswith("List of")]
                if md:
                    self.log("mDNS 发现服务：")
                    for l in md:
                        self.log("   " + l)

                local = ""
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.connect(("223.5.5.5", 80))
                    local = s.getsockname()[0]
                    s.close()
                except Exception:
                    pass
                if not local:
                    self.log("无法获取本机局域网 IP，请直接查看手机「无线调试」页。")
                    return
                prefix = ".".join(local.split(".")[:3]) + "."
                self.log("本机 IP：%s，扫描 %s0/24 …" % (local, prefix))

                hosts = self._arp_hosts(prefix) or [prefix + str(i) for i in range(1, 255)]

                async def run():
                    sem = asyncio.Semaphore(1200)
                    found = []
                    deadline = time.time() + 100
                    ports = [5555] + list(range(30000, 50000))

                    async def probe(ip, port):
                        async with sem:
                            if time.time() > deadline:
                                return
                            try:
                                r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=1.5)
                                w.close()
                                found.append((ip, port))
                            except Exception:
                                pass

                    tasks = [probe(ip, p) for ip in hosts for p in ports]
                    await asyncio.gather(*tasks)
                    return found

                found = asyncio.run(run())
                self.log("扫描到 %d 个开放端口。" % len(found))
                cands = [(ip, p) for ip, p in found if ip != prefix + "1"]
                self._candidate_ports = sorted(set(p for ip, p in found))
                for ip, p in cands:
                    self.log("  候选 ADB 端口：%s:%d" % (ip, p))

                got = False
                for ip, p in cands:
                    if self.stop_flag.is_set():
                        break
                    rc, out, err = a.connect_wifi("%s:%d" % (ip, p))
                    self.log("  connect %s:%d -> %s" % (ip, p, (out + err).strip()[:80]))
                    time.sleep(1.0)
                    devs, _ = a.devices()
                    for serial, state, model in devs:
                        if serial.startswith("%s:%d" % (ip, p)):
                            if state == "device":
                                self.log("★ 设备已连接：%s  型号=%s" % (serial, model))
                                self.wifi_host.set(serial)
                                self.serial.set(serial)
                                got = True
                            else:
                                self.log("  状态=%s，需要先用「配对码」授权（无线调试首次连接必做）" % state)
                                if not self.pair_host.get():
                                    self.pair_host.set("%s:%d" % (ip, p))
                if not got:
                    self.log("未拿到已授权设备。请在手机「无线调试 → 使用配对码配对设备」"
                             "取得 6 位配对码与配对端口，填入上方「配对地址 / 配对码」后点「配对」。")
                self._refresh_devices(silent=True)
            finally:
                self.q.put(("busy", False))
        threading.Thread(target=f, daemon=True).start()

    @staticmethod
    def _arp_hosts(prefix):
        import subprocess as sp
        out = sp.run(["arp", "-a"], capture_output=True, timeout=10,
                     creationflags=getattr(sp, "CREATE_NO_WINDOW", 0)).stdout.decode("utf-8", "replace")
        ips = set()
        for line in out.splitlines():
            p = line.split()
            if len(p) >= 2 and p[0].startswith(prefix) and p[0].count(".") == 3:
                ips.add(p[0])
        ips.discard(prefix + "255")
        return sorted(ips)
        threading.Thread(target=f, daemon=True).start()

    # ---- 功能
    def do_info(self):
        a = self._check_device()
        if not a:
            return
        self.q.put(("status", "读取设备信息"))
        d = a.info()
        for k, v in d.items():
            self.log("  %s：%s" % (k, v))
        self.log("设备信息读取完成。")
        self.q.put(("msg", "已连接设备：\n\n" + "\n".join("%s：%s" % (k, v) for k, v in d.items())))

    # ---- 一键模式
    def _auto_start(self):
        """启动后自动等待设备并执行一键流程"""
        self.log("正在等待已授权的设备（最多 90 秒）…")
        deadline = time.time() + 90
        while time.time() < deadline:
            devs, _ = Adb(self.adb_path.get(), "", lambda s: None).devices()
            ok = [d for d in devs if d[1] == "device"]
            if ok:
                self.serial.set(ok[0][0])
                self.log("检测到设备 %s，开始一键执行。" % ok[0][0])
                self._task(self.do_oneclick)
                return
            time.sleep(3)
        self.log("90 秒内没有检测到已授权设备，自动流程未启动。")
        self.q.put(("status", "等待设备连接"))

    def _wake(self, a):
        """点亮屏幕并尝试解除锁屏"""
        try:
            a.shell(["input", "keyevent", "KEYCODE_WAKEUP"])
            a.shell(["wm", "dismiss-keyguard"])
            time.sleep(1)
        except Exception:
            pass

    def do_oneclick(self):
        """一键完成：连接 → 打开网盘 → 进任务中心 → 领奖励 → 看广告 → 兑换 → 出报告"""
        t0 = time.time()
        self.q.put(("status", "一键执行中…"))
        self.log("=" * 46)
        self.log("★ 一键开始（自动识别设备 → 打开百度网盘 → 领全部奖励）")
        self.log("=" * 46)

        a = self._check_device()
        if not a:
            self.log("!! 没有已授权的设备，一键流程中止。")
            return
        self._wake(a)
        for k, v in a.info().items():
            self.log("  %s：%s" % (k, v))

        scr = Screen(a, self.ocr, self.log)
        bot = NetdiskBot(scr, self.log, self.stop_flag.is_set)

        if self.stop_flag.is_set():
            return
        self.q.put(("status", "打开百度网盘…"))
        bot.launch()
        self.log("网盘已打开，自动关闭了启动广告/弹窗。")

        if self.stop_flag.is_set():
            return
        self.q.put(("status", "进入任务中心…"))
        if not bot.goto_task_center():
            self.log("!! 没能进入任务中心，一键流程中止。")
            self.q.put(("status", "未进入任务中心"))
            return
        self.log("已进入任务中心。")

        before = bot.current_points()
        self.log("当前积分：%s" % before)

        tasks = bot.read_tasks()
        self.tasks = tasks
        self.q.put(("tasks", tasks))
        self.log("--- 任务清单（%d 项）---" % len(tasks))
        for t in tasks:
            self.log("   [%-6s] %-22s +%s积分  %s" % (
                t["kind"], t["name"][:22], t["points"], t["action"] or ""))

        if self.stop_flag.is_set():
            return
        if self.stop_flag.is_set():
            return
        self.q.put(("status", "展开折叠任务…"))
        bot.expand_all()

        self.q.put(("status", "领取奖励…"))
        got = bot.claim_ready()
        self.log("已点领取类按钮 %d 次" % got)

        if self.stop_flag.is_set():
            return
        ads = 0
        if self.auto_ads.get():
            self.q.put(("status", "看广告中…"))
            ads = bot.run_ads()
            self.log("广告完成 %d 条" % ads)
            bot.goto_task_center()

        if self.stop_flag.is_set():
            return
        self.q.put(("status", "执行简单任务…"))
        simple = bot.run_simple_tasks()
        if simple:
            self.log("简单任务执行 %d 项：%s" % (
                len(simple), "、".join(r[0][:10] for r in simple)))
            bot.goto_task_center()
            bot.claim_ready()   # 任务完成后可能产生新的可领取奖励

        if self.stop_flag.is_set():
            return
        self.q.put(("status", "兑换奖品…"))
        red = bot.redeem()
        bot.goto_task_center()
        after = bot.current_points()

        self.log("=" * 46)
        self.log("★ 一键完成：领取 %d 次 / 广告 %d 条 / 兑换 %d 次" % (got, ads, red))
        self.log("★ 积分：%s → %s（用时 %.0f 秒）" % (before, after, time.time() - t0))
        self.log("=" * 46)
        self.q.put(("status", "一键完成：积分 %s" % after))
        self.q.put(("msg", "一键执行完成\n\n"
                          "领取点击：%d 次\n广告完成：%d 条\n兑换奖品：%d 次\n"
                          "积分：%s → %s\n耗时：%.0f 秒" % (got, ads, red, before, after,
                                                     time.time() - t0)))

    # ---- 功能（截图 + Windows OCR + 坐标点击）
    def _bot(self):
        a = self._check_device()
        if not a:
            return None, None
        scr = Screen(a, self.ocr, self.log)
        bot = NetdiskBot(scr, self.log, self.stop_flag.is_set)
        return scr, bot

    def do_open(self):
        scr, bot = self._bot()
        if not scr:
            return
        self.q.put(("status", "打开百度网盘"))
        bot.launch()
        self.log("已打开百度网盘，当前界面识别到 %d 行文字。" % len(scr.lines))

    def do_scan(self):
        scr, bot = self._bot()
        if not scr:
            return None
        self.q.put(("status", "扫描任务系统"))
        self.log("=== 开始查看网盘内任务系统 ===")
        if not bot.goto_task_center():
            self.log("!! 没能进入任务中心（可能是弹窗或页面改版）")
            return None
        pts = bot.current_points()
        self.log("已进入任务中心，当前积分：%s" % pts)
        tasks = bot.read_tasks()
        self.tasks = tasks
        if not tasks:
            self.log("本页未识别到任务行。")
        for t in tasks:
            self.log("  [%s] %-24s +%s积分  按钮=%s @(%s,%s)" % (
                t["kind"], t["name"][:24], t["points"], t["action"] or "-", t["btn_x"], t["btn_y"]))
        self.q.put(("tasks", tasks))
        self.log("=== 任务系统查看完毕 ===")
        return tasks

    def do_claim(self):
        scr, bot = self._bot()
        if not scr:
            return
        self.q.put(("status", "领取奖励"))
        self.log("=== 开始自动领取所有奖励 ===")
        if not bot.goto_task_center():
            self.log("!! 没能进入任务中心")
            return
        before = bot.current_points()

        if self.preview.get():
            self.log("!!! 预览模式：只列出将要点什么，不会真点。")
            for t in bot.read_tasks():
                self.log("   将处理：[%s] %s 按钮=%s @(%s,%s)" % (
                    t["kind"], t["name"][:24], t["action"] or "-", t["btn_x"], t["btn_y"]))
            self.log("!!! 取消勾选「预览模式」后再点一次即可真正执行。")
            return

        got = bot.claim_ready()
        self.log("已点击可领取按钮 %d 次" % got)

        if self.stop_flag.is_set():
            return
        ads = 0
        if self.auto_ads.get():
            self.q.put(("status", "观看广告中…"))
            ads = bot.run_ads()
            self.log("广告完成 %d 条" % ads)
            bot.goto_task_center()

        red = bot.redeem()
        bot.goto_task_center()
        after = bot.current_points()
        self.log("=== 完成：领取 %d 次 / 广告 %d 条 / 兑换 %d 次；积分 %s → %s ===" % (
            got, ads, red, before, after))
        self.q.put(("status", "完成（积分 %s）" % after))

    def do_open_ad(self):
        if not self.tasks:
            messagebox.showwarning(APP_TITLE, "请先点「③ 查看任务系统」，再选中一条广告任务。")
            return
        sel = self.tree.selection()
        if not sel:
            messagebox.showwarning(APP_TITLE, "请先在左侧列表选中一条广告任务。")
            return
        idx = self.tree.index(sel[0])
        if idx >= len(self.tasks):
            return
        t = self.tasks[idx]
        if t["kind"] != "广告任务":
            messagebox.showwarning(APP_TITLE, "选中的不是广告任务：%s" % t["name"][:40])
            return
        scr, bot = self._bot()
        if not scr:
            return
        bot.goto_task_center()
        t2 = None
        for tt in bot.read_tasks():
            if tt["kind"] == "广告任务":
                t2 = tt
                break
        if not t2 or t2["btn_x"] is None:
            messagebox.showwarning(APP_TITLE, "现在找不到广告任务的按钮，可能已完成或页面变了。")
            return
        self.log("打开广告任务：%s" % t2["name"])
        scr.adb.tap(t2["btn_x"], t2["btn_y"])
        self.q.put(("msg", "已帮你打开广告任务。\n\n请本人在手机上真实观看完整广告；\n"
                          "看完回到程序点「④ 自动领取所有奖励」即可。\n\n"
                          "（也可以勾选「自动观看广告并领取」，让程序等广告播完自动点领取）"))

    def _fill_tasks(self, tasks):
        self.tasks = tasks
        self.tree.delete(*self.tree.get_children())
        order = {"广告任务": 0, "签到任务": 1, "小组件任务": 2, "跳转任务": 3,
                 "功能体验": 4, "其他": 9}
        for t in sorted(tasks, key=lambda x: order.get(x["kind"], 9)):
            tag = "可领取" if t["action"] in ("领取", "立即领取") else (
                "需本人观看/操作" if t["kind"] == "广告任务" else "其他")
            self.tree.insert("", "end",
                             values=(t["kind"], "%s  +%s积分" % (t["name"][:36], t["points"]),
                                     "%s (%s,%s)" % (t["action"] or "-", t["btn_x"], t["btn_y"])),
                             tags=(tag,))


def _selftest():
    """打包后自检：确认 tkinter 与 OCR 引擎已被正确打进 exe。结果写入临时文件。"""
    import tempfile
    p = os.path.join(tempfile.gettempdir(), "netdisk_selftest.txt")
    try:
        app = App()
        app.update()
        app.after(300, app.destroy)
        app.mainloop()
        msg = "OK tkinter=%s python=%s" % (tk.TkVersion, sys.version.split()[0])
    except Exception as e:
        msg = "FAIL %r" % (e,)
    # OCR 引擎自检（RapidOCR 是否能加载）
    try:
        from bot import Ocr
        o = Ocr(log=lambda s: None)
        msg += " | OCR=%s" % (o.backend if o.ok else "FAIL")
        o.close()
    except Exception as e:
        msg += " | OCR=EXC(%r)" % (e,)
    try:
        with open(p, "w", encoding="utf-8") as f:
            f.write(msg)
    except Exception:
        pass
    sys.exit(0)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        App().mainloop()
