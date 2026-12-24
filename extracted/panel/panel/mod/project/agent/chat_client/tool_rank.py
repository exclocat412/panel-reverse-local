"""工具目录的中文优先本地检索。

本模块只负责排序，不处理 ToolSearch 协议、结果预算或工具执行。
"""

import hashlib
import json
import math
import re
import threading
import unicodedata
from collections import Counter, defaultdict


BM25_K1 = 1.2
BM25_B = 0.6
ACTION_MATCH_BOOST = 8.0
ACTION_MISMATCH_PENALTY = 0.0
OBJECT_MATCH_BOOST = 16.0
PHRASE_MATCH_BOOST = 20.0
MAX_INDEX_TEXT_CHARS = 16000
MAX_SCHEMA_DEPTH = 6

FIELD_WEIGHTS = {
    "tool_id": 2.0,
    "name": 4.0,
    "hint": 8.0,
    "category": 3.0,
    "arg_name": 0.0,
    "description": 0.3,
    "arg_description": 0.0,
}

ACTION_ALIASES = {
    "list": ("列表", "列出", "有哪些", "哪些", "清单", "list"),
    "info": ("查看", "详情", "检查", "读取", "show", "inspect", "info"),
    "status": ("状态", "是否", "运行", "开着", "running", "status"),
    "create": ("创建", "新建", "新增", "create", "add"),
    "delete": ("删除", "删掉", "移除", "delete", "remove", "drop"),
    "control": ("启动", "停止", "停掉", "重启", "启用", "停用", "start", "stop", "restart"),
    "modify": ("修改", "调整", "切换", "设置", "配置", "change", "modify", "set"),
    "backup": ("备份", "快照", "打包", "backup", "snapshot"),
    "install": ("安装", "装个", "install"),
    "uninstall": ("卸载", "uninstall"),
    "pull": ("拉取", "下载", "pull"),
    "logs": ("日志", "输出", "logs"),
    "query": ("查询", "select", "show rows", "表数据"),
    "execute": ("执行", "插入", "更新", "写操作", "insert", "update", "alter"),
    "apply": ("申请", "签发", "issue"),
    "deploy": ("部署", "发布", "publish", "deploy"),
}

ACTION_ID_MARKERS = {
    "list": ("list",), "info": ("info", "inspect"),
    "status": ("status",), "create": ("create", "add"),
    "delete": ("delete", "remove", "drop"),
    "control": ("control", "start", "stop", "restart"),
    "modify": ("modify", "config", "set"),
    "backup": ("backup", "snapshot"), "install": ("install",),
    "uninstall": ("uninstall",), "pull": ("pull",),
    "logs": ("log",), "query": ("query", "select"),
    "execute": ("execute",), "apply": ("apply", "issue"),
    "deploy": ("deploy",),
}

TOOL_ACTIONS = {
    "ComposeList": ("list",), "ContainerControl": ("control",),
    "ContainerDelete": ("delete",), "ContainerInspect": ("info",),
    "ContainerList": ("list",), "ContainerLogs": ("logs", "info"),
    "DatabaseBackup": ("backup",), "DatabaseCreate": ("create",),
    "DatabaseDelete": ("delete",), "DatabaseList": ("list",),
    "DomainManage": ("create", "delete", "modify"),
    "FirewallIpList": ("list", "info"), "FirewallIpSet": ("modify",),
    "FirewallPortList": ("list", "info"), "FirewallPortSet": ("modify",),
    "FirewallStatus": ("status", "info"),
    "GoProjectControl": ("control",), "GoProjectCreate": ("create", "deploy"),
    "GoProjectDelete": ("delete",), "GoProjectInfo": ("list", "info", "status"),
    "GoProjectModify": ("modify",), "GoVersion": ("list", "info", "install"),
    "HtmlProjectCreate": ("create", "deploy"), "HtmlProjectDelete": ("delete",),
    "HtmlProjectInfo": ("list", "info", "status"), "HtmlProjectModify": ("modify",),
    "ImageList": ("list", "info"), "ImagePull": ("pull",),
    "JavaJdk": ("list", "info", "install"), "JavaProjectControl": ("control",),
    "JavaProjectCreate": ("create", "deploy"), "JavaProjectDelete": ("delete",),
    "JavaProjectInfo": ("list", "info", "status"), "JavaProjectModify": ("modify",),
    "MysqlExecute": ("execute",), "MysqlQuery": ("query", "info"),
    "NetworkList": ("list", "info"), "NodeProjectControl": ("control",),
    "NodeProjectCreate": ("create", "deploy"), "NodeProjectDelete": ("delete",),
    "NodeProjectInfo": ("list", "info", "status"), "NodeProjectModify": ("modify",),
    "NodeVersion": ("list", "info", "install"), "OneClickDeploy": ("deploy", "install"),
    "ProxyProjectCreate": ("create",), "ProxyProjectDelete": ("delete",),
    "ProxyProjectInfo": ("list", "info", "status"), "ProxyProjectModify": ("modify", "control"),
    "ProxyWriteConfig": ("modify",), "PythonEnv": ("create", "install", "modify"),
    "PythonProjectControl": ("control",), "PythonProjectCreate": ("create", "deploy"),
    "PythonProjectDelete": ("delete",), "PythonProjectInfo": ("list", "info", "status"),
    "PythonProjectModify": ("modify",), "PythonProjectService": ("create", "modify", "control"),
    "PythonVersion": ("list", "info", "install"), "SSHConfig": ("modify", "control"),
    "SSHInfo": ("info", "status"), "SSHIntrusion": ("info", "status"),
    "SecurityCheck": ("info", "status"), "ServerIP": ("info",),
    "ServiceControl": ("control",), "ServiceStatus": ("status", "info"),
    "SiteBackup": ("backup",), "SiteCertList": ("list", "info", "status"),
    "SiteConfig": ("modify",), "SiteControl": ("control",),
    "SiteCreate": ("create",), "SiteDelete": ("delete",),
    "SiteGetConfig": ("info",), "SiteList": ("list", "info"),
    "SiteLogs": ("logs", "info"), "SiteSSLApply": ("apply",),
    "SiteSSLDeploy": ("deploy", "install"), "SiteTraffic": ("info",),
    "SoftwareInstall": ("install",), "SoftwareList": ("list", "info"),
    "SoftwareUninstall": ("uninstall", "delete"), "SystemInfo": ("info", "status"),
    "TrafficAnalysis": ("list", "info"), "VolumeList": ("list", "info"),
}

# 非对称对象词：只给真正管理该对象的工具加分，避免把 Spring/JDK、DNS/域名等
# “相关概念”错误地做成全局同义词。动作增益随后负责区分同组兄弟工具。
OBJECT_GROUPS = (
    (("ssh", "sshd"), ("SSHConfig", "SSHInfo", "SSHIntrusion")),
    (("ip", "地址", "封禁"), ("FirewallIpList", "FirewallIpSet")),
    (("端口", "port"), ("FirewallPortList", "FirewallPortSet")),
    (("镜像", "image"), ("ImageList", "ImagePull")),
    (("compose", "编排", "应用栈"), ("ComposeList",)),
    (("network", "容器网络", "docker网络"), ("NetworkList",)),
    (("volume", "volumes", "存储卷"), ("VolumeList",)),
    (("spring", "springboot", "jar", "jdk"),
     ("JavaJdk", "JavaProjectControl", "JavaProjectCreate", "JavaProjectDelete",
      "JavaProjectInfo", "JavaProjectModify")),
    (("node", "nodejs", "npm", "pm2", "express", "koa", "nestjs"),
     ("NodeVersion", "NodeProjectControl", "NodeProjectCreate", "NodeProjectDelete",
      "NodeProjectInfo", "NodeProjectModify")),
    (("python", "django", "flask", "fastapi", "gunicorn", "uwsgi", "celery"),
     ("PythonEnv", "PythonVersion", "PythonProjectControl", "PythonProjectCreate",
      "PythonProjectDelete", "PythonProjectInfo", "PythonProjectModify",
      "PythonProjectService")),
    (("go", "golang"),
     ("GoVersion", "GoProjectControl", "GoProjectCreate", "GoProjectDelete",
      "GoProjectInfo", "GoProjectModify")),
    (("静态", "html", "前端"),
     ("HtmlProjectCreate", "HtmlProjectDelete", "HtmlProjectInfo", "HtmlProjectModify")),
    (("反向代理", "反代", "reverse proxy"),
     ("ProxyProjectCreate", "ProxyProjectDelete", "ProxyProjectInfo",
      "ProxyProjectModify", "ProxyWriteConfig")),
    (("版本", "version", "runtime", "运行环境"),
     ("GoVersion", "JavaJdk", "NodeVersion", "PythonVersion")),
)

TOOL_PHRASE_ALIASES = {
    "FirewallIpList": ("封禁了哪些", "哪些地址", "ip规则"),
    "SSHConfig": ("配置ssh", "ssh密钥", "重启sshd", "ssh key"),
    "SSHInfo": ("ssh状态", "sshd是否运行", "ssh登录配置"),
    "ServiceStatus": ("nginx是否", "mysql是否", "php-fpm是否",
                      "redis是否", "服务状态"),
    "SoftwareInstall": ("软件商店装", "安装软件", "装一下", "install software"),
    "SoftwareList": ("有没有安装", "是否安装", "installed software"),
    "SoftwareUninstall": ("移除掉", "卸掉", "remove software"),
    "SystemInfo": ("server memory", "server hardware", "服务器内存"),
}

# 面向检索的短语只描述工具真实具备的能力。它们比长 description 更适合区分
# 同一领域中的列表/创建/删除/控制等相邻工具，也不会改变暴露给模型的工具说明。
TOOL_SEARCH_HINTS = {
    "ComposeList": "compose 编排 应用栈 stack 列表 查看",
    "ContainerControl": "容器 container 启动 停止 重启 start stop restart",
    "ContainerDelete": "容器 container 删除 移除 强制删除 remove delete",
    "ContainerInspect": "容器 container 详情 检查 inspect 端口 挂载",
    "ContainerList": "容器 container 列表 查看 运行中的",
    "ContainerLogs": "容器 container 日志 输出 logs",
    "DatabaseBackup": "数据库 mysql 备份 快照 backup",
    "DatabaseCreate": "数据库 mysql 新建 创建 create",
    "DatabaseDelete": "数据库 mysql 删除 drop remove",
    "DatabaseList": "数据库 mysql 库 列表 有哪些 list",
    "DomainManage": "网站 站点 绑定域名 添加域名 删除域名 domain binding",
    "FirewallIpList": "防火墙 IP 规则 黑名单 白名单 封禁列表 blocked list",
    "FirewallIpSet": "防火墙 IP 规则 封禁 允许 放行 地址 set block allow",
    "FirewallPortList": "防火墙 端口 规则 开放列表 port list",
    "FirewallPortSet": "防火墙 端口 放行 开放 关闭 port allow set",
    "FirewallStatus": "防火墙 状态 开启 运行 firewall status running",
    "GoProjectControl": "Go Golang 项目 应用 进程 启动 停止 重启 control",
    "GoProjectCreate": "Go Golang 项目 应用 部署 新建 创建 create deploy",
    "GoProjectDelete": "Go Golang 项目 应用 删除 移除 delete remove",
    "GoProjectInfo": "Go Golang 项目 应用 列表 详情 状态 info list",
    "GoProjectModify": "Go Golang 项目 应用 修改 配置 端口 启动命令 modify",
    "GoVersion": "Go Golang 版本 环境 toolchain 安装 管理",
    "HtmlProjectCreate": "HTML 静态 网站 前端 项目 部署 创建 publish static",
    "HtmlProjectDelete": "HTML 静态 网站 项目 删除 移除 delete",
    "HtmlProjectInfo": "HTML 静态 网站 项目 列表 详情 查看 info",
    "HtmlProjectModify": "HTML 静态 网站 项目 修改 路径 域名 modify",
    "ImageList": "Docker 容器 镜像 image 列表 查看 list",
    "ImagePull": "Docker 容器 镜像 image 拉取 下载 pull",
    "JavaJdk": "Java JDK 版本 环境 安装 管理 runtime",
    "JavaProjectControl": "Java JAR Spring SpringBoot 项目 进程 启动 停止 重启",
    "JavaProjectCreate": "Java JAR Spring SpringBoot 项目 应用 部署 创建",
    "JavaProjectDelete": "Java JAR Spring SpringBoot 项目 应用 删除 移除",
    "JavaProjectInfo": "Java JAR Spring SpringBoot 项目 应用 列表 详情 状态",
    "JavaProjectModify": "Java JAR Spring SpringBoot 项目 修改 参数 启动命令",
    "MysqlExecute": "MySQL SQL 写操作 execute insert update delete alter",
    "MysqlQuery": "MySQL SQL 查询 只读 select show describe 表数据",
    "NetworkList": "Docker 容器 网络 network 列表 查看",
    "NodeProjectControl": "Node NodeJS npm pm2 项目 进程 启动 停止 重启",
    "NodeProjectCreate": "Node NodeJS npm Express Koa NestJS 项目 部署 创建",
    "NodeProjectDelete": "Node NodeJS npm pm2 项目 删除 移除",
    "NodeProjectInfo": "Node NodeJS npm pm2 项目 列表 详情 状态",
    "NodeProjectModify": "Node NodeJS npm pm2 项目 修改 端口 启动命令",
    "NodeVersion": "Node NodeJS 版本 环境 runtime 安装 管理",
    "OneClickDeploy": "一键部署 CMS 应用 WordPress WP Typecho Discuz 织梦 博客",
    "ProxyProjectCreate": "反向代理 反代 proxy 项目 新建 创建 nginx",
    "ProxyProjectDelete": "反向代理 反代 proxy 项目 删除 移除",
    "ProxyProjectInfo": "反向代理 反代 proxy 项目 列表 详情 查看",
    "ProxyProjectModify": "反向代理 反代 proxy 项目 修改 域名 启停",
    "ProxyWriteConfig": "反向代理 反代 proxy nginx 配置 conf 编辑 覆盖",
    "PythonEnv": "Python 虚拟环境 venv virtualenv pip 包 依赖 安装",
    "PythonProjectControl": "Python Django Flask FastAPI Gunicorn uWSGI 项目 进程 启动 停止 重启",
    "PythonProjectCreate": "Python Django Flask FastAPI 项目 应用 部署 创建",
    "PythonProjectDelete": "Python Django Flask FastAPI 项目 应用 删除 移除",
    "PythonProjectInfo": "Python Django Flask FastAPI 项目 应用 列表 详情 状态",
    "PythonProjectModify": "Python Django Flask FastAPI Gunicorn 项目 修改 端口 启动参数",
    "PythonProjectService": "Python 项目 关联进程 Celery worker beat 服务 管理",
    "PythonVersion": "Python 版本 环境 runtime 安装 管理",
    "SSHConfig": "SSH sshd 配置 密钥认证 key 重启 restart",
    "SSHInfo": "SSH sshd 状态 登录配置 密码 密钥 查看 info",
    "SSHIntrusion": "SSH 异常登录 爆破 入侵 登录失败 brute force statistics",
    "SecurityCheck": "服务器 安全检查 安全评分 风险项 审计 dangerous audit",
    "ServerIP": "服务器 公网 内网 IP 地址 network address",
    "ServiceControl": "系统 服务 service 启动 停止 重启 nginx mysql php-fpm redis",
    "ServiceStatus": "系统 服务 service 状态 运行 nginx mysql php-fpm redis",
    "SiteBackup": "网站 站点 备份 打包 快照 backup",
    "SiteCertList": "证书库 SSL certificate 列表 到期 过期 剩余天数",
    "SiteConfig": "网站 站点 配置 PHP 版本 运行目录 首页 伪静态 rewrite",
    "SiteControl": "网站 站点 启动 停止 启用 停用 start stop",
    "SiteCreate": "网站 站点 建站 新建 创建 PHP website site",
    "SiteDelete": "网站 站点 删除 移除 目录 delete remove",
    "SiteGetConfig": "网站 站点 nginx apache webserver 配置文件 查看 读取",
    "SiteList": "网站 站点 列表 有哪些 查看 list",
    "SiteLogs": "网站 站点 访问日志 502 500 请求 排查 access logs",
    "SiteSSLApply": "网站 站点 SSL HTTPS Let's Encrypt 申请 签发 启用 issue",
    "SiteSSLDeploy": "网站 站点 SSL HTTPS 证书 部署 安装 PEM 私钥 certificate",
    "SiteTraffic": "单个 网站 站点 流量 UV PV 请求 趋势 traffic",
    "SoftwareInstall": "软件 商店 应用 安装 install package",
    "SoftwareList": "软件 商店 应用 列表 已安装 可安装 list",
    "SoftwareUninstall": "软件 商店 应用 卸载 移除 uninstall remove",
    "SystemInfo": "服务器 系统信息 CPU 内存 磁盘 负载 硬件 使用率 system info",
    "TrafficAnalysis": "全部网站 全站 聚合 流量 排行 总览 七天 趋势 traffic ranking",
    "VolumeList": "Docker 容器 存储卷 volume volumes 列表 查看",
}

# 当前专用工具目录明确不具备的能力。命中这些完整能力短语时返回无匹配，避免
# 用“备份”冒充“恢复”、用“绑定域名”冒充 DNS 等危险的假阳性。
UNSUPPORTED_CAPABILITY_PATTERNS = (
    r"(?:计划任务|定时任务|cron|scheduler|每.{0,6}(?:分钟|小时|天).{0,6}(?:执行|运行))",
    r"(?:dns\s*(?:解析|记录)|(?:添加|配置|修改|删除).{0,8}(?:a|aaaa|mx|cname)\s*记录|解析到)",
    r"(?:(?:恢复|还原|restore|recover).{0,12}(?:备份|backup|数据库|网站|站点)|"
    r"(?:备份|backup|数据库|网站|站点).{0,12}(?:恢复|还原|restore|recover))",
    r"(?:监控告警|告警历史|性能监控|(?:cpu|内存|负载).{0,10}(?:告警|通知))",
    r"(?:ftp|sftp).{0,8}(?:用户|账号|账户)",
    r"(?:waf|防篡改)",
    r"(?:邮件服务器|邮件队列|发送.{0,4}邮件)",
    r"(?:面板.{0,8}(?:api\s*密钥|登录密码|用户名|端口))",
    r"(?:linux|系统).{0,5}(?:用户|管理员用户)",
    r"(?:文件.{0,8}(?:所有者|权限))",
    r"(?:扩容|调整).{0,8}(?:磁盘|分区)",
    r"(?:迁移|同步).{0,8}(?:网站|站点).{0,8}(?:服务器|对象存储)",
    r"(?:cdn|云存储|对象存储|存储桶)",
    r"(?:购买|续费).{0,4}域名",
    r"(?:kubernetes|k8s)",
    r"(?:数据库|mysql).{0,8}(?:主从|复制)",
    r"(?:创建|新建).{0,8}redis.{0,8}(?:实例|数据库|缓存)",
    r"(?:费用|账单)",
    r"(?:升级|更新).{0,5}(?:linux\s*)?内核",
)

# 补充常见业务叫法。每组注释为当前生产配置的 Top-3 离线命中数和召回率。
# 测试范围：当前 82 工具 development 82 条 + validation 82 条；
# 仅统计查询中实际出现该组任一叫法的正样本，不包含 holdout。
SYNONYM_GROUPS = (
    ("网站", "站点", "建站", "website", "site"),  # Top-3 27/27，100.0%
    ("数据库", "db", "database", "mysql", "mariadb"),  # Top-3 12/12，100.0%
    ("证书", "ssl", "https", "certificate"),  # Top-3 6/6，100.0%
    ("备份", "快照", "backup", "snapshot"),  # Top-3 4/4，100.0%
    ("防火墙", "端口规则", "firewall", "port rule"),  # Top-3 4/4，100.0%
    ("插件", "软件商店", "应用商店", "plugin", "app store"),  # Top-3 3/3，100.0%
    ("反向代理", "反代", "reverse proxy", "proxy"),  # Top-3 7/7，100.0%
    ("日志", "log", "logs"),  # Top-3 2/2，100.0%
    ("服务", "进程", "service", "process"),  # Top-3 8/8，100.0%
    ("容器", "docker", "container"),  # Top-3 18/18，100.0%
    # ("文件传输", "ftp", "sftp"),  # 不计划实现
    ("卸载软件", "移除软件", "卸载", "uninstall", "remove"),  # Top-3 1/1，100.0%
    ("流量", "带宽", "访问量", "uv", "pv", "traffic", "bandwidth"),  # Top-3 3/3，100.0%
    ("域名", "绑定域名", "domain", "domain binding"),  # Top-3 4/4，100.0%
    ("系统信息", "服务器配置", "cpu", "内存", "磁盘占用", "负载", "system info"),  # Top-3 2/2，100.0%
    ("go", "golang"),  # Top-3 12/12，100.0%
    ("虚拟环境", "venv", "virtualenv"),  # Top-3 2/2，100.0%
)


class ToolRank(object):
    """管理工具分词、BM25F 索引缓存和相关度排序。"""

    _lock = threading.Lock()
    _index_key = None
    _index = None

    def __init__(self, records):
        """构建一个只读的稀疏 BM25F 索引。"""
        self.records = records
        self.postings = defaultdict(lambda: defaultdict(dict))
        self.lengths = []
        self.words = []
        totals = dict((field, 0) for field in FIELD_WEIGHTS)

        for doc_id, record in enumerate(records):
            lengths = {}
            document_words = set()
            for field in FIELD_WEIGHTS:
                counts = Counter(self.split_words(record.get(field, "")))
                document_words.update(counts)
                length = sum(counts.values())
                lengths[field] = length
                totals[field] += length
                for word, count in counts.items():
                    self.postings[word][doc_id][field] = count
            self.lengths.append(lengths)
            self.words.append(document_words)

        count = float(len(records))
        self.average_lengths = dict(
            (field, totals[field] / count if count else 0.0)
            for field in FIELD_WEIGHTS
        )

    @staticmethod
    def normalize_text(text):
        """统一文本格式，保留中文、英文、数字和下划线。"""
        if not isinstance(text, str):
            return ""
        text = unicodedata.normalize("NFKC", text).lower()
        text = re.sub(r"[^a-z0-9_\u4e00-\u9fff]+", " ", text)
        return " ".join(text.split())

    @staticmethod
    def _split_camel(text):
        """在英文大小写单词边界插入空格。"""
        text = unicodedata.normalize(
            "NFKC", text if isinstance(text, str) else ""
        )
        text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
        return re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)

    @classmethod
    def split_words(cls, text):
        """拆分中英文文本，并为连续中文生成单字、双字和三字片段。"""
        words = []
        normalized = cls.normalize_text(cls._split_camel(text))
        for part in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", normalized):
            if re.match(r"^[\u4e00-\u9fff]+$", part):
                part_words = [part]
                # 单字片段：口语查询常靠单字（站/删/库）命中，双字三字 ngram 产不出
                part_words.extend(part[index:index + 1]
                                  for index in range(len(part)))
                if len(part) > 1:
                    part_words.extend(part[index:index + 2]
                                      for index in range(len(part) - 1))
                if len(part) > 2:
                    part_words.extend(part[index:index + 3]
                                      for index in range(len(part) - 2))
                words.extend(dict.fromkeys(part_words))
                continue
            part_words = [part]
            part_words.extend(item for item in part.split("_")
                              if item and item != part)
            part_words.extend(re.findall(r"[a-z]+|[0-9]+", part))
            words.extend(dict.fromkeys(part_words))
        return words

    @staticmethod
    def _limited_text(parts):
        """合并文本并限制索引字段大小，避免异常 schema 放大内存。"""
        result = []
        remaining = MAX_INDEX_TEXT_CHARS
        for value in parts:
            if remaining <= 0:
                break
            if not isinstance(value, str):
                value = str(value)
            value = value.strip()
            if not value:
                continue
            value = value[:remaining]
            result.append(value)
            remaining -= len(value) + 1
        return " ".join(result)

    @classmethod
    def _schema_text(cls, schema):
        """从参数 schema 提取参数名、说明和枚举值。"""
        names = []
        descriptions = []

        def walk(value, depth):
            if depth > MAX_SCHEMA_DEPTH:
                return
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "properties" and isinstance(item, dict):
                        names.extend(str(name) for name in item)
                        for child in item.values():
                            walk(child, depth + 1)
                    elif (key in ("title", "description") and
                          isinstance(item, str)):
                        descriptions.append(item)
                    elif key in ("required", "enum") and isinstance(item, list):
                        names.extend(
                            str(entry) for entry in item
                            if isinstance(entry, (str, int, float))
                        )
                    elif isinstance(item, (dict, list)):
                        walk(item, depth + 1)
            elif isinstance(value, list):
                for item in value:
                    walk(item, depth + 1)

        walk(schema, 0)
        return cls._limited_text(names), cls._limited_text(descriptions)

    @classmethod
    def _tool_record(cls, tool):
        """构造不会持有原工具对象的可检索记录。"""
        if not isinstance(tool, dict):
            return None
        tool_id = str(tool.get("tool_id", "") or "").strip()
        if not tool_id:
            return None
        arg_name, arg_description = cls._schema_text(
            tool.get("input_schema", {})
        )
        actions = TOOL_ACTIONS.get(tool_id)
        if actions is None:
            normalized_id = cls.normalize_text(cls._split_camel(tool_id))
            actions = tuple(
                action for action, markers in ACTION_ID_MARKERS.items()
                if any(marker in normalized_id.split() for marker in markers)
            )
        return {
            "tool_id": tool_id,
            "name": cls._limited_text([tool.get("name", "")]),
            "hint": cls._limited_text([
                TOOL_SEARCH_HINTS.get(tool_id, tool.get("name", ""))
            ]),
            "category": cls._limited_text([tool.get("category", "")]),
            "description": cls._limited_text([tool.get("description", "")]),
            "arg_name": arg_name,
            "arg_description": arg_description,
            "_actions": tuple(actions),
        }

    @classmethod
    def _catalog_snapshot(cls, tools):
        """返回确定性目录快照和本次调用的最新工具映射。"""
        records = []
        current_tools = {}
        for tool in tools or []:
            record = cls._tool_record(tool)
            if record is None or record["tool_id"] in current_tools:
                continue
            records.append(record)
            current_tools[record["tool_id"]] = tool
        records.sort(key=lambda item: item["tool_id"])
        raw = json.dumps(
            records, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest(), records, current_tools

    @classmethod
    def _get_index(cls, key, records):
        """复用唯一的当前索引；目录变化时原子替换。"""
        with cls._lock:
            if cls._index is not None and cls._index_key == key:
                return cls._index
            index = cls(records)
            cls._index_key = key
            cls._index = index
            return index

    @classmethod
    def clear_cache(cls):
        """清空当前索引，供测试和显式刷新使用。"""
        with cls._lock:
            cls._index_key = None
            cls._index = None

    @classmethod
    def _query_words(cls, query):
        """生成带权查询词，业务同义词使用较低权重。"""
        words = dict((word, 1.0) for word in cls.split_words(query))
        normalized = cls.normalize_text(query)
        compact = normalized.replace(" ", "").replace("_", "")
        original_words = set(words)
        for group in SYNONYM_GROUPS:
            matched = False
            for alias in group:
                alias_normalized = cls.normalize_text(alias)
                alias_compact = alias_normalized.replace(" ", "").replace("_", "")
                alias_words = set(cls.split_words(alias))
                has_chinese = bool(re.search(
                    r"[\u4e00-\u9fff]", alias_normalized
                ))
                if ((has_chinese and alias_compact and
                     alias_compact in compact) or
                        (not has_chinese and alias_normalized and
                         (alias_normalized in original_words or
                          (" " in alias_normalized and
                           alias_normalized in normalized))) or
                        (alias_words and alias_words <= original_words)):
                    matched = True
                    break
            if not matched:
                continue
            for alias in group:
                for word in cls.split_words(alias):
                    words.setdefault(word, 0.35)
        return words

    def _bm25_scores(self, query_words):
        """计算当前索引的稀疏 BM25F 分数。"""
        scores = defaultdict(float)
        document_count = len(self.records)
        for word, query_weight in query_words.items():
            posting = self.postings.get(word)
            if not posting:
                continue
            document_frequency = len(posting)
            inverse_frequency = math.log(
                1.0 + (document_count - document_frequency + 0.5) /
                (document_frequency + 0.5)
            )
            for doc_id, fields in posting.items():
                frequency = 0.0
                for field, count in fields.items():
                    average = self.average_lengths[field]
                    length = self.lengths[doc_id][field]
                    normalizer = 1.0
                    if average > 0:
                        normalizer = (
                            1.0 - BM25_B + BM25_B * length / average
                        )
                    frequency += FIELD_WEIGHTS[field] * count / normalizer
                scores[doc_id] += query_weight * inverse_frequency * (
                    (BM25_K1 + 1.0) * frequency / (BM25_K1 + frequency)
                )
        return scores

    @classmethod
    def _compact(cls, text):
        """生成用于标识符精确比较的紧凑文本。"""
        return cls.normalize_text(text).replace(" ", "").replace("_", "")

    @classmethod
    def _query_has_alias(cls, normalized_query, alias):
        """按中文短语或完整英文 token 匹配别名，避免 ``ip`` 命中 script。"""
        normalized_alias = cls.normalize_text(alias)
        if not normalized_alias:
            return False
        if re.search(r"[\u4e00-\u9fff]", normalized_alias):
            return cls._compact(normalized_alias) in cls._compact(normalized_query)
        if " " in normalized_alias:
            return normalized_alias in normalized_query
        return normalized_alias in set(re.findall(
            r"[a-z0-9_]+", normalized_query
        ))

    @classmethod
    def _query_features(cls, query):
        """一次性提取动作、对象和工具短语，避免对每个候选重复解析。"""
        normalized = cls.normalize_text(query)
        actions = set(
            action for action, aliases in ACTION_ALIASES.items()
            if any(cls._query_has_alias(normalized, alias)
                   for alias in aliases)
        )
        object_tool_counts = Counter()
        for aliases, tool_ids in OBJECT_GROUPS:
            if any(cls._query_has_alias(normalized, alias)
                   for alias in aliases):
                object_tool_counts.update(tool_ids)
        phrase_tool_ids = set()
        for tool_id, aliases in TOOL_PHRASE_ALIASES.items():
            if any(cls._query_has_alias(normalized, alias)
                   for alias in aliases):
                phrase_tool_ids.add(tool_id)
        return normalized, actions, object_tool_counts, phrase_tool_ids

    @classmethod
    def _exact_score(cls, query, query_words, record, document_words,
                     query_features=None):
        """为标识符、名称、分类、参数和词覆盖率提供确定性增强。"""
        if query_features is None:
            query_features = cls._query_features(query)
        normalized, query_actions, object_tool_counts, phrase_tool_ids = query_features
        compact = cls._compact(query)
        tool_id = cls.normalize_text(record["tool_id"])
        name = cls.normalize_text(record["name"])
        category = cls.normalize_text(record["category"])
        arg_name = cls.normalize_text(record["arg_name"])
        description = cls.normalize_text(record["description"])
        score = 0.0

        tool_actions = set(record.get("_actions", ()))
        score += ACTION_MATCH_BOOST * len(query_actions & tool_actions)
        if query_actions and tool_actions and not (query_actions & tool_actions):
            score -= ACTION_MISMATCH_PENALTY
        score += OBJECT_MATCH_BOOST * object_tool_counts.get(
            record["tool_id"], 0
        )
        if record["tool_id"] in phrase_tool_ids:
            score += PHRASE_MATCH_BOOST

        if tool_id == normalized:
            score += 100.0
        if compact and cls._compact(record["tool_id"]) == compact:
            score += 90.0
        if name == normalized:
            score += 70.0
        elif normalized and normalized in name:
            score += 30.0
        if normalized and (
                tool_id.startswith(normalized) or
                cls._compact(record["tool_id"]).startswith(compact)):
            score += 45.0
        if category == normalized:
            score += 18.0
        elif normalized and normalized in category:
            score += 10.0
        if normalized and normalized in arg_name:
            score += 12.0
        if normalized and normalized in description:
            score += 8.0

        original_words = set(
            word for word, weight in query_words.items() if weight >= 1.0
        )
        if original_words:
            score += (
                10.0 * len(original_words & document_words) /
                len(original_words)
            )
        return score

    @classmethod
    def rank_tools(cls, query, tools):
        """按相关度返回 ``(分数, 工具 ID, 最新工具对象)`` 列表。"""
        normalized_query = cls.normalize_text(query)
        if any(re.search(pattern, normalized_query, re.IGNORECASE)
               for pattern in UNSUPPORTED_CAPABILITY_PATTERNS):
            return []
        key, records, current_tools = cls._catalog_snapshot(tools)
        if not records:
            return []
        index = cls._get_index(key, records)
        query_words = cls._query_words(query)
        query_features = cls._query_features(query)
        scores = index._bm25_scores(query_words)

        for doc_id, record in enumerate(index.records):
            exact = cls._exact_score(
                query, query_words, record, index.words[doc_id], query_features
            )
            if exact > 0:
                scores[doc_id] += exact

        ranked = []
        for doc_id, score in scores.items():
            tool_id = index.records[doc_id]["tool_id"]
            tool = current_tools.get(tool_id)
            if score > 0 and tool is not None:
                ranked.append((score, tool_id, tool))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return ranked
