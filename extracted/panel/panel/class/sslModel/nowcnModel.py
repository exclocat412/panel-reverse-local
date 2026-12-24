import base64
import hashlib
import hmac
from datetime import datetime
from urllib.parse import quote, urlencode
from uuid import uuid4

import public
import requests
from sslModel.base import sslBase


class main(sslBase):
    def _request(self, dns_id, action, params):
        config = self.get_dns_data(None)[dns_id]
        params = dict(params, AccessInstanceID=config['AccessInstanceID'],
                      SignatureMethod='HMAC-SHA1', SignatureNonce=uuid4().hex,
                      Timestamp=datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'))
        query = urlencode(sorted(params.items()), quote_via=quote, safe='~')
        string_to_sign = 'GET&%2F&' + quote(query, safe='~')
        # 官方完整签名说明要求在密钥末尾加 &。
        params['Signature'] = base64.b64encode(hmac.new(
            (config['AccessKeySecret'] + '&').encode('utf-8'),
            string_to_sign.encode('utf-8'), hashlib.sha1).digest()).decode('ascii')
        try:
            response = requests.get('https://api.now.cn/api/Dns/' + action,
                                    params=params, headers={'Accept': 'application/json'}, timeout=65)
        except requests.RequestException:
            # 请求异常可能包含带签名的完整 URL，不向前端透出。
            raise ValueError('时代互联接口连接失败') from None
        if response.status_code != 200:
            raise ValueError('时代互联接口请求失败，HTTP状态码：{}'.format(response.status_code))
        try:
            result = response.json()
        except ValueError:
            raise ValueError('时代互联接口未返回有效JSON数据') from None
        if result.get('error'):
            raise ValueError(result['error'])
        if not result.get('RequestId'):
            raise ValueError('时代互联接口未返回请求ID')
        return result

    def get_dns_record(self, get):
        domain, _, _ = self.extract_zone(get.domain_name)
        params = {'Domain': domain, 'current': get.get('p', 1), 'pageSize': get.get('limit', 100)}
        if get.get('search'):
            params['keyword'] = get.search
        records = []
        try:
            while True:
                result = self._request(get.dns_id, 'DescribeRecordIndex', params)
                records.extend(result['Data'])
                total = int(result['Pagination']['total'])
                if 'p' in get or len(records) >= total or not result['Data']:
                    break
                params['current'] += 1
            data = {
                'info': {'record_total': total},
                'list': [{
                    'RecordId': record['id'],
                    'name': record['host'] + '.' + domain if record['host'] != '@' else domain,
                    'value': record['value'],
                    'type': record['type'],
                    'ttl': record['ttl'],
                    'mx': record['mx'],
                    'status': '暂停' if record['state'] == 2 else '启用',
                    'line': '默认',
                    'updated_on': '',
                    'remark': '',
                } for record in records],
            }
        except Exception as e:
            return public.returnMsg(False, '获取解析记录失败：{}'.format(e))
        self.set_record_data({domain: data})
        return data

    def create_dns_record(self, get):
        domain, host, _ = self.extract_zone(get.domain_name)
        params = {
            'Domain': domain, 'Host': host or '@', 'Type': get.get('record_type', 'TXT'),
            'Value': get.domain_dns_value, 'Ttl': get.get('ttl', 600),
        }
        if params['Type'] == 'MX':
            if not get.get('mx'):
                return public.returnMsg(False, 'MX记录类型必须填写MX值')
            params['Mx'] = get.mx
        try:
            self._request(get.dns_id, 'AddDomainRecord', params)
            return public.returnMsg(True, '添加成功')
        except Exception as e:
            return public.returnMsg(False, '添加失败：{}'.format(e))

    def update_dns_record(self, get):
        domain, host, _ = self.extract_zone(get.domain_name)
        params = {
            'Domain': domain, 'Id': get.RecordId, 'Host': host or '@', 'Type': get.record_type,
            'Value': get.domain_dns_value, 'Ttl': get.get('ttl', 600),
        }
        if params['Type'] == 'MX':
            if not get.get('mx'):
                return public.returnMsg(False, 'MX记录类型必须填写MX值')
            params['Mx'] = get.mx
        try:
            self._request(get.dns_id, 'UpdateDomainRecord', params)
            return public.returnMsg(True, '修改成功')
        except Exception as e:
            return public.returnMsg(False, '修改失败：{}'.format(e))

    def delete_dns_record(self, get):
        domain, _, _ = self.extract_zone(get.domain_name)
        try:
            self._request(get.dns_id, 'DeleteDomainRecord', {'Domain': domain, 'Id': get.RecordId})
            return public.returnMsg(True, '删除成功')
        except Exception as e:
            return public.returnMsg(False, '删除失败：{}'.format(e))

    def set_dns_record_status(self, get):
        return public.returnMsg(False, '时代互联独立解析API暂不支持启停解析记录')

    def get_domain_list(self, get):
        return {'status': False, 'msg': '时代互联独立解析API暂不支持同步域名，请手动添加域名', 'data': []}
