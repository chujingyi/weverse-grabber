"""
Weverse 预约 API 客户端（纯逻辑，无 UI 依赖）

封装已验证的全流程：
  - 解析活动链接（短链自动跳转）
  - 获取展位列表 / 日期队列 / 时段余量
  - 登录验证 / Token 自动刷新（refresh token 轮换保存）
  - 下单预约
"""
import os
import re
import json
import base64
import tempfile
import threading
import uuid
import requests
from datetime import datetime, timezone, timedelta

BASE_API = "https://waiting-api.weverse.io"
TOKEN_REFRESH_URL = "https://queues.weverse.io/account-api/v1/token/refresh"

KST = timezone(timedelta(hours=9))  # 首尔时间（活动所在地）

COMMON_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "ko-KR,ko;q=0.9",
    "user-agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
    ),
    "referer": "https://queues.weverse.io/",
    "origin": "https://queues.weverse.io",
    "x-wev-service-id": "biz-queues-web",
}


class ApiError(Exception):
    """带状态码的 API 异常"""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


_SESSION = None
_SESSION_LOCK = threading.Lock()


def _session():
    """复用一个带连接池的 Session：保留 TLS 长连接，单次请求约 500ms -> 约 120ms。"""
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                session = requests.Session()
                adapter = requests.adapters.HTTPAdapter(
                    pool_connections=4, pool_maxsize=16, max_retries=0
                )
                session.mount("https://", adapter)
                session.mount("http://", adapter)
                _SESSION = session
    return _SESSION


def _safe_request(method, url, **kwargs):
    """只有只读请求允许在连接失败时重试，所有请求都校验证书。"""
    if method != "GET":
        return _session().request(method, url, timeout=(4, 8), allow_redirects=False, **kwargs)

    try:
        return _session().request(method, url, timeout=(4, 8), **kwargs)
    except requests.exceptions.SSLError:
        raise
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        return _session().request(method, url, timeout=(4, 8), **kwargs)


class WeverseAPI:
    def __init__(self, token_cache_path=None):
        self._tokens = (None, None)
        self.session_id = uuid.uuid4().hex
        self._refresh_lock = threading.Lock()
        self.token_cache_path = token_cache_path
        self._load_tokens()

    # ================= Token 管理 =================

    @property
    def access_token(self):
        return self._tokens[0]

    @property
    def refresh_token(self):
        return self._tokens[1]

    def _load_tokens(self):
        if self.token_cache_path and os.path.exists(self.token_cache_path):
            try:
                with open(self.token_cache_path, encoding="utf-8") as f:
                    d = json.load(f)
                self._tokens = (d.get("accessToken"), d.get("refreshToken"))
                self.session_id = d.get("sessionId") or self.session_id
                if not d.get("sessionId") and any(self._tokens):
                    self._save_tokens(self._tokens, self.session_id)
            except (OSError, ValueError, AttributeError):
                pass

    def _save_tokens(self, tokens, session_id):
        if not self.token_cache_path:
            return
        directory = os.path.dirname(os.path.abspath(self.token_cache_path))
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as f:
                tmp = f.name
                json.dump(
                    {"accessToken": tokens[0], "refreshToken": tokens[1], "sessionId": session_id},
                    f,
                )
            os.replace(tmp, self.token_cache_path)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)

    def set_cookie_string(self, cookie_str):
        """验证完整 Cookie，再整体替换现有登录凭证。"""
        cookie = {}
        for part in cookie_str.split(";"):
            name, _, value = part.partition("=")
            cookie[name.strip()] = value.strip()
        tokens = cookie.get("we2_access_token"), cookie.get("we2_refresh_token")
        if not all(tokens):
            return False, "Cookie 不完整，请重新复制完整的一行。"
        with self._refresh_lock:
            candidate = WeverseAPI()
            candidate._tokens = tokens
            ok, info = candidate.test_login()
            if not ok and candidate.refresh_tokens():
                ok, info = candidate.test_login()
            if not ok:
                return False, info
            session_id = self.session_id if tokens == self._tokens else candidate.session_id
            try:
                self._save_tokens(candidate._tokens, session_id)
            except OSError:
                return False, "无法保存登录凭证，请检查本机数据目录。"
            self._tokens = candidate._tokens
            self.session_id = session_id
            return True, info

    def refresh_tokens(self):
        """用 refresh_token 刷新（会轮换，成功后自动保存新 token）"""
        previous = self._tokens
        with self._refresh_lock:
            if previous != self._tokens:
                return bool(self.access_token)
            return self._refresh_tokens()

    def _refresh_tokens(self):
        if not self.refresh_token:
            return False
        try:
            resp = _safe_request(
                "POST",
                TOKEN_REFRESH_URL,
                json={"refreshToken": self.refresh_token},
                headers={
                    "content-type": "application/json",
                    "user-agent": COMMON_HEADERS["user-agent"],
                    "origin": "https://queues.weverse.io",
                    "referer": "https://queues.weverse.io/",
                },
            )
            if resp.status_code != 200:
                return False
            data = resp.json()
            access = data.get("accessToken")
            refresh = data.get("refreshToken")
            if not access or not refresh:
                return False
            self._tokens = (access, refresh)
            try:
                self._save_tokens(self._tokens, self.session_id)
            except OSError:
                # 平台已轮换凭证，即使本地写入失败也保留本次登录。
                pass
            return True
        except (ValueError, AttributeError, requests.RequestException):
            return False

    def _jwt_expiry(self, token):
        if not token:
            return None
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            d = json.loads(base64.urlsafe_b64decode(payload))
            return datetime.fromtimestamp(d["exp"])
        except Exception:
            return None

    def token_expiry(self):
        """解码 JWT 返回 access_token 过期时间（本地时间 datetime），失败返回 None"""
        return self._jwt_expiry(self.access_token)

    def refresh_token_expiry(self):
        """refresh token（底层登录凭证，约90天）的过期时间"""
        return self._jwt_expiry(self.refresh_token)

    def access_token_stale_hours(self):
        """access token 距过期还剩多少小时；解析失败返回 None"""
        exp = self.token_expiry()
        if not exp:
            return None
        return (exp - datetime.now()).total_seconds() / 3600

    def _auth_headers(self):
        """带认证的请求头（monitor 无需认证，下单/登录需要）"""
        headers = dict(COMMON_HEADERS)
        headers["content-type"] = "application/json"
        access_token, refresh_token = self._tokens
        if access_token:
            headers["cookie"] = (
                f"we2_access_token={access_token}; "
                f"we2_refresh_token={refresh_token or ''}; we2_service_lang=ko"
            )
            headers["authorization"] = f"Bearer {access_token}"
        return headers

    # ================= 登录 =================

    def test_login(self):
        """验证登录态。返回 (是否成功, 用户信息dict或错误消息)"""
        try:
            resp = _safe_request(
                "GET", f"{BASE_API}/api/v2/user/me", headers=self._auth_headers()
            )
            if resp.status_code == 200:
                info = resp.json()
                if isinstance(info, dict) and info:
                    return True, info
                return False, "登录验证未返回账号信息。"
            return False, f"登录验证失败 [{resp.status_code}] {resp.text[:120]}"
        except Exception as e:
            return False, f"网络异常: {e}"

    # ================= 活动解析 =================

    def parse_event_link(self, url):
        """
        解析活动链接 → (venue_id, booth_id 或 None)
        支持：go.weverse.io 短链（自动跳转解析）、booth-list、booth-detail 完整链接
        """
        url = (url or "").strip()
        if not url:
            raise ApiError("链接为空")
        if not url.startswith("http"):
            url = "https://" + url
        # 短链 → 跟随跳转拿最终地址
        if "go.weverse.io" in url:
            try:
                resp = _safe_request(
                    "GET", url, headers={"user-agent": COMMON_HEADERS["user-agent"]}
                )
                url = resp.url
            except Exception:
                raise ApiError(
                    "短链暂时无法解析，请先在浏览器打开该链接，"
                    "再把浏览器地址栏的完整链接粘贴进来"
                )
        m = re.search(r"venue-id=(\d+)", url)
        if not m:
            raise ApiError("链接中未找到 venue-id，请粘贴完整的 Weverse 排队链接")
        venue_id = int(m.group(1))
        m2 = re.search(r"booth-detail/(?:timed|fifo)/(\d+)", url)
        booth_id = int(m2.group(1)) if m2 else None
        return venue_id, booth_id

    # ================= 展位/日期/时段 =================

    def get_booth_list(self, venue_id):
        """
        获取场馆下所有展位。
        返回 list[{boothId, name, reserveType, availabilityStatus, ...}]
        """
        resp = _safe_request(
            "GET",
            f"{BASE_API}/api/v3/venues/{venue_id}/booth-queues",
            params={"language": "zh_cn"},
            headers=dict(COMMON_HEADERS),
        )
        if resp.status_code != 200:
            raise ApiError(f"获取展位列表失败 [{resp.status_code}]", resp.status_code)
        return resp.json().get("contents", [])

    def get_timed_queues(self, venue_id, booth_id):
        """
        获取 TIMED 展位的日期队列。
        返回 dict{boothName, description, locationDescription, queues:[{id, queuingDate, ...}]}
        """
        resp = _safe_request(
            "GET",
            f"{BASE_API}/api/v1/venues/{venue_id}/timed-booths/{booth_id}/queues",
            params={"language": "zh_cn"},
            headers=dict(COMMON_HEADERS),
        )
        if resp.status_code != 200:
            raise ApiError(f"获取日期列表失败 [{resp.status_code}]", resp.status_code)
        return resp.json()

    def get_groups(self, venue_id, booth_id, queue_id):
        """
        获取某日期的时段详情。
        返回 list[{id, name(如"15:00"), reservable(bool), ...}]
        """
        resp = _safe_request(
            "GET",
            f"{BASE_API}/api/v2/venues/{venue_id}/timed-booths/{booth_id}/queues/{queue_id}/groups",
            headers=dict(COMMON_HEADERS),
        )
        if resp.status_code != 200:
            raise ApiError(f"获取时段失败 [{resp.status_code}]", resp.status_code)
        return resp.json().get("groups", [])

    # ================= 同意书（预约前置条件） =================

    def get_agreements(self, venue_id, booth_id):
        """获取该展位要求的同意书列表，返回 (list, 错误信息)。
        每项形如 {id, required, title, agreed}"""
        try:
            resp = _safe_request(
                "GET",
                f"{BASE_API}/api/v1/venues/{venue_id}/booths/{booth_id}/agreements",
                params={"language": "zh_cn"},
                headers=self._auth_headers(),
            )
            if resp.status_code != 200:
                return [], f"HTTP {resp.status_code}"
            data = resp.json()
            items = data if isinstance(data, list) else data.get("agreements", [])
            return items or [], ""
        except Exception as e:
            return [], f"网络异常: {e}"

    def consent_agreements(self, venue_id, booth_id, agreement_ids):
        """记录同意（等同于在页面上勾选必选同意书）。返回 (成功?, 说明)"""
        ids = [int(x) for x in agreement_ids]
        if not ids:
            return True, "无需同意"
        try:
            resp = _safe_request(
                "POST",
                f"{BASE_API}/api/v1/venues/{venue_id}/booths/{booth_id}/agreements/consents",
                json={"agreementIds": ids},
                headers=self._auth_headers(),
            )
            if resp.status_code == 200:
                return True, f"已同意 {ids}"
            return False, f"[{resp.status_code}] {resp.text[:120]}"
        except Exception as e:
            return False, f"网络异常: {e}"

    def ensure_agreements(self, venue_id, booth_id):
        """补齐所有必选且未同意的同意书。返回 (是否齐备, 说明)"""
        items, err = self.get_agreements(venue_id, booth_id)
        if err:
            return False, f"读取同意书失败：{err}"
        missing = [a.get("id") for a in items if a.get("required") and not a.get("agreed")]
        if not missing:
            return True, "同意书已齐备"
        ok, note = self.consent_agreements(venue_id, booth_id, missing)
        if not ok:
            return False, f"自动同意失败：{note}"
        items2, err2 = self.get_agreements(venue_id, booth_id)
        if not err2:
            still = [a.get("id") for a in items2 if a.get("required") and not a.get("agreed")]
            if still:
                return False, f"同意后复核仍未通过：{still}"
        return True, f"已自动勾选必选同意书 {missing}"

    # ================= 下单 =================

    def reserve(self, venue_id, booth_id, queue_id, group_id, email=None, applicants_count=1):
        """
        预约下单。返回 (成功bool, reservationId或错误消息, 状态码)
        applicants_count: 预约人数（1~活动上限 maxPersonsByTeam）
        """
        body = {
            "venueId": venue_id,
            "boothId": booth_id,
            "queueId": queue_id,
            "groupId": group_id,
            "applicantsCount": applicants_count,
            "language": "ko",
            "email": email if email else None,
        }
        try:
            resp = _safe_request(
                "POST",
                f"{BASE_API}/api/v1/reservation/email",
                json=body,
                headers=self._auth_headers(),
            )
            if resp.status_code == 200:
                data = resp.json()
                reservation_id = data.get("reservationId")
                if reservation_id:
                    return True, reservation_id, 200
                return False, "平台未返回预约号", None
            # 401 → 尝试刷新后让调用方重试
            return False, f"[{resp.status_code}] {resp.text[:200]}", resp.status_code
        except Exception as e:
            return False, f"网络异常: {e}", None
