#!/usr/bin/env python
"""Bateria de validacao da tabela c_mapa_cnae (tabela x consulta exata).

Roda casos de cidades/atividades diferentes e grava um CSV/Markdown.
Sem --exato, so mede a tabela (rapido). Com --exato, compara com o motor
atual; consultas densas podem levar dezenas de segundos.

Uso:
    venv/bin/python scripts/validar_mapa_cnae_bateria.py --exato
"""
import argparse
import csv
import math
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'cnpj_project.settings')

import django
django.setup()

from django.db import connections
from psycopg2.extras import RealDictCursor

from core.cnae_categorias import resolver_filtro_cnae
from core.proximidade import caixa_geografica, resolver_origem

SITUACOES = {'ATIVA': 2, 'SUSPENSA': 3, 'INAPTA': 4, 'BAIXADA': 8}
GRAO = 0.01
CASOS = [
    ('Curitiba/PR', 10, 'industria', None),
    ('Curitiba/PR', 10, 'clinicas medicas e odontologicas', None),
    ('Curitiba/PR', 10, 'padarias', None),
    ('Curitiba/PR', 10, 'advocacia', 6911701),
    ('Sao Paulo/SP', 10, 'industria', None),
    ('Sao Paulo/SP', 10, 'clinicas medicas e odontologicas', None),
    ('Sao Paulo/SP', 10, 'padarias', None),
    ('Joinville/SC', 10, 'metalurgica', None),
    ('Joinville/SC', 10, 'supermercados', None),
    ('Balneario Picarras/SC', 10, 'industria', None),
    ('Porto Alegre/RS', 10, 'padarias', None),
    ('Belo Horizonte/MG', 10, 'supermercados', None),
    ('Salvador/BA', 10, 'clinicas medicas e odontologicas', None),
    ('Recife/PE', 10, 'academias', None),
    ('Goiania/GO', 10, 'transportadoras', None),
]


def _dist(lat1, lon1, lat2, lon2):
    r = math.radians
    a = (math.sin(r(lat2 - lat1) / 2) ** 2
         + math.cos(r(lat1)) * math.cos(r(lat2))
         * math.sin(r(lon2 - lon1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


def _condicoes(filtro, cnae, params):
    faixas = list(filtro['faixas'])
    cnaes = list(filtro['cnaes'])
    if cnae:
        cnaes = [int(cnae)]
    partes = []
    for i, (a, b) in enumerate(faixas):
        params[f'a{i}'] = int(a)
        params[f'b{i}'] = int(b)
        partes.append(f'cnae_subclasse BETWEEN %(a{i})s AND %(b{i})s')
    if cnaes:
        params['cnaes'] = [int(c) for c in cnaes]
        partes.append('cnae_subclasse = ANY(%(cnaes)s)')
    if not partes:
        raise ValueError('atividade sem CNAE mapeado')
    return '(' + ' OR '.join(partes) + ')'


def _tabela(cur, lat, lon, raio, filtro, cnae, situacao, matrizes,
            pontos=False):
    params = {'lat': lat, 'lon': lon, 'raio': raio, 'sit': situacao,
              **caixa_geografica(lat, lon, raio)}
    cond = _condicoes(filtro, cnae, params)
    where = ['cd_sit_cadastro = %(sit)s', cond]
    if matrizes:
        where.append('cd_matriz_filial = 1')
    t = time.time()
    if pontos:
        cur.execute(f"""
            SELECT count(*)::bigint AS n
              FROM c_mapa_pontos_cnae
             WHERE {' AND '.join(where)}
               AND latitude BETWEEN %(lat_min)s AND %(lat_max)s
               AND longitude BETWEEN %(lon_min)s AND %(lon_max)s
               AND 6371 * 2 * asin(sqrt(power(sin(radians((latitude - %(lat)s) / 2)), 2)
                   + cos(radians(%(lat)s)) * cos(radians(latitude))
                   * power(sin(radians((longitude - %(lon)s) / 2)), 2))) <= %(raio)s
        """, params)
    else:
        cel = '((cel_lat + 0.5) * %(grao)s)'
        cel_lon = '((cel_lon + 0.5) * %(grao)s)'
        params['grao'] = GRAO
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
    return int(cur.fetchone()['n'] or 0), (time.time() - t) * 1000


def _exato(cur, lat, lon, raio, filtro, cnae, situacao, matrizes, endereco=False):
    from core.proximidade import buscar_proximos_filtrado
    faixas = list(filtro['faixas'])
    cnaes = [int(cnae)] if cnae else list(filtro['cnaes'])
    t = time.time()
    try:
        _linhas, _tem, total = buscar_proximos_filtrado(
            cur, lat, lon, raio, limite=1, situacao=situacao,
            matrizes=matrizes, faixas_cnae=faixas, cnaes=cnaes,
            usar_endereco=endereco, ordenar_por_endereco=endereco)
        return int(total or 0), (time.time() - t) * 1000, None
    except Exception as exc:
        return None, (time.time() - t) * 1000, f'{type(exc).__name__}: {exc}'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--exato', action='store_true', help='compara com a consulta exata')
    ap.add_argument('--endereco', action='store_true',
                    help='na consulta exata, usa coordenada/ordem do endereco')
    ap.add_argument('--pontos', action='store_true',
                    help='valida a tabela de pontos exata (c_mapa_pontos_cnae)')
    ap.add_argument('--saida', default='')
    args = ap.parse_args()
    conn = connections['postgres']
    conn.ensure_connection()
    resultado = []
    with conn.connection.cursor(cursor_factory=RealDictCursor) as cur:
        for origem_txt, raio, atividade, cnae in CASOS:
            origem, erro = resolver_origem(cur, origem_txt)
            if not origem:
                print(f'{origem_txt}: origem invalida ({erro})')
                continue
            filtro = resolver_filtro_cnae(atividade) if atividade else {
                'faixas': [], 'cnaes': [], 'rotulo': ''}
            if cnae:
                filtro = {'faixas': [], 'cnaes': [cnae], 'rotulo': f'CNAE {cnae}'}
            if not filtro['faixas'] and not filtro['cnaes']:
                print(f'{origem_txt}/{atividade}: atividade nao mapeada')
                continue
            lat, lon = float(origem['latitude']), float(origem['longitude'])
            n_tab, ms_tab = _tabela(cur, lat, lon, raio, filtro, cnae, 2, False,
                                    pontos=args.pontos)
            n_ex = ms_ex = erro_ex = None
            if args.exato:
                n_ex, ms_ex, erro_ex = _exato(cur, lat, lon, raio, filtro, cnae, 2, False, args.endereco)
            dif = ((n_tab - n_ex) / n_ex * 100) if n_ex else None
            resultado.append({
                'origem': origem_txt, 'raio_km': raio,
                'atividade': filtro['rotulo'] or atividade,
                'tabela': n_tab, 'ms_tabela': round(ms_tab),
                'exato': n_ex, 'ms_exato': round(ms_ex) if ms_ex else '',
                'diferenca_pct': round(dif, 2) if dif is not None else '',
                'erro_exato': erro_ex or '',
            })
            print(f'{origem_txt:24} {atividade[:28]:28} '
                  f'tabela={n_tab:>8} ({ms_tab:>6.0f} ms) '
                  f'exato={n_ex if n_ex is not None else "-":>8} '
                  f'dif={dif if dif is None else round(dif,1)}%')
    if not resultado:
        return
    saida = args.saida or f'/tmp/validacao_mapa_cnae_{datetime.now():%Y%m%d_%H%M}.csv'
    with open(saida, 'w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=list(resultado[0]))
        w.writeheader(); w.writerows(resultado)
    print(f'\nCSV: {saida}')


if __name__ == '__main__':
    main()
