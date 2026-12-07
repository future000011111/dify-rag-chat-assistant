"""
家享智能客服 —— 微信公众号接入层（运行在 Windows，Python 3.10.9）
==================================================================
职责：
  1. 响应微信服务器的 Token 校验（GET /wechat）
  2. 接收用户消息（POST /wechat），支持明文 / 安全(AES)两种模式
  3. 立刻被动回复「正在查询…」（微信要求 5 秒内响应，本地 CPU 推理要 20~30 秒）
  4. 后台线程调用 Dify 工作流拿答案 -> 写 MySQL -> 尝试用客服消息推送给用户
  5. 提供网页答案页 /a/<rid>，用户在没收到推送时可以点链接看完整回复

运行前配置：改下方 CONFIG 区（或用同名环境变量覆盖）
启动：python app.py        （默认监听 127.0.0.1:5000）
"""

import base64
import hashlib
import json
import os
import random
import string
import struct
import threading
import time
import uuid
from xml.etree import ElementTree as ET

import pymysql
import requests
from flask import Flask, request, make_response, jsonify

# ============================ CONFIG ============================
CFG = {
    # 公众号后台「设置与开发 -> 基本配置」里拿
    "WECHAT_TOKEN": os.getenv("", ""),
    "WECHAT_APPID": os.getenv("", ""),
    "WECHAT_SECRET": os.getenv("", ""),
    # ⚠️ EncodingAESKey 是 43 位，大小写敏感！曾把小写 l 抄成大写 I
    #    （IG9ylZ098... 写成了 IG9yIZ098...），导致解密出一堆乱码、
    #    报 'utf-8' codec can't decode byte 0xb2。改动此处务必逐字从后台复制。
    "WECHAT_AES_KEY": os.getenv("WECHAT_AES_KEY", ""),

    # ★ 多公众号共用一个回调 URL 时，各号的 EncodingAESKey 可能不同。
    #   安全模式下外层 XML 的 ToUserName 是明文，可按它选对应密钥。
    #   哪个号用了不同的 key，就在这里单独填；没填的自动回落到上面的默认值。
    "AES_KEYS": {
        "gh_028a9a0c0c2e": os.getenv("REAL_AES_KEY", ""),   # 真实公众号
        "gh_test_sandbox": os.getenv("TEST_AES_KEY", ""),   # 测试号沙盒
    },
    # cpolar 给的公网地址（不要结尾斜杠）

    "PUBLIC_BASE": os.getenv("PUBLIC_BASE", ""),

    # Dify：工作流版客服的 API
    "DIFY_API_URL": os.getenv("DIFY_API_URL", ""),
    "DIFY_API_KEY": os.getenv("DIFY_API_KEY", "app-"),

    # ★ 模型通道（配合 Dify 工作流里的「本地 / 云端」双分支）
    #   "cloud" = 硅基流动云端模型，实测 2~5 秒返回 —— 快到能在微信 5 秒被动回复
    #             窗口内拿到答案，答案直接出现在聊天里（课件效果）
    #   "local" = 本地 Xinference qwen-local，私有化不出内网，但 CPU 推理 20~40 秒，
    #             远超被动回复窗口，只能回"已收到"+链接（或靠客服消息推送）
    "MODEL_CHOICE": os.getenv("MODEL_CHOICE", "cloud"),

    # 快通道等待窗口（秒）：起线程流式收答案后，最多等这么久就取「已收到的部分」
    # 作为被动回复内容。微信被动回复硬限制 5 秒，留 1 秒余量给加密+网络往返，
    # 超时会被微信直接断连并重发消息（所以下面还要做 MsgId 去重）。
    "FAST_WINDOW": float(os.getenv("FAST_WINDOW", "4.3")),

    # 答案缓存有效期（秒）。实测云端模型 4.5~6.5 秒才出完整答案，
    # 演示时反复问同样几个问题，缓存命中就是 0 毫秒出答案，必进快通道。
    "CACHE_TTL": int(os.getenv("CACHE_TTL", "86400")),

    # 启动时预热并缓存的高频问题（课件演示几乎必问这几句）。
    # 改完这里记得重启进程才会重新预热。
    "WARMUP_QUESTIONS": [
        "你好",
        "电热水壶保修多久",
        "电热水壶怎么除水垢",
        "电热水壶多少钱",
        "支持七天无理由退货吗",
        "下单后多久发货",
        "水壶不加热了怎么办",
    ],

    # MySQL（openEuler 虚拟机）
    "DB_HOST": os.getenv("DB_HOST", "192.168.18.161"),
    "DB_PORT": int(os.getenv("DB_PORT", "3306")),
    "DB_USER": os.getenv("DB_USER", "chatbot"),
    "DB_PASS": os.getenv("DB_PASS", "chatbot123"),
    "DB_NAME": os.getenv("DB_NAME", "chatbot_db"),

    "PORT": int(os.getenv("PORT", "5000")),
    # 是否由接入层自己写库。默认关：Dify 工作流末尾的 MCP 工具已经落库一次，
    # 再写会重复（实测同一次对话会出现 channel=wechat 和 dify-workflow 两条）。
    # 如果你把工作流里的 MCP 落库节点删了，就把这里改成 True。
    "DB_SAVE": os.getenv("DB_SAVE", "0") == "1",
}

# ==================== 网络：内网一律直连，别走系统代理 ====================
# ⚠️ 踩过的坑：本机只要设置了 HTTP_PROXY（公司网络 / VPN / 抓包软件 / 各类
#    工具沙箱都会悄悄注入），requests 默认 trust_env=True，会把「访问虚拟机
#    上的 Dify」这种纯内网请求也发给代理。实测后果有两种，都很致命：
#       · 偶发 HTTP 403（代理直接拒绝转发内网地址），答案全变成"服务异常"
#       · ConnectionResetError(10054) 远程主机强迫关闭连接
#    把内网地址写进 NO_PROXY 后直连，又快又稳（微信 API 仍照常走代理/直连）。
from urllib.parse import urlparse as _urlparse

_internal_hosts = [(_urlparse(CFG["DIFY_API_URL"]).hostname or ""), CFG["DB_HOST"],
                   "127.0.0.1", "localhost"]
_internal_hosts = ",".join([h for h in dict.fromkeys(_internal_hosts) if h])
os.environ["NO_PROXY"] = (os.environ.get("NO_PROXY", "") + "," + _internal_hosts).strip(",")
os.environ["no_proxy"] = os.environ["NO_PROXY"]

app = Flask(__name__)

# rid -> {"status": "pending"/"done", "question":..., "answer":..., "openid":...}
ANSWERS = {}
# openid -> conversation_id（保持多轮上下文）
CONV = {}
# 问题 -> (答案, 过期时间戳)。命中则 0 毫秒出答案，专治云端 5 秒延迟
CACHE = {}
# MsgId -> 到达时间戳。微信在 5 秒内没收到回包会重发同一条消息（最多 3 次），
# 不做去重会导致同一个问题被问 3 遍、用户收到 2~3 条重复回复。
MSG_SEEN = {}
# 客服接口是否可用（探测过一次后不再重试推送）
CUSTOM_SERVICE_OK = {"probed": False, "ok": False}
ACCESS_TOKEN = {"token": None, "expire_at": 0}


# ============================ 微信加解密 ============================
class PKCS7:
    @staticmethod
    def pad(data: bytes) -> bytes:
        n = 32 - (len(data) % 32)
        return data + bytes([n]) * n

    @staticmethod
    def unpad(data: bytes) -> bytes:
        n = data[-1]
        return data[:-n]


class WXBizMsgCrypt:
    """公众号消息加解密（安全模式）。AES-256-CBC，IV 取密钥前 16 字节。"""

    def __init__(self, token: str, aes_key: str, appid: str):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        self._cipher_mod = (Cipher, algorithms, modes)
        self.token = token
        self.aes_key = base64.b64decode(aes_key + "=")
        self.appid = appid

    def _cipher(self):
        """微信规定的 IV 是 AES 密钥的前 16 字节（不是随机块）"""
        Cipher, algorithms, modes = self._cipher_mod
        return Cipher(algorithms.AES(self.aes_key), modes.CBC(self.aes_key[:16]))

    def signature(self, timestamp, nonce, encrypt):
        arr = sorted([self.token, timestamp, nonce, encrypt])
        return hashlib.sha1("".join(arr).encode()).hexdigest()

    def decrypt(self, encrypt_b64: str) -> str:
        Cipher = self._cipher_mod[0]
        raw = base64.b64decode(encrypt_b64)
        d = self._cipher().decryptor()
        plain = d.update(raw) + d.finalize()
        plain = PKCS7.unpad(plain)
        content = plain[16:]
        # ⚠️ 微信的报文字节序是「网络序（大端）」，必须用 ">I"。
        #    这里曾误写成 struct.unpack("I", ...)（本机小端），得到荒谬的长度值，
        #    于是把尾部的 AppID 一起当成 XML 正文，后面 ET.fromstring 报
        #    "junk after document element"，消息被整个丢掉。
        msg_len = struct.unpack(">I", content[:4])[0]
        tail = content[4 + msg_len:]
        # AppID 尾巴是最直接的密钥校验器：对不上说明 EncodingAESKey 配错（不是 Token 错）
        if tail != self.appid.encode():
            raise ValueError(
                f"明文尾部 AppID 校验失败（期望 {self.appid}，实际 {tail!r}）"
                f"，通常是该公众号的 EncodingAESKey 或 AppID 配错")
        return content[4:4 + msg_len].decode("utf-8")

    def encrypt(self, xml: str) -> str:
        Cipher = self._cipher_mod[0]
        rand16 = bytes(random.randint(0, 255) for _ in range(16))
        # ⚠️ 同 decrypt，长度字段必须是「网络序（大端）」">I"。
        #    写成小端时，我们自己解自己的回包看着正常（两边都错就自洽了），
        #    但微信服务器按大端解析会得到错误的长度 → 回包被直接丢弃，
        #    用户端表现为「发消息完全没反应」，连"已收到"都收不到。
        #    明文结构 = 16字节随机 + 4字节大端长度 + XML + 尾部AppID
        body = rand16 + struct.pack(">I", len(xml.encode())) + xml.encode() + self.appid.encode()
        e = self._cipher().encryptor()
        cipher = e.update(PKCS7.pad(body)) + e.finalize()
        return base64.b64encode(cipher).decode()


def get_crypt(gh_id=None):
    """按公众号原始ID取对应的加解密器；gh_id 为空或未登记时用默认密钥。

    为什么必须支持按号区分：两个公众号共用一个回调 URL 时，它们在后台各有一把
    EncodingAESKey。用错密钥解出来的密文是随机字节，表现为
    ``'utf-8' codec can't decode byte 0xb2 in position 1`` 之类的报错。
    """
    key = CFG["AES_KEYS"].get(gh_id) or CFG["WECHAT_AES_KEY"]
    if not key:
        return None
    return WXBizMsgCrypt(CFG["WECHAT_TOKEN"], key, CFG["WECHAT_APPID"])


# ============================ 微信接口 ============================
def get_access_token() -> str:
    now = time.time()
    if ACCESS_TOKEN["token"] and ACCESS_TOKEN["expire_at"] > now + 60:
        return ACCESS_TOKEN["token"]
    if not CFG["WECHAT_SECRET"]:
        return ""
    try:
        r = requests.get("https://api.weixin.qq.com/cgi-bin/token", params={
            "grant_type": "client_credential",
            "appid": CFG["WECHAT_APPID"],
            "secret": CFG["WECHAT_SECRET"],
        }, timeout=10)
        d = r.json()
        if "access_token" in d:
            ACCESS_TOKEN["token"] = d["access_token"]
            ACCESS_TOKEN["expire_at"] = now + d.get("expires_in", 7200)
            return d["access_token"]
        print("[wechat] 获取 access_token 失败:", d)
    except Exception as e:
        print("[wechat] 获取 access_token 异常:", e)
    return ""


def send_custom_text(openid: str, content: str) -> bool:
    """客服消息（异步推送）。未认证订阅号通常没有这个权限，会自动降级。"""
    token = get_access_token()
    if not token:
        return False
    try:
        r = requests.post(
            "https://api.weixin.qq.com/cgi-bin/message/custom/send",
            params={"access_token": token},
            data=json.dumps({"touser": openid, "msgtype": "text",
                             "text": {"content": content}}, ensure_ascii=False).encode("utf-8"),
            timeout=10)
        d = r.json()
        if d.get("errcode") == 0:
            return True
        print("[wechat] 客服消息失败:", d)
        if d.get("errcode") in (48001, 45009, 45015, 45047):
            CUSTOM_SERVICE_OK["ok"] = False
    except Exception as e:
        print("[wechat] 客服消息异常:", e)
    return False


# ============================ 数据库 ============================
def db_conn():
    return pymysql.connect(host=CFG["DB_HOST"], port=CFG["DB_PORT"], user=CFG["DB_USER"],
                           password=CFG["DB_PASS"], database=CFG["DB_NAME"],
                           charset="utf8mb4", autocommit=True)


def save_record(session_id, user_id, question, answer, model_name, response_ms, intent=None):
    try:
        conn = db_conn()
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO chat_record
                (session_id,user_id,channel,user_message,assistant_message,intent,model_name,response_ms)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (session_id, user_id, "wechat", question, answer, intent, model_name, response_ms))
            cur.execute("""INSERT INTO chat_session (session_id,user_id,channel,first_message,message_count)
                VALUES (%s,%s,%s,%s,1)
                ON DUPLICATE KEY UPDATE message_count=message_count+1""",
                        (session_id, user_id, "wechat", (question or "")[:500]))
        conn.close()
        return True
    except Exception as e:
        print("[db] 写入失败:", e)
        return False


# ============================ Dify 调用 ============================
def _post_dify(body, stream=False):
    """统一发请求，并在失败时快速重试。

    要重试的不只是连接被重置（ConnectionResetError 10054），还有链路/代理
    抖动产生的 403 —— 它会在 0.0 秒内返回，重试成本极低、几乎必成。
    真正该放弃的是 400/422 这类参数错误（重试只会浪费时间）。
    """
    headers = {"Authorization": "Bearer " + CFG["DIFY_API_KEY"],
               "Content-Type": "application/json"}
    last = "未知错误"
    for i in range(3):
        try:
            r = requests.post(CFG["DIFY_API_URL"] + "/chat-messages", headers=headers,
                              data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                              stream=stream, timeout=300)
            if r.status_code == 200:
                return r
            last = "HTTP %s" % r.status_code
            if r.status_code not in (401, 403, 408, 429, 500, 502, 503, 504):
                return r      # 参数类错误，重试没意义
            print("[dify] 第%d次 -> HTTP %s，重试…" % (i + 1, r.status_code), flush=True)
        except requests.exceptions.RequestException as e:
            last = "%s" % type(e).__name__
            print("[dify] 第%d次 -> %s，重试…" % (i + 1, type(e).__name__), flush=True)
        time.sleep(0.4)
    raise RuntimeError(last)


def ask_dify(openid: str, question: str):
    headers = {"Authorization": "Bearer " + CFG["DIFY_API_KEY"], "Content-Type": "application/json"}
    body = {
        # 关键：把模型通道传给 Dify 工作流的「开始」节点变量 model_choice，
        # 工作流里的 if-else 据此选云端分支或本地分支。不传则用工作流默认分支
        # （默认往往是本地模型，慢 20~40 秒，课程演示根本等不及）。
        "inputs": {"model_choice": CFG["MODEL_CHOICE"]},
        "query": question,
        "response_mode": "blocking",
        "conversation_id": CONV.get(openid, ""),
        "user": "wx-" + openid,
    }
    t0 = time.time()
    try:
        r = _post_dify(body)
    except Exception as e:
        return {"answer": "（服务暂时不可用：%s）" % e, "ms": int((time.time() - t0) * 1000),
                "model": "", "conv": ""}
    ms = int((time.time() - t0) * 1000)
    # ⚠️ 必须先判状态码再 json()：非 200 时 Dify 返回的是 HTML/纯文本，
    #    直接 .json() 会抛 JSONDecodeError，用户端只看到没头没尾的"服务异常"。
    if r.status_code != 200:
        return {"answer": "（服务暂时不可用：HTTP %s %s）" % (r.status_code, r.text[:80]),
                "ms": ms, "model": "", "conv": ""}
    try:
        d = r.json()
    except ValueError:
        return {"answer": "（Dify 返回非 JSON：%s）" % r.text[:80], "ms": ms, "model": "", "conv": ""}
    CONV[openid] = d.get("conversation_id", "")
    return {"answer": d.get("answer", ""), "ms": ms,
            "model": (d.get("metadata", {}) or {}).get("model", {}).get("name", "qwen-local"),
            "conv": d.get("conversation_id", "")}


# ============================ 答案缓存 ============================
def norm_question(q: str) -> str:
    """问题归一化：去掉空格/标点/语气词，让"保修多久？"和"请问 保修多久"命中同一条缓存。"""
    q = (q or "").strip().lower()
    for w in (" ", "　", "?", "？", "!", "！", "。", "，", ",", "、", "请问", "问一下", "咨询一下", "麻烦"):
        q = q.replace(w, "")
    return q


def cache_get(question):
    item = CACHE.get(norm_question(question))
    if item and item[1] > time.time():
        return item[0]
    return None


def cache_put(question, answer):
    if answer and not answer.startswith("（"):
        CACHE[norm_question(question)] = (answer, time.time() + CFG["CACHE_TTL"])


# ============================ Dify 流式调用 ============================
def ask_dify_stream(rid, openid, question):
    """边收边写 ANSWERS[rid]['partial']，让主线程能「收到多少先回多少」。

    为什么必须用流式：实测云端分支完整出答案要 4.5~6.5 秒，而微信被动回复
    只有 5 秒硬限制。等完整答案 = 必然超时 = 只能回"正在查询"+链接。
    流式之后，4 秒时手上通常已有大半正文，先把这部分怼回聊天，
    剩余部分继续收，用户还能点链接看完整版。
    """
    headers = {"Authorization": "Bearer " + CFG["DIFY_API_KEY"], "Content-Type": "application/json"}
    body = {
        "inputs": {"model_choice": CFG["MODEL_CHOICE"]},
        "query": question,
        "response_mode": "streaming",
        "conversation_id": CONV.get(openid, ""),
        "user": "wx-" + openid,
    }
    t0 = time.time()
    first_at = None      # 首个字到达的时刻，用来判断模型响应快慢
    nodes = []           # 各节点耗时，便于定位慢在哪一环
    try:
        r = _post_dify(body, stream=True)
        for line in r.iter_lines():
            if not line:
                continue
            s = line.decode("utf-8", errors="ignore")
            if not s.startswith("data:"):
                continue
            try:
                d = json.loads(s[5:].strip())
            except ValueError:
                continue
            ev = d.get("event")
            data = d.get("data") or {}
            # ⚠️ Dify 1.8.0 的 SSE 字段布局不统一，这是「一个字都收不到」的元凶：
            #      node_* 事件把内容放在 data 子对象里（data.title）；
            #      message 事件却直接平铺在顶层，且文本键叫 "answer"（不是 "text"）。
            #    只认 data.get("text") 的话 partial 恒为空 → 每条消息都降级成
            #    "正在查询"+链接。下面三种写法都试一遍，兼容各版本。
            if ev in ("message", "agent_message", "text_chunk"):
                chunk = d.get("answer") or data.get("text") or data.get("answer") or ""
                if chunk:
                    if first_at is None:
                        first_at = time.time()
                        print("[stream] 首字 %.2fs" % (first_at - t0), flush=True)
                    ANSWERS[rid]["partial"] += chunk
            elif ev == "node_finished":
                nodes.append("%s:%.1fs" % (data.get("title") or data.get("node_type") or "?",
                                           time.time() - t0))
                # LLM 节点一结束，答案就已经完整了。工作流末尾往往还挂着
                # 「保存对话记录」这类 MCP 落库节点，没必要等它跑完再回复，
                # 那会白白多花近 1 秒，还可能错过微信 5 秒窗口。
                if data.get("node_type") == "llm":
                    ANSWERS[rid]["ready"] = True
            elif ev == "message_end":
                CONV[openid] = data.get("conversation_id", "") or CONV.get(openid, "")
            elif ev == "workflow_finished":
                break
            elif ev == "error":
                ANSWERS[rid].update({"status": "done", "error": True,
                                    "answer": "（工作流报错：%s）" % (data.get("message") or "")})
                return
    except Exception as e:
        print("[stream] 异常:", e)
        ANSWERS[rid].update({"status": "done", "error": True, "answer": "（服务异常：%s）" % e})
        return

    answer = (ANSWERS[rid].get("partial") or "").strip()
    ms = int((time.time() - t0) * 1000)
    ANSWERS[rid].update({"status": "done", "answer": answer, "ms": ms})
    cache_put(question, answer)
    if CFG["DB_SAVE"]:
        save_record(CONV.get(openid) or ("wx-" + openid), "wx-" + openid,
                    question, answer, "cloud", ms)
    # 快通道已经把内容被动回复出去了就别再推，避免用户收到两遍
    if not ANSWERS[rid].get("sent"):
        send_custom_text(openid, answer[:600])
    if first_at:
        print("[stream] rid=%s 首字%.1fs 总%.1fs 节点[%s]" %
              (rid, first_at - t0, ms / 1000, " ".join(nodes)))



# ============================ 路由 ============================
def build_reply_xml(to_user, from_user, content):
    # CDATA 里不能出现 "]]>"，否则 XML 结构被破坏、微信直接丢弃整条回包
    safe = (content or "").replace("]]>", "]]]]><![CDATA[>")
    # 微信文本消息上限 2048 字节（UTF-8 下中文约 680 字），超了整个回包被丢弃
    while len(safe.encode("utf-8")) > 1900:
        safe = safe[:-50]
    return f"""<xml>
<ToUserName><![CDATA[{to_user}]]></ToUserName>
<FromUserName><![CDATA[{from_user}]]></FromUserName>
<CreateTime>{int(time.time())}</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[{safe}]]></Content>
</xml>"""


def wrap_encrypted(xml_reply, timestamp, nonce, gh_id=None):
    crypt = get_crypt(gh_id)
    encrypt = crypt.encrypt(xml_reply)
    sig = crypt.signature(timestamp, nonce, encrypt)
    return f"""<xml>
<Encrypt><![CDATA[{encrypt}]]></Encrypt>
<MsgSignature><![CDATA[{sig}]]></MsgSignature>
<TimeStamp>{timestamp}</TimeStamp>
<Nonce><![CDATA[{nonce}]]></Nonce>
</xml>"""


@app.route("/wechat", methods=["GET"])
def wechat_verify():
    """微信服务器配置时的 Token 校验"""
    signature = request.args.get("signature", "")
    timestamp = request.args.get("timestamp", "")
    nonce = request.args.get("nonce", "")
    echostr = request.args.get("echostr", "")
    arr = sorted([CFG["WECHAT_TOKEN"], timestamp, nonce])
    calc = hashlib.sha1("".join(arr).encode()).hexdigest()
    if calc == signature:
        print("[wechat] Token 校验通过")
        return make_response(echostr)
    print("[wechat] Token 校验失败: 计算=%s 收到=%s" % (calc, signature))
    return make_response("fail", 403)


@app.route("/wechat", methods=["POST"])
def wechat_message():
    timestamp = request.args.get("timestamp", "") or str(int(time.time()))
    nonce = request.args.get("nonce", "") or "".join(random.choices(string.digits, k=8))
    xml_text = request.data.decode("utf-8", errors="ignore")

    # 安全模式下，外层 XML 的 ToUserName（公众号原始ID gh_xxx）是明文，
    # 据此选择该号对应的 EncodingAESKey —— 多号共用一个回调 URL 时必须这么做。
    gh_id = ""
    try:
        gh_id = ET.fromstring(xml_text).findtext("ToUserName") or ""
    except Exception:
        gh_id = ""
    crypt = get_crypt(gh_id)
    if gh_id:
        print(f"[wechat] 公众号原始ID: {gh_id}")

    if crypt:
        root = ET.fromstring(xml_text)
        enc = root.findtext("Encrypt") or ""
        # 安全模式下微信把签名放在 URL 的 msg_signature 参数里（不在 XML 体内）；
        # 兼容模式下 XML 里有 MsgSignature，两者都兼容
        sig = request.args.get("msg_signature") or root.findtext("MsgSignature") or ""
        if crypt.signature(timestamp, nonce, enc) != sig:
            print("[wechat] 签名不匹配: 计算=%s 收到=%s" % (crypt.signature(timestamp, nonce, enc), sig))
            return make_response("fail", 403)
        try:
            xml_text = crypt.decrypt(enc)
        except Exception as e:
            # 解密失败时留存现场，便于离线分析（返回 success 避免微信反复重试）
            open("debug_last.bin", "wb").write(request.data)
            open("debug_last.txt", "w", encoding="utf-8").write(
                json.dumps({"args": dict(request.args), "err": repr(e)}, ensure_ascii=False))
            print("[wechat] 解密失败已留存:", e)
            return make_response("success")

    root = ET.fromstring(xml_text)
    openid = root.findtext("FromUserName") or ""
    to_user = root.findtext("ToUserName") or ""
    msg_type = root.findtext("MsgType") or ""
    content = (root.findtext("Content") or "").strip()

    print(f"[wechat] 收到 {msg_type} from {openid}: {content[:50]}")

    if msg_type == "event":
        reply = "欢迎关注家享智能客服，直接发消息即可咨询电热水壶等产品问题～"
    elif msg_type == "text" and content:
        # ① 去重：微信在 5 秒内收不到回包会重发同一条消息（MsgId 相同，最多 3 次）。
        #    不去重 = 同一个问题被 Dify 调用 3 遍、用户收到 2~3 条重复回复。
        msg_id = root.findtext("MsgId") or ""
        if msg_id:
            if msg_id in MSG_SEEN:
                print("[dup] MsgId=%s 重发，直接忽略" % msg_id)
                return make_response("success")
            MSG_SEEN[msg_id] = time.time()
            for k, v in list(MSG_SEEN.items()):
                if time.time() - v > 300:
                    MSG_SEEN.pop(k, None)

        # ② 缓存命中：0 毫秒出答案，必进快通道（演示时反复问同几句的救星）
        cached = cache_get(content)
        if cached:
            print("[cache] 命中，直接回复（%d字）" % len(cached))
            reply = cached
        else:
            rid = uuid.uuid4().hex[:8]
            ANSWERS[rid] = {"status": "pending", "question": content, "answer": "",
                            "partial": "", "openid": openid, "sent": False,
                            "ready": False, "ms": 0}
            link = f"{CFG['PUBLIC_BASE']}/a/{rid}"
            threading.Thread(target=ask_dify_stream, args=(rid, openid, content),
                             daemon=True).start()

            # ③ 流式快通道：不等完整答案，等到窗口截止就取「已收到的部分」。
            #    这是未认证订阅号（没有客服消息权限）拿到课件效果的唯一途径。
            t0 = time.time()
            deadline = t0 + CFG["FAST_WINDOW"]
            while time.time() < deadline:
                # LLM 节点一完成就算拿到完整答案，不用等整个工作流跑完
                if ANSWERS[rid]["status"] == "done" or ANSWERS[rid].get("ready"):
                    break
                time.sleep(0.05)
            part = (ANSWERS[rid].get("partial") or "").strip()
            if part:
                ANSWERS[rid]["sent"] = True     # 后面线程不再重复推送
                if ANSWERS[rid]["status"] == "done" or ANSWERS[rid].get("ready"):
                    reply = part
                    print("[fast] %.1fs 拿到完整答案（%d字），直接回复" %
                          (time.time() - t0, len(part)))
                else:
                    reply = part + f"\n…（完整回复：{link}）"
                    print("[fast] %.1fs 只拿到部分（%d字），先回部分+链接" %
                          (time.time() - t0, len(part)))
            else:
                print("[fast] %.1fs 内一字未出，降级为链接兜底" % CFG["FAST_WINDOW"])
                reply = f"正在查询，稍后点这里查看回复：{link}"
    else:
        reply = "暂只支持文字消息哦～"

    xml_reply = build_reply_xml(openid, to_user, reply)
    body = wrap_encrypted(xml_reply, timestamp, nonce, gh_id=to_user) if crypt else xml_reply
    resp = make_response(body)
    resp.content_type = "application/xml"
    return resp


@app.route("/a/<rid>")
def answer_page(rid):
    item = ANSWERS.get(rid, {"status": "missing", "question": "", "answer": ""})
    return f"""<!doctype html><meta charset="utf-8">
<title>家享智能客服 · 回复</title>
<div style="max-width:680px;margin:40px auto;font-family:system-ui,sans-serif;line-height:1.7">
  <h3 style="margin-bottom:4px">你的问题</h3>
  <div style="background:#f5f5f5;padding:12px;border-radius:8px">{item['question'] or '—'}</div>
  <h3 style="margin-bottom:4px">回复</h3>
  <div id="ans" style="background:#eef7ff;padding:12px;border-radius:8px;white-space:pre-wrap">{'生成中…请稍候（云端约 5 秒，本地约 30 秒）' if item['status']=='pending' else (item['answer'] or '—')}</div>
</div>
<script>
if ("{item['status']}" === "pending") {{
  const t = setInterval(() => {{
    fetch("/api/answer/{rid}").then(r=>r.json()).then(d=>{{
      if (d.status === "done") {{
        document.getElementById("ans").textContent = d.answer || "（无回复）";
        clearInterval(t);
      }}
    }});
  }}, 3000);
}}
</script>"""


@app.route("/api/answer/<rid>")
def answer_api(rid):
    item = ANSWERS.get(rid, {"status": "missing", "answer": ""})
    return jsonify({"status": item["status"], "answer": item.get("answer", "")})


@app.route("/healthz")
def health():
    return jsonify({"ok": True, "aes": bool(CFG["WECHAT_AES_KEY"]),
                    "public": CFG["PUBLIC_BASE"], "secret": bool(CFG["WECHAT_SECRET"])})


def _warmup_one(idx, q):
    try:
        t = time.time()
        # 每个问题用独立 user，避免并发共用同一个 conversation_id
        res = ask_dify("warmup-%d" % idx, q)
        dt = time.time() - t
        if res["answer"] and not res["answer"].startswith("（"):
            cache_put(q, res["answer"])
            print("[warmup] %-12s %.1fs 已缓存(%d字)" % (q[:10], dt, len(res["answer"])), flush=True)
        else:
            print("[warmup] %-12s %.1fs 跳过（%s）" % (q[:10], dt, res["answer"][:40]), flush=True)
    except Exception as e:
        print("[warmup] 预热异常:", e, flush=True)


def warmup():
    """启动后并发跑一遍高频问题，一手预热、一手填缓存。

    两件事一起办：
      ① 让 Dify 把工作流、知识库索引、云端连接都加载好，消除首条消息的
         冷启动（实测 8~10 秒）——不预热的话第一条必然超时降级；
      ② 把高频问题的答案缓存下来，之后用户问到就是 0 毫秒返回，
         稳稳落在微信 5 秒被动回复窗口内。
    """
    time.sleep(0.5)
    # 每批 3 条：并发太高会把 Dify 打爆（实测一次性并发 7 条时出现过 403），
    # 分批后总耗时约 3 批 × 6 秒，换来的是缓存更可靠。
    questions = CFG["WARMUP_QUESTIONS"]
    for start in range(0, len(questions), 3):
        batch = questions[start:start + 3]
        ts = [threading.Thread(target=_warmup_one, args=(start + i, q), daemon=True)
              for i, q in enumerate(batch)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    print("[warmup] 预热完成，缓存 %d 条" % len(CACHE), flush=True)


if __name__ == "__main__":
    print("=" * 60)
    print("家享智能客服 · 微信接入层")
    print("  监听: http://127.0.0.1:%d/wechat" % CFG["PORT"])
    print("  模式: %s" % ("安全模式(AES)" if CFG["WECHAT_AES_KEY"] else "明文模式"))
    print("  模型: %s（cloud=云端快通道 / local=本地私有化）" % CFG["MODEL_CHOICE"])
    print("  快通道窗口: %.1fs（微信被动回复硬限制 5s）" % CFG["FAST_WINDOW"])
    print("  公网: %s" % CFG["PUBLIC_BASE"])
    print("=" * 60)
    threading.Thread(target=warmup, daemon=True).start()
    app.run(host="127.0.0.1", port=CFG["PORT"], threaded=True)
