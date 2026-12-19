# -*- coding: utf-8 -*-
"""
百度网盘任务系统自动化核心（基于 截图 + Windows 内置 OCR）
原因：百度网盘 v13 的界面用自绘/动画渲染，uiautomator dump 永远拿不到 idle 状态，
      所以只能用 screencap + OCR 识别界面文字与坐标。
"""
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

try:
    from PIL import Image
    _HAS_PIL = True
except Exception:
    _HAS_PIL = False

OCR_PS = r'''
param()
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
try { [Console]::InputEncoding = [System.Text.Encoding]::UTF8 } catch {}
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($op, $type) {
  $asTask = $asTaskGeneric.MakeGenericMethod($type)
  $task = $asTask.Invoke($null, @($op))
  $task.Wait(-1) | Out-Null
  $task.Result
}

[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime] | Out-Null

# 引擎语言必须显式选简体中文：用户配置文件语言可能让系统挑中繁体/日文引擎，
# 识别会变成形近字乱码（领取成功->领敢成、现金->现釒），且大图直接返回空
$engine = $null
$tag = ''
foreach ($t in @('zh-Hans-CN','zh-Hans','zh-CN')) {
  try {
    $l = New-Object Windows.Globalization.Language($t)
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($l)
    if ($engine) { $tag = $t; break }
  } catch {}
}
if ($null -eq $engine) {
  foreach ($l2 in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) {
    if ($l2.LanguageTag.ToLower().StartsWith('zh-hans') -or $l2.LanguageTag -eq 'zh-CN') {
      $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($l2)
      if ($engine) { $tag = $l2.LanguageTag; break }
    }
  }
}
if ($null -eq $engine) {
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  if ($engine) { $tag = 'profile:' + $engine.RecognizerLanguage.LanguageTag }
}
if ($null -eq $engine) { Write-Output "OCR_ENGINE_NULL"; [Console]::Out.Flush(); exit 2 }

Write-Output ("READY|" + $tag)
[Console]::Out.Flush()

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $line = $line.Trim()
  if ($line -eq 'EXIT') { break }
  if ($line.Length -eq 0) { continue }
  try {
    if (-not (Test-Path -LiteralPath $line)) {
      Write-Output "ERR|nofile"
      Write-Output "DONE"
      [Console]::Out.Flush()
      continue
    }
    $file  = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($line)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap  = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    foreach ($l in $result.Lines) {
      $words = @()
      foreach ($w in $l.Words) {
        $r = $w.BoundingRect
        $words += ("{0},{1},{2},{3},{4}" -f [int]$r.X, [int]$r.Y, [int]$r.Width, [int]$r.Height, $w.Text)
      }
      Write-Output ("LINE|" + ($words -join "|"))
    }
  } catch {
    Write-Output ("ERR|" + $_.Exception.Message)
  }
  Write-Output "DONE"
  [Console]::Out.Flush()
}
'''

PS_EXE = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                      r"System32", "WindowsPowerShell", "v1.0", "powershell.exe")


class Ocr:
    """OCR 抽象层。
    首选 RapidOCR（离线 ONNX，准确度高、不依赖系统语言包、无弹窗）；
    不可用时后备 Windows 内置 OCR（常驻隐藏 powershell 进程）。
    两种后端输出统一为 [{'text','x','y','w','h','words':[{'x','y','w','h','t'}]}]。"""

    def __init__(self, log=print):
        self.log = log
        self.ok = False
        self.backend = ""
        self.ps_path = os.path.join(tempfile.gettempdir(), "wb_netdisk_ocr.ps1")
        self.proc = None
        self._q = queue.Queue()
        self._reader = None

        # ---- 首选 RapidOCR
        try:
            from rapidocr_onnxruntime import RapidOCR
            self._eng = RapidOCR()
            self.backend = "rapid"
            self.ok = True
            self.log("OCR 引擎: RapidOCR（离线中文识别）")
            return
        except Exception as e:
            self._eng = None
            self.log("RapidOCR 不可用(%s)，改用 Windows OCR" % str(e)[:60])

        # ---- 后备 Windows OCR
        try:
            with open(self.ps_path, "w", encoding="utf-8-sig", newline="\r\n") as f:
                f.write(OCR_PS)
        except Exception as e:
            self.log("OCR 脚本写入失败：%s" % e)
            return
        self._spawn()
        if self.proc is None:
            return
        # 等引擎就绪
        try:
            first = self._q.get(timeout=25)
        except queue.Empty:
            self.log("OCR 后台进程启动超时")
            self._kill()
            return
        if first == "OCR_ENGINE_NULL":
            self.log("!! Windows OCR 引擎不可用（缺少语言包），请安装「中文(简体)」OCR 语言包")
            self._kill()
            return
        if not (isinstance(first, str) and first.startswith("READY")):
            self.log("OCR 后台进程异常：%r" % first)
            self._kill()
            return
        if "|" in first:
            tag = first.split("|", 1)[1]
            if not tag.startswith("zh"):
                self.log("!! OCR 语言引擎不是简体中文（%s），识别可能不可靠" % tag)
            else:
                self.log("OCR 引擎语言: %s" % tag)
        self.ok = True

    # ---- 进程管理
    def _spawn(self):
        try:
            self.proc = subprocess.Popen(
                [PS_EXE, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self.ps_path],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            self.log("OCR 进程启动失败：%s" % e)
            self.proc = None
            return
        self._q = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self):
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                self._q.put(raw.decode("utf-8", "replace").rstrip("\r\n"))
        except Exception:
            pass
        self._q.put(None)  # 进程退出标记

    def _kill(self):
        if self.proc:
            try:
                if self.proc.stdin:
                    try:
                        self.proc.stdin.write(b"EXIT\n")
                        self.proc.stdin.flush()
                    except Exception:
                        pass
                self.proc.kill()
            except Exception:
                pass
            self.proc = None

    def close(self):
        self._kill()

    # ---- 识别
    def recognize(self, png_path):
        if not self.ok:
            return []
        if self.backend == "rapid":
            return self._recognize_rapid(png_path)
        return self._recognize_win(png_path)

    def _recognize_rapid(self, png_path):
        """RapidOCR：返回统一格式的行列表（一行一个整词框）"""
        try:
            result, _ = self._eng(os.path.abspath(png_path))
        except Exception as e:
            self.log("   RapidOCR 失败：%s" % str(e)[:80])
            return []
        lines = []
        for item in (result or []):
            box, text, score = item[0], item[1], item[2]
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            x0, y0 = int(min(xs)), int(min(ys))
            x1, y1 = int(max(xs)), int(max(ys))
            t = text.replace(" ", "")
            if not t:
                continue
            lines.append({
                "text": t, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0,
                "words": [{"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "t": t}],
            })
        return lines

    def _recognize_win(self, png_path):
        if self.proc is None or self.proc.poll() is not None:
            self.ok = False
            self._spawn()
            if not self.proc:
                return []
            try:
                first = self._q.get(timeout=25)
            except queue.Empty:
                self._kill()
                return []
            if not (isinstance(first, str) and first.startswith("READY")):
                if first == "OCR_ENGINE_NULL":
                    self.log("!! Windows OCR 引擎不可用")
                self._kill()
                return []
            self.ok = True
        try:
            # WinRT 的 GetFileFromPathAsync 只接受绝对路径
            self.proc.stdin.write((os.path.abspath(png_path) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except Exception as e:
            self.log("OCR 通信失败：%s" % e)
            self._kill()
            return []
        lines = []
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                raw = self._q.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if raw is None:          # 进程退出
                self._kill()
                return lines if lines else []
            if raw.startswith("ERR|"):
                self.log("   OCR 内部错误：%s" % raw[4:])
                continue
            if raw == "DONE":
                return lines
            if raw.startswith("LINE|"):
                ln = self._parse_line(raw[5:])
                if ln:
                    lines.append(ln)
        self.log("   OCR 响应超时，重启后台进程")
        self._kill()
        return lines

    def _parse_line(self, body):
        words = []
        for item in body.split("|"):
            p = item.rsplit(",", 1)
            if len(p) != 2:
                continue
            try:
                x, y, w, h = [int(v) for v in p[0].split(",")]
            except Exception:
                continue
            words.append({"x": x, "y": y, "w": w, "h": h, "t": p[1]})
        if not words:
            return None
        return {
            "text": "".join(w["t"] for w in words),
            "x": min(w["x"] for w in words),
            "y": min(w["y"] for w in words),
            "w": max(w["x"] + w["w"] for w in words) - min(w["x"] for w in words),
            "h": max(w["y"] + w["h"] for w in words) - min(w["y"] for w in words),
            "words": words,
        }

    def recognize_region(self, png_path, box, scale=4):
        """裁剪区域并放大后再 OCR，返回 [{'text','x','y','w','h'}]（坐标已还原到原图）"""
        if not self.ok or not _HAS_PIL:
            return []
        try:
            im = Image.open(png_path)
            x0, y0, x1, y1 = [int(v) for v in box]
            x0 = max(0, x0); y0 = max(0, y0)
            x1 = min(im.width, max(x1, x0 + 10)); y1 = min(im.height, max(y1, y0 + 10))
            crop = im.crop((x0, y0, x1, y1)).resize(
                ((x1 - x0) * scale, (y1 - y0) * scale), Image.LANCZOS)
            tmp = os.path.join(tempfile.gettempdir(), "wb_ocr_crop.png")
            crop.save(tmp)
        except Exception as e:
            self.log("   裁剪失败：%s" % e)
            return []
        lines = self.recognize(tmp)
        for ln in lines:
            ln["x"] = int(ln["x"] / scale) + x0
            ln["y"] = int(ln["y"] / scale) + y0
            ln["w"] = int(ln["w"] / scale); ln["h"] = int(ln["h"] / scale)
            for w in ln.get("words", []):
                w["x"] = int(w["x"] / scale) + x0
                w["y"] = int(w["y"] / scale) + y0
                w["w"] = int(w["w"] / scale); w["h"] = int(w["h"] / scale)
        return lines


class Screen:
    """一台设备的屏幕抽象：截图 + OCR + 找字 + 点击"""

    def __init__(self, adb, ocr, log=print):
        self.adb = adb
        self.ocr = ocr
        self.log = log
        self.shot_dir = os.path.join(tempfile.gettempdir(), "wb_netdisk_shots")
        self.size = (1080, 2400)
        self.lines = []
        self.shot_path = ""

    def refresh(self, tag="s"):
        os.makedirs(self.shot_dir, exist_ok=True)
        p = os.path.join(self.shot_dir, "%s.png" % tag)
        try:
            r = subprocess.run(
                [self.adb.path, "-s", self.adb.serial, "exec-out", "screencap", "-p"],
                capture_output=True, timeout=40, creationflags=CREATE_NO_WINDOW)
            if not r.stdout or not r.stdout.startswith(b"\x89PNG"):
                self.log("   截图失败")
                return []
            with open(p, "wb") as f:
                f.write(r.stdout)
        except Exception as e:
            self.log("   截图异常：%s" % e)
            return []
        self.shot_path = p
        self.lines = self.ocr.recognize(p)
        rc, out, _ = self.adb.shell(["wm", "size"])
        m = re.search(r"(\d+)x(\d+)", out or "")
        if m:
            self.size = (int(m.group(1)), int(m.group(2)))
        return self.lines

    # ---- 查找
    def find(self, *keywords, region=None, exact=False):
        """返回第一个匹配行 {'text','x','y','w','h','cx','cy'}"""
        W, H = self.size
        for ln in self.lines:
            if region:
                rx0, ry0, rx1, ry1 = region
                if not (rx0 <= ln["x"] <= rx1 and ry0 <= ln["y"] <= ry1):
                    continue
            t = ln["text"].replace(" ", "")
            for k in keywords:
                k = k.replace(" ", "")
                if (t == k) if exact else (k in t):
                    ln = dict(ln)
                    ln["cx"] = ln["x"] + ln["w"] // 2
                    ln["cy"] = ln["y"] + ln["h"] // 2
                    return ln
        return None

    def find_word(self, *keywords, region=None):
        """按单个词查找。
        RapidOCR 一行返回一个整词框，若关键词只是行内子串（如行尾的「跳过」），
        按字符宽度比例估算子框位置（中文近似等宽）。"""
        for ln in self.lines:
            for w in ln.get("words", []):
                t = w["t"].replace(" ", "")
                for k in keywords:
                    k = k.replace(" ", "")
                    if k and k in t:
                        d = dict(w)
                        if t != k:
                            # 估算关键词子框
                            idx = t.find(k)
                            cw = w["w"] / max(1, len(t))
                            x0 = w["x"] + cw * idx
                            x1 = x0 + cw * len(k)
                            d["x"] = int(x0)
                            d["w"] = int(x1 - x0)
                        d["text"] = k
                        d["cx"] = d["x"] + d["w"] // 2
                        d["cy"] = w["y"] + w["h"] // 2
                        if region:
                            rx0, ry0, rx1, ry1 = region
                            if not (rx0 <= d["cx"] <= rx1 and ry0 <= d["cy"] <= ry1):
                                break
                        return d
        return None

    def find_sequence(self, keyword, region=None):
        """匹配被拆成多个词框的连续汉字（广告右上角「跳」「过」是两个独立词框）。
        返回 {'text','cx','cy','x','y','w','h'}"""
        kw = keyword.replace(" ", "")
        if not kw:
            return None
        words = []
        for ln in self.lines:
            for w in ln.get("words", []):
                t = w["t"].replace(" ", "")
                if t:
                    words.append({"t": t, "x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"],
                                   "line": ln["text"]})
        words.sort(key=lambda z: (z["y"] // 40, z["x"]))
        for i, w0 in enumerate(words):
            acc = ""
            group = []
            for j in range(i, min(i + 8, len(words))):
                w = words[j]
                if group and abs(w["y"] - group[-1]["y"]) > 45:
                    break
                if group and w["x"] < group[-1]["x"]:
                    break
                acc += w["t"]
                group.append(w)
                if acc == kw:
                    x0 = min(g["x"] for g in group)
                    y0 = min(g["y"] for g in group)
                    x1 = max(g["x"] + g["w"] for g in group)
                    y1 = max(g["y"] + g["h"] for g in group)
                    res = {"text": kw, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0,
                           "cx": (x0 + x1) // 2, "cy": (y0 + y1) // 2}
                    if region:
                        rx0, ry0, rx1, ry1 = region
                        if not (rx0 <= res["cx"] <= rx1 and ry0 <= res["cy"] <= ry1):
                            continue
                    return res
                if not kw.startswith(acc):
                    break
        return None

    def find_all(self, *keywords, region=None):
        res = []
        for ln in self.lines:
            if region:
                rx0, ry0, rx1, ry1 = region
                if not (rx0 <= ln["x"] <= rx1 and ry0 <= ln["y"] <= ry1):
                    continue
            t = ln["text"].replace(" ", "")
            for k in keywords:
                k = k.replace(" ", "")
                if k in t:
                    d = dict(ln)
                    d["cx"] = d["x"] + d["w"] // 2
                    d["cy"] = d["y"] + d["h"] // 2
                    res.append(d)
                    break
        return res

    def text_blob(self):
        return "\n".join(l["text"] for l in self.lines)

    def read_points_number(self):
        """读取「当前积分：⭐N」里的 N。
        要点：Windows OCR 需要足够宽的上下文行才认得出字，孤立小块会漏识别，
        所以裁一条包含「当前积分」标签的宽条并放大 5 倍，再按位置过滤出数值。"""
        import re as _re
        anchor = None
        for ln in self.lines:
            if "当前积分" in ln["text"]:
                anchor = ln
                break
        if not anchor:
            return None
        left = max(0, anchor["x"] - 30)
        box = (left, anchor["y"] - 35, anchor["x"] + anchor["w"] + 260, anchor["y"] + 65)
        region = self.ocr.recognize_region(self.shot_path, box, scale=5)
        if not region:
            return None
        # 标签右边界（裁剪坐标系，5 倍）
        label_end = (anchor["x"] + anchor["w"] - left) * 5
        digits = []
        for ln in region:
            for w in ln.get("words", []):
                t = w["t"].replace(" ", "")
                if not _re.fullmatch(r"\d{1,6}", t):
                    continue
                if w["x"] < label_end + 15:
                    continue
                digits.append((w["x"], t))
        if not digits:
            return None
        digits.sort(key=lambda z: z[0])
        # 只取连续的一组数字（相邻 x 间隔小于一个字宽）
        group = [digits[0]]
        for x, t in digits[1:]:
            if x - group[-1][0] <= 220:
                group.append((x, t))
            else:
                break
        try:
            return int("".join(t for _, t in group))
        except Exception:
            return None

    def tap(self, line, label=""):
        self.log("   -> 点击「%s」@(%d,%d) %s" % (line["text"][:30], line["cx"], line["cy"], label))
        self.adb.tap(line["cx"], line["cy"])
        time.sleep(1.8)
