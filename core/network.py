"""macOS 的独立应用通过 Security.framework 验证 HTTPS，不依赖开发机的 OpenSSL 路径。"""
from __future__ import annotations

import ssl
import sys
import urllib.request


def https_context():
    if sys.platform == "darwin":
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return None  # 使用 Python 在该平台的默认 HTTPS 验证


def https_opener(redirect):
    return urllib.request.build_opener(redirect, urllib.request.HTTPSHandler(context=https_context()))
