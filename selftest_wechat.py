"""模拟微信服务器，给接入层发加密消息，验证「问一句→答案直接出现在聊天里」。

用法：先另起端口跑接入层（PORT=5001），再运行本脚本。
      它干的事和微信服务器一模一样：大端长度加密 → 签名 → POST → 解密回包。
"""
import base64
import hashlib
import random
import struct
import sys
import time
from xml.etree import ElementTree as ET

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

BASE = "http://127.0.0.1:%s/wechat" % (sys.argv[1] if len(sys.argv) > 1 else "5001")
TOKEN = ""
APPID = ""
AESKEY = ""
OPENID = ""
GH = ""

KEY = base64.b64decode(AESKEY + "=")


class PKCS7:
    @staticmethod
    def pad(d):
        n = 32 - (len(d) % 32)
        return d + bytes([n]) * n

    @staticmethod
    def unpad(d):
        return d[:-d[-1]]


def wx_encrypt(xml):
    """按微信规范加密：16字节随机 + 4字节大端长度 + XML + 尾部AppID"""
    rand16 = bytes(random.randint(0, 255) for _ in range(16))
    body = rand16 + struct.pack(">I", len(xml.encode())) + xml.encode() + APPID.encode()
    c = Cipher(algorithms.AES(KEY), modes.CBC(KEY[:16])).encryptor()
    return base64.b64encode(c.update(PKCS7.pad(body)) + c.finalize()).decode()


def wx_decrypt(enc_b64):
    """站微信侧按大端解析回包，验证接入层写对了字节序"""
    raw = base64.b64decode(enc_b64)
    d = Cipher(algorithms.AES(KEY), modes.CBC(KEY[:16])).decryptor()
    plain = PKCS7.unpad(d.update(raw) + d.finalize())
    content = plain[16:]
    n = struct.unpack(">I", content[:4])[0]
    tail = content[4 + n:]
    assert tail == APPID.encode(), "回包尾部 AppID 不符：%r（字节序或 AppID 错）" % tail
    return content[4:4 + n].decode()


def wx_sig(ts, nonce, enc):
    return hashlib.sha1("".join(sorted([TOKEN, ts, nonce, enc])).encode()).hexdigest()


def send(question, msgid=None, quiet=False):
    msgid = msgid or hex(random.getrandbits(64))[2:]
    inner = (f"<xml><ToUserName><![CDATA[{GH}]]></ToUserName>"
             f"<FromUserName><![CDATA[{OPENID}]]></FromUserName>"
             f"<CreateTime>{int(time.time())}</CreateTime>"
             f"<MsgType><![CDATA[text]]></MsgType>"
             f"<Content><![CDATA[{question}]]></Content>"
             f"<MsgId>{msgid}</MsgId></xml>")
    ts, nonce = str(int(time.time())), "12345678"
    enc = wx_encrypt(inner)
    outer = f"<xml><ToUserName><![CDATA[{GH}]]></ToUserName><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"
    t0 = time.time()
    try:
        r = requests.post(BASE, params={"timestamp": ts, "nonce": nonce,
                                        "msg_signature": wx_sig(ts, nonce, enc)},
                          data=outer.encode("utf-8"),
                          headers={"Content-Type": "application/xml"}, timeout=40)
    except Exception as e:
        print("  请求失败: %s" % e)
        return None
    dt = time.time() - t0
    if not quiet:
        print("\n问: %s" % question)
        print("  HTTP %s  往返 %.2fs" % (r.status_code, dt))
    if r.status_code != 200:
        print("  回包: %s" % r.text[:200])
        return None
    if r.text.strip() == "success":      # 命中去重，微信侧视为已处理
        if not quiet:
            print("  [去重] 该 MsgId 重发，已被忽略（不重复处理）")
        return "DUP"
    root = ET.fromstring(r.text)
    e = root.findtext("Encrypt")
    if not e:
        print("  明文回包: %s" % r.text[:300])
        return None
    xml = wx_decrypt(e)          # 这里断言字节序正确
    rr = ET.fromstring(xml)
    content = rr.findtext("Content")
    if not quiet:
        print("  被动回复(%d字): %s" % (len(content), content))
    return content


if __name__ == "__main__":
    for q in ["电热水壶保修多久", "电热水壶怎么除水垢", "你们的电热水壶功率多大"]:
        send(q)
    # 去重验证：同一 MsgId 重发两次，第二次应被忽略
    print("\n=== 微信重发去重验证（同一 MsgId 连发 2 次）===")
    mid = "duptest0001"
    send("电热水壶保修多久", msgid=mid)
    r = send("电热水壶保修多久", msgid=mid)
    print("  第二次是否还在处理（True=去重生效）: %s" % (r is None))
