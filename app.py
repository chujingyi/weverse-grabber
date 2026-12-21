#!/usr/bin/env python3
"""
Weverse 抢号助手 · 桌面版 P0
============================
页面流程：激活 → 活动配置 → 登录 → 目标配置 → 监控
核心能力：时段回流监控 + 自动下单 + 弹窗/声音/托盘通知 + Token 自动续期

运行：python3 app.py
打包：见 build.sh
"""
import os
import sys
import json
import time
import threading
import uuid
import platform
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests

from PySide6 import QtCore, QtGui, QtNetwork, QtWidgets

from auth_backend import AUTH_KIND, LicenseError, ask as local_license, device_id, normalize_key, valid_key, verify
from release_info import APP_VERSION, UPDATE_FEED_URL, available_update
from wvs_api import WeverseAPI, ApiError

APP_NAME = "Weverse 抢号助手"
BRAND_A, BRAND_B = "#00B4AA", "#2D79E4"
PACKAGE_CHECK_DIR = tempfile.TemporaryDirectory(prefix="weverse-package-") if "--verify-package" in sys.argv else None


# ============================================================
# 工具函数
# ============================================================

def app_dir():
    """开发时取脚本目录"""
    return os.path.dirname(os.path.abspath(__file__))


def data_dir():
    """配置存储目录：打包后放用户主目录，避免写进 .app 内部"""
    if PACKAGE_CHECK_DIR:
        return PACKAGE_CHECK_DIR.name
    if getattr(sys, "frozen", False):
        base = os.path.expanduser("~/Weverse抢号助手")
        os.makedirs(base, exist_ok=True)
        return base
    return app_dir()


def license_request(action, code, **values):
    if AUTH_KIND == "legacy":
        values["used_keys"] = load_config().get("used_single_keys", [])
    return local_license(action, code, state_path=os.path.join(data_dir(), "license-usage.sqlite3"), **values)


def now_str():
    return datetime.now().strftime("%H:%M:%S")


def play_alert(repeat=3):
    """提示音（macOS: Glass；Windows: 蜂鸣）"""
    try:
        if platform.system() == "Darwin":
            for _ in range(repeat):
                subprocess.Popen(
                    ["afplay", "/System/Library/Sounds/Glass.aiff"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                time.sleep(0.25)
        elif platform.system() == "Windows":
            import winsound
            for _ in range(repeat):
                winsound.Beep(1000, 250)
                time.sleep(0.1)
    except Exception:
        pass


# ============================================================
# 配置持久化
# ============================================================

LEGACY_CONFIG_PATH = os.path.join(data_dir(), "config.json")
CONFIG_PATH = os.path.join(data_dir(), "config-bound.json") if AUTH_KIND == "bound" else LEGACY_CONFIG_PATH

DEFAULT_CONFIG = {
    "activated": False,
    "license_key": "",
    "license_type": "perm",        # perm=永久版 | single=一次性版
    "used_single_keys": [],         # 已消耗的一次性激活码（黑名单，防重复激活）
    "disclaimer_accepted": False,
    "venue_id": None,
    "booth_id": None,
    "booth_name": "",
    "targets": [],          # 按展位保存，列表顺序为预约优先级
    "strategy": "stop_first",  # stop_first | all
    "interval": 3,
    "auto_reserve": True,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        if AUTH_KIND == "bound" and os.path.exists(LEGACY_CONFIG_PATH):
            migrate_bound_config(cfg)
    except Exception:
        pass
    return cfg


def migrate_bound_config(cfg):
    """Keep settings and earlier bound activation while leaving the legacy file intact."""
    try:
        with open(LEGACY_CONFIG_PATH, encoding="utf-8") as f:
            previous = json.load(f)
        if not isinstance(previous, dict):
            return
    except (OSError, ValueError):
        return
    cfg.update(previous)
    cfg["used_single_keys"] = []
    if not valid_key(cfg.get("license_key") or ""):
        cfg["activated"] = False
        cfg["license_key"] = ""
        cfg["license_type"] = DEFAULT_CONFIG["license_type"]
    save_config(cfg)


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def verify_config_isolation():
    # 只在 --verify-package 的临时数据目录中执行。
    fixture = {"booth_name": "legacy fixture", "activated": True, "license_key": "OLD-KEY"}
    with open(LEGACY_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(fixture, f)
    cfg = load_config()
    if AUTH_KIND == "bound":
        if CONFIG_PATH == LEGACY_CONFIG_PATH or cfg.get("license_key") or cfg.get("activated"):
            raise RuntimeError("绑机版不应读取旧版激活状态")
        cfg["booth_name"] = "bound fixture"
        save_config(cfg)
        with open(LEGACY_CONFIG_PATH, encoding="utf-8") as f:
            if json.load(f) != fixture:
                raise RuntimeError("绑机版改写了旧版的配置")
    elif CONFIG_PATH != LEGACY_CONFIG_PATH or cfg.get("license_key") != fixture["license_key"]:
        raise RuntimeError("旧码版没有读取原配置")


def booth_scope(data):
    return data.get("venue_id"), data.get("booth_id")


def active_targets(cfg):
    scope = booth_scope(cfg)
    return [target for target in cfg["targets"] if all(scope) and booth_scope(target) == scope]


def target_persons(target):
    try:
        return max(1, int(target.get("persons") or 1))
    except (TypeError, ValueError):
        return 1


# ============================================================
# 样式
# ============================================================

QSS = f"""
* {{ font-family: 'PingFang SC','Microsoft YaHei','Helvetica Neue',sans-serif; }}
QMainWindow, QDialog {{ background: #F4F7FA; }}
QWidget {{ color: #1F2937; font-size: 13px; }}

#Sidebar {{ background: #FFFFFF; border-right: 1px solid #E8EDF3; }}
QLabel#Brand {{ font-size: 15px; font-weight: 800; color: #0B8F8A; padding: 4px 2px; }}
QLabel#Brand2 {{ font-size: 11px; color: #9CA3AF; }}
QPushButton#NavBtn {{
    text-align: left; border: none; background: transparent;
    padding: 11px 14px; border-radius: 9px; color: #4B5563; font-size: 13.5px;
}}
QPushButton#NavBtn:hover {{ background: #F0FAF9; color: #0B8F8A; }}
QPushButton#NavBtn:checked {{ background: #E6F7F6; color: #0B8F8A; font-weight: 700; }}

QLabel#PageTitle {{ font-size: 20px; font-weight: 800; }}
QLabel#PageSub {{ color: #6B7280; }}
QLabel#Hint {{ color: #6B7280; font-size: 12px; }}
QLabel#OkText {{ color: #059669; font-weight: 600; }}
QLabel#BadText {{ color: #DC2626; }}
QLabel#WarnText {{ color: #D97706; font-weight: 600; }}

QFrame#Card {{ background: #FFFFFF; border: 1px solid #EDF1F6; border-radius: 12px; }}
QLabel#CardTitle {{ font-size: 14px; font-weight: 700; }}

QPushButton {{
    background: #FFFFFF; border: 1px solid #D8E0EA; border-radius: 8px;
    padding: 8px 18px; color: #1F2937;
}}
QPushButton:hover {{ border-color: {BRAND_B}; color: {BRAND_B}; }}
QPushButton:disabled {{ color: #9CA3AF; border-color: #E5E7EB; }}
QPushButton#PrimaryBtn {{
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 {BRAND_A}, stop:1 {BRAND_B});
    color: #FFFFFF; border: none; font-weight: 700; padding: 10px 22px;
}}
QPushButton#PrimaryBtn:hover {{ opacity: 0.9; }}
QPushButton#PrimaryBtn:disabled {{ background: #C9D4E0; }}
QPushButton#DangerBtn {{ color: #DC2626; border-color: #FCA5A5; }}
QPushButton#DangerBtn:hover {{ background: #FEF2F2; }}

QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit {{
    background: #FFFFFF; border: 1px solid #D8E0EA; border-radius: 8px; padding: 8px;
    selection-background-color: {BRAND_A};
}}
QLineEdit:focus, QComboBox:focus {{ border-color: {BRAND_A}; }}
QLineEdit[readOnly="true"] {{ color: #6B7280; background: #F8FAFC; }}

QPlainTextEdit#LogBox {{
    background: #101828; color: #6EE7B7; border-radius: 10px;
    font-family: 'Menlo','Consolas',monospace; font-size: 12px; padding: 10px;
}}

QTableWidget {{ background: #FFFFFF; border: 1px solid #EDF1F6; border-radius: 10px; gridline-color: #EDF1F6; }}
QTableWidget::item {{ padding: 6px; }}
QHeaderView::section {{ background: #F8FAFC; border: none; padding: 8px 6px; font-weight: 600; color: #6B7280; }}

QSlider::groove:horizontal {{ height: 6px; background: #E5EAF0; border-radius: 3px; }}
QSlider::subpage:horizontal {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 {BRAND_A}, stop:1 {BRAND_B}); border-radius: 3px; }}
QSlider::handle:horizontal {{ width: 16px; height: 16px; margin: -5px 0; border-radius: 8px; background: {BRAND_A}; }}

QCheckBox, QRadioButton {{ spacing: 6px; }}
StatusBar {{ color: #6B7280; font-size: 12px; }}
"""


# ============================================================
# 免责声明弹窗（首次启动）
# ============================================================

class DisclaimerDialog(QtWidgets.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("免责声明")
        self.setFixedSize(480, 400)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)

        title = QtWidgets.QLabel("⚠️ 使用前请阅读")
        title.setStyleSheet("font-size:16px;font-weight:800;")
        lay.addWidget(title)

        body = QtWidgets.QLabel(
            "1. 本工具通过自动化方式访问 Weverse 排队系统，可能违反\n"
            "   Weverse 服务条款，由此导致的账号限制、预约失效等风险\n"
            "   由使用者自行承担。\n\n"
            "2. 请使用本人账号、仅为自己预约。请勿多开、代抢、倒卖，\n"
            "   避免被平台认定为异常账号。\n\n"
            "3. 默认轮询间隔 5 秒，请勿调得过快，过快可能触发风控。\n\n"
            "4. 本工具为辅助工具，不保证预约成功。\n\n"
            "5. 虚拟商品，一经售出不退不换。"
        )
        body.setStyleSheet("color:#374151;line-height:1.5;")
        lay.addWidget(body, 1)

        self.chk = QtWidgets.QCheckBox("我已阅读并理解以上内容，风险自担")
        lay.addWidget(self.chk)

        btns = QtWidgets.QHBoxLayout()
        btns.addStretch(1)
        self.btn_refuse = QtWidgets.QPushButton("不同意（退出）")
        self.btn_refuse.setObjectName("DangerBtn")
        self.btn_agree = QtWidgets.QPushButton("同意并继续")
        self.btn_agree.setObjectName("PrimaryBtn")
        self.btn_agree.setEnabled(False)
        btns.addWidget(self.btn_refuse)
        btns.addWidget(self.btn_agree)
        lay.addLayout(btns)

        self.chk.toggled.connect(lambda on: self.btn_agree.setEnabled(on))


# ============================================================
# 监控线程
# ============================================================

class MonitorWorker(QtCore.QThread):
    log = QtCore.Signal(str)
    states = QtCore.Signal(list)          # [{date,time,queue_id,group_id,reservable,error}]
    found = QtCore.Signal(dict)           # 发现空位的目标
    reserved = QtCore.Signal(dict, str)   # 目标 + 预约号
    reserve_failed = QtCore.Signal(dict, str)
    round_done = QtCore.Signal(int)
    uncertain = QtCore.Signal(str)
    license_failed = QtCore.Signal(str)
    preflight_failed = QtCore.Signal(str)

    def __init__(self, api, venue_id, booth_id, targets, interval,
                 auto_reserve, stop_on_first, email="", one_shot=False, license_key="", license_type=""):
        super().__init__()
        self.api = api
        self.venue_id = venue_id
        self.booth_id = booth_id
        self.targets = targets
        self.interval = interval
        self.auto_reserve = auto_reserve
        self.stop_on_first = stop_on_first
        self.email = email
        self.one_shot = one_shot
        self.license_key = license_key
        self.license_type = license_type
        self.cancelled = threading.Event()

    def stop(self):
        self.cancelled.set()

    def _ensure_agreements(self):
        """补齐必选同意书，失败不影响监控（下单时还有一次兜底重试）"""
        try:
            ok, note = self.api.ensure_agreements(self.venue_id, self.booth_id)
            if ok:
                if "自动勾选" in note:
                    self.log.emit(f"☑ {note}")
            else:
                self.log.emit(f"⚠️ 同意书检查：{note}")
            return ok
        except Exception as exc:
            self.log.emit(f"⚠️ 同意书检查异常：{exc}")
            return False

    def run(self):
        if self.auto_reserve:
            try:
                if license_request("check", self.license_key) != self.license_type:
                    raise LicenseError("授权类型已变化，请重新激活")
            except LicenseError as exc:
                self.license_failed.emit(str(exc))
                return
            try:
                queues = self.api.get_timed_queues(self.venue_id, self.booth_id)
                max_persons = max(1, int(queues.get("maxPersonsByTeam") or 1))
            except (ApiError, ValueError, TypeError, AttributeError, requests.RequestException):
                if not self.cancelled.is_set():
                    self.preflight_failed.emit("无法确认当前展位的预约人数上限，请稍后重试。")
                return
            valid_targets = []
            for target in self.targets:
                if target_persons(target) > max_persons:
                    self.reserve_failed.emit(target, f"本场最多可约 {max_persons} 人，请调整目标人数。")
                else:
                    valid_targets.append(target)
            if not valid_targets:
                self.preflight_failed.emit("所选目标均超过当前展位的预约人数上限。")
                return
            self.targets = valid_targets
        if self.cancelled.is_set():
            return
        previously_available = set()
        rnd = 0
        # 自动补齐必选同意书（新场次常会新增必选项，未勾会导致下单 400）
        if self.auto_reserve:
            self._ensure_agreements()
        # 按 queue_id 分组，同日期只请求一次
        queue_map = {}
        for t in self.targets:
            queue_map.setdefault(t["queue_id"], []).append(t)

        while queue_map and not self.cancelled.is_set():
            rnd += 1
            results = []
            newly = []
            # 多个日期并行查询（并发数=日期数，最多 6），单轮从“日期数×500ms”降到约 150ms
            queue_ids = list(queue_map)
            groups_by_queue = {}
            if len(queue_ids) == 1:
                qid = queue_ids[0]
                try:
                    groups_by_queue[qid] = self.api.get_groups(self.venue_id, self.booth_id, qid)
                except Exception as e:
                    groups_by_queue[qid] = e
            else:
                with ThreadPoolExecutor(max_workers=min(6, len(queue_ids))) as pool:
                    futures = {
                        pool.submit(self.api.get_groups, self.venue_id, self.booth_id, qid): qid
                        for qid in queue_ids
                    }
                    for fut in as_completed(futures):
                        qid = futures[fut]
                        try:
                            groups_by_queue[qid] = fut.result()
                        except Exception as e:
                            groups_by_queue[qid] = e
            for qid in queue_ids:
                if self.cancelled.is_set():
                    return
                tlist = queue_map[qid]
                got = groups_by_queue.get(qid)
                if isinstance(got, Exception):
                    msg = f"查询失败({tlist[0]['date']}): {got}"
                    self.log.emit(msg)
                    for t in tlist:
                        results.append(dict(t, reservable=None, error=str(got)))
                    continue
                gmap = {g["id"]: g for g in got}
                for t in tlist:
                    g = gmap.get(t["group_id"])
                    ok = bool(g and g.get("reservable"))
                    results.append(dict(t, reservable=ok))
                    key = (qid, t["group_id"])
                    if ok:
                        newly.append(t)
                    else:
                        previously_available.discard(key)

            if self.cancelled.is_set():
                return
            self.states.emit(results)

            for t in newly:
                if self.cancelled.is_set():
                    return
                key = (t["queue_id"], t["group_id"])
                if key not in previously_available:
                    self.found.emit(dict(t))
                    previously_available.add(key)
                if self.auto_reserve:
                    persons = target_persons(t)
                    self.log.emit(f"发现空位 {t['date']} {t['time']}，正在下单（{persons}人）…")
                    if self.cancelled.is_set():
                        return
                    consent_retried = False
                    attempt = uuid.uuid4().hex
                    try:
                        kind = license_request("begin", self.license_key, attempt=attempt)
                    except LicenseError as exc:
                        self.license_failed.emit(str(exc))
                        return
                    if self.cancelled.is_set():
                        self.finish_license(kind, attempt, "rejected")
                        return
                    ok, info, code = self.api.reserve(
                        self.venue_id, self.booth_id,
                        t["queue_id"], t["group_id"], self.email or None,
                        applicants_count=persons,
                    )
                    # 400 且提示未同意同意书：自动补齐后重试一次
                    # （首次请求已被服务端拒绝，未产生预约，重试不会重复下单）
                    if (not ok and code == 400 and not self.cancelled.is_set()
                            and not consent_retried
                            and ("동의" in str(info) or "agreement" in str(info).lower())):
                        consent_retried = True
                        self.log.emit("同意书未勾选，自动补勾后重试…")
                        if self._ensure_agreements() and not self.cancelled.is_set():
                            ok, info, code = self.api.reserve(
                                self.venue_id, self.booth_id,
                                t["queue_id"], t["group_id"], self.email or None,
                                applicants_count=persons,
                            )
                    if not ok and code == 401 and not self.cancelled.is_set():
                        self.log.emit("登录态过期，自动刷新后重试…")
                        if self.api.refresh_tokens() and not self.cancelled.is_set():
                            ok, info, code = self.api.reserve(
                                self.venue_id, self.booth_id,
                                t["queue_id"], t["group_id"], self.email or None,
                                applicants_count=persons,
                            )
                    if ok:
                        self.finish_license(kind, attempt, "success")
                        self.reserved.emit(dict(t), str(info))
                        if self.stop_on_first:
                            return
                        else:
                            # 已抢到的目标从监控列表移除
                            self.targets = [x for x in self.targets if x != t]
                            queue_map = {}
                            for x in self.targets:
                                queue_map.setdefault(x["queue_id"], []).append(x)
                    elif code in (None, 408) or not 400 <= code < 500:
                        self.uncertain.emit(f"{t['date']} {t['time']}：{info}")
                        return
                    else:
                        settled = self.finish_license(kind, attempt, "rejected")
                        self.reserve_failed.emit(dict(t), str(info))
                        if not settled:
                            self.license_failed.emit("预约授权待结算，请联系卖家")
                            return

            self.round_done.emit(rnd)

            if self.one_shot or not queue_map:
                return
            self.cancelled.wait(self.interval)

    def finish_license(self, kind, attempt, outcome):
        if kind != "single":
            return True
        try:
            license_request("finish", self.license_key, attempt=attempt, outcome=outcome)
            return True
        except LicenseError as exc:
            self.log.emit(f"一次性授权待结算，请联系卖家：{exc}")
            return False


# ============================================================
# 页面组件
# ============================================================

def card(title=None):
    """白色圆角卡片容器，返回 (frame, 内部VBoxLayout)"""
    frame = QtWidgets.QFrame()
    frame.setObjectName("Card")
    lay = QtWidgets.QVBoxLayout(frame)
    lay.setContentsMargins(20, 18, 20, 18)
    lay.setSpacing(10)
    if title:
        lab = QtWidgets.QLabel(title)
        lab.setObjectName("CardTitle")
        lay.addWidget(lab)
    return frame, lay


class ActivationPage(QtWidgets.QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(36, 30, 36, 30)
        lay.setSpacing(14)

        lay.addWidget(self._title("激活", "粘贴卖家提供的激活码即可解锁自动下单；未激活可正常使用监控与提醒"))

        c, cl = card("激活")
        row2 = QtWidgets.QHBoxLayout()
        row2.addWidget(QtWidgets.QLabel("激活码"))
        self.ed_key = QtWidgets.QLineEdit()
        self.ed_key.setPlaceholderText(
            "粘贴卖家按本机机器码签发的 WV1. 激活码" if AUTH_KIND == "bound"
            else "粘贴卖家给的激活码（形如 XXXX-XXXX-XXXX-XXXX）"
        )
        self.ed_key.setText(self.mw.cfg.get("license_key", ""))
        row2.addWidget(self.ed_key, 1)
        btn_paste = QtWidgets.QPushButton("粘贴")
        btn_paste.clicked.connect(
            lambda: self.ed_key.setText(
                normalize_key(QtWidgets.QApplication.clipboard().text())
            )
        )
        row2.addWidget(btn_paste)
        btn_device = QtWidgets.QPushButton("复制本机机器码")
        btn_device.clicked.connect(self.copy_device_code)
        if AUTH_KIND == "bound":
            row2.addWidget(btn_device)
        cl.addLayout(row2)

        self.lab_status = QtWidgets.QLabel()
        cl.addWidget(self.lab_status)

        rowbtn = QtWidgets.QHBoxLayout()
        self.btn_activate = QtWidgets.QPushButton("激 活")
        self.btn_activate.setObjectName("PrimaryBtn")
        self.btn_activate.clicked.connect(self.do_activate)
        self.btn_change = QtWidgets.QPushButton("更换激活码")
        self.btn_change.setObjectName("DangerBtn")
        self.btn_change.clicked.connect(self.do_change)
        self.btn_skip = QtWidgets.QPushButton("跳过，先试用监控功能 →")
        self.btn_skip.clicked.connect(lambda: self.mw.goto(1))
        rowbtn.addWidget(self.btn_activate)
        rowbtn.addWidget(self.btn_change)
        btn_recheck = QtWidgets.QPushButton("核对后恢复一次性授权")
        btn_recheck.clicked.connect(self.resolve_pending_license)
        rowbtn.addWidget(btn_recheck)
        rowbtn.addStretch(1)
        rowbtn.addWidget(self.btn_skip)
        cl.addLayout(rowbtn)
        lay.addWidget(c)

        tip, tl = card("说明")
        tl.addWidget(QtWidgets.QLabel(
            "· 未激活：可监控余量、弹窗提醒（发现空位你手动去抢）\n"
            "· 永久版激活码：解锁自动下单，长期有效，后续活动通用\n"
            "· 一次性激活码：解锁自动下单，挂机不限时长；\n"
            "  抢成功一次后失效，如需再抢请联系卖家购买新码\n"
            + ("· 请把本机机器码发给卖家，再粘贴收到的专用激活码"
               if AUTH_KIND == "bound" else "· 激活码请勿外传共享")
        ))
        lay.addWidget(tip)
        lay.addStretch(1)
        self.refresh()

    def _title(self, t, sub):
        box = QtWidgets.QVBoxLayout()
        lab = QtWidgets.QLabel(t)
        lab.setObjectName("PageTitle")
        box.addWidget(lab)
        s = QtWidgets.QLabel(sub)
        s.setObjectName("PageSub")
        box.addWidget(s)
        w = QtWidgets.QWidget()
        w.setLayout(box)
        return w

    def refresh(self):
        if self.mw.cfg["activated"]:
            if self.mw.cfg.get("license_type") == "single":
                self.lab_status.setText("✅ 已激活（一次性版 · 未使用，抢成功一次后失效）")
            else:
                self.lab_status.setText("✅ 已激活（永久版 · 自动下单已解锁）")
            self.lab_status.setObjectName("OkText")
            self.btn_activate.setEnabled(False)
            self.btn_activate.setText("已激活")
            self.btn_change.setVisible(True)
        else:
            if getattr(self.mw, "license_stale", False):
                self.lab_status.setText(
                    "⭕ 未激活 — 已保存的激活码不适用于本版本\n"
                    "  （请换回对应的版本，或联系卖家换发匹配的激活码）"
                )
            elif self.mw.cfg.get("used_single_keys"):
                self.lab_status.setText(
                    "⭕ 未激活 — 上个一次性激活码已用完（抢成功过一次），\n"
                    "  如需继续自动下单请联系卖家获取新激活码"
                )
            else:
                self.lab_status.setText("⭕ 未激活 — 当前为试用模式（仅监控提醒）")
            self.lab_status.setObjectName("WarnText")
            self.btn_activate.setEnabled(True)
            self.btn_activate.setText("激 活")
            self.btn_change.setVisible(False)
        self.lab_status.style().unpolish(self.lab_status)
        self.lab_status.style().polish(self.lab_status)

    def do_change(self):
        """更换激活码：清除当前激活状态，便于输入新码（换机/换码/切换类型）"""
        ret = QtWidgets.QMessageBox.question(
            self, "更换激活码",
            "确定要更换激活码吗？\n\n"
            "· 一次性激活码若已抢成功过，将无法再使用（换新码即可）\n"
            "· 更换后需要输入新的激活码重新激活",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if ret != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.mw.cfg["activated"] = False
        self.mw.cfg["license_key"] = ""
        save_config(self.mw.cfg)
        self.ed_key.clear()
        self.refresh()
        self.mw.update_nav()

    def resolve_pending_license(self):
        key = self.mw.cfg.get("license_key", "")
        if self.mw.worker or self.mw.cfg.get("license_type") != "single" or not key:
            QtWidgets.QMessageBox.information(self, "无法恢复", "请先停止监控并确认当前使用的是一次性授权。")
            return
        answer = QtWidgets.QMessageBox.question(
            self, "确认预约结果", "你已在 Weverse 预约记录中确认上次没有预约成功？",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            license_request("confirm_rejected", key)
        except LicenseError as exc:
            QtWidgets.QMessageBox.warning(self, "无法恢复", str(exc))
        else:
            QtWidgets.QMessageBox.information(self, "授权已恢复", "可以重新开始监控。")

    def copy_device_code(self):
        try:
            code = device_id()
        except LicenseError as exc:
            QtWidgets.QMessageBox.warning(self, "无法复制机器码", str(exc))
            return
        QtWidgets.QApplication.clipboard().setText(code)
        QtWidgets.QMessageBox.information(self, "机器码已复制", "把机器码发给卖家即可签发本机专用授权。")

    def do_activate(self):
        key = normalize_key(self.ed_key.text())
        if not key:
            QtWidgets.QMessageBox.warning(self, "提示", "请输入激活码")
            return
        if not valid_key(key):
            QtWidgets.QMessageBox.warning(
                self, "激活失败",
                "此版本需要新版离线绑机激活码，请复制机器码并联系卖家。" if AUTH_KIND == "bound"
                else "激活码无效，请检查是否复制完整（形如 XXXX-XXXX-XXXX-XXXX）。"
            )
            return
        try:
            is_single = license_request("activate", key) == "single"
            ok, note = True, ""
        except LicenseError as exc:
            ok, note = False, str(exc)
        if ok:
            self.mw.cfg["activated"] = True
            self.mw.cfg["license_key"] = key
            self.mw.cfg["license_type"] = "single" if is_single else "perm"
            save_config(self.mw.cfg)
            self.refresh()
            self.mw.update_nav()
            if is_single:
                msg = "🎉 已解锁自动下单！\n\n当前为一次性授权：挂机不限时长，抢成功一次后本激活码自动失效。"
            else:
                msg = "🎉 已解锁自动下单！（永久版，长期有效）"
            if note:
                msg += "\n\n" + note
            QtWidgets.QMessageBox.information(self, "激活成功", msg)
        else:
            QtWidgets.QMessageBox.warning(self, "激活失败", note)


class EventPage(QtWidgets.QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(36, 30, 36, 30)
        lay.setSpacing(14)

        t = QtWidgets.QLabel("活动配置")
        t.setObjectName("PageTitle")
        lay.addWidget(t)
        s = QtWidgets.QLabel("粘贴 Weverse 排队链接（短链会自动解析）")
        s.setObjectName("PageSub")
        lay.addWidget(s)

        c, cl = card("活动链接")
        row = QtWidgets.QHBoxLayout()
        self.ed_link = QtWidgets.QLineEdit()
        self.ed_link.setPlaceholderText(
            "例如：https://queues.weverse.io/booth-list/?venue-id=106 … 或 go.weverse.io 短链"
        )
        row.addWidget(self.ed_link, 1)
        self.btn_parse = QtWidgets.QPushButton("解析活动")
        self.btn_parse.setObjectName("PrimaryBtn")
        self.btn_parse.clicked.connect(self.do_parse)
        row.addWidget(self.btn_parse)
        cl.addLayout(row)
        lay.addWidget(c)

        self.card_info, cil = card("活动信息")
        self.card_info.setVisible(False)
        self.lab_booth = QtWidgets.QLabel()
        self.lab_booth.setStyleSheet("font-size:15px;font-weight:700;")
        cil.addWidget(self.lab_booth)
        self.lab_loc = QtWidgets.QLabel()
        self.lab_loc.setObjectName("Hint")
        cil.addWidget(self.lab_loc)
        row_booth = QtWidgets.QHBoxLayout()
        row_booth.addWidget(QtWidgets.QLabel("选择展位"))
        self.cb_booth = QtWidgets.QComboBox()
        self.cb_booth.setMinimumWidth(320)
        row_booth.addWidget(self.cb_booth)
        self.row_booth = row_booth
        cil.addLayout(row_booth)
        self.btn_next = QtWidgets.QPushButton("下一步：登录账号 →")
        self.btn_next.setObjectName("PrimaryBtn")
        self.btn_next.clicked.connect(self.do_next)
        cil.addWidget(self.btn_next)
        lay.addWidget(self.card_info)

        tip, tl = card("支持的活动类型")
        tl.addWidget(QtWidgets.QLabel(
            "支持「时段预约型（TIMED）」展位：按日期+时间段预约的线下展位/设施。\n"
            "不支持排队型（FIFO）活动。"
        ))
        lay.addWidget(tip)
        lay.addStretch(1)

    def showEvent(self, ev):
        super().showEvent(ev)
        # 回显已保存活动
        if self.mw.cfg.get("venue_id") and self.mw.cfg.get("booth_name"):
            self.lab_booth.setText(self.mw.cfg["booth_name"])
            self.lab_loc.setText(
                f"Venue ID: {self.mw.cfg['venue_id']}  ·  Booth ID: {self.mw.cfg['booth_id']}"
            )
            self.card_info.setVisible(True)

    def do_parse(self):
        link = self.ed_link.text().strip()
        if not link:
            QtWidgets.QMessageBox.warning(self, "提示", "请粘贴活动链接")
            return
        self.btn_parse.setEnabled(False)
        QtWidgets.QApplication.processEvents()
        try:
            venue_id, booth_id = self.mw.api.parse_event_link(link)
            booths = [b for b in self.mw.api.get_booth_list(venue_id)
                      if b.get("reserveType") == "TIMED"]
            if not booths:
                raise ApiError("该活动没有「时段预约型」展位，暂不支持")
            self._booths = booths
            self._parsed_venue_id = venue_id
            self.cb_booth.clear()
            for b in booths:
                self.cb_booth.addItem(b.get("name", "?"), b["boothId"])
            if booth_id:
                idx = self.cb_booth.findData(booth_id)
                if idx >= 0:
                    self.cb_booth.setCurrentIndex(idx)
            b = booths[self.cb_booth.currentIndex()] if self.cb_booth.count() else None
            if b:
                self._apply_booth(venue_id, b)
            self.card_info.setVisible(True)
            self.btn_parse.setText("重新解析")
        except ApiError as e:
            QtWidgets.QMessageBox.warning(self, "解析失败", str(e))
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "解析失败", f"网络异常: {e}")
        finally:
            self.btn_parse.setEnabled(True)

    def _apply_booth(self, venue_id, booth):
        if self.mw.worker:
            return False
        self.mw.cfg["venue_id"] = venue_id
        self.mw.cfg["booth_id"] = booth["boothId"]
        self.mw.cfg["booth_name"] = booth.get("name", "")
        save_config(self.mw.cfg)
        self.lab_booth.setText(booth.get("name", ""))
        loc = booth.get("locationDescription", "")
        self.lab_loc.setText(f"{loc}   ·   Venue {venue_id} / Booth {booth['boothId']}")
        self.mw.update_nav()
        return True

    def do_next(self):
        b_idx = self.cb_booth.currentIndex()
        if b_idx < 0:
            return
        booths = getattr(self, "_booths", None)
        if booths and not self._apply_booth(self._parsed_venue_id, booths[b_idx]):
            return
        self.mw.goto(2)


class LoginPage(QtWidgets.QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(36, 30, 36, 30)
        lay.setSpacing(14)

        t = QtWidgets.QLabel("登录 Weverse 账号")
        t.setObjectName("PageTitle")
        lay.addWidget(t)
        s = QtWidgets.QLabel("登录态仅保存在本机，用于自动下单")
        s.setObjectName("PageSub")
        lay.addWidget(s)

        c, cl = card("Cookie 登录")
        row = QtWidgets.QHBoxLayout()
        btn_help = QtWidgets.QPushButton("❓ Cookie 获取教程")
        btn_help.clicked.connect(self.show_help)
        row.addWidget(btn_help)
        row.addStretch(1)
        self.btn_refresh_tok = QtWidgets.QPushButton("🔄 刷新登录态")
        self.btn_refresh_tok.clicked.connect(self.do_refresh)
        row.addWidget(self.btn_refresh_tok)
        cl.addLayout(row)

        self.ed_cookie = QtWidgets.QPlainTextEdit()
        self.ed_cookie.setPlaceholderText(
            "登录 queues.weverse.io 后，F12 → Network → 筛选 waiting-api → "
            "任意请求 → Request Headers → 复制 cookie 整行值，粘贴到这里"
        )
        self.ed_cookie.setFixedHeight(110)
        cl.addWidget(self.ed_cookie)

        row2 = QtWidgets.QHBoxLayout()
        self.btn_test = QtWidgets.QPushButton("测试登录")
        self.btn_test.setObjectName("PrimaryBtn")
        self.btn_test.clicked.connect(self.do_test)
        row2.addWidget(self.btn_test)
        row2.addStretch(1)
        cl.addLayout(row2)

        self.lab_status = QtWidgets.QLabel("未验证")
        self.lab_status.setObjectName("Hint")
        cl.addWidget(self.lab_status)

        rowmail = QtWidgets.QHBoxLayout()
        rowmail.addWidget(QtWidgets.QLabel("通知邮箱（可留空）"))
        self.ed_email = QtWidgets.QLineEdit()
        self.ed_email.setPlaceholderText("留空则使用账号默认邮箱")
        self.ed_email.setEnabled(False)
        self.ed_email.editingFinished.connect(self.save_notice_email)
        self.email_account = None
        rowmail.addWidget(self.ed_email, 1)
        cl.addLayout(rowmail)
        lay.addWidget(c)

        self.btn_next = QtWidgets.QPushButton("下一步：选择目标 →")
        self.btn_next.setObjectName("PrimaryBtn")
        self.btn_next.clicked.connect(self.do_next)
        lay.addWidget(self.btn_next)
        lay.addStretch(1)

        # 若已有缓存 token，尝试直接验证
        QtCore.QTimer.singleShot(300, self.try_cached)

    def show_help(self):
        QtWidgets.QMessageBox.information(
            self, "Cookie 获取教程",
            "1. 用浏览器打开活动页面（queues.weverse.io）\n"
            "2. 点击「신청/申请」完成登录\n"
            "3. 登录后回到 queues.weverse.io 页面，按 F12\n"
            "4. 切到 Network（网络）标签，在筛选框输入 waiting-api\n"
            "5. 刷新页面，点任意一个请求\n"
            "6. Request Headers 里找到 cookie: 整行，右键复制值\n"
            "7. 粘贴到左侧输入框，点「测试登录」\n\n"
            "提示：登录态会自动续期，正常情况下无需重复操作。",
        )

    def try_cached(self):
        if self.mw.api.access_token:
            ok, info = self.mw.api.test_login()
            if ok:
                self._mark_ok(info)
                return
            # 缓存 token 失效 → 尝试刷新
            if self.mw.api.refresh_tokens():
                ok, info = self.mw.api.test_login()
                if ok:
                    self._mark_ok(info)
                    return
        self.lab_status.setText("未验证 — 请粘贴 Cookie 并测试登录")
        self.lab_status.setObjectName("BadText")
        self._repolish()

    def _repolish(self):
        self.lab_status.style().unpolish(self.lab_status)
        self.lab_status.style().polish(self.lab_status)

    def _mark_ok(self, info):
        email = info.get("maskedEmail", "")
        account_id = info.get("userId") or info.get("id")
        account = f"user:{account_id}" if account_id else f"session:{self.mw.api.session_id}"
        if account != self.email_account:
            self.email_account = account
            self.ed_email.setText(self.mw.cfg.get("notice_emails", {}).get(account, ""))
        self.ed_email.setEnabled(True)
        exp = self.mw.api.token_expiry()
        # 展示底层凭证（refresh token，约90天循环）而非短期 access token，
        # 避免用户误以为3天就要重新登录
        ref_exp = self.mw.api.refresh_token_expiry()
        if ref_exp:
            exp_s = ref_exp.strftime("%Y-%m-%d")
            auto = "，挂机期间程序自动续期" if (self.mw and self.mw.keepalive_timer and self.mw.keepalive_timer.isActive()) else ""
            status = f"✅ 已登录（{email}）· 凭证有效期至 {exp_s}{auto}"
        elif exp:
            status = f"✅ 已登录（{email}）· 短期票据至 {exp.strftime('%m-%d %H:%M')}，即将自动续期"
        else:
            status = f"✅ 已登录（{email}）"
        self.lab_status.setText(status)
        self.lab_status.setObjectName("OkText")
        self._repolish()
        self.mw.login_valid = True
        self.mw.update_nav()

    def _mark_bad(self, msg):
        self.lab_status.setText(f"❌ {msg}")
        self.lab_status.setObjectName("BadText")
        self._repolish()
        self.mw.login_valid = False
        self.ed_email.setEnabled(False)
        self.mw.update_nav()

    def save_notice_email(self):
        if not self.mw.login_valid or not self.email_account:
            return ""
        email = self.ed_email.text().strip()
        emails = self.mw.cfg.setdefault("notice_emails", {})
        if email != emails.get(self.email_account, ""):
            if email:
                emails[self.email_account] = email
            else:
                emails.pop(self.email_account, None)
            save_config(self.mw.cfg)
        return email

    def do_next(self):
        self.save_notice_email()
        self.mw.goto(3)

    def do_test(self):
        if self.mw.worker:
            return
        cookie = self.ed_cookie.toPlainText().strip()
        if not cookie and not self.mw.api.access_token:
            QtWidgets.QMessageBox.warning(self, "提示", "请先粘贴 Cookie")
            return
        self.btn_test.setEnabled(False)
        try:
            if cookie:
                ok, info = self.mw.api.set_cookie_string(cookie)
            else:
                ok, info = self.mw.api.test_login()
                if not ok and self.mw.api.refresh_tokens():
                    ok, info = self.mw.api.test_login()
        finally:
            self.btn_test.setEnabled(True)
        if ok:
            self.ed_cookie.clear()
            self._mark_ok(info)
        else:
            self._mark_bad(str(info))

    def do_refresh(self):
        if not self.mw.api.refresh_token:
            QtWidgets.QMessageBox.warning(self, "提示", "请先粘贴 Cookie")
            return
        if self.mw.api.refresh_tokens():
            ok, info = self.mw.api.test_login()
            if ok:
                self._mark_ok(info)
            else:
                self._mark_bad("刷新成功但验证失败，请重新粘贴 Cookie")
        else:
            self._mark_bad("刷新失败，Cookie 已过期，请重新登录获取")


class TargetPage(QtWidgets.QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        self._loaded_scope = None
        self._slot_checks = []
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(36, 30, 36, 30)
        lay.setSpacing(14)

        t = QtWidgets.QLabel("目标配置")
        t.setObjectName("PageTitle")
        lay.addWidget(t)
        s = QtWidgets.QLabel("添加想要抢的日期和时段，排在前面的优先抢")
        s.setObjectName("PageSub")
        lay.addWidget(s)

        c, cl = card("添加目标")
        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel("日期"))
        self.cb_date = QtWidgets.QComboBox()
        self.cb_date.setMinimumWidth(160)
        self.cb_date.currentIndexChanged.connect(self.load_slots)
        row.addWidget(self.cb_date)
        self.btn_reload = QtWidgets.QPushButton("刷新日期")
        self.btn_reload.clicked.connect(self.load_dates)
        row.addWidget(self.btn_reload)
        row.addSpacing(28)
        lbl_persons = QtWidgets.QLabel("预约人数")
        row.addWidget(lbl_persons)
        self.spin_persons = QtWidgets.QSpinBox()
        self.spin_persons.setRange(1, 2)
        self.spin_persons.setValue(self.mw.cfg.get("persons", 1))
        self.spin_persons.setMinimumWidth(70)
        self.spin_persons.setToolTip("每场活动每人可约的最大人数由官方规则决定")
        row.addWidget(self.spin_persons)
        self.lab_persons_hint = QtWidgets.QLabel("")
        self.lab_persons_hint.setObjectName("Hint")
        row.addWidget(self.lab_persons_hint)
        row.addStretch(1)
        cl.addLayout(row)

        self.slot_box = QtWidgets.QHBoxLayout()
        self.slot_holder = QtWidgets.QWidget()
        self.slot_holder.setLayout(self.slot_box)
        cl.addWidget(self.slot_holder)

        rowbtn = QtWidgets.QHBoxLayout()
        self.btn_add = QtWidgets.QPushButton("添加或更新所选时段")
        self.btn_add.setObjectName("PrimaryBtn")
        self.btn_add.clicked.connect(self.do_add)
        rowbtn.addWidget(self.btn_add)
        rowbtn.addStretch(1)
        cl.addLayout(rowbtn)
        lay.addWidget(c)

        c2, cl2 = card("监控列表（顺序 = 优先级）")
        self.table = QtWidgets.QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["优先级", "日期", "时段", "人数", "当前状态"])
        self.table.horizontalHeader().setSectionResizeMode(
            4, QtWidgets.QHeaderView.ResizeMode.Stretch
        )
        self.table.setColumnWidth(0, 60)
        self.table.setColumnWidth(1, 130)
        self.table.setColumnWidth(2, 90)
        self.table.setColumnWidth(3, 60)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(160)
        cl2.addWidget(self.table)

        rowop = QtWidgets.QHBoxLayout()
        self.btn_up = QtWidgets.QPushButton("↑ 上移")
        self.btn_up.clicked.connect(lambda: self.move(-1))
        self.btn_down = QtWidgets.QPushButton("↓ 下移")
        self.btn_down.clicked.connect(lambda: self.move(1))
        self.btn_del = QtWidgets.QPushButton("删除选中")
        self.btn_del.setObjectName("DangerBtn")
        self.btn_del.clicked.connect(self.do_del)
        self.btn_status = QtWidgets.QPushButton("刷新状态")
        self.btn_status.clicked.connect(self.refresh_status)
        for b in (self.btn_up, self.btn_down, self.btn_del, self.btn_status):
            rowop.addWidget(b)
        rowop.addStretch(1)
        self.btn_next = QtWidgets.QPushButton("去监控页 →")
        self.btn_next.setObjectName("PrimaryBtn")
        self.btn_next.clicked.connect(lambda: self.mw.goto(4))
        rowop.addWidget(self.btn_next)
        cl2.addLayout(rowop)
        lay.addWidget(c2)
        lay.addStretch(1)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.refresh_table()
        if self.cb_date.count() == 0 or self._loaded_scope != booth_scope(self.mw.cfg):
            self.load_dates()
        if not active_targets(self.mw.cfg) and any(
            not all(booth_scope(target)) for target in self.mw.cfg["targets"]
        ):
            self.lab_persons_hint.setText("旧版目标缺少展位信息，请为当前展位重新添加。")

    # ---- 日期/时段加载 ----

    def load_dates(self):
        self.cb_date.blockSignals(True)
        self.cb_date.clear()
        self.cb_date.blockSignals(False)
        self._loaded_scope = None
        self.lab_persons_hint.clear()
        self.load_slots()
        if not self.mw.cfg.get("venue_id") or not self.mw.cfg.get("booth_id"):
            return
        try:
            data = self.mw.api.get_timed_queues(
                self.mw.cfg["venue_id"], self.mw.cfg["booth_id"]
            )
            # 每场活动的最大可约人数（官方规则），同步到人数选择器
            max_p = max(1, int(data.get("maxPersonsByTeam") or 1))
            self.spin_persons.setRange(1, max_p)
            cur = target_persons(self.mw.cfg)
            self.spin_persons.setValue(min(cur, max_p))
            self.lab_persons_hint.setText(f"（本场最多可约 {max_p} 人）")
            self.cb_date.blockSignals(True)
            try:
                for q in data.get("queues", []):
                    self.cb_date.addItem(q["queuingDate"], q["id"])
            finally:
                self.cb_date.blockSignals(False)
            self._loaded_scope = booth_scope(self.mw.cfg)
            self.load_slots()
        except Exception as e:
            QtWidgets.QMessageBox.warning(
                self, "提示", f"加载日期失败，请先在「活动配置」页解析活动\n{e}"
            )

    def load_slots(self):
        # 清空旧控件
        while self.slot_box.count():
            item = self.slot_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._slot_checks = []
        qid = self.cb_date.currentData()
        if not qid or self._loaded_scope != booth_scope(self.mw.cfg):
            return
        try:
            groups = self.mw.api.get_groups(
                self.mw.cfg["venue_id"], self.mw.cfg["booth_id"], qid
            )
        except Exception:
            return
        for g in groups:
            cb = QtWidgets.QCheckBox(g["name"])
            status = "可约" if g.get("reservable") else "已满"
            cb.setText(f"{g['name']}（当前{status}）")
            cb.setProperty("gid", g["id"])
            self._slot_checks.append(cb)
            self.slot_box.addWidget(cb)
        self.slot_box.addStretch(1)

    def do_add(self):
        scope = booth_scope(self.mw.cfg)
        qid = self.cb_date.currentData()
        date = self.cb_date.currentText()
        if not qid or self._loaded_scope != scope:
            QtWidgets.QMessageBox.warning(self, "提示", "请先选择日期")
            return
        persons = self.spin_persons.value()
        self.mw.cfg["persons"] = persons
        targets = active_targets(self.mw.cfg)
        changed = False
        for cb in self._slot_checks:
            if cb.isChecked():
                gid = cb.property("gid")
                existing = next(
                    (t for t in targets if t["queue_id"] == qid and t["group_id"] == gid),
                    None,
                )
                if existing is None:
                    self.mw.cfg["targets"].append({
                        "date": date, "time": cb.text().split("（")[0],
                        "venue_id": scope[0], "booth_id": scope[1],
                        "queue_id": qid, "group_id": gid,
                        "persons": persons,
                    })
                else:
                    existing["persons"] = persons
                changed = True
                cb.setChecked(False)
        if changed:
            save_config(self.mw.cfg)
            self.mw.update_nav()
        self.refresh_table()

    def refresh_table(self):
        targets = active_targets(self.mw.cfg)
        self.table.setRowCount(len(targets))
        for i, t in enumerate(targets):
            self.table.setItem(i, 0, QtWidgets.QTableWidgetItem(str(i + 1)))
            self.table.setItem(i, 1, QtWidgets.QTableWidgetItem(t["date"]))
            self.table.setItem(i, 2, QtWidgets.QTableWidgetItem(t["time"]))
            p_item = QtWidgets.QTableWidgetItem(f"{target_persons(t)}人")
            p_item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(i, 3, p_item)
            item = QtWidgets.QTableWidgetItem("—")
            item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(i, 4, item)

    def refresh_status(self):
        """手动刷新列表中所有目标的当前状态"""
        targets = active_targets(self.mw.cfg)
        queue_map = {}
        for t in targets:
            queue_map.setdefault(t["queue_id"], []).append(t)
        for qid, tlist in queue_map.items():
            try:
                groups = self.mw.api.get_groups(
                    self.mw.cfg["venue_id"], self.mw.cfg["booth_id"], qid
                )
                gmap = {g["id"]: g for g in groups}
                for t in tlist:
                    g = gmap.get(t["group_id"])
                    row = targets.index(t)
                    ok = bool(g and g.get("reservable"))
                    item = self.table.item(row, 4)
                    item.setText("🟢 可预约" if ok else "🔴 已满")
            except Exception as e:
                QtWidgets.QMessageBox.warning(self, "提示", f"刷新失败: {e}")
                return

    def move(self, delta):
        row = self.table.currentRow()
        targets = active_targets(self.mw.cfg)
        new = row + delta
        if not 0 <= row < len(targets) or not 0 <= new < len(targets):
            return
        ts = self.mw.cfg["targets"]
        first, second = ts.index(targets[row]), ts.index(targets[new])
        ts[first], ts[second] = ts[second], ts[first]
        save_config(self.mw.cfg)
        self.refresh_table()
        self.table.setCurrentCell(new, 0)

    def do_del(self):
        row = self.table.currentRow()
        targets = active_targets(self.mw.cfg)
        if not 0 <= row < len(targets):
            return
        self.mw.cfg["targets"].remove(targets[row])
        save_config(self.mw.cfg)
        self.mw.update_nav()
        self.refresh_table()


class MonitorPage(QtWidgets.QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        self.rounds = 0
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(30, 22, 30, 22)
        lay.setSpacing(10)

        t = QtWidgets.QLabel("监控")
        t.setObjectName("PageTitle")
        lay.addWidget(t)

        # 状态卡：大字 + 副信息横排一行（节省垂直空间）
        self.card_status, csl = card()
        csl.setContentsMargins(20, 12, 20, 12)
        row_st = QtWidgets.QHBoxLayout()
        row_st.setSpacing(18)
        self.lab_big = QtWidgets.QLabel("⏸ 未开始")
        self.lab_big.setStyleSheet("font-size:21px;font-weight:800;")
        row_st.addWidget(self.lab_big)
        self.lab_sub = QtWidgets.QLabel("点击「开始监控」即可挂机")
        self.lab_sub.setObjectName("Hint")
        row_st.addWidget(self.lab_sub)
        row_st.addStretch(1)
        csl.addLayout(row_st)
        lay.addWidget(self.card_status)

        # 目标状态表
        c2, c2l = card("目标状态")
        c2l.setContentsMargins(20, 12, 20, 12)
        self.table = QtWidgets.QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["目标", "状态"])
        self.table.horizontalHeader().setSectionResizeMode(
            0, QtWidgets.QHeaderView.ResizeMode.Stretch
        )
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setMinimumHeight(96)
        c2l.addWidget(self.table)
        lay.addWidget(c2)

        # 控制区（三行紧凑排布）
        c3, c3l = card()
        c3l.setContentsMargins(20, 12, 20, 12)
        c3l.setSpacing(8)
        rowc = QtWidgets.QHBoxLayout()
        rowc.setSpacing(10)
        self.btn_toggle = QtWidgets.QPushButton("▶ 开始监控")
        self.btn_toggle.setObjectName("PrimaryBtn")
        self.btn_toggle.setFixedSize(150, 38)
        self.btn_toggle.clicked.connect(self.mw.toggle_monitor)
        rowc.addWidget(self.btn_toggle)
        self.btn_refresh_now = QtWidgets.QPushButton("立即检查一轮")
        self.btn_refresh_now.setFixedSize(132, 38)
        self.btn_refresh_now.clicked.connect(self.mw.manual_round)
        rowc.addWidget(self.btn_refresh_now)
        rowc.addStretch(1)
        c3l.addLayout(rowc)

        rowi = QtWidgets.QHBoxLayout()
        rowi.setSpacing(10)
        lab_in = QtWidgets.QLabel("轮询间隔")
        rowi.addWidget(lab_in)
        self.slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider.setRange(1, 30)
        self.slider.setValue(self.mw.cfg.get("interval", 3))
        self.slider.setFixedWidth(180)
        self.lab_interval = QtWidgets.QLabel(f"{self.slider.value()} 秒")
        self.lab_interval.setMinimumWidth(42)
        self.slider.valueChanged.connect(
            lambda v: self.lab_interval.setText(f"{v} 秒")
        )
        rowi.addWidget(self.slider)
        rowi.addWidget(self.lab_interval)
        rowi.addSpacing(18)
        self.chk_auto = QtWidgets.QCheckBox("自动下单")
        self.chk_auto.setChecked(self.mw.cfg.get("auto_reserve", True))
        self.chk_auto.toggled.connect(self._sync_auto)
        rowi.addWidget(self.chk_auto)
        rowi.addSpacing(18)
        self.lab_lic = QtWidgets.QLabel()
        rowi.addWidget(self.lab_lic)
        rowi.addStretch(1)
        c3l.addLayout(rowi)

        rowstrat = QtWidgets.QHBoxLayout()
        rowstrat.setSpacing(10)
        rowstrat.addWidget(QtWidgets.QLabel("抢到策略"))
        self.radio_stop = QtWidgets.QRadioButton("抢到任一即停（推荐）")
        self.radio_all = QtWidgets.QRadioButton("继续抢全部目标")
        if self.mw.cfg.get("strategy") == "all":
            self.radio_all.setChecked(True)
        else:
            self.radio_stop.setChecked(True)
        self.radio_stop.toggled.connect(self._sync_strategy)
        for w in (self.radio_stop, self.radio_all):
            rowstrat.addWidget(w)
        rowstrat.addStretch(1)
        c3l.addLayout(rowstrat)
        lay.addWidget(c3)

        # 日志：标题行内联操作按钮，日志框占剩余全部空间
        c4, c4l = card()
        c4l.setContentsMargins(20, 12, 20, 12)
        c4l.setSpacing(8)
        self.logbox = QtWidgets.QPlainTextEdit()
        self.logbox.setObjectName("LogBox")
        self.logbox.setReadOnly(True)
        self.logbox.setMinimumHeight(150)
        self.logbox.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        rowtitle = QtWidgets.QHBoxLayout()
        lab_log = QtWidgets.QLabel("运行日志")
        lab_log.setObjectName("CardTitle")
        rowtitle.addWidget(lab_log)
        rowtitle.addStretch(1)
        btn_copylog = QtWidgets.QPushButton("复制日志")
        btn_copylog.setFixedSize(88, 30)
        btn_copylog.clicked.connect(
            lambda: QtWidgets.QApplication.clipboard().setText(self.logbox.toPlainText())
        )
        btn_clear = QtWidgets.QPushButton("清空")
        btn_clear.setFixedSize(64, 30)
        btn_clear.clicked.connect(self.logbox.clear)
        rowtitle.addWidget(btn_copylog)
        rowtitle.addWidget(btn_clear)
        c4l.addLayout(rowtitle)
        c4l.addWidget(self.logbox, 1)
        lay.addWidget(c4, 1)

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.update_elapsed)
        self.start_time = None

    def _sync_auto(self, on):
        self.mw.cfg["auto_reserve"] = on
        save_config(self.mw.cfg)

    def _sync_strategy(self):
        self.mw.cfg["strategy"] = "stop_first" if self.radio_stop.isChecked() else "all"
        save_config(self.mw.cfg)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.refresh_lic_label()
        self.mw.monitor_page_refresh_targets()

    def refresh_lic_label(self):
        if not self.mw.cfg["activated"]:
            self.lab_lic.setText("⭕ 未激活：仅监控提醒，不自动下单")
            self.lab_lic.setObjectName("WarnText")
            self.chk_auto.setChecked(False)
            self.chk_auto.setEnabled(False)
        else:
            if self.mw.cfg.get("license_type") == "single":
                self.lab_lic.setText("一次性版：抢成功后授权自动用完")
                self.lab_lic.setObjectName("Hint")
            else:
                self.lab_lic.setText("")
            self.chk_auto.setEnabled(True)
            self.chk_auto.setChecked(self.mw.cfg.get("auto_reserve", True))
        self.lab_lic.style().unpolish(self.lab_lic)
        self.lab_lic.style().polish(self.lab_lic)

    def set_big(self, big, sub):
        self.lab_big.setText(big)
        self.lab_sub.setText(sub)

    def update_elapsed(self):
        if self.start_time:
            secs = int(time.time() - self.start_time)
            m, s = divmod(secs, 60)
            self.lab_sub.setText(f"第 {self.rounds} 轮 · 已运行 {m} 分 {s} 秒")

    def refresh_targets_table(self):
        targets = active_targets(self.mw.cfg)
        self.table.setRowCount(len(targets))
        for i, t in enumerate(targets):
            self.table.setItem(
                i, 0, QtWidgets.QTableWidgetItem(f"{t['date']}  {t['time']}")
            )
            self.table.setItem(i, 1, QtWidgets.QTableWidgetItem("⏳"))

    def apply_states(self, states):
        targets = active_targets(self.mw.cfg)
        self.table.setRowCount(len(targets))
        for i, t in enumerate(targets):
            self.table.setItem(
                i, 0, QtWidgets.QTableWidgetItem(f"{t['date']}  {t['time']}")
            )
            st = next(
                (s for s in states if s["queue_id"] == t["queue_id"]
                 and s["group_id"] == t["group_id"]),
                None,
            )
            if st is None:
                txt = "—"
            elif st.get("reservable"):
                txt = "🟢 可预约!"
            elif st.get("reservable") is None:
                txt = "⚠️ 查询失败"
            else:
                txt = "🔴 已满"
            item = QtWidgets.QTableWidgetItem(txt)
            item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(i, 1, item)


# ============================================================
# 主窗口
# ============================================================

class MainWindow(QtWidgets.QMainWindow):
    NAV = ["① 激活", "② 活动配置", "③ 登录账号", "④ 目标配置", "⑤ 监控"]

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(1080, 760)
        self.setMinimumSize(1020, 700)

        self.cfg = load_config()
        # 保留用户已输入的激活码：切换到不提供该格式的渠道时只置为未激活，
        # 不清空原文，否则用户装错版本再装回来就要重新找卖家要码。
        self.license_stale = False
        if self.cfg.get("license_key"):
            try:
                self.cfg["license_type"], _ = verify(self.cfg["license_key"])
            except LicenseError:
                self.cfg["activated"] = False
                self.license_stale = True
        self.api = WeverseAPI(
            token_cache_path=os.path.join(data_dir(), ".token_cache.json")
        )
        self.login_valid = False
        self.worker = None
        self.quitting = False
        self.monitor_outcome = None
        self.update_network = QtNetwork.QNetworkAccessManager(self)
        self.update_direct_network = QtNetwork.QNetworkAccessManager(self)
        self.update_direct_network.setProxy(
            QtNetwork.QNetworkProxy(QtNetwork.QNetworkProxy.ProxyType.NoProxy)
        )
        self.update_reply = None
        self.update_check_manual = False
        self.update_download = None

        icon = self._make_icon()
        self.setWindowIcon(icon)
        self._setup_tray(icon)

        # 登录态保活：每小时检查，access token 剩 48h 内则自动续期。
        # refresh token 有效期约 90 天，程序开着就一直续，挂机不掉线。
        self.keepalive_timer = QtCore.QTimer(self)
        self.keepalive_timer.timeout.connect(self._keepalive_tick)
        self.keepalive_timer.start(3600 * 1000)

        # 布局：左侧导航 + 右侧页面
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 侧栏
        sidebar = QtWidgets.QWidget()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(190)
        sl = QtWidgets.QVBoxLayout(sidebar)
        sl.setContentsMargins(14, 20, 14, 16)
        sl.setSpacing(4)
        brand = QtWidgets.QLabel("Weverse")
        brand.setObjectName("Brand")
        sl.addWidget(brand)
        brand2 = QtWidgets.QLabel(f"抢号助手 v{APP_VERSION}")
        brand2.setObjectName("Brand2")
        sl.addWidget(brand2)
        sl.addSpacing(14)

        self.nav_btns = []
        for i, name in enumerate(self.NAV):
            b = QtWidgets.QPushButton(name)
            b.setObjectName("NavBtn")
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, idx=i: self.goto(idx))
            sl.addWidget(b)
            self.nav_btns.append(b)
        sl.addStretch(1)
        update_button = QtWidgets.QPushButton("检查更新")
        update_button.setObjectName("NavBtn")
        update_button.clicked.connect(lambda: self.check_for_update())
        sl.addWidget(update_button)
        self.lab_nav_status = QtWidgets.QLabel()
        self.lab_nav_status.setObjectName("Hint")
        sl.addWidget(self.lab_nav_status)
        root.addWidget(sidebar)

        # 页面栈
        self.stack = QtWidgets.QStackedWidget()
        self.page_activation = ActivationPage(self)
        self.page_event = EventPage(self)
        self.page_login = LoginPage(self)
        self.page_target = TargetPage(self)
        self.page_monitor = MonitorPage(self)
        for p in (self.page_activation, self.page_event, self.page_login,
                  self.page_target, self.page_monitor):
            self.stack.addWidget(p)
        root.addWidget(self.stack, 1)

        self.goto(0)
        self.update_nav()

    # ---------- 图标/托盘 ----------

    def _make_icon(self):
        pm = QtGui.QPixmap(64, 64)
        pm.fill(QtCore.Qt.GlobalColor.transparent)
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        grad = QtGui.QLinearGradient(0, 0, 64, 64)
        grad.setColorAt(0, QtGui.QColor(BRAND_A))
        grad.setColorAt(1, QtGui.QColor(BRAND_B))
        p.setBrush(QtGui.QBrush(grad))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.drawRoundedRect(2, 2, 60, 60, 14, 14)
        p.setPen(QtGui.QPen(QtGui.QColor("white")))
        f = QtGui.QFont()
        f.setBold(True)
        f.setPixelSize(32)
        p.setFont(f)
        p.drawText(pm.rect(), QtCore.Qt.AlignmentFlag.AlignCenter, "抢")
        p.end()
        return QtGui.QIcon(pm)

    def _setup_tray(self, icon):
        self.tray = QtWidgets.QSystemTrayIcon(icon, self)
        self.tray.setToolTip(APP_NAME)
        menu = QtWidgets.QMenu()
        act_show = menu.addAction("显示主窗口")
        act_show.triggered.connect(self.show_up)
        act_quit = menu.addAction("退出")
        act_quit.triggered.connect(self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self.show_up()
            if reason == QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick
            else None
        )
        self.tray.show()

    def show_up(self):
        self.showNormal()
        self.raise_()

    def check_for_update(self, manual=True):
        if self.quitting:
            return
        self.update_check_manual = self.update_check_manual or manual
        if self.update_reply:
            return
        self._request_update(self.update_network)

    def _request_update(self, network):
        request = QtNetwork.QNetworkRequest(QtCore.QUrl(UPDATE_FEED_URL))
        request.setRawHeader(b"Accept", b"application/vnd.github+json")
        request.setRawHeader(b"User-Agent", f"WeverseGrabber/{APP_VERSION}".encode("ascii"))
        request.setTransferTimeout(8000)
        request.setAttribute(
            QtNetwork.QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QtNetwork.QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        self.update_reply = network.get(request)
        self.update_reply.finished.connect(self.show_update_result)

    @QtCore.Slot()
    def show_update_result(self):
        reply = self.update_reply
        network = reply.manager()
        status = reply.attribute(QtNetwork.QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        failed = reply.error() != QtNetwork.QNetworkReply.NetworkError.NoError or status != 200
        if failed and not self.quitting and network == self.update_network and status != 404:
            reply.deleteLater()
            self._request_update(self.update_direct_network)
            return

        manual = self.update_check_manual
        self.update_reply = None
        self.update_check_manual = False
        try:
            if self.quitting:
                return
            if failed:
                detail = f"HTTP {status}" if status is not None else reply.errorString()
                raise ValueError(f"暂时无法获取发行信息。请检查网络后重试。\n{detail}")
            update = available_update(json.loads(bytes(reply.readAll())), sys.platform)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            if manual:
                message = str(exc) if type(exc) is ValueError else "收到的版本信息无效，请稍后重试。"
                QtWidgets.QMessageBox.warning(self, "检查更新", message)
            return
        finally:
            reply.deleteLater()

        if not update:
            if manual:
                QtWidgets.QMessageBox.information(self, "检查更新", f"当前已是最新版本 v{APP_VERSION}。")
            return

        dialog = QtWidgets.QMessageBox(self)
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("发现新版")
        dialog.setIcon(QtWidgets.QMessageBox.Icon.Information)
        dialog.setText(f"v{update.version} 已发布，你正在使用 v{APP_VERSION}。")
        dialog.setInformativeText("选择保存位置后，应用会下载适合你系统的安装包。")
        download = dialog.addButton("下载最新版", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        dialog.addButton("稍后", QtWidgets.QMessageBox.ButtonRole.RejectRole)

        def download_clicked():
            if dialog.clickedButton() == download:
                QtCore.QTimer.singleShot(0, lambda: self.download_update(update))

        dialog.finished.connect(download_clicked)
        dialog.open()

    def download_update(self, update):
        if self.quitting:
            return
        if self.update_download:
            self.update_download.show()
            return

        directory = QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.DownloadLocation
        )
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "保存新版安装包", os.path.join(directory, update.filename)
        )
        if not path:
            return
        suffix = os.path.splitext(update.filename)[1]
        if not path.lower().endswith(suffix.lower()):
            QtWidgets.QMessageBox.warning(self, "下载最新版", f"文件名需要以 {suffix} 结尾。")
            return
        # GitHub 的版本接口和文件 CDN 可能经由不同的网络路径。
        self._download_update_file(update, path, self.update_network, self.update_direct_network)

    def _download_update_file(self, update, path, network, fallback=None):
        output = QtCore.QSaveFile(path)
        if not output.open(QtCore.QIODevice.OpenModeFlag.WriteOnly):
            QtWidgets.QMessageBox.warning(self, "下载最新版", output.errorString())
            return

        progress = QtWidgets.QProgressDialog("正在下载新版安装包…", "取消", 0, 100, self)
        progress.setWindowTitle("下载最新版")
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setValue(0)
        self.update_download = progress

        written = 0
        write_error = ""
        reply = None
        status_attr = QtNetwork.QNetworkRequest.Attribute.HttpStatusCodeAttribute

        def write_chunk(current):
            nonlocal written, write_error
            if write_error or progress.wasCanceled() or current.attribute(status_attr) != 200:
                return
            data = current.readAll()
            if data.size() > update.size - written:
                write_error = "收到的文件大小与发布信息不符。"
            elif output.write(data) != data.size():
                write_error = output.errorString()
            else:
                written += data.size()
            if write_error and current.isRunning():
                current.abort()

        def finish(current, remaining_redirects):
            status = current.attribute(status_attr)
            success = current.error() == QtNetwork.QNetworkReply.NetworkError.NoError
            canceled = progress.wasCanceled() or self.quitting
            if not canceled and success and status in (301, 302, 303, 307, 308):
                target = current.attribute(QtNetwork.QNetworkRequest.Attribute.RedirectionTargetAttribute)
                if target is not None and remaining_redirects:
                    target = current.url().resolved(target)
                    host = target.host().lower()
                    if target.scheme() == "https" and not target.userInfo() and (
                        host == "github.com" or host.endswith(".githubusercontent.com")
                    ):
                        current.deleteLater()
                        request_file(target, remaining_redirects - 1)
                        return
            if not canceled and success:
                write_chunk(current)
            retry = not canceled and not write_error and (not success or status != 200) and fallback
            if canceled:
                output.cancelWriting()
                message = None
            elif write_error or not success or status != 200:
                output.cancelWriting()
                message = write_error or "下载失败，请检查网络后重试。"
            elif written != update.size:
                output.cancelWriting()
                message = "安装包下载不完整，请重试。"
            elif not output.commit():
                message = output.errorString()
            else:
                message = ""

            self.update_download = None
            progress.hide()
            progress.deleteLater()
            current.deleteLater()
            if retry:
                self._download_update_file(update, path, fallback)
                return
            if message:
                QtWidgets.QMessageBox.warning(self, "下载最新版", message)
            elif message == "":
                QtWidgets.QMessageBox.information(
                    self, "下载完成", f"已保存至：\n{path}\n\n退出当前版本后，可打开文件安装。"
                )

        def request_file(url, remaining_redirects):
            nonlocal reply
            request = QtNetwork.QNetworkRequest(url)
            request.setTransferTimeout(20000)
            request.setRawHeader(b"User-Agent", f"WeverseGrabber/{APP_VERSION}".encode("ascii"))
            request.setAttribute(QtNetwork.QNetworkRequest.Attribute.Http2AllowedAttribute, False)
            request.setAttribute(
                QtNetwork.QNetworkRequest.Attribute.RedirectPolicyAttribute,
                QtNetwork.QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
            )
            current = reply = network.get(request)
            current.readyRead.connect(lambda: write_chunk(current))
            current.downloadProgress.connect(
                lambda received, _: progress.setValue(min(100, received * 100 // update.size))
                if current.attribute(status_attr) == 200 else None
            )
            current.finished.connect(lambda: finish(current, remaining_redirects))

        progress.canceled.connect(lambda: reply.abort() if reply and reply.isRunning() else None)
        progress.show()
        request_file(QtCore.QUrl(update.url), 5)

    def _keepalive_tick(self):
        """登录态保活：access token 丢失或剩 48h 内时自动续期（静默，失败不打扰）"""
        if not self.api.refresh_token:
            return
        hours = self.api.access_token_stale_hours()
        need = (hours is None) or (hours < 48)
        if need:
            if self.api.refresh_tokens():
                # 成功续期：若登录页可刷新显示则刷新一下
                if self.login_valid:
                    ok, info = self.api.test_login()
                    if ok:
                        self.page_login._mark_ok(info)
                        try:
                            self.mlog(f"🔄 登录态已自动续期（下次检查约1小时后）")
                        except Exception:
                            pass
            # 失败则等下一小时再试，不打扰用户

    def quit_app(self):
        self.quitting = True
        self.keepalive_timer.stop()
        if self.worker:
            self.stop_monitor()
        else:
            QtWidgets.QApplication.quit()

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            event.ignore()
            self.hide()
            self.tray.showMessage(
                APP_NAME, "监控仍在运行，已最小化到系统托盘\n双击托盘图标恢复",
                QtWidgets.QSystemTrayIcon.MessageIcon.Information, 4000,
            )
        else:
            event.accept()

    # ---------- 导航 ----------

    def goto(self, idx):
        for i, b in enumerate(self.nav_btns):
            b.setChecked(i == idx)
        self.stack.setCurrentIndex(idx)

    def update_nav(self):
        done = [
            self.cfg["activated"],
            bool(self.cfg.get("venue_id") and self.cfg.get("booth_id")),
            self.login_valid,
            bool(active_targets(self.cfg)),
            False,
        ]
        for i, b in enumerate(self.nav_btns):
            base = self.NAV[i]
            b.setText(f"{base} ✓" if done[i] else base)
        flags = "  ".join("●" if d else "○" for d in done[:4])
        self.lab_nav_status.setText(f"步骤进度 {flags}")

    def mlog(self, msg):
        self.page_monitor.logbox.appendPlainText(f"[{now_str()}] {msg}")
        self.page_monitor.logbox.ensureCursorVisible()

    def monitor_page_refresh_targets(self):
        self.page_monitor.refresh_targets_table()

    # ---------- 监控控制 ----------

    def toggle_monitor(self):
        if self.worker:
            self.stop_monitor()
        else:
            self.start_monitor()

    def start_monitor(self):
        if self.worker or self.quitting:
            return
        # 校验
        if not (self.cfg.get("venue_id") and self.cfg.get("booth_id")):
            QtWidgets.QMessageBox.warning(
                self, "请先配置活动", "请先在「② 活动配置」解析活动链接"
            )
            self.goto(1)
            return
        targets = active_targets(self.cfg)
        if not targets:
            QtWidgets.QMessageBox.warning(
                self, "请先添加目标", "请先在「④ 目标配置」添加要抢的日期和时段"
            )
            self.goto(3)
            return

        auto = self.cfg.get("auto_reserve", True) and self.cfg["activated"]
        if auto and self.page_login.ed_cookie.toPlainText().strip():
            QtWidgets.QMessageBox.warning(
                self, "请先验证账号", "登录页还有未验证的 Cookie，请测试登录或清空输入框。"
            )
            self.goto(2)
            return
        if self.cfg.get("auto_reserve", True) and not self.cfg["activated"]:
            QtWidgets.QMessageBox.warning(
                self, "未激活", "当前为试用模式，只能监控提醒，不会自动下单。\n"
                "如需自动下单请在「① 激活」页输入激活码。"
            )
        if auto and not self.login_valid:
            # 现场验证一次登录态
            ok, info = self.api.test_login()
            if not ok and self.api.refresh_tokens():
                ok, info = self.api.test_login()
            if ok:
                self.page_login._mark_ok(info)
            else:
                QtWidgets.QMessageBox.warning(
                    self, "登录态无效",
                    "自动下单需要有效登录态，请先在「③ 登录账号」更新 Cookie",
                )
                self.goto(2)
                return

        email = self.page_login.save_notice_email() if auto else ""
        self.cfg["interval"] = self.page_monitor.slider.value()
        save_config(self.cfg)

        self.worker = MonitorWorker(
            self.api, self.cfg["venue_id"], self.cfg["booth_id"], targets,
            self.cfg["interval"], auto,
            self.cfg.get("strategy", "stop_first") == "stop_first"
            or self.cfg.get("license_type") == "single",
            email=email,
            license_key=self.cfg.get("license_key", ""),
            license_type=self.cfg.get("license_type", ""),
        )
        self.monitor_outcome = None
        self._start_worker()

        pm = self.page_monitor
        pm.rounds = 0
        pm.start_time = time.time()
        pm.timer.start(1000)
        pm.set_big("🟢 监控中", "第 0 轮")
        pm.btn_toggle.setText("⏹ 停止监控")
        self.mlog(
            f"开始监控 {len(targets)} 个目标，间隔 {self.cfg['interval']} 秒，"
            f"自动下单 {'开' if auto else '关（试用模式）'}"
        )
        self.update_nav()

    def _start_worker(self):
        self.worker.log.connect(self.mlog)
        self.worker.license_failed.connect(self.on_license_failed)
        self.worker.states.connect(self.page_monitor.apply_states)
        self.worker.found.connect(self.on_found)
        self.worker.reserved.connect(self.on_reserved)
        self.worker.reserve_failed.connect(self.on_reserve_failed)
        self.worker.round_done.connect(
            lambda n: setattr(self.page_monitor, "rounds", n)
        )
        self.worker.uncertain.connect(self.on_uncertain)
        self.worker.preflight_failed.connect(self.on_preflight_failed)
        self.worker.finished.connect(self.on_worker_finished)
        for button in self.nav_btns[:-1]:
            button.setEnabled(False)
        self.page_monitor.btn_refresh_now.setEnabled(False)
        self.worker.start()

    def stop_monitor(self):
        if not self.worker or self.worker.cancelled.is_set():
            return
        self.worker.stop()
        pm = self.page_monitor
        pm.timer.stop()
        pm.btn_toggle.setEnabled(False)
        pm.set_big("⏳ 正在停止", "等待当前网络请求结束")

    @QtCore.Slot()
    def on_worker_finished(self):
        worker = self.worker
        self.worker = None
        worker.deleteLater()
        pm = self.page_monitor
        pm.timer.stop()
        pm.btn_toggle.setText("▶ 开始监控")
        pm.btn_toggle.setEnabled(True)
        pm.btn_refresh_now.setEnabled(True)
        for button in self.nav_btns[:-1]:
            button.setEnabled(True)

        if self.monitor_outcome:
            pm.set_big(*self.monitor_outcome)
        elif worker.cancelled.is_set():
            pm.set_big("⏸ 已停止", "点击「开始监控」继续")
            self.mlog("监控已停止")
        elif worker.one_shot:
            pm.set_big("检查完成", "请查看目标状态和日志")
        else:
            pm.set_big("🎉 监控完成", "所有目标已处理")
        if self.quitting:
            QtWidgets.QApplication.quit()

    def manual_round(self):
        if self.worker or self.quitting:
            return
        targets = active_targets(self.cfg)
        if not targets:
            QtWidgets.QMessageBox.warning(self, "提示", "请先添加目标")
            return
        self.monitor_outcome = None
        self.mlog("手动检查一轮…")
        self.page_monitor.set_big("正在检查", "正在查询所选时段")
        self.page_monitor.btn_toggle.setText("⏹ 停止检查")
        self.worker = MonitorWorker(
            self.api, self.cfg["venue_id"], self.cfg["booth_id"], targets,
            self.cfg["interval"], False, True, one_shot=True,
        )
        self._start_worker()

    def on_uncertain(self, detail):
        msg = "请先在 Weverse「我的记录」确认预约结果，再重新开始监控。"
        self.monitor_outcome = ("⚠️ 预约结果待确认", msg)
        self.mlog(f"⚠️ {detail}。{msg}")
        self.tray.showMessage("预约结果待确认", msg,
                              QtWidgets.QSystemTrayIcon.MessageIcon.Warning, 10000)

    # ---------- 事件回调 ----------

    def on_license_failed(self, message):
        self.monitor_outcome = ("⚠️ 授权未通过", message)
        self.mlog(message)
        self.tray.showMessage("授权未通过", message, QtWidgets.QSystemTrayIcon.MessageIcon.Warning, 10000)

    def on_found(self, t):
        msg = f"发现空位：{t['date']} {t['time']}"
        self.mlog(f"🟢 {msg}")
        if not (self.worker and self.worker.auto_reserve):
            threading.Thread(target=play_alert, daemon=True).start()
            self.tray.showMessage("发现空位！", msg + "，快去手动抢！",
                                  QtWidgets.QSystemTrayIcon.MessageIcon.Warning, 5000)

    def on_reserved(self, t, rid):
        msg = f"{t['date']} {t['time']} 抢到了！预约号: {rid}"
        self.mlog(f"🎉🎉🎉 {msg}")
        threading.Thread(target=play_alert, args=(5,), daemon=True).start()
        self.tray.showMessage("🎉 抢号成功", msg,
                              QtWidgets.QSystemTrayIcon.MessageIcon.Information, 10000)
        pm = self.page_monitor
        if self.worker and (self.worker.stop_on_first or self.worker.cancelled.is_set()):
            self.monitor_outcome = ("🎉 抢号成功", msg)

        # 一次性版：抢成功一次后授权用完
        extra = ""
        if self.cfg.get("license_type") == "single":
            if AUTH_KIND == "legacy" and self.cfg.get("license_key"):
                used_keys = self.cfg.setdefault("used_single_keys", [])
                if self.cfg["license_key"] not in used_keys:
                    used_keys.append(self.cfg["license_key"])
            self.cfg["activated"] = False
            self.cfg["license_key"] = ""
            extra = ("\n\nⓘ 本次为一次性授权，已随本次抢成功消耗完毕。\n"
                     "如之后还需自动下单，请联系卖家获取新激活码。")
            self.mlog("ⓘ 一次性授权已消耗（抢成功一次），如需继续请联系卖家")

        # 从目标列表移除已抢到的
        self.cfg["targets"] = [
            x for x in self.cfg["targets"]
            if not (booth_scope(x) == booth_scope(t) and x["queue_id"] == t["queue_id"]
                    and x["group_id"] == t["group_id"])
        ]
        save_config(self.cfg)
        self.page_activation.refresh()
        pm.refresh_lic_label()
        self.update_nav()

        pm.refresh_targets_table()
        if self.monitor_outcome and not self.quitting:
            dialog = QtWidgets.QMessageBox(self)
            dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.setIcon(QtWidgets.QMessageBox.Icon.Information)
            dialog.setWindowTitle("抢号成功")
            dialog.setText(f"已预约：{t['date']} {t['time']}\n预约号：{rid}")
            dialog.setInformativeText("请前往 Weverse「我的记录」确认预约详情。" + extra)
            dialog.open()

    def on_reserve_failed(self, t, err):
        self.mlog(f"❌ 下单失败 {t['date']} {t['time']}: {err}")
        self.tray.showMessage("下单失败", f"{t['date']} {t['time']}\n{err[:80]}",
                              QtWidgets.QSystemTrayIcon.MessageIcon.Warning, 5000)

    def on_preflight_failed(self, message):
        self.monitor_outcome = ("无法开始自动预约", message)
        self.mlog(message)


# ============================================================
# 入口
# ============================================================

def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(QSS)
    app.setApplicationName(APP_NAME)

    if PACKAGE_CHECK_DIR:
        from package_check import verify_package
        verify_package(os.path.join(data_dir(), "license-usage.sqlite3"))
        verify_config_isolation()
        window = MainWindow()
        window.show()
        if not window.isVisible():
            raise RuntimeError("应用主窗口未打开")
        QtCore.QTimer.singleShot(300, app.quit)
        sys.exit(app.exec())

    cfg = load_config()
    smoke = "--smoke" in sys.argv
    if not cfg.get("disclaimer_accepted") and not smoke:
        dlg = DisclaimerDialog()
        dlg.btn_agree.clicked.connect(dlg.accept)
        dlg.btn_refuse.clicked.connect(dlg.reject)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            sys.exit(0)
        cfg["disclaimer_accepted"] = True
        save_config(cfg)

    win = MainWindow()
    win.show()
    if not smoke:
        QtCore.QTimer.singleShot(1500, lambda: win.check_for_update(manual=False))

    if smoke:
        # 冒烟测试：逐页截图后自动退出
        def shoot():
            for i in range(5):
                win.goto(i)
                QtWidgets.QApplication.processEvents()
                QtCore.QThread.msleep(150)
                pm = win.grab()
                out = os.path.join(app_dir(), f"smoke_page{i}.png")
                pm.save(out)
                print(f"[smoke] saved {out}")
            app.quit()
        QtCore.QTimer.singleShot(2500, shoot)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
