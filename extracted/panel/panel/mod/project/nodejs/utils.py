import re
import json
import math
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, Tuple

# ------------------------------ 参数类型归一化 ------------------------------
# 面板HTTP层(BTPanel/__init__.py 的 get_input/get_mod_input)会把所有请求参数 str() 化,
# 前端HTTP请求层也会把布尔序列化成 "true"/"false", 而 dict_obj.get 没有 bool 类型,
# 直接做真值判断会把字符串 "false" 当成 True(典型问题: PM2项目的 watch 恒为 true)。
# 另外从 DB 读回的 project_config 里也可能残留历史写入的字符串值, 这里统一归一化。
_TRUE_STRINGS = ('1', 'true', 'yes', 'on', 'y', 't')
_FALSE_STRINGS = ('0', 'false', 'no', 'off', 'n', 'f')


def to_bool(value, default=False):
    '''
        @name 将请求参数/DB中的值归一化为布尔
        @author 宝塔团队
        @param value mixed 待归一化的值
        @param default bool 无法识别时的返回值(创建场景传False, 编辑场景传DB已存值)
        @return bool
    '''
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        value = value.strip().lower()
        if value in _TRUE_STRINGS: return True
        if value in _FALSE_STRINGS: return False
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    if isinstance(value, (int, float)):
        return value != 0
    return default


def to_int(value, default=0, minimum=None):
    '''
        @name 将请求参数/DB中的值归一化为整数
        @author 宝塔团队
        @param value mixed 待归一化的值
        @param default int/None 无法识别时的返回值
        @param minimum int 最小值, 小于该值时返回default
        @return int/None
    '''
    result = default
    if isinstance(value, bool) or value is None:
        pass
    elif isinstance(value, int):
        result = value
    elif isinstance(value, float):
        if math.isfinite(value): result = int(value)
    elif isinstance(value, str):
        value = value.strip()
        # 长度上限沿用 mod/project/agent/comMod.py:_to_int 的思路, 避免超长数字串
        if re.match(r'^-?\d{1,9}$', value): result = int(value)
    if minimum is not None and isinstance(result, int) and result < minimum:
        result = default
    return result


def normalize_project_config(project_config):
    '''
        @name 归一化DB中读取到的项目配置(只修正已存在的键, 不增删键)
        @author 宝塔团队
        @param project_config dict sites表 project_config 解析后的字典
        @return dict
    '''
    if not isinstance(project_config, dict): return project_config
    # watch 必须是布尔: 前端按 isBoolean(v) ? v : v === 'true' 回填开关, 给int会显示为关
    if 'watch' in project_config:
        project_config['watch'] = to_bool(project_config['watch'], False)
    if 'is_power_on' in project_config:
        project_config['is_power_on'] = 1 if to_bool(project_config['is_power_on'], True) else 0
    if 'bind_extranet' in project_config:
        project_config['bind_extranet'] = 1 if to_bool(project_config['bind_extranet'], False) else 0
    # add_type 是 0/1 枚举, 前端用 === 0 做严格比较, 必须保持int
    if 'add_type' in project_config:
        project_config['add_type'] = to_int(project_config['add_type'], 0, minimum=0)
    if 'cluster' in project_config:
        project_config['cluster'] = to_int(project_config['cluster'], 1, minimum=1)
    if 'max_memory_limit' in project_config:
        default_limit = 1024 if project_config.get('project_type') == 'pm2' else 4096
        project_config['max_memory_limit'] = to_int(project_config['max_memory_limit'], default_limit, minimum=1)
    # port 不在这里归一化: 端口在多个位置独立处理, 且允许为 None
    return project_config


def parse_pm2_jlist(stdout):
    '''
        @name 从 pm2 jlist 的输出中解析出进程列表
        @author 宝塔团队
        @param stdout string pm2 jlist 的原始输出
        @return list 解析失败返回空列表

        说明: pm2 CLI 与内存中运行的 daemon 版本不一致时, jlist 会在 JSON 之前先输出
        "In-memory PM2 is out-of-date" 之类的提示(带ANSI颜色码); 部分警告也会混在
        stdout 里(如 [PM2][WARN])。因此不能直接 json.loads 整个输出, 这里从左到右
        逐个 '[{' 位置尝试解析, 第一个能解析成数组的就是进程列表。
    '''
    if not isinstance(stdout, str) or not stdout.strip(): return []
    clean = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', stdout)
    decoder = json.JSONDecoder()
    for match in re.finditer(r'[\[{]', clean):
        try:
            items = decoder.raw_decode(clean[match.start():])[0]
        except Exception:
            continue
        if isinstance(items, list):
            return items
    return []


def test_registry_url() -> Tuple[Optional[str], Optional[str]]:
    mirrors = [
        {"name": "npmmirror中国镜像", "url": "https://registry.npmmirror.com/"},
        {"name": "华为源", "url": "https://mirrors.huaweicloud.com/repository/npm/"},
        {"name": "腾讯源", "url": "https://mirrors.cloud.tencent.com/npm/"},
        {"name": "官方源", "url": "https://registry.npmjs.org/"}
    ]

    def test_mirror(mirror) -> Optional[Tuple[str, str]]:
        try:
            # 使用 -/ping 测试镜像源是否可用, 避免部分镜像源不支持web访问 如：腾讯源
            response = requests.get(mirror["url"] + "-/ping", timeout=5)
            if response.status_code == 200:
                return mirror["name"], mirror["url"]
        except Exception as e:
            pass
        return None

    executor = ThreadPoolExecutor(max_workers=4)
    futures = {executor.submit(test_mirror, mirror): mirror for mirror in mirrors}

    for future in as_completed(futures):
        result: Optional[Tuple[str, str]] = future.result()
        if result:
            executor.shutdown(wait=False)
            return result

    return None, None