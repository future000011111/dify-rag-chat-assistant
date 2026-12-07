"""微信消息加解密的本地实现（wechatpy 不可用时的兜底，与官方协议一致）
decrypt_message(raw, msg_signature, timestamp, nonce) -> 明文 XML 字符串
encrypt_message(xml, nonce, timestamp) -> 加密 XML 字符串
"""
import base64
import hashlib
import random
import struct
from xml.etree import ElementTree as ET


class PKCS7:
    @staticmethod
    def pad(data: bytes) -> bytes:
        n = 32 - (len(data) % 32)
        return data + bytes([n]) * n

    @staticmethod
    def unpad(data: bytes) -> bytes:
        return data[:-data[-1]]


class WeChatCrypto:
    def __init__(self, token: str, encoding_aes_key: str, app_id: str):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        self._Cipher = Cipher
        self._algorithms = algorithms
        self._modes = modes
        self.token = token
        self.aes_key = base64.b64decode(encoding_aes_key + "=")
        self.app_id = app_id

    def _cipher(self):
        # 微信规定：IV = AES 密钥前 16 字节
        return self._Cipher(self._algorithms.AES(self.aes_key),
                            self._modes.CBC(self.aes_key[:16]))

    def _signature(self, timestamp, nonce, encrypt):
        return hashlib.sha1("".join(sorted([self.token, timestamp, nonce, encrypt])).encode()).hexdigest()

    def decrypt_message(self, raw: bytes, msg_signature: str, timestamp: str, nonce: str) -> str:
        root = ET.fromstring(raw.decode("utf-8"))
        enc = root.findtext("Encrypt") or ""
        if self._signature(timestamp, nonce, enc) != msg_signature:
            raise ValueError("消息签名校验失败")
        d = self._cipher().decryptor()
        plain = d.update(base64.b64decode(enc)) + d.finalize()
        plain = PKCS7.unpad(plain)
        content = plain[16:]
        msg_len = struct.unpack(">I", content[:4])[0]
        try:
            return content[4:4 + msg_len].decode("utf-8")
        except UnicodeDecodeError:
            i = plain.find(b"<xml")
            j = plain.rfind(self.app_id.encode())
            if i >= 0 and j > i:
                return plain[i:j].decode("utf-8", errors="ignore")
            raise

    def encrypt_message(self, xml: str, nonce: str, timestamp: str) -> str:
        rand16 = bytes(random.randint(0, 255) for _ in range(16))
        # 微信协议：长度字段用网络字节序（大端），不是本机小端
        body = rand16 + struct.pack(">I", len(xml.encode())) + xml.encode() + self.app_id.encode()
        e = self._cipher().encryptor()
        cipher = e.update(PKCS7.pad(body)) + e.finalize()
        enc = base64.b64encode(cipher).decode()
        ts = timestamp or str(int(__import__("time").time()))
        return f"""<xml>
<Encrypt><![CDATA[{enc}]]></Encrypt>
<MsgSignature><![CDATA[{self._signature(ts, nonce, enc)}]]></MsgSignature>
<TimeStamp>{ts}</TimeStamp>
<Nonce><![CDATA[{nonce}]]></Nonce>
</xml>"""
