"""
微信公众号智能客服后端 wechat_public_bot.py（课件任务 3.4 同款结构）
====================================================================
运行环境：Windows + Python 3.10.9（PyCharm 项目 pythonProject）
依赖安装：pip install flask requests wechatpy pycryptodome -i https://pypi.tuna.tsinghua.edu.cn/simple

功能：
  GET  /wechat     微信服务器配置校验（回显 echostr）
  POST /wechat     接收用户消息（安全模式 AES 解密），后台异步调 Dify
  GET  /a/<rid>    答案网页（客服接口不可用时的兜底展示）
  GET  /api/answer/<rid>  答案轮询接口

说明：本地 CPU 推理约 20~30 秒，而微信被动回复要求 5 秒内返回。
      两种应对模式（见 REPLY_MODE 配置）：

      push（课件效果）：收到消息立刻返回 success（微信语义=本次不回复），
          后台算完后用「客服消息接口」把答案直接推进聊天窗口，并先发一条
          「对方正在输入…」让等待有反馈。
          用户看到的就是：问一句 -> 正在输入 -> 答案直接出现在对话里。
          前提：公众号/测试号要有客服接口权限（测试号默认有；
                个人主体未认证订阅号没有，微信会返回 48001），
                且用户 48 小时内有互动（刚发消息，天然满足）。

      link（兜底）：先秒回「已收到 + 网页链接」，答案在网页上看。

      auto（默认，推荐）：同一个后端可同时接多个号。用「正在输入」接口探一次权限：
          有权限走 push，没权限（48001）的号自动记进 NO_PUSH_IDS 改走 link。

      以上三种模式都会先走一遍「快模型通道」（见 FAST_WINDOW）：
      若 Dify 在 4 秒内就返回答案，直接被动回复，不去碰客服接口。
      所以接云端模型时，未认证订阅号一样能实现「答案直接出现在聊天里」。
"""
import json
import os
import threading
import time
import uuid
from xml.etree import ElementTree as ET

import requests
from flask import Flask, request, make_response

# 课件要求使用 wechatpy 做加解密；若未安装则退回自实现，保证代码一定能跑
try:
    from wechatpy.crypto import WeChatCrypto
    CRYPTO_LIB = "wechatpy"
except ImportError:
    from wechat_crypto_fallback import WeChatCrypto
    CRYPTO_LIB = "fallback"

# 备用解密引擎：wechatpy 失败时用自实现再试一次（两套实现协议一致）
try:
    from wechat_crypto_fallback import WeChatCrypto as FallbackCrypto
except ImportError:
    FallbackCrypto = None

app = Flask(__name__)

# ====================== 配置区域（请按实际值修改） ======================
# 微信公众号配置（在 mp.weixin.qq.com 后台查看）
# 测试号（mp.weixin.qq.com/debug 沙盒）凭据——测试号有客服消息权限，答案可直接推回微信
#
# ⚠️ 安全提示：下面的默认值是为调试方便硬编码的。答辩/提交代码前，
#    建议把 AppSecret、EncodingAESKey、Dify API Key 移到环境变量里：
#      PowerShell:  $env:WECHAT_APP_SECRET='xxx'; $env:DIFY_API_KEY='app-xxx'
#      Git Bash  :  export WECHAT_APP_SECRET='xxx' DIFY_API_KEY='app-xxx'
#    设置环境变量后会自动覆盖下面的默认值，代码一行都不用改。
# ---------------------------------------------------------------------------
# ★ 多公众号路由表：按公众号「原始ID」(报文里的 ToUserName，gh_ 开头) 选择凭据
#
# 为什么必须分号配置？
#   1) 客服消息接口：拿 A 号的 access_token 给 B 号的 openid 发消息 → 40003 invalid openid
#   2) 被动回复加密：加密报文尾部会附 AppID，回包用错 AppID 时微信服务器会校验失败并丢弃
#   两个号共用一个回调 URL 时，必须靠 ToUserName 区分，否则就会出现
#   「消息能收到、但回复发不出去」的诡异现象。
#
# 各号的原始ID从日志里看（收到消息时会打印「公众号: gh_xxx」），
# 或在公众号后台「设置与开发 → 基本配置」里查看。
# ---------------------------------------------------------------------------
ACCOUNTS = {
    # 测试号（mp.weixin.qq.com/debug 沙盒）—— 有客服消息接口权限，课件效果可演示
    'gh_test_sandbox': {
        'app_id': os.getenv('TEST_APP_ID', 'wxf38ad0390b3e7508'),
        'app_secret': os.getenv('TEST_APP_SECRET', 'aa1247b5ab2022804022569c2f4c3b7b'),
    },
    # 你的真实公众号（个人主体未认证订阅号）
    # ⚠️ 个人未认证订阅号没有客服消息接口权限，只能走「被动回复」或「秒回+链接」
    'gh_028a9a0c0c2e': {
        'app_id': os.getenv('REAL_APP_ID', 'wxd98a4b48510663cd'),
        'app_secret': os.getenv('REAL_APP_SECRET', ''),   # ← 需要从公众号后台获取
    },
}
# 已知「没有客服消息接口权限」的号：跳过 typing 探测，直接走 link，省掉探测耗时
KNOWN_NO_PUSH = {'gh_028a9a0c0c2e'}

# 兼容旧配置的默认值（单号场景 / 路由表查不到时兜底）
APP_ID = os.getenv('WECHAT_APP_ID', 'wxf38ad0390b3e7508')
APP_SECRET = os.getenv('WECHAT_APP_SECRET', 'aa1247b5ab2022804022569c2f4c3b7b')
TOKEN = os.getenv('WECHAT_TOKEN', 'AAAAAAAA')  # 与公众号后台消息推送配置里的Token一致
ENCODING_AES_KEY = os.getenv('WECHAT_AES_KEY', 'IG9ylZ098LjggqpwgewR7phvzF6kov7bDOsISSRVVCM')


def account_of(to_user):
    """按公众号原始ID取凭据；查不到就用默认配置兜底"""
    return ACCOUNTS.get(to_user) or {'app_id': APP_ID, 'app_secret': APP_SECRET}

# Dify 工作流API配置（在Dify应用设置中查看）
# 「家享智能客服-工作流版」是 Chatflow，用 /v1/chat-messages 接口
DIFY_API_KEY = os.getenv('DIFY_API_KEY', 'app-fujmomtizMsbCJXGRocl0QLt')
DIFY_CHAT_URL = 'http://192.168.18.161/v1/chat-messages'
# 若要调用普通工作流应用（如课件里的"客服小助手"），改用：
# DIFY_WORKFLOW_URL = 'http://192.168.18.161/v1/workflows/run'

# 模型选择（配合 Dify 工作流里的「本地 / 云端」双分支）：
#   'local' = 本地 Xinference qwen-local，私有化、数据不出内网，但 CPU 推理 20~40 秒
#             ⚠️ 前提：虚拟机里模型已启动（bash /root/start_model.sh），开机默认没起
#   'cloud' = 硅基流动云端模型（当前 Qwen2.5-7B，可用 dify_switch_cloud_model.py 换），
#             实测 2~5 秒返回，缺点是数据出网
# 演示切换：MODEL_CHOICE=cloud python wechat_public_bot.py
# ⚠️ 云端 1.9 秒 < FAST_WINDOW(4s)，所以云端模式下连「未认证订阅号」也能被动回复答案，
#    不需要客服接口权限（本地模型 30 秒做不到，只能靠客服推送）。
# 注意：只有当 Dify 工作流的「开始」节点声明了 model_choice 变量时才会生效，
#       否则 Dify 会忽略该入参、继续用原来的 LLM 节点（向后兼容）。
MODEL_CHOICE = os.getenv('MODEL_CHOICE', 'local')

# 对外公网地址（cpolar 隧道），用于生成答案页链接
# ⚠️ cpolar 免费版每次重启都会换地址，所以这里自动从 cpolar 日志读当前地址：
#    优先级 = 环境变量 PUBLIC_BASE  >  cpolar 日志里的实际地址  >  下面的兜底值
def _auto_public_base(fallback):
    try:
        import glob
        import re
        logdir = os.path.expanduser('~/.cpolar/logs')
        # 排除 master 日志（它名字排序靠前但内容没用），按修改时间取最新的
        files = [f for f in glob.glob(os.path.join(logdir, 'cpolar_service.log.*'))
                 if '.master.log.' not in f]
        files.sort(key=os.path.getmtime, reverse=True)
        for f in files[:2]:
            with open(f, 'r', encoding='utf-8', errors='ignore') as fh:
                txt = fh.read()
            found = re.findall(r'"PublicUrl":"(https?://[^"]+)"', txt)
            if not found:
                found = re.findall(r'Tunnel established at (https?://[^\s"]+)', txt)
            if found:
                return found[-1]
    except Exception:
        pass
    return fallback


PUBLIC_BASE = os.getenv('PUBLIC_BASE') or _auto_public_base('http://56c37974.r6.cpolar.cn')
# 服务器监听配置：微信要求回调端口 80/443，本机由 cpolar 做端口映射，本地可用任意端口
HOST = '0.0.0.0'
PORT = 5000
# 是否由本服务写 MySQL（默认关：Dify 工作流末尾的 MCP 工具已落库，避免重复）
DB_SAVE = False
# 回复模式：
#   'push'  = 课件式体验：收到消息先不回话，答案算好后用客服消息直接推进聊天（需客服接口权限）
#   'link'  = 先秒回「已收到+链接」，答案在网页上看（无客服权限时的兜底）
#   'auto'  = 推荐：能推就推，客服接口报 48001/45015 时该号自动降级为 link
REPLY_MODE = os.getenv('REPLY_MODE', 'auto')

# 「快模型通道」等待窗口（秒）：微信被动回复限时 5 秒，本服务加解密耗时约几十毫秒，
# 这里留 0.5 秒余量。窗口内出结果就直接被动回复 ——
# 这是**没有客服接口权限的未认证订阅号拿到「答案直接出现在聊天里」的唯一途径**。
# 接本地 CPU 模型（20~40 秒）时必然超时，自动退回 push / link 逻辑。
# ⚠️ 别调到 4.8 以上：超过 5 秒微信会判定超时并重发消息，导致重复处理。
# 设为 0 可关闭快模型通道。
FAST_WINDOW = float(os.getenv('FAST_WINDOW', '4.5'))
DB_CFG = dict(host='192.168.18.161', port=3306, user='chatbot',
              password='chatbot123', database='chatbot_db', charset='utf8mb4', autocommit=True)

# ====================== 全局状态 ======================
ANSWERS = {}   # rid -> {"status","question","answer"}
CONV = {}      # openid -> conversation_id（多轮会话）
ACCESS_TOKEN = {}     # 按 app_id 分别缓存：{app_id: {"token", "expire_at"}}
# 客服接口可用性缓存（按公众号原始ID）：未认证订阅号会报 48001，自动降级为「秒回+网页链接」
NO_PUSH_IDS = set()   # 确认没有客服权限
PUSH_OK_IDS = set()   # 确认有客服权限


def clean_xml(s):
    """只保留到 </xml> 为止的内容，避免解密残留字节导致 XML 解析报 junk after document"""
    if not s:
        return s
    s = s.strip()
    i = s.rfind('</xml>')
    return s[:i + 6] if i >= 0 else s


def mode_for(to_user):
    """判断该公众号该用哪种回复方式"""
    if REPLY_MODE == 'push':
        return 'push'
    if REPLY_MODE == 'link':
        return 'link'
    # 已知无客服接口权限的号（个人未认证订阅号）直接走网页兜底，省掉探测耗时
    if to_user in KNOWN_NO_PUSH or to_user in NO_PUSH_IDS:
        return 'link'
    return 'push'


# ====================== 工具函数 ======================
def check_signature(token, signature, timestamp, nonce):
    """验证消息是否来自微信服务器"""
    tmp_list = sorted([token, timestamp, nonce])
    tmp_str = ''.join(tmp_list).encode('utf-8')
    import hashlib
    tmp_str = hashlib.sha1(tmp_str).hexdigest()
    return tmp_str == signature


NO_PROXY = {'http': None, 'https': None}  # 本机代理会拦截对局域网 Dify 的请求，全部直连


def get_crypto(to_user=None):
    """构造微信加解密对象（wechatpy 版）
    ⚠️ 必须传入当前公众号的原始ID：加密回包尾部会附带 AppID，
       用错 AppID 时微信服务器校验不通过，回复会被直接丢弃（用户端表现为「没反应」）。"""
    app_id = account_of(to_user)['app_id']
    return WeChatCrypto(TOKEN, ENCODING_AES_KEY, app_id)


def get_access_token(to_user=None):
    """获取微信 access_token（按公众号分别缓存；IP 白名单需包含本机公网出口 IP）
    ⚠️ 不同公众号的 token 不能混用：拿 A 号的 token 给 B 号的 openid 发消息会报
       40003 invalid openid。"""
    acct = account_of(to_user)
    app_id, app_secret = acct['app_id'], acct['app_secret']
    if not app_secret:
        return None
    slot = ACCESS_TOKEN.setdefault(app_id, {"token": None, "expire_at": 0})
    if slot["token"] and slot["expire_at"] > time.time() + 60:
        return slot["token"]
    try:
        r = requests.get('https://api.weixin.qq.com/cgi-bin/token', params={
            'grant_type': 'client_credential', 'appid': app_id, 'secret': app_secret},
            timeout=10, proxies=NO_PROXY)
        d = r.json()
        if 'access_token' in d:
            slot["token"] = d['access_token']
            slot["expire_at"] = time.time() + d.get('expires_in', 7200)
            return d['access_token']
        print(f'[wechat] 获取 access_token 失败({to_user}):', d, flush=True)
    except Exception as e:
        print('[wechat] access_token 异常:', e, flush=True)
    return None


def send_custom_text(openid, content, to_user=None):
    """客服消息推送：答案直接出现在聊天窗口里（课件效果）
    返回 True/False，方便上层判断要不要走网页兜底。
    长答案按 600 字分片，逐条推送，避免被截断。"""
    token = get_access_token(to_user)
    if not token:
        print(f'[wechat] 无 access_token（公众号={to_user}），无法推送客服消息', flush=True)
        return False
    chunks = [content[i:i + 600] for i in range(0, len(content), 600)] or ['']
    ok = True
    for idx, part in enumerate(chunks, 1):
        if len(chunks) > 1:
            part = f'({idx}/{len(chunks)})\n{part}'
        try:
            r = requests.post('https://api.weixin.qq.com/cgi-bin/message/custom/send',
                              params={'access_token': token},
                              data=json.dumps({'touser': openid, 'msgtype': 'text',
                                               'text': {'content': part}},
                                              ensure_ascii=False).encode('utf-8'),
                              timeout=10, proxies=NO_PROXY)
            d = r.json()
            err = d.get('errcode')
            print(f'[wechat] 客服消息 {idx}/{len(chunks)}: errcode={err} {d.get("errmsg", "")}', flush=True)
            if err != 0:
                ok = False
                break  # 常见 45015(超过48h未互动) / 48001(无客服接口权限) / 40001
        except Exception as e:
            print('[wechat] 客服消息异常:', e, flush=True)
            ok = False
            break
        time.sleep(0.3)
    return ok


def send_typing(openid, to_user=None):
    """发「对方正在输入…」状态：即时反馈 + 顺便探测客服接口权限（与客服消息同一套权限）
    返回 errcode：
      0     = 权限正常（同时已显示"正在输入"）
      48001 = 没有客服接口权限（个人主体未认证订阅号典型表现）
      45080 = 该用户 30 秒内没有真实互动（自建测试脚本模拟消息时会这样），不代表没权限
      40003 = openid 不属于该公众号（多号共用一个后端时凭据用串了）
    返回 None 表示网络/token 异常"""
    token = get_access_token(to_user)
    if not token:
        print(f'[wechat] 无 access_token（公众号={to_user}），跳过 typing 探测', flush=True)
        return None
    try:
        r = requests.post('https://api.weixin.qq.com/cgi-bin/message/custom/typing',
                          params={'access_token': token},
                          data=json.dumps({'touser': openid,
                                           'command': 'Typing'}).encode('utf-8'),
                          timeout=3, proxies=NO_PROXY)  # 探测必须快，别吃掉微信 5 秒窗口
        d = r.json()
        err = d.get('errcode')
        print(f'[wechat] typing 探测: errcode={err} {d.get("errmsg", "")}', flush=True)
        return err
    except Exception as e:
        print('[wechat] typing 异常:', e, flush=True)
        return None


def call_dify_workflow(query, user_id):
    """调用Dify工作流API并返回回复文本（Chatflow 用 chat-messages 接口）"""
    headers = {
        'Authorization': f'Bearer {DIFY_API_KEY}',
        'Content-Type': 'application/json'
    }
    data = {
        'inputs': {'model_choice': MODEL_CHOICE},  # 让 Dify 工作流决定走本地还是云端分支
        'query': query,
        'response_mode': 'blocking',
        'conversation_id': CONV.get(user_id, ''),
        'user': user_id,
    }
    try:
        last_err = None
        for attempt in range(3):  # 虚拟机链路偶发连接重置，重试 3 次
            try:
                resp = requests.post(DIFY_CHAT_URL, json=data, headers=headers, timeout=300,
                                     proxies=NO_PROXY)
                resp.raise_for_status()
                break
            except requests.exceptions.RequestException as e:
                last_err = e
                body = ''
                if getattr(e, 'response', None) is not None:
                    body = e.response.text[:200]
                print(f'[dify] 第 {attempt + 1} 次调用失败: {e} | 响应体: {body}', flush=True)
                time.sleep(2)
        else:
            raise last_err
        result = resp.json()
        CONV[user_id] = result.get('conversation_id', '')
        ai_reply = result.get('answer')
        if ai_reply is None:
            # 普通工作流应用的响应结构（备用）
            ai_reply = result.get('data', {}).get('outputs', {}).get('text')
        if ai_reply is None:
            print(f'Dify响应结构异常，先去提取回复文本。完整响应: {result}')
            ai_reply = 'AI助手暂时开小差，请稍后再试。'
        return ai_reply[:2000]  # 微信文本消息长度限制，截断超长部分
    except requests.exceptions.RequestException as e:
        print(f'调用Dify API网络错误: {e}')
        return '网络服务有点忙，请稍后再试。'
    except Exception as e:
        print(f'处理Dify响应时出错: {e}')
        return 'AI助手暂时开小差，请稍后重试。'


def reply_text(to_user, from_user, content):
    """生成文本回复的XML格式数据"""
    create_time = int(time.time())
    reply_xml = f"""<xml>
<ToUserName><![CDATA[{to_user}]]></ToUserName>
<FromUserName><![CDATA[{from_user}]]></FromUserName>
<CreateTime>{create_time}</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[{content}]]></Content>
</xml>"""
    return reply_xml


def build_response(to_user, from_user, content, encrypt=False, nonce=None,
                   timestamp=None, gh_id=None):
    """生成被动回复响应；安全模式下必须加密回包，否则微信无法解析、用户收不到消息

    参数命名对照（被动回复的 XML 语义与收到的消息正好相反）：
      to_user   = 用户的 openid（回包的 ToUserName）
      from_user = 公众号原始ID（回包的 FromUserName）
      gh_id     = 同 from_user，用来查路由表取 AppID 做加密
    """
    xml = reply_text(to_user, from_user, content)
    if encrypt:
        xml = get_crypto(gh_id or from_user).encrypt_message(xml, nonce, timestamp)
    resp = make_response(xml)
    resp.content_type = 'application/xml'
    return resp


def save_record(session_id, user_id, question, answer, model_name, response_ms):
    """把对话写入 MySQL chatbot_db（模块4数据源头）"""
    try:
        import pymysql
        conn = pymysql.connect(**DB_CFG)
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO chat_record
                (session_id,user_id,channel,user_message,assistant_message,model_name,response_ms)
                VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (session_id, user_id, 'wechat', question, answer, model_name, response_ms))
        conn.close()
    except Exception as e:
        print('[db] 写入失败:', e)


def handle_async(rid, openid, question, to_user=''):
    """后台线程：调 Dify 拿答案 -> 客服消息直接推进聊天（课件效果）"""
    t0 = time.time()
    answer = call_dify_workflow(question, 'wx-' + openid)
    ms = int((time.time() - t0) * 1000)
    ANSWERS[rid]['status'] = 'done'
    ANSWERS[rid]['answer'] = answer
    if DB_SAVE:
        save_record(CONV.get('wx-' + openid) or ('wx-' + openid), 'wx-' + openid,
                    question, answer, 'qwen-local', ms)

    if ANSWERS[rid].get('sent'):
        # 快模型通道已经被动回复过答案了，别再推一遍
        print(f'[async] rid={rid} 已由快模型通道直接回复，跳过客服推送', flush=True)
    elif mode_for(to_user) == 'push':
        ok = send_custom_text(openid, answer, to_user)
        if not ok and to_user and REPLY_MODE == 'auto':
            # 客服接口没权限（未认证订阅号 48001）→ 该号以后改用「秒回 + 网页链接」
            NO_PUSH_IDS.add(to_user)
            print(f'[async] 公众号 {to_user} 客服接口不可用，已自动降级为 link 模式', flush=True)
        if not ok:
            print(f'[async] 客服推送失败，答案见网页 rid={rid}\n{answer[:300]}', flush=True)
    print(f'[async] rid={rid} 完成 {ms}ms', flush=True)


# ====================== Flask 路由处理 ======================
@app.route('/wechat', methods=['GET'])
def wechat_verify():
    """验证微信服务器配置（首次提交URL时调用）"""
    signature = request.args.get('signature', '')
    timestamp = request.args.get('timestamp', '')
    nonce = request.args.get('nonce', '')
    echostr = request.args.get('echostr', '')

    # 验证签名
    if check_signature(TOKEN, signature, timestamp, nonce):
        print('微信服务器验证成功！')
        return echostr
    else:
        print('微信服务器验证失败！')
        return 'Error: Invalid signature', 403


@app.route('/wechat', methods=['POST'])
def handle_wechat_message():
    """接收和处理微信用户发来的消息"""
    # 1. 验证消息签名（确保来源可靠）
    timestamp = request.args.get('timestamp', '')
    nonce = request.args.get('nonce', '')
    encrypt_type = request.args.get('encrypt_type', '')
    msg_sign = request.args.get('msg_signature', '')
    if not check_signature(TOKEN, request.args.get('signature', ''), timestamp, nonce):
        return 'Error: Invalid signature', 403

    raw = request.data
    # 如果是加密模式，先解密（安全模式：签名在 URL 的 msg_signature，密文在 XML 体内）
    if encrypt_type == 'aes':
        try:
            raw = get_crypto().decrypt_message(raw, msg_sign, timestamp, nonce)
        except Exception as e:
            print(f'[decrypt] wechatpy 解密失败: {type(e).__name__} {e}', flush=True)
            if FallbackCrypto:
                try:
                    raw = FallbackCrypto(TOKEN, ENCODING_AES_KEY, APP_ID).decrypt_message(
                        raw, msg_sign, timestamp, nonce)
                    print('[decrypt] fallback 引擎解密成功', flush=True)
                except Exception as e2:
                    print(f'[decrypt] fallback 也失败: {type(e2).__name__} {e2}', flush=True)
                    # 留存原始报文与参数，便于离线分析；回 success 避免微信无限重试
                    with open('debug_last.bin', 'wb') as f:
                        f.write(request.data)
                    with open('debug_last.txt', 'w', encoding='utf-8') as f:
                        f.write(json.dumps(dict(request.args), ensure_ascii=False))
                    return 'success'
            else:
                return 'success'

    # 2. 解析用户发来的XML消息
    if isinstance(raw, str):
        raw = clean_xml(raw)
        print(f'[plain] {raw[:200]!r}', flush=True)
    root = ET.fromstring(raw)
    msg_type = root.find('MsgType').text
    from_user = root.find('FromUserName').text  # 粉丝的OpenID
    to_user = root.find('ToUserName').text      # 公众号的原始ID
    print(f'收到消息 - 类型: {msg_type}, 来自用户: {from_user}, 公众号: {to_user}', flush=True)

    # 3. 根据消息类型进行处理（目前仅处理文本消息）
    if msg_type == 'text':
        user_question = root.find('Content').text
        print(f'用户问题: {user_question}')

        rid = uuid.uuid4().hex[:8]
        ANSWERS[rid] = {'status': 'pending', 'question': user_question, 'answer': '', 'sent': False}
        link = f"{PUBLIC_BASE}/a/{rid}"
        # 先起后台线程再决定怎么回，避免探测耗时挤占微信 5 秒窗口
        threading.Thread(target=handle_async,
                         args=(rid, from_user, user_question, to_user), daemon=True).start()

        # 快模型通道：若在被动回复窗口内算完，直接把答案回进聊天。
        # 这是未认证订阅号（无客服接口权限）拿到课件效果的唯一途径。
        if FAST_WINDOW > 0 and REPLY_MODE != 'link':
            deadline = time.time() + FAST_WINDOW
            while time.time() < deadline and ANSWERS[rid]['status'] != 'done':
                time.sleep(0.15)
            if ANSWERS[rid]['status'] == 'done':
                ANSWERS[rid]['sent'] = True
                fast_answer = ANSWERS[rid]['answer']
                print(f'[fast] 窗口内拿到答案，直接被动回复（{len(fast_answer)}字）', flush=True)
                return build_response(from_user, to_user, fast_answer,
                                      encrypt=(encrypt_type == 'aes'),
                                      nonce=nonce, timestamp=timestamp, gh_id=to_user)
            print(f'[fast] {FAST_WINDOW}s 内未出结果，转 {mode_for(to_user)} 通道', flush=True)

        # 该公众号还没探测过客服权限 → 用「正在输入」探一次
        if (REPLY_MODE == 'auto' and to_user not in PUSH_OK_IDS
                and to_user not in NO_PUSH_IDS and to_user not in KNOWN_NO_PUSH):
            err = send_typing(from_user, to_user)
            if err == 48001:          # 无客服接口权限（未认证订阅号）→ 走网页兜底
                NO_PUSH_IDS.add(to_user)
            elif err == 40003:        # openid 不属于该号：凭据配串了，按无权限处理并提示
                NO_PUSH_IDS.add(to_user)
                print(f'[mode] ⚠️ 公众号 {to_user} 的 AppID/AppSecret 与该 openid 不匹配，'
                      f'请检查 ACCOUNTS 路由表', flush=True)
            else:                     # 0(正常) / 45080(非真实互动) 等：按有权限处理
                PUSH_OK_IDS.add(to_user)
        print(f'[mode] 公众号={to_user} 回复方式={mode_for(to_user)}', flush=True)

        if mode_for(to_user) == 'push':
            # 课件式体验：本次不回复任何内容（微信规定返回 success 即"不回复"），
            # 答案算好后由客服消息接口主动推到聊天窗口，视觉上就是"问一句、答案直接出现"。
            print(f'[recv] {user_question} -> 后台计算中，稍后直接推送（答案页备用 {link}）', flush=True)
            return 'success'

        instant_reply = f"已收到，正在查询（约 5~20 秒）\n稍后点这里查看完整回复：{link}"
        return build_response(from_user, to_user, instant_reply,
                              encrypt=(encrypt_type == 'aes'),
                              nonce=nonce, timestamp=timestamp, gh_id=to_user)

    elif msg_type == 'event':
        # 处理关注、取消关注等事件
        event = root.find('Event').text
        if event == 'subscribe':
            welcome_text = '感谢关注家享智能客服！我是您的AI智能助手，可以回答电热水壶等产品问题，请直接发送消息给我吧！'
            return build_response(from_user, to_user, welcome_text,
                                  encrypt=(encrypt_type == 'aes'),
                                  nonce=nonce, timestamp=timestamp, gh_id=to_user)
        else:
            # 其他事件不回复
            return 'success'
    else:
        # 其他类型消息（图片、语音等）暂不处理
        not_support_text = '暂不支持此类型消息，请发送文字内容。'
        return build_response(from_user, to_user, not_support_text,
                              encrypt=(encrypt_type == 'aes'),
                              nonce=nonce, timestamp=timestamp, gh_id=to_user)


# ====================== 答案网页（安全模式回复兜底） ======================
@app.route('/a/<rid>')
def answer_page(rid):
    item = ANSWERS.get(rid, {'status': 'missing', 'question': '', 'answer': ''})
    pending = '生成中…请稍候（约 30 秒）' if item['status'] == 'pending' else (item['answer'] or '—')
    return f"""<!doctype html><meta charset="utf-8"><title>家享智能客服 · 回复</title>
<div style="max-width:680px;margin:40px auto;font-family:system-ui,sans-serif;line-height:1.7">
<h3>你的问题</h3><div style="background:#f5f5f5;padding:12px;border-radius:8px">{item['question'] or '—'}</div>
<h3>回复</h3><div id="ans" style="background:#eef7ff;padding:12px;border-radius:8px;white-space:pre-wrap">{pending}</div>
</div>
<script>
if ("{item['status']}" === "pending") {{
  const t = setInterval(() => fetch("/api/answer/{rid}").then(r => r.json()).then(d => {{
    if (d.status === "done") {{ document.getElementById("ans").textContent = d.answer || "（无回复）"; clearInterval(t); }}
  }}), 3000);
}}
</script>"""


@app.route('/api/answer/<rid>')
def answer_api(rid):
    item = ANSWERS.get(rid, {'status': 'missing', 'answer': ''})
    return json.dumps({'status': item['status'], 'answer': item.get('answer', '')},
                      ensure_ascii=False), 200, {'Content-Type': 'application/json'}


@app.route('/healthz')
def health():
    return json.dumps({'ok': True, 'crypto': CRYPTO_LIB, 'public': PUBLIC_BASE},
                      ensure_ascii=False), 200, {'Content-Type': 'application/json'}


# ====================== 启动服务 ======================
if __name__ == '__main__':
    print(f'微信公众号智能客服服务启动中...')
    print(f'服务地址: http://{HOST}:{PORT}/wechat')
    print(f'请将此地址配置到公众号后台的服务器地址(URL)中')
    print(f'加解密库: {CRYPTO_LIB} | 公网地址: {PUBLIC_BASE} | 回复模式: {REPLY_MODE}')
    print(f'快模型通道窗口: {FAST_WINDOW}s（0=关闭）。接云端模型时答案可由被动回复直接送回，'
          f'未认证订阅号也能实现课件效果')
    print(f'模型选择: {MODEL_CHOICE}（local=本地qwen-local / cloud=硅基流动云端模型）')
    print('-' * 50)
    print(f'已配置 {len(ACCOUNTS)} 个公众号（按报文 ToUserName 路由）：')
    for gh, acct in ACCOUNTS.items():
        if not acct['app_secret']:
            print(f'  ⚠️ {gh}  ({acct["app_id"]})  缺少 AppSecret！'
                  f'该号只能被动回复/网页兜底，客服消息会报 40003')
        else:
            tag = '无客服权限(走网页兜底)' if gh in KNOWN_NO_PUSH else '有客服权限'
            print(f'  ✅ {gh}  ({acct["app_id"]})  {tag}')
    if not ACCOUNTS.get('gh_028a9a0c0c2e', {}).get('app_secret'):
        print('\n⚠️ 真实公众号未配 AppSecret。获取方式：mp.weixin.qq.com → 设置与开发'
              ' → 基本配置 → 公众号开发信息 → AppSecret(重置)')
        print('   拿到后设置环境变量 REAL_APP_SECRET 再重启即可，代码无需改动。')
    print('=' * 50)
    app.run(host=HOST, port=PORT, debug=False)
