import logging
import os
import re

from mitmproxy import ctx, http, tls

ip = "127.0.0.1"
port = int(os.environ.get("OF_HTTP_PORT", "21000") or "21000")
# mitmproxy already TLS-terminates the game client. Forward to the private
# server over plaintext HTTP on localhost (classic of-ps). Only set
# OF_REDIRECT_SCHEME=https when login_security.ssl_enabled is also true and
# clients talk to the private server without mitmproxy.
scheme = (os.environ.get("OF_REDIRECT_SCHEME", "http") or "http").strip().lower()
if scheme not in ("http", "https"):
    scheme = "http"
logger = logging.getLogger(__name__)


class Redirector:
    @staticmethod
    def _host_pattern() -> str:
        # Every official game domain, including the update CDN cdn-of.inutan.com.
        return r"^(?:[^.:]+\.)+inutan\.com\.?(?::\d+)?$"

    def load(self, loader) -> None:
        # 在协议识别时放行其他连接，避免先替换 HTTPS 证书再到 request 中放行。
        ctx.options.update(allow_hosts=[self._host_pattern()])
        if scheme == "https":
            # Optional: private server using a self-signed cert.
            try:
                ctx.options.update(ssl_insecure=True)
            except Exception:
                pass

    def tls_clienthello(self, data: tls.ClientHelloData) -> None:
        # 请求将转发到 HTTP 私服，不需要先与官方服务器完成 TLS 握手。
        if data.client_hello.sni and re.fullmatch(
            self._host_pattern(), data.client_hello.sni, re.IGNORECASE
        ):
            data.establish_server_tls_first = False

    def request(self, flow: http.HTTPFlow) -> None:
        full_host = flow.request.pretty_host
        if not re.fullmatch(self._host_pattern(), full_host, re.IGNORECASE):
            return

        self._redirect(flow, orig_host=full_host)
        logger.info("重定向 %s → %s://%s:%s", full_host, scheme, ip, port)

    def _redirect(self, flow: http.HTTPFlow, orig_host: str) -> None:
        original_host_header = flow.request.host_header or orig_host
        flow.request.scheme = scheme
        flow.request.host = ip
        flow.request.port = port
        flow.request.host_header = original_host_header


addons = [Redirector()]
