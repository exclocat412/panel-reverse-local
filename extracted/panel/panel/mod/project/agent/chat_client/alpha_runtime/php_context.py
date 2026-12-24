"""PHP 项目结构与开发入口；只检查固定路径，配置读取有界。"""

import json
import os
import re
import stat

from .site_source import _clean_path, _clean_text


MAX_COMPOSER_BYTES = 64 * 1024
MAX_SCRIPT_ENTRIES = 3

# 仅为 WordPress/Bedrock 和常见老式无 Composer 项目保留成组特征。
PHP_SIGNATURES = (
    ('WordPress', ('wp-settings.php', 'wp-includes/version.php'), ('wp-admin',)),
    ('WordPress/Bedrock', ('config/application.php', 'web/index.php', 'web/wp/wp-settings.php'), ('web/app',)),
    ('ThinkPHP', ('ThinkPHP/ThinkPHP.php', 'index.php'), ('Application',)),
    ('CodeIgniter 3', ('index.php', 'system/core/CodeIgniter.php'), ('application',)),
    ('Typecho', ('index.php', 'var/Typecho/Common.php'), ('usr',)),
    ('Joomla', ('includes/defines.php', 'administrator/index.php'), ('libraries',)),
)
PHP_MARKER_HEADS = frozenset(files[0].split('/')[0] for _, files, _ in PHP_SIGNATURES)

# 只以核心框架的直接 require 为依据，Symfony/Illuminate 单独组件不代表完整应用。
FRAMEWORK_PACKAGES = (
    ('laravel/framework', 'Laravel'),
    ('laravel/lumen-framework', 'Lumen'),
    ('symfony/framework-bundle', 'Symfony'),
    ('symfony/symfony', 'Symfony'),
    ('topthink/framework', 'ThinkPHP'),
    ('yiisoft/yii2', 'Yii 2'),
    ('yiisoft/yii', 'Yii 1'),
    ('codeigniter4/framework', 'CodeIgniter 4'),
    ('cakephp/cakephp', 'CakePHP'),
    ('slim/slim', 'Slim'),
    ('laminas/laminas-mvc', 'Laminas'),
    ('mezzio/mezzio', 'Mezzio'),
    ('hyperf/framework', 'Hyperf'),
    ('workerman/webman-framework', 'Webman'),
    ('workerman/workerman', 'Workerman'),
    ('spiral/framework', 'Spiral'),
    ('drupal/core-recommended', 'Drupal'),
    ('drupal/core', 'Drupal'),
    ('craftcms/cms', 'Craft CMS'),
    ('magento/product-community-edition', 'Magento'),
    ('magento/product-enterprise-edition', 'Magento'),
    ('roots/wordpress', 'WordPress'),
    ('joomla/joomla-cms', 'Joomla'),
    ('typo3/cms-core', 'TYPO3'),
    ('contao/core-bundle', 'Contao'),
    ('october/rain', 'October CMS'),
)
SCRIPT_KINDS = frozenset((
    'test', 'tests', 'unit', 'phpunit', 'pest', 'lint', 'check', 'validate',
    'analyse', 'analyze', 'analysis', 'phpstan', 'psalm', 'typecheck', 'qa',
    'cs-check', 'format-check', 'build',
))
CHECK_CONFIGS = (
    'phpunit.xml', 'phpunit.xml.dist', 'phpunit.dist.xml',
    'phpstan.neon', 'phpstan.neon.dist', 'psalm.xml', 'psalm.xml.dist',
    'phpcs.xml', 'phpcs.xml.dist', '.phpcs.xml', '.phpcs.xml.dist',
    '.php-cs-fixer.php', '.php-cs-fixer.dist.php', 'rector.php',
    'codeception.yml', 'codeception.dist.yml', 'infection.json', 'infection.json.dist',
)


def _local_path(root, relative):
    """返回项目内的 canonical 路径；外部软链接/绝对路径/变量路径省略。"""
    relative = _clean_text(relative, 160)
    if relative is None or os.path.isabs(relative) or '$' in relative or '%' in relative:
        return None
    try:
        path = os.path.normcase(os.path.realpath(os.path.join(root, relative)))
        if os.path.commonpath([root, path]) != root:
            return None
        return path
    except (OSError, ValueError):
        return None


def _exists(root, relative, directory=False):
    path = _local_path(root, relative)
    if path is None:
        return False
    try:
        return os.path.isdir(path) if directory else os.path.isfile(path)
    except OSError:
        return False


def discover_php_markers(directory, names=None):
    """返回首个匹配的成组 PHP 特征；names 用已有目录枚举结果过滤候选。"""
    root = _clean_path(directory)
    if root is None:
        return None
    for framework, files, directories in PHP_SIGNATURES:
        first = files[0].split('/')[0]
        if names is not None and first not in names:
            continue
        if (all(_exists(root, name) for name in files)
                and all(_exists(root, name, directory=True) for name in directories)):
            return {'framework': framework, 'markers': list(files)}
    return None


def _read_regular(root, relative, limit):
    """在解析前限制普通文件读取；不打开设备、FIFO 或项目外文件。"""
    path = _local_path(root, relative)
    if path is None:
        return None
    descriptor = None
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            return None
        flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
        flags |= getattr(os, 'O_BINARY', 0)
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit:
            return None
        with os.fdopen(descriptor, 'rb') as handle:
            descriptor = None
            raw = handle.read(limit + 1)
        return raw if len(raw) <= limit else None
    except (OSError, ValueError):
        return None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _read_composer(root):
    """最多解析 64 KiB composer.json；失败降级为空。"""
    raw = _read_regular(root, 'composer.json', MAX_COMPOSER_BYTES)
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode('utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _constraint(value):
    return _clean_text(value, 80, r'[A-Za-z0-9.*^~<>=!|,+@/# _-]+')


def _script_names(composer):
    scripts = _mapping(composer.get('scripts'))
    found = []
    for name, body in scripts.items():
        if _clean_text(name, 48, r'[A-Za-z][A-Za-z0-9_.:-]*') is None:
            continue
        parts = re.split(r'[:._-]', name.lower())
        kind = name.lower().split(':')[0]
        if kind not in SCRIPT_KINDS or any(part in ('fix', 'update', 'install', 'deploy') for part in parts):
            continue
        if not (isinstance(body, str) and body.strip()
                or isinstance(body, list) and body and all(isinstance(item, str) for item in body)):
            continue
        found.append(name)
    # 优先测试，再检查，再构建；输出名称，不传播原始脚本及其中的凭据。
    def rank(name):
        kind = name.lower().split(':')[0]
        priority = 0 if kind in ('test', 'tests', 'unit', 'phpunit', 'pest') else 2 if kind == 'build' else 1
        return priority, name

    found.sort(key=rank)
    return found[:MAX_SCRIPT_ENTRIES]


def _existing_paths(root, names, directory=False, limit=6):
    result = []
    for name in names:
        if name not in result and _exists(root, name, directory=directory):
            result.append(name)
            if len(result) >= limit:
                break
    return result


def _autoload_directories(root, composer):
    autoload = _mapping(composer.get('autoload'))
    candidates = []
    for kind in ('psr-4', 'psr-0'):
        for value in _mapping(autoload.get(kind)).values():
            values = value if isinstance(value, list) else [value]
            candidates.extend(item for item in values if isinstance(item, str))
    value = autoload.get('classmap')
    if isinstance(value, list):
        candidates.extend(item for item in value if isinstance(item, str))
    candidates = [name.replace('\\', '/').rstrip('/') or '.' for name in candidates[:12]]
    return _existing_paths(root, candidates, directory=True, limit=5)


def wordpress_component_path(project_root, wordpress_root):
    """返回所属 WordPress 站点内的插件或主题路径。"""
    root, wp_root = _clean_path(project_root), _clean_path(wordpress_root)
    if not root or not wp_root or root == wp_root:
        return None
    try:
        if os.path.commonpath([root, wp_root]) != wp_root:
            return None
        relative = os.path.relpath(root, wp_root).replace('\\', '/')
        parts = relative.split('/')
        classic = len(parts) >= 3 and parts[:2] in (
            ['wp-content', 'plugins'], ['wp-content', 'mu-plugins'], ['wp-content', 'themes'])
        bedrock = len(parts) >= 4 and parts[:3] in (
            ['web', 'app', 'plugins'], ['web', 'app', 'mu-plugins'], ['web', 'app', 'themes'])
        return relative if classic or bedrock else None
    except ValueError:
        return None


def collect_php_facts(project_root, context=None):
    """只生成开发事实；不执行 PHP/Composer、不读取环境变量或数据库配置。"""
    root = _clean_path(project_root)
    if root is None:
        return {}
    context = context if isinstance(context, dict) else {}
    composer = _read_composer(root)
    marker = discover_php_markers(root)
    result = {}
    frameworks = []
    required = _mapping(composer.get('require'))
    seen = set()
    if composer.get('name') == 'roots/bedrock':
        frameworks.append('WordPress/Bedrock (composer.json)')
        seen.update(('WordPress', 'WordPress/Bedrock'))
    for package, framework in FRAMEWORK_PACKAGES:
        if package not in required or framework in seen:
            continue
        constraint = _constraint(required.get(package))
        if constraint:
            frameworks.append('{} (声明 {})'.format(framework, constraint))
            seen.add(framework)
            if len(frameworks) >= 3:
                break
    if marker and marker['framework'] not in seen and len(frameworks) < 3:
        frameworks.append(marker['framework'] + ' (文件特征)')
    if frameworks:
        result['frameworks'] = frameworks
    if marker and marker['framework'] in ('WordPress', 'WordPress/Bedrock'):
        prefix = 'web/wp/' if marker['framework'] == 'WordPress/Bedrock' else ''
        raw = _read_regular(root, prefix + 'wp-includes/version.php', 8192)
        if raw is not None:
            # 只取静态版本赋值，不执行 PHP，也不读取 wp-config.php。
            text = raw.decode('utf-8', errors='replace')
            for variable, key in (('wp_version', 'wordpress_version'),
                                  ('required_php_version', 'wordpress_php_requirement')):
                match = re.search(r"(?m)^\s*\$" + variable + r"\s*=\s*['\"]([0-9][0-9A-Za-z._-]{0,31})['\"]\s*;", text)
                if match:
                    result[key] = match.group(1)
    value = _constraint(required.get('php'))
    if value:
        result['php_requirement'] = value
    scripts = _script_names(composer)
    if scripts:
        result['scripts'] = scripts
    source_dirs = _autoload_directories(root, composer)
    if not source_dirs:
        source_dirs = _existing_paths(root, ('app', 'src', 'application', 'Application', 'frontend', 'backend', 'common', 'modules', 'protected', 'source', 'include', 'includes', 'usr'), directory=True, limit=4)
    if source_dirs:
        result['source_dirs'] = source_dirs
    for key, names in (
            ('web_entries', ('public/index.php', 'web/index.php', 'www/index.php', 'htdocs/index.php', 'index.php')),
            ('cli_entries', ('artisan', 'bin/console', 'think', 'spark', 'yii', 'bin/magento', 'bin/hyperf.php', 'bin/cake', 'craft', 'start.php')),
            ('check_configs', CHECK_CONFIGS)):
        paths = _existing_paths(root, names, limit=6)
        if paths:
            result[key] = paths
    vendor = _mapping(composer.get('config')).get('vendor-dir', 'vendor')
    if _clean_text(vendor, 100):
        binaries = _existing_paths(root, tuple(vendor.rstrip('/') + '/bin/' + name for name in (
            'pest', 'phpunit', 'phpstan', 'psalm', 'phpcs', 'php-cs-fixer', 'codecept',
        )), limit=4)
        if binaries:
            result['check_entries'] = binaries
    wp_root = _clean_path(context.get('wordpress_root'))
    component = wordpress_component_path(root, wp_root)
    if component:
        result['wordpress_component'] = component
        result['wordpress_root'] = wp_root
    return result
