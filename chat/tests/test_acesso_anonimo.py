# /home/neto/ProjetosPython/cnpj_interface/chat/tests/test_acesso_anonimo.py
"""Acesso ao chat sem login: visitante tecnico por sessao."""

from django.contrib.auth import get_user_model
from django.test import Client, TestCase

from exportacao import servicos


class ChatAnonimoTests(TestCase):
    def test_chat_abre_sem_login_e_cria_conversa_do_visitante(self):
        cliente = Client()
        resposta = cliente.get('/chat/', HTTP_HOST='localhost')

        self.assertEqual(resposta.status_code, 200)
        visitantes = get_user_model().objects.filter(
            username__startswith='visitante_')
        self.assertEqual(visitantes.count(), 1)
        self.assertFalse(visitantes.first().is_active)

        # Recarregar na mesma sessao reusa o mesmo visitante/conversa.
        resposta = cliente.get('/chat/', HTTP_HOST='localhost')
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(
            get_user_model().objects.filter(username__startswith='visitante_').count(), 1)

    def test_api_cria_cookie_de_visitante_anonimo(self):
        cliente = Client()
        resposta = cliente.post(
            '/chat/api/', data='{}', content_type='application/json',
            HTTP_HOST='localhost')

        self.assertEqual(resposta.status_code, 400)
        self.assertIn(servicos.COOKIE, resposta.cookies)

        # A segunda chamada usa o cookie e nao cria outro visitante.
        cliente.post('/chat/api/', data='{}', content_type='application/json',
                     HTTP_HOST='localhost')
        self.assertEqual(
            get_user_model().objects.filter(username__startswith='visitante_').count(), 1)
