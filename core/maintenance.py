"""Pagina de manutencao servida sem depender do banco nem de views.

O nginx continua encaminhando para o gunicorn; quando o arquivo
``MANUTENCAO`` existe na raiz do projeto, o middleware responde 503 com a
pagina local. Para sair da manutencao, basta remover o arquivo e recarregar
o servico (o deploy normal tambem pode ser feito sem alterar o flag).
"""
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse


class ManutencaoMiddleware:
    """Responde todas as rotas com a pagina de manutencao, exceto health."""

    # O health precisa continuar respondendo para o deploy/portfolio nao
    # derrubarem a VPS num falso positivo durante a manutencao.
    EXCECOES = ('/health/', '/health/deep/')
    PREFIXOS_LIVRES = ('/static/', '/media/', '/.well-known/')

    def __init__(self, get_response):
        self.get_response = get_response
        self.flag = Path(settings.MANUTENCAO_ARQUIVO)
        self.ativa = bool(getattr(settings, 'MANUTENCAO_ATIVA', False))
        self.pagina = Path(settings.MANUTENCAO_PAGINA)

    def __call__(self, request):
        if not self.ativa and not self.flag.exists():
            return self.get_response(request)

        caminho = request.path_info or '/'
        if caminho in self.EXCECOES or caminho.startswith(self.PREFIXOS_LIVRES):
            return self.get_response(request)

        try:
            html = self.pagina.read_text(encoding='utf-8')
        except OSError:
            html = ('<!doctype html><html lang="pt-BR"><meta charset="utf-8">'
                    '<title>Em manutencao</title>'
                    '<h1>BusqueCNPJ</h1><p>Estamos em manutencao.</p></html>')

        resposta = HttpResponse(html, content_type='text/html; charset=utf-8',
                                status=503)
        resposta['Retry-After'] = '3600'
        resposta['Cache-Control'] = 'no-store'
        resposta['X-Robots-Tag'] = 'noindex, nofollow'
        return resposta
