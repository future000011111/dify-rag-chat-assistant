# -*- coding: utf-8 -*-
"""开机自检：一键确认后端 / 隧道 / 虚拟机服务是否正常
每次开机先跑这个，全绿就可以演示了。
"""
import datetime
import glob
import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

VM = '192.168.18.161'
PUBLIC_BASE_IN_CODE = ''


def tcp(host, port, timeout=2):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, int(port)))
        return True
    except Exception:
        return False
    finally:
        s.close()


def mark(ok, good='正常', bad='未就绪'):
    return f"{'✅ ' + good if ok else '❌ ' + bad}"


def cpolar_live_url():
    """从 cpolar 日志里挖出当前实际分配到的公网地址（免费版每次重启会换）"""
    logdir = os.path.expanduser('~/.cpolar/logs')
    if not os.path.isdir(logdir):
        return None
    files = [f for f in glob.glob(os.path.join(logdir, 'cpolar_service.log.*'))
             if '.master.log.' not in f]
    files.sort(key=os.path.getmtime, reverse=True)
    for f in files[:3]:
        try:
            with open(f, 'r', encoding='utf-8', errors='ignore') as fh:
                txt = fh.read()
        except Exception:
            continue
        found = re.findall(r'"PublicUrl":"(https?://[^"]+)"', txt)
        if not found:
            found = re.findall(r'Tunnel established at (https?://[^\s"]+)', txt)
        if found:
            return found[-1], os.path.basename(f)
    return None


print('=' * 54)
print('  开机自检 - 家享智能客服运行环境  ', datetime.date.today())
print('=' * 54)

print('\n【本机 Windows】')
print('  后端服务 :5000      ', mark(tcp('127.0.0.1', 5000), '已在运行',
                                   '未启动 → 双击 start_bot.bat'))

live = cpolar_live_url()
live_url = live[0] if live else None
src = live[1] if live else ''

if live_url and live_url != PUBLIC_BASE_IN_CODE:
    print(f'  ⚠️ 隧道地址已变更')
    print(f'     代码里: {PUBLIC_BASE_IN_CODE}')
    print(f'     实际是: {live_url}   (来源 {src})')
    print('     改两处：① 公众号后台 URL → ' + live_url + '/wechat')
    print('            ② wechat_public_bot.py 的 PUBLIC_BASE → ' + live_url)

probe = live_url or PUBLIC_BASE_IN_CODE
tunnel_ok = False
detail = ''
try:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(probe + '/wechat', headers={'User-Agent': 'env-check'})
    with urllib.request.urlopen(req, timeout=8, context=ctx) as r:
        tunnel_ok = r.status in (200, 403)
        detail = f'HTTP {r.status}'
except urllib.error.HTTPError as e:
    if e.code == 502:
        detail = 'HTTP 502（地址有效，但本机后端没启动）'
    else:
        detail = f'HTTP {e.code}（403=地址有效，只是没带合法签名）'
    tunnel_ok = e.code in (200, 403, 502)
except Exception as e:
    detail = str(e)[:45]

print('  cpolar 隧道         ', mark(tunnel_ok, '已通 ' + detail, '不通 ' + detail),
      f'({probe})' if tunnel_ok else '')

if not tunnel_ok and 'HTTP 404' in detail:
    print('     → 404 = 域名还在但隧道配置没了')
    print('       打开 cpolar 客户端看新地址，改公众号 URL 和代码 PUBLIC_BASE')

print('\n【虚拟机 ' + VM + '】')
print('  Dify       :80      ', mark(tcp(VM, 80), '可访问', '未启动 → docker compose up -d'))
print('  Xinference :9997    ', mark(tcp(VM, 9997), '可访问', '未启动（云端模式不影响）'))
print('  MySQL      :3306    ', mark(tcp(VM, 3306), '可访问', '未启动'))

print('\n' + '=' * 54)
print('模型通道 cloud=云端(快)   local=本地Xinference(慢，需先跑 start_model.sh)')
print('=' * 54)
