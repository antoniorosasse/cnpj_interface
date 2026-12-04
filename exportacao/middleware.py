# /home/neto/ProjetosPython/cnpj_interface/exportacao/middleware.py
"""Middleware que grava o cookie do visitante anonimo em qualquer resposta.

O contador de uso cria um identificador anonimo em `request._visitante_novo`
quando a request ainda nao tem o cookie. Antes, so as views de lista e
proximidade chamavam `aplicar_cookie_visitante`; a API do chat devolvia
JsonResponse direto e o identificador se perdia, fazendo cada pergunta contar
como um visitante diferente. Este middleware centraliza a gravacao.
"""

from .servicos import aplicar_cookie_visitante


class CookieVisitanteMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        return aplicar_cookie_visitante(request, response)
