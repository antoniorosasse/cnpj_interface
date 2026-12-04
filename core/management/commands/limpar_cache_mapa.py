# /home/neto/ProjetosPython/cnpj_interface/core/management/commands/limpar_cache_mapa.py
"""Remove caches de mapa de meses anteriores apos a publicacao mensal.

As chaves do mapa incluem AAAA-MM; o TTL e' de 60 dias para que a virada do
mes nao dependa de limpeza. Esta rotina evita manter indefinidamente as
chaves do mes anterior (o TTL cuidaria, mas o cache tem MAX_ENTRIES baixo).

Uso:
    python manage.py limpar_cache_mapa --dry-run
    python manage.py limpar_cache_mapa
"""

import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.utils import timezone


class Command(BaseCommand):
    help = 'Limpa caches de mapa de meses anteriores (chave com AAAA-MM).'

    def add_arguments(self, parser):
        parser.add_argument('--mes', help='Mes a manter (padrao: atual, AAAA-MM).')
        parser.add_argument('--dry-run', action='store_true',
                            help='Mostra quantas chaves seriam removidas.')

    def handle(self, *args, **options):
        mes = (options.get('mes') or timezone.localdate().strftime('%Y-%m')).strip()
        if not re.fullmatch(r'\d{4}-\d{2}', mes):
            raise CommandError('--mes deve ser AAAA-MM.')

        config = settings.CACHES.get('default') or {}
        tabela = config.get('LOCATION')
        if not tabela or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', tabela):
            raise CommandError('Cache default nao usa tabela valida.')

        # Chaves de mapa tem o prefixo "mapa-" e, desde 12/2026, carregam o mes.
        # Chaves antigas sem o mes tambem sao removidas.
        where = "cache_key LIKE '%%mapa-%%' AND cache_key NOT LIKE %s"
        params = [f'%{mes}%']
        conn = connections['default']
        if options['dry_run']:
            with conn.cursor() as cur:
                cur.execute(f'SELECT count(*) FROM "{tabela}" WHERE {where}', params)
                total = cur.fetchone()[0]
            self.stdout.write(f'{total} chave(s) de mapa de outro mes seriam removidas.')
            return

        with conn.cursor() as cur:
            cur.execute(f'DELETE FROM "{tabela}" WHERE {where}', params)
            removidas = cur.rowcount
        conn.commit()
        self.stdout.write(self.style.SUCCESS(
            f'{removidas} chave(s) de mapa removidas; mantido {mes}.'))
