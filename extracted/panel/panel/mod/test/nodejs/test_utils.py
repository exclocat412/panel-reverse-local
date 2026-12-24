# coding: utf-8
# -------------------------------------------------------------------
# 宝塔Linux面板
# -------------------------------------------------------------------
# Copyright (c) 2015-2099 宝塔软件(http://bt.cn) All rights reserved.
# -------------------------------------------------------------------
# Author: baozi <baozi@bt.cn>
# -------------------------------------------------------------------
# nodejs模型参数类型归一化测试
# 背景：HTTP表单参数经 str() 后 "false"/"0" 都是真值，PM2项目的 watch 曾因此恒为 true
# -------------------------------------------------------------------
import sys
import types
import unittest

if "/www/server/panel" not in sys.path:
    sys.path.append("/www/server/panel")

try:  # 面板外的开发环境可能没有安装 requests
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.ModuleType('requests')

from mod.project.nodejs.utils import to_bool, to_int, normalize_project_config, parse_pm2_jlist


class TestToBool(unittest.TestCase):
    def test_bool_passthrough(self):
        self.assertIs(to_bool(True), True)
        self.assertIs(to_bool(False), False)

    def test_number(self):
        self.assertIs(to_bool(1), True)
        self.assertIs(to_bool(0), False)
        self.assertIs(to_bool(1.0), True)
        self.assertIs(to_bool(0.0), False)
        self.assertIs(to_bool(2), True)
        self.assertIs(to_bool(-1), True)

    def test_truthy_string(self):
        for value in ('1', 'true', 'True', 'TRUE', ' true ', 'yes', 'on', 'y', 't'):
            self.assertIs(to_bool(value), True, value)

    def test_falsy_string(self):
        # 本次修复的核心: 字符串 "false"/"0" 必须判为假
        for value in ('0', 'false', 'False', 'FALSE', ' false ', 'no', 'off', 'n', 'f'):
            self.assertIs(to_bool(value), False, value)

    def test_unknown_use_default(self):
        for value in (None, '', '   ', 'abc', '2', 'none', 'null', float('nan'), float('inf'), [], {}):
            self.assertIs(to_bool(value, False), False, value)
            self.assertIs(to_bool(value, True), True, value)


class TestToInt(unittest.TestCase):
    def test_number(self):
        self.assertEqual(to_int(1024), 1024)
        self.assertEqual(to_int(1024.0), 1024)
        self.assertEqual(to_int(1024.9), 1024)

    def test_number_string(self):
        self.assertEqual(to_int('1024'), 1024)
        self.assertEqual(to_int(' 1024 '), 1024)
        self.assertEqual(to_int('0'), 0)

    def test_invalid_use_default(self):
        for value in (None, '', '   ', 'abc', '2.7', '1e3', '1024M', '1234567890', True, False, [], {}):
            self.assertEqual(to_int(value, 5), 5, value)

    def test_minimum(self):
        self.assertEqual(to_int('2', 1, minimum=1), 2)
        self.assertEqual(to_int('0', 1, minimum=1), 1)
        self.assertEqual(to_int('-1', None, minimum=1), None)
        self.assertIsNone(to_int('', None, minimum=1))


class TestNormalizeProjectConfig(unittest.TestCase):
    def test_legacy_string_values(self):
        config = normalize_project_config({
            'watch': 'false', 'is_power_on': 'False', 'bind_extranet': '0',
            'cluster': '2', 'max_memory_limit': 'None',
            'add_type': '0', 'project_type': 'pm2', 'domains': ['a:80'],
        })
        self.assertIs(config['watch'], False)
        self.assertEqual(config['is_power_on'], 0)
        self.assertEqual(config['bind_extranet'], 0)
        self.assertEqual(config['cluster'], 2)
        self.assertEqual(config['max_memory_limit'], 1024)
        self.assertEqual(config['add_type'], 0)
        self.assertEqual(config['domains'], ['a:80'])

    def test_watch_keep_bool(self):
        # 前端按 isBoolean(v) ? v : v === 'true' 回填开关, watch 必须是布尔而不是 0/1
        self.assertIs(normalize_project_config({'watch': 'true'})['watch'], True)
        self.assertIs(normalize_project_config({'watch': 1})['watch'], True)

    def test_add_type_keep_int(self):
        # 前端用 add_type === 0 做严格比较, 必须保持整数
        self.assertEqual(normalize_project_config({'add_type': 0})['add_type'], 0)
        self.assertEqual(normalize_project_config({'add_type': '1'})['add_type'], 1)

    def test_port_untouched(self):
        # port 在多个位置独立处理且允许为 None, 不在这里归一化
        for value in ('', '8080', None, 0):
            self.assertEqual(normalize_project_config({'port': value})['port'], value)

    def test_keys_not_changed(self):
        # 只修正已存在的键, 不增删键(get_project_find 的返回值会被整体写回DB)
        source = {'watch': 'false'}
        config = normalize_project_config(dict(source))
        self.assertEqual(set(config.keys()), set(source.keys()))

    def test_not_dict(self):
        self.assertEqual(normalize_project_config(None), None)
        self.assertEqual(normalize_project_config('abc'), 'abc')


class TestParsePm2Jlist(unittest.TestCase):
    ITEMS = '[{"pid":2844087,"name":"my-pm2-app","pm2_env":{"status":"online"}}]'

    # 线上实测: pm2 CLI(7.0.4) 查询内存中的 daemon(6.0.14) 时, JSON 之前会多出这段提示
    BANNER = ('\n\x1b[31m\x1b[1m>>>> In-memory PM2 is out-of-date, do:\x1b[22m\x1b[39m\n'
              '\x1b[31m\x1b[1m>>>> $ pm2 update\x1b[22m\x1b[39m\n'
              'In memory PM2 version: \x1b[34m\x1b[1m6.0.14\x1b[22m\x1b[39m\n'
              'Local PM2 version: \x1b[34m\x1b[1m7.0.4\x1b[22m\x1b[39m\n\n')

    def test_plain_json(self):
        self.assertEqual(len(parse_pm2_jlist(self.ITEMS)), 1)

    def test_version_banner_with_ansi(self):
        items = parse_pm2_jlist(self.BANNER + self.ITEMS)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['name'], 'my-pm2-app')
        self.assertEqual(items[0]['pm2_env']['status'], 'online')

    def test_leading_warning_line(self):
        # pm2 的警告行也带方括号, 不能误当 JSON 起点
        items = parse_pm2_jlist('[PM2][WARN] some warning\n' + self.ITEMS)
        self.assertEqual(len(items), 1)

    def test_empty_result(self):
        self.assertEqual(parse_pm2_jlist('[]'), [])

    def test_invalid_output(self):
        for value in ('', '   ', None, 'env: node: No such file or directory', '{"a":1}',
                      '[PM2][WARN] only warning', b'[{"name":"x"}]'):
            self.assertEqual(parse_pm2_jlist(value), [], value)


if __name__ == '__main__':
    unittest.main()
