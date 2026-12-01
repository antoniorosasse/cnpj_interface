#!/usr/bin/env python
"""Compara a contagem pre-calculada (c_mapa_cnae) com a consulta exata.

Uso (na raiz do cnpj_interface):
    venv/bin/python scripts/validar_mapa_cnae.py \
        --origem curitiba --raio 10 --atividade industria --comparar

    # atividade sem categoria na KB pode ser testada por CNAE:
    venv/bin/python scripts/validar_mapa_cnae.py \
        --origem curitiba --raio 10 --cnae 6911701
"""
import argparse
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'cnpj_project.settings')

import django
django.setup()

from django.db import connections
from psycopg2.extras import RealDictCursor

from core.cnae_categorias import resolver_filtro_cnae
from core.proximidade import caixa_geografica, resolver_origem

SITUACOES = {'ATIVA': 2, 'SUSPENSA': 3, 'INAPTA': 4, 'BAIXADA': 8}


def _dist(lat1, lon1, lat2, lon2):
    r = math.radians
    dlat = r(lat2 - lat1)
    dlon = r(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(dlon / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--origem', required=True)
    ap.add_argument('--raio', type=float, default=10)
    ap.add_argument('--atividade', default='')
    ap.add_argument('--cnae', type=int, default=0)
    ap.add_argument('--situacao', default='ATIVA')
    ap.add_argument('--matrizes', action='store_true')
    ap.add_argument('--comparar', action='store_true',
                    help='roda tambem a consulta exata atual')
    ap.add_argument('--endereco', action='store_true',
                    help='na comparacao exata, usa ordem/coordenada do endereco')
    args = ap.parse_args()

    filtro = resolver_filtro_cnae(args.atividade) if args.atividade else {
        'categorias': [], 'faixas': [], 'cnaes': [], 'rotulo': ''}
    faixas = list(filtro['faixas'])
    cnaes = list(filtro['cnaes'])
    if args.cnae:
        cnaes = [args.cnae]
    if not faixas and not cnaes:
        raise SystemExit('Atividade nao reconhecida; informe --cnae ou outra atividade.')
    cod_sit = SITUACOES.get(args.situacao.upper())
    conn = connections['postgres']
    conn.ensure_connection()
    with conn.connection.cursor(cursor_factory=RealDictCursor) as cur:
        origem, erro = resolver_origem(cur, args.origem)
        if not origem:
            raise SystemExit(erro or 'origem invalida')
        lat, lon = float(origem['latitude']), float(origem['longitude'])
        bbox = caixa_geografica(lat, lon, args.raio)
        cond_cnae = []
        params = {'lat': lat, 'lon': lon, 'raio': args.raio, **bbox}
        for i, (a, b) in enumerate(faixas):
            params[f'a{i}'] = int(a)
            params[f'b{i}'] = int(b)
            cond_cnae.append(f'cnae_subclasse BETWEEN %(a{i})s AND %(b{i})s')
        if cnaes:
            params['cnaes'] = [int(c) for c in cnaes]
            cond_cnae.append('cnae_subclasse = ANY(%(cnaes)s)')
        where = ['cd_sit_cadastro = %(sit)s', '(' + ' OR '.join(cond_cnae) + ')']
        params['sit'] = cod_sit
        if args.matrizes:
            where.append('cd_matriz_filial = 1')
        # Celula de 0,01 grau; o centro e' (indice + 0,5) * 0,01.
        cel = ('((cel_lat + 0.5) * 0.01)')
        cel_lon = ('((cel_lon + 0.5) * 0.01)')
        t = time.time()
        cur.execute(f"""
            SELECT coalesce(sum(n_estabelecimentos), 0) AS n
              FROM c_mapa_cnae
             WHERE {' AND '.join(where)}
               AND {cel} BETWEEN %(lat_min)s AND %(lat_max)s
               AND {cel_lon} BETWEEN %(lon_min)s AND %(lon_max)s
               AND 6371 * 2 * asin(sqrt(power(sin(radians(({cel} - %(lat)s) / 2)), 2)
                   + cos(radians(%(lat)s)) * cos(radians({cel}))
                   * power(sin(radians(({cel_lon} - %(lon)s) / 2)), 2))) <= %(raio)s
        """, params)
        total_tabela = int(cur.fetchone()['n'] or 0)
        tempo_tabela = time.time() - t

        print(f'Origem: {origem["rotulo"]}')
        print(f'Atividade: {filtro["rotulo"] or args.cnae}')
        print(f'Tabela (c_mapa_cnae): {total_tabela:,} em {tempo_tabela*1000:.0f} ms'
              .replace(',', '.'))

        if not args.comparar:
            return
        from core.proximidade import buscar_proximos_filtrado
        t = time.time()
        try:
            _linhas, _tem, total_exato = buscar_proximos_filtrado(
                cur, lat, lon, args.raio, limite=1,
                situacao=cod_sit, matrizes=args.matrizes,
                faixas_cnae=faixas, cnaes=cnaes,
                usar_endereco=args.endereco,
                ordenar_por_endereco=args.endereco,
            )
            tempo_exato = time.time() - t
            print(f'Exato (consulta atual): {total_exato:,} em {tempo_exato*1000:.0f} ms'
                  .replace(',', '.'))
            dif = (total_tabela - (total_exato or 0)) / max(1, total_exato or 0) * 100
            print(f'Diferenca: {dif:+.2f}%')
        except Exception as exc:
            print(f'Exato: falhou ({type(exc).__name__}: {exc})')


if __name__ == '__main__':
    main()
