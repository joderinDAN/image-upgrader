"""Optional, local-only Hydrus Client API connection. Secrets never enter project data."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import keyring

KEY_SERVICE = 'image-upgrader-hydrus'


def local_endpoint(value):
    try:
        url = urlsplit(value.strip())
        host = url.hostname or ''
        if host.lower() == 'localhost':
            local = True
        else:
            local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        raise ValueError('首版仅支持本机 Hydrus 地址，例如 http://127.0.0.1:45869') from None
    if (not local or url.scheme not in ('http', 'https') or url.username or url.password
            or url.path not in ('', '/') or url.query or url.fragment):
        raise ValueError('首版仅支持本机 Hydrus 地址，例如 http://127.0.0.1:45869')
    try:
        port = url.port
    except ValueError:
        raise ValueError('Hydrus 端口无效') from None
    if port is not None and port < 1:
        raise ValueError('Hydrus 端口无效')
    host = host.lower()
    return f'{url.scheme}://{"["+host+"]" if ":" in host else host}' + (f':{port}' if port else '')


@dataclass(frozen=True)
class HydrusSettings:
    endpoint: str = 'http://127.0.0.1:45869'
    service_key: str = ''
    service_name: str = ''
    auto_sync: bool = False

    @property
    def target(self):
        return local_endpoint(self.endpoint) + '/' + self.service_key

    def validate(self, require_service=True):
        if (not isinstance(self.endpoint, str) or not isinstance(self.service_key, str)
                or not isinstance(self.service_name, str) or type(self.auto_sync) is not bool):
            raise ValueError('Hydrus 配置字段无效，请重新保存')
        local_endpoint(self.endpoint)
        if require_service and not re.fullmatch(r'(?:[0-9a-fA-F]{2})+', self.service_key):
            raise ValueError('请先测试连接并选择 Hydrus 本地标签服务')


def config_path(profiles):
    return Path(profiles).parent / 'hydrus.json'


def load_settings(profiles):
    path = config_path(profiles)
    if not path.exists():
        return HydrusSettings()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        settings = HydrusSettings(**data)
        if type(settings.auto_sync) is not bool:
            raise ValueError()
        settings.validate(require_service=settings.auto_sync or bool(settings.service_key))
        return settings
    except (ValueError, TypeError):
        raise ValueError('Hydrus 配置无法读取，请在设置中重新保存') from None


def access_key(settings):
    try:
        value = keyring.get_password(KEY_SERVICE, local_endpoint(settings.endpoint)) or ''
    except Exception:
        raise ValueError('无法读取 Hydrus 本机凭据，请重新保存访问 Key') from None
    if not re.fullmatch(r'[0-9a-fA-F]{64}', value):
        raise ValueError('请在 Hydrus 设置中保存有效的64位访问 Key')
    return value


def save_settings(profiles, settings, key=''):
    settings.validate(require_service=settings.auto_sync or bool(settings.service_key))
    endpoint = local_endpoint(settings.endpoint)
    if key and not re.fullmatch(r'[0-9a-fA-F]{64}', key.strip()):
        raise ValueError('Hydrus 访问 Key 应为64位十六进制字符')
    if key:
        try:
            keyring.set_password(KEY_SERVICE, endpoint, key.strip())
        except Exception:
            raise ValueError('Hydrus Key 无法保存到本机凭据管理器') from None
    elif settings.auto_sync:
        access_key(settings)
    path = config_path(profiles)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix='hydrus-', suffix='.json', dir=path.parent)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as output:
            json.dump({**asdict(settings), 'endpoint': endpoint}, output, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class HydrusClient:
    def __init__(self, settings, key, transport=None):
        settings.validate(require_service=False)
        if not re.fullmatch(r'[0-9a-fA-F]{64}', key):
            raise ValueError('Hydrus 访问 Key 格式无效')
        self.settings = settings
        self.client = httpx.Client(base_url=local_endpoint(settings.endpoint), timeout=60,
            trust_env=False, follow_redirects=False, transport=transport,
            headers={'Hydrus-Client-API-Access-Key': key})

    def close(self):
        self.client.close()

    def request(self, method, path, **kwargs):
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.TimeoutException:
            raise ValueError('Hydrus 请求超时；结果可能已写入，可重试同步') from None
        except httpx.HTTPError:
            raise ValueError('无法连接 Hydrus，请确认客户端与本机 API 正在运行') from None
        if response.status_code in (401, 403, 419):
            raise ValueError('Hydrus 访问 Key 无效或权限不足，请检查导入文件、编辑标签与网址权限')
        if not 200 <= response.status_code < 300:
            raise ValueError(f'Hydrus 请求失败（HTTP {response.status_code}）；不会跟随重定向或删除本地图片')
        if not response.content:
            return {}
        try:
            value = response.json()
        except ValueError:
            raise ValueError('Hydrus 返回非 JSON 数据，请检查连接地址') from None
        if not isinstance(value, dict):
            raise ValueError('Hydrus 返回的数据格式无效')
        return value

    def test_connection(self):
        version = self.request('GET', '/api_version')
        if not isinstance(version.get('version'), int):
            raise ValueError('该地址未返回有效的 Hydrus API 版本')
        permissions = self.request('GET', '/verify_access_key')
        if not permissions.get('permits_everything') and not {0, 1, 2}.issubset(permissions.get('basic_permissions', [])):
            raise ValueError('Hydrus 需要导入文件、编辑标签及导入/编辑网址权限（0、1、2）')
        data = self.request('GET', '/get_services')
        services = data.get('services', {})
        choices = [dict(value, service_key=key) for key, value in services.items()
                   if isinstance(value, dict) and value.get('type') == 5] if isinstance(services, dict) else []
        # Older clients expose grouped service lists as well.
        if not choices:
            choices = [value for value in data.get('local_tags', []) if isinstance(value, dict) and value.get('type',5)==5 and value.get('service_key')]
        choices = [value for value in choices if isinstance(value.get('name'),str)
                   and isinstance(value.get('service_key'),str) and re.fullmatch(r'(?:[0-9a-fA-F]{2})+',value['service_key'])]
        if not choices:
            raise ValueError('Hydrus 没有可写的本地标签服务，请先在 Hydrus 中创建')
        return {'version': version['version'], 'services': choices}

    def verify_target(self):
        result = self.test_connection()
        if self.settings.service_key not in [entry['service_key'] for entry in result['services']]:
            raise ValueError('所选 Hydrus 本地标签服务已不存在，请重新测试并选择')
        return result

    def import_file(self, path, expected):
        result = self.request('POST', '/add_files/add_file', json={
            'path': str(Path(path).resolve()), 'delete_after_successful_import': False})
        status = result.get('status')
        if status not in (1, 2):
            reason = {3: '该文件曾在 Hydrus 中删除，已尊重删除记录', 4: '文件导入失败', 7: '被 Hydrus 导入规则拒绝'}.get(status, '导入结果无法确认')
            raise ValueError('Hydrus：' + reason)
        if not isinstance(result.get('hash'),str) or result['hash'].lower() != expected:
            raise ValueError('Hydrus 导入指纹与本地图片不一致，请检查文件是否发生变化')
        return status

    def add_tags(self, fp, tags):
        if tags:
            self.request('POST', '/add_tags/add_tags', json={'hash': fp,
                'service_keys_to_tags': {self.settings.service_key: tags},
                'override_previously_deleted_mappings': False})

    def associate_urls(self, fp, urls):
        if urls:
            self.request('POST', '/add_urls/associate_url', json={'hash': fp, 'urls_to_add': urls})

    def update_workflow_tags(self, fp, add, remove):
        actions = {}
        if add:
            actions['0'] = add
        if remove:
            actions['1'] = remove
        if actions:
            self.request('POST', '/add_tags/add_tags', json={'hash': fp,
                'service_keys_to_actions_to_tags': {self.settings.service_key: actions},
                'override_previously_deleted_mappings': True,
                'create_new_deleted_mappings': False})
