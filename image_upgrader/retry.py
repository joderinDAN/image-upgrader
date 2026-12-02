"""Conservative retry selection. Ambiguous/content failures are never retried automatically."""
import re
from dataclasses import dataclass


KINDS = {'network':'网络故障','login':'登录失效','access':'验证/权限拒绝','rate':'站点限流','file':'文件/名称冲突','other':'其他失败'}


def classify(reason):
    if re.search(r'TLS|CERTIFICATE|证书',reason,re.I):
        return 'access'
    if re.search(r'HTTP\s*429|限流|too many|rate.?limit',reason,re.I):
        return 'rate'
    if re.search(r'HTTP\s*401|登录失效|未登录|请先登录|invalid.*key|认证失败',reason,re.I):
        return 'login'
    if re.search(r'HTTP\s*(?:403|404)|验证|权限|无权|Cloudflare|forbidden|access denied',reason,re.I):
        return 'access'
    if re.search(r'timeout|timed.out|超时|连接|网络|HTTP\s*5\d\d|ECONN|ETIMEDOUT',reason,re.I):
        return 'network'
    if re.search(r'冲突|已存在|变化|只读|编码|不存在|磁盘|文件|PermissionError',reason,re.I):
        return 'file'
    return 'other'


@dataclass(frozen=True)
class RetrySpec:
    kind: str
    platform: str = ''
    automatic: bool = False

    def matches(self, reason, platform=''):
        platform = platform or platform_in(reason)
        return (self.kind == 'all' or classify(reason) == self.kind) and (not self.platform or self.platform == platform)


def network_available():
    import os
    if os.name!='nt':return True
    try:
        import ctypes
        flags=ctypes.c_ulong()
        return bool(ctypes.windll.wininet.InternetGetConnectedState(ctypes.byref(flags),0))
    except (AttributeError,OSError):
        return True


def platform_in(reason, source=''):
    from .sources import platform_for
    for site in ('SauceNAO','IQDB','Pixiv','Danbooru','Bilibili','Gelbooru','yande.re','Konachan'):
        if site.lower() in reason.lower():
            return site
    if 'x.com/' in reason or 'twitter.com/' in reason:
        return 'X'
    return platform_for(source) if source else ''
