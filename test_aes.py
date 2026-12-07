"""模拟微信服务器发送一条「安全模式」加密消息，验证解密 + 回复链路"""
import base64, hashlib, json, random, string, time, requests
from xml.etree import ElementTree as ET
import importlib.util

spec = importlib.util.spec_from_file_location("gw", "app.py")
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)

crypt = gw.get_crypt()
ts = str(int(time.time()))
nonce = "".join(random.choices(string.digits, k=8))

inner = f"""<xml>
<ToUserName><![CDATA[gh_test]]></ToUserName>
<FromUserName><![CDATA[oRealUserTest001]]></FromUserName>
<CreateTime>{ts}</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[电热水壶保修多久]]></Content>
<MsgId>1234567890123456</MsgId>
</xml>"""

enc = crypt.encrypt(inner)
sig = crypt.signature(ts, nonce, enc)
body = f"""<xml>
<ToUserName><![CDATA[gh_test]]></ToUserName>
<Encrypt><![CDATA[{enc}]]></Encrypt>
<MsgSignature><![CDATA[{sig}]]></MsgSignature>
<TimeStamp>{ts}</TimeStamp>
<Nonce><![CDATA[{nonce}]]></Nonce>
</xml>"""

sig_plain = hashlib.sha1("".join(sorted(["", ts, nonce])).encode()).hexdigest()
r = requests.post("http://127.0.0.1:5000/wechat",
                  params={"timestamp": ts, "nonce": nonce, "msg_signature": sig,
                          "signature": sig_plain,
                          "openid": "", "encrypt_type": "aes"},
                  data=body.encode("utf-8"), timeout=20)
print("HTTP:", r.status_code)
print("原始响应:\n", r.text[:400])

root = ET.fromstring(r.text)
enc2 = root.findtext("Encrypt")
if enc2:
    print("\n解密后的回复:\n", crypt.decrypt(enc2))
    sig2 = root.findtext("MsgSignature")
    print("\n签名校验:", "通过" if crypt.signature(root.findtext("TimeStamp"), root.findtext("Nonce"), enc2) == sig2 else "失败")
