from fastapi import Response
from fastapi.responses import FileResponse
import typing as t

from utils import login_security


class OAuthHandler:
    @staticmethod
    def oauth_page(WEBSTATIC_DIR) -> t.Union[FileResponse, Response]:
        file_path = WEBSTATIC_DIR / "oauth.html"
        headers = {
            **login_security.security_headers(),
            "Expires": "0",
        }
        if file_path.exists():
            return FileResponse(
                path=str(file_path),
                media_type="text/html",
                headers=headers,
            )
        return Response(
            content="OAuth page not found", status_code=404, headers=headers
        )
