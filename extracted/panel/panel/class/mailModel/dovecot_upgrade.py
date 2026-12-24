#!/usr/bin/python
#coding: utf-8
# +-------------------------------------------------------------------
# | Dovecot 2.3 -> 2.4 配置升级脚本
# +-------------------------------------------------------------------
# | Copyright (c) 2015-2099 aaPanel(www.aapanel.com) All rights reserved.
# +-------------------------------------------------------------------

# +--------------------------------------------------------------------
# |   在 Dovecot 2.4 中配置语法发生大量变化:
# |    - 配置文件第一个设置必须是 dovecot_config_version
# |    - plugin { } 区块被移除,插件设置改为全局
# |    - protocols = imap pop3 lmtp 改为 protocols { imap = yes }
# |    - mail_location 拆分为 mail_driver + mail_path
# |    - ssl_cert/ssl_key 改为 ssl_server { cert_file/key_file }
# |    - sieve 脚本改为 sieve_script <name> { } 区块
# |    - SQL 认证的 driver/connect 改为全局 sql_driver/sqlite_path
# |
# |   本脚本将 /etc/dovecot 下的旧 2.3 配置迁移为 2.4 新语法,保留原有配置项。
# |   幂等:已迁移或本就是 2.4 的配置会安全跳过,可重复执行。
# +--------------------------------------------------------------------
import os
import re
import shutil
import time

DOVECOT_DIR = '/etc/dovecot'
BACKUP_DIR_PREFIX = '/etc/dovecot.bak.upgrade'


# ---------------------------------------------------------------
# 版本判断
# ---------------------------------------------------------------
def get_dovecot_version():
    """获取 dovecot 版本号,如 2.4.1;失败返回空串"""
    import public
    ver = ''
    try:
        if os.path.exists('/etc/redhat-release'):
            ver = public.ExecShell(
                'rpm -qa | grep dovecot | grep -v pigeonhole')[0].split('-')[1]
        else:
            ver = public.ExecShell(
                "dpkg -l|grep dovecot-core|awk -F':' '{print $2}'")[0].strip()
    except Exception:
        pass
    return ver


def is_dovecot_v24():
    """判断 dovecot 是否 >= 2.4"""
    m = re.match(r'(\d+)\.(\d+)', get_dovecot_version())
    if not m:
        return False
    major, minor = int(m.group(1)), int(m.group(2))
    return major > 2 or (major == 2 and minor >= 4)


# ---------------------------------------------------------------
# 文件读写辅助
# ---------------------------------------------------------------
def _read(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r') as f:
            return f.read()
    except Exception:
        return None


def _write(path, content):
    try:
        with open(path, 'w') as f:
            f.write(content)
        return True
    except Exception:
        return False


def _fix_mail_vars(path):
    """邮件目录中的旧变量 %d/%n/%u 转为 2.4 的 %{...} 语法"""
    path = path.replace('%d', '%{user|domain}')
    path = path.replace('%n', '%{user|username}')
    path = path.replace('%u', '%{user}')
    return path


# ---------------------------------------------------------------
# 各配置文件的 2.3 -> 2.4 迁移(均为幂等操作,返回 (新内容, 是否变更))
# ---------------------------------------------------------------
def _upgrade_dovecot_conf(conf):
    """dovecot.conf:版本行置首、protocols 区块化、移除空 dict 块"""
    if conf is None:
        return conf, False
    changed = False
    if 'dovecot_config_version' not in conf:
        header = 'dovecot_config_version = 2.4.0\ndovecot_storage_version = 2.4.0'
        lines = conf.split('\n')
        for i, line in enumerate(lines):
            if line.strip() and not line.lstrip().startswith('#'):
                lines.insert(i, header)
                changed = True
                break
        else:
            lines.append(header)
            changed = True
        conf = '\n'.join(lines)

    if re.search(r'^\s*protocols\s*=\s*imap', conf, re.M):
        def repl(m):
            names = m.group(1).strip().split()
            body = '\n'.join('  {0} = yes'.format(n) for n in names)
            return 'protocols {\n' + body + '\n}'
        conf = re.sub(r'^\s*protocols\s*=\s*(.+?)\s*$', repl, conf, flags=re.M)
        changed = True

    # 移除只含注释的空 dict { } 块(2.4 中空 dict 块报错)
    new_conf = re.sub(r'dict\s*\{\s*(?:#[^\n]*\n?|\s)*\}', '', conf)
    if new_conf != conf:
        conf = new_conf
        changed = True
    return conf, changed


def _upgrade_10_mail(conf):
    """10-mail.conf: mail_location = maildir:<path> 拆分为 mail_driver + mail_path"""
    if conf is None:
        return conf, False
    def repl(m):
        path = _fix_mail_vars(m.group(1).strip())
        return 'mail_driver = maildir\nmail_path = {0}'.format(path)
    new_conf = re.sub(r'^\s*mail_location\s*=\s*maildir:\s*(\S+)\s*$', repl, conf, flags=re.M)
    return new_conf, new_conf != conf


def _upgrade_10_ssl(conf):
    """10-ssl.conf: ssl_cert/ssl_key 改为 ssl_server { cert_file/key_file }"""
    if conf is None:
        return conf, False
    if 'ssl_server' in conf and 'ssl_cert' not in conf:
        return conf, False  # 已是新格式
    cert_m = re.search(r'^\s*ssl_cert\s*=\s*<(\S+?)\s*$', conf, re.M)
    key_m = re.search(r'^\s*ssl_key\s*=\s*<(\S+?)\s*$', conf, re.M)
    if not cert_m and not key_m:
        return conf, False
    cert = cert_m.group(1) if cert_m else ''
    key = key_m.group(1) if key_m else ''
    # 2.3 模板常为 /etc/pki/dovecot/...(CentOS 路径),Debian 上不存在则回退
    if cert and not os.path.exists(cert):
        cert = '/etc/dovecot/private/dovecot.pem'
    if key and not os.path.exists(key):
        key = '/etc/dovecot/private/dovecot.key'
    conf = re.sub(r'^\s*ssl_cert\s*=\s*<.+$', '', conf, flags=re.M)
    conf = re.sub(r'^\s*ssl_key\s*=\s*<.+$', '', conf, flags=re.M)
    block = 'ssl_server {{\n  cert_file = {0}\n  key_file = {1}\n}}'.format(cert, key)
    m = re.search(r'^\s*ssl\s*=\s*\S+\s*$', conf, re.M)
    if m:
        conf = conf[:m.end()] + '\n' + block + conf[m.end():]
    else:
        conf = conf + '\n' + block
    return conf, True


def _upgrade_10_auth(conf):
    """10-auth.conf: 移除 2.4 已废弃的 disable_plaintext_auth"""
    if conf is None:
        return conf, False
    new_conf = re.sub(r'^\s*disable_plaintext_auth\s*=.*$', '', conf, flags=re.M)
    return new_conf, new_conf != conf


def _upgrade_mail_plugins(conf):
    """20-imap.conf / 20-lmtp.conf: mail_plugins = $mail_plugins xxx 改为区块形式"""
    if conf is None:
        return conf, False
    def repl(m):
        names = [n for n in m.group(1).replace('$mail_plugins', '').split() if n]
        if not names:
            return ''
        body = ''.join('  {0} = yes\n'.format(n) for n in names)
        return 'mail_plugins {\n' + body + '}'
    new_conf = re.sub(r'^\s*mail_plugins\s*=\s*\$mail_plugins\s*(.*)$', repl, conf, flags=re.M)
    return new_conf, new_conf != conf


def _upgrade_90_sieve(conf):
    """90-sieve.conf: 移除 plugin { } 区块,改为全局设置 + sieve_script 区块"""
    if conf is None:
        return conf, False
    if 'plugin {' not in conf or 'sieve_script' in conf:
        return conf, False  # 已迁移
    m = re.search(r'plugin\s*\{(.*?)\n\}', conf, re.S)
    if not m:
        return conf, False
    settings = {}
    for line in m.group(1).split('\n'):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        mm = re.match(r'(\w+)\s*=\s*(.+)$', line)
        if mm:
            settings[mm.group(1).strip()] = mm.group(2).strip()

    blocks = []
    for k in ('sieve_plugins', 'sieve_pipe_bin_dir', 'sieve_global_extensions'):
        if k in settings:
            blocks.append('{0} = {1}'.format(k, settings[k]))

    if 'sieve' in settings:
        loc = settings['sieve']
        path, active = loc, None
        mm = re.match(r'file:(.*?);active=(.*)$', loc)
        if mm:
            path, active = mm.group(1), mm.group(2)
        if active:
            blocks.append('sieve_script personal {{\n  path = {0}\n  active_path = {1}\n}}'.format(path, active))
        else:
            blocks.append('sieve_script personal {{\n  path = {0}\n}}'.format(path))

    if 'sieve_before' in settings:
        blocks.append('sieve_script before {{\n  path = {0}\n}}'.format(settings['sieve_before']))

    if 'imapsieve_mailbox1_name' in settings:
        name = settings['imapsieve_mailbox1_name']
        before = settings.get('imapsieve_mailbox1_before', '')
        if before.startswith('file:'):
            before = before[5:]
        blocks.append('mailbox {0} {{\n  sieve_script report-spam {{\n    type = before\n    cause = copy\n    path = {1}\n  }}\n}}'.format(name, before))

    if 'imapsieve_mailbox2_name' in settings:
        frm = settings.get('imapsieve_mailbox2_from', settings['imapsieve_mailbox2_name'])
        before = settings.get('imapsieve_mailbox2_before', '')
        if before.startswith('file:'):
            before = before[5:]
        blocks.append('imapsieve_from {0} {{\n  sieve_script report-ham {{\n    type = before\n    cause = copy\n    path = {1}\n  }}\n}}'.format(frm, before))

    new_content = '\n'.join(blocks)
    conf = conf[:m.start()] + new_content + conf[m.end():]
    return conf, True


def _upgrade_90_quota(conf):
    """90-quota.conf: 确保定义 2.4 的 quota root(quota "User quota" { })"""
    if conf is None:
        return conf, False
    if re.search(r'^\s*quota\s+"User quota"\s*\{', conf, re.M):
        return conf, False  # 已定义
    block = """
##
## 已从 Dovecot 2.3 迁移至 2.4 语法:
##   - 2.4 中 quota root 需显式定义(quota "名字" { }),并配合 userdb 返回的
##     quota_storage_size 字段设置每个用户的容量(见 auth-sql.conf.ext)
##   - 保持默认 count 驱动;限额由 userdb 按用户下发,quota<=0 时 userdb 返回
##     空值,此处沿用 dovecot 默认 unlimited(与 2.3 中 0=无限一致)
##

quota "User quota" {
  driver = count
}
"""
    return conf + block, True


def _ensure_auth_sql(conf):
    """auth-sql.conf.ext: 补全缺失的 passdb/userdb SQL 定义(2.4 全局连接)"""
    if conf is None:
        return conf, False
    # 仅当存在"激活"的 passdb sql 时才认为已配置(注释示例如 #passdb sql { 不算)
    if re.search(r'^\s*passdb\s+sql\b', conf, re.M):
        return conf, False  # 已配置
    block = """
# Dovecot 2.4 SQL 认证配置(SQLite):SQL 连接改为全局设置,并补全 passdb/userdb
sql_driver = sqlite
sqlite_path = /www/vmail/postfixadmin.db
sqlite_journal_mode = wal

# Dovecot 2.4 默认拒绝 MD5-CRYPT 等弱密码方案(auth_allow_weak_schemes = no),
# 而邮局邮箱密码以 MD5-CRYPT 存储在 mailbox 表,必须显式放行才能登录
# (已由用户确认采用放行弱密码方案)
auth_allow_weak_schemes = yes

passdb sql {
  default_password_scheme = MD5-CRYPT
  query = SELECT username as user, password FROM mailbox WHERE username = '%{user}' AND active = 1
}

userdb sql {
  # 2.4 中配额由 quota_storage_size 字段下发(字节值 + 'B'),不再用 2.3 的
  # quota = maildir:storage=<size> 规则串(2.4 中会被当作 quota root 过滤器导致
  # "Quota root ... unexpectedly not found");quota<=0 返回空值=无限,与 2.3 一致
  query = SELECT '/www/vmail/%{user|domain}/%{user|username}' as home, 'maildir:/www/vmail/%{user|domain}/%{user|username}' as mail, 150 AS uid, 8 AS gid, CASE WHEN quota > 0 THEN quota || 'B' END AS quota_storage_size FROM mailbox WHERE username = '%{user}' AND active = 1
}
"""
    return conf + block, True


def _ensure_auth_include(conf):
    """10-auth.conf: 确保启用 auth-sql.conf.ext(而非空的 auth-system)"""
    if conf is None:
        return conf, False
    new_conf = re.sub(r'^#?\s*!include\s+auth-system\.conf\.ext\s*$',
                      '#!include auth-system.conf.ext', conf, flags=re.M)
    new_conf = re.sub(r'^#\s*!include\s+auth-sql\.conf\.ext\s*$',
                      '!include auth-sql.conf.ext', new_conf, flags=re.M)
    return new_conf, new_conf != conf


# ---------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------
def upgrade_conf_files():
    """执行 2.3 -> 2.4 配置迁移,返回变更的文件名列表"""
    changed_files = []

    path = os.path.join(DOVECOT_DIR, 'dovecot.conf')
    conf = _read(path)
    if conf is not None:
        conf, changed = _upgrade_dovecot_conf(conf)
        if changed:
            _write(path, conf)
            changed_files.append('dovecot.conf')

    mapping = {
        '10-mail.conf': _upgrade_10_mail,
        '10-ssl.conf': _upgrade_10_ssl,
        '10-auth.conf': _upgrade_10_auth,
        '20-imap.conf': _upgrade_mail_plugins,
        '20-lmtp.conf': _upgrade_mail_plugins,
        '90-sieve.conf': _upgrade_90_sieve,
        '90-quota.conf': _upgrade_90_quota,
        'auth-sql.conf.ext': _ensure_auth_sql,
    }
    for fname, fn in mapping.items():
        path = os.path.join(DOVECOT_DIR, 'conf.d', fname)
        conf = _read(path)
        if conf is None:
            continue
        conf, changed = fn(conf)
        if changed:
            _write(path, conf)
            changed_files.append('conf.d/' + fname)

    # 确保 10-auth.conf 启用 auth-sql(放在最后,因为需要先有 passdb 定义)
    path = os.path.join(DOVECOT_DIR, 'conf.d', '10-auth.conf')
    conf = _read(path)
    if conf is not None:
        conf, changed = _ensure_auth_include(conf)
        if changed:
            _write(path, conf)
            changed_files.append('conf.d/10-auth.conf')

    return changed_files


def validate_conf():
    """用 doveconf 校验配置是否可解析"""
    import public
    out = public.ExecShell('doveconf -n')[0]
    return 'Fatal' not in out


def _backup():
    """备份当前配置目录"""
    import public
    ts = time.strftime('%Y%m%d_%H%M%S')
    bak = '{0}.{1}'.format(BACKUP_DIR_PREFIX, ts)
    public.ExecShell('cp -a {0} {1}'.format(DOVECOT_DIR, bak))
    return bak


def upgrade_if_needed():
    """
    入口:根据 dovecot 版本判断是否执行 2.3 -> 2.4 配置升级
    返回 (是否需要升级, 是否成功, 变更文件列表)
    """
    if not is_dovecot_v24():
        return (False, False, [])
    bak = _backup()
    changed = upgrade_conf_files()
    if not changed:
        return (True, True, [])  # 已是 2.4,无需变更
    import public
    ok = validate_conf()
    if ok:
        public.ExecShell('systemctl restart dovecot')
    else:
        # 校验失败,回滚
        public.ExecShell('rm -rf {0} && mv {1} {0}'.format(DOVECOT_DIR, bak))
    return (True, ok, changed)


if __name__ == '__main__':
    print('dovecot version: {0}'.format(get_dovecot_version()))
    print('is v2.4: {0}'.format(is_dovecot_v24()))
    need, ok, files = upgrade_if_needed()
    print('need upgrade: {0}'.format(need))
    print('upgrade success: {0}'.format(ok))
    print('changed files: {0}'.format(files))
