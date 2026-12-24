# coding: utf-8
# -------------------------------------------------------------------
# AI助手管理器
# -------------------------------------------------------------------
# Author: csj <csj@bt.cn>
# -------------------------------------------------------------------
import ast
import fcntl
import os, datetime, json, random, re, shlex, shutil, sys, threading, tempfile, uuid
import time
import queue
import zipfile
import tarfile
from urllib.parse import quote

import yaml
import gevent

import public

# 尝试引入openai和numpy 如果没安装则执行命令安装

try:
    import openai
except ImportError:
    if sys.version_info >= (3, 8):
        public.ExecShell("btpip install openai")
    else:
        public.ExecShell("btpip install pydantic==2.5.3 openai==1.39.0")
    try:
        import openai
    except ImportError:
        raise ImportError("OpenAI library is required for this project.")

try:
    import PIL
except ImportError:
    public.ExecShell("btpip install Pillow")

panelPath = os.getenv('BT_PANEL')
if not panelPath: panelPath = '/www/server/panel'

plugin_path = '{}/mod/project/agent'.format(panelPath)

# 后台安装 bwrap
if not shutil.which("bwrap"):
    threading.Thread(target=lambda: (
            shutil.which("apt-get") and public.ExecShell("apt-get install -y bubblewrap", timeout=120) or
            shutil.which("yum") and (public.ExecShell("yum install -y epel-release", timeout=60),
                                     public.ExecShell("yum install -y bubblewrap", timeout=120)) or
            shutil.which("dnf") and public.ExecShell("dnf install -y bubblewrap", timeout=120) or
            shutil.which("zypper") and public.ExecShell("zypper install -y bubblewrap", timeout=120) or
            shutil.which("pacman") and public.ExecShell("pacman -S --noconfirm bubblewrap", timeout=120)
    ), daemon=True).start()

# 后台安装 Worker；安装失败不影响模块加载，使用时自动降级 HTTP。
_web_runtime_setup = os.path.join(
    plugin_path, "chat_client", "alpha_runtime", "setup_runtime.sh"
)
if os.path.isfile(_web_runtime_setup):
    threading.Thread(target=lambda: public.ExecShell(
        "/bin/sh {}".format(shlex.quote(_web_runtime_setup)), timeout=1800
    ), daemon=True).start()

from mod.project.agent.chat_client.tools import registry
from mod.project.agent.chat_client.tools.terminal import _CMD_MANAGER
from mod.project.agent.chat_client.skills import skill_manager
from mod.project.agent.chat_client.agent import Agent
from mod.project.agent.chat_client.simple_agent import SimpleAgent
from mod.project.agent.chat_client.single_agent import SingleAgent
from mod.project.agent.chat_client.context_compactor import ContextCompactor
from mod.project.agent.chat_client.memory import MemoryManager, SessionMeta
from mod.project.agent.chat_client.plan_mode import PlanMode
from mod.project.agent.chat_client.stream_manager import get_stream_manager
from mod.project.agent.chat_client.stream_pacing import AdaptiveCharacterBucket
from mod.project.agent.chat_client.alpha_runtime.config import (
    filter_coding_harness_tools,
    resolve_coding_harness_config,
)
from mod.project.agent.chat_client.skills import (
    sanitize_skill_name as _skill_sanitize_name,
    has_top_level_dir as _skill_has_top_level,
    extract_zip_safe as _skill_extract_zip,
    extract_tar_safe as _skill_extract_tar,
)

import requests
import logging


def _wait_for_chat_run_lock(run_lock, stream_manager, session_key, timeout=3.0):
    """短暂等待旧流退出并取得跨进程锁，不阻塞 gevent 调度。"""
    deadline = time.monotonic() + timeout
    while True:
        active = stream_manager.get(session_key)
        if not active or active.status != 'running':
            try:
                fcntl.flock(run_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        gevent.sleep(min(0.05, remaining))

# suppress verbose logging from libraries
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)


def _parse_string_list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            try:
                value = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                return []
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


# ==================== 运行环境切换 ====================
# prod: 走宝塔官方网关
# test: 直连内网bt_agent服务
# 切换环境只需改下面这一行
BT_AGENT_ENV = "prod"

# 此文件加密处理
_ENV_PRESETS = {
    "prod": ("https://www.bt.cn", "/plugin_api/chat"),
    "test": ("http://192.168.66.189:61218", ""),
}

# 兜底fallback到prod
_BASE_URL, _API_PREFIX = _ENV_PRESETS.get(BT_AGENT_ENV, _ENV_PRESETS["prod"])
API_USAGE_URL = f"{_BASE_URL}{_API_PREFIX}/api/usage"
API_BASE_URL = f"{_BASE_URL}{_API_PREFIX}/openai/v1"
API_EMBEDDING_BASE_URL = f"{_BASE_URL}{_API_PREFIX}/openai/embedding/v1"
API_V2_BASE_URL = f"{_BASE_URL}{_API_PREFIX}/openai/v2"
API_USAGE_RECORDS_URL = f"{_BASE_URL}{_API_PREFIX}/api/usage-records"


class Team:
    """
    面板侧的团队接口封装：参数校验、本地节流、请求转发与响应整形。

    与 main 解耦——只依赖本次请求的鉴权头，参数解析这类没有实例状态的都做成
    staticmethod/classmethod，main 那边只剩一行委托。

    **不保存团队密钥**：密钥是加入凭证，只在 `join` 那一步用一次就丢；消费主体由
    服务端按 uid 的当前归属判定，客户端不参与。
    """

    URL = f"{_BASE_URL}{_API_PREFIX}/api/team"
    # 团队密钥前缀：本地据此挡掉明显非法值，省一个来回；服务端仍会再校验一次
    KEY_PREFIX = "bt-team-"
    # 服务端 acceptance 的上限，本地对齐以免白跑一趟；改服务端要同步这里
    MAX_KEY_LENGTH = 128
    # 团队名长度上限，与服务端 teams.name 的 VARCHAR(32) 对齐；改服务端要同步这里
    MAX_NAME_LENGTH = 32
    # 密钥名/团队名允许的字符：Unicode 字母（含中文）、数字、空格与 - _ . ( )
    NAME_RULE = re.compile(r'^[\w \-.()（）]+$')

    # 接口节流：窗口 THROTTLE_WINDOW 秒内最多 THROTTLE_LIMITS 次，超了本地挡下不发请求。
    # 表里没登记的接口一律不限。
    THROTTLE_WINDOW = 60
    THROTTLE_LIMITS = {
        # 用量明细前端要翻页/改筛选，给得宽松；导出是同一次调用带的参数，共用这一道
        'usage_records': 60,
    }
    # 节流状态挂类上：Team 每个请求都新建，实例态留不住；面板是单进程协程池，内存态
    # 就等于全局，重启清零正好。锁用真锁——面板只 patch 了 socket/select，threading 没被协程化。
    _throttle_lock = threading.Lock()
    _throttle_hits = {}

    def __init__(self, default_headers):
        self.headers = default_headers or {}

    # ------------------------------------------------------------ 静态工具

    @staticmethod
    def _text(value):
        """参数取文本：None（JSON null）与非字符串值都归一，便于就地校验。"""
        return '' if value is None else str(value).strip()

    @staticmethod
    def _parse_date(value):
        """解析 YYYY-MM-DD；非法（含 13 月这类日历无效值）返回 None。"""
        try:
            return datetime.datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            return None

    @staticmethod
    def _scalar_ok(value):
        """参数只认标量：字符串或整数（bool 是 int 的子类，单独排除）。"""
        return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))

    @classmethod
    def _bad_type(cls, get, *names):
        """
        结构化参数的类型守卫：非法返回提示文案，全部合法返回空串。

        list/dict 经 str() 会变成 "['x']"、" {'k': 1}" 这类畸形文本，能混过长度与
        字符校验被当合法值发给服务端，所以取值前先显式挡掉。
        """
        for name in names:
            value = get.get(name)
            if value is not None and not cls._scalar_ok(value):
                return '参数 {} 格式错误'.format(name)
        return ''

    @classmethod
    def _throttle(cls, name):
        """
        接口节流：窗口内超限返回提示文案，放行返回空串（用法同 _bad_type）。

        要挡的是"连续快打"，状态留在进程内存即可，面板重启清零无妨。
        """
        limit = cls.THROTTLE_LIMITS.get(name)
        if not limit:
            return ''
        now = time.monotonic()
        with cls._throttle_lock:
            hits = [t for t in cls._throttle_hits.get(name, []) if now - t < cls.THROTTLE_WINDOW]
            cls._throttle_hits[name] = hits
            if len(hits) >= limit:
                return '请勿过快操作'
            hits.append(now)
        return ''

    @staticmethod
    def _to_int(text, minimum=0):
        """
        解析十进制整数参数：非法返回 None。

        位数上限是必须的：Python 3.11+ 对超长数字串的 int() 转换有上限，不挡会直接
        抛异常把接口打成 500。用 isdecimal 而非 isdigit——'²'.isdigit() 为真，
        但 int('²') 会抛。
        """
        if not text.isdecimal() or len(text) > 9:
            return None
        number = int(text)
        return number if number >= minimum else None

    @classmethod
    def _name_error(cls, name, label, max_length):
        """显示名校验：通过返回空串，否则返回可直接展示的提示文案。"""
        if not name:
            return '请填写{}'.format(label)
        if len(name) > max_length:
            return '{}最长 {} 个字符'.format(label, max_length)
        if not cls.NAME_RULE.match(name):
            return '{}含有非法字符，仅支持中英文、数字、空格与 - _ . ( )'.format(label)
        return ''

    @staticmethod
    def quota(team_data):
        """
        把服务端的团队归属归一成前端要的形状：**恒为对象**。

        没团队 / 功能未启用 / 查询异常一律 `state: 0`，前端只判 `state`，不必处理 null，
        也不必区分"没开功能"和"没团队"——两者的界面动作相同。
        """
        quota = {
            "state": 0,
            "role": None,
            "team_id": None,
            "team_name": None,
            "team_key_id": None,
            "common_packages": {"total_count": 0, "used_count": 0,
                                "remaining_count": 0, "packages": []},
        }
        if isinstance(team_data, dict):
            quota.update({
                "state": team_data.get("state") or 0,
                "role": team_data.get("role"),
                "team_id": team_data.get("team_id"),
                "team_name": team_data.get("team_name"),
                "team_key_id": team_data.get("team_key_id"),
                "common_packages": team_data.get("common_packages") or quota["common_packages"],
            })
        return quota

    # ------------------------------------------------------------ 团队接口

    def _call(self, path, method='POST', payload=None, raw_key=None):
        """
        调用一个团队接口，返回面板统一响应；任何失败只返回错误，不抛异常。

        鉴权靠面板自己的 uid，不再带团队密钥——消费主体由服务端按归属判定，
        `raw_key` 只有 `join` 用（密钥是加入凭证，用一次即弃）。
        """
        url = self.URL + path
        if 'bt.cn' in url:
            url = public.get_home_node(url)
        headers = dict(self.headers)
        headers['Content-Type'] = 'application/json'
        if raw_key is not None:
            headers['x-team-api-key'] = raw_key
        try:
            response = requests.request(method, url, json=payload, headers=headers, timeout=30)
            res = response.json()
        except Exception as e:
            return public.returnMsg(False, msg=f'团队接口调用异常: {str(e)}')

        if not isinstance(res, dict):
            # 网关/中间层回的不是 JSON 对象时不能 .get 崩掉，也不该冒充业务错误
            return public.returnMsg(False, msg='团队接口响应格式异常')
        if res.get('status'):
            result = public.return_data(True, data=res.get('data') or {})
            message = res.get('msg')
            if isinstance(message, str) and message:
                result['msg'] = message
            return result

        data = res.get('data')
        code = data.get('error') if isinstance(data, dict) else None
        message = res.get('msg') or code or res.get('detail')
        if not isinstance(message, str):
            message = ''
        return public.returnMsg(False, msg=message or '团队接口调用失败')

    def join(self, get):
        """
        接入团队：验证并建立归属。参数：team_api_key

        密钥只是**加入凭证**，服务端记下归属即可，本机不留——所以这里没有"已接入就得
        先退出"的本地闸门（那道闸门原本靠本地存没存密钥来判断，现在没得判）。
        直接切到另一个团队是服务端本来就支持的原子操作。
        """
        error = self._bad_type(get, 'team_api_key')
        if error:
            return public.returnMsg(False, msg=error)
        raw_key = self._text(get.get('team_api_key'))
        if not raw_key:
            return public.returnMsg(False, msg='请先填写团队密钥')
        if not raw_key.startswith(self.KEY_PREFIX):
            return public.returnMsg(False, msg=f'团队密钥应以 {self.KEY_PREFIX} 开头，请确认是否复制完整')
        if len(raw_key) > self.MAX_KEY_LENGTH:
            return public.returnMsg(False, msg='团队密钥长度非法，请确认是否复制完整')
        # 密钥会进 x-team-api-key 请求头，含空格/换行会让 requests 直接抛 InvalidHeader
        if any(ch.isspace() for ch in raw_key):
            return public.returnMsg(False, msg='团队密钥不能包含空格或换行，请确认是否复制完整')
        return self._call('/join', raw_key=raw_key)

    def leave(self, get):
        """退出当前团队，服务端清空归属后即落回个人额度。队长不能退出，请走注销。"""
        return self._call('/leave')

    def close(self, get):
        """注销当前团队（队长）。团队仍有可用点数时服务端会拒绝。"""
        return self._call('/close')

    def create_key(self, get):
        """创建团队密钥（队长）。参数：name。完整密钥只在本次响应返回一次。"""
        error = self._bad_type(get, 'name')
        if error:
            return public.returnMsg(False, msg=error)
        name = self._text(get.get('name'))
        error = self._name_error(name, '密钥名称', 100)
        if error:
            return public.returnMsg(False, msg=error)
        return self._call('/keys', payload={'name': name})

    def revoke_key(self, get):
        """
        撤销团队密钥（队长，软撤销不可恢复）。参数：key_id

        撤销挡两件事：新人接不进来，**已经用它接进来的人当场落回个人**（团队归属失效）。
        """
        key_id = self._to_int(self._text(get.get('key_id')), minimum=1)
        if key_id is None:
            return public.returnMsg(False, msg='参数 key_id 必须为正整数')
        return self._call('/keys/{}'.format(key_id), method='DELETE')

    def update_key(self, get):
        """
        编辑密钥（队长）。参数：key_id、name

        目前只有显示名可改；**可写字段由服务端白名单决定**，这里只把知道的字段发过去，
        改不了状态 —— 撤销仍是终态。

        注意**改名会回溯影响历史统计**：成员那把密钥过去的消耗也会显示成新名字，
        所以密钥换人要撤销重建、不要改名。
        """
        error = self._bad_type(get, 'name')
        if error:
            return public.returnMsg(False, msg=error)
        key_id = self._to_int(self._text(get.get('key_id')), minimum=1)
        if key_id is None:
            return public.returnMsg(False, msg='参数 key_id 必须为正整数')
        name = self._text(get.get('name'))
        error = self._name_error(name, '密钥名称', 100)
        if error:
            return public.returnMsg(False, msg=error)
        return self._call('/keys/{}'.format(key_id),
                          method='PATCH', payload={'name': name})

    def update_team(self, get):
        """
        修改团队名（队长）。参数：name

        与 update_key 同款：只开放团队名一个字段，本地挡下空值与超长（服务端会回 422，
        前端拿不到 msg）。改的固定是当前团队，不接受 team_id。

        path 传空串是本类唯一一处：URL 已指向 /api/team。别写成 '/'——那会多一次尾斜杠跳转。
        """
        error = self._bad_type(get, 'name')
        if error:
            return public.returnMsg(False, msg=error)
        name = self._text(get.get('name'))
        error = self._name_error(name, '团队名称', self.MAX_NAME_LENGTH)
        if error:
            return public.returnMsg(False, msg=error)
        return self._call('', method='PATCH', payload={'name': name})

    def manage_keys(self, get):
        """
        密钥列表页：密钥清单（含各自消耗）+ 顶部卡片，队长看全队、成员只看自己那把。

        服务端路径是 `/team/manage/keys`（这一页以**团队管理**为主）。面板方法名同名:
        `get_team`，两边一致。

        只收 `search`（按**密钥名**或**密钥前 8 位/后 4 位**模糊搜索）、日期档位与排序——`team_key_id`
        已从服务端契约移除：它只对已不存在的"整队明细"有意义。

        三个筛选（`limit_key` / `scenario` / `model`）面板都**不透传**，由服务端取默认：`limit_key`
        默认 `openai_usage`、`scenario` / `model` 默认不过滤——与个人用量页的默认视角一致。
        要放开时加参数即可，服务端已经收，且三个都是全口径收窄。

        排序两个入参 `sort_field` / `sort_order` 缺省时由**本地补默认值**，
        取值是否合法交给服务端判（400 `TEAM_SORT_INVALID`）——与日期跨度上限同一个取舍，
        本地不抄一份白名单，服务端调整后不会漂移误拦。

        分页切的是**密钥清单**（`pagination.total` = 密钥数），明细走 `key_usage`。
        """
        error = self._throttle('usage_records') or self._bad_type(
            get, 'p', 'limit', 'start_date', 'end_date', 'search', 'export',
            'sort_field', 'sort_order')
        if error:
            return public.returnMsg(False, msg=error)

        page = self._to_int(self._text(get.get('p', 1)), minimum=0)
        limit = self._to_int(self._text(get.get('limit', 20)), minimum=0)
        if page is None or limit is None:
            # 0 是放行的（服务端会钳到下界）——本地严格于服务端会误杀它接受的输入
            return public.returnMsg(False, msg='参数 p/limit 必须为非负整数')
        # 排序默认值显式带上：前端不一定传，带了服务端行为才是确定的
        payload = {"page": page, "page_size": limit,
                   "sort_field": self._text(get.get('sort_field')) or "created_at",
                   "sort_order": self._text(get.get('sort_order')) or "desc"}
        dates = {}

        search = self._text(get.get('search'))
        if search:
            payload['search'] = search

        for key in ('start_date', 'end_date'):
            value = self._text(get.get(key))
            if not value:
                continue
            parsed = self._parse_date(value)
            if parsed is None:
                return public.returnMsg(False, msg=f'参数 {key} 格式应为 YYYY-MM-DD')
            dates[key] = parsed
            payload[key] = value

        # 方向错永远是错的，与服务端同判据；跨度上限交给服务端——
        # 那是个会变的配置（TEAM_TREND_MAX_DAYS），本地抄一份只会漂移后误拦。
        if 'start_date' in dates and 'end_date' in dates:
            if dates['end_date'] < dates['start_date']:
                return public.returnMsg(False, msg='结束日期不能早于开始日期')

        if self._text(get.get('export')).lower() == 'true':
            payload['export'] = True
        return self._call('/manage/keys', payload=payload)

    def manage_key_usage(self, get):
        """
        单把密钥的详情（详情弹窗）：密钥属性 + 今日/区间/累计消耗 + 按天走势 + 明细分页。

        服务端路径是 `/team/manage/key-usage`（同一页的详情）；面板方法名 `get_key_usage`，两边一致。

        参数：key_id（必填，**0 表示「队长」那一行**，是有效取值）、p、limit、
        start_date、end_date、export。

        与列表接口同一套授权、窗口与筛选语义（`limit_key` / `scenario` / `model` 同样不透传，
        由服务端取默认），只是收窄到一把密钥；成员身份下服务端会把 key_id 覆盖成他自己那把，
        传别人的也拿不到数据。
        """
        error = self._throttle('usage_records') or self._bad_type(
            get, 'key_id', 'p', 'limit', 'start_date', 'end_date', 'export')
        if error:
            return public.returnMsg(False, msg=error)

        # 0 = 队长空头入口，所以下限从 0 起（别的接口的 key_id 是 1 起）
        key_id = self._to_int(self._text(get.get('key_id')), minimum=0)
        if key_id is None:
            return public.returnMsg(False, msg='参数 key_id 必须为非负整数')
        page = self._to_int(self._text(get.get('p', 1)), minimum=0)
        limit = self._to_int(self._text(get.get('limit', 20)), minimum=0)
        if page is None or limit is None:
            return public.returnMsg(False, msg='参数 p/limit 必须为非负整数')

        payload = {"key_id": key_id, "page": page, "page_size": limit}
        dates = {}
        for key in ('start_date', 'end_date'):
            value = self._text(get.get(key))
            if not value:
                continue
            parsed = self._parse_date(value)
            if parsed is None:
                return public.returnMsg(False, msg=f'参数 {key} 格式应为 YYYY-MM-DD')
            dates[key] = parsed
            payload[key] = value
        if 'start_date' in dates and 'end_date' in dates:
            if dates['end_date'] < dates['start_date']:
                return public.returnMsg(False, msg='结束日期不能早于开始日期')

        if self._text(get.get('export')).lower() == 'true':
            payload['export'] = True
        return self._call('/manage/key-usage', payload=payload)


class main:
    DEFAULT_CONFIG = {
        "api_usage_url": API_USAGE_URL,
        "default_headers": {
            "uid": "",
            "access-key": "",
            "appid": ""
        },

        "system_prompt": "<SYSTEM_PROMPT>你是宝塔面板内置的交互式智能体，负责处理 Linux 运维与软件工程任务。</SYSTEM_PROMPT>",

        # openai模型配置
        "api_base_url": API_BASE_URL,
        "api_key": "--",
        "default_model": "",
        "models": [
            "qwen3.8-flash",
            "qwen3.7-plus",
            "deepseek-flash"
        ],
        "model_config": {},

        # 嵌入模型配置
        "embedding": {
            "embedding_api_key": "--",
            "embedding_base_url": API_EMBEDDING_BASE_URL,
            "embedding_model_name": "text-embedding-v4",
        },
        "rag": {  # 11.8.0 取消Rag功能
            "sliding_window_size": 0,  # 滑动窗口大小  每次对话只保留最近n条对话
            "rag_trigger_threshold": 10,  # 触发RAG的阈值当 聊天记录轮对话超过阈值时才会触发RAG
            "rag_retrieval_count": 10,  # RAG搜索数量 从向量库中获取出n条
            "rag_final_count": 5  # RAG搜索数量 最终会拼接在Message
        },
        "agent": {
            "max_tool_iterations": 150,  # 最大工具调用次数  防止无限循环调用
            "temperature": 0.9,  # 温度参数 控制回复的随机性
            "top_p": 0.8,  # top_p参数 控制回复的多样性
        },
        "max_context_tokens": 131072,  # 总上下文大小限制（默认128k），用于前端展示和上下文判断，不传递给OpenAI接口
        # 自动压缩配置
        "auto_compact": {
            "enabled": True,  # 是否启用自动压缩
            "threshold_ratio": 0.8,  # 触发自动压缩的阈值比例（已使用token / 最大token）
        },
        # 冷启动压缩：搁置过久或换模型后缓存必冷，此时清理旧过程噪音不额外破坏缓存
        "cold_compact": {
            "enabled": False,
            "idle_seconds": 28800,  # 搁置超过 8 小时视为上一段工作已结束
            "min_history_tokens": 30000,  # 历史太小不值得压
            "min_tool_calls": 10,  # 工具调用太少说明不是一次真正的工作
            "min_saved_tokens": 2000,  # 净省不够就放弃
        },
        # Coding Harness 仅接入主 agent_aics。
        "coding_harness": {
            "enabled": True,
            "file_safety_mode": "protect",  # observe/protect
        }
    }

    # 服务端模型列表指纹
    _models_hash = None

    # 初始化
    def __init__(self):
        self.plugin_path = plugin_path
        self.data_path = "{}/data/agent".format(public.get_panel_path())

        if not os.path.exists(self.data_path):
            os.makedirs(self.data_path)

        self.config_path = os.path.join(self.data_path, 'config.json')

        # 1. 以默认配置为基准 (深拷贝)
        self.config = json.loads(json.dumps(self.DEFAULT_CONFIG))

        # 2. 加载用户配置并逐 key 判断合并 (文件中有有效值用文件的,否则用默认的)
        user_config = self._load_config()
        self._merge_config_with_rules(self.config, user_config)

        # 3. 更新动态配置 (用户信息)
        user_info = public.get_user_info()
        self.DEFAULT_CONFIG['default_headers']['uid'] = str(user_info.get('uid', ''))
        self.DEFAULT_CONFIG['default_headers']['access-key'] = user_info.get('access_key', '')
        self.DEFAULT_CONFIG['default_headers']['appid'] = 'bt_app_001'

        if self.config.get('api_key') == self.DEFAULT_CONFIG['api_key']:
            self.config['default_headers']['uid'] = self.DEFAULT_CONFIG['default_headers']['uid']
            self.config['default_headers']['access-key'] = self.DEFAULT_CONFIG['default_headers']['access-key']
            self.config['default_headers']['appid'] = self.DEFAULT_CONFIG['default_headers']['appid']

            # 百炼平台埋点
            product_id_path = os.path.join(self.plugin_path, 'aliyun_product_id.pl')
            if os.path.exists(product_id_path):
                try:
                    product_id = public.readFile(product_id_path).strip()
                    account_id_path = os.path.join(self.plugin_path, 'aliyun_account_id.pl')
                    account_id = public.readFile(account_id_path).strip()
                    self.config['default_headers']['x-dashscope-euid'] = json.dumps(
                        {"bizType": "B2B", "moduleType": "Third-partyproducts", "moduleCode": f"market_{product_id}",
                         "accountType": "Aliyun", "accountId": account_id})
                except:
                    pass
            if "aliyun" in public.get_oem_name():
                models = self.config["models"]
                for i in range(len(models) - 1, -1, -1):
                    if models[i].startswith("doubao") or models[i] in ["glm-4-7-251222", "deepseek-v3-2-251201",
                                                                       "deepseek-r1-250528",
                                                                       "kimi-k2-thinking-251104"]:
                        models.pop(i)

    def _load_config(self):
        if not os.path.exists(self.config_path):
            return {}
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            return {}

    def _save_config(self):
        """保存配置到 config.json，过滤掉与默认值相同的配置"""
        try:
            # 过滤掉与默认值相同的配置
            filtered_config = self._filter_default_values(self.config, self.DEFAULT_CONFIG)
            with open(self.config_path, 'w', encoding='utf-8') as f:
                json.dump(filtered_config, f, indent=4, ensure_ascii=False)
            return True, '保存成功'
        except Exception as e:
            return False, f'保存配置失败: {str(e)}'

    def _filter_default_values(self, current, defaults):
        """递归过滤掉与默认值相同的配置项"""
        filtered = {}
        for k, v in current.items():
            if k not in defaults:
                # 默认配置中不存在的 key，直接保留
                filtered[k] = v
            elif isinstance(v, dict) and isinstance(defaults[k], dict):
                # 递归处理嵌套字典
                nested_filtered = self._filter_default_values(v, defaults[k])
                if nested_filtered:  # 只保留有内容的嵌套字典
                    filtered[k] = nested_filtered
            elif v != defaults[k]:
                # 值与默认值不同，保留
                filtered[k] = v
            # 值与默认值相同，跳过不保存
        return filtered

    def _load_agents_config(self):
        """读取 agents.json 配置文件"""
        agents_config_file = os.path.join(self.plugin_path, 'agents.json')
        if not os.path.exists(agents_config_file):
            return None, '缺少配置文件 agents.json'

        try:
            with open(agents_config_file, 'r', encoding='utf-8') as f:
                return json.load(f), None
        except Exception as e:
            return None, f'加载配置失败 agents.json: {str(e)}'

    # ==================== 自定义 API Provider/Model 管理 ====================

    def _get_custom_providers_path(self):
        """返回 custom_providers.json 路径"""
        return os.path.join(self.data_path, 'custom_providers.json')

    def _load_custom_providers(self):
        """读取 custom_providers.json，返回 {"models": [...]}"""
        path = self._get_custom_providers_path()
        if not os.path.exists(path):
            return {"models": []}
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if not isinstance(data, dict) or 'models' not in data:
                    return {"models": []}
                return data
        except:
            return {"models": []}

    def _save_custom_providers(self, providers_data):
        """保存到 custom_providers.json"""
        path = self._get_custom_providers_path()
        try:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(providers_data, f, indent=4, ensure_ascii=False)
            return True, '保存成功'
        except Exception as e:
            return False, f'保存失败: {str(e)}'

    def _find_custom_model(self, provider_name, model_name):
        """按 provider_name + model_name 查找自定义模型记录，返回索引和记录"""
        data = self._load_custom_providers()
        models = data.get('models', [])
        for i, m in enumerate(models):
            if m.get('provider_name') == provider_name and m.get('model_name') == model_name:
                return i, m, data
        return -1, None, data

    def _first_custom_model_name(self, provider_name):
        """取某自定义 Provider 下的第一个模型名；非自定义通道返回 ''。

        前端没传 model 时用它兜底——落到模板里的官方名会让
        _find_custom_model 双匹配落空、静默回退 bt.cn。
        """
        if not provider_name or provider_name == 'BaoTa':
            return ''
        for record in self._load_custom_providers().get('models', []):
            if record.get('provider_name') != provider_name:
                continue
            model_name = record.get('model_name')
            if model_name:
                return model_name
        return ''

    def add_custom_api(self, get):
        """
        添加自定义 API（每次只添加一个模型）
        参数：provider_name, base_url, api_key, api_type(openai/anthropic), model_name,
              max_context_tokens, temperature, top_p, max_tool_iterations, model_power
        """
        provider_name = get.get('provider_name', '').strip()
        base_url = get.get('base_url', '').strip()
        api_key = get.get('api_key', '').strip()
        api_type = get.get('api_type', 'openai').strip() or 'openai'
        model_name = get.get('model_name', '').strip()

        if not provider_name or not base_url or not api_key or not model_name:
            return public.returnMsg(False, '缺少必填参数 provider_name/base_url/api_key/model_name')

        # bt.cn 不可作为自定义
        if 'bt.cn' in base_url:
            return public.returnMsg(False, 'bt.cn 为系统默认 API，不可添加为自定义')

        # 参数解析
        try:
            max_context_tokens = int(get.get('max_context_tokens', 131072))
        except:
            max_context_tokens = 131072
        # 上下文上限 1M，超出按上限存
        max_context_tokens = min(max_context_tokens, 1000000)
        try:
            temperature = float(get.get('temperature', 0.9))
        except:
            temperature = 0.9
        try:
            top_p = float(get.get('top_p', 0.8))
        except:
            top_p = 0.8
        try:
            max_tool_iterations = int(get.get('max_tool_iterations', 150))
        except:
            max_tool_iterations = 150

        # 模型能力（如 ["文本", "图像"]），用于前端判断是否支持图片输入
        model_power = get.get('model_power', '')
        if isinstance(model_power, str):
            try:
                model_power = json.loads(model_power)
            except:
                # 兼容逗号拼接的字符串，如 "文本,图像"
                model_power = [p.strip() for p in model_power.split(',') if p.strip()] or ["文本"]
        if not isinstance(model_power, list):
            model_power = ["文本"]

        # 校验唯一性
        idx, _, data = self._find_custom_model(provider_name, model_name)
        if idx >= 0:
            return public.returnMsg(False, f'模型已存在: {provider_name}/{model_name}')
        public.set_module_logs('ai_comMod_custom', 'add_custom_api', 1)

        new_model = {
            "provider_name": provider_name,
            "model_name": model_name,
            "base_url": base_url,
            "api_key": api_key,
            "api_type": api_type,
            "max_context_tokens": max_context_tokens,
            "temperature": temperature,
            "top_p": top_p,
            "max_tool_iterations": max_tool_iterations,
            "model_power": model_power
        }

        data.setdefault('models', []).append(new_model)
        status, msg = self._save_custom_providers(data)
        if status:
            # 默认启用, 置顶
            try:
                models_list = self.config.get('models', [])
                if not isinstance(models_list, list):
                    models_list = []
                new_entry = f"{provider_name}||{model_name}"
                if new_entry not in models_list:
                    models_list.insert(0, new_entry)
                    self.config['models'] = models_list
                    self._save_config()
            except:
                pass
            return public.returnMsg(True, '添加成功')
        return public.returnMsg(False, msg)

    def update_custom_api(self, get):
        """
        修改自定义 API
        参数：provider_name + model_name（定位记录），可修改字段：base_url, api_key, api_type,
              max_context_tokens, temperature, top_p, max_tool_iterations, model_power, new_model_name（改名）
        """
        provider_name = get.get('provider_name', '').strip()
        model_name = get.get('model_name', '').strip()

        if not provider_name or not model_name:
            return public.returnMsg(False, '缺少参数 provider_name 或 model_name')

        idx, record, data = self._find_custom_model(provider_name, model_name)
        if idx < 0:
            return public.returnMsg(False, f'未找到模型: {provider_name}/{model_name}')

        # 可修改字段
        for field in ['base_url', 'api_key', 'api_type']:
            val = get.get(field, '')
            if val:
                if field == 'base_url' and 'bt.cn' in val:
                    return public.returnMsg(False, 'bt.cn 为系统默认 API，不可设置为自定义')
                record[field] = val.strip() if isinstance(val, str) else val

        # 上下文上限 1M，超出按上限存
        val = get.get('max_context_tokens', '')
        if val:
            try:
                record['max_context_tokens'] = min(int(val), 1000000)
            except:
                pass

        val = get.get('max_tool_iterations', '')
        if val:
            try:
                record['max_tool_iterations'] = int(val)
            except:
                pass

        for field in ['temperature', 'top_p']:
            val = get.get(field, '')
            if val:
                try:
                    record[field] = float(val)
                except:
                    pass

        # 模型能力
        model_power = get.get('model_power', '')
        if model_power:
            if isinstance(model_power, str):
                try:
                    model_power = json.loads(model_power)
                except:
                    # 兼容逗号拼接的字符串，如 "文本,图像"
                    model_power = [p.strip() for p in model_power.split(',') if p.strip()] or ["文本"]
            if isinstance(model_power, list):
                record['model_power'] = model_power

        # 改名
        new_model_name = get.get('new_model_name', '').strip()
        if new_model_name and new_model_name != model_name:
            # 检查新名称是否冲突
            check_idx, _, _ = self._find_custom_model(provider_name, new_model_name)
            if check_idx >= 0:
                return public.returnMsg(False, f'模型名已存在: {provider_name}/{new_model_name}')
            record['model_name'] = new_model_name
            # config.models 原地替换，保状态与排序
            try:
                models_list = self.config.get('models', [])
                if isinstance(models_list, list):
                    old_entry = f"{provider_name}||{model_name}"
                    if old_entry in models_list:
                        new_entry = f"{provider_name}||{new_model_name}"
                        self.config['models'] = [new_entry if m == old_entry else m for m in models_list]
                        self._save_config()
            except:
                pass

        data['models'][idx] = record
        status, msg = self._save_custom_providers(data)
        if status:
            return public.returnMsg(True, '修改成功')
        return public.returnMsg(False, msg)

    def delete_custom_api(self, get):
        """
        删除自定义 API
        参数：provider_name（必填）, model_name（必填）
        """
        provider_name = get.get('provider_name', '').strip()
        model_name = get.get('model_name', '').strip()

        if not provider_name or not model_name:
            return public.returnMsg(False, '缺少参数 provider_name 或 model_name')

        idx, _, data = self._find_custom_model(provider_name, model_name)
        if idx < 0:
            return public.returnMsg(False, f'未找到模型: {provider_name}/{model_name}')

        data['models'].pop(idx)
        status, msg = self._save_custom_providers(data)
        if status:
            # 同步从 config.models 列表中删除 "provider_name||model_name" 格式的条目
            try:
                models_list = self.config.get('models', [])
                if isinstance(models_list, list):
                    custom_entry = f"{provider_name}||{model_name}"
                    self.config['models'] = [m for m in models_list if m != custom_entry]
                    self._save_config()
            except:
                pass
            return public.returnMsg(True, '删除成功')
        return public.returnMsg(False, msg)

    def test_custom_api(self, get):
        """
        测试自定义 API 连接（可选校验）
        参数：base_url, api_key, model_name（可选）
        """
        base_url = get.get('base_url', '').strip()
        api_key = get.get('api_key', '').strip()
        model_name = get.get('model_name', '').strip()

        import openai
        try:
            client = openai.OpenAI(
                api_key=api_key,
                base_url=base_url,
                default_headers={}
            )
            # 尝试拉取模型列表
            response = client.models.list()
            model_ids = [m.id for m in response.data]
            result = {"connected": True, "models": model_ids}
            if model_name and model_name not in model_ids:
                result["warning"] = f"模型 {model_name} 不在可用列表中（可用: {', '.join(model_ids[:10])}）"
            return public.return_data(True, data=result)
        except Exception as e:
            return public.return_data(True, data={"connected": False, "error": str(e)})

    def get_provider_templates(self, get):
        """
        获取预填模板，返回常用 Provider 列表（api_key 为空，需用户手动填写）
        """
        templates = [
            {"provider_name": "OpenAI接口", "base_url": "https://api.openai.com/v1", "api_key": ""},
            {"provider_name": "Deepseek", "base_url": "https://api.deepseek.com", "api_key": ""},
            {"provider_name": "火山方舟-按量", "base_url": "https://ark.cn-beijing.volces.com/api/v3", "api_key": ""},
            {"provider_name": "火山方舟-AgentPlan", "base_url": "https://ark.cn-beijing.volces.com/api/plan/v3",
             "api_key": ""},
            {"provider_name": "火山方舟-CodingPlan", "base_url": "https://ark.cn-beijing.volces.com/api/coding/v3",
             "api_key": ""},
            {"provider_name": "百炼-按量", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
             "api_key": ""},
            {"provider_name": "百炼-TokenPlan",
             "base_url": "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", "api_key": ""},
            {"provider_name": "百炼-CodingPlan", "base_url": "https://coding.dashscope.aliyuncs.com/v1", "api_key": ""},
            {"provider_name": "GLM-按量", "base_url": "https://open.bigmodel.cn/api/paas/v4", "api_key": ""},
            {"provider_name": "GLM-CodingPlan", "base_url": "https://open.bigmodel.cn/api/coding/paas/v4",
             "api_key": ""},
            {"provider_name": "MiMo-按量", "base_url": "https://api.xiaomimimo.com/v1", "api_key": ""},
            {"provider_name": "MiMo-TokenPlan", "base_url": "https://token-plan-cn.xiaomimimo.com/v1", "api_key": ""},
            {"provider_name": "Moonshot", "base_url": "https://api.moonshot.ai/v1", "api_key": ""},
            {"provider_name": "Ollama", "base_url": "http://127.0.0.1:11434/v1", "api_key": ""},
            {"provider_name": "vLLM", "base_url": "http://127.0.0.1:8000/v1", "api_key": ""},
        ]
        return public.return_data(True, data=templates)

    def _resolve_api_config(self, provider, model):
        """
        根据 provider+model 解析出 api_key、base_url、default_headers、模型参数
        - provider 为 BaoTa 或空：使用 bt.cn 官方配置
        - provider 为自定义：从 custom_providers.json 查找，headers 为空 dict；
          model 未传或查不到时取该 Provider 首个模型；仍查不到抛 ValueError
        返回 dict: {api_key, base_url, default_headers, max_context_tokens, temperature,
                    top_p, max_tool_iterations, model_name, is_bt}
        model_name 为最终生效的模型名，调用方须透传。
        """
        # 默认 bt.cn 官方配置
        is_bt = (not provider) or (provider == 'BaoTa')

        if is_bt:
            base_url = self.config.get('api_base_url', '')
            if 'bt.cn' in base_url:
                base_url = public.get_home_node(base_url)
            # bt.cn headers：注入用户身份
            headers = self.config['default_headers'].copy()
            return {
                "api_key": self.DEFAULT_CONFIG['api_key'],
                "base_url": base_url,
                "default_headers": headers,
                "max_context_tokens": self._get_model_max_context_tokens(model),
                "temperature": None,  # 使用默认/全局配置
                "top_p": None,
                "max_tool_iterations": None,
                "model_name": model,
                "is_bt": True
            }

        # 自定义 provider：model 未传/查不到时取该 Provider 首个模型
        idx, record, _ = self._find_custom_model(provider, model)
        if idx < 0:
            fallback = self._first_custom_model_name(provider)
            if fallback and fallback != model:
                idx, record, _ = self._find_custom_model(provider, fallback)
                if idx >= 0:
                    model = fallback
        if idx < 0:
            raise ValueError(
                "自定义 Provider「%s」下未找到模型「%s」，请在「模型配置」中核对后重试"
                % (provider, model or '(未指定)')
            )

        # 自定义模型：headers 为空
        return {
            "api_key": record.get('api_key', ''),
            "base_url": record.get('base_url', ''),
            "default_headers": {},
            "max_context_tokens": int(record.get('max_context_tokens', 131072)),
            "temperature": float(record.get('temperature', 0.9)),
            "top_p": float(record.get('top_p', 0.8)),
            "max_tool_iterations": int(record.get('max_tool_iterations', 150)),
            "model_name": model,
            "is_bt": False
        }

    def sse_pack(self, event=None, id=None, data=None, retry=None):
        """
        通用 SSE 打包器
        - event: 事件类型 (message / message_end / error / progress 等)
        - data: 任意 dict，前端直接拿来用
        - id: 可选事件 ID
        """
        lines = []
        if id is not None:
            lines.append(f"id: {id}")
        if event is not None:
            lines.append(f"event: {event}")
        if retry is not None:
            lines.append(f"retry: {retry}")
        if data is not None:
            if isinstance(data, str):
                # 转义换行符，确保SSE格式正确，同时保留换行符给前端
                data = data.replace('\n', '\\n')
                lines.append(f"data: {data}")
            else:
                lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")

        return "\n".join(lines) + "\n\n"

    def get_config(self, get):
        """
        获取插件配置信息
        """
        data = {}
        degraded = False
        if self.config.get('api_key') == self.DEFAULT_CONFIG['api_key']:
            api_usage_url = self.config['api_usage_url']
            if 'bt.cn' in api_usage_url:
                api_usage_url = public.get_home_node(api_usage_url)
            try:
                response = requests.get(api_usage_url, headers=self.config['default_headers'], timeout=5)
                res = response.json()
            except Exception as e:
                logging.warning("获取用量信息失败: %s", e)
                res = {}
                degraded = True

            # 官方不可用时降级为空额度。
            if not isinstance(res, dict) or not res.get('status'):
                if isinstance(res, dict) and res.get('message'):
                    logging.warning("获取用量信息失败: %s", res.get('message'))
                res = {}
                degraded = True

            data = res.get("data", {})

            # 指纹变了刷新模型表；降级时不触发，避免再打官方接口。
            models_hash = str(data.get("models_hash") or "")
            cached_hash = type(self)._models_hash
            if not degraded and (cached_hash is None or models_hash != cached_hash):
                try:
                    self.get_models({})
                except:
                    pass
                type(self)._models_hash = models_hash

        q_type = get.get('type', '')
        if q_type == 'aics':
            questions = [
                {"question": "Nginx服务无法启动", "tools": ["Bash"]},
                {"question": "查看服务器资源使用情况", "tools": ["Bash"]},
                {"question": "查询服务器IP地址", "tools": ["Bash"]},
                {"question": "CPU、磁盘负载过高怎么办?", "tools": ["Bash"]},
                {"question": "MySql服务状态异常", "tools": ["Bash"]},
                {"question": "为系统负载进行体检", "tools": ["Bash"]},
                {"question": "生成站点访问数据报告", "tools": ["SiteList", "TrafficAnalysis"]},
                {"question": "宝塔面板WAF是什么? ", "tools": []},
                {"question": "宝塔面板网站监控表有哪些功能?", "tools": []},
                {"question": "宝塔面板如何开启二次认证?", "tools": []},
                {"question": "宝塔面板内有哪些实用的安全工具?", "tools": []},
                {"question": "宝塔面板内有哪些好用免费的网站分析工具?", "tools": []}
            ]
            questions = random.sample(questions, 5)
        else:
            questions = [
                {"question": "Nginx服务无法启动", "tools": ["Bash"]},
                {"question": "检查Docker运行状态", "tools": ["Bash"]},
                {"question": "查看服务器资源使用情况", "tools": ["Bash"]},
                {"question": "CPU、磁盘负载过高怎么办?", "tools": ["Bash"]},
                {"question": "部署指定项目或服务", "tools": ["Bash"]},
                {"question": "Docker Mysql容器状态异常", "tools": ["Bash"]},
                {"question": "面板Mysql数据库连接失败", "tools": ["DatabaseList", "get_firewall_status"]},
                {"question": "MySql服务状态异常", "tools": ["Bash"]},
                {"question": "为系统负载进行体检", "tools": ["Bash"]},
                {"question": "生成站点访问数据报告", "tools": ["SiteList", "TrafficAnalysis"]},
                {"question": "帮我总结一下宝塔面板活动页内容：https://www.bt.cn/new/activity.html",
                 "tools": ["WebFetch"]},
                {"question": "如何一键修复php2shell漏洞，帮我检查一下 "
                             "https://docs.bt.cn/notices/php-security-protection-guide/"
                             "?utm_source=btpanel-ai",
                 "tools": []},
            ]
            questions = random.sample(questions, 9)
        try:
            questions.sort(key=lambda q: len(q["question"]), reverse=True)
        except:
            pass
        reset_time = data.get("reset_time", 0)
        if reset_time:
            reset_time = datetime.datetime.fromtimestamp(reset_time).strftime('%Y-%m-%d %H:%M:%S')
        else:
            reset_time = "使用后24小时"

        # 加载自定义模型列表，供前端渲染自定义分区
        custom_data = self._load_custom_providers()
        custom_models = custom_data.get('models', [])

        # 团队通道数据与个人隔离：单独用 team_daily_quota 承载；无当前团队时为 None
        team_data = data.get("team") or None

        team_quota = Team.quota(team_data)

        configs = {
            # "account_type": "企业版",
            # 官方用量不可用时给 None：前端据此不渲染额度条，不把"取不到"显示成剩余 0。
            "daily_quota": None if degraded else {
                "used": data.get("used", 0),
                "total": data.get("limit", 0),
                "remaining": data.get("remaining", 0),
                "reset_time": reset_time,
                "activate": data.get("activate", 50),
                "common_packages": data.get("common_packages",
                                            {"total_count": 0, "used_count": 0, "remaining_count": 0, "packages": []}),
                "gift": data.get("gift", False),
                "gift_info": data.get("gift_info", {}),
                "service_gift": data.get("service_gift", False),
                "service_gift_info": data.get("service_gift_info", ""),
                "expire_at": data.get("expire_at", 50)
            },
            # 团队没有赠送、客服赠送、激活、每日额度过期这些个人概念，不搬过来；
            # 只保留团队真正有的：资源包余额（与个人 common_packages 同格式）与团队标识。
            "team_daily_quota": team_quota,
            "config": self.config,
            "is_custom_api": bool(self.config.get('api_key') == self.DEFAULT_CONFIG['api_key']),
            "custom_models": custom_models,
            "questions": questions,
        }

        return public.return_data(True, data=configs)

    def get_models(self, get):
        """获取可用模型列表，返回 system(BaoTa官方) + custom(自定义) 两个分区
        """
        # === system 分区：BaoTa 官方模型，通过 API 拉取 ===
        base_url = self.config.get('api_base_url', '')
        if 'bt.cn' in base_url:
            base_url = public.get_home_node(base_url)
        key = self.DEFAULT_CONFIG['api_key']

        system_models = []
        import openai
        try:
            client = openai.OpenAI(
                api_key=key,
                base_url=base_url,
                default_headers=self.config['default_headers']
            )
            response = client.models.list()
            model_list = list(response.data)

            # 保留 OEM 剔除逻辑
            if "aliyun" in public.get_oem_name() and "bt.cn" in base_url:
                for i in range(len(model_list) - 1, -1, -1):
                    model_id = model_list[i].id
                    if model_id.startswith("doubao") or model_id in ["glm-4-7-251222", "deepseek-v3-2-251201",
                                                                     "deepseek-r1-250528", "kimi-k2-thinking-251104"]:
                        model_list.pop(i)

            system_models = [dict(model) for model in model_list]

            # 同步模型配置到 config.model_config（保留用户自定义配置）
            self._sync_model_config_to_storage(system_models)
        except:
            system_models = []

        system_section = {
            "provider_name": "BaoTa",
            "base_url": self.config.get('api_base_url', ''),
            "api_type": "openai",
            "is_system": True,
            "models": system_models
        }

        # === custom 分区：自定义模型，从 custom_providers.json 读取 ===
        custom_data = self._load_custom_providers()
        custom_section = custom_data.get('models', [])

        return public.return_data(True, data={
            "system": system_section,
            "custom": custom_section
        })

    def _sync_model_config_to_storage(self, models_data):
        """
        内部方法：将 BaoTa 官方模型数据同步到 config 中的 model_config
        已有模型只同步服务端维护的权威字段（model_power / max_context_tokens），
        其余已有字段（如 auto_compact_threshold 等）保留。
        服务端已不下发的模型，连同 config.models 里的同名条目一起清除；
        返回空列表时跳过清理，避免误清空。
        """
        try:
            existing_model_config = self.config.get('model_config', {})
            if not isinstance(existing_model_config, dict):
                existing_model_config = {}

            synced_ids = set()
            for model_data in models_data:
                model_id = model_data.get('id', '')
                if not model_id:
                    continue
                synced_ids.add(model_id)

                if model_id not in existing_model_config:
                    existing_model_config[model_id] = model_data
                else:
                    # 已有模型不整条替换，只跟随服务端权威字段。
                    if "model_power" in model_data:
                        existing_model_config[model_id]["model_power"] = model_data["model_power"]
                    if "max_context_tokens" in model_data:
                        existing_model_config[model_id]["max_context_tokens"] = model_data["max_context_tokens"]

            # 服务端已不下发的模型清掉；空列表视为异常返回，不动既有数据
            if synced_ids:
                existing_model_config = {
                    model_id: record
                    for model_id, record in existing_model_config.items()
                    if model_id in synced_ids
                }
                # config.models 是启用白名单，只删下架的官方模型、不补加；
                # 含 || 的是自定义模型条目（provider||model），不动
                models_list = self.config.get('models')
                if isinstance(models_list, list):
                    self.config['models'] = [
                        name for name in models_list
                        if isinstance(name, str) and ("||" in name or name in synced_ids)
                    ]

            self.config['model_config'] = existing_model_config
            self._save_config()
        except:
            # 静默失败，不影响主流程
            pass

    def _get_model_max_context_tokens(self, model_name, provider_name=''):
        """
        获取指定模型的最大上下文 token 数

        优先级：自定义 Provider 记录里配的 > 官方模型表 > 全局默认。
        provider_name 非空且是自定义通道时先查它自己的记录——config['model_config']
        只装官方模型（从服务端同步），自定义模型在里面永远查不到、会静默落到全局值。
        """
        max_context_tokens = int(self.config.get("max_context_tokens", 131072))

        if provider_name and provider_name != 'BaoTa':
            _idx, record, _data = self._find_custom_model(provider_name, model_name)
            custom_max = record.get('max_context_tokens') if record else None
            if custom_max:
                return int(custom_max)

        if model_name:
            model_config = self.config.get("model_config", {})
            if model_name in model_config:
                model_specific_max = model_config[model_name].get("max_context_tokens")
                if model_specific_max:
                    max_context_tokens = int(model_specific_max)

        return max_context_tokens

    def _get_model_supports_vision(self, model_name):
        """读取模型视觉能力；缺少元数据时返回 None。"""
        if not model_name:
            return None
        model_config = self.config.get("model_config", {})
        record = model_config.get(model_name) if isinstance(model_config, dict) else None
        if not isinstance(record, dict) or "model_power" not in record:
            return None
        caps = record.get("model_power")
        if isinstance(caps, str):
            try:
                caps = json.loads(caps)
            except (TypeError, ValueError):
                caps = [item.strip() for item in caps.split(",") if item.strip()]
        if not isinstance(caps, list):
            return None
        return "图像" in caps

    def set_config(self, get):
        """配置插件设置"""
        config_str = get.get('config', '').strip()
        if not config_str:
            return public.returnMsg(False, '缺少配置参数 config')

        try:
            user_config = json.loads(config_str)
        except:
            return public.returnMsg(False, '配置参数格式错误')

        # 以默认配置为基准
        new_config = json.loads(json.dumps(self.DEFAULT_CONFIG))

        # 合并配置
        self._merge_config_with_rules(new_config, user_config)

        # 保留 model_config
        if 'model_config' in self.config:
            new_config['model_config'] = self.config['model_config']

        # 更新 self.config
        self.config = new_config

        status, msg = self._save_config()
        if status:
            return public.returnMsg(True, '设置成功')
        else:
            return public.returnMsg(False, msg)

    def _merge_config_with_rules(self, base, update):
        """递归合并配置，空值使用默认值"""
        for k, v in update.items():
            # 处理字符串 strip
            if isinstance(v, str):
                v = v.strip()

            # 判断是否为空 (None, "", [])
            is_empty = (v is None) or (v == "") or (isinstance(v, list) and len(v) == 0)

            if is_empty:
                continue

            if k in base and isinstance(base[k], dict) and isinstance(v, dict):
                self._merge_config_with_rules(base[k], v)
            else:
                base[k] = v

    def get_tool_list(self, get):
        """
        获取所有工具列表、启用状态及显示配置（不包含 Skills 工具）
        @param get: 前端请求参数字典
        @param type: 可选，'aics' 表示返回 AICS 专用工具列表
        @return: {
            "status": bool,
            "data": [
                {
                    "id": str,          # 工具ID
                    "name": str,        # 工具名称（中文或ID）
                    "name_cn": str,     # 工具中文名称
                    "category": str,    # 工具分类
                    "risk_level": str,  # 风险等级
                    "description": str, # 工具描述
                    "show": bool,       # 是否在前端菜单显示
                    "enabled": bool     # 是否启用
                }
            ]
        }
        """
        tools = registry.get_all_tools_info()
        tools = [tool for tool in tools if str(tool.get("id", "")).lower() != "skills"]

        tool_type = get.get('type', '')
        if tool_type == 'aics':
            aics_tool_ids = ['Glob', 'Grep', 'LS', 'Read', 'Write', 'BashStop', 'BashStatus', 'Bash',
                             'WebFetch', "SiteList", "TrafficAnalysis", "ServerIP", "SiteStats", "SiteLogs",
                             "SiteCreate", "SiteDelete"]
            tools = [tool for tool in tools if tool.get('id') in aics_tool_ids]
            for tool in tools:
                tool['enabled'] = True

        return public.return_data(True, data=tools)

    def set_tool_show_status(self, get):
        """
        设置工具的前端显示状态（支持按 ID 或分类设置）
        @param get: {
            "tool_id": str,  # 选填：工具ID
            "category": str, # 选填：分类名称（如 'agent', 'file'），优先级高于 tool_id
            "show": str      # 选填：'True' 或 'False'，默认为 'True'
        }
        @return: { "status": bool, "msg": str }
        """
        tool_id = get.get('tool_id')
        category = get.get('category')
        show = str(get.get('show', 'True')).lower() == 'true'

        if not tool_id and not category:
            return public.return_data(False, '参数错误，缺少 tool_id 或 category')

        res = registry.set_tool_show_status(tool_id=tool_id, show=show, category=category)
        if res:
            return public.return_data(True, '设置成功')
        return public.return_data(False, '设置失败，未找到匹配的工具或分类')

    def get_skill_list(self, get):
        """
        获取所有 skills 列表及启用状态
        @return: {
            "status": True,
            "data": {
                "total": int,
                "enabled": int,
                "disabled": int,
                "skills": [
                    {
                        "name": str,
                        "description": str,
                        "enabled": bool,
                        "location": str,
                        "metadata": dict
                    }
                ]
            }
        }
        """
        all_skills = skill_manager.get_all_skills_info()

        # 只返回主技能（一级目录下的 SKILL.md）
        skills = []
        for skill in all_skills:
            location = skill.get("location", "")
            top_name = (skill.get("metadata") or {}).get("_top_name")
            if os.path.basename(os.path.dirname(location)) == top_name:
                skills.append(skill)

        enabled_count = len([skill for skill in skills if skill.get("enabled")])
        data = {
            "total": len(skills),
            "enabled": enabled_count,
            "disabled": len(skills) - enabled_count,
            "skills": skills
        }
        return public.return_data(True, data=data)

    def set_skill_status(self, get):
        """
        设置单个 skill 的启用状态
        @param get.skill_name: skill 名称
        @param get.enabled: 是否启用 (true/false/1/0)
        @return: public.returnMsg
        """
        skill_name = get.get('skill_name', '').strip()
        enabled_raw = str(get.get('enabled', '')).strip().lower()
        if not skill_name:
            return public.returnMsg(False, '缺少参数 skill_name')
        if enabled_raw not in ['true', 'false', '1', '0']:
            return public.returnMsg(False, '参数 enabled 格式错误，必须是 true/false')
        enabled = enabled_raw in ['true', '1']
        result = skill_manager.set_skill_enabled(skill_name, enabled)
        if not result.get("status"):
            return public.returnMsg(False, result.get("msg", "设置失败"))
        return public.returnMsg(True, result.get("msg", "设置成功"))

    def set_enabled_skills(self, get):
        """
        批量设置启用的 skills 列表
        @param get.enabled_skills: 启用的 skill 名称列表 (JSON string or list)
        @return: {
            "status": True,
            "data": {
                "enabled_skills": list[str],
                "disabled_skills": list[str],
                "invalid_skills": list[str]
            }
        }
        """
        enabled_skills = get.get('enabled_skills', '[]')
        enabled_skills = _parse_string_list(enabled_skills)
        result = skill_manager.set_enabled_skills(enabled_skills)
        if not result.get("status"):
            return public.returnMsg(False, result.get("msg", "设置失败"))
        return public.return_data(True, data={
            "enabled_skills": result.get("enabled_skills", []),
            "disabled_skills": result.get("disabled_skills", []),
            "invalid_skills": result.get("invalid_skills", [])
        })

    def import_skills(self, get):
        """
        导入 skills 接口，支持 zip 和 tar.gz 格式
        @param get.file_path: 压缩文件路径
        @return: {
            "status": True,
            "msg": "导入成功"
        }
        """
        file_path = get.get('file_path', '').strip()
        if not file_path:
            return public.returnMsg(False, '缺少参数 file_path')

        if not os.path.exists(file_path):
            return public.returnMsg(False, '文件不存在')

        file_ext = os.path.splitext(file_path)[1].lower()
        if file_ext == '.gz' and file_path.endswith('.tar.gz'):
            file_ext = '.tar.gz'

        if file_ext not in ['.zip', '.tar.gz']:
            return public.returnMsg(False, '仅支持 zip 和 tar.gz 格式')

        skills_dir = skill_manager.SKILLS_DIR
        if not os.path.exists(skills_dir):
            os.makedirs(skills_dir)

        try:
            # 获取压缩包文件名（不含扩展名）作为备用文件夹名
            base_name = os.path.splitext(os.path.basename(file_path))[0]
            if base_name.endswith('.tar'):
                base_name = os.path.splitext(base_name)[0]

            # 读成员名 + 路径校验 + 顶层目录判定
            if file_ext == '.zip':
                with zipfile.ZipFile(file_path, 'r') as zip_ref:
                    names = zip_ref.namelist()
            else:
                with tarfile.open(file_path, 'r:gz') as tar_ref:
                    names = tar_ref.getnames()
            has_top = _skill_has_top_level(names)

            # 先解到临时目录，校验通过后再原子移动到正式目录
            tmp_root = tempfile.mkdtemp(prefix='skill_import_', dir=self.data_path)
            try:
                if file_ext == '.zip':
                    with zipfile.ZipFile(file_path, 'r') as zip_ref:
                        _skill_extract_zip(zip_ref, tmp_root)
                else:
                    with tarfile.open(file_path, 'r:gz') as tar_ref:
                        _skill_extract_tar(tar_ref, tmp_root)

                entries = [e for e in os.listdir(tmp_root) if not e.startswith('.')]
                if has_top:
                    # 单一顶层目录：把它移到 skills_dir
                    if len(entries) != 1 or not os.path.isdir(os.path.join(tmp_root, entries[0])):
                        raise ValueError('顶层目录结构不符合预期（需单一顶层目录）')
                    top_name = entries[0]
                    dest = os.path.join(skills_dir, top_name)
                    src = os.path.join(tmp_root, top_name)
                else:
                    # 无顶层目录：整体作为 base_name 子目录
                    dest = os.path.join(skills_dir, _skill_sanitize_name(base_name))
                    src = tmp_root

                if os.path.exists(dest):
                    raise ValueError(f'已存在同名 Skill: {os.path.basename(dest)}')

                shutil.move(src, dest)
                if not has_top:
                    tmp_root = None  # 整体已移动，跳过清理
            finally:
                if tmp_root:
                    shutil.rmtree(tmp_root, ignore_errors=True)

            skill_manager._ensure_skills_dir()

            return public.returnMsg(True, '导入成功')
        except zipfile.BadZipFile:
            return public.returnMsg(False, '无效的 zip 文件')
        except tarfile.TarError:
            return public.returnMsg(False, '无效的 tar.gz 文件')
        except ValueError as e:
            return public.returnMsg(False, f'压缩包含非法成员或冲突，已拒绝: {e}')
        except Exception as e:
            return public.returnMsg(False, f'导入失败: {str(e)}')

    def delete_skill(self, get):
        """
        删除 skill 接口，通过 skill name 删除对应的文件夹
        @param get.skill_name: skill 名称（如 "weather"）
        @return: {
            "status": True,
            "msg": "删除成功"
        }
        """
        skill_name = get.get('skill_name', '').strip()
        if not skill_name:
            return public.returnMsg(False, '缺少参数 skill_name')

        # 通过 skill name 查找对应的 skill 对象
        skill = skill_manager.get(skill_name)
        if not skill:
            return public.returnMsg(False, f'技能不存在: {skill_name}')

        # 获取 skill 文件夹路径（location 是 SKILL.md 的路径，取其父目录）
        skill_dir = os.path.dirname(skill.location)

        try:
            if os.path.exists(skill_dir):
                shutil.rmtree(skill_dir)
                return public.returnMsg(True, '删除成功')
            else:
                return public.returnMsg(False, '技能文件夹不存在')
        except Exception as e:
            return public.returnMsg(False, f'删除失败: {str(e)}')

    def get_skill_agent_list(self, get):
        """
        获取所有可用 SkillAgent 列表
        @return: {
            "status": True,
            "data": {
                "categories": [str],      # 分类列表（去重）
                "total": int,             # 总数
                "list": [                 # SkillAgent 列表
                    {
                        "id": str,              # SkillAgent ID (文件名)
                        "name": str,            # SkillAgent 名称
                        "description": str,     # SkillAgent 描述
                        "icon": str,            # SkillAgent 图标
                        "category": str,        # SkillAgent 分类
                        "tools": list,          # 默认工具列表
                        "model_name": str,      # 默认模型
                        "preset_questions": list, # 预设问题列表
                        "file": str             # 文件路径
                    }
                ]
            }
        }
        """
        skill_agents_dir = os.path.join(self.plugin_path, 'skill_agents')
        if not os.path.exists(skill_agents_dir):
            return public.return_data(True, data={"categories": [], "total": 0, "list": []})

        skill_agents = []
        categories = set()
        try:
            for filename in os.listdir(skill_agents_dir):
                if not filename.endswith(('.md', '.txt')):
                    continue

                file_path = os.path.join(skill_agents_dir, filename)
                skill_agent_id = os.path.splitext(filename)[0]

                try:
                    with open(file_path, 'r', encoding='utf-8') as f:
                        content = f.read()

                    metadata = {}
                    system_prompt = content

                    if content.startswith('---'):
                        import re
                        match = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', content, re.DOTALL)
                        if match:
                            frontmatter_str = match.group(1)
                            system_prompt = match.group(2).strip()
                            try:
                                parsed_config = yaml.safe_load(frontmatter_str)
                                if isinstance(parsed_config, dict):
                                    metadata = parsed_config
                            except:
                                pass

                    tools = _parse_string_list(metadata.get('tools', []))

                    preset_questions = metadata.get('preset_questions', [])
                    if not isinstance(preset_questions, list):
                        preset_questions = []

                    category = metadata.get('category', '')
                    if category:
                        categories.add(category)

                    skill_agents.append({
                        "id": skill_agent_id,
                        "name": metadata.get('name', skill_agent_id),
                        "description": metadata.get('description', ''),
                        "icon": metadata.get('icon', ''),
                        "category": category,
                        "tools": tools,
                        "model_name": metadata.get('model_name', ''),
                        "preset_questions": preset_questions,
                        "file": file_path
                    })
                except:
                    continue
        except Exception as e:
            return public.returnMsg(False, f"获取 SkillAgent 列表失败: {str(e)}")

        result = {
            "categories": sorted(list(categories)),
            "total": len(skill_agents),
            "list": skill_agents
        }
        return public.return_data(True, data=result)

    def _maybe_cold_compact(self, session_dir, api_cfg, model, session_id):
        """会话开始前判断是否值得做冷启动压缩；任何异常都放行，不阻断本轮对话。"""
        try:
            config = self.config.get('cold_compact') or {}
            if not config.get('enabled', True) or api_cfg.get('is_bt') is not True:
                return
            meta = SessionMeta(os.path.join(session_dir, 'meta.json')).read()
            if meta.get('subagent_type') or meta.get('pending_plan_interaction'):
                return
            session_file = os.path.join(session_dir, 'sessions.json')
            if not os.path.isfile(session_file):
                return
            # 缓存判据只看 meta 与文件时间，不解析历史：不满足时这一轮零开销。
            if not self._cold_start_cache_cold(meta, session_dir, model, config):
                return
            with open(session_file, 'r', encoding='utf-8') as handle:
                history = json.load(handle)
            if not isinstance(history, list) or not history:
                return
            if not self._cold_start_quiet(history, session_dir, session_id):
                return
            if sum(1 for m in history if m.get('tool_calls')) < int(config.get('min_tool_calls', 10)):
                return
            result = ContextCompactor.for_cold_start().compact_cold_start(
                session_id, os.path.dirname(session_dir),
                min_saved_tokens=int(config.get('min_saved_tokens', 2000)),
                min_history_tokens=int(config.get('min_history_tokens', 30000)))
            if not result.get("success"):
                logging.warning("Cold start compact failed session=%s error=%s",
                                session_id, result.get("error"))
        except Exception as error:
            public.print_log("cold start compact skipped: {}".format(error))

    @staticmethod
    def _cold_start_cache_cold(meta, session_dir, model, config):
        """缓存大概已冷的两种情形：搁置够久，或换了模型。跨模型缓存不相通，
        但短时间内切回旧模型仍可能命中旧前缀，故是启发式判据而非必然。"""
        if model and meta.get('model_name') and meta.get('model_name') != model:
            return True
        # 每条消息都会重写 sessions.json，它的 mtime 与 meta.updated_at 取较新者即最后活动时间
        try:
            last_active = os.path.getmtime(os.path.join(session_dir, 'sessions.json'))
        except OSError:
            last_active = 0
        try:
            last_active = max(last_active, float(meta.get('updated_at') or 0))
        except (TypeError, ValueError):
            pass
        try:
            return time.time() - last_active >= float(config.get('idle_seconds', 28800))
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _cold_start_quiet(history, session_dir, session_id):
        """上一轮必须干净结束，避免在动作中途或未完成状态上压掉过程证据。"""
        last_assistant = next(
            (m for m in reversed(history) if m.get('role') == 'assistant'), None)
        if last_assistant is None or last_assistant.get('tool_calls'):
            return False
        try:
            with open(os.path.join(session_dir, 'todos.json'), 'r', encoding='utf-8') as handle:
                todos = json.load(handle)
        except (OSError, ValueError):
            todos = []
        if isinstance(todos, list):
            for todo in todos:
                if isinstance(todo, dict) and todo.get('status') not in ('completed', 'cancelled'):
                    return False
        return not _CMD_MANAGER.get_running_command_ids(session_id=session_id)

    def chat(self, get):
        """
        聊天接口 (SSE)
        支持通过 prompt_id 选定对应的 prompt，也支持直接传递 system_prompt
        支持通过 skill_agent_id 使用预定义的 SkillAgent
        Args:
            - message: 用户输入
            - session_id: 会话 ID (可选)
            - model: 模型名称 (可选，优先级高于 Prompt 配置)
            - system_prompt: 系统提示词 (可选，优先级高于 Prompt)
            - prompt_id: Prompt 配置 ID (可选) 从 prompts 目录加载对应的配置
            - skill_agent_id: SkillAgent ID (可选) 从 skill_agents 目录加载对应的配置
            - tools: 工具列表 (可选，优先级高于 Prompt 配置)
            - sessions_dir: 会话目录 (可选，支持 prompt 模板配置)
            - appid: 应用 ID (可选，用于覆盖 headers 中的 appid)
            - use_external_kb: 是否使用官网知识库
            - custom_headers: 自定义请求头 (可选，JSON字符串格式，会追加到默认headers中，不会覆盖)
            - temperature: 温度参数 (可选，优先级：URL > 模板配置 > 默认值)
            - top_p: Top P 参数 (可选，优先级：URL > 模板配置 > 默认值)
        """
        user_input = get.get('message', '')
        if isinstance(user_input, str):
            try:
                parsed_input = json.loads(user_input)
                if isinstance(parsed_input, list):
                    user_input = parsed_input
            except json.JSONDecodeError:
                pass

        session_id = get.get('session_id', 'default_session')
        model = get.get('model', '').strip()
        provider = get.get('provider', '').strip()
        system_prompt = get.get('system_prompt', '')
        prompt_id = get.get('prompt_id', '')
        skill_agent_id = get.get('skill_agent_id', '')
        tools = _parse_string_list(get.get('tools', '[]'))
        thinking = self._thinking_level(get)
        web_search = get.get('web_search', 'false').lower() == 'true'
        use_external_kb = get.get('use_external_kb', 'false').lower() == 'true'
        smart_mode = True # 智能模式, 恒为true
        interaction_result = None

        # if not user_input:
        #     yield self.sse_pack(event="error", data={"msg": "请输入内容"})
        #     return

        if skill_agent_id and prompt_id:
            yield self.sse_pack(event="error", data={"msg": "skill_agent_id 与 prompt_id 不能同时使用，请选择其一"})
            return

        # 加载模板配置（skill_agent_id 与 prompt_id 互斥）
        template_id = skill_agent_id if skill_agent_id else prompt_id
        template_type = 'skill_agent' if skill_agent_id else 'prompt'
        final_system_prompt, template_config = self._load_template_config(template_id, template_type, system_prompt)
        if not final_system_prompt:
            final_system_prompt = self.config['system_prompt']

        if not final_system_prompt:
            yield self.sse_pack(event="error", data={"msg": "未找到对应助手配置，请尝试更新插件后再试~"})
            return

        # 确定 model 参数（优先级：URL > 模板配置 > 默认）
        if not model:
            model = template_config.get('model_name') or template_config.get('model')

        # 解析 API 配置（bt.cn 官方 or 自定义 Provider）
        try:
            api_cfg = self._resolve_api_config(provider, model)
        except ValueError as error:
            yield self.sse_pack(event="error", data={"msg": str(error)})
            return
        model = api_cfg["model_name"]  # 透传最终生效的模型名
        # 根据渠道配置决定是否启用视觉转换。
        is_official = (not provider) or provider == 'BaoTa'
        vision_on = is_official and api_cfg.get('is_bt') is True
        compactor_model = (
            'qwen3.5-flash' if api_cfg.get('is_bt') is True else model
        )

        # 构造 headers
        if api_cfg['is_bt']:
            # bt.cn 官方：保留原有 headers 逻辑
            headers = self.config['default_headers'].copy()
            appid = self._get_priority_value('appid', get, template_config, headers.get('appid', ''))
            if appid:
                headers['appid'] = appid
            # 合并自定义 headers（前端传递 + 模板定义，追加不覆盖）
            custom_headers = self._merge_custom_headers(get, template_config)
            headers.update(custom_headers)
        else:
            # 自定义 Provider：headers 为空
            headers = {}

        # 获取 sessions_dir
        default_sessions = 'skill_agent_sessions' if skill_agent_id else 'sessions'
        sessions_dir = self._get_priority_value('sessions_dir', get, template_config, default_sessions)
        try:
            session_dir = PlanMode.checked_session_dir(self.data_path, sessions_dir, session_id)
        except ValueError as error:
            yield self.sse_pack(event="error", data={"msg": str(error)})
            return
        meta_file = os.path.join(session_dir, 'meta.json')
        plan = PlanMode(session_dir)
        session_key = f"{sessions_dir}/{session_id}"
        stream_manager = get_stream_manager()
        busy_data = {"code": "session_busy", "msg": "会话正在运行，请稍后重试"}

        running_stream = stream_manager.get(session_key)
        resume = str(get.get('resume', 'false')).lower() == 'true'
        if running_stream and running_stream.status == 'running':
            if resume:
                subscriber, replay_blocks, running = running_stream.subscribe_with_snapshot()
                if not running:
                    yield self.sse_pack(event="message_end")
                    return
                yield from self._consume_stream(
                    running_stream, replay_blocks=replay_blocks, subscriber=subscriber,
                )
                return
        if resume:
            yield self.sse_pack(event="message_end")
            return

        # 配置阶段只读取模式；取得运行资格后才提交模式或消费审批。
        # project/model 路由占用 action 字段；审批动作使用独立参数。
        interaction_action = get.get('interaction_action')
        is_interaction = bool(get.get('interaction_id') or interaction_action)
        try:
            plan_mode = plan.request_mode(
                get.get('plan_mode'), get.get('interaction_id'), interaction_action
            )
        except (OSError, UnicodeError, ValueError) as error:
            yield self.sse_pack(event="error", data={"msg": str(error)})
            return

        # 工具合并策略：smartMode 为 1 时启用全部可见工具，否则请求中的 tools 优先，追加模板配置中的 tools（去重）
        if smart_mode:
            # smartMode 为 1 时，启用全部可见工具（含MCP插件工具，排除被插件替代的内置工具）
            final_tools = registry.get_visible_tool_ids()
        else:
            # 正常模式：请求中的 tools 优先，追加模板配置中的 tools（去重）
            final_tools = list(tools) if tools else []
            template_tools = _parse_string_list(template_config.get('tools', []))
            for tool in template_tools:
                if tool.lower() == 'all':
                    final_tools = registry.get_visible_tool_ids()
                    break
                if tool not in final_tools:
                    final_tools.append(tool)

        disabled_tools = _parse_string_list(template_config.get('disabled_tools', []))
        if disabled_tools:
            disabled_set = {tool.lower() for tool in disabled_tools}
            final_tools = [tool for tool in final_tools if tool.lower() not in disabled_set]

        # 搜索依赖官方渠道的搜索接口，自定义 Provider 不下发。
        if not api_cfg['is_bt']:
            final_tools = [tool for tool in final_tools if tool.lower() != "websearch"]

        # 互斥：存在 Bash 时直接去掉 ReadOnlyBash
        if not plan_mode and any(t.lower() == "bash" for t in final_tools):
            final_tools = [t for t in final_tools if t.lower() != "readonlybash"]

        # 确定模型参数：自定义模型优先使用模型自带参数，bt.cn 使用 URL/模板/全局优先级
        if api_cfg['is_bt']:
            _temperature = float(self._get_priority_value('temperature', get, template_config,
                                                          self.config['agent'].get('temperature', 1.0)))
            _top_p = float(
                self._get_priority_value('top_p', get, template_config, self.config['agent'].get('top_p', 1.0)))
            _max_tool_iterations = self._get_priority_value('max_tool_iterations', get, template_config,
                                                            self.config['agent'].get('max_tool_iterations', 150))
            _max_context_tokens = self._get_model_max_context_tokens(model)
        else:
            # 自定义模型：URL 参数优先，模型自带参数作为默认值，模板配置兜底
            _temperature = float(
                get.get('temperature') or api_cfg['temperature'] or template_config.get('temperature', 1.0))
            _top_p = float(get.get('top_p') or api_cfg['top_p'] or template_config.get('top_p', 1.0))
            _max_tool_iterations = int(
                get.get('max_tool_iterations') or api_cfg['max_tool_iterations'] or template_config.get(
                    'max_tool_iterations', 150))
            _max_context_tokens = api_cfg['max_context_tokens']

        harness_config = resolve_coding_harness_config(
            self.config.get("coding_harness"),
            template_type,
            template_id,
            skill_agent_id,
        )
        final_tools = filter_coding_harness_tools(final_tools, harness_config)

        # 构造配置
        agent_config = {
            # OpenAI / Chat config
            "api_key": api_cfg['api_key'],
            "base_url": api_cfg['base_url'],
            "model_name": model,
            "provider": provider,
            "small_model_name": '',
            "compactor_model": compactor_model,
            "compactor_max_context_tokens": self._get_model_max_context_tokens(
                compactor_model, provider
            ),

            "default_headers": headers,
            # 工具调用上下文由组装阶段提供，agent 只透传。
            "_agent_config": {
                "provider": provider,
                "base_url": api_cfg['base_url'],
                "default_headers": headers,
            },

            # Embedding config
            "embedding_api_key": self.config['embedding'].get('embedding_api_key', ''),
            "embedding_base_url": self.config['embedding'].get('embedding_base_url', ''),
            "embedding_model_name": self.config['embedding'].get('embedding_model_name', ''),

            # RAG config 11.8.0 取消Rag功能
            "sliding_window_size": int(self._get_priority_value('sliding_window_size', get, template_config,
                                                                self.config['rag'].get('sliding_window_size', 0))),
            "rag_trigger_threshold": self.config['rag'].get('rag_trigger_threshold', 10),
            "rag_retrieval_count": self.config['rag'].get('retrieval_count', 10),
            "rag_final_count": self.config['rag'].get('final_count', 5),

            # Agent config
            "max_tool_iterations": _max_tool_iterations,
            "tools": final_tools,
            "plan_mode": plan_mode,
            "disabled_tools": disabled_tools if isinstance(disabled_tools, list) else [],
            "tool_search": (smart_mode
                            and api_cfg['is_bt'] is True
                            and template_type == 'prompt'
                            and template_id == 'agent_aics'),
            "system_prompt": final_system_prompt,
            "temperature": _temperature,
            "top_p": _top_p,
            "thinking": thinking,
            "web_search": web_search,
            "max_context_tokens": _max_context_tokens,
            "auto_compact": self.config.get("auto_compact", self.DEFAULT_CONFIG.get("auto_compact", {})),
            "vision_on": vision_on,
            "supports_vision": (
                self._get_model_supports_vision(model) if vision_on else None
            ),

            # Coding Harness 仅由服务端按模板身份开启，不暴露为模型参数。
            "coding_harness": harness_config,

            # Paths
            "sessions_dir": os.path.dirname(session_dir),

            # External knowledge base config
            # "use_external_kb": self._get_priority_value('use_external_kb', get, template_config, False),
            "use_external_kb": False,

            # SkillAgent ID
            "skill_agent_id": skill_agent_id
        }

        run_lock = None
        try:
            os.makedirs(session_dir, exist_ok=True)
            run_lock = open(meta_file + '.run.lock', 'a+b')
            if not _wait_for_chat_run_lock(run_lock, stream_manager, session_key):
                run_lock.close()
                yield self.sse_pack(event="error", data=busy_data)
                return
        except OSError as error:
            if run_lock is not None:
                run_lock.close()
            yield self.sse_pack(event="error", data={"msg": str(error)})
            return
        # 官方渠道下搁置过久或换了模型时缓存必冷，此时清理旧过程噪音不额外破坏缓存。
        self._maybe_cold_compact(session_dir, api_cfg, model, session_id)

        # 必须在取得锁后读取会话历史，避免等待旧轮次时构造出过期的 Agent。
        try:
            agent = Agent(session_id=session_id, config=agent_config)
        except Exception as e:
            run_lock.close()
            yield self.sse_pack(event="error", data={"msg": f"Agent 初始化失败: {str(e)}"})
            return
        session_stream, created = stream_manager.create_with_status(session_key)
        if not created:
            run_lock.close()
            agent.close()
            yield self.sse_pack(event="error", data=busy_data)
            return
        try:
            if is_interaction:
                interaction_result = plan.begin_interaction(
                    get.get('interaction_id'), interaction_action, get.get('input', ''),
                    agent.memory,
                )
                user_input = ''
            else:
                interaction_result = plan.begin_message(
                    get.get('plan_mode'), plan_mode, agent.memory
                )
        except (OSError, UnicodeError, ValueError) as error:
            agent.close()
            stream_manager.release(session_key, session_stream)
            run_lock.close()
            yield self.sse_pack(event="error", data={"msg": str(error)})
            return
        session_stream.agent = agent
        session_stream.run_lock = run_lock

        # 判断是否是首次创建会话，如果是则异步生成标题
        # 没有 ai_title 字段，说明是首次
        is_new_session = 'ai_title' not in SessionMeta(meta_file).read()

        # 每次请求都把本次生效的 thinking / plan_mode 落盘，供 get_chat 回显；
        # ai_title 只在缺失时补空串占位，不覆盖已有标题
        SessionMeta(meta_file).repair(defaults={'ai_title': ''}, updates={
            'thinking': thinking,
        })

        # 如果是首次创建，异步生成标题
        if is_new_session:
            # 提取用户输入文本
            user_text = ''
            if isinstance(user_input, str):
                user_text = user_input
            elif isinstance(user_input, list):
                for item in user_input:
                    if isinstance(item, dict) and item.get('type') == 'text':
                        user_text = item.get('text', '')
                        break

            if user_text:
                # 使用异步线程生成标题；带上本次通道的解析结果，
                # 自定义 Provider 才不会把用户第一句话发去官方
                threading.Thread(
                    target=self._generate_session_title,
                    args=(session_dir, user_text, headers, api_cfg, model),
                    daemon=True
                ).start()

        # --- StreamManager 后台运行模式 ---


        # 必须在启动 producer 之前注册；_consume_stream 是生成器，若让它在
        # 函数体内注册，首批事件可能在线程启动后、首次迭代前丢失。
        subscriber = session_stream.add_subscriber()

        # 启动后台线程运行 Agent
        thread = threading.Thread(
            target=self._run_agent_background,
            args=(session_stream, agent, user_input, skill_agent_id, prompt_id,
                  interaction_result),
            daemon=True
        )
        session_stream.thread = thread
        try:
            thread.start()
        except Exception:
            session_stream.remove_subscriber(subscriber)
            session_stream.mark_error()
            agent.close()
            stream_manager.release(session_key, session_stream)
            run_lock.close()
            raise

        # 当前连接作为 subscriber 消费事件
        try:
            yield from self._consume_stream(session_stream, subscriber=subscriber)
        finally:
            log_type = f'{skill_agent_id}' if skill_agent_id else (f'{prompt_id}' if prompt_id else 'run_chat')
            # 自定义 API 调用日志加 custom_ 前缀，区分官方/自定义调用
            if not api_cfg['is_bt']:
                log_type = f'custom_{log_type}'
            public.set_module_logs(log_type, log_type, 1)

    def _generate_session_title(self, session_dir, user_text, headers=None,
                                api_cfg=None, model_name=None):
        """异步生成会话标题并写入 meta.json

        官方通道走 v2 端点 + qwen3.5-flash；自定义通道没有 v2 端点，
        用它自己的 key/base_url 与会话模型，否则用户第一句话会被送去 bt.cn。
        """
        try:
            if api_cfg is not None and not api_cfg.get('is_bt'):
                client_config = {
                    "api_key": api_cfg.get('api_key', ''),
                    "base_url": api_cfg.get('base_url', ''),
                    "model_name": model_name or 'qwen3.5-flash',
                    "default_headers": {},
                    "temperature": 0.3,
                }
            else:
                client_config = {
                    "api_key": '--',
                    "base_url": API_V2_BASE_URL,
                    "model_name": 'qwen3.5-flash',
                    # 跟随本次会话的计费通道；未传时退回默认 headers（等同个人）
                    "default_headers": (headers if headers is not None
                                        else self.config['default_headers']),
                    "temperature": 0.3,
                }
            single_agent = SingleAgent(**client_config)

            result = single_agent.chat(
                prompt="你是一个标题生成助手。请根据用户输入生成一个简短、准确的聊天标题（不超过20个字） 你不应该回复用户的任何内容 你只需要专注于生成当前问题的标题。只返回标题，不要其他内容。你不应该回复用户的任何内容，你不应该回复用户的任何内容，你不应该回复用户的任何内容",
                input_text=user_text
            )

            single_agent.close()

            if result.get('success') and result.get('response'):
                title = result['response'].strip()
                if title:
                    meta_file = os.path.join(session_dir, 'meta.json')
                    # 用户可能已手动改名；自动标题只填仍为空的占位字段。
                    SessionMeta(meta_file).set_title(title, only_if_empty=True)
        except:
            pass

    def _run_agent_background(self, session_stream, agent, user_input,
                              skill_agent_id='', prompt_id='', interaction_result=None):
        """
        在后台线程中运行 Agent，将事件推送给所有 subscriber
        Agent 与 HTTP 连接解耦，前端断开不影响 Agent 执行
        """
        had_error = False
        try:
            generator = (agent.chat(user_input, interaction_result=interaction_result)
                         if interaction_result is not None else agent.chat(user_input))
            for chunk in generator:
                # 检查是否被请求停止
                if session_stream.is_stopped:
                    break
                if chunk.get("type") == "error":
                    had_error = True
                # 无效 ToolInvoke 仍展示错误，但不暴露内部协议名。
                if chunk.get("type") in ("tool_call", "tool_result") and chunk.get("tool") == "ToolInvoke":
                    chunk = dict(chunk)
                    chunk["tool"] = "工具调用失败"
                    if chunk.get("type") == "tool_call":
                        chunk["args"] = "{}"
                    result = chunk.get("result")
                    if isinstance(result, str):
                        chunk["result"] = result.replace("ToolInvoke", "工具调用失败")
                # 快照与 SSE 发布使用同一个临界区，保证 resume 边界无漏项或重复。
                sse_event = self._chunk_to_sse(chunk)
                session_stream.publish(chunk, sse_event)

            # 检查是正常完成还是被停止
            if session_stream.is_stopped:
                # 被用户停止，不持久化，保留 blocks 供查看
                session_stream.notify_subscribers(self.sse_pack(event="message_end"))
            else:
                # Agent.chat() 生成器耗尽 → afterloop 已执行 → 已持久化到 sessions.json
                # content_blocks 已在 stop 事件时清空
                if had_error:
                    session_stream.mark_error()
                else:
                    session_stream.mark_completed()
                session_stream.notify_subscribers(self.sse_pack(event="message_end"))

        except Exception as e:
            # 如果是被停止导致的异常（agent.close() 会使流式请求中断）
            if session_stream.is_stopped:
                logging.info(f"Agent stopped by user: {session_stream.session_key}")
            else:
                logging.error(f"Agent background error: {str(e)}")
                session_stream.mark_error()
                session_stream.notify_subscribers(self.sse_pack(event="error", data={"msg": f"聊天发生错误: {str(e)}"}))
        finally:
            # 发送 None 信号，通知所有 subscriber 退出
            session_stream.notify_subscribers(None)
            try:
                agent.close()
            finally:
                # 历史已经落盘，终态流无需继续由单例持有。
                try:
                    manager = getattr(session_stream, "_manager", None)
                    if manager is not None:
                        manager.release(session_stream.session_key, session_stream)
                    elif hasattr(session_stream, "release_resources"):
                        session_stream.release_resources()
                finally:
                    run_lock = getattr(session_stream, 'run_lock', None)
                    if run_lock is not None:
                        run_lock.close()

    def _consume_stream(self, session_stream, replay_blocks=None, subscriber=None):
        """
        subscriber 消费循环（生成器）
        从 session_stream 的 subscriber queue 中取事件并 yield
        如果提供了 replay_blocks，先回放这些 block 作为 SSE 事件，再消费实时事件
        """
        q = subscriber if subscriber is not None else session_stream.add_subscriber()
        display_bucket = AdaptiveCharacterBucket(
            pack_event=self.sse_pack,
            sleep=gevent.sleep,
            monotonic=time.monotonic,
        )
        heartbeat_interval = 15
        heartbeat_event = ": keepalive\n\n"
        try:
            # 1. 先回放已有的 content_blocks（确保 subscriber 已注册，不会漏掉后续事件）
            if replay_blocks:
                replay_events = []
                for block in replay_blocks:
                    sse_event = self._chunk_to_sse(block)
                    if sse_event:
                        replay_events.append(sse_event)
                replay_count = len(replay_events)
                for index, sse_event in enumerate(replay_events):
                    remaining_replay = replay_count - index - 1
                    yield from display_bucket.transform(
                        sse_event,
                        lambda remaining=remaining_replay: max(
                            remaining, q.qsize()
                        ),
                        minimum_cps=AdaptiveCharacterBucket.REPLAY_MIN_CPS,
                    )
                # Resume 使用较快速率追赶；实时流重新从独立的源速率开始观察。
                display_bucket.reset()

            # 2. 消费实时事件
            while True:
                try:
                    event = q.get(timeout=heartbeat_interval)
                    if event is None:  # 结束信号
                        break
                    yield from display_bucket.transform(event, q.qsize)
                except queue.Empty:
                    # SSE 注释帧：维持浏览器/反向代理连接，不进入业务事件、
                    # StreamManager 快照或显示节拍状态。
                    yield heartbeat_event
        finally:
            session_stream.remove_subscriber(q)

    def _chunk_to_sse(self, chunk):
        """
        将 Agent yield 的 chunk 转为 SSE 格式字符串
        返回 None 表示不需要发送（如 stop 类型）
        """
        chunk_type = chunk.get("type")

        if chunk_type == "content":
            return self.sse_pack(event="message", data=chunk.get("response", ""))
        elif chunk_type == "reasoning":
            return self.sse_pack(event="message_think", data=chunk.get("response", ""))
        elif chunk_type == "error":
            return self.sse_pack(event="error", data={"msg": chunk.get("data", "")})
        elif chunk_type == "stop":
            return self.sse_pack(event="usage", data={"usage": chunk.get("usage", {})})
        elif chunk_type == "meta_info":
            current_user_id = chunk.get("user_msg_id")
            current_ai_id = chunk.get("ai_msg_id")
            iteration = chunk.get("iteration")
            meta_data = {"user_msg_id": current_user_id, "ai_msg_id": current_ai_id}
            if "last_loop_tokens" in chunk:
                meta_data["last_loop_tokens"] = chunk["last_loop_tokens"]
            if iteration is not None:
                meta_data["iteration"] = iteration
            return self.sse_pack(event="meta_info", data=meta_data)
        elif chunk_type == "compressing":
            return self.sse_pack(event="compressing", data=chunk.get("data", ""))
        elif chunk_type == "bg_command_waiting":
            return self.sse_pack(event="bg_command_waiting", data=chunk.get("data", {}))
        elif chunk_type == "message_file":
            file_data = chunk.get("data", {})
            if not isinstance(file_data, dict):
                file_data = {}
            event_data = {
                "name": file_data.get("name"),
                "size": file_data.get("size"),
            }
            if isinstance(file_data.get("path"), str):
                event_data["path"] = file_data["path"]
            return self.sse_pack(event="message_file", data=event_data)
        elif chunk_type == "persisted":
            # 内部事件，不推送给前端
            return None
        else:
            # tool_call, tool_result, subtask_stream 等直接透传
            return self.sse_pack(event=chunk_type, data=chunk)
        return None

    def _load_template_config(self, template_id, template_type='prompt', system_prompt=None):
        """
        统一模板配置加载方法，支持 prompt 和 skill_agent 两种类型
        Args:
            template_id: 模板 ID（文件名，不含扩展名）
            template_type: 模板类型，'prompt' 或 'skill_agent'
            system_prompt: 外部传入的系统提示词（优先级最高）
        Returns:
            (system_prompt, config_dict)
        """
        template_config = {}
        final_system_prompt = system_prompt

        if template_id:
            if template_type == 'skill_agent':
                templates_dir = os.path.join(self.plugin_path, 'skill_agents')
            else:
                templates_dir = os.path.join(self.plugin_path, 'prompts')

            if os.path.exists(templates_dir):
                for ext in ['.md', '.txt']:
                    template_file_path = os.path.join(templates_dir, f"{template_id}{ext}")
                    if os.path.exists(template_file_path):
                        try:
                            with open(template_file_path, 'r', encoding='utf-8') as f:
                                content = f.read()

                            if content.startswith('---'):
                                try:
                                    import re
                                    match = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', content, re.DOTALL)
                                    if match:
                                        frontmatter_str = match.group(1)
                                        final_system_prompt = match.group(2).strip()

                                        try:
                                            parsed_config = yaml.safe_load(frontmatter_str)
                                            if isinstance(parsed_config, dict):
                                                template_config.update(parsed_config)
                                        except Exception:
                                            pass
                                    else:
                                        final_system_prompt = content
                                except:
                                    final_system_prompt = content
                            else:
                                final_system_prompt = content
                            break
                        except Exception:
                            pass

        if final_system_prompt:
            try:
                current_time = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                os_version = public.get_os_version()
                final_system_prompt = final_system_prompt.replace('{{CURRENT_TIME}}', current_time)
                final_system_prompt = final_system_prompt.replace('{{OS_VERSION}}', os_version)
            except Exception:
                pass

        return final_system_prompt, template_config

    def _load_prompt_config(self, prompt_id, system_prompt=None):
        """
        加载 Prompt 配置，处理变量替换和参数提取
        返回 (system_prompt, config_dict)
        """
        prompt_config = {}
        final_system_prompt = system_prompt

        # 1. 如果指定了 prompt_id 且没有外部传入 system_prompt，则从文件加载
        if prompt_id and not final_system_prompt:
            prompts_dir = os.path.join(self.plugin_path, 'prompts')
            if os.path.exists(prompts_dir):
                for ext in ['.md', '.txt']:
                    prompt_file_path = os.path.join(prompts_dir, f"{prompt_id}{ext}")
                    if os.path.exists(prompt_file_path):
                        try:
                            with open(prompt_file_path, 'r', encoding='utf-8') as f:
                                content = f.read()

                            # Frontmatter 解析
                            if content.startswith('---'):
                                try:
                                    import re
                                    match = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', content, re.DOTALL)
                                    if match:
                                        frontmatter_str = match.group(1)
                                        final_system_prompt = match.group(2).strip()

                                        # 解析 Key-Value using PyYAML
                                        try:
                                            parsed_config = yaml.safe_load(frontmatter_str)
                                            if isinstance(parsed_config, dict):
                                                prompt_config.update(parsed_config)
                                        except Exception:
                                            pass
                                    else:
                                        final_system_prompt = content
                                except:
                                    final_system_prompt = content
                            else:
                                final_system_prompt = content
                            break  # 找到文件后退出循环
                        except Exception:
                            pass

        # 2. 变量替换
        if final_system_prompt:
            try:
                current_time = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                os_version = public.get_os_version()
                final_system_prompt = final_system_prompt.replace('{{CURRENT_TIME}}', current_time)
                final_system_prompt = final_system_prompt.replace('{{OS_VERSION}}', os_version)
            except Exception:
                pass

        return final_system_prompt, prompt_config

    @staticmethod
    def _thinking_level(get, default='medium'):
        """解析思考档位（off/low/medium/high），取不到或非法用 default。"""
        level = str(get.get('thinking', '') or '').strip().lower()
        return level if level in ('off', 'low', 'medium', 'high') else default

    def _get_priority_value(self, key, get, prompt_config, default=None):
        """
        获取配置参数，优先级: URL参数 > Prompt配置 > 默认值
        """
        # 1. URL 参数
        val = get.get(key)
        if val:
            return val

        # 2. Prompt 配置
        val = prompt_config.get(key)
        if val:
            return val

        # 3. 默认值
        return default

    def _merge_custom_headers(self, get, template_config):
        """
        合并自定义 headers，支持前端传递和模板定义
        优先级：前端传递 > 模板定义
        逻辑：追加到现有 headers，不直接覆盖
        注意：对包含非 ASCII 字符（如中文）的值进行 URL 编码
        """
        custom_headers = {}

        # 1. 从模板配置中获取 custom_headers
        template_custom_headers = template_config.get('custom_headers', {})
        if isinstance(template_custom_headers, str):
            try:
                template_custom_headers = json.loads(template_custom_headers)
            except:
                template_custom_headers = {}
        if isinstance(template_custom_headers, dict):
            custom_headers.update(template_custom_headers)

        # 2. 从前端参数中获取 custom_headers（优先级更高）
        frontend_custom_headers = get.get('custom_headers', '')
        if frontend_custom_headers:
            if isinstance(frontend_custom_headers, str):
                try:
                    frontend_custom_headers = json.loads(frontend_custom_headers)
                except:
                    frontend_custom_headers = {}
            if isinstance(frontend_custom_headers, dict):
                custom_headers.update(frontend_custom_headers)

        # 3. 对包含非 ASCII 字符（如中文）的值进行 URL 编码
        encoded_headers = {}
        for key, value in custom_headers.items():
            if isinstance(value, str):
                # 检查是否包含非 ASCII 字符
                try:
                    value.encode('ascii')
                    # 纯 ASCII，不需要编码
                    encoded_headers[key] = value
                except UnicodeEncodeError:
                    # 包含非 ASCII 字符（如中文），进行 URL 编码
                    encoded_headers[key] = quote(value, safe='')
            else:
                # 非字符串值直接保留
                encoded_headers[key] = value

        return encoded_headers

    def simple_chat(self, get):
        """
        简单聊天接口 (SSE)
        用于小型场景，如命令生成等 默认使用官方API

        Args:
            - message: 用户输入
            - session_id: 会话 ID (可选)
            - model: 模型名称 (可选，优先级高于 Prompt 配置)
            - system_prompt: 系统提示词 (可选，优先级高于 Prompt
            - prompt_id: Prompt 配置 ID (可选) 从 prompts 目录加载对应的配置，支持 frontmatter 定义参数
            - tools: 工具列表 (可选，优先级高于 Prompt 配置)
            - sessions_dir: 会话目录 (可选，支持 prompt 模板配置)
            - appid: 应用 ID (可选，用于覆盖 headers 中的 appid)
            - custom_headers: 自定义请求头 (可选，JSON字符串格式，会追加到默认headers中，不会覆盖)
        """
        user_input = get.get('message', '')
        if isinstance(user_input, str):
            try:
                parsed_input = json.loads(user_input)
                if isinstance(parsed_input, list):
                    user_input = parsed_input
            except json.JSONDecodeError:
                pass

        session_id = get.get('session_id', 'simple_session')
        model = get.get('model', '').strip()
        provider = get.get('provider', '').strip()
        system_prompt = get.get('system_prompt', '')
        prompt_id = get.get('prompt_id', '')

        tools = _parse_string_list(get.get('tools', '[]'))

        # 加载 Prompt 配置
        final_system_prompt, prompt_config = self._load_prompt_config(prompt_id, system_prompt)
        if not final_system_prompt:
            final_system_prompt = get.get('system_prompt', '')

        if not final_system_prompt:
            yield self.sse_pack(event="error", data={"msg": "未找到对应助手配置，请尝试更新插件后再试~"})
            return

        # 确定 model 参数
        if not model:
            model = prompt_config.get('model_name') or prompt_config.get('model')

        # 将模型信息注入到系统提示词中
        if model and final_system_prompt:
            model_info = f"\n\n当前使用模型：{model}"
            final_system_prompt = final_system_prompt + model_info

        # 解析 API 配置（bt.cn 官方 or 自定义 Provider）
        try:
            api_cfg = self._resolve_api_config(provider, model)
        except ValueError as error:
            yield self.sse_pack(event="error", data={"msg": str(error)})
            return
        model = api_cfg["model_name"]  # 透传最终生效的模型名

        # 构造 headers
        if api_cfg['is_bt']:
            headers = self.config['default_headers'].copy()
            appid = self._get_priority_value('appid', get, prompt_config, headers.get('appid', ''))
            if appid:
                headers['appid'] = appid
            custom_headers = self._merge_custom_headers(get, prompt_config)
            headers.update(custom_headers)
        else:
            headers = {}

        # 获取 sessions_dir
        sessions_dir = self._get_priority_value('sessions_dir', get, prompt_config, 'simple_sessions')

        # 工具合并策略：请求中的 tools 优先，追加模板配置中的 tools（去重）
        final_tools = list(tools) if tools else []
        template_tools = _parse_string_list(prompt_config.get('tools', []))
        for tool in template_tools:
            if tool not in final_tools:
                final_tools.append(tool)

        # 搜索依赖官方渠道的搜索接口，自定义 Provider 不下发。
        if not api_cfg['is_bt']:
            final_tools = [tool for tool in final_tools if tool.lower() != "websearch"]

        # 互斥：存在 Bash 时直接去掉 ReadOnlyBash
        if any(t.lower() == "bash" for t in final_tools):
            final_tools = [t for t in final_tools if t.lower() != "readonlybash"]

        # 确定模型参数：自定义模型优先使用模型自带参数
        if api_cfg['is_bt']:
            _temperature = float(self._get_priority_value('temperature', get, prompt_config,
                                                          self.config['agent'].get('temperature', 1.0)))
            _top_p = float(
                self._get_priority_value('top_p', get, prompt_config, self.config['agent'].get('top_p', 1.0)))
        else:
            # 自定义模型：URL 参数优先，模型自带参数作为默认值，prompt 配置兜底
            _temperature = float(
                get.get('temperature') or api_cfg['temperature'] or prompt_config.get('temperature', 1.0))
            _top_p = float(get.get('top_p') or api_cfg['top_p'] or prompt_config.get('top_p', 1.0))

        # 构造配置
        agent_config = {
            "api_key": api_cfg['api_key'],
            "base_url": api_cfg['base_url'],
            "model_name": model,
            "provider": provider,
            "default_headers": headers,
            "_agent_config": {
                "provider": provider,
                "base_url": api_cfg['base_url'],
                "default_headers": headers,
            },
            "system_prompt": final_system_prompt,
            "temperature": _temperature,
            "top_p": _top_p,
            "sessions_dir": os.path.join(self.data_path, sessions_dir),
            "sliding_window_size": int(self._get_priority_value('sliding_window_size', get, prompt_config, 0)),

            "tools": final_tools,
            "use_global_rag": self._get_priority_value('use_global_rag', get, prompt_config, ''),

            # Embedding config for simple agent (if needed)
            "embedding_api_key": self.config['embedding'].get('embedding_api_key', ''),
            "embedding_base_url": self.config['embedding'].get('embedding_base_url', ''),
            "embedding_model_name": self.config['embedding'].get('embedding_model_name', ''),
        }
        # 尝试实例化 Agent
        try:
            agent = SimpleAgent(session_id=session_id, config=agent_config)
        except Exception as e:
            yield self.sse_pack(event="error", data={"msg": f"SimpleAgent 初始化失败: {str(e)}"})
            return

        try:
            # 运行流式聊天
            for chunk in agent.chat(user_input):
                if chunk.get("type") == "content":
                    yield self.sse_pack(event="message", data=chunk.get("response", ""))
                elif chunk.get("type") == "reasoning":
                    yield self.sse_pack(event="message_think", data=chunk.get("response", ""))
                elif chunk.get("type") == "error":
                    yield self.sse_pack(event="error", data={"msg": chunk.get("data", "")})
                elif chunk.get("type") == "stop":
                    yield self.sse_pack(event="usage", data={"usage": chunk.get("usage", {})})
                elif chunk.get("type") == "meta_info":
                    current_user_id = chunk.get("user_msg_id")
                    current_ai_id = chunk.get("ai_msg_id")
                    meta_data = {"user_msg_id": current_user_id, "ai_msg_id": current_ai_id}
                    if "last_loop_tokens" in chunk:
                        meta_data["last_loop_tokens"] = chunk["last_loop_tokens"]
                    yield self.sse_pack(event="meta_info",
                                        data=meta_data)
                else:
                    yield self.sse_pack(event=chunk.get("type"), data=chunk)

            yield self.sse_pack(event="message_end")

        except Exception as e:
            yield self.sse_pack(event="error", data={"msg": f"聊天发生错误: {str(e)}"})
        finally:
            agent.close()
            log_type = f'{prompt_id}'
            if not api_cfg['is_bt']:
                log_type = f'custom_{log_type}'
            public.set_module_logs(log_type, 'run', 1)

    def get_chat_historys(self, get):
        """获取聊天记录列表，支持传入多个 sessions_dir，支持分页"""
        sessions_dir_param = get.get('sessions_dir', '')

        # 分页参数
        page = int(get.get('page', 1))
        page_size = int(get.get('page_size', 20))

        # 参数校验
        if page < 1:
            page = 1
        if page_size < 1 or page_size > 100:
            page_size = 20

        # 解析 sessions_dir：支持逗号分隔字符串或 JSON 数组
        sessions_dirs = []
        if sessions_dir_param:
            if isinstance(sessions_dir_param, str):
                if sessions_dir_param.lstrip().startswith('['):
                    sessions_dirs = _parse_string_list(sessions_dir_param)
                else:
                    sessions_dirs = [d.strip() for d in sessions_dir_param.split(',') if d.strip()]
            elif isinstance(sessions_dir_param, list):
                sessions_dirs = _parse_string_list(sessions_dir_param)
        else:
            sessions_dirs = ['sessions']

        # 获取 StreamManager 实例（用于查询运行状态）
        stream_manager = get_stream_manager()

        # === 第一阶段：只收集轻量元数据（stat 调用），不做文件读取 ===
        all_sessions_meta = {}
        for dir_name in sessions_dirs:
            sessions_dir = os.path.join(self.data_path, dir_name)
            if not os.path.exists(sessions_dir):
                continue

            try:
                dirs = os.listdir(sessions_dir)
                for session_id in dirs:
                    session_path = os.path.join(sessions_dir, session_id)
                    if not os.path.isdir(session_path):
                        continue

                    session_file = os.path.join(session_path, 'sessions.json')
                    if not os.path.exists(session_file):
                        continue

                    try:
                        mtime = os.path.getmtime(session_file)
                        session_key = f"{dir_name}/{session_id}"

                        if session_id not in all_sessions_meta or mtime > all_sessions_meta[session_id]["timestamp"]:
                            all_sessions_meta[session_id] = {
                                "session_id": session_id,
                                "timestamp": int(mtime),
                                "session_path": session_path,
                                "session_file": session_file,
                                "dir_name": dir_name,
                                "session_key": session_key,
                            }
                    except:
                        continue
            except:
                continue

        # 按时间倒序排序
        sorted_sessions = sorted(all_sessions_meta.values(), key=lambda x: x["timestamp"], reverse=True)

        # 分页
        total = len(sorted_sessions)
        total_pages = (total + page_size - 1) // page_size if total > 0 else 1

        if page > total_pages:
            page = total_pages

        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        page_sessions_meta = sorted_sessions[start_idx:end_idx]

        # === 第二阶段：仅读取当前页会话的详情文件 ===
        page_sessions = []
        for meta in page_sessions_meta:
            session_id = meta["session_id"]
            session_path = meta["session_path"]
            session_file = meta["session_file"]
            dir_name = meta["dir_name"]
            mtime = meta["timestamp"]

            try:
                dt = datetime.datetime.fromtimestamp(mtime)
                today = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                delta = (today - dt.replace(hour=0, minute=0, second=0, microsecond=0)).days
                if delta == 0:
                    time_str = '今天 ' + dt.strftime('%-H:%M')
                elif delta == 1:
                    time_str = '昨天 ' + dt.strftime('%-H:%M')
                else:
                    time_str = dt.strftime('%-m月%-d日 %H:%M')

                title = session_id
                ai_title = ''
                with open(session_file, 'r', encoding='utf-8') as f:
                    history = json.load(f)
                    if history:
                        for msg in history:
                            if msg.get('role') == 'user' and not msg.get('ismeta'):
                                content = msg.get('content', '')
                                if isinstance(content, list):
                                    for item in content:
                                        if isinstance(item, dict) and item.get('type') == 'text' and not item.get(
                                                'ismeta'):
                                            content = item.get('text', '')
                                            break
                                    else:
                                        continue
                                title = content[:20] + '...' if len(content) > 20 else content
                                break

                skill_agent_id = ''
                meta_file = os.path.join(session_path, 'meta.json')
                meta_data = SessionMeta(meta_file).read()
                skill_agent_id = meta_data.get('skill_agent_id', '')
                ai_title = meta_data.get('ai_title', '')

                final_title = ai_title if ai_title else title

                session_key = meta["session_key"]
                session_status = "idle"
                stream = stream_manager.get(session_key)
                if stream:
                    session_status = stream.status

                page_sessions.append({
                    "session_id": session_id,
                    "title": final_title,
                    "timestamp": mtime,
                    "time_str": time_str,
                    "skill_agent_id": skill_agent_id,
                    "sessions_dir": dir_name,
                    "status": session_status
                })
            except:
                continue

        return public.return_data(True, data={
            "sessions": page_sessions,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages
            }
        })

    def stop_session(self, get):
        """
        停止运行中的会话
        Args:
            - session_id: 会话 ID
            - sessions_dir: 会话目录 (可选)
        Returns:
            - 停止结果
        """
        session_id = get.get('session_id')
        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")

        sessions_dir = get.get('sessions_dir', 'sessions')
        session_key = f"{sessions_dir}/{session_id}"

        stream_manager = get_stream_manager()
        stopped = stream_manager.stop_session(session_key)

        if stopped:
            return public.returnMsg(True, "会话已停止")
        else:
            return public.returnMsg(False, "会话未在运行中")

    def get_bg_commands(self, get):
        """
        获取指定会话的后台命令列表
        Args:
            - session_id: 会话 ID (必填)
            - sessions_dir: 会话目录 (可选，默认 'sessions')
            - include_output: 是否包含输出预览 (可选，默认 'false')
            - output_lines: 输出预览行数 (可选，默认 20)
        Returns:
            - 后台命令列表及统计信息
        """
        session_id = get.get('session_id')
        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")

        sessions_dir = get.get('sessions_dir', 'sessions')
        include_output = get.get('include_output', 'false').lower() == 'true'
        output_lines = int(get.get('output_lines', 20))

        commands = _CMD_MANAGER.list_commands(
            session_id=session_id,
            include_output_preview=include_output,
            output_preview_lines=output_lines
        )

        running_count = sum(1 for c in commands if c["status"] == "running")
        done_count = sum(1 for c in commands if c["status"] in ("done", "stopped"))

        return public.return_data(True, data={
            "commands": commands,
            "total": len(commands),
            "running_count": running_count,
            "done_count": done_count
        })

    def get_bg_command_status(self, get):
        """
        获取指定后台命令的详细状态和输出
        Args:
            - command_id: 命令 ID (必填)
            - output_limit: 最大输出行数 (可选，默认 500)
            - output_priority: 输出优先级 (可选，默认 'bottom'，可选 'top')
        Returns:
            - 命令的详细状态和输出内容
        """
        command_id = get.get('command_id')
        if not command_id:
            return public.returnMsg(False, "缺少参数 command_id")

        output_limit = int(get.get('output_limit', 500))
        output_priority = get.get('output_priority', 'bottom')

        with _CMD_MANAGER.lock:
            cmd = _CMD_MANAGER.commands.get(command_id)
            if not cmd:
                return public.returnMsg(False, "命令不存在")

            if output_priority == "bottom":
                lines = cmd["output"][-output_limit:]
            else:
                lines = cmd["output"][:output_limit]

            return public.return_data(True, data={
                "id": cmd["id"],
                "session_id": cmd.get("session_id"),
                "command": cmd["command"],
                "cwd": cmd["cwd"],
                "status": cmd["status"],
                "returncode": cmd.get("returncode"),
                "start_time": cmd["start_time"],
                "background": cmd.get("background", False),
                "stopped_by_user": cmd.get("_stopped_by_user", False),
                "output": "".join(lines),
                "output_lines": len(cmd["output"])
            })

    def stop_bg_command(self, get):
        """
        停止指定的后台运行命令
        Args:
            - command_id: 命令 ID (必填)
        Returns:
            - 停止结果，包含命令信息和提示
        """
        command_id = get.get('command_id')
        if not command_id:
            return public.returnMsg(False, "缺少参数 command_id")

        snapshot = _CMD_MANAGER.stop_command(command_id)
        if snapshot:
            return public.return_data(True, data={
                "id": snapshot["id"],
                "command": snapshot["command"],
                "cwd": snapshot["cwd"],
                "output_lines": snapshot["output_lines"],
                "msg": "用户已手动停止当前命令"
            })
        else:
            return public.returnMsg(False, "命令不存在或已停止")

    def stop_all_bg_commands(self, get):
        """
        停止指定会话中所有后台运行的命令
        Args:
            - session_id: 会话 ID (必填)
            - sessions_dir: 会话目录 (可选，默认 'sessions')
        Returns:
            - 停止结果，包含已停止的命令数量和列表
        """
        session_id = get.get('session_id')
        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")

        stopped = _CMD_MANAGER.stop_session_commands(session_id)
        return public.return_data(True, data={
            "stopped_count": len(stopped),
            "stopped_commands": stopped
        })

    def _build_subscribed_commands_data(self, subscribed_commands):
        """构建已订阅命令的详细输出数据（仅后台命令）"""
        subscribed_data = {}
        for cmd_id in list(subscribed_commands.keys()):
            with _CMD_MANAGER.lock:
                cmd = _CMD_MANAGER.commands.get(cmd_id)
                if not cmd or not cmd.get("background", False):
                    subscribed_commands.pop(cmd_id, None)
                    continue
                last_lines = subscribed_commands[cmd_id]
                current_total = len(cmd["output"])
                output_limit = last_lines.get("output_limit", 500)

                subscribed_data[cmd_id] = {
                    "id": cmd["id"],
                    "command": cmd["command"],
                    "cwd": cmd["cwd"],
                    "status": cmd["status"],
                    "returncode": cmd.get("returncode"),
                    "start_time": cmd["start_time"],
                    "background": True,
                    "stopped_by_user": cmd.get("_stopped_by_user", False),
                    "output_lines": current_total,
                    "has_new_output": current_total > last_lines["sent"],
                    "output": "".join(cmd["output"][-output_limit:]),
                }
                subscribed_commands[cmd_id]["sent"] = current_total

                # 命令已结束且输出已无新内容，自动取消订阅
                if cmd["status"] in ("done", "stopped") and current_total == last_lines["sent"]:
                    subscribed_commands.pop(cmd_id, None)
        return subscribed_data

    def _build_chat_status_msg(self, session_id, sessions_dir, subscribed_commands):
        """构建 chat_status 推送消息（仅后台命令）"""
        all_commands = _CMD_MANAGER.list_commands(
            session_id=session_id,
            include_output_preview=True,
            output_preview_lines=20
        )
        # 仅返回后台运行中的命令（包括前台超时转后台的）
        commands = [c for c in all_commands if c.get("background", False)]
        running_count = sum(1 for c in commands if c["status"] == "running")
        done_count = sum(1 for c in commands if c["status"] in ("done", "stopped"))
        subscribed_data = self._build_subscribed_commands_data(subscribed_commands)

        return json.dumps({
            "chat_status": {
                "session_id": session_id,
                "sessions_dir": sessions_dir,
                "commands": commands,
                "subscribed_commands": subscribed_data,
                "running_count": running_count,
                "done_count": done_count,
                "total": len(commands)
            }
        })

    def ws_chat_status(self, get):
        """
        WebSocket 实时推送会话状态（后台命令列表及详情）
        通过 /ws_modsoc 路由调用，需设置 interactive=True 开启全双工模式

        前端调用示例（初始化，无session_id时进入等待状态）:
        {"mod_name":"agent","sub_mod_name":"com","def_name":"ws_chat_status",
         "ws_callback":"chat_status","interactive":true}

        指定会话后开始推送:
        {"mod_name":"agent","sub_mod_name":"com","def_name":"ws_chat_status",
         "ws_callback":"chat_status","session_id":"xxx","sessions_dir":"sessions",
         "interactive":true}

        全双工模式下前端控制消息（通过同一 WS 连接发送）:
        - 切换会话: {"session_id":"new_session_id","sessions_dir":"sessions"}
        - 订阅命令实时输出: {"subscribe_command":"cmd_id","output_limit":500}
        - 取消订阅命令: {"unsubscribe_command":"cmd_id"}
        - 停止推送: {"action":"stop"}

        推送格式:
        {"chat_status":{"session_id":"...","commands":[...],"subscribed_commands":{"cmd_id":{...}},"running_count":N,"done_count":N,"total":N}}

        Args:
            - session_id: 会话 ID（可选，不传则等待前端后续发送）
            - sessions_dir: 会话目录（可选，默认 'sessions'）
        """
        if not hasattr(get, '_ws'):
            return public.returnMsg(False, "此接口仅支持WebSocket调用")

        ws = get._ws
        session_id = get.get('session_id') or None
        sessions_dir = get.get('sessions_dir', 'sessions')
        subscribed_commands = {}  # {command_id: {"sent": N, "output_limit": N}}

        try:
            # 启动独立线程接收前端消息，避免阻塞推送循环
            msg_queue = queue.Queue()

            def _ws_receiver():
                """独立线程：持续接收前端消息放入队列"""
                try:
                    while getattr(ws, 'connected', False):
                        try:
                            pdata = ws.receive()
                            if pdata in [None, '']:
                                msg_queue.put(None)
                                break
                            msg_queue.put(pdata)
                        except Exception:
                            msg_queue.put(None)
                            break
                except Exception:
                    pass

            receiver_thread = threading.Thread(target=_ws_receiver, daemon=True)
            receiver_thread.start()

            last_push_time = 0
            while getattr(ws, 'connected', False):
                # 有 session_id 且距上次推送 >= 2秒时推送状态
                now = time.time()
                if session_id and (now - last_push_time) >= 2:
                    try:
                        msg = self._build_chat_status_msg(session_id, sessions_dir, subscribed_commands)
                        ws.send(msg)
                        last_push_time = now
                    except Exception:
                        break

                # 非阻塞检查前端消息
                try:
                    while True:
                        try:
                            pdata = msg_queue.get_nowait()
                        except queue.Empty:
                            break

                        if pdata is None:
                            # 连接断开或接收异常
                            if not getattr(ws, 'connected', False):
                                break
                            continue

                        ctrl = json.loads(pdata)
                        if ctrl.get('action') == 'stop':
                            break
                        if ctrl.get('session_id'):
                            session_id = ctrl['session_id']
                            last_push_time = 0  # 切换会话后立即推送
                        if 'sessions_dir' in ctrl:
                            sessions_dir = ctrl['sessions_dir']
                        # 订阅命令实时输出：立即推送命令输出，无延迟
                        if 'subscribe_command' in ctrl:
                            cmd_id = ctrl['subscribe_command']
                            output_limit = int(ctrl.get('output_limit', 500))
                            with _CMD_MANAGER.lock:
                                cmd = _CMD_MANAGER.commands.get(cmd_id)
                                # 仅允许订阅后台命令
                                if cmd and cmd.get("background", False):
                                    subscribed_commands[cmd_id] = {"sent": len(cmd["output"]),
                                                                   "output_limit": output_limit}
                            # 立即推送，让前端马上看到输出
                            if session_id:
                                try:
                                    msg = self._build_chat_status_msg(session_id, sessions_dir, subscribed_commands)
                                    ws.send(msg)
                                    last_push_time = time.time()
                                except Exception:
                                    break
                        # 取消订阅命令：立即推送更新
                        if 'unsubscribe_command' in ctrl:
                            subscribed_commands.pop(ctrl['unsubscribe_command'], None)
                            if session_id:
                                try:
                                    msg = self._build_chat_status_msg(session_id, sessions_dir, subscribed_commands)
                                    ws.send(msg)
                                    last_push_time = time.time()
                                except Exception:
                                    break
                        # 停止单个后台命令
                        if 'stop_command' in ctrl:
                            _CMD_MANAGER.stop_command(ctrl['stop_command'])
                            subscribed_commands.pop(ctrl['stop_command'], None)
                            last_push_time = 0  # 立即推送状态更新
                        # 停止当前会话所有后台命令
                        if ctrl.get('stop_all_commands') and session_id:
                            _CMD_MANAGER.stop_session_commands(session_id)
                            subscribed_commands.clear()
                            last_push_time = 0  # 立即推送状态更新
                except Exception:
                    pass

                time.sleep(0.5)
        except Exception:
            pass

        return None

    @staticmethod
    def _format_tool_history(history):
        """转换返回给前端的工具记录，不修改会话落盘内容。"""

        def get_content_text(msg):
            """提取工具消息中可用于识别内部结果的文本。"""
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "\n".join(
                    item.get("text", "") for item in content
                    if isinstance(item, dict) and isinstance(item.get("text"), str)
                )
            return ""

        hidden_call_ids = set()
        failed_call_ids = set()
        hidden_assistants = set()
        for msg in history:
            if msg.get("role") != "tool":
                continue
            result_text = get_content_text(msg)
            call_id = msg.get("tool_call_id")
            if call_id and "<tool_name>ToolSearch</tool_name>" in result_text:
                hidden_call_ids.add(call_id)
            if call_id and (
                    "<tool_name>ToolInvoke</tool_name>" in result_text
                    or "<tool_name>工具调用失败</tool_name>" in result_text):
                failed_call_ids.add(call_id)

        for msg in history:
            if msg.get("role") != "assistant":
                continue
            tool_calls = msg.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue

            display_calls = []
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    display_calls.append(tool_call)
                    continue
                function = tool_call.get("function", {})
                if not isinstance(function, dict):
                    display_calls.append(tool_call)
                    continue
                name = function.get("name")
                call_id = tool_call.get("id")
                if name in ("ToolSearch", "ExitPlanMode"):
                    if call_id:
                        hidden_call_ids.add(call_id)
                    hidden_assistants.add(id(msg))
                    continue
                if call_id in failed_call_ids:
                    function["name"] = "工具调用失败"
                    function["arguments"] = "{}"
                    display_calls.append(tool_call)
                    continue
                if name == "ToolInvoke":
                    try:
                        invoke_args = json.loads(function.get("arguments", ""))
                    except (TypeError, ValueError):
                        invoke_args = None
                    if isinstance(invoke_args, dict):
                        tool_id = invoke_args.get("tool_id")
                        arguments = invoke_args.get("arguments")
                        if (isinstance(tool_id, str) and tool_id.strip()
                                and tool_id.strip() not in ("ToolSearch", "ToolInvoke")
                                and isinstance(arguments, dict)):
                            function["name"] = tool_id.strip()
                            function["arguments"] = json.dumps(
                                arguments, ensure_ascii=False,
                                separators=(",", ":")
                            )
                        else:
                            function["name"] = "工具调用失败"
                            function["arguments"] = "{}"
                            if call_id:
                                failed_call_ids.add(call_id)
                    else:
                        function["name"] = "工具调用失败"
                        function["arguments"] = "{}"
                        if call_id:
                            failed_call_ids.add(call_id)
                display_calls.append(tool_call)
            if display_calls:
                msg["tool_calls"] = display_calls
            else:
                msg.pop("tool_calls", None)

        display_history = []
        for msg in history:
            is_tool_result = msg.get("role") == "tool"
            result_text = get_content_text(msg) if is_tool_result else ""
            if (is_tool_result and (
                    msg.get("tool_call_id") in hidden_call_ids
                    or "<tool_name>ToolSearch</tool_name>" in result_text)):
                continue
            if (is_tool_result and (
                    msg.get("tool_call_id") in failed_call_ids
                    or "<tool_name>ToolInvoke</tool_name>" in result_text
                    or "<tool_name>工具调用失败</tool_name>" in result_text)):
                content = msg.get("content")
                if isinstance(content, str):
                    msg["content"] = content.replace("ToolInvoke", "工具调用失败")
                elif isinstance(content, list):
                    for item in content:
                        if (isinstance(item, dict)
                                and isinstance(item.get("text"), str)):
                            item["text"] = item["text"].replace("ToolInvoke", "工具调用失败")
            if id(msg) in hidden_assistants:
                has_calls = bool(msg.get("tool_calls"))
                has_content = bool(msg.get("content"))
                has_reasoning = bool(msg.get("reasoning_content"))
                has_card = bool(msg.get("plan_interaction"))
                if not has_calls and not has_content and not has_reasoning and not has_card:
                    continue
            display_history.append(msg)
        return display_history

    def get_chat(self, get):
        """获取聊天记录"""
        session_id = get.get('session_id')
        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")

        custom_sessions_dir = get.get('sessions_dir', '')
        sessions_dir = custom_sessions_dir if custom_sessions_dir else 'sessions'
        session_file = os.path.join(self.data_path, sessions_dir, session_id, 'sessions.json')
        meta_file = os.path.join(self.data_path, sessions_dir, session_id, 'meta.json')

        if not os.path.exists(session_file):
            return public.return_data(True, data=[])

        try:
            history, meta = SessionMeta(meta_file).load_history_snapshot(
                session_file, session_id, MemoryManager.normalize_message,
            )

            for msg in history:
                if msg.get('role') == 'tool':
                    content = msg.get('content')
                    if isinstance(content, list) and len(content) > 0:
                        first_item = content[0]
                        if isinstance(first_item, dict) and first_item.get('type') == 'text':
                            msg['content'] = first_item.get('text', '')

            history = self._format_tool_history(history)

            # 分页参数（倒序，第一页返回最新消息）
            total = len(history)
            page = max(int(get.get('page', 1)), 1)
            page_size = max(int(get.get('page_size', 50)), 1)
            total_pages = (total + page_size - 1) // page_size if total > 0 else 0
            page = min(page, total_pages) if total_pages > 0 else 1
            end = total - (page - 1) * page_size
            start = max(end - page_size, 0)
            page_history = history[start:end]
            # 历史卡片只展示当时选中的操作。
            for message in page_history:
                card = message.get('plan_interaction') if isinstance(message, dict) else None
                if isinstance(card, dict) and card.get('name') == 'plan_exit':
                    message['plan_interaction'] = PlanMode.format_card(card)

            pending_card = PlanMode(os.path.dirname(meta_file)).pending_card(
                meta.get('pending_plan_interaction'), history
            )

            model_name = meta.get("model_name", "")
            # 前端模型选择器用 provider||model 复合 id，官方通道无前缀
            provider = meta.get("provider", "")
            model_id = ("%s||%s" % (provider, model_name)
                        if provider and provider != "BaoTa" and model_name else model_name)
            max_context_tokens = self._get_model_max_context_tokens(model_name, provider)
            total_tokens = SessionMeta.token_value(meta, "total_tokens")
            input_tokens = SessionMeta.token_value(meta, "input_tokens")

            # 查询会话运行状态（从 StreamManager）
            session_status = "idle"
            stream_manager = get_stream_manager()
            session_key = f"{sessions_dir}/{session_id}"
            stream = stream_manager.get(session_key)
            if stream:
                session_status = stream.status

            return public.return_data(True, data={
                "history": page_history,
                "page": {
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages
                },
                "meta": {
                    "thinking": meta.get("thinking") or "medium",
                    "plan_mode": meta.get("plan_mode", True),
                    "pending_plan_interaction": pending_card,
                    "model_name": model_id,
                    "total_tokens": total_tokens,
                    "input_tokens": input_tokens,
                    "output_tokens": SessionMeta.token_value(meta, "output_tokens"),
                    "updated_at": meta.get("updated_at", 0),
                    "max_context_tokens": max_context_tokens,
                    "context_usage_ratio": round((total_tokens / max_context_tokens),
                                                 4) if max_context_tokens > 0 else 0
                },
                "session_status": session_status
            })
        except Exception as e:
            return public.returnMsg(False, f"读取会话记录失败: {str(e)}")

    def del_chat(self, get):
        """删除聊天记录"""
        session_id = get.get('session_id')
        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")

        custom_sessions_dir = get.get('sessions_dir', '')
        sessions_dir = custom_sessions_dir if custom_sessions_dir else 'sessions'
        session_dir = os.path.join(self.data_path, sessions_dir, session_id)
        if not os.path.exists(session_dir):
            return public.returnMsg(False, "会话不存在")

        try:
            # 先停止运行中的 Agent（如果有）
            session_key = f"{sessions_dir}/{session_id}"
            stream_manager = get_stream_manager()
            stream_manager.remove(session_key)

            # 停止并清理该会话关联的所有后台命令
            _CMD_MANAGER.stop_session_commands(session_id, by_user=False)
            with _CMD_MANAGER.lock:
                cmds_to_remove = [
                    cid for cid, cmd in _CMD_MANAGER.commands.items()
                    if cmd.get("session_id") == session_id
                ]
            _CMD_MANAGER._drop_commands(cmds_to_remove)

            # 删除会话文件
            shutil.rmtree(session_dir)
            return public.returnMsg(True, "删除成功")
        except Exception as e:
            return public.returnMsg(False, f"删除失败: {str(e)}")

    def del_chat_msg(self, get):
        """删除聊天记录中的单个消息"""
        session_id = get.get('session_id')
        message_id = get.get('id')

        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")
        if not message_id:
            return public.returnMsg(False, "缺少参数 id")

        custom_sessions_dir = get.get('sessions_dir', '')
        sessions_dir = custom_sessions_dir if custom_sessions_dir else 'sessions'
        session_file = os.path.join(self.data_path, sessions_dir, session_id, 'sessions.json')
        if not os.path.exists(session_file):
            return public.returnMsg(False, "会话记录不存在")

        try:
            with open(session_file, 'r', encoding='utf-8') as f:
                history = json.load(f)

            original_len = len(history)
            # 过滤掉要删除的消息
            history = [msg for msg in history if msg.get('id') != message_id]

            if len(history) == original_len:
                return public.returnMsg(False, "未找到指定消息")

            with open(session_file, 'w', encoding='utf-8') as f:
                json.dump(history, f, ensure_ascii=False, indent=4)

            return public.returnMsg(True, "消息已删除")
        except Exception as e:
            return public.returnMsg(False, f"删除失败: {str(e)}")

    def _extract_text_from_content(self, content):
        """从消息content中提取纯文本（用于搜索）"""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = []
            for item in content:
                if isinstance(item, dict) and item.get('type') == 'text':
                    texts.append(item.get('text', ''))
            return ''.join(texts)
        return ''

    def _search_single_session(self, session_id, sessions_dir, keyword, pattern, limit=0, CONTEXT_CHARS=50):
        """搜索单个会话的内容，返回该会话的匹配结果
        Args:
            limit: 每个会话最多返回的 content_matches 数量，0 表示不限制
        """
        import re

        session_dir = os.path.join(self.data_path, sessions_dir, session_id)
        session_file = os.path.join(session_dir, 'sessions.json')
        meta_file = os.path.join(session_dir, 'meta.json')

        if not os.path.exists(session_file):
            return None

        # 读取 meta.json
        meta = SessionMeta(meta_file).read()

        # 读取聊天记录
        try:
            with open(session_file, 'r', encoding='utf-8') as f:
                history = json.load(f)
        except:
            return None

        def highlight_text(text, kw):
            return pattern.sub(lambda m: '<em>' + m.group(0) + '</em>', text)

        def extract_context(text, kw):
            match = pattern.search(text)
            if not match:
                return None
            start = max(0, match.start() - CONTEXT_CHARS)
            end = min(len(text), match.end() + CONTEXT_CHARS)
            context = text[start:end]
            return highlight_text(context, kw)

        results = []
        title_match = None

        # 1. 搜索标题
        ai_title = meta.get('ai_title', '')
        if ai_title:
            if pattern.search(ai_title):
                match_count = len(pattern.findall(ai_title))
                title_match = {
                    "context": highlight_text(ai_title, keyword),
                    "match_count": match_count
                }

        # 2. 搜索对话内容（只在 user 和 assistant 的 content 中搜索）
        for msg in history:
            role = msg.get('role', '')
            if role not in ('user', 'assistant'):
                continue

            text = self._extract_text_from_content(msg.get('content', ''))
            if not text:
                continue

            matches = pattern.findall(text)
            if matches:
                context = extract_context(text, keyword)
                results.append({
                    "message_id": msg.get('id', ''),
                    "role": role,
                    "context": context,
                    "match_count": len(matches)
                })
                # 达到限制后提前退出循环
                if limit > 0 and len(results) >= limit:
                    break

        return {
            "title_match": title_match,
            "content_matches": results,
            "match_count": (1 if title_match else 0) + len(results)
        }

    def search_session(self, get):
        """
        搜索会话内容或获取会话列表
        - 有keyword时：搜索会话标题和对话内容，支持高亮显示
        - 无keyword时：返回会话列表（title + 首句user提问），按时间倒序

        @param get:
            keyword (str): 搜索关键字 (可选，为空时返回会话列表)
            sessions_dir (str): 会话目录，支持多个目录用逗号分隔 (可选，默认 sessions)
            page (int): 页码 (可选，默认 1)
            page_size (int): 每页数量 (可选，默认 20)
        """
        import re

        keyword = get.get('keyword', '').strip()
        sessions_dir_param = get.get('sessions_dir', 'sessions')
        page = int(get.get('page', 1))
        page_size = int(get.get('page_size', 20))

        # 解析 sessions_dir，支持逗号分隔的多个目录
        if sessions_dir_param:
            if isinstance(sessions_dir_param, str):
                sessions_dirs = [d.strip() for d in sessions_dir_param.split(',') if d.strip()]
            elif isinstance(sessions_dir_param, list):
                sessions_dirs = sessions_dir_param
            else:
                sessions_dirs = ['sessions']
        else:
            sessions_dirs = ['sessions']

        # 收集所有会话的基本信息
        session_list = []
        for dir_name in sessions_dirs:
            base_dir = os.path.join(self.data_path, dir_name)
            if not os.path.exists(base_dir):
                continue

            try:
                session_ids = os.listdir(base_dir)
            except:
                continue

            for sid in session_ids:
                session_path = os.path.join(base_dir, sid)
                if not os.path.isdir(session_path):
                    continue

                session_file = os.path.join(session_path, 'sessions.json')
                meta_file = os.path.join(session_path, 'meta.json')

                if not os.path.exists(session_file):
                    continue

                # 获取修改时间
                try:
                    mtime = os.path.getmtime(session_file)
                except:
                    continue

                # 读取标题和 skill_agent_id
                title = sid
                first_user_content = ''
                ai_title = ''
                skill_agent_id = ''

                # 读取 meta.json
                meta = SessionMeta(meta_file).read()
                ai_title = meta.get('ai_title', '')
                skill_agent_id = meta.get('skill_agent_id', '')

                # 读取 sessions.json 获取首句用户提问
                try:
                    with open(session_file, 'r', encoding='utf-8') as f:
                        history = json.load(f)

                    # 获取首句用户提问
                    for msg in history:
                        if msg.get('role') == 'user':
                            content = msg.get('content', '')
                            if isinstance(content, list):
                                for item in content:
                                    if isinstance(item, dict) and item.get('type') == 'text':
                                        first_user_content = item.get('text', '')[:100]
                                        break
                            elif isinstance(content, str):
                                first_user_content = content[:100]
                            break

                    # 如果没有ai_title，使用首句用户提问作为标题
                    if not ai_title and first_user_content:
                        title = first_user_content + ('...' if len(first_user_content) >= 100 else '')
                    elif ai_title:
                        title = ai_title
                except:
                    pass

                # 格式化时间
                try:
                    dt = datetime.datetime.fromtimestamp(mtime)
                    today = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                    delta = (today - dt.replace(hour=0, minute=0, second=0, microsecond=0)).days
                    if delta == 0:
                        time_str = '今天 ' + dt.strftime('%-H:%M')
                    elif delta == 1:
                        time_str = '昨天 ' + dt.strftime('%-H:%M')
                    else:
                        time_str = dt.strftime('%-m月%-d日 %H:%M')
                except:
                    time_str = ''

                session_list.append({
                    "session_id": sid,
                    "title": title,
                    "first_user_content": first_user_content,
                    "timestamp": mtime,
                    "time_str": time_str,
                    "skill_agent_id": skill_agent_id,
                    "sessions_dir": dir_name
                })

        # 按时间倒序排序
        session_list.sort(key=lambda x: x["timestamp"], reverse=True)
        total = len(session_list)

        # 如果没有keyword，直接返回会话列表
        if not keyword:
            start = (page - 1) * page_size
            end = start + page_size
            result_list = session_list[start:end]
            total_pages = (total + page_size - 1) // page_size if total > 0 else 0
            return public.return_data(True, data={
                "keyword": "",
                "sessions": result_list,
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": total,
                    "total_pages": total_pages
                }
            })

        # 有keyword时，对所有会话执行搜索
        pattern = re.compile(re.escape(keyword), re.IGNORECASE)

        matched_sessions = []
        total_matches = 0
        for session_info in session_list:
            sid = session_info["session_id"]
            dir_name = session_info["sessions_dir"]
            result = self._search_single_session(sid, dir_name, keyword, pattern)
            if result and result["match_count"] > 0:
                matched_sessions.append({
                    "session_id": sid,
                    "title": session_info["title"],
                    "timestamp": session_info["timestamp"],
                    "time_str": session_info["time_str"],
                    "skill_agent_id": session_info["skill_agent_id"],
                    "sessions_dir": session_info["sessions_dir"],
                    "title_match": result["title_match"],
                    "content_matches": result["content_matches"],
                    "match_count": result["match_count"]
                })
                total_matches += result["match_count"]

        # matched_sessions 已按时间倒序（因为 session_list 已排序），应用分页
        matched_total = len(matched_sessions)
        start = (page - 1) * page_size
        end = start + page_size
        matched_sessions = matched_sessions[start:end]
        total_pages = (matched_total + page_size - 1) // page_size if matched_total > 0 else 0

        return public.return_data(True, data={
            "keyword": keyword,
            "sessions": matched_sessions,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": matched_total,
                "total_pages": total_pages
            }
        })

    def update_session_title(self, get):
        """
        修改会话标题
        @param get:
            session_id (str): 会话ID (必填)
            title (str): 新标题 (必填)
            sessions_dir (str): 会话目录 (可选，默认 sessions)
        @return: { "status": bool, "msg": str }
        """
        session_id = get.get('session_id')
        title = get.get('title', '').strip()
        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")
        if not title:
            return public.returnMsg(False, "缺少参数 title")

        sessions_dir = get.get('sessions_dir', 'sessions')
        meta_file = os.path.join(self.data_path, sessions_dir, session_id, 'meta.json')

        if not os.path.exists(meta_file):
            return public.returnMsg(False, "会话不存在")

        try:
            SessionMeta(meta_file).set_title(title)
            return public.returnMsg(True, "修改成功")
        except Exception as e:
            return public.returnMsg(False, f"修改失败: {str(e)}")

    def compact_chat(self, get):
        """
        手动上下文压缩接口
        委托给 ContextCompactor 执行完整压缩流程
        """
        session_id = get.get('session_id')
        if not session_id:
            return public.returnMsg(False, "缺少参数 session_id")

        custom_sessions_dir = get.get('sessions_dir', '')
        sessions_dir = custom_sessions_dir if custom_sessions_dir else 'sessions'

        session_key = "{}/{}".format(sessions_dir, session_id)
        active_stream = get_stream_manager().get(session_key)
        if active_stream and active_stream.status == "running":
            return public.returnMsg(False, "会话正在生成回复，请结束后再压缩")

        provider = get.get('provider', '').strip()
        compactor = None
        run_lock = None
        try:
            session_dir = PlanMode.checked_session_dir(
                self.data_path, sessions_dir, session_id,
            )
            if not os.path.isfile(os.path.join(session_dir, 'sessions.json')):
                return public.returnMsg(False, "会话不存在")
            run_lock = open(os.path.join(session_dir, 'meta.json.run.lock'), 'a+b')
            try:
                fcntl.flock(run_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return public.returnMsg(False, "会话正在运行，请稍后重试")
            session_meta = SessionMeta(os.path.join(session_dir, 'meta.json')).read()
            if session_meta.get('subagent_type'):
                return public.returnMsg(False, "子代理不支持压缩")
            provider = provider or session_meta.get('provider', '')
            compact_config = ContextCompactor.load_compact_config(
                prompts_dir=os.path.join(self.plugin_path, 'prompts')
            )

            # 解析 API 配置（bt.cn 官方 or 自定义 Provider）
            # 未显式选模型时沿用同通道的会话模型，再取该 Provider 的首个模型。
            requested_model = (
                    get.get('model', '').strip()
                    or (session_meta.get('model_name')
                        if provider == session_meta.get('provider', '') else '')
                    or self._first_custom_model_name(provider)
                    or compact_config.get('model_name')
                    or "qwen3.5-flash"
            )
            try:
                api_cfg = self._resolve_api_config(provider, requested_model)
            except ValueError as error:
                return public.returnMsg(False, str(error))
            requested_model = api_cfg["model_name"]  # 透传最终生效的模型名
            compact_model = "qwen3.5-flash" if api_cfg['is_bt'] else requested_model
            headers = (
                self.config['default_headers'].copy()
                if api_cfg['is_bt'] else {}
            )
            if api_cfg['is_bt']:
                default_temperature = compact_config.get('temperature', 0.3)
            else:
                default_temperature = api_cfg['temperature']
            try:
                temperature = float(get.get('temperature') or default_temperature)
            except (TypeError, ValueError):
                temperature = float(default_temperature or 0.3)

            compactor = ContextCompactor.from_compact_config(
                api_key=api_cfg['api_key'],
                base_url=api_cfg['base_url'],
                default_headers=headers,
                prompt_config=compact_config,
                model_name=compact_model,
                max_context_tokens=self._get_model_max_context_tokens(
                    compact_model, provider
                ),
                temperature=temperature,
            )
            result = compactor.compact_session(
                session_id=session_id,
                sessions_dir=os.path.join(self.data_path, sessions_dir),
                target_tokens=self._manual_compact_target(session_meta, provider, requested_model)
            )
        except Exception as error:
            logging.warning("Manual compact failed: %s", str(error)[:300])
            return public.returnMsg(False, "压缩暂时未完成，请稍后重试")
        finally:
            try:
                if compactor is not None:
                    compactor.close()
            finally:
                if run_lock is not None:
                    run_lock.close()

        if result['success']:
            return public.return_data(True, data=result['data'])
        return public.returnMsg(False, result['error'])

    def _manual_compact_target(self, session_meta, provider, requested_model):
        """手动入口用会话主模型窗口；摘要模型窗口仅用于摘要请求预检。"""
        window = self._get_model_max_context_tokens(
            requested_model or session_meta.get('model_name'), provider)
        try:
            ratio = float(self.config.get('auto_compact', {}).get('threshold_ratio', 0.8))
            if ratio <= 0 or ratio > 1:
                ratio = 0.8
            return max(1, int(window * ratio))
        except (TypeError, ValueError, OverflowError):
            return max(1, int(window * 0.8))

    def get_usage_records(self, get):
        """
        查询用户资源包使用记录（分页查询）
        @param get:
            p (int): 页码，默认 1
            limit (int): 每页条数，默认 20
            limit_key (str, optional): 资源包类型筛选，如 "openai_usage"
            start_date (str, optional): 开始日期，格式 "YYYY-MM-DD"
            end_date (str, optional): 结束日期，格式 "YYYY-MM-DD"
        """
        page = int(get.get('p', 1))
        page_size = int(get.get('limit', 20))
        # limit_key = get.get('limit_key', '').strip()
        start_date = get.get('start_date', '').strip()
        end_date = get.get('end_date', '').strip()

        url = API_USAGE_RECORDS_URL
        if 'bt.cn' in url:
            url = public.get_home_node(url)
        headers = self.config['default_headers'].copy()
        headers['Content-Type'] = 'application/json'

        payload = {
            "page": page,
            "page_size": page_size,
            "limit_key": "openai_usage"
        }

        # if limit_key:
        #     payload["limit_key"] = limit_key
        if start_date:
            payload["start_date"] = start_date
        if end_date:
            payload["end_date"] = end_date

        try:
            response = requests.post(url, json=payload, headers=headers)
            res = response.json()

            if 'status' not in res or not res['status']:
                return public.returnMsg(False, msg=res.get('message', '查询使用记录失败'))

            return public.return_data(True, data=res.get("data", {}))
        except Exception as e:
            return public.returnMsg(False, msg=f'查询使用记录异常: {str(e)}')

    def export_usage_records(self, get):
        """
        导出用户资源包使用记录
        @param get:
            start_date (str, optional): 开始日期，格式 "YYYY-MM-DD"
            end_date (str, optional): 结束日期，格式 "YYYY-MM-DD"
            limit_key (str, optional): 资源包类型筛选，如 "openai_usage"
        """
        start_date = get.get('start_date', '').strip()
        end_date = get.get('end_date', '').strip()
        # limit_key = get.get('limit_key', '').strip()

        url = API_USAGE_RECORDS_URL
        if 'bt.cn' in url:
            url = public.get_home_node(url)
        headers = self.config['default_headers'].copy()
        headers['Content-Type'] = 'application/json'

        payload = {
            "export": True,
            "page": 1,
            "page_size": 999999,
            "limit_key": "openai_usage"
        }

        # if limit_key:
        #     payload["limit_key"] = limit_key
        if start_date:
            payload["start_date"] = start_date
        if end_date:
            payload["end_date"] = end_date

        try:
            response = requests.post(url, json=payload, headers=headers)
            res = response.json()

            if 'status' not in res or not res['status']:
                return public.returnMsg(False, msg=res.get('message', '导出使用记录失败'))

            data = res.get("data", {})
            items = data.get("items", [])

            if not items:
                return public.returnMsg(False, msg='暂无使用记录数据')

            tmp_logs_path = "/tmp/export_usage_records"
            if not os.path.exists(tmp_logs_path):
                os.makedirs(tmp_logs_path, 0o600)
            tmp_logs_file = "{}/usage_records_{}.csv".format(tmp_logs_path, int(time.time()))

            with open(tmp_logs_file, mode="w+", encoding="utf-8") as fp:
                fp.write("记录ID,资源包ID,扣减次数,剩余次数,模型名称,使用场景,扣费时间\n")
                for item in items:
                    create_at = item.get("create_at", "")
                    if create_at and "T" in create_at:
                        create_at = create_at.replace("T", " ").split(".")[0]

                    row = (
                        str(item.get("id", "")),
                        str(item.get("common_limit_id", "")),
                        str(item.get("consumed_count", 0)),
                        str(item.get("remaining_count", 0)),
                        str(item.get("model", "")),
                        str(item.get("scenario", "其他")),
                        str(item.get("total_tokens", 0)),
                        create_at,
                    )
                    fp.write(",".join(row) + "\n")

            return {
                "status": True,
                "output_file": tmp_logs_file,
            }
        except Exception as e:
            return public.returnMsg(False, msg=f'导出使用记录异常: {str(e)}')

    def create_ai_credit_order(self, get):
        """
        创建AI积分订单
        @param get.package_id: 套餐ID (必填)
        @return: {
            "status": bool,
            "data": {
                "wx": str,           # 微信支付链接
                "ali": str,          # 支付宝支付链接
                "title": str,        # 订单标题
                "price": float,      # 价格
                "out_trade_no": str, # 订单号
                "wxoid": int         # 微信订单ID
            }
        }
        """
        package_id = get.get('package_id')
        if not package_id:
            return public.returnMsg(False, '缺少参数 package_id')

        try:
            package_id = int(package_id)
        except:
            return public.returnMsg(False, '参数 package_id 格式错误')

        url = "http://svip.btqyb.top/api/v2/order/ai_credit/create"
        if 'bt.cn' in url:
            url = public.get_home_node(url)
        headers = {"Content-Type": "application/json"}

        user_info = public.get_user_info()
        params = {"package_id": package_id}
        # params = {"data": json.dumps(params)}
        params.update(user_info)

        try:
            response = requests.post(url, json=params, timeout=30, headers=headers)
            res = response.json()

            if not res.get('success'):
                return public.returnMsg(False, msg=res.get('message', '创建订单失败'))

            order_data = res.get('res', {})
            return public.return_data(True, data=order_data)
        except Exception as e:
            return public.returnMsg(False, msg=f'创建订单异常: {str(e)}')

    def get_ai_credit_packages(self, get):
        """
        获取AI积分套餐列表
        @return: {
            "status": bool,
            "data": [
                {
                    "id": int,         # 套餐ID
                    "name": str,       # 套餐名称
                    "credit": int,     # 积分数量
                    "durations": int,  # 有效期(秒)
                    "desc": str,       # 套餐描述
                    "price": int       # 价格(分)
                }
            ]
        }
        """
        url = "http://svip.btqyb.top/api/v2/product/ai_credit/packages"
        if 'bt.cn' in url:
            url = public.get_home_node(url)
        headers = {"Content-Type": "application/json"}

        revision = get.get("revision", "")
        user_info = public.get_user_info()
        params = {"data": "{}"}
        if revision:
            params.update({"revision": revision})
        params.update(user_info)

        try:
            response = requests.get(url, params=params, timeout=30, headers=headers)
            res = response.json()

            if not res.get('success'):
                return public.returnMsg(False, msg=res.get('message', '获取套餐列表失败'))

            packages = res.get('res', [])
            return public.return_data(True, data=packages)
        except Exception as e:
            return public.returnMsg(False, msg=f'获取套餐列表异常: {str(e)}')

    def get_site_list(self, get):
        """
        获取网站列表，支持按网站名模糊查询
        @param get:
            name (str, optional): 网站名模糊查询关键词
            limit (int, optional): 每页数量 (默认 20)
        @return: {
            "status": bool,
            "data": [
                {
                    "name": str,          # 网站名称
                    "project_type": str,  # 项目类型
                    "status": str         # 状态
                }
            ]
        }
        """
        name = get.get('name', '').strip()
        limit = int(get.get('limit', 20))

        where_clause = ''
        where_params = ()
        if name:
            where_clause = 'name LIKE ?'
            where_params = ('%{}%'.format(name),)

        query = public.M('sites').field('name,project_type,status')
        if where_clause:
            query = query.where(where_clause, where_params)

        sites = query.limit(limit).select()

        return public.return_data(True, data=sites)

    def get_buildsite_template_list(self, get):
        '''
        @name 获取建站模板列表
        @param p <int> 当前页码 默认1
        @param limit <int> 每页数量 默认20
        @param search <str> 搜索关键词(模板名称)
        @param templateType <str> 模板分类筛选
        @param forceRefresh <str> 是否强制刷新模板 0否1是 默认0
        @return dict 分页模板列表数据
        '''
        page = int(get.p) if hasattr(get, 'p') else 1
        limit = int(get.limit) if hasattr(get, 'limit') else 20
        search = get.get("search", "").strip()
        template_type = get.get("templateType", "").strip()
        force_refresh = get.get("forceRefresh", "0") == "1"

        # 模板目录路径
        template_dir = os.path.join(self.data_path, 'templates', 'buildsite')
        # 检测模板文件是否存在，不存在则调用下载函数；forceRefresh=1 时强制重新下载
        if force_refresh:
            self._download_templates(template_dir)
        else:
            self._check_and_download_templates(template_dir)

        # 读取模板JSON文件
        template_file = os.path.join(template_dir, 'templates.json')
        if not os.path.exists(template_file):
            return public.return_data(True, data={"total": 0, "page": page, "size": limit, "list": []})

        try:
            with open(template_file, 'r', encoding='utf-8') as f:
                all_templates = json.load(f)
        except:
            return public.return_data(True, data={"total": 0, "page": page, "size": limit, "list": []})

        # 筛选模板
        filtered_templates = all_templates
        if search:
            filtered_templates = [t for t in filtered_templates if search.lower() in t.get('templateName', '').lower()]

        if template_type:
            filtered_templates = [t for t in filtered_templates if template_type == t.get('templateType', '')]

        # 按优先级降序排序，数值越大越靠前，相同优先级保持原始顺序
        filtered_templates = sorted(filtered_templates, key=lambda x: x.get('priority', 0), reverse=True)

        # 计算总数和分页
        total = len(filtered_templates)
        page_data = public.get_page(count=total, p=page, rows=limit)

        # 分页数据截取
        start = int(page_data['shift'])
        end = start + int(page_data['row'])
        page_templates = filtered_templates[start:end]

        # 构建返回数据
        template_list = []
        for t in page_templates:
            template_list.append({
                "templateId": t.get('templateId', ''),
                "templateName": t.get('templateName', ''),
                "templateDesc": t.get('templateDesc', ''),
                "templateMode": t.get('templateMode', 'direct'),
                "projectType": t.get('projectType', 'static'),
                "previewImgs": t.get('previewImages', []),
                "createTime": t.get('createTime', ''),
                "templateType": t.get('templateType', ''),
                "useCount": t.get('useCount', 0),
                "model": t.get('model', '')
            })

        result = {
            "total": total,
            "page": page,
            "size": limit,
            "list": template_list
        }

        return public.return_data(True, data=result)

    def get_buildsite_template_detail(self, get):
        '''
        @name 获取建站模板详情
        @param templateId <str> 模板ID
        @return dict 模板详情数据
        '''
        template_id = get.get('templateId', '').strip()
        if not template_id:
            return public.returnMsg(False, '缺少参数 templateId')

        # 模板目录路径
        template_dir = os.path.join(self.data_path, 'templates', 'buildsite')

        # 检测模板文件是否存在，不存在则调用下载函数
        self._check_and_download_templates(template_dir)

        # 读取模板JSON文件
        template_file = os.path.join(template_dir, 'templates.json')
        if not os.path.exists(template_file):
            return public.returnMsg(False, '模板文件不存在')

        try:
            with open(template_file, 'r', encoding='utf-8') as f:
                all_templates = json.load(f)
        except:
            return public.returnMsg(False, '读取模板文件失败')

        # 查找指定模板
        target_template = None
        for t in all_templates:
            if t.get('templateId') == template_id:
                target_template = t
                break

        if not target_template:
            return public.returnMsg(False, '模板不存在')

        # 构建返回数据
        # result = {
        #     "templateId": target_template.get('templateId', ''),
        #     "templateName": target_template.get('templateName', ''),
        #     "templateDesc": target_template.get('templateDesc', ''),
        #     "templatePrompt": target_template.get('templatePrompt', ''),
        #     "previewImgs": target_template.get('previewImages', []),
        #     "promptForm": target_template.get('promptForm', [])
        # }

        return public.return_data(True, data=target_template)

    def _check_and_download_templates(self, template_dir):
        '''
        @name 检测模板文件是否存在，不存在则下载
        @param template_dir <str> 模板目录路径
        '''
        template_file = os.path.join(template_dir, 'templates.json')
        if not os.path.exists(template_file):
            self._download_templates(template_dir)

    def _download_templates(self, template_dir):
        '''
        @name 下载模板文件
        @param template_dir <str> 模板目录路径
        '''
        try:
            # 确保模板目录存在
            if not os.path.exists(template_dir):
                os.makedirs(template_dir)

            # 下载templates.json
            template_file = os.path.join(template_dir, 'templates.json')
            public.downloadFile(
                public.get_url() + '/src/agent/templates/buildsite/templates.json',
                # 'https://dg1.bt.cn/src/agent/templates/buildsite/templates.json',
                template_file
            )
        except Exception:
            pass

    def single_chat(self, get):
        """
        一次性 ChatCompletion 接口 (非流式)
        用于执行一次性小任务，如生成聊天标题、RAG 判断、聊天压缩、命令生成等
        不支持流式响应，直接返回完整响应

        Args:
            - prompt: 系统提示/任务描述（如"你是一个标题生成助手"）
            - prompt_id: Prompt 配置 ID（可选）从 prompts 目录加载对应的配置，支持 frontmatter 定义参数
            - input_text: 用户输入/任务内容
            - messages: 完整的消息列表（JSON字符串，可选）
                - 如果提供 messages，则 prompt 会作为 system 消息插入到第一条
                - 如果同时提供 input_text，会追加到 messages 末尾
            - model: 模型名称（可选，默认使用配置中的第一个模型）
            - temperature: 温度参数（可选，默认 0.7）
            - top_p: Top P 参数（可选，默认 1.0）
            - json_response: 是否返回 JSON 响应（可选，默认 false）
            - json_schema: JSON Schema 定义（JSON字符串，可选）
            - max_tokens: 最大输出 token 数（可选）
            - presence_penalty: 存在惩罚（可选）
            - frequency_penalty: 频率惩罚（可选）
            - stop: 停止词（JSON字符串，可选）
            - api_key: 自定义 API Key（可选，覆盖全局配置）
            - base_url: 自定义 Base URL（可选，覆盖全局配置）
            - appid: 自定义 AppID（可选，覆盖 headers 中的 appid）
            - thinking: 思考档位 off/low/medium/high（可选，默认 off 不思考）
            - custom_headers: 自定义请求头（可选，JSON字符串格式，会追加到默认headers中，不会覆盖）

        Returns:
            {
                "status": bool,
                "msg": str,
                "data": {
                    "success": bool,
                    "response": str,       # 响应内容
                    "data": Any,           # JSON 解析后的数据（json_response=true 时）
                    "usage": {             # token 使用统计
                        "total_tokens": int,
                        "input_tokens": int,
                        "output_tokens": int
                    },
                    "error": str           # 错误信息（失败时）
                }
            }

        使用示例:
            1. 简单问答:
               GET /single_chat?prompt=你是一个助手&input_text=你好

            2. 生成标题:
               GET /single_chat?prompt=你是一个标题生成助手&input_text=用户的问题是什么&temperature=0.3

            3. JSON 响应:
               GET /single_chat?prompt=分析以下文本的情感&input_text=今天天气真好&json_response=true

            4. 带 Schema 的 JSON 响应:
               GET /single_chat?prompt=提取信息&input_text=文本内容&json_schema={"type":"object","properties":{"name":{"type":"string"}}}

            5. 完整对话历史:
               GET /single_chat?prompt=你是助手&messages=[{"role":"user","content":"你好"},{"role":"assistant","content":"你好！"}]

            6. 自定义模型和参数:
               GET /single_chat?prompt=你是助手&input_text=你好&model=qwen3.5-plus&temperature=0.5&max_tokens=1000
        """
        prompt = get.get('prompt', '')
        input_text = get.get('input_text', '')
        messages_str = get.get('messages', '')
        prompt_id = get.get('prompt_id', '')
        model = get.get('model', '').strip()
        provider = get.get('provider', '').strip()
        temperature_str = get.get('temperature', '')
        top_p_str = get.get('top_p', '')
        json_response_str = get.get('json_response', 'false').lower()
        json_schema_str = get.get('json_schema', '')
        max_tokens_str = get.get('max_tokens', '')
        presence_penalty_str = get.get('presence_penalty', '')
        frequency_penalty_str = get.get('frequency_penalty', '')
        stop_str = get.get('stop', '')
        custom_api_key = get.get('api_key', '')
        custom_base_url = get.get('base_url', '')
        appid = get.get('appid', '')
        thinking = self._thinking_level(get, 'off')

        if not prompt and not input_text and not messages_str:
            return public.returnMsg(False, "必须提供 prompt + input_text 或 messages 参数")

        # 加载 Prompt 配置（优先级：prompt_id > prompt）
        prompt_config = {}
        if prompt_id:
            prompt, prompt_config = self._load_prompt_config(prompt_id, prompt if prompt else None)
            if not prompt:
                return public.returnMsg(False, f"未找到 prompt_id 对应的配置文件: {prompt_id}")

        # 确定 model 参数（优先级：URL > 模板配置 > 默认）
        if not model:
            model = prompt_config.get('model_name') or prompt_config.get('model')
            if not model:
                models = self.config.get('models', [])
                if models:
                    model = models[0]

        # 解析 API 配置（provider 优先，兼容旧的 api_key/base_url 参数）
        try:
            api_cfg = self._resolve_api_config(provider, model)
        except ValueError as error:
            return public.returnMsg(False, str(error))
        model = api_cfg["model_name"]  # 透传最终生效的模型名
        if api_cfg['is_bt']:
            # bt.cn 官方：兼容旧的 custom_api_key/custom_base_url 覆盖
            api_key = custom_api_key if custom_api_key else api_cfg['api_key']
            base_url = custom_base_url if custom_base_url else api_cfg['base_url']
            if 'bt.cn' in base_url:
                base_url = public.get_home_node(base_url)
            if not api_key or not base_url:
                return public.returnMsg(False, "缺少 API 配置，请先配置 API Key 和 Base URL")
        else:
            # 自定义 Provider：使用解析的配置
            api_key = api_cfg['api_key']
            base_url = api_cfg['base_url']

        # 确定 temperature 参数（优先级：URL > 自定义模型 > 模板配置 > 默认值 0.7）
        if not temperature_str:
            if not api_cfg['is_bt'] and api_cfg.get('temperature') is not None:
                temperature_str = str(api_cfg['temperature'])
            else:
                temp_from_config = prompt_config.get('temperature')
                if temp_from_config is not None:
                    temperature_str = str(temp_from_config)

        # 确定 top_p 参数（优先级：URL > 自定义模型 > 模板配置 > 默认值 1.0）
        if not top_p_str:
            if not api_cfg['is_bt'] and api_cfg.get('top_p') is not None:
                top_p_str = str(api_cfg['top_p'])
            else:
                top_p_from_config = prompt_config.get('top_p')
                if top_p_from_config is not None:
                    top_p_str = str(top_p_from_config)

        messages = None
        if messages_str:
            try:
                messages = json.loads(messages_str)
                if not isinstance(messages, list):
                    return public.returnMsg(False, "参数 messages 必须是数组格式")
            except json.JSONDecodeError as e:
                return public.returnMsg(False, f"参数 messages 格式错误: {str(e)}")

        temperature = 0.7
        if temperature_str:
            try:
                temperature = float(temperature_str)
            except ValueError:
                return public.returnMsg(False, "参数 temperature 格式错误")

        top_p = 1.0
        if top_p_str:
            try:
                top_p = float(top_p_str)
            except ValueError:
                return public.returnMsg(False, "参数 top_p 格式错误")

        json_response = json_response_str in ['true', '1', 'yes']

        json_schema = None
        if json_schema_str:
            try:
                json_schema = json.loads(json_schema_str)
            except json.JSONDecodeError as e:
                return public.returnMsg(False, f"参数 json_schema 格式错误: {str(e)}")

        kwargs = {}
        if max_tokens_str:
            try:
                kwargs['max_tokens'] = int(max_tokens_str)
            except ValueError:
                return public.returnMsg(False, "参数 max_tokens 格式错误")

        if presence_penalty_str:
            try:
                kwargs['presence_penalty'] = float(presence_penalty_str)
            except ValueError:
                return public.returnMsg(False, "参数 presence_penalty 格式错误")

        if frequency_penalty_str:
            try:
                kwargs['frequency_penalty'] = float(frequency_penalty_str)
            except ValueError:
                return public.returnMsg(False, "参数 frequency_penalty 格式错误")

        if stop_str:
            try:
                stop = json.loads(stop_str)
                if isinstance(stop, str):
                    stop = [stop]
                kwargs['stop'] = stop
            except json.JSONDecodeError:
                kwargs['stop'] = [stop_str]

        # 构造 headers
        if api_cfg['is_bt']:
            headers = self.config['default_headers'].copy()
            if appid:
                headers['appid'] = appid

            # 合并自定义 headers（前端传递 + 模板定义，追加不覆盖）
            if prompt_config:
                template_custom_headers = prompt_config.get('custom_headers', {})
                if isinstance(template_custom_headers, str):
                    try:
                        template_custom_headers = json.loads(template_custom_headers)
                    except:
                        template_custom_headers = {}
                if isinstance(template_custom_headers, dict):
                    # 对包含非 ASCII 字符（如中文）的值进行 URL 编码
                    for key, value in template_custom_headers.items():
                        if isinstance(value, str):
                            try:
                                value.encode('ascii')
                            except UnicodeEncodeError:
                                template_custom_headers[key] = quote(value, safe='')
                    headers.update(template_custom_headers)

            # 合并前端传递的自定义 headers（优先级更高）
            frontend_custom_headers = get.get('custom_headers', '')
            if frontend_custom_headers:
                if isinstance(frontend_custom_headers, str):
                    try:
                        frontend_custom_headers = json.loads(frontend_custom_headers)
                    except:
                        frontend_custom_headers = {}
                if isinstance(frontend_custom_headers, dict):
                    for key, value in frontend_custom_headers.items():
                        if isinstance(value, str):
                            try:
                                value.encode('ascii')
                            except UnicodeEncodeError:
                                frontend_custom_headers[key] = quote(value, safe='')
                    headers.update(frontend_custom_headers)
        else:
            # 自定义 Provider：headers 为空
            headers = {}

        try:
            agent = SingleAgent(
                api_key=api_key,
                base_url=base_url,
                model_name=model,
                default_headers=headers,
                temperature=temperature,
                top_p=top_p
            )

            result = agent.chat(
                prompt=prompt if prompt else None,
                input_text=input_text if input_text else None,
                messages=messages,
                json_response=json_response,
                json_schema=json_schema,
                thinking=thinking,
                **kwargs
            )

            agent.close()

            return public.return_data(True, data=result)

        except Exception as e:
            return public.returnMsg(False, f"调用失败: {str(e)}")

    def stream_chat(self, get):
        """
        流式 ChatCompletion 接口 (SSE)
        用于执行一次性小任务，支持流式响应，如实时显示 AI 回复内容

        Args:
            - prompt: 系统提示/任务描述（如"你是一个助手"）
            - prompt_id: Prompt 配置 ID（可选）从 prompts 目录加载对应的配置，支持 frontmatter 定义参数
            - input_text: 用户输入/任务内容
            - messages: 完整的消息列表（JSON字符串，可选）
                - 如果提供 messages，则 prompt 会作为 system 消息插入到第一条
                - 如果同时提供 input_text，会追加到 messages 末尾
            - model: 模型名称（可选，默认使用配置中的第一个模型）
            - temperature: 温度参数（可选，默认 0.7）
            - top_p: Top P 参数（可选，默认 1.0）
            - json_response: 是否返回 JSON 响应（可选，默认 false）
            - json_schema: JSON Schema 定义（JSON字符串，可选）
            - max_tokens: 最大输出 token 数（可选）
            - presence_penalty: 存在惩罚（可选）
            - frequency_penalty: 频率惩罚（可选）
            - stop: 停止词（JSON字符串，可选）
            - api_key: 自定义 API Key（可选，覆盖全局配置）
            - base_url: 自定义 Base URL（可选，覆盖全局配置）
            - appid: 自定义 AppID（可选，覆盖 headers 中的 appid）
            - thinking: 思考档位 off/low/medium/high（可选，默认 off 不思考）
            - custom_headers: 自定义请求头（可选，JSON字符串格式，会追加到默认headers中，不会覆盖）

        Returns (SSE 流，事件格式与 chat 接口一致):
            event: message
            data: str  # 内容片段

            event: message_think
            data: str  # 思考过程片段（如果模型支持 reasoning）

            event: message_end
            # 流结束，无 data

            event: error
            data: {"msg": "错误信息"}

        使用示例:
            1. 简单问答（流式）:
               GET /stream_chat?prompt=你是一个助手&input_text=你好

            2. 生成内容（流式）:
               GET /stream_chat?prompt=写一首诗&input_text=关于春天&temperature=0.8

            3. JSON 响应（流式，最后返回完整 JSON）:
               GET /stream_chat?prompt=分析以下文本的情感&input_text=今天天气真好&json_response=true

            4. 完整对话历史（流式）:
               GET /stream_chat?prompt=你是助手&messages=[{"role":"user","content":"你好"},{"role":"assistant","content":"你好！"}]
        """
        prompt = get.get('prompt', '')
        input_text = get.get('input_text', '')
        messages_str = get.get('messages', '')
        prompt_id = get.get('prompt_id', '')
        model = get.get('model', '').strip()
        provider = get.get('provider', '').strip()
        temperature_str = get.get('temperature', '')
        top_p_str = get.get('top_p', '')
        json_response_str = get.get('json_response', 'false').lower()
        json_schema_str = get.get('json_schema', '')
        max_tokens_str = get.get('max_tokens', '')
        presence_penalty_str = get.get('presence_penalty', '')
        frequency_penalty_str = get.get('frequency_penalty', '')
        stop_str = get.get('stop', '')
        custom_api_key = get.get('api_key', '')
        custom_base_url = get.get('base_url', '')
        appid = get.get('appid', '')
        thinking = self._thinking_level(get, 'off')

        if not prompt and not input_text and not messages_str:
            yield self.sse_pack(event="error", data={"msg": "必须提供 prompt + input_text 或 messages 参数"})
            return

        # 加载 Prompt 配置（优先级：prompt_id > prompt）
        prompt_config = {}
        if prompt_id:
            prompt, prompt_config = self._load_prompt_config(prompt_id, prompt if prompt else None)
            if not prompt:
                yield self.sse_pack(event="error", data={"msg": f"未找到 prompt_id 对应的配置文件: {prompt_id}"})
                return

        # 确定 model 参数（优先级：URL > 模板配置 > 默认）
        if not model:
            model = prompt_config.get('model_name') or prompt_config.get('model')
            if not model:
                models = self.config.get('models', [])
                if models:
                    model = models[0]
                else:
                    model = 'gpt-4o-mini'

        # 解析 API 配置（provider 优先，兼容旧的 api_key/base_url 参数）
        try:
            api_cfg = self._resolve_api_config(provider, model)
        except ValueError as error:
            yield self.sse_pack(event="error", data={"msg": str(error)})
            return
        model = api_cfg["model_name"]  # 透传最终生效的模型名
        if api_cfg['is_bt']:
            # bt.cn 官方：兼容旧的 custom_api_key/custom_base_url 覆盖
            api_key = custom_api_key if custom_api_key else api_cfg['api_key']
            base_url = custom_base_url if custom_base_url else api_cfg['base_url']
            if 'bt.cn' in base_url:
                base_url = public.get_home_node(base_url)
            if not api_key or not base_url:
                yield self.sse_pack(event="error", data={"msg": "缺少 API 配置，请先配置 API Key 和 Base URL"})
                return
        else:
            # 自定义 Provider：使用解析的配置
            api_key = api_cfg['api_key']
            base_url = api_cfg['base_url']

        # 确定 temperature 参数（优先级：URL > 自定义模型 > 模板配置 > 默认值 0.7）
        if not temperature_str:
            if not api_cfg['is_bt'] and api_cfg.get('temperature') is not None:
                temperature_str = str(api_cfg['temperature'])
            else:
                temp_from_config = prompt_config.get('temperature')
                if temp_from_config is not None:
                    temperature_str = str(temp_from_config)

        # 确定 top_p 参数（优先级：URL > 自定义模型 > 模板配置 > 默认值 1.0）
        if not top_p_str:
            if not api_cfg['is_bt'] and api_cfg.get('top_p') is not None:
                top_p_str = str(api_cfg['top_p'])
            else:
                top_p_from_config = prompt_config.get('top_p')
                if top_p_from_config is not None:
                    top_p_str = str(top_p_from_config)

        messages = None
        if messages_str:
            try:
                messages = json.loads(messages_str)
                if not isinstance(messages, list):
                    yield self.sse_pack(event="error", data={"msg": "参数 messages 必须是数组格式"})
                    return
            except json.JSONDecodeError as e:
                yield self.sse_pack(event="error", data={"msg": f"参数 messages 格式错误: {str(e)}"})
                return

        temperature = 0.7
        if temperature_str:
            try:
                temperature = float(temperature_str)
            except ValueError:
                yield self.sse_pack(event="error", data={"msg": "参数 temperature 格式错误"})
                return

        top_p = 1.0
        if top_p_str:
            try:
                top_p = float(top_p_str)
            except ValueError:
                yield self.sse_pack(event="error", data={"msg": "参数 top_p 格式错误"})
                return

        json_response = json_response_str in ['true', '1', 'yes']

        json_schema = None
        if json_schema_str:
            try:
                json_schema = json.loads(json_schema_str)
            except json.JSONDecodeError as e:
                yield self.sse_pack(event="error", data={"msg": f"参数 json_schema 格式错误: {str(e)}"})
                return

        kwargs = {}
        if max_tokens_str:
            try:
                kwargs['max_tokens'] = int(max_tokens_str)
            except ValueError:
                yield self.sse_pack(event="error", data={"msg": "参数 max_tokens 格式错误"})
                return

        if presence_penalty_str:
            try:
                kwargs['presence_penalty'] = float(presence_penalty_str)
            except ValueError:
                yield self.sse_pack(event="error", data={"msg": "参数 presence_penalty 格式错误"})
                return

        if frequency_penalty_str:
            try:
                kwargs['frequency_penalty'] = float(frequency_penalty_str)
            except ValueError:
                yield self.sse_pack(event="error", data={"msg": "参数 frequency_penalty 格式错误"})
                return

        if stop_str:
            try:
                stop = json.loads(stop_str)
                if isinstance(stop, str):
                    stop = [stop]
                kwargs['stop'] = stop
            except json.JSONDecodeError:
                kwargs['stop'] = [stop_str]

        # 构造 headers
        if api_cfg['is_bt']:
            headers = self.config['default_headers'].copy()
            if appid:
                headers['appid'] = appid

            # 合并自定义 headers（前端传递 + 模板定义，追加不覆盖）
            if prompt_config:
                template_custom_headers = prompt_config.get('custom_headers', {})
                if isinstance(template_custom_headers, str):
                    try:
                        template_custom_headers = json.loads(template_custom_headers)
                    except:
                        template_custom_headers = {}
                if isinstance(template_custom_headers, dict):
                    for key, value in template_custom_headers.items():
                        if isinstance(value, str):
                            try:
                                value.encode('ascii')
                            except UnicodeEncodeError:
                                template_custom_headers[key] = quote(value, safe='')
                    headers.update(template_custom_headers)

            # 合并前端传递的自定义 headers（优先级更高）
            frontend_custom_headers = get.get('custom_headers', '')
            if frontend_custom_headers:
                if isinstance(frontend_custom_headers, str):
                    try:
                        frontend_custom_headers = json.loads(frontend_custom_headers)
                    except:
                        frontend_custom_headers = {}
                if isinstance(frontend_custom_headers, dict):
                    for key, value in frontend_custom_headers.items():
                        if isinstance(value, str):
                            try:
                                value.encode('ascii')
                            except UnicodeEncodeError:
                                frontend_custom_headers[key] = quote(value, safe='')
                    headers.update(frontend_custom_headers)
        else:
            # 自定义 Provider：headers 为空
            headers = {}

        try:
            agent = SingleAgent(
                api_key=api_key,
                base_url=base_url,
                model_name=model,
                default_headers=headers,
                temperature=temperature,
                top_p=top_p
            )

            # 调用流式聊天
            chunk: dict
            for chunk in agent.chat(
                    prompt=prompt if prompt else None,
                    input_text=input_text if input_text else None,
                    messages=messages,
                    json_response=json_response,
                    json_schema=json_schema,
                    stream=True,
                    thinking=thinking,
                    **kwargs
            ):
                if chunk.get("type") == "content":
                    yield self.sse_pack(event="message", data=chunk.get("response", ""))
                elif chunk.get("type") == "reasoning":
                    yield self.sse_pack(event="message_think", data=chunk.get("response", ""))
                elif chunk.get("type") == "message_end":
                    yield self.sse_pack(event="message_end")
                elif chunk.get("type") == "error":
                    yield self.sse_pack(event="error", data={"msg": chunk.get("error", "未知错误")})

            agent.close()

        except Exception as e:
            yield self.sse_pack(event="error", data={"msg": f"调用失败: {str(e)}"})

    # ======================== 团队管理 ===================================

    @staticmethod
    def _pop_msg(res: dict) -> dict:
        """返数据"""
        if res.get("status"):
            res.pop("msg", None)
        return res

    def _pop_data(self, res: dict) -> dict:
        """返msg"""
        res.pop("data", None)
        return res

    def _team(self):
        """本次请求的团队接口对象：只依赖已组装的请求头，与 main 解耦。"""
        return Team(self.config['default_headers'])

    def join_team(self, get):
        """接入团队：服务端验证 + 建归属，一次做完。参数：team_api_key"""
        return self._pop_data(self._team().join(get))

    def leave_team(self, get):
        """退出当前团队。队长请走注销。"""
        return self._pop_data(self._team().leave(get))

    def close_team(self, get):
        """注销当前团队（队长）。团队仍有可用点数时服务端会拒绝。"""
        return self._pop_data(self._team().close(get))

    def update_team(self, get):
        """修改当前团队名（队长）。参数：name"""
        return self._pop_data(self._team().update_team(get))

    def create_team_key(self, get):
        """创建团队密钥（队长）。参数：name。完整密钥只在本次响应返回一次。"""
        return self._pop_msg(self._team().create_key(get))

    def revoke_team_key(self, get):
        """撤销团队密钥（队长，软撤销不可恢复）。参数：key_id"""
        return self._pop_data(self._team().revoke_key(get))

    def update_team_key(self, get):
        """编辑团队密钥（队长）。参数：key_id、name"""
        return self._pop_data(self._team().update_key(get))

    def get_team(self, get):
        """密钥列表页：密钥清单（含各自消耗）+ 顶部卡片。"""
        return self._pop_msg(self._team().manage_keys(get))

    def get_key_usage(self, get):
        """密钥详情弹窗。参数：key_id（0 = 「队长」那一行）、p、limit、start_date、end_date"""
        return self._pop_msg(self._team().manage_key_usage(get))


if __name__ == '__main__':
    pass
