import json
from config import Config


class DispatchHandler:
    @staticmethod
    def _public_http() -> str:
        # Advertised base URL (https when login_security.ssl_enabled).
        from utils import login_security

        return login_security.public_base_url()

    @staticmethod
    def hot_update(request_host: str = "", peer_ip: str = ""):
        from utils import login_security

        host = login_security.client_reachable_host(request_host, peer_ip)
        local = f"{login_security.public_scheme()}://{host}:{Config.HTTP_PORT}"
        # Local Resources only — never hand the client an official CDN URL.
        hot_oss = f"{local}/Resources"
        return json.loads(
            '{"status":true,"message":"success","hotOssUrl":"'
            + hot_oss
            + '","currentVersion":"'
            + Config.RES_VERSION
            + '","server":"cn_prod_main","ssAppId":"c969ebf346794cc797ed6eb6c3eac089","ssServerUrl":"'
            + local
            + '","open_gm":false,"open_error_log":true,"open_netConnecting_log":true,"ipAddress":"'
            + host
            + '","payUrl":"'
            + local
            + '","isTestServer":true,"error_log_level":2,"server_id":"10001","open_cs":true}'
        )

    @staticmethod
    def region_info(request_host: str = "", peer_ip: str = ""):
        from utils import login_security

        host = login_security.client_reachable_host(request_host, peer_ip)
        local = f"{login_security.public_scheme()}://{host}:{Config.HTTP_PORT}"
        return json.loads(
            '{"status":true,"message":"success","gate_tcp_ip":"'
            + host
            + '","gate_tcp_port":'
            + str(Config.GAME_SERVER_GADGET_PORT)
            + ',"is_server_open":true,"text":"","client_log_tcp_ip":"'
            + host
            + '","client_log_tcp_port":'
            + str(Config.GAME_SERVER_GADGET_PORT)
            + ',"currentVersion":"'
            + Config.RES_VERSION
            + '","photo_share_cdn_url":"'
            + local
            + '/cn_prod_main"}'
        )

