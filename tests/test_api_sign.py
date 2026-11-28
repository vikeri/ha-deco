"""The request signature must match the Deco web UI (tpEncrypt.js getSignature)."""

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA

from custom_components.deco_presence.api import TplinkDecoApi


def _api():
    key = RSA.generate(1024)
    api = TplinkDecoApi(None, "http://deco", "admin", "pw", True)
    api._generate_aes_key_and_iv()
    api._sign_rsa_n, api._sign_rsa_e = key.n, key.e
    api._seq = 1000
    return api, key


def _decrypt_sign(key, sign_hex: str) -> dict:
    block = key.size_in_bytes() * 2
    cipher = PKCS1_v1_5.new(key)
    text = b"".join(
        cipher.decrypt(bytes.fromhex(sign_hex[i : i + block]), None)
        for i in range(0, len(sign_hex), block)
    ).decode()
    return dict(part.split("=", 1) for part in text.split("&"))


def test_login_signature_carries_aes_key_and_iv():
    api, key = _api()
    sign = _decrypt_sign(key, api._encode_sign(24, is_login=True))
    assert sign == {
        "k": str(api._aes_key),
        "i": str(api._aes_iv),
        "h": "70e76a15da00e6301ade718cc9416f79",  # md5("admin" + "pw")
        "s": "1024",
    }


def test_post_login_signature_omits_aes_key_and_iv():
    """Deco X60 firmware answers 403 when a post-login sign repeats k/i."""
    api, key = _api()
    sign = _decrypt_sign(key, api._encode_sign(24))
    assert sign == {"h": "70e76a15da00e6301ade718cc9416f79", "s": "1024"}


def test_encode_payload_signs_with_the_encoded_data_length():
    api, key = _api()
    body = api._encode_payload({"operation": "read"})
    sign_hex, data = body.removeprefix("sign=").split("&data=")
    sign = _decrypt_sign(key, sign_hex)
    assert "k" not in sign
    assert int(sign["s"]) == 1000 + len(api._encode_data({"operation": "read"}))
