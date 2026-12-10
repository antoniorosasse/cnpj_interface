# cnpj_interface/chat/apps.py
import os
import sys

from django.apps import AppConfig


class ChatConfig(AppConfig):
    name = 'chat'

    def ready(self):
        # Importa os signals para registra-los no boot do Django.
        # Nao use o retorno; e' so pra garantir o "side effect" do import.
        from . import signals  # noqa: F401

        # Aquece o modelo de embedding em background: a 1a pergunta de
        # categoria fora da KB (ex.: "farmacias") pagava ~20 s so para
        # carregar o SentenceTransformer. So em processos servidor
        # (runserver/gunicorn): comandos de gestao (manage.py shell, migrate)
        # nao precisam do modelo. EMBEDDING_WARMUP=1 forca; =0 desliga.
        argv = ' '.join(sys.argv).lower()
        aquecer = (os.environ.get('EMBEDDING_WARMUP') == '1'
                   or ('runserver' in argv or 'gunicorn' in argv))
        if aquecer and os.environ.get('EMBEDDING_WARMUP') != '0':
            try:
                from threading import Thread
                def _aquecer():
                    try:
                        from .services.embedding_service import _get_modelo
                        _get_modelo()
                    except Exception:
                        pass
                Thread(target=_aquecer, daemon=True).start()
            except Exception:
                pass
        