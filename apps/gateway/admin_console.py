"""同一originで配信する製品管理画面。認可はOAuth HTTP境界で行う。"""
from html import escape
from pathlib import Path

from starlette.responses import Response, HTMLResponse
from starlette.routing import Route


_ASSETS = Path(__file__).with_name("admin_assets")
_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)


class AdminConsole:
    def __init__(self):
        self.template = (_ASSETS / "index.html").read_text(encoding="utf-8")
        self.assets = {
            name: ((_ASSETS / name).read_bytes(), media)
            for name, media in (("admin.js", "text/javascript"), ("admin.css", "text/css"))
        }

    def render(self, csrf):
        return HTMLResponse(
            self.template.replace("{{CSRF}}", escape(csrf, quote=True)),
            headers={"Content-Security-Policy": _POLICY},
        )

    def routes(self):
        async def asset(request):
            value = self.assets.get(request.path_params["name"])
            if value is None:
                return Response(status_code=404)
            content, media = value
            return Response(content, media_type=media, headers={"X-Content-Type-Options": "nosniff"})

        async def signed_out(request):
            return HTMLResponse(
                '<!doctype html><html lang="ja"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>GA4 Bridge ログアウト</title>'
                '<h1>ログアウトしました</h1><p><a href="/admin/login">Googleでログイン</a></p></html>'
            )

        return [Route("/admin/assets/{name}", asset), Route("/admin/signed-out", signed_out)]
