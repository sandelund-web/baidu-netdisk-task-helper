# -*- coding: utf-8 -*-
"""
百度网盘「任务中心」自动化（基于 OCR 坐标点击）
按真实界面 v13.39.7 实现：
  我的 → 任务系统 → 做任务赚积分 → 日常任务 / 最新AI功能
  积分领好礼：1GB空间 / 5GB空间 / 下载券 / 抽SVIP年卡 / 金币 …
"""
import re
import time

# 任务行关键词 → 分类
TASK_ROWS = {
    "观看广告视频": "广告任务",
    "签到": "签到任务",
    "添加小组件": "小组件任务",
    "美团": "跳转任务(不自动)",
    "京东": "跳转任务(不自动)",
    "AI学习": "功能体验",
    "云一朵": "功能体验",
    "AI笔记": "功能体验",
    "试卷": "功能体验",
    "浏览": "功能体验",
    "push": "功能任务",
    "群共享": "功能任务",
    "分享": "功能任务",
    "书城": "功能任务",
    "小说": "功能任务",
}

# 可以自动执行的「去完成」任务白名单（简单访问类，无第三方登录/无花钱）
SAFE_TASKS = ["打开push", "浏览书城", "浏览试卷", "体验AI", "云一朵", "创建群共享"]
# 明确不自动执行的任务（第三方 App / 需要花钱 / 需要人工交互）
FORBIDDEN_TASKS = ["美团", "京东", "svip", "SVIP", "小组件", "直升", "购", "成长值", "年卡", "季卡"]
# 可以直接点的奖励按钮
CLAIM_BTN = ["领取", "立即领取", "一键领取", "领取奖励", "去领取", "待领取",
             "开宝箱", "立即领", "立即抢", "开心收下"]
# 不该自动点的按钮（需要用户参与）
SKIP_BTN = ["去完成", "去观看", "看广告", "去参与", "去签到"]
# 兑换奖品区
REDEEM_AREA = ["积分领好礼", "金币兑换"]

# OCR 对标题识别不稳（"积分领好礼"->"领好礼"，"做任务赚积分"->"做任赚分"），判定放宽
IN_MINE = ["任务系统", "等级福利", "我的AI点数", "领奖励", "我的资产"]
IN_TASK = ["日常任务", "领好礼", "观看广告视频", "做任赚分", "赚积分", "金币兑换"]

# 首页悬浮推广（集拼图抽红包）特征词——出现即认为推广层还挂着
PROMO_WORDS = ["立即抽奖", "集拼图", "现金红包等你拿"]
# 该推广层的 ✕ 是纯图标按钮（OCR 读不到），坐标为真机实测比例 (1080x2400)
PROMO_CLOSE_RATIO = (0.838, 0.236)

# 下载类广告特征词：必须真的下载第三方 App 才给奖励，看视频永远拿不到
DOWNLOAD_AD_WORDS = ["完成App下载", "点击打开或下载", "下载第三方应用", "即可获得奖励"]
# 试玩引导按钮（点进去体验 15 秒拿奖励）
PLAY_BTN_WORDS = ["我要加速", "立即体验", "开始试玩", "去体验"]


class NetdiskBot:
    def __init__(self, screen, log=print, stop=None):
        self.s = screen
        self.log = log
        self.stop = stop or (lambda: False)
        self.ad_mode = False          # 是否自动观看广告
        self.ad_watch_seconds = 35    # 单条广告时长（兜底）
        self.report = {}
        self._last_points = 0

    # ---------- 基础动作
    def sleep(self, sec):
        end = time.time() + sec
        while time.time() < end:
            if self.stop():
                raise KeyboardInterrupt("stopped")
            time.sleep(0.3)

    def back(self):
        self.s.adb.key(4)
        time.sleep(1.5)

    # ---------- 启动与导航
    def launch(self):
        self.log("启动百度网盘 …")
        self.s.adb.shell(["am", "force-stop", "com.baidu.netdisk"])
        time.sleep(1)
        self.s.adb.launch()
        self.sleep(6)
        # 开屏广告 / 弹窗 / 首页悬浮推广可能连着好几层，循环清几轮
        for rnd in range(4):
            if self.stop():
                return
            self.dismiss_popups(4)
            self.close_overlay(3)
            self.close_promo_overlay()

    # 常见模态框 / 浮层的确认按钮（按出现顺序优先）
    POPUP_CTA = ["开心收下", "立即领取", "我知道了", "知道了", "好的", "确认",
                 "以后再说", "暂不开启", "去更新", "稍后再说", "残忍拒绝"]
    # 点掉「跳过」后可能出现的二次确认
    SKIP_CONFIRM = ["坚持退出", "残忍离开", "仍要跳过", "确认跳过", "跳过广告",
                    "狠心离开", "狠心跳过", "坚持离开", "退出广告"]

    def _top_right_skip(self):
        """广告页的「跳过」按钮：先找右上角（开屏广告惯例），再全屏找
        （互动小游戏广告的「跳过」可能在左上角）。OCR 常拆成单字，用序列匹配。"""
        W, H = self.s.size
        region = (int(W * 0.55), 0, W, int(H * 0.30))
        return (self.s.find_sequence("跳过", region=region)
                or self.s.find_word("跳过", region=region)
                or self.s.find_sequence("跳过广告", region=region)
                or self.s.find_word("跳过广告", region=region)
                or self.s.find_sequence("跳过")
                or self.s.find_word("跳过"))

    def _popup_button(self, allow_skip=True):
        """当前屏幕上的弹窗按钮；找不到返回 None"""
        # 1) 开屏广告「跳过」（最常见、最优先）——但广告观看中绝不能点（会掐断广告）
        if allow_skip:
            w = self._top_right_skip()
            if w:
                return w
        # 2) 明确的 CTA 文案：先精确、再子串
        for kw in self.POPUP_CTA:
            ln = self.s.find(kw, exact=True)
            if ln:
                return ln
        for kw in self.POPUP_CTA:
            ln = self.s.find(kw)
            if ln:
                return ln
        return None

    def dismiss_popups(self, tries=6, allow_skip=True):
        closed = False
        restarts = 0            # 防止「截图失败→重启」无限循环
        for i in range(tries):
            if self.stop():
                return closed
            self.s.refresh("pop%d" % i)
            if not self.s.lines:
                # OCR 读不到字（纯图片广告浮层 / 可能已退出 app / ADB 断连）：
                # 先确认网盘还在前台，不在就重启，防止返回键把 app 按没了
                if restarts >= 2:
                    self.log("   反复截图失败/不在前台，放弃本层弹窗处理")
                    return closed
                pkg = self._front_pkg()
                if "baidu.netdisk" not in pkg:
                    self.log("   网盘不在前台(%s)，重新启动" % (pkg or "?"))
                    restarts += 1
                    self.launch()
                    return closed
                self.back()
                closed = True
                self.sleep(1.5)
                continue
            ln = self._popup_button(allow_skip=allow_skip)
            if not ln:
                # 首页悬浮推广：✕ 是图标 OCR 读不到，按实测比例坐标点它
                txt2 = self.s.text_blob().replace(" ", "")
                if any(k in txt2 for k in PROMO_WORDS):
                    W, H = self.s.size
                    x, y = int(W * PROMO_CLOSE_RATIO[0]), int(H * PROMO_CLOSE_RATIO[1])
                    self.log("   关闭首页悬浮推广（✕ 图标 @ %d,%d）" % (x, y))
                    self.s.adb.tap(x, y)
                    closed = True
                    self.sleep(1.5)
                    continue
                break
            self.s.tap(ln, "关闭弹窗")
            closed = True
            self.sleep(1.2)
            # 「跳过」后的二次确认弹窗
            if ln["text"].replace(" ", "").startswith("跳过"):
                self.s.refresh("popc%d" % i)
                for kw in self.SKIP_CONFIRM:
                    c = self.s.find(kw)
                    if c:
                        self.s.tap(c, "确认关闭广告")
                        self.sleep(1.2)
                        break
        return closed

    def close_promo_overlay(self, tries=3):
        """首页「集拼图抽红包」悬浮推广层：✕ 为图标，OCR 不可见，用实测坐标关闭"""
        for i in range(tries):
            if self.stop():
                return
            self.s.refresh("promo%d" % i)
            txt = self.s.text_blob().replace(" ", "")
            if not any(k in txt for k in PROMO_WORDS):
                return
            W, H = self.s.size
            x, y = int(W * PROMO_CLOSE_RATIO[0]), int(H * PROMO_CLOSE_RATIO[1])
            self.log("   关闭首页悬浮推广（✕ 图标 @ %d,%d）第%d次" % (x, y, i + 1))
            self.s.adb.tap(x, y)
            self.sleep(1.8)

    def close_overlay(self, tries=4):
        """首页常有全屏广告浮层，遮挡后按返回键关闭。
        保护：app 正常页面（底部导航可读）绝不乱按返回；返回最多按 2 次，防止按穿。"""
        backs = 0
        for i in range(tries):
            if self.stop():
                return
            lines = self.s.refresh("ov%d" % i)
            if not lines:
                continue
            txt = self.s.text_blob()
            if ("首页" in txt and "文件" in txt) or "任务中心" in txt:
                return
            # 底部导航特征（首页+我的 同时可读）= app 正常页面，直接收工
            if "首页" in txt and "我的" in txt:
                return
            if backs >= 2:
                self.log("   返回键关不掉浮层，交给上层导航处理")
                return
            self.log("   疑似广告浮层，按返回关闭")
            self.back()
            backs += 1
            self.sleep(1.5)
            self.s.refresh("ov%d_b" % i)

    def goto_mine(self):
        W, H = self.s.size
        for attempt in range(6):
            self.s.refresh("mine%d" % attempt)
            txt = self.s.text_blob()
            if any(m in txt for m in IN_MINE):
                return True
            self.dismiss_popups(2, allow_skip=False)
            self.s.refresh("mine%d_b" % attempt)
            txt = self.s.text_blob()
            if any(m in txt for m in IN_MINE):
                return True
            ln = self.s.find("我的", region=(0, int(H * 0.88), W, H))
            if ln:
                self.s.tap(ln, "底部「我的」")
                self.sleep(1.8)
                continue
            ln = self.s.find("首页", region=(0, int(H * 0.88), W, H))
            if ln:
                self.s.tap(ln, "底部「首页」")
                self.sleep(1.8)
                continue
            self.back()
        return False

    def is_stuck_ad(self):
        """卡死试玩广告页特征（WebView 冻结，任何点击/返回都无效）"""
        txt = self.s.text_blob().replace(" ", "")
        return ("请点击屏幕" in txt and "反馈" in txt and "重玩" in txt) \
            or ("残忍离开" in txt and "继续试玩" in txt)

    def goto_task_center(self):
        for attempt in range(6):
            self.s.refresh("tc%d" % attempt)
            txt = self.s.text_blob()
            if any(m in txt for m in IN_TASK):
                return True
            if self.is_stuck_ad():
                self.log("   检测到卡死广告页，重启网盘恢复")
                self.launch()
                continue
            ln = self.s.find("任务系统")
            if ln:
                self.s.tap(ln, "任务系统")
                self.sleep(2.2)
                continue
            if not self.goto_mine():
                return False
        return False

    # ---------- 读取任务
    def read_tasks(self, scroll=True, max_scroll=4):
        """返回 [{'name','points','action','y'}]；scroll=True 时逐屏下滚合并"""
        tasks = []
        seen = set()
        screens = max_scroll + 1 if scroll else 1
        # 先回到页面顶部，保证起点一致
        W0, H0 = self.s.size
        for _ in range(3):
            self.s.adb.swipe(W0 // 2, int(H0 * 0.30), W0 // 2, int(H0 * 0.75), 400)
            self.sleep(0.7)
        for i in range(screens):
            if self.stop():
                break
            self.s.refresh("tasks%d" % i)
            for t in self._tasks_on_screen():
                key = t["name"]
                if key in seen:
                    continue
                seen.add(key)
                tasks.append(t)
            if i < screens - 1:
                W, H = self.s.size
                self.s.adb.swipe(W // 2, int(H * 0.70), W // 2, int(H * 0.28), 500)
                self.sleep(1.4)
        return tasks

    def _tasks_on_screen(self):
        out = []
        used = set()
        for ln in self.s.lines:
            for key, kind in TASK_ROWS.items():
                if key in ln["text"] and ln["text"] not in used:
                    used.add(ln["text"])
                    btn = self.row_button(ln["y"])
                    out.append({
                        "name": ln["text"],
                        "kind": kind,
                        "points": self.points_of(ln["text"], ln["y"]),
                        "action": btn["text"] if btn else "",
                        "btn_y": btn["cy"] if btn else None,
                        "btn_x": btn["cx"] if btn else None,
                        "y": ln["y"],
                    })
                    break
        return out

    def row_button(self, y, tol=60):
        """同一行右侧的按钮（去完成 / 领取 / 已签到）"""
        best = None
        for ln in self.s.lines:
            if abs(ln["y"] - y) > tol:
                continue
            t = ln["text"].replace(" ", "")
            if t in ("去完成", "领取", "立即领取", "已签到", "已完成", "去观看"):
                if best is None or ln["x"] > best["x"]:
                    best = dict(ln)
                    best["cx"] = best["x"] + best["w"] // 2
                    best["cy"] = best["y"] + best["h"] // 2
        return best

    def points_of(self, text, y=None):
        """积分写在标题下一行（形如 +5），找标题下方 150px 内的 +N"""
        m = re.search(r"\+(\d+)", text.replace(" ", ""))
        if m:
            return int(m.group(1))
        if y is not None:
            for ln in self.s.lines:
                if 0 < ln["y"] - y <= 200:
                    m2 = re.fullmatch(r"\+\s*(\d+)", ln["text"].replace(" ", ""))
                    if m2:
                        return int(m2.group(1))
        return 0

    def current_points(self):
        """当前积分：优先用区域放大 OCR 读「当前积分：⭐N」的 N"""
        v = self.s.read_points_number()
        if v is not None:
            self._last_points = v
            return v
        return self._points_fallback()

    def _points_fallback(self):
        """当前积分：数值可能单独成一个 OCR 行，取「当前积分」右侧同行数字"""
        anchor = None
        for ln in self.s.lines:
            if "当前积分" in ln["text"]:
                anchor = ln
                break
        if anchor is None:
            return self._last_points
        if anchor:
            cands = []
            for ln in self.s.lines:
                if abs(ln["y"] - anchor["y"]) > 60:
                    continue
                if ln["x"] <= anchor["x"] + anchor["w"] - 10:
                    continue
                t = ln["text"].replace(" ", "")
                m = re.fullmatch(r"(\d+)", t)
                if m:
                    cands.append((ln["x"], int(m.group(1))))
            if cands:
                self._last_points = min(cands)[1]
                return self._last_points
        txt = self.s.text_blob().replace(" ", "")
        m = re.search(r"当前积分[:：]?\*?(\d+)", txt)
        if m:
            return int(m.group(1))
        m = re.search(r"\*?(\d+)", txt)
        return int(m.group(1)) if m else 0

    # ---------- 自动领取
    def claim_ready(self, rounds=3):
        """点掉所有「已达成、待领取」的按钮，并展开隐藏任务"""
        got = 0
        for r in range(rounds):
            if self.stop():
                break
            self.s.refresh("claim%d" % r)
            hit = False
            for kw in ["展开可领", "展开更多", "查看更多"]:
                ln = self.s.find(kw)
                if ln:
                    self.s.tap(ln, "展开")
                    self.sleep(1.2)
                    hit = True
                    break
            if hit:
                continue
            for ln in self.s.find_all(*CLAIM_BTN):
                t = ln["text"].replace(" ", "")
                if any(s in t for s in SKIP_BTN):
                    continue
                # 排除「积分领好礼」阶梯里的奖品名
                if self.s.find("积分领好礼") and ln["y"] < self.s.find("积分领好礼")["y"] + 260:
                    continue
                self.s.tap(ln, "领取")
                got += 1
                self.sleep(1.5)
                hit = True
                break
            if not hit:
                break
        return got

    # ---------- 观看广告（可选）
    def _in_task_center(self):
        txt = self.s.text_blob().replace(" ", "")
        return any(m in txt for m in IN_TASK)

    def _back_to_task_center(self, tries=6):
        """广告结束后可能有网页/落地页，用返回键退回任务中心"""
        for i in range(tries):
            if self.stop():
                return False
            self.s.refresh("back%d" % i)
            if self._in_task_center():
                return True
            if self.is_stuck_ad():
                self.log("   广告页卡死，重启网盘恢复")
                self.launch()
                if self.goto_task_center():
                    return True
                continue
            # 广告退出确认框（文案变体多）
            hit = False
            for kw in self.SKIP_CONFIRM:
                c = self.s.find(kw)
                if c:
                    self.log("   确认离开：%s" % c["text"])
                    self.s.adb.tap(c["cx"], c["cy"])
                    hit = True
                    self.sleep(1.5)
                    break
            if hit:
                continue
            # 广告落地页：返回键无效，必须点「领取成功」右侧的 ✕
            if self.s.find("领取成功") or self.s.find_word("领取成功"):
                self._close_ad_banner()
                self.dismiss_popups(2, allow_skip=False)
                continue
            # 若页面上有明确的返回/关闭按钮，优先点它
            w = self.s.find_sequence("关闭") or self.s.find_sequence("返回")
            if w:
                self.log("   点「%s」返回" % w["text"])
                self.s.adb.tap(w["cx"], w["cy"])
                time.sleep(1.5)
            else:
                self.back()
            self.sleep(1.2)
        return self._in_task_center()

    def _close_ad_banner(self):
        """关闭广告落地页：真机实测「领取成功」横幅右侧的 ✕ 可关闭，返回键无效。
        ✕ 是图标 OCR 不可见，位置 = 领取成功文字右侧 +40px。"""
        ln = self.s.find("领取成功") or self.s.find_word("领取成功")
        if not ln:
            return False
        x = ln["x"] + ln["w"] + 40
        y = ln["cy"]
        self.log("   关闭广告横幅 ✕ @(%d,%d)" % (x, y))
        self.s.adb.tap(x, y)
        self.sleep(2)
        return True

    def _close_download_ad(self):
        """关闭下载类广告：右上角 ✕ 为图标（OCR 不可见），位置在
        「完成App下载，即可获得奖励」横幅同一行的右侧（实测 ≈0.852W, 横幅同一 y）。"""
        ln = self.s.find("完成App下载") or self.s.find("即可获得奖励")
        if not ln:
            return False
        W, H = self.s.size
        x, y = int(W * 0.852), ln["cy"]
        self.log("   下载类广告：点右上 ✕ @(%d,%d)" % (x, y))
        self.s.adb.tap(x, y)
        self.sleep(2)
        # 可能弹「坚持退出/残忍离开」确认框
        self.s.refresh("dlc")
        for kw in self.SKIP_CONFIRM:
            c = self.s.find(kw)
            if c:
                self.log("   确认放弃下载类广告：%s" % c["text"])
                self.s.adb.tap(c["cx"], c["cy"])
                self.sleep(1.5)
                break
        return True

    def _front_pkg(self):
        """当前前台应用包名（识别抖音/快手极速版是否已被拉起）"""
        import re as _re
        rc, out, err = self.s.adb.shell(["dumpsys", "window"], timeout=20)
        m = _re.search(r"mCurrentFocus=.*?[ /}]((?:\w+\.){1,3}\w+)[)}]?", out or "")
        return m.group(1) if m else ""

    def watch_ad_task(self, task, max_wait=480):
        """打开一条广告任务并完成领奖（状态机，支持三类广告）：
        1) 视频类：安静等播完 →「领取成功」→ 点右侧 ✕ 领奖退出
        2) 试玩类：点「我要加速/去体验」→ 体验 15 秒 → 领奖退出
        3) 下载类：点「点击打开或下载」→ 系统确认框点「允许」→ 等装完 →
           第三方 App 前台停留约 45 秒 → 按返回回网盘 → 领奖退出
        超时兜底：点「跳过」→ 确认框「离开」退出
        """
        if not task or task.get("btn_x") is None:
            return False
        self.log("   打开广告任务：%s" % task["name"])
        self.s.adb.tap(task["btn_x"], task["btn_y"])
        self.sleep(4)
        self.last_ad_kind = "video"

        claimed = False
        dl_clicked = False
        third_deadline = 0        # 第三方 App 体验截止时间
        W, H = self.s.size
        deadline = time.time() + max_wait
        while time.time() < deadline:
            if self.stop():
                return False
            self.s.refresh("ad")
            txt = self.s.text_blob().replace(" ", "")
            if self._in_task_center():
                break
            # ① 领取成功 → 点右侧 ✕ 领奖
            if self._close_ad_banner():
                claimed = True
                self.last_ad_kind = "claimed"
                self.dismiss_popups(3, allow_skip=False)
                break
            # ② 系统安装确认框（「允许“百度网盘”安装应用吗？」）
            if "安装应用" in txt or "是否安装" in txt:
                allow = self.s.find("允许", exact=True)
                if allow:
                    self.log("   系统安装确认：点「允许」@(%d,%d)" % (allow["cx"], allow["cy"]))
                    self.s.adb.tap(allow["cx"], allow["cy"])
                    self.sleep(3)
                else:
                    self.sleep(3)
                continue
            # ③ 第三方极速版 App 在前台：停留体验，到点按返回
            pkg = self._front_pkg()
            if pkg and any(k in pkg for k in ("douyin", "kuaishou", "tiktok")):
                self.last_ad_kind = "download"
                now = time.time()
                if third_deadline == 0:
                    third_deadline = now + 50
                    self.log("   %s 已打开，体验停留约 50 秒 …" % pkg)
                if now < third_deadline:
                    time.sleep(10)
                    continue
                self.log("   体验时间到，按返回回网盘")
                self.back()
                self.sleep(2.5)
                continue
            # ④ 下载类落地页：点下载按钮（只点一次），之后等下载/安装
            if any(k in txt for k in DOWNLOAD_AD_WORDS):
                self.last_ad_kind = "download"
                if not dl_clicked:
                    btn = (self.s.find("点击打开或下载") or self.s.find("立即下载")
                           or self.s.find("打开或下载"))
                    if btn and btn["cy"] > H * 0.5:
                        self.log("   下载类广告：点「%s」@(%d,%d)" % (
                            btn["text"], btn["cx"], btn["cy"]))
                        self.s.adb.tap(btn["cx"], btn["cy"])
                        dl_clicked = True
                        self.sleep(6)
                        continue
                self.sleep(6)     # 已点过：等 APK 下载/安装进行
                continue
            # ⑤ 试玩引导弹窗：点大红按钮去体验
            btn = None
            for kw in self.PLAY_BTN_WORDS:
                w = self.s.find(kw, exact=True) or self.s.find(kw)
                if w and w["cy"] > H * 0.25:    # 排除顶部「去体验15秒|跳过」横幅
                    btn = w
                    break
            if btn:
                self.last_ad_kind = "play"
                self.log("   试玩引导：点「%s」@(%d,%d)" % (btn["text"], btn["cx"], btn["cy"]))
                self.s.adb.tap(btn["cx"], btn["cy"])
                self.sleep(20)
                continue
            # ⑥ 试玩小游戏推进
            if "请点击屏幕" in txt or "试玩" in txt:
                self.s.adb.tap(W // 2, int(H * 0.45))
            # ⑦ 其余：视频类广告播放中，什么都不点安静等
            self.sleep(4)

        if not claimed and not self.stop():
            self.s.refresh("ad_t")
            w = self.s.find_sequence("跳过") or self.s.find_word("跳过")
            if w:
                self.log("   兜底退出：点「跳过」@(%d,%d)" % (w["cx"], w["cy"]))
                self.s.adb.tap(w["cx"], w["cy"])
                self.sleep(2)
                self.s.refresh("ad_d")
                for kw in self.SKIP_CONFIRM:
                    c = self.s.find(kw)
                    if c:
                        self.log("   确认离开：%s" % c["text"])
                        self.s.adb.tap(c["cx"], c["cy"])
                        self.sleep(1.5)
                        break

        ok = self._back_to_task_center()
        self.log("   广告类型=%s  %s" % (self.last_ad_kind,
                                        "已回到任务中心" if ok else "回到任务中心失败"))
        return ok or claimed

    def scroll_top(self):
        """滚回页面顶部（展开折叠任务后页面很长，固定滑 6 次保证到顶）"""
        W, H = self.s.size
        for _ in range(6):
            self.s.adb.swipe(W // 2, int(H * 0.25), W // 2, int(H * 0.80), 400)
            self.sleep(0.8)

    def expand_all(self, rounds=8):
        """点开所有「展开可领」折叠任务区"""
        expanded = 0
        for r in range(rounds):
            if self.stop():
                break
            self.scroll_top()
            hit = False
            for i in range(8):
                self.s.refresh("exp%d_%d" % (r, i))
                ln = self.s.find("展开可领")
                if ln:
                    self.s.tap(ln, "展开可领")
                    expanded += 1
                    hit = True
                    self.sleep(1.5)
                    break
                W, H = self.s.size
                self.s.adb.swipe(W // 2, int(H * 0.70), W // 2, int(H * 0.25), 500)
                self.sleep(1.2)
            if not hit:
                break
        if expanded:
            self.log("   已展开折叠任务区 %d 处" % expanded)
        return expanded

    def _find_ad_row(self, screens=5):
        """多屏扫描找「观看广告视频」任务行，返回 task dict 或 None"""
        W, H = self.s.size
        for i in range(screens):
            self.s.refresh("adrow%d" % i)
            for ln in self.s.lines:
                if "观看广告视频" in ln["text"] or ("/15" in ln["text"] and "广告" in ln["text"]):
                    btn = self.row_button(ln["y"])
                    if btn:
                        return {"name": ln["text"], "btn_x": btn["cx"], "btn_y": btn["cy"]}
            if i < screens - 1:
                self.s.adb.swipe(W // 2, int(H * 0.65), W // 2, int(H * 0.28), 500)
                self.sleep(1.2)
        return None

    def run_ads(self, max_count=15):
        """把「观看广告视频（0/15）」跑满。三类广告全自动：
        视频类看完领奖 / 试玩类体验领奖 / 下载类下载安装+体验领奖（用户已授权自动下载）。"""
        done = 0
        self.scroll_top()
        for i in range(max_count):
            if self.stop():
                break
            task = self._find_ad_row(screens=3)
            if not task:
                self.log("   找不到广告任务（可能已完成 15/15）")
                break
            if not self.watch_ad_task(task):
                # 广告页可能整体卡死（WebView 崩溃），强杀重启恢复
                self.log("   广告页无响应，重启网盘恢复 …")
                self.launch()
                if not self.goto_task_center():
                    break
                continue
            done += 1
            self.log("   广告进度 %d/%d（类型=%s）" % (done, max_count,
                                                      getattr(self, "last_ad_kind", "?")))
        return done

    def run_simple_tasks(self, max_tasks=20):
        """自动执行安全白名单里的「去完成」任务（打开push开关/浏览类/AI体验类/群共享等）。
        美团/京东/购SVIP/添加小组件等一律不自动点。"""
        results = []
        for attempt in range(max_tasks):
            if self.stop():
                break
            self.goto_task_center()
            self.scroll_top()
            target = None
            for i in range(8):
                self.s.refresh("st%d_%d" % (attempt, i))
                for ln in self.s.lines:
                    name = ln["text"].replace(" ", "")
                    if not any(k in name for k in SAFE_TASKS):
                        continue
                    if any(k in name for k in FORBIDDEN_TASKS):
                        continue
                    if name in [r[0] for r in results]:
                        continue
                    btn = self.row_button(ln["y"])
                    if btn and btn["text"] == "去完成":
                        target = (name, ln["y"], btn)
                        break
                if target:
                    break
                W, H = self.s.size
                self.s.adb.swipe(W // 2, int(H * 0.70), W // 2, int(H * 0.25), 500)
                self.sleep(1.2)
            if not target:
                break
            name, y, btn = target
            self.log("   执行任务：「%s」去完成 @(%d,%d)" % (name, btn["cx"], btn["cy"]))
            self.s.adb.tap(btn["cx"], btn["cy"])
            self.sleep(8)          # 浏览/体验类需要停留
            self.dismiss_popups(2)
            ok = self._back_to_task_center()
            results.append((name, ok))
            self.log("   「%s」%s" % (name, "已执行并返回" if ok else "执行后返回失败"))
        return results

    # ---------- 下载类广告的第三方 App 清理
    # 只卸载极速版（抖音极速版/快手极速版），绝不碰正式版（抖音/快手）
    PROMO_PKGS = ["com.dragon.brilliant", "com.kuaishou.nebula"]

    def uninstall_promo_apps(self):
        """广告奖励领取完后，卸载为拿奖励而下载的极速版 App"""
        removed = []
        for pkg in self.PROMO_PKGS:
            rc, out, err = self.s.adb.shell(["pm", "uninstall", pkg], timeout=60)
            resp = (out + err).strip()
            if "Success" in resp:
                removed.append(pkg)
                self.log("   已卸载：%s" % pkg)
            elif "not installed" in resp.lower() or "DELETE_FAILED" in resp and "not installed" in resp.lower():
                self.log("   本来就没装：%s" % pkg)
            else:
                # 兜底：按用户 0 卸载再试一次
                rc2, out2, err2 = self.s.adb.shell(
                    ["cmd", "package", "uninstall", "-k", "--user", "0", pkg], timeout=60)
                if "Success" in (out2 + err2):
                    removed.append(pkg)
                    self.log("   已卸载(用户0)：%s" % pkg)
                else:
                    self.log("   卸载 %s 失败：%s" % (pkg, (out2 + err2).strip()[:60]))
        return removed

    # ---------- 积分兑换
    def redeem(self):
        """积分够就点阶梯上的奖品兑换"""
        self.s.refresh("redeem")
        pts = self.current_points()
        self.log("   当前积分：%s" % pts)
        if pts <= 0:
            return 0
        need = []
        for ln in self.s.lines:
            m = re.fullmatch(r"(\d+)", ln["text"].replace(" ", ""))
            if m:
                need.append((int(m.group(1)), ln))
        need.sort(key=lambda x: x[0])
        ok = 0
        for v, ln in need:
            if v <= pts:
                self.s.tap(ln, "兑换(%d积分)" % v)
                self.sleep(1.8)
                ok += 1
        if ok == 0:
            low = need[0][0] if need else "?"
            self.log("   积分还不够（%d < 最低门槛 %s），今天攒的还不够兑换" % (pts, low))
        return ok
