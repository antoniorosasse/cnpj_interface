# /home/neto/cnpj_interface/core/views.py
from functools import lru_cache
import hashlib
from typing import Any
import psycopg2
from psycopg2.extras import RealDictCursor
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.shortcuts import render, get_object_or_404, redirect
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.views.decorators.http import require_POST

from core.context_processors import url_inicio_do_produto

# A view da landing comercial mora em core/landing.py (conteudo e URLs dos
# apps separados das views de consulta). Reexportada aqui para as rotas.
from core.landing import landing_comercial  # noqa: E402,F401
from core.consultas_lista import (
    SQL_LISTA_CNPJ,
    SQL_LISTA_RAZAO_SOCIAL,
    montar_filtros,
)
from core.log_acesso import (
    TIPO_DETALHE_EMPRESA,
    TIPO_LISTA_EMPRESAS,
    registrar_acesso,
)
from core.maps import montar_maps_nome_url, montar_maps_url
from core.proximidade import (
    LIMITE_PAGINA,
    caixa_geografica,
    PAGINA_ALEM_DO_FIM,
    PAGINA_SEM_TABELA,
    RAIO_MAX_KM,
    RAIO_MIN_KM,
    RAIO_PADRAO_KM,
    buscar_proximos,
    buscar_proximos_endereco,
    buscar_proximos_filtrado,
    buscar_proximos_filtrado_raio_endereco,
    buscar_pontos_mapa_amostra,
    buscar_pontos_mapa_endereco_todos,
    buscar_grupos_cep_sem_endereco,
    buscar_grupos_mapa_endereco,
    buscar_grupos_mapa_filtrado,
    buscar_pontos_grupo_filtrado,
    buscar_detalhes_grupo_endereco,
    buscar_pontos_mapa_amostra_cep,
    buscar_proximos_pontos_cnae,
    buscar_proximos_pontos_sem_cnae,
    coordenada_em_terra,
    buscar_pontos_mapa_cnae_bbox,
    buscar_celulas_mapa,
    cursor_do_token,
    cursor_para_pagina,
    hist_de_texto,
    hist_para_texto,
    km_para_texto,
    resolver_origem,
    tem_tabela_total,
    token_cursor,
)
from core.telefone import montar_whatsapp
from core.estatisticas import iniciar_recalculo_background, status_recalculo
from core import estatisticas_filtros as estat_filtros

import hashlib
import math
import re
import time
import logging
from urllib.parse import urlencode

logger = logging.getLogger(__name__)


def data_ha_anos(anos):
    """Data de corte para "abertas ha mais de N anos" (29/02 -> 28/02)."""
    from datetime import date
    hoje = date.today()
    try:
        return hoje.replace(year=hoje.year - int(anos))
    except ValueError:
        return hoje.replace(year=hoje.year - int(anos), day=28)


def consultar_com_salto(cur, conn, sql, params, offset, log=None):
    """
    Executa a consulta da pagina aplicando o OFFSET do salto "Ir para".

    Keyset nao pula N paginas, entao o salto absoluto usa OFFSET - e OFFSET
    so e barato quando a ordenacao sai do indice. Com filtros que exigem
    bitmap scan + Sort o salto estoura o `statement_timeout` de 8 s (ver a
    view). Nesse caso a consulta e repetida SEM o OFFSET (a transacao e
    desfeita, o que tambem devolve o plano padrao) e a tela mostra a primeira
    pagina com aviso, em vez de ficar vazia com um numero de pagina que nao
    abriu.

    Devolve (linhas, recusou_o_salto).
    """
    if not offset:
        cur.execute(sql, params)
        return cur.fetchall(), False

    try:
        cur.execute(sql + " OFFSET %s", list(params) + [offset])
        return cur.fetchall(), False
    except Exception as e:
        if log:
            log.info("Salto por OFFSET recusado (offset=%s): %s", offset, e)
        conn.rollback()
        cur.execute(sql, params)
        return cur.fetchall(), True


@lru_cache(maxsize=128)
def _resolver_atividade_fallback_pagina(atividade):
    """KB/codigo nao resolveram: aplica o mesmo ILIKE+veter do SQL."""
    from core.cnae_atividade import resolver_atividade

    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            return resolver_atividade(atividade, cur=cur)
    finally:
        if conn is not None:
            conn.close()


def get_postgres_connection():
    """Retorna uma conexão direta com PostgreSQL"""
    try:
        return psycopg2.connect(
            dbname=settings.PG_DB,
            user=settings.PG_USER,
            password=settings.PG_PASSWORD,
            host=settings.PG_HOST,
            port=settings.PG_PORT,
            connect_timeout=5,   # 5s maximo pra conectar
        )
    except Exception as e:
        logger.error("Erro ao conectar ao PostgreSQL: %s", e)
        raise

LISTA_UFS = [
    ('AC', 'AC - Acre'),
    ('AL', 'AL - Alagoas'),
    ('AP', 'AP - Amapá'),
    ('AM', 'AM - Amazonas'),
    ('BA', 'BA - Bahia'),
    ('CE', 'CE - Ceará'),
    ('DF', 'DF - Distrito Federal'),
    ('ES', 'ES - Espírito Santo'),
    ('GO', 'GO - Goiás'),
    ('MA', 'MA - Maranhão'),
    ('MT', 'MT - Mato Grosso'),
    ('MS', 'MS - Mato Grosso do Sul'),
    ('MG', 'MG - Minas Gerais'),
    ('PA', 'PA - Pará'),
    ('PB', 'PB - Paraíba'),
    ('PR', 'PR - Paraná'),
    ('PE', 'PE - Pernambuco'),
    ('PI', 'PI - Piauí'),
    ('RJ', 'RJ - Rio de Janeiro'),
    ('RN', 'RN - Rio Grande do Norte'),
    ('RS', 'RS - Rio Grande do Sul'),
    ('RO', 'RO - Rondônia'),
    ('RR', 'RR - Roraima'),
    ('SC', 'SC - Santa Catarina'),
    ('SP', 'SP - São Paulo'),
    ('SE', 'SE - Sergipe'),
    ('TO', 'TO - Tocantins'),
    ('EX', 'EX - Exterior'),
]

# ============================================================
# MAPEAMENTO CORRETO DAS SITUAÇÕES
# ============================================================
SITUACOES = {
    'NULA': 1,
    'ATIVA': 2,
    'SUSPENSA': 3,
    'INAPTA': 4,
    'BAIXADA': 8,
}

# Rotulos do select de situacao (lista de empresas e /proximidade/), na ordem
# em que aparecem na tela.
SITUACOES_ROTULOS = [
    ('ATIVA', 'Ativa'),
    ('NULA', 'Nula'),
    ('SUSPENSA', 'Suspensa'),
    ('INAPTA', 'Inapta'),
    ('BAIXADA', 'Baixada'),
]


def inicio_do_produto(request):
    """
    Pagina inicial do produto (landing comercial) deste sistema.

    Destino do LOGIN_REDIRECT_URL e da troca de senha: depois de entrar, o
    usuario vai para a pagina inicial do produto (busquecnpj.com.br em
    producao, preview em :8002/ no dev), nao direto para o chat.

    A lista de empresas fica em /empresas/.
    """
    return redirect(url_inicio_do_produto(request))


def _linhas_exportacao(request, total):
    """
    Quantas linhas o arquivo vai trazer (rotulo do botao de export).

    Anonimo: amostra. Cliente: min(total, saldo, teto). Staff: min(total, teto).
    """
    user = getattr(request, 'user', None)
    teto = getattr(settings, 'EXPORTACAO_MAX_LINHAS', 50000)
    if user is not None and user.is_authenticated and (user.is_staff or user.is_superuser):
        limite, amostra = teto, False
    else:
        from exportacao.servicos import cliente_do_usuario
        cliente = cliente_do_usuario(user)
        if cliente is None:
            limite, amostra = getattr(settings, 'EXPORTACAO_AMOSTRA_LINHAS', 20), True
        else:
            limite = min(teto, max(0, cliente.saldo_creditos))
            amostra = False
    if total is None:
        return None, amostra
    return min(int(total), limite), amostra


def lista_empresas(request):
    """
    Lista empresas - ordenacao por CNPJ ou RAZAO SOCIAL (keyset)

    Filtros: razao social, nome fantasia (texto livre), CNPJ, UF, cidade
    (codigo TOM em c_municipios_geo), situacao, Simples e MEI.
    Otimizado com CTE MATERIALIZED para ordenação por razão social
    """
    aviso = None
    
    # ============================================================
    # 1. PARÂMETROS
    # ============================================================
    razao_social = request.GET.get('razao_social', '').strip().upper()
    nome_fantasia = request.GET.get('nome_fantasia', '').strip().upper()
    cnpj = request.GET.get('cnpj', '').strip().replace('.', '').replace('/', '').replace('-', '')
    uf = request.GET.get('uf', '').strip().upper()
    situacao = request.GET.get('situacao', '').strip().upper()
    simples = request.GET.get('simples', '').strip()
    mei = request.GET.get('mei', '').strip()
    cnaes = []
    for bruto in request.GET.getlist('cnae'):
        for parte in str(bruto).split(','):
            parte = parte.strip()
            if parte:
                cnaes.append(parte)
    cnaes = list(dict.fromkeys(cnaes))
    cnae = ', '.join(cnaes)
    porte = request.GET.get('porte', '').strip()
    if porte not in ('0', '1', '3', '5'):
        porte = ''
    municipio = request.GET.get('municipio', '').strip()
    ordem = request.GET.get('ordem', 'cnpj')
    # A ordenacao por nome fantasia foi removida: o keyset por nm_fantasia
    # nunca foi confiavel (NULLS FIRST/DESC trocavam a ordem entre paginas).
    if ordem not in ('cnpj', 'razao_social'):
        ordem = 'cnpj'
   
    try:
        page = int(request.GET.get('page', 1))
    except (ValueError, TypeError):
        page = 1
    
    limit = 20
    last_cnpj = request.GET.get('last_cnpj', '')
    last_razao = request.GET.get('last_razao', '')
    direction = request.GET.get('dir', 'next')
    is_last_page = request.GET.get('last_page', '') == 'true'
    # Se está na página 1, força início limpo (elimina ponteiros reversos residuais)
    if page <= 1:
        direction = 'next'
        last_cnpj = ''
        last_razao = ''

    # ============================================================
    # 1.0 LIMITE DIARIO DO VISITANTE ANONIMO
    # ============================================================
    # Conta so' pesquisa nova (pagina 1 sem ponteiro): paginar nunca consome.
    # Conta gratuita (logada) tem limite maior; quem tem credito nao tem limite.
    pesquisa_usada = pesquisa_limite = None
    from exportacao.servicos import aplicar_cookie_visitante, registrar_uso
    # So' conta pesquisa NOVA (pagina 1, sem cursor). Paginar ou voltar uma
    # pagina nao pode consumir a cota diaria (o comentario antigo dizia isso,
    # mas o codigo contava toda request).
    pesquisa_nova = (page <= 1 and not last_cnpj and not last_razao
                     and direction == 'next')
    if pesquisa_nova:
        estado = registrar_uso(request, 'lista')
    else:
        estado = {'permitido': True, 'contando': False,
                  'usados': 0, 'limite': 0}
    if estado['contando']:
        pesquisa_usada, pesquisa_limite = estado['usados'], estado['limite']
    if not estado['permitido']:
        resposta = render(request, 'exportacao/bloqueado.html', {
            'motivo': 'limite',
            'mensagem': (f"Voce usou {estado['usados']} de {estado['limite']} "
                         "consultas hoje. Crie uma conta gratuita ou compre "
                         "creditos para nao ter limite."),
        }, status=429)
        return aplicar_cookie_visitante(request, resposta)

    # ============================================================
    # 1.1 LOG DE ACESSO (lista de empresas)
    # Nunca quebra a consulta; deduplicado por 10 min no core/log_acesso.py
    # ============================================================
    filtros_usados = [
        f'{campo}={valor}'
        for campo, valor in (
            ('razao_social', razao_social),
            ('nome_fantasia', nome_fantasia),
            ('cnpj', cnpj),
            ('uf', uf),
            ('situacao', situacao),
            ('simples', simples),
            ('mei', mei),
            ('municipio', municipio),
            ('cnae', cnae),
            ('porte', porte),
        )
        if valor
    ]
    registrar_acesso(
        request,
        TIPO_LISTA_EMPRESAS,
        '; '.join(filtros_usados) if filtros_usados else 'sem filtros',
    )
    
    conn = None
    empresas = []
    total = 0
    total_paginas = 0
    has_next = False
    last_cnpj_next = ''
    first_cnpj_prev = ''
    last_razao_next = ''
    first_razao_prev = ''
    lista_municipios: list[Any] = []
    
    sql: str = ""
    params: list[Any] = []
    count_sql: str = ""
    count_params: list[Any] = []
    offset_salto = 0
    salto_recusado = 0
    
    try:
        conn = get_postgres_connection()
        
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            
            # Quando nome_fantasia for preenchido, a filtros_sql tem um UNION
            # (matriz + filial). Sem isso, o planner escolhe Merge Join
            # (le 36.5M de linhas, 22.9s). Desabilitando mergejoin/hashjoin,
            # forca Nested Loop (178ms).
            # SET LOCAL vale so ate o fim da transacao (nao afeta outras conexoes).
            if nome_fantasia:
                cur.execute("SET LOCAL enable_mergejoin = off")
                cur.execute("SET LOCAL enable_hashjoin = off")
            
            # ============================================================
            # 2. FILTROS
            # ============================================================
            # ------------------------------------------------------------
            # 2.0 CIDADE
            # c_municipios_geo liga o codigo TOM (e.municipio) ao nome/UF.
            # O select so carrega as cidades da UF escolhida (max. 645 em MG).
            # ------------------------------------------------------------
            municipio_id = int(municipio) if municipio.isdigit() else None
            if municipio_id and not uf:
                cur.execute('SELECT uf FROM c_municipios_geo WHERE cd_municipio = %s',
                            [municipio_id])
                linha_uf = cur.fetchone()
                uf = (linha_uf['uf'] or '') if linha_uf else ''
            if uf:
                cur.execute('SELECT cd_municipio, nome FROM c_municipios_geo '
                            'WHERE uf = %s ORDER BY nome', [uf])
                lista_municipios = cur.fetchall()

            situacao_codigo = SITUACOES.get(situacao) if situacao else None
            filtros_sql, filtros_params = montar_filtros(
                razao_social=razao_social,
                nome_fantasia=nome_fantasia,
                cnpj=cnpj,
                uf=uf,
                municipio_id=municipio_id,
                situacao_codigo=situacao_codigo,
                simples=simples,
                mei=mei,
                cnae=cnaes,
                porte=porte,
            )
            
            # ============================================================
            # 4. CONTAGEM OTIMIZADA (VIA METADADOS OU QUERY LIMPA)
            # ============================================================
            total = None

            # Caso 1: Sem filtros -> Total geral direto da tabela de totais (0.2 ms)
            filtros_ativos = [razao_social, nome_fantasia, cnpj, cnae, uf, situacao,
                              simples, mei, municipio_id, porte]
            if not any(filtros_ativos):
                cur.execute("""
                    SELECT valor FROM c_estatisticas_totais 
                    WHERE categoria = 'geral' AND chave = 'total_matrizes'
                """)
                res = cur.fetchone()
                if res:
                    total = res['valor']

            # Caso 2: Filtro apenas por UF
            elif uf and not any([razao_social, nome_fantasia, cnpj, cnae, situacao, simples, mei, municipio_id, porte]):
                cur.execute("""
                    SELECT valor FROM c_estatisticas_totais 
                    WHERE categoria = 'uf' AND chave = %s
                """, [uf])
                res = cur.fetchone()
                if res:
                    total = res['valor']

            # Caso 3: Filtro apenas por Situação
            elif situacao and not any([razao_social, nome_fantasia, cnpj, cnae, uf, simples, mei, municipio_id, porte]):
                cur.execute("""
                    SELECT valor FROM c_estatisticas_totais 
                    WHERE categoria = 'situacao' AND chave = %s
                """, [situacao])
                res = cur.fetchone()
                if res:
                    total = res['valor']

            # Caso 4: Filtro apenas por Simples
            elif simples == 'S' and not any([razao_social, nome_fantasia, cnpj, cnae, uf, situacao, mei, municipio_id, porte]):
                cur.execute("""
                    SELECT valor FROM c_estatisticas_totais 
                    WHERE categoria = 'simples' AND chave = 'S'
                """)
                res = cur.fetchone()
                if res:
                    total = res['valor']

            # Caso 5: Filtro apenas por MEI
            elif mei == 'S' and not any([razao_social, nome_fantasia, cnpj, cnae, uf, situacao, simples, municipio_id, porte]):
                cur.execute("""
                    SELECT valor FROM c_estatisticas_totais 
                    WHERE categoria = 'mei' AND chave = 'S'
                """)
                res = cur.fetchone()
                if res:
                    total = res['valor']

            # Caso 5.1: combinacoes de UF/cidade/situacao/porte saem dos
            # agregados pre-calculados (instantaneo) em vez do COUNT de 6,4 M.
            if total is None and not any([razao_social, nome_fantasia, cnpj,
                                          cnae, simples, mei]) and (
                    uf or municipio_id or situacao_codigo is not None or porte):
                categoria = (estat_filtros.CAT_MUN if municipio_id
                             else estat_filtros.CAT_UF)
                onde = ['categoria = %s']
                params_agg = [categoria]
                if municipio_id:
                    onde.append("split_part(chave, '|', 2) = %s")
                    params_agg.append(str(municipio_id))
                    pos_sit, pos_porte = 3, 4
                else:
                    pos_sit, pos_porte = 2, 3
                if uf:
                    onde.append("split_part(chave, '|', 1) = %s")
                    params_agg.append(uf)
                if situacao_codigo is not None:
                    onde.append(f"split_part(chave, '|', {pos_sit}) = %s")
                    params_agg.append(str(situacao_codigo))
                if porte:
                    onde.append(f"split_part(chave, '|', {pos_porte}) = %s")
                    params_agg.append(str(porte))
                cur.execute(
                    "SELECT COALESCE(SUM(valor), 0) AS total "
                    "FROM c_estatisticas_totais WHERE " + " AND ".join(onde),
                    params_agg)
                total = int(cur.fetchone()['total'] or 0)

            # Fallback para buscas combinadas: com cache de 15 min e proteção de timeout de 800ms
            total_estimado = False
            if total is None:
                from django.core.cache import cache
                cache_key = 'cnt_' + hashlib.md5(
                    (f"{razao_social}|{nome_fantasia}|{cnpj}|{cnae}|{uf}|"
                     f"{situacao}|{simples}|{mei}|{municipio_id}").encode('utf-8')
                ).hexdigest()
                total_em_cache = cache.get(cache_key)

                if total_em_cache is not None:
                    total = total_em_cache
                else:
                    join_emp = ("LEFT JOIN c_empresas emp ON e.cnpj_basico = emp.cnpj_basico"
                                if (razao_social or porte) else "")
                    count_sql = f"""
                        SELECT COUNT(*) as total
                        FROM c_estabelecimentos e
                        {join_emp}
                        WHERE e.cd_matriz_filial = 1
                    """ + filtros_sql
                    count_params = list(filtros_params)

                    try:
                        cur.execute("SET LOCAL statement_timeout = 800")
                        cur.execute(count_sql, count_params)
                        resultado = cur.fetchone()
                        total = resultado['total'] if resultado else 0
                        cache.set(cache_key, total, 900)  # Salva por 15 min
                    except Exception:
                        # Se passou de 800ms (busca massiva), faz rollback limpo e não trava o usuário
                        conn.rollback()
                        total = 100000  # Define piso estimado para não ficar zero
                        total_estimado = True

            if total_estimado:
                total_paginas = 5000
            else:
                total_paginas = (total + limit - 1) // limit if total and total > 0 else 0

            # Campo "Ir para": pagina pedida sem cursor. Keyset nao pula N
            # paginas, entao este modo usa OFFSET (ver comentario abaixo).
            if not total_estimado and total_paginas and page > total_paginas:
                aviso = (f'A página {page} passa do fim ({total_paginas} '
                         'páginas); mostrando a última.')
                page = total_paginas
            if not total_paginas:
                page = 1
            pular = (page > 1 and not last_cnpj and not last_razao
                     and direction != 'prev' and not is_last_page)
            offset_salto = (page - 1) * limit if pular else 0

            # Salto por OFFSET custa caro sem a ordenacao saindo do indice: com
            # bitmap scan + Sort, uf=PR na pagina 5.000 passou de 25 s (medido
            # em 06/11/2026); forcando index scan fica ~1 s. Timeout de 8 s
            # protege o worker quando os filtros nao usam o indice de ordenacao
            # (ex.: razao social + UF), caso em que o salto e recusado.
            if pular:
                cur.execute("SET LOCAL statement_timeout = 8000")
                for opcao in ('enable_bitmapscan', 'enable_seqscan',
                              'enable_hashjoin', 'enable_mergejoin'):
                    cur.execute(f"SET LOCAL {opcao} = off")
            
            # ============================================================
            # 5. PAGINAÇÃO (KEYSET POR ORDENAÇÃO)
            # ============================================================
            resultados: list[Any] = []
            
# ============================================================
            # ----- ORDENAÇÃO POR RAZÃO SOCIAL (INNER JOIN + KEYSET) -----
            # ============================================================
            if ordem == 'razao_social':
                # Toda matriz possui cadastro em c_empresas: INNER JOIN permite usar idx_empresas_razao_cnpj
                sql = SQL_LISTA_RAZAO_SOCIAL + filtros_sql
                params = list(filtros_params)

                if is_last_page:
                    sql += " ORDER BY emp.razao_social DESC, e.cnpj_basico DESC, e.cnpj_ordem DESC, e.cnpj_dv DESC LIMIT %s"
                    params.append(limit)
                    cur.execute(sql, params)
                    resultados = cur.fetchall()
                    resultados = list(reversed(resultados))
                    has_next = False

                elif direction == 'prev':
                    if last_razao:
                        sql += " AND emp.razao_social < %s"
                        params.append(last_razao)

                    sql += " ORDER BY emp.razao_social DESC, e.cnpj_basico DESC, e.cnpj_ordem DESC, e.cnpj_dv DESC LIMIT %s"
                    params.append(limit + 1)
                    cur.execute(sql, params)
                    resultados = cur.fetchall()

                    if len(resultados) > limit:
                        has_next = True
                        resultados = resultados[:limit]
                    resultados = list(reversed(resultados))

                else:
                    if last_razao:
                        sql += " AND emp.razao_social > %s"
                        params.append(last_razao)

                    sql += " ORDER BY emp.razao_social, e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv LIMIT %s"
                    params.append(limit + 1)
                    resultados, recusou = consultar_com_salto(
                        cur, conn, sql, params, offset_salto, logger)
                    if recusou:
                        salto_recusado = page

                    if len(resultados) > limit:
                        has_next = True
                        resultados = resultados[:-1]

                if resultados:
                    last_razao_next = resultados[-1]['razao_social'] or ''
                    first_razao_prev = resultados[0]['razao_social'] or ''
                    last_cnpj_next = resultados[-1]['cnpj_completo']
                    first_cnpj_prev = resultados[0]['cnpj_completo']
            
            # ============================================================
            # ----- ORDENAÇÃO POR CNPJ (PADRÃO) -----
            # ============================================================
            else:
                sql = SQL_LISTA_CNPJ + filtros_sql
                params = list(filtros_params)
                
                if is_last_page:
                    sql += " ORDER BY e.cnpj_basico DESC, e.cnpj_ordem DESC, e.cnpj_dv DESC"
                    sql += " LIMIT %s"
                    params.append(limit)
                    cur.execute(sql, params)
                    resultados = cur.fetchall()
                    resultados = list(reversed(resultados))
                    has_next = False
                    
                elif direction == 'prev':
                    if last_cnpj and len(last_cnpj) == 14:
                        sql += " AND (e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv) < (%s, %s, %s)"
                        params.extend([last_cnpj[:8], last_cnpj[8:12], last_cnpj[12:14]])
                    elif last_cnpj:
                        sql += " AND (e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv) < %s"
                        params.append(last_cnpj)

                    sql += " ORDER BY e.cnpj_basico DESC, e.cnpj_ordem DESC, e.cnpj_dv DESC"
                    sql += " LIMIT %s"
                    params.append(limit + 1)
                    cur.execute(sql, params)
                    resultados = cur.fetchall()
                    
                    if len(resultados) > limit:
                        has_next = True
                        resultados = resultados[:limit]
                    resultados = list(reversed(resultados))
                    
                else:
                    if last_cnpj and len(last_cnpj) == 14:
                        sql += " AND (e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv) > (%s, %s, %s)"
                        params.extend([last_cnpj[:8], last_cnpj[8:12], last_cnpj[12:14]])
                    elif last_cnpj:
                        sql += " AND (e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv) > %s"
                        params.append(last_cnpj)

                    sql += " ORDER BY e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv"
                    sql += " LIMIT %s"
                    params.append(limit + 1)
                    resultados, recusou = consultar_com_salto(
                        cur, conn, sql, params, offset_salto, logger)
                    if recusou:
                        salto_recusado = page
                    
                    if len(resultados) > limit:
                        has_next = True
                        resultados = resultados[:-1]
                
                if resultados:
                    last_cnpj_next = resultados[-1]['cnpj_completo']
                    first_cnpj_prev = resultados[0]['cnpj_completo']
            
            if pular:
                # Volta ao plano normal para as consultas seguintes (filiais e
                # cidades), que sao pequenas e se beneficiam do plano padrao.
                for opcao in ('enable_bitmapscan', 'enable_seqscan',
                              'enable_hashjoin', 'enable_mergejoin'):
                    cur.execute(f"RESET {opcao}")
                cur.execute("RESET statement_timeout")

            # ============================================================
            # 6. QUANTAS FILIAIS CADA EMPRESA DA PAGINA TEM
            # Uma query para os 20 cnpj_basico da pagina (indice
            # idx_estabelecimentos_cnpj_basico): ~2 ms. Evita um LATERAL
            # por linha dentro das tres queries de listagem.
            # ============================================================
            filiais_por_basico: dict[str, int] = {}
            if resultados:
                basicos = sorted({linha['cnpj_completo'][:8] for linha in resultados})
                cur.execute("""
                    SELECT cnpj_basico,
                           count(*) FILTER (WHERE cd_matriz_filial <> 1) AS filiais
                      FROM c_estabelecimentos
                     WHERE cnpj_basico = ANY(%s)
                     GROUP BY cnpj_basico
                """, [basicos])
                filiais_por_basico = {
                    linha['cnpj_basico']: linha['filiais'] for linha in cur.fetchall()
                }

            empresas = list(resultados)
            for linha in empresas:
                # RealDictRow e dict: da para acrescentar a coluna calculada
                linha['total_filiais'] = filiais_por_basico.get(linha['cnpj_completo'][:8], 0)

            if salto_recusado:
                # O OFFSET estourou o timeout: a consulta ja foi repetida sem
                # ele (consultar_com_salto), entao a tela mostra a primeira
                # pagina - com o total certo - e explica o que houve.
                aviso = (f'A página {salto_recusado} fica longe demais para '
                         'esses filtros (a consulta passou de 8 s). Mostrando '
                         'a primeira página: use as setas ou refine a busca.')
                page = 1

    except Exception as e:
        logger.exception("Erro ao listar empresas: %s", e)
        if not offset_salto:
            total = 0
        else:
            # Nem o salto nem a repeticao sem OFFSET funcionaram: mantem o
            # total ja contado e avisa, em vez de zerar a tela.
            aviso = (f'Não foi possível abrir a página {page} agora. Use as '
                     'setas a partir da primeira página ou refine a busca.')
            page = 1
        empresas = []
        has_next = False
        last_cnpj_next = ''
        first_cnpj_prev = ''
        last_razao_next = ''
        first_razao_prev = ''
    finally:
        if conn:
            conn.close()
    
    context = {
        'empresas': empresas,
        'razao_social': razao_social,
        'nome_fantasia': nome_fantasia,
        'cnpj': cnpj,
        'uf': uf,
        'situacao': situacao,
        'simples': simples,
        'mei': mei,
        'municipio': municipio,
        'ordem': ordem,
        'total': total,
        'total_paginas': total_paginas,
        'exportacao_linhas': _linhas_exportacao(request, total)[0],
        'exportacao_amostra': _linhas_exportacao(request, total)[1],
        'page': page,
        'has_next': has_next,
        'has_previous': page > 1,
        'last_cnpj': last_cnpj_next,
        'first_cnpj': first_cnpj_prev,
        'last_razao': last_razao_next,
        'first_razao': first_razao_prev,
        'lista_ufs': LISTA_UFS,
        'lista_municipios': lista_municipios,
        'total_estimado': total_estimado,
        'cnae': cnae,
        'porte': porte,
        'pesquisa_usada': pesquisa_usada,
        'pesquisa_limite': pesquisa_limite,
        'aviso': aviso or ('💡 Use os filtros para buscar empresas específicas' if not any([razao_social, nome_fantasia, cnpj, cnae, uf, situacao, simples, mei, municipio_id]) else None),
    }
    
    if request.GET.get('parcial') == '1':
        from django.template.loader import render_to_string
        chips_html = render_to_string('core/_lista_chips.html', context, request)
        resultados_html = render_to_string('core/_lista_resultados.html',
                                           context, request)
        municipios = [{'cd_municipio': str(r['cd_municipio']),
                       'nome': r['nome']} for r in lista_municipios]
        resposta = JsonResponse({
            'chips': chips_html,
            'resultados': resultados_html,
            'municipios': municipios,
            'total': total,
            'total_estimado': bool(total_estimado),
            'page': page,
        })
    else:
        resposta = render(request, 'core/lista.html', context)
    # Grava o cookie do visitante tambem no caminho normal: sem isso cada
    # request sem cookie criava um visitante novo e o limite diario nunca somava.
    from exportacao.servicos import aplicar_cookie_visitante
    return aplicar_cookie_visitante(request, resposta)


def _params_proximidade(request, fracionario=False):
    """
    Le origem, raio, matrizes e situacao da querystring.

    Usado pela tela (/proximidade/) e pelo mapa (/proximidade/mapa/), para os
    dois responderem exatamente a mesma busca. Situacao desconhecida e
    ignorada (mesma nomenclatura da lista de empresas, SITUACOES).

    `fracionario=True` preserva raios menores que 1 km usados pelo mapa no
    zoom de rua (a tela continua com o slider inteiro).
    """
    origem_txt = request.GET.get('origem', '').strip()
    try:
        raio_bruto = float(request.GET.get('raio', RAIO_PADRAO_KM))
    except (TypeError, ValueError):
        raio_bruto = float(RAIO_PADRAO_KM)
    if fracionario:
        raio = max(0.1, min(RAIO_MAX_KM, raio_bruto))
    else:
        raio = max(RAIO_MIN_KM, min(RAIO_MAX_KM, int(raio_bruto)))

    situacao = request.GET.get('situacao', '').strip().upper()
    if situacao not in SITUACOES:
        situacao = ''
    # "Ativas" virou um campo separado da situacao (checkbox na tela). Para
    # nao quebrar links antigos (situacao=ATIVA) e exports, aceita os dois.
    if request.GET.get('ativas'):
        situacao = 'ATIVA'

    # Primeira visita (sem querystring) ja vem com "somente matrizes" marcado.
    somente_matrizes = ('matrizes' in request.GET) if request.GET else True
    return origem_txt, raio, somente_matrizes, situacao


RE_UF_PROXIMIDADE = re.compile(r'^[A-Z]{2}$')


def _parse_capital(valor):
    """'500000' / '500.000' / '500.000,00' -> float; invalido -> None."""
    if not valor:
        return None
    texto = re.sub(r'[^\d,.]', '', str(valor))
    if not texto:
        return None
    # Ponto como separador de milhar; virgula como decimal (pt-BR).
    if ',' in texto:
        texto = texto.replace('.', '').replace(',', '.')
    else:
        texto = texto.replace('.', '')
    try:
        numero = float(texto)
    except ValueError:
        return None
    return numero if numero > 0 else None


def filtros_proximidade(request):
    """
    Filtros da /proximidade/ alem de origem/raio/situacao/matrizes.

    Atividade aceita a KB de categorias ("metalurgicas", "clinicas medicas e
    odontologicas", "supermercados e padarias") ou um codigo CNAE de 6/7
    digitos. Devolve faixas/cnaes prontos para o motor filtrado.
    """
    from core.cnae_atividade import resolver_atividade

    atividade = (request.GET.get('atividade') or '').strip()
    uf = (request.GET.get('uf') or '').strip().upper()
    if not RE_UF_PROXIMIDADE.match(uf):
        uf = ''

    try:
        idade = int(float(request.GET.get('idade') or 0))
    except (TypeError, ValueError):
        idade = 0
    idade = max(0, min(100, idade)) or None

    capital = _parse_capital(request.GET.get('capital'))
    capital_max = _parse_capital(request.GET.get('capital_max'))

    def _inteiro(nome, minimo=0, maximo=1000000):
        bruto = request.GET.get(nome)
        if bruto is None or str(bruto).strip() == '':
            return None
        try:
            valor = int(float(bruto))
        except (TypeError, ValueError):
            return None
        if valor < minimo or valor > maximo:
            return None
        return valor

    def _flag(nome):
        return str(request.GET.get(nome) or '').strip().lower() in (
            '1', 's', 'sim', 'true', 'on')

    municipio = _inteiro('municipio', 1, 9999999)
    natureza = _inteiro('natureza', 1, 9999)
    porte = _inteiro('porte', 1, 9)
    simples = request.GET.get('simples', '').strip().upper()
    simples = simples if simples in ('S', 'N') else ''
    mei = request.GET.get('mei', '').strip().upper()
    mei = mei if mei in ('S', 'N') else ''
    telefone = _flag('telefone')
    email = _flag('email')
    socio_pj = _flag('socio_pj')
    sit_esp = _flag('sit_esp')
    filiais = _flag('filiais')
    socios_min = _inteiro('socios_min', 0, 100000)
    socios_max = _inteiro('socios_max', 0, 100000)
    if socios_min is not None and socios_max is not None and socios_min > socios_max:
        socios_min, socios_max = socios_max, socios_min

    filtro_cnae = {'categorias': [], 'faixas': [], 'cnaes': [], 'rotulo': ''}
    erro = ''
    if atividade:
        filtro_cnae = resolver_atividade(atividade)
        if filtro_cnae['categorias']:
            filtro_cnae['fonte'] = filtro_cnae.get('fonte') or 'kb'
            filtro_cnae['score'] = filtro_cnae.get('score', 1.0)
        if not (filtro_cnae['categorias'] or filtro_cnae['cnaes']):
            # resolver_atividade ja tratou KB/codigo/alias; falta o fallback
            # textual/vetorial (mesma regra do SQL).
            try:
                filtro_fallback = _resolver_atividade_fallback_pagina(
                    atividade)
                if filtro_fallback['cnaes']:
                    filtro_cnae = {
                        'categorias': [],
                        'faixas': [],
                        'cnaes': filtro_fallback['cnaes'],
                        'rotulo': filtro_fallback['rotulo'],
                        'fonte': filtro_fallback.get('fonte') or 'iliKe',
                        'score': filtro_fallback.get('score'),
                    }
            except Exception:
                logger.exception(
                    'Falha no fallback de atividade da proximidade')
            if not (filtro_cnae['categorias'] or filtro_cnae['cnaes']):
                erro = (
                    f'Atividade "{atividade}" não reconhecida. Use uma das '
                    'categorias (metalúrgicas, clínicas médicas e '
                    'odontológicas, transportadoras, supermercados, '
                    'padarias, postos, indústrias) ou um código CNAE de '
                    '6/7 dígitos.'
                )

    filtrado = bool(filtro_cnae['faixas'] or filtro_cnae['cnaes']
                    or uf or idade or capital or capital_max or municipio
                    or simples or mei or natureza or porte or telefone
                    or email or socio_pj or sit_esp or filiais
                    or socios_min is not None or socios_max is not None)

    rotulos = []
    if filtro_cnae['rotulo']:
        rotulos.append(filtro_cnae['rotulo'])
    if uf:
        rotulos.append(f'UF {uf}')
    if idade:
        rotulos.append(f'abertas há mais de {idade} ano(s)')
    if capital:
        rotulos.append(
            'capital acima de R$ '
            + f'{int(capital):,}'.replace(',', '.'))
    if capital_max:
        rotulos.append('capital até R$ ' + f'{int(capital_max):,}'.replace(',', '.'))
    if municipio:
        rotulos.append(f'município {municipio}')
    if simples:
        rotulos.append('Simples: ' + simples)
    if mei:
        rotulos.append('MEI: ' + mei)
    if natureza:
        rotulos.append(f'natureza jurídica {natureza}')
    if porte:
        rotulos.append(f'porte {porte}')
    if telefone:
        rotulos.append('com telefone')
    if email:
        rotulos.append('com e-mail')
    if socio_pj:
        rotulos.append('com sócio PJ')
    if sit_esp:
        rotulos.append('com situação especial')
    if filiais:
        rotulos.append('com filiais')
    if socios_min is not None or socios_max is not None:
        rotulos.append(f'sócios {socios_min or 0}..{socios_max if socios_max is not None else "∞"}')

    if atividade and not getattr(request, '_atividade_logged', False):
        from chat.atividade_log import registrar_atividade
        from chat.models import AtividadeLog
        registrar_atividade(
            atividade,
            filtro_cnae,
            AtividadeLog.ORIGEM_PAGINA,
            usuario=(request.user
                     if getattr(getattr(request, 'user', None),
                               'is_authenticated', False) else None),
        )
        request._atividade_logged = True

    return {
        'atividade': atividade,
        'uf': uf,
        'idade': idade,
        'capital': capital,
        'capital_max': capital_max,
        'municipio': municipio,
        'simples': simples,
        'mei': mei,
        'natureza': natureza,
        'porte': porte,
        'telefone': telefone,
        'email': email,
        'socio_pj': socio_pj,
        'sit_esp': sit_esp,
        'filiais': filiais,
        'socios_min': socios_min,
        'socios_max': socios_max,
        'faixas': filtro_cnae['faixas'],
        'cnaes': filtro_cnae['cnaes'],
        'categorias': filtro_cnae['categorias'],
        'rotulo_cnae': filtro_cnae['rotulo'],
        'erro': erro,
        'filtrado': filtrado,
        'rotulo_filtros': ' · '.join(rotulos),
    }


_TIPOS_LOGRADOURO = (
    'RUA', 'AVENIDA', 'AV ', 'ALAMEDA', 'TRAVESSA', 'TV ', 'ESTRADA',
    'RODOVIA', 'PRACA', 'LARGO', 'SERVIDAO', 'VIA ', 'VIELA', 'BECO',
    'CAMINHO', 'PASSAGEM', 'MARGINAL', 'ACESSO',
)


def _logradouro_com_tipo(linha):
    """Completa o tipo que a RFB as vezes omite, usando o logradouro do CEP."""
    logradouro = (linha.get('logradouro') or '').strip()
    cep_log = (linha.get('cep_logradouro') or '').strip()
    if not logradouro or not cep_log or linha.get('cep_generico'):
        return logradouro
    import unicodedata

    def norm(txt):
        txt = unicodedata.normalize('NFKD', txt).encode('ascii', 'ignore').decode()
        return ' '.join(''.join(c if c.isalnum() else ' ' for c in txt).upper().split())

    nome = norm(logradouro)
    cep_nome = norm(cep_log)
    if (not any(logradouro.upper().startswith(t) for t in _TIPOS_LOGRADOURO)
            and cep_nome.endswith(nome)):
        return cep_log
    return logradouro


def _endereco_curto(linha):
    """Endereco de uma linha da proximidade, curto, para o balao do mapa."""
    endereco = _logradouro_com_tipo(linha)
    numero = (linha.get('numero') or '').strip()
    bairro = (linha.get('bairro') or '').strip()
    if endereco and numero:
        endereco = f'{endereco}, {numero}'
    elif numero:
        endereco = numero
    if bairro:
        endereco = f'{endereco} - {bairro}' if endereco else bairro
    if not endereco:
        municipio = (linha.get('municipio_nome') or '').strip()
        uf = (linha.get('uf') or '').strip()
        endereco = f'{municipio}/{uf}' if municipio and uf else municipio
    return endereco[:80]


def _resolver_ordem(cur, pedida):
    """
    Ordem efetiva da lista: 'endereco' (padrao) ou 'cep'.

    `ordem=endereco` e o padrao quando `c_estab_geo` E `c_ceps_folga` existem
    (sem a folga a janela da ordem por endereco nao garante o corte). `ordem=cep`
    forca a ordem por CEP, que e mais barata e mantem o campo "Ir para".
    """
    if pedida == 'cep':
        return 'cep'
    if (tem_tabela_total(cur, 'c_estab_geo')
            and tem_tabela_total(cur, 'c_ceps_folga')):
        return 'endereco'
    return 'cep'


def _ufs_do_mapa(cur, latitude, longitude, raio_km):
    """
    UFs cujo retangulo encosta na caixa do raio (para carregar o BC250).

    O fundo do mapa e servido por UF (static/mapa/*.geojson); perto de divisa o
    raio pega mais de uma, entao o retorno e uma lista. Sem a tabela de
    municipios, devolve vazio (o mapa fica so com pontos e raio).
    """
    caixa = caixa_geografica(latitude, longitude, raio_km)
    try:
        cur.execute('SELECT uf, min(latitude) lat_min, max(latitude) lat_max, '
                    '       min(longitude) lon_min, max(longitude) lon_max '
                    '  FROM c_municipios_geo GROUP BY uf')
        linhas = cur.fetchall()
    except Exception:
        return []
    ufs = []
    for linha in linhas:
        # municipio sem UF ou sem coordenada (existe 1 grupo NULL) nao entra
        if (not linha['uf'] or linha['lat_max'] is None or linha['lon_max'] is None
                or linha['lat_min'] is None or linha['lon_min'] is None):
            continue
        if (float(linha['lat_max']) >= caixa['lat_min']
                and float(linha['lat_min']) <= caixa['lat_max']
                and float(linha['lon_max']) >= caixa['lon_min']
                and float(linha['lon_min']) <= caixa['lon_max']):
            ufs.append(linha['uf'])
    return sorted(ufs)


def _aplicar_endereco_geo(cur, linhas):
    """
    Troca, nas linhas da pagina, a coordenada do CEP pela do endereco.

    A coordenada do endereco vem do CNEFE 2022 (ProjetoCargaDados:
    `carregar_enderecos_cnefe`) e fica em `c_estab_geo`. Sem a tabela nada
    muda: a tela continua usando o centroide do CEP, como sempre. O `km` da
    linha NAO muda - ele e do CEP, e a ordenacao/keyset dependem disso; quem
    ganha precisao e o ponto do mapa.
    """
    for linha in linhas:
        linha['geo_precisao'] = None
    if not linhas or not tem_tabela_total(cur, 'c_estab_geo'):
        return

    cnpjs = [linha['cnpj_completo'] for linha in linhas]
    cur.execute('SELECT cnpj_completo, latitude, longitude, precisao '
                '  FROM c_estab_geo WHERE cnpj_completo = ANY(%s)', [cnpjs])
    achados = {r['cnpj_completo']: r for r in cur.fetchall()}
    for linha in linhas:
        achado = achados.get(linha['cnpj_completo'])
        if not achado:
            continue
        linha['latitude'] = achado['latitude']
        linha['longitude'] = achado['longitude']
        linha['geo_precisao'] = achado['precisao']


def proximidade(request):
    """
    Estabelecimentos num raio de X km de um ponto.

    A origem pode ser CNPJ, CEP, cidade ("Joinville/SC"), endereco
    ("Rua do Principe, 500, Joinville/SC") ou coordenada ("-26.3,-48.8");
    ver core/proximidade.py. A paginacao e keyset por (km, cnpj): o avanco usa
    o cursor da ultima linha e o retorno usa a pilha de cursores em `hist`,
    entao nao existe OFFSET.
    """
    from exportacao.servicos import aplicar_cookie_visitante, registrar_uso
    estado = registrar_uso(request, 'proximidade')
    if not estado['permitido']:
        resposta = render(request, 'exportacao/bloqueado.html', {
            'motivo': 'limite',
            'mensagem': (f"Você usou {estado['usados']} de {estado['limite']} "
                         "consultas de proximidade hoje. Crie uma conta gratuita "
                         "ou compre créditos para não ter limite."),
        }, status=429)
        return aplicar_cookie_visitante(request, resposta)
    pesquisa_usada, pesquisa_limite = estado['usados'], estado['limite']

    origem_txt, raio, somente_matrizes, situacao = _params_proximidade(request)
    modo_raio_endereco = request.GET.get('raio_endereco') == '1'
    filtros = filtros_proximidade(request)
    filtrado = filtros['filtrado'] and not filtros['erro']
    # Teto da lista: o chat pode pedir "10 mais proximos" e o link traz
    # limite=10; sem isso a pagina mostrava sempre LIMITE_PAGINA (20).
    try:
        limite_pagina = int(request.GET.get('limite') or LIMITE_PAGINA)
    except (TypeError, ValueError):
        limite_pagina = LIMITE_PAGINA
    limite_pagina = max(1, min(limite_pagina, 2000))
    pergunta_chat = (request.GET.get('pergunta') or '').strip()[:500]
    resposta_chat = (request.GET.get('resposta') or '').strip()[:600]
    ordem_pedida = request.GET.get('ordem', '').strip().lower()
    # Padrao = endereco; so decidimos de verdade dentro da conexao, quando da
    # para checar se c_estab_geo/c_ceps_folga existem (sem elas, cep).
    ordem = 'cep'
    tem_endereco = False

    depois_km = request.GET.get('depois_km', '').strip()
    depois_cnpj = request.GET.get('depois_cnpj', '').strip()
    hist = hist_de_texto(request.GET.get('hist', ''))

    # Pagina pedida no campo "Ir para" (salto absoluto): o cursor nao vem da
    # querystring, e calculado em cursor_para_pagina.
    try:
        pagina_pedida = int(request.GET.get('page', '').strip())
    except (TypeError, ValueError):
        pagina_pedida = 0
    # Paginas ja navegadas antes desta (so existe depois de um salto): mantem
    # "Pagina X" correto enquanto o usuario usa as setas.
    try:
        pbase = int(request.GET.get('pbase', '').strip())
    except (TypeError, ValueError):
        pbase = 0
    pbase = max(0, pbase)

    # Cursor do keyset que abriu esta pagina (None = primeira pagina).
    depois = None
    if depois_km and len(depois_cnpj) == 14:
        try:
            depois = (float(depois_km), depois_cnpj)
        except ValueError:
            depois = None

    origem = None
    erro = None
    aviso = None
    resultados: list[Any] = []
    tem_mais = False
    total = None
    ufs_mapa: list[str] = []

    if origem_txt:
        conn = None
        try:
            conn = get_postgres_connection()
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                origem, erro = resolver_origem(cur, origem_txt)
                if filtros['erro']:
                    erro = filtros['erro']
                    origem = None
                if origem:
                    ordem = _resolver_ordem(cur, ordem_pedida)
                    if modo_raio_endereco:
                        ordem = 'endereco'
                    elif ordem == 'endereco' and origem.get('tipo') != 'endereco':
                        # Ordem por endereco so' faz sentido quando a origem e'
                        # um logradouro. Cidade/CEP/CNPJ/coordenada ficam na
                        # ordem por CEP, muito mais barata (Curitiba 10 km
                        # expirava no endereco e custava +6 s no fallback).
                        ordem = 'cep'
                    tem_endereco = ordem == 'endereco'
                    # "Ir para" usa a tabela agregada por CEP, que nao conhece
                    # filtros de CNAE/data/capital; no modo filtrado so setas.
                    if pagina_pedida > 1 and (filtrado or ordem == 'endereco'):
                        aviso = ('O salto direto de página existe só sem filtros e '
                                 'na ordem por CEP; use as setas para avançar.')
                        pagina_pedida = 0
                    if not filtrado and ordem == 'cep' and pagina_pedida > 1:
                        salto = cursor_para_pagina(
                            cur, origem['latitude'], origem['longitude'],
                            raio, somente_matrizes, pagina_pedida,
                            situacao=SITUACOES[situacao] if situacao else None,
                        )
                        if isinstance(salto, tuple):
                            depois = salto
                            hist = []
                            pbase = pagina_pedida - 1
                        else:
                            # Sem cursor, o salto nao vale: volta ao comeco.
                            hist = []
                            pbase = 0
                            if salto == PAGINA_ALEM_DO_FIM:
                                aviso = (f'A página {pagina_pedida} passa do '
                                         'fim desta busca; mostrando a '
                                         'primeira página.')
                            elif salto == PAGINA_SEM_TABELA:
                                aviso = ('Sem a tabela de contagem por CEP não '
                                         'dá para ir direto a uma página.')
                    if filtrado:
                        if modo_raio_endereco:
                            resultados, tem_mais, total = buscar_proximos_filtrado_raio_endereco(
                                cur, origem['latitude'], origem['longitude'],
                                raio,
                                limite=limite_pagina,
                                situacao=SITUACOES[situacao] if situacao else None,
                                matrizes=somente_matrizes,
                                faixas_cnae=filtros['faixas'],
                                cnaes=filtros['cnaes'],
                                uf=filtros['uf'],
                                dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                                 if filtros['idade'] else None),
                                capital_min=filtros['capital'],
                                extras=filtros,
                                depois=depois,
                            )
                        else:
                            usou_pontos = False
                            if tem_tabela_total(cur, 'c_mapa_pontos_cnae'):
                                try:
                                    resultados, tem_mais, total = buscar_proximos_pontos_cnae(
                                        cur, origem['latitude'], origem['longitude'],
                                        raio,
                                        limite=limite_pagina,
                                        situacao=SITUACOES[situacao] if situacao else None,
                                        matrizes=somente_matrizes,
                                        faixas_cnae=filtros['faixas'],
                                        cnaes=filtros['cnaes'],
                                        uf=filtros['uf'],
                                        dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                                         if filtros['idade'] else None),
                                        capital_min=filtros['capital'],
                                        extras=filtros,
                                        depois=depois,
                                    )
                                    usou_pontos = True
                                except psycopg2.Error:
                                    logger.exception(
                                        'Tabela de pontos falhou na pagina; '
                                        'usando motor antigo')
                                    try:
                                        conn.rollback()
                                    except Exception:
                                        pass
                            if usou_pontos:
                                pass
                            else:
                              try:
                                resultados, tem_mais, total = buscar_proximos_filtrado(
                                    cur, origem['latitude'], origem['longitude'],
                                    raio,
                                    limite=limite_pagina,
                                    situacao=SITUACOES[situacao] if situacao else None,
                                    matrizes=somente_matrizes,
                                    faixas_cnae=filtros['faixas'],
                                    cnaes=filtros['cnaes'],
                                    uf=filtros['uf'],
                                    dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                                     if filtros['idade'] else None),
                                    capital_min=filtros['capital'],
                                    depois=depois,
                                    usar_endereco=tem_endereco,
                                    ordenar_por_endereco=tem_endereco,
                                )
                              except psycopg2.errors.QueryCanceled:
                                conn.rollback()
                                logger.warning(
                                    'Busca filtrada por endereco expirou; '
                                    'refazendo pelo CEP')
                                ordem = 'cep'
                                tem_endereco = False
                                modo_raio_endereco = False
                                aviso = ('A ordenação pelo endereço demorou '
                                         'nesta busca; mostrando pelo CEP.')
                                resultados, tem_mais, total = buscar_proximos_filtrado(
                                    cur, origem['latitude'], origem['longitude'],
                                    raio,
                                    limite=limite_pagina,
                                    situacao=SITUACOES[situacao] if situacao else None,
                                    matrizes=somente_matrizes,
                                    faixas_cnae=filtros['faixas'],
                                    cnaes=filtros['cnaes'],
                                    uf=filtros['uf'],
                                    dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                                     if filtros['idade'] else None),
                                    capital_min=filtros['capital'],
                                    depois=depois,
                                    usar_endereco=False,
                                    ordenar_por_endereco=False,
                                )
                                _aplicar_endereco_geo(cur, resultados)
                            if not tem_endereco:
                                _aplicar_endereco_geo(cur, resultados)
                    else:
                        usou_pontos = False
                        # Sem filtro de perfil (situacao/matrizes apenas):
                        # o CEP agregado responde em ~0,2 s para raios ate
                        # ~50 km. Para raio grande a varredura por CEP estoura;
                        # ai usa a tabela de pontos sem COUNT (contar=False).
                        usar_pontos = raio >= 50
                        if usar_pontos and tem_tabela_total(cur, 'c_mapa_pontos_cnae'):
                            try:
                                resultados, tem_mais, total = buscar_proximos_pontos_sem_cnae(
                                    cur, origem['latitude'], origem['longitude'],
                                    raio, limite=limite_pagina,
                                    situacao=SITUACOES[situacao] if situacao else None,
                                    matrizes=somente_matrizes,
                                    depois=depois,
                                    contar=(raio < 50),
                                )
                                usou_pontos = True
                                tem_endereco = False
                                ordem = 'cep'
                            except psycopg2.Error:
                                logger.warning(
                                    'Pontos para raio grande expiraram; '
                                    'usando motor antigo')
                                try:
                                    conn.rollback()
                                except Exception:
                                    pass
                        if not usou_pontos:
                            if ordem == 'endereco':
                                try:
                                    resultados, tem_mais, total = buscar_proximos_endereco(
                                        cur, origem['latitude'], origem['longitude'],
                                        raio, somente_matrizes, depois,
                                        situacao=SITUACOES[situacao] if situacao else None,
                                    )
                                except psycopg2.errors.QueryCanceled:
                                    conn.rollback()
                                    logger.warning(
                                        'Busca por endereco expirou; '
                                        'refazendo pelo CEP')
                                    ordem = 'cep'
                                    tem_endereco = False
                                    aviso = ('A ordenação pelo endereço demorou '
                                             'nesta busca; mostrando pelo CEP.')
                                    resultados, tem_mais, total = buscar_proximos(
                                        cur, origem['latitude'], origem['longitude'],
                                        raio, somente_matrizes, depois,
                                        situacao=SITUACOES[situacao] if situacao else None,
                                    )
                                    _aplicar_endereco_geo(cur, resultados)
                            else:
                                resultados, tem_mais, total = buscar_proximos(
                                    cur, origem['latitude'], origem['longitude'],
                                    raio, somente_matrizes, depois,
                                    situacao=SITUACOES[situacao] if situacao else None,
                                )
                                _aplicar_endereco_geo(cur, resultados)
                    ufs_mapa = _ufs_do_mapa(cur, origem['latitude'],
                                             origem['longitude'], raio)
        except Exception as e:
            logger.exception("Erro na busca por proximidade: %s", e)
            erro = 'Não foi possível consultar a base agora. Tente novamente.'
        finally:
            if conn:
                conn.close()

        registrar_acesso(
            request,
            TIPO_LISTA_EMPRESAS,
            f'proximidade: {origem_txt} raio={raio}km '
            f'{"matrizes" if somente_matrizes else "todos"}'
            f'{(" situacao=" + situacao) if situacao else ""}'
            f'{(" filtros=" + filtros["rotulo_filtros"]) if filtros["rotulo_filtros"] else ""}',
        )

    # Paginacao keyset: pagina atual = len(hist) + 1; cada token do hist e o
    # cursor que abriu uma pagina anterior ('-' = comeco). `pbase` e o numero
    # de paginas antes do primeiro item do hist (so existe apos um salto).
    def _params_filtros(params):
        if filtros['atividade']:
            params['atividade'] = filtros['atividade']
        if filtros['uf']:
            params['uf'] = filtros['uf']
        if filtros['idade']:
            params['idade'] = filtros['idade']
        if filtros['capital']:
            params['capital'] = int(filtros['capital'])
        for chave in ('capital_max', 'municipio', 'simples', 'mei',
                      'natureza', 'porte', 'socios_min', 'socios_max'):
            if filtros.get(chave) not in (None, '', 0):
                params[chave] = filtros[chave]
        for chave in ('telefone', 'email', 'socio_pj', 'sit_esp', 'filiais'):
            if filtros.get(chave):
                params[chave] = '1'
        # Mantem o painel "Consulta feita no chat" ao paginar/trocar a ordem.
        if pergunta_chat:
            params['pergunta'] = pergunta_chat
        if resposta_chat:
            params['resposta'] = resposta_chat
        return params

    def montar_link(novo_hist, cursor, base=None):
        params = {'origem': origem_txt, 'raio': raio}
        if somente_matrizes:
            params['matrizes'] = '1'
        if situacao:
            params['situacao'] = situacao
        if ordem == 'endereco':
            params['ordem'] = 'endereco'
        if modo_raio_endereco:
            params['raio_endereco'] = '1'
        _params_filtros(params)
        if novo_hist:
            params['hist'] = hist_para_texto(novo_hist)
        if cursor:
            params['depois_km'] = km_para_texto(cursor[0])
            params['depois_cnpj'] = cursor[1]
        base = pbase if base is None else base
        if base:
            params['pbase'] = base
        return '?' + urlencode(params)

    def montar_link_pagina(numero):
        """Salto absoluto: a view recalcula o cursor para a pagina pedida."""
        params = {'origem': origem_txt, 'raio': raio}
        if somente_matrizes:
            params['matrizes'] = '1'
        if situacao:
            params['situacao'] = situacao
        if ordem == 'endereco':
            params['ordem'] = 'endereco'
        if modo_raio_endereco:
            params['raio_endereco'] = '1'
        _params_filtros(params)
        if numero > 1:
            params['page'] = numero
        return '?' + urlencode(params)

    # Alternar a ordenacao volta para a primeira pagina (os cursores das duas
    # ordens nao sao intercambiaveis).
    params_ordem = {'origem': origem_txt, 'raio': raio}
    if somente_matrizes:
        params_ordem['matrizes'] = '1'
    if situacao:
        params_ordem['situacao'] = situacao
    params_ordem['ordem'] = 'cep' if ordem == 'endereco' else 'endereco'
    if modo_raio_endereco:
        params_ordem['raio_endereco'] = '1'
    _params_filtros(params_ordem)
    link_ordem = '?' + urlencode(params_ordem)
    rotulo_ordem = ('Distância pelo CEP' if ordem == 'endereco'
                    else 'Distância pelo endereço')
    params_raio = {k: v for k, v in params_ordem.items() if k != 'ordem'}
    if modo_raio_endereco:
        params_raio['raio_endereco'] = '1'
        link_raio_endereco = '?' + urlencode(params_raio)
        rotulo_raio_endereco = 'Voltar ao raio pelo CEP'
    else:
        params_raio['raio_endereco'] = '1'
        link_raio_endereco = '?' + urlencode(params_raio)
        rotulo_raio_endereco = 'Testar raio pelo endereço'

    pagina = pbase + len(hist) + 1
    link_primeira = montar_link_pagina(1)
    if hist:
        link_anterior = montar_link(hist[:-1], cursor_do_token(hist[-1]))
    elif pagina > 1:
        # Veio de um salto (hist vazio): voltar tambem e um salto.
        link_anterior = montar_link_pagina(pagina - 1)
    else:
        link_anterior = None

    link_proxima = None
    if tem_mais and resultados:
        ultima = resultados[-1]
        cursor_atual = (float(ultima['km']), ultima['cnpj_completo'])
        # Guarda contra loop: se o cursor nao andou (mesma ultima linha da
        # pagina que a abriu), nao ofereca "proxima" - o usuario cairia na
        # mesma pagina para sempre, com o contador subindo.
        if cursor_atual != depois:
            link_proxima = montar_link(hist + [token_cursor(depois)], cursor_atual)

    total_paginas = None
    if total is not None:
        total_paginas = max(1, math.ceil(int(total) / LIMITE_PAGINA))

    # Mapa (Leaflet + tiles do OSM): os pontos saem das linhas que a busca ja
    # devolveu (latitude/longitude e km vem do CEP), entao nao ha query nova.
    # A camada de densidade do raio e carregada depois, sob demanda, por
    # proximidade_mapa().
    mapa_dados = None
    if (origem and origem.get('latitude') is not None
            and origem.get('longitude') is not None):
        pontos = []
        for linha in resultados:
            latitude = linha.get('latitude')
            longitude = linha.get('longitude')
            if latitude is None or longitude is None:
                continue
            pontos.append({
                'lat': round(float(latitude), 5),
                'lon': round(float(longitude), 5),
                'lat_endereco': (round(float(linha['latitude_endereco']), 5)
                                 if linha.get('latitude_endereco') is not None else None),
                'lon_endereco': (round(float(linha['longitude_endereco']), 5)
                                 if linha.get('longitude_endereco') is not None else None),
                'precisao_endereco': linha.get('precisao_endereco') or None,
                'km': round(float(linha['km']), 2),
                'cnpj': linha['cnpj_completo'],
                'nome': (linha.get('nm_fantasia') or linha.get('razao_social')
                         or linha['cnpj_completo'])[:60],
                'razao': (linha.get('razao_social') or '')[:60],
                'endereco': _endereco_curto(linha),
                'precisao': linha.get('geo_precisao'),
                'url': reverse('core:detalhe', args=[linha['cnpj_completo']]),
            })
        mapa_dados = {
            'origem': {
                'lat': float(origem['latitude']),
                'lon': float(origem['longitude']),
                'rotulo': origem['rotulo'],
                'cnpj': origem.get('cnpj'),
            },
            'raio': raio,
            'pontos': pontos,
            'ufs': ufs_mapa,
            'filtrado': filtrado,
        }

    lista_naturezas_filtro = []
    try:
        conn_aux = get_postgres_connection()
        with conn_aux.cursor() as cur_aux:
            cur_aux.execute(
                'SELECT cd_nat_juridica, nat_juridica FROM c_naturezas '
                'ORDER BY nat_juridica')
            lista_naturezas_filtro = cur_aux.fetchall()
            if filtros.get('municipio'):
                cur_aux.execute(
                    'SELECT nome, uf FROM c_municipios_geo '
                    'WHERE cd_municipio = %s', [filtros['municipio']])
                mun = cur_aux.fetchone()
                if mun:
                    rotulo = f'município {mun[0]}/{mun[1]}'
                    filtros['rotulo_filtros'] = filtros['rotulo_filtros'].replace(
                        f"município {filtros['municipio']}", rotulo)
    except Exception:
        logger.exception('Falha ao carregar listas de filtros da proximidade')
    finally:
        try:
            conn_aux.close()
        except Exception:
            pass

    context = {
        'origem_txt': origem_txt,
        'origem': origem,
        'erro': erro,
        'aviso': aviso,
        'raio': raio,
        'raio_min': RAIO_MIN_KM,
        'raio_max': RAIO_MAX_KM,
        'raio_opcoes': [1, 2, 5, 10, 20, 50, 100],
        'somente_matrizes': somente_matrizes,
        'situacao': situacao,
        'situacoes': SITUACOES_ROTULOS,
        'lista_ufs': LISTA_UFS,
        'lista_naturezas_filtro': lista_naturezas_filtro,
        'ativas': situacao == 'ATIVA',
        'resultados': resultados,
        'tem_mais': tem_mais,
        'total': total,
        'mapa_dados': mapa_dados,
        'ordem': ordem,
        'ordem_endereco': ordem == 'endereco',
        'link_ordem': link_ordem,
        'rotulo_ordem': rotulo_ordem,
        'modo_raio_endereco': modo_raio_endereco,
        'link_raio_endereco': link_raio_endereco,
        'rotulo_raio_endereco': rotulo_raio_endereco,
        'tem_endereco': tem_endereco,
        'pagina': pagina,
        'total_paginas': total_paginas,
        'exportacao_linhas': _linhas_exportacao(request, total)[0],
        'exportacao_amostra': _linhas_exportacao(request, total)[1],
        'pesquisa_usada': pesquisa_usada,
        'pesquisa_limite': pesquisa_limite,
        'link_primeira': link_primeira,
        'link_anterior': link_anterior,
        'link_proxima': link_proxima,
        'filtros': filtros,
        'filtrado': filtrado,
        'filtros_rotulo': filtros['rotulo_filtros'],
        'pergunta_chat': pergunta_chat,
        'resposta_chat': resposta_chat,
    }
    return render(request, 'core/proximidade.html', context)


def proximidade_busca_empresa(request):
    """Busca por nome/CNPJ para localizar uma empresa no mapa da proximidade.

    Procura em c_empresas (trigram) ou CNPJ, resolve a matriz e devolve ate 20
    resultados. Se lat/lon forem enviados, ordena pela distancia a origem
    (para "josiane cristina" priorizar a Josiane do recorte, nao outra do pais).
    """
    q = (request.GET.get('q') or '').strip()
    if len(q) < 2:
        return JsonResponse({'resultados': []})
    q = q[:80]
    digitos = ''.join(c for c in q if c.isdigit())
    try:
        lat_origem = float(request.GET.get('lat'))
        lon_origem = float(request.GET.get('lon'))
    except (TypeError, ValueError):
        lat_origem = lon_origem = None
    try:
        raio_filtro = float(request.GET.get('raio')) if request.GET.get('raio') else None
    except (TypeError, ValueError):
        raio_filtro = None

    def distancia_km(lat1, lon1, lat2, lon2):
        from math import radians, sin, cos, asin, sqrt
        dlat = radians(lat2 - lat1)
        dlon = radians(lon2 - lon1)
        a = (sin(dlat / 2) ** 2
             + cos(radians(lat1)) * cos(radians(lat2))
             * sin(dlon / 2) ** 2)
        return 6371 * 2 * asin(sqrt(a))

    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if len(digitos) >= 8:
                filtro = 'e.cnpj_basico = %s'
                params = [digitos[:8]]
                if len(digitos) >= 14:
                    filtro += ' AND e.cnpj_ordem = %s AND e.cnpj_dv = %s'
                    params.extend([digitos[8:12], digitos[12:14]])
                cur.execute(f"""
                    SELECT e.cnpj_basico
                      FROM c_estabelecimentos e
                     WHERE e.cd_matriz_filial = 1 AND {filtro}
                     LIMIT 20
                """, params)
                bases = [r['cnpj_basico'] for r in cur.fetchall()]
            else:
                like = f'%{q}%'
                # Sem ORDER BY similarity: ordenar todos os matches custava
                # ~58 s com termo comum (COMERCIO). O LIMIT 200 para cedo no
                # indice GIN (medido: 1,4 s); a relevancia vem da distancia
                # a origem, aplicada depois nesta view.
                cur.execute("""
                    SELECT cnpj_basico
                      FROM c_empresas
                     WHERE razao_social ILIKE %s
                     LIMIT 200
                """, [like])
                bases = [r['cnpj_basico'] for r in cur.fetchall()]

            resultados = []
            if bases:
                cur.execute("""
                    SELECT e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
                           e.nm_fantasia, emp.razao_social,
                           g.latitude AS latitude_endereco,
                           g.longitude AS longitude_endereco,
                           c.latitude AS latitude_cep,
                           c.longitude AS longitude_cep,
                           CASE WHEN g.latitude IS NOT NULL THEN g.precisao
                                ELSE 'cep' END AS precisao
                      FROM c_estabelecimentos e
                      JOIN c_empresas emp
                        ON emp.cnpj_basico = e.cnpj_basico
                      LEFT JOIN c_estab_geo g
                        ON g.cnpj_completo = e.cnpj_basico
                         || e.cnpj_ordem || e.cnpj_dv
                      LEFT JOIN c_ceps c ON c.cep = e.cep
                     WHERE e.cd_matriz_filial = 1
                       AND e.cnpj_basico = ANY(%s)
                """, [bases])
                for r in cur.fetchall():
                    lat = r['latitude_endereco']
                    lon = r['longitude_endereco']
                    precisao = r['precisao'] or 'cep'
                    if lat is not None and not coordenada_em_terra(lat, lon):
                        # CNEFE casou o endereco no mar: usa o CEP.
                        lat, lon = r['latitude_cep'], r['longitude_cep']
                        precisao = 'cep'
                    if lat is None or lon is None:
                        lat, lon = r['latitude_cep'], r['longitude_cep']
                        precisao = 'cep'
                    if lat is None or lon is None:
                        continue
                    if not coordenada_em_terra(lat, lon):
                        # Nem endereco nem CEP em terra: nao inventa pino.
                        continue
                    cnpj = r['cnpj_basico'] + r['cnpj_ordem'] + r['cnpj_dv']
                    item = {
                        'cnpj': cnpj,
                        'nome': r['nm_fantasia'] or r['razao_social'] or cnpj,
                        'razao': r['razao_social'] or '',
                        'lat': round(float(lat), 6),
                        'lon': round(float(lon), 6),
                        'precisao': precisao,
                    }
                    if lat_origem is not None:
                        dist = distancia_km(
                            lat_origem, lon_origem, item['lat'], item['lon'])
                        item['distancia_km'] = round(dist, 2)
                        # A busca do mapa e a busca dentro do raio pesquisado:
                        # nao sugere empresa de outro estado para o visitante
                        # que esta olhando um recorte de 10 km.
                        if raio_filtro is not None and dist > raio_filtro + 0.05:
                            continue
                    resultados.append(item)
                if lat_origem is not None:
                    resultados.sort(key=lambda x: x.get('distancia_km', 99999))
                else:
                    resultados.sort(key=lambda x: x['razao'])
                resultados = resultados[:20]
    except Exception:
        logger.exception('Falha na busca de empresa do mapa')
        return JsonResponse({'resultados': [], 'erro': 'busca'}, status=503)
    finally:
        if conn:
            conn.close()
    return JsonResponse({'resultados': resultados})


def proximidade_mapa(request):
    """
    Densidade do raio em JSON: a camada de areas do mapa da /proximidade/.

    A tela manda o ponto ja resolvido ("-26.30,-48.84"), entao nao ha nova
    resolucao de texto - resolver_origem aceita coordenada. Nao conta consulta
    nova: e o mesmo raio que a tela ja abriu e registrou.

    Sem a tabela agregada (c_ceps_estab/_sit) devolve {'erro': 'sem-tabela'} e o
    mapa continua com os pontos da pagina, que vem do contexto.
    """
    from core.proximidade import buscar_densidade

    origem_txt, raio, somente_matrizes, situacao = _params_proximidade(
        request, fracionario=True)
    if filtros_proximidade(request)['filtrado']:
        return JsonResponse({'erro': 'filtrado'})
    if not origem_txt:
        return JsonResponse({'erro': 'origem'}, status=400)

    grupos_cep = []
    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            origem, erro = resolver_origem(cur, origem_txt)
            if not origem:
                return JsonResponse({'erro': erro}, status=400)
            dados = buscar_densidade(
                cur, origem['latitude'], origem['longitude'], raio,
                somente_matrizes,
                SITUACOES[situacao] if situacao else None,
            )
    except Exception as e:
        logger.exception("Erro na densidade do mapa: %s", e)
        return JsonResponse(
            {'erro': 'Não foi possível montar o mapa agora.'}, status=503)
    finally:
        if conn:
            conn.close()

    if dados is None:
        return JsonResponse({'erro': 'sem-tabela'})
    return JsonResponse({**dados, 'raio': raio,
                         'somente_matrizes': somente_matrizes})


def proximidade_mapa_celulas_filtrado(request):
    """Celulas agregadas de um recorte filtrado, para o zoom afastado do mapa.

    Usa c_mapa_cnae (contagem por celula/CNAE). Filtros de idade/capital nao
    existem nessa tabela; nesse caso o cliente deve usar o carregamento manual.
    """
    from django.core.cache import cache
    from django.utils import timezone
    from core.proximidade import (buscar_celulas_mapa,
                                  buscar_grupos_mapa_filtrado)

    filtros = filtros_proximidade(request)
    if not filtros['filtrado'] or filtros['erro']:
        return JsonResponse({'erro': 'sem-filtro'}, status=400)
    # Idade/capital nao existem em c_mapa_cnae: a densidade vem dos pontos
    # (c_mapa_pontos_cnae ja' tem dt_ini e capital_social materializados).
    por_pontos = bool(filtros['idade'] or filtros['capital'])
    try:
        lat = float(request.GET.get('lat'))
        lon = float(request.GET.get('lon'))
        raio = float(request.GET.get('raio'))
        zoom = int(float(request.GET.get('zoom', 10)))
        origem_lat = float(request.GET.get('origem_lat') or lat)
        origem_lon = float(request.GET.get('origem_lon') or lon)
        raio_busca = float(request.GET.get('raio_busca') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'erro': 'parametros'}, status=400)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return JsonResponse({'erro': 'parametros'}, status=400)
    raio = max(0.5, min(raio, 150.0))
    zoom = max(1, min(zoom, 13))
    matrizes = request.GET.get('matrizes') == '1'
    situacao = (request.GET.get('situacao') or '').strip().upper()
    situacao_codigo = SITUACOES.get(situacao) if situacao else None
    faixas = filtros['faixas']
    cnaes = filtros['cnaes']
    if not faixas and not cnaes:
        return JsonResponse({'erro': 'sem-filtro'}, status=400)
    uf = (filtros['uf'] or '').strip().upper()[:2]
    # Grade por zoom: 5,5 km no afastado, 2,2 km no medio e 1,1 km no detalhe.
    fator = 5 if zoom <= 9 else 2 if zoom <= 11 else 1
    chave = (f'mapa-celulas-filt:{timezone.now():%Y-%m}:{lat:.3f}:{lon:.3f}:'
             f'{raio:.1f}:{origem_lat:.3f}:{origem_lon:.3f}:{raio_busca:.1f}:'
             f'{zoom}:{1 if matrizes else 0}:{situacao_codigo or 0}:'
             f'{uf}:{hash(tuple(faixas))}:{hash(tuple(cnaes))}')
    payload = cache.get(chave)
    if payload is None:
        conn = None
        try:
            conn = get_postgres_connection()
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                if por_pontos:
                    caixa = caixa_geografica(lat, lon, raio)
                    grupos = buscar_grupos_mapa_filtrado(
                        cur, caixa['lat_min'], caixa['lat_max'],
                        caixa['lon_min'], caixa['lon_max'], 0.01 * fator,
                        situacao=situacao_codigo, matrizes=matrizes,
                        faixas_cnae=faixas, cnaes=cnaes, uf=(uf or None),
                        origem_lat=(origem_lat if raio_busca > 0 else None),
                        origem_lon=(origem_lon if raio_busca > 0 else None),
                        raio_busca=(raio_busca if raio_busca > 0 else None),
                        dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                         if filtros['idade'] else None),
                        capital_min=filtros['capital'], limite=2000,
                        usar_endereco=False)
                    linhas = grupos
                else:
                    params = {'fator': fator, **caixa_geografica(lat, lon, raio)}
                    if raio_busca > 0:
                        params.update({'origem_lat': origem_lat,
                                       'origem_lon': origem_lon,
                                       'raio_busca': raio_busca,
                                       'ob_lat_min': origem_lat - raio_busca / 111.0,
                                       'ob_lat_max': origem_lat + raio_busca / 111.0,
                                       'ob_lon_min': origem_lon - raio_busca /
                                           (111.0 * max(0.2, math.cos(math.radians(origem_lat)))),
                                       'ob_lon_max': origem_lon + raio_busca /
                                           (111.0 * max(0.2, math.cos(math.radians(origem_lat))))})
                    conds = []
                    if situacao_codigo is not None:
                        params['situacao'] = situacao_codigo
                        conds.append('cd_sit_cadastro = %(situacao)s')
                    if matrizes:
                        conds.append('cd_matriz_filial = 1')
                    if uf:
                        params['uf'] = uf
                        conds.append('uf = %(uf)s')
                    partes = []
                    for i, (a, b) in enumerate(faixas):
                        params[f'a{i}'] = int(a)
                        params[f'b{i}'] = int(b)
                        partes.append(f'cnae_subclasse BETWEEN %(a{i})s AND %(b{i})s')
                    if cnaes:
                        params['cnaes'] = [int(c) for c in cnaes]
                        partes.append('cnae_subclasse = ANY(%(cnaes)s)')
                    conds.append('(' + ' OR '.join(partes) + ')')
                    where = ' AND '.join(conds)
                    if raio_busca > 0:
                        filtro_busca = (
                            'AND (cel_lat + 0.5) * 0.01 BETWEEN %(ob_lat_min)s AND %(ob_lat_max)s '
                            'AND (cel_lon + 0.5) * 0.01 BETWEEN %(ob_lon_min)s AND %(ob_lon_max)s')
                        filtro_busca_hav = (
                            'AND 6371 * 2 * asin(sqrt(power(sin(radians(((glat * %(fator)s + %(fator)s / 2.0) * 0.01 - %(origem_lat)s) / 2)), 2) '
                            '+ cos(radians(%(origem_lat)s)) * cos(radians((glat * %(fator)s + %(fator)s / 2.0) * 0.01)) '
                            '* power(sin(radians(((glon * %(fator)s + %(fator)s / 2.0) * 0.01 - %(origem_lon)s) / 2)), 2))) <= %(raio_busca)s')
                    else:
                        filtro_busca = ''
                        filtro_busca_hav = ''
                    cur.execute(f"""
                        WITH agrupado AS (
                            SELECT (cel_lat / %(fator)s)::bigint AS glat,
                                   (cel_lon / %(fator)s)::bigint AS glon,
                                   sum(n_estabelecimentos)::bigint AS n
                              FROM c_mapa_cnae
                             WHERE {where}
                               AND (cel_lat + 0.5) * 0.01 BETWEEN %(lat_min)s AND %(lat_max)s
                               AND (cel_lon + 0.5) * 0.01 BETWEEN %(lon_min)s AND %(lon_max)s
                               {filtro_busca}
                             GROUP BY 1, 2
                        )
                        SELECT (glat * %(fator)s + %(fator)s / 2.0) * 0.01 AS lat,
                               (glon * %(fator)s + %(fator)s / 2.0) * 0.01 AS lon,
                               n
                          FROM agrupado
                         WHERE n > 0
                         {filtro_busca_hav}
                         ORDER BY glat, glon
                         LIMIT 2000
                    """, params)
                    linhas = cur.fetchall()
        except Exception as e:
            logger.exception('Erro nas celulas filtradas do mapa: %s', e)
            return JsonResponse({'erro': 'indisponivel'}, status=503)
        finally:
            if conn:
                conn.close()
        celulas = [[round(float(r['lat']), 5), round(float(r['lon']), 5),
                    int(r['n'])] for r in linhas]
        total = sum(c[2] for c in celulas)
        payload = {'grao': 0.01 * fator, 'celulas': celulas,
                   'limite': 2000, 'total_empresas': total,
                   'zoom': zoom, 'raio': raio, 'filtrado': True}
        try:
            cache.set(chave, payload, 60 * 24 * 3600)
        except Exception:
            pass
    return JsonResponse(payload)


def proximidade_mapa_tile(request, z, x, y):
    """Celulas agregadas de um tile fixo (cache por z/x/y, nao por centro)."""
    from math import atan, sinh, degrees, radians, cos, sin, asin, sqrt
    from core.proximidade import buscar_celulas_mapa

    if filtros_proximidade(request)['filtrado']:
        return JsonResponse({'erro': 'filtrado'})
    if z < 1 or z > 15:
        return JsonResponse({'erro': 'zoom'}, status=400)
    n = 2 ** z
    if x < 0 or x >= n or y < 0 or y >= n:
        return JsonResponse({'erro': 'tile'}, status=400)

    def lat_tile(ty):
        return degrees(atan(sinh(3.141592653589793 * (1 - 2 * ty / n))))

    lat_n = lat_tile(y)
    lat_s = lat_tile(y + 1)
    lon_w = x / n * 360.0 - 180.0
    lon_e = (x + 1) / n * 360.0 - 180.0
    lat_c = (lat_n + lat_s) / 2.0
    lon_c = (lon_w + lon_e) / 2.0

    def dist(lat1, lon1, lat2, lon2):
        dlat = radians(lat2 - lat1); dlon = radians(lon2 - lon1)
        a = (sin(dlat / 2) ** 2
             + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2)
        return 6371 * 2 * asin(sqrt(a))

    raio = max(dist(lat_c, lon_c, lat_n, lon_w),
               dist(lat_c, lon_c, lat_s, lon_e)) * 1.05
    matrizes = request.GET.get('matrizes') == '1'
    situacao = (request.GET.get('situacao') or '').strip().upper()
    situacao_codigo = SITUACOES.get(situacao) if situacao else None
    # A versao mensal evita servir tile antigo depois da carga mensal, mesmo
    # com TTL de 60 dias.
    versao = timezone.now().strftime('%Y-%m')
    chave = (f'mapa-tile:{versao}:{z}:{x}:{y}:{1 if matrizes else 0}:'
             f'{situacao_codigo or 0}')
    payload = cache.get(chave)
    if payload is None:
        conn = None
        try:
            conn = get_postgres_connection()
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # Piramide pre-calculada (1 km/500 m/300 m) para o caso sem
                # filtro de situacao, que e o caminho comum do mapa.
                if situacao_codigo is None:
                    cur.execute("SELECT to_regclass('public.c_mapa_tiles') AS tabela")
                    if cur.fetchone()['tabela']:
                        cur.execute(
                            'SELECT grao, celulas, total_empresas '
                            'FROM c_mapa_tiles WHERE z=%s AND x=%s AND y=%s '
                            'AND matrizes=%s',
                            [z, x, y, 1 if matrizes else 0])
                        reg = cur.fetchone()
                        if reg:
                            return JsonResponse({
                                'grao': float(reg['grao']),
                                'celulas': reg['celulas'],
                                'total_empresas': int(reg['total_empresas']),
                                'limite': 2000, 'z': z, 'x': x, 'y': y,
                                'lat': round(lat_c, 6), 'lon': round(lon_c, 6),
                            })
                dados = buscar_celulas_mapa(
                    cur, lat_c, lon_c, raio, z, matrizes, situacao_codigo)
        except Exception as e:
            logger.exception('Erro no tile do mapa: %s', e)
            return JsonResponse({'erro': 'indisponivel'}, status=503)
        finally:
            if conn:
                conn.close()
        if dados is None:
            return JsonResponse({'erro': 'sem-tabela'})
        payload = {**dados, 'z': z, 'x': x, 'y': y,
                   'lat': round(lat_c, 6), 'lon': round(lon_c, 6)}
        try:
            # Base mensal: tile pode ficar 30 dias no cache.
            cache.set(chave, payload, 60 * 24 * 3600)
        except Exception:
            pass
    return JsonResponse(payload)


def proximidade_mapa_celulas(request):
    """Celulas agregadas do mapa por nivel de zoom (contagem por area)."""
    from core.proximidade import buscar_celulas_mapa

    if filtros_proximidade(request)['filtrado']:
        return JsonResponse({'erro': 'filtrado'})
    try:
        lat = float(request.GET.get('lat'))
        lon = float(request.GET.get('lon'))
        raio = float(request.GET.get('raio'))
        zoom = int(float(request.GET.get('zoom', 10)))
    except (TypeError, ValueError):
        return JsonResponse({'erro': 'parametros'}, status=400)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return JsonResponse({'erro': 'parametros'}, status=400)
    raio = max(0.5, min(raio, 150.0))
    zoom = max(1, min(zoom, 18))
    matrizes = request.GET.get('matrizes') == '1'
    situacao = (request.GET.get('situacao') or '').strip().upper()
    situacao_codigo = SITUACOES.get(situacao) if situacao else None
    versao = timezone.now().strftime('%Y-%m')
    chave = (f'mapa-celulas:{versao}:{lat:.3f}:{lon:.3f}:{raio:.1f}:{zoom}:'
             f'{1 if matrizes else 0}:{situacao_codigo or 0}')
    payload = cache.get(chave)
    if payload is None:
        conn = None
        try:
            conn = get_postgres_connection()
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                dados = buscar_celulas_mapa(
                    cur, lat, lon, raio, zoom, matrizes, situacao_codigo)
        except Exception as e:
            logger.exception('Erro nas celulas do mapa: %s', e)
            return JsonResponse({'erro': 'indisponivel'}, status=503)
        finally:
            if conn:
                conn.close()
        if dados is None:
            return JsonResponse({'erro': 'sem-tabela'})
        payload = {**dados, 'zoom': zoom, 'raio': raio}
        try:
            # Base atualizada uma vez por mes: a grade pode ficar em cache por
            # 7 dias; a chave inclui centro/raio/zoom/filtros.
            cache.set(chave, payload, 60 * 24 * 3600)
        except Exception:
            pass
    return JsonResponse(payload)


def proximidade_mapa_grupo(request):
    """Empresas de uma celula do agrupamento do mapa (sob demanda)."""
    from django.core.cache import cache
    try:
        grid = float(request.GET.get('grid') or 0.0002)
        glat = int(request.GET.get('glat'))
        glon = int(request.GET.get('glon'))
    except (TypeError, ValueError):
        return JsonResponse({'erro': 'parametros'}, status=400)
    somente_matrizes = request.GET.get('matrizes') == '1'
    situacao = (request.GET.get('situacao') or '').strip().upper()
    situacao_codigo = SITUACOES.get(situacao) if situacao else None
    chave = (f'mapa-grupo:v3:{timezone.now():%Y-%m}:{grid}:{glat}:{glon}:'
             f'{1 if somente_matrizes else 0}:{situacao_codigo or 0}')
    payload = cache.get(chave)
    if payload is not None:
        return JsonResponse(payload)
    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            linhas = buscar_detalhes_grupo_endereco(
                cur, grid, glat, glon,
                somente_matrizes=somente_matrizes,
                situacao=situacao_codigo,
            )
    except Exception as e:
        logger.exception('Erro nos detalhes do grupo: %s', e)
        return JsonResponse({'erro': 'Não foi possível carregar as empresas.'},
                            status=503)
    finally:
        if conn:
            conn.close()
    itens = []
    for linha in linhas:
        itens.append({
            'cnpj': linha['cnpj_completo'],
            'nome': (linha.get('nm_fantasia') or linha.get('razao_social')
                     or linha['cnpj_completo'])[:60],
            'razao': (linha.get('razao_social') or '')[:60],
            'endereco': _endereco_curto(linha),
            'url': reverse('core:detalhe', args=[linha['cnpj_completo']]),
            'km': 0,
        })
    payload = {'itens': itens, 'total': len(itens)}
    try:
        cache.set(chave, payload, 60 * 24 * 3600)
    except Exception:
        pass
    return JsonResponse(payload)


def proximidade_mapa_grupos(request):
    """Grupos de enderecos por celula do zoom, calculados no servidor."""
    origem_txt, raio, somente_matrizes, situacao = _params_proximidade(
        request, fracionario=True)
    if not origem_txt:
        return JsonResponse({'erro': 'origem'}, status=400)
    try:
        grid = float(request.GET.get('grid') or 0.0002)
    except (TypeError, ValueError):
        grid = 0.0002
    grid = max(0.00001, min(grid, 0.02))
    limite = 1000
    from django.core.cache import cache
    from django.utils import timezone
    chave_cache = (f'mapa-grupos:{timezone.now():%Y-%m}:{origem_txt}:{raio}:'
                   f'{grid}:{1 if somente_matrizes else 0}:{situacao}')
    payload_cache = cache.get(chave_cache)
    if payload_cache is not None:
        return JsonResponse(payload_cache)
    conn = None
    grupos = []
    grupos_cep = []
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            origem, erro = resolver_origem(cur, origem_txt)
            if not origem:
                return JsonResponse({'erro': erro}, status=400)
            grupos = buscar_grupos_mapa_endereco(
                cur, origem['latitude'], origem['longitude'], raio, grid,
                somente_matrizes=somente_matrizes,
                situacao=SITUACOES[situacao] if situacao else None,
                limite=limite,
            )
            grupos = [g for g in grupos
                      if coordenada_em_terra(g['lat'], g['lon'])]
            if raio <= 0.6:
                if raio <= 0.6:
                    grupos_cep = buscar_grupos_cep_sem_endereco(
                        cur, origem['latitude'], origem['longitude'], raio,
                        somente_matrizes=somente_matrizes,
                        situacao=SITUACOES[situacao] if situacao else None,
                    )
    except Exception as e:
        logger.exception('Erro nos grupos do mapa: %s', e)
        return JsonResponse({'erro': 'Não foi possível carregar os grupos agora.'},
                            status=503)
    finally:
        if conn:
            conn.close()
    payload = {'modo': 'grupos', 'grupos': grupos,
               'grupos_cep': grupos_cep, 'raio': raio,
               'grid': grid, 'limite': limite}
    try:
        cache.set(chave_cache, payload, 60 * 24 * 3600)
    except Exception:
        pass
    return JsonResponse(payload)


def proximidade_mapa_pontos(request):
    """
    Pontos individuais para o zoom de quadra (mapa da /proximidade/).

    A camada de densidade agrega as empresas na grade. Os pontos por endereco
    aparecem em qualquer zoom; a consulta AMOSTRA os enderecos por celula de
    ~220 m e por hash, para nao devolver so os mais proximos da origem (o que
    concentrava tudo em Picarras e escondia Penha). Nao conta consulta nova.
    """

    origem_txt, raio, somente_matrizes, situacao = _params_proximidade(
        request, fracionario=True)
    if filtros_proximidade(request)['filtrado']:
        return JsonResponse({'erro': 'filtrado'})
    if not origem_txt:
        return JsonResponse({'erro': 'origem'}, status=400)
    try:
        limite = int(request.GET.get('limite', 500))
    except (TypeError, ValueError):
        limite = 500
    limite = max(20, min(limite, 500))
    from django.utils import timezone
    versao = timezone.now().strftime('%Y-%m')
    chave_cache = (f'mapa-pontos:v10:{versao}:{origem_txt}:{raio}:'
                   f'{1 if somente_matrizes else 0}:{situacao}:{limite}')
    try:
        payload_cache = cache.get(chave_cache)
    except Exception:
        payload_cache = None
    if payload_cache is not None:
        return JsonResponse(payload_cache)

    grupos_cep = []
    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            origem, erro = resolver_origem(cur, origem_txt)
            if not origem:
                return JsonResponse({'erro': erro}, status=400)
            mapa_modo = 'endereco'
            if (raio <= 1.2
                    and tem_tabela_total(cur, 'c_estab_geo')):
                # Zoom de ~300 m: carrega TODOS os pontos de endereco da
                # vista, exatos ou de rua, em vez de amostrar por hash.
                linhas = buscar_pontos_mapa_endereco_todos(
                    cur, origem['latitude'], origem['longitude'], raio,
                    somente_matrizes,
                    situacao=SITUACOES[situacao] if situacao else None,
                    limite=3000,
                )
                mapa_modo = 'endereco'
                linhas = [linha for linha in linhas
                          if (linha.get('geo_precisao') or '') in ('exato', 'rua')
                          and coordenada_em_terra(linha.get('latitude'),
                                                  linha.get('longitude'))]
                grupos_cep = buscar_grupos_cep_sem_endereco(
                    cur, origem['latitude'], origem['longitude'], raio,
                    somente_matrizes=somente_matrizes,
                    situacao=SITUACOES[situacao] if situacao else None,
                )
            elif (raio < 2
                    and tem_tabela_total(cur, 'c_estab_geo')):
                # Zoom de rua: o ponto oficial pode ser o centro do CEP
                # generico, a 1 km do endereco. Para a area visivel pequena,
                # amostra a coordenada do endereco (mais fiel no mapa).
                linhas = buscar_pontos_mapa_amostra(
                    cur, origem['latitude'], origem['longitude'], raio,
                    somente_matrizes,
                    situacao=SITUACOES[situacao] if situacao else None,
                    limite=limite,
                )
                # No zoom de rua usa somente endereco com numero (precisao
                # exata). O centro de rua as vezes cai na agua (CNEFE).
                linhas = [linha for linha in linhas
                          if (linha.get('geo_precisao') or '') in ('exato', 'rua')
                          and coordenada_em_terra(linha.get('latitude'),
                                                  linha.get('longitude'))]
                mapa_modo = 'endereco'
                if not linhas:
                    # Sem endereco exato nessa vista, usa os pontos da
                    # tabela (centro do CEP) para nao deixar o mapa vazio.
                    bbox = caixa_geografica(origem['latitude'],
                                            origem['longitude'], raio)
                    linhas = buscar_pontos_mapa_cnae_bbox(
                        cur,
                        bbox['lat_min'], bbox['lat_max'],
                        bbox['lon_min'], bbox['lon_max'],
                        limite=limite,
                        situacao=SITUACOES[situacao] if situacao else None,
                        matrizes=somente_matrizes,
                        uf=(origem.get('uf') if raio <= 25 else None),
                        permitir_sem_filtro=True,
                    )
                    mapa_modo = 'tabela'
            elif tem_tabela_total(cur, 'c_mapa_pontos_cnae'):
                # Tabela pre-calculada: coordenada pronta, sem o sampler de
                # enderecos/CEPs (que demorava no zoom de rua).
                bbox = caixa_geografica(origem['latitude'],
                                        origem['longitude'], raio)
                linhas = buscar_pontos_mapa_cnae_bbox(
                    cur,
                    bbox['lat_min'], bbox['lat_max'],
                    bbox['lon_min'], bbox['lon_max'],
                    limite=limite,
                    situacao=SITUACOES[situacao] if situacao else None,
                    matrizes=somente_matrizes,
                    uf=(origem.get('uf') if raio <= 25 else None),
                    permitir_sem_filtro=True,
                )
                mapa_modo = 'tabela'
            else:
                try:
                    linhas = buscar_pontos_mapa_amostra(
                        cur, origem['latitude'], origem['longitude'], raio,
                        somente_matrizes,
                        situacao=SITUACOES[situacao] if situacao else None,
                        limite=limite,
                    )
                except psycopg2.errors.QueryCanceled:
                    # Cidades muito densas (Curitiba/10 km) podem estourar
                    # o tempo da amostragem por endereco. Cai para os
                    # pontos por CEP, que sao baratos.
                    logger.warning('Amostragem por endereco expirou; '
                                   'usando pontos por CEP no mapa')
                    mapa_modo = 'cep'
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = get_postgres_connection()
                    with conn.cursor(cursor_factory=RealDictCursor) as cur_cep:
                        linhas = buscar_pontos_mapa_amostra_cep(
                            cur_cep, origem['latitude'], origem['longitude'],
                            raio, somente_matrizes,
                            situacao=SITUACOES[situacao] if situacao else None,
                            limite=limite,
                        )
    except Exception as e:
        logger.exception("Erro nos pontos do mapa: %s", e)
        return JsonResponse({'erro': 'Não foi possível carregar os pontos agora.'},
                            status=503)
    finally:
        if conn:
            conn.close()

    pontos = []
    for linha in linhas:
        if linha.get('latitude') is None or linha.get('longitude') is None:
            continue
        # Para desenhar no mapa, usa a coordenada do endereco quando existe
        # (mesmo em CEP generico); km/precisao seguem a coordenada oficial.
        lat_mapa = linha.get('latitude_endereco')
        lon_mapa = linha.get('longitude_endereco')
        if lat_mapa is None or lon_mapa is None:
            lat_mapa, lon_mapa = linha['latitude'], linha['longitude']
        pontos.append({
            'lat': round(float(lat_mapa), 5),
            'lon': round(float(lon_mapa), 5),
            'km': round(float(linha['km']), 2),
            'nome': (linha.get('nm_fantasia') or linha.get('razao_social')
                     or linha['cnpj_completo'])[:60],
            'cnpj': linha['cnpj_completo'],
            'url': reverse('core:detalhe', args=[linha['cnpj_completo']]),
            'precisao': ((linha.get('geo_precisao') or 'exato')
                         if mapa_modo in ('endereco', 'tabela') else 'cep'),
            'cep_generico': False,
            'endereco': _endereco_curto(linha),
        })
    payload = {'pontos': pontos, 'raio': raio, 'limite': limite,
               'modo': mapa_modo, 'grupos_cep': grupos_cep}
    try:
        cache.set(chave_cache, payload, 60 * 24 * 3600)
    except Exception:
        pass
    return JsonResponse(payload)


def _pontos_mapa(linhas):
    """Converte linhas de c_mapa_pontos_cnae no formato do mapa filtrado."""
    pontos = []
    for linha in linhas:
        if linha.get('latitude') is None or linha.get('longitude') is None:
            continue
        pontos.append({
            'lat': round(float(linha['latitude']), 5),
            'lon': round(float(linha['longitude']), 5),
            'lat_endereco': (round(float(linha['latitude_endereco']), 5)
                             if linha.get('latitude_endereco') is not None else None),
            'lon_endereco': (round(float(linha['longitude_endereco']), 5)
                             if linha.get('longitude_endereco') is not None else None),
            'precisao_endereco': linha.get('precisao_endereco') or None,
            'km': round(float(linha.get('km') or 0), 2),
            'cnpj': linha['cnpj_completo'],
            'nome': (linha.get('nm_fantasia') or linha.get('razao_social')
                     or linha['cnpj_completo'])[:60],
            'razao': (linha.get('razao_social') or '')[:60],
            'endereco': _endereco_curto(linha),
            'precisao': linha.get('geo_precisao') or 'exato',
            'url': reverse('core:detalhe', args=[linha['cnpj_completo']]),
        })
    return pontos


def proximidade_mapa_grupo_filtrado(request):
    """Empresas de uma celula do mapa filtrado (para o painel lateral)."""
    chave_cache = ('mapa-grupo-filtrado:v2:'
                   + timezone.now().strftime('%Y-%m') + ':'
                   + hashlib.md5(
                       request.GET.urlencode().encode('utf-8')).hexdigest())
    payload_cache = cache.get(chave_cache)
    if payload_cache is not None:
        return JsonResponse(payload_cache)
    try:
        grid = float(request.GET.get('grid') or 0.0005)
        glat = int(request.GET.get('glat'))
        glon = int(request.GET.get('glon'))
    except (TypeError, ValueError):
        return JsonResponse({'erro': 'parametros'}, status=400)
    origem_txt, raio, somente_matrizes, situacao = _params_proximidade(
        request, fracionario=True)
    filtros = filtros_proximidade(request)
    if filtros['erro']:
        return JsonResponse({'erro': 'filtro'}, status=400)
    try:
        origem_lat = float(request.GET.get('origem_lat') or 0)
        origem_lon = float(request.GET.get('origem_lon') or 0)
        raio_busca = float(request.GET.get('raio_busca') or 0)
    except (TypeError, ValueError):
        origem_lat = origem_lon = raio_busca = 0
    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            linhas = buscar_pontos_grupo_filtrado(
                cur, grid, glat, glon,
                situacao=SITUACOES[situacao] if situacao else None,
                matrizes=somente_matrizes,
                faixas_cnae=filtros['faixas'],
                cnaes=filtros['cnaes'],
                uf=filtros['uf'],
                origem_lat=(origem_lat if raio_busca > 0 else None),
                origem_lon=(origem_lon if raio_busca > 0 else None),
                raio_busca=(raio_busca if raio_busca > 0 else None),
                dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                 if filtros['idade'] else None),
                capital_min=filtros['capital'],
                extras=filtros,
                limite=300,
            )
    except Exception:
        logger.exception('Falha nos detalhes do grupo filtrado')
        return JsonResponse({'erro': 'detalhes'}, status=503)
    finally:
        if conn:
            conn.close()
    payload = {'pontos': _pontos_mapa(linhas), 'total': len(linhas)}
    try:
        cache.set(chave_cache, payload, 60 * 24 * 3600)
    except Exception:
        pass
    return JsonResponse(payload)


def proximidade_mapa_grupos_filtrado(request):
    """Grupos agregados do recorte filtrado, por celula do zoom."""
    try:
        grid = float(request.GET.get('grid') or 0.0005)
        lat_min, lat_max, lon_min, lon_max = [
            float(x) for x in (request.GET.get('bbox') or '').split(',')]
    except (TypeError, ValueError):
        return JsonResponse({'erro': 'bbox'}, status=400)
    grid = max(0.00001, min(grid, 0.02))
    origem_txt, raio, somente_matrizes, situacao = _params_proximidade(
        request, fracionario=True)
    filtros = filtros_proximidade(request)
    if filtros['erro']:
        return JsonResponse({'erro': 'filtro', 'detalhe': filtros['erro']},
                            status=400)
    chave_cache = ('mapa-grupos-filtrado:v1:'
                   + timezone.now().strftime('%Y-%m') + ':'
                   + hashlib.md5(request.GET.urlencode().encode('utf-8')).hexdigest())
    payload_cache = cache.get(chave_cache)
    if payload_cache is not None:
        return JsonResponse(payload_cache)
    try:
        origem_lat = float(request.GET.get('origem_lat') or 0)
        origem_lon = float(request.GET.get('origem_lon') or 0)
        raio_busca = float(request.GET.get('raio_busca') or 0)
    except (TypeError, ValueError):
        origem_lat = origem_lon = raio_busca = 0
    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            grupos = buscar_grupos_mapa_filtrado(
                cur, lat_min, lat_max, lon_min, lon_max, grid,
                situacao=SITUACOES[situacao] if situacao else None,
                matrizes=somente_matrizes,
                faixas_cnae=filtros['faixas'],
                cnaes=filtros['cnaes'],
                uf=filtros['uf'],
                origem_lat=(origem_lat if raio_busca > 0 else None),
                origem_lon=(origem_lon if raio_busca > 0 else None),
                raio_busca=(raio_busca if raio_busca > 0 else None),
                dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                 if filtros['idade'] else None),
                capital_min=filtros['capital'],
                extras=filtros,
                limite=3000,
            )
    except Exception:
        logger.exception('Falha nos grupos do mapa filtrado')
        return JsonResponse({'erro': 'grupos'}, status=503)
    finally:
        if conn:
            conn.close()
    total = sum(g['n'] for g in grupos)
    payload = {'grupos': grupos, 'total': total, 'grid': grid,
               'filtrado': True}
    try:
        cache.set(chave_cache, payload, 60 * 24 * 3600)
    except Exception:
        pass
    return JsonResponse(payload)


def proximidade_mapa_filtrado(request):
    """
    Pontos de TODOS os resultados filtrados da /proximidade/ (mapa).

    A pagina carrega so os 20 da pagina; quando o usuario clica em "mostrar
    todos no mapa", este endpoint reexecuta a mesma busca filtrada com limite
    maior e devolve os pontos para as bolhas por CEP. Nao conta consulta nova:
    e o mesmo recorte que a tela ja abriu e registrou.
    """
    origem_txt, raio, somente_matrizes, situacao = _params_proximidade(
        request, fracionario=True)
    filtros = filtros_proximidade(request)
    if not filtros['filtrado'] or filtros['erro']:
        return JsonResponse({'erro': 'sem-filtro'}, status=400)
    bbox_txt = (request.GET.get('bbox') or '').strip()
    if not origem_txt and not bbox_txt:
        return JsonResponse({'erro': 'origem'}, status=400)

    try:
        limite = int(request.GET.get('limite') or 2000)
    except (TypeError, ValueError):
        limite = 2000
    from core.proximidade import LIMITE_MAPA_FILTRADO
    limite = max(20, min(limite, LIMITE_MAPA_FILTRADO))

    conn = None
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            origem = None
            if origem_txt:
                origem, erro = resolver_origem(cur, origem_txt)
                if not origem:
                    return JsonResponse({'erro': erro}, status=400)
            ordem = _resolver_ordem(cur, request.GET.get('ordem', ''))
            if bbox_txt:
                try:
                    lat_min, lat_max, lon_min, lon_max = [
                        float(x) for x in bbox_txt.split(',')]
                except (TypeError, ValueError):
                    return JsonResponse({'erro': 'bbox'}, status=400)
                if tem_tabela_total(cur, 'c_mapa_pontos_cnae'):
                    try:
                        try:
                            origem_lat = float(request.GET.get('origem_lat') or 0)
                            origem_lon = float(request.GET.get('origem_lon') or 0)
                            raio_busca = float(request.GET.get('raio_busca') or 0)
                        except (TypeError, ValueError):
                            origem_lat = origem_lon = raio_busca = 0
                        linhas = buscar_pontos_mapa_cnae_bbox(
                            cur, lat_min, lat_max, lon_min, lon_max,
                            limite=limite,
                            situacao=SITUACOES[situacao] if situacao else None,
                            matrizes=somente_matrizes,
                            faixas_cnae=filtros['faixas'],
                            cnaes=filtros['cnaes'],
                            uf=filtros['uf'],
                            origem_lat=(origem_lat if raio_busca > 0 else None),
                            origem_lon=(origem_lon if raio_busca > 0 else None),
                            raio_busca=(raio_busca if raio_busca > 0 else None),
                            extras=filtros,
                        )
                        total = None
                    except psycopg2.Error:
                        logger.exception('Pontos bbox falharam; usando motor antigo')
                        conn.rollback()
                        linhas = None
                    if linhas is not None:
                        return JsonResponse({
                            'pontos': _pontos_mapa(linhas),
                            'total': None,
                            'exibidas': len(linhas),
                            'limite': limite,
                            'raio': raio,
                            'filtrado': True,
                        })
            if request.GET.get('raio_endereco') == '1':
                linhas, _tem_mais, total = buscar_proximos_filtrado_raio_endereco(
                    cur, origem['latitude'], origem['longitude'], raio,
                    limite=limite,
                    situacao=SITUACOES[situacao] if situacao else None,
                    matrizes=somente_matrizes,
                    faixas_cnae=filtros['faixas'],
                    cnaes=filtros['cnaes'],
                    uf=filtros['uf'],
                    dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                     if filtros['idade'] else None),
                    capital_min=filtros['capital'],
                )
            else:
                linhas = None
                if tem_tabela_total(cur, 'c_mapa_pontos_cnae'):
                    try:
                        linhas, _tem_mais, total = buscar_proximos_pontos_cnae(
                            cur, origem['latitude'], origem['longitude'], raio,
                            limite=limite,
                            situacao=SITUACOES[situacao] if situacao else None,
                            matrizes=somente_matrizes,
                            faixas_cnae=filtros['faixas'],
                            cnaes=filtros['cnaes'],
                            uf=filtros['uf'],
                            dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                             if filtros['idade'] else None),
                            capital_min=filtros['capital'],
                        )
                    except psycopg2.Error:
                        logger.exception('Tabela de pontos falhou no mapa; '
                                         'usando motor antigo')
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        linhas = None
                if linhas is None:
                    linhas, _tem_mais, total = buscar_proximos_filtrado(
                        cur, origem['latitude'], origem['longitude'], raio,
                        limite=limite,
                        situacao=SITUACOES[situacao] if situacao else None,
                        matrizes=somente_matrizes,
                        faixas_cnae=filtros['faixas'],
                        cnaes=filtros['cnaes'],
                        uf=filtros['uf'],
                        dt_ini_antes_de=(data_ha_anos(filtros['idade'])
                                         if filtros['idade'] else None),
                        capital_min=filtros['capital'],
                        usar_endereco=True,
                        ordenar_por_endereco=(ordem == 'endereco'),
                    )
    except ValueError as e:
        return JsonResponse({'erro': str(e)}, status=400)
    except Exception as e:
        logger.exception("Erro no mapa filtrado: %s", e)
        return JsonResponse(
            {'erro': 'Não foi possível carregar os pontos agora.'}, status=503)
    finally:
        if conn:
            conn.close()

    pontos = []
    for linha in linhas:
        if linha.get('latitude') is None or linha.get('longitude') is None:
            continue
        pontos.append({
            'lat': round(float(linha['latitude']), 5),
            'lon': round(float(linha['longitude']), 5),
            # Coordenada CNEFE crua (mesmo quando a folga do CEP > 1 km).
            # O JS usa esta coordenada para separar os pontos no mapa; a
            # distancia/ordenacao continuam pela coordenada oficial acima.
            'lat_endereco': (round(float(linha['latitude_endereco']), 5)
                             if linha.get('latitude_endereco') is not None else None),
            'lon_endereco': (round(float(linha['longitude_endereco']), 5)
                             if linha.get('longitude_endereco') is not None else None),
            'precisao_endereco': linha.get('precisao_endereco') or None,
            'km': round(float(linha['km']), 2),
            'cnpj': linha['cnpj_completo'],
            'nome': (linha.get('nm_fantasia') or linha.get('razao_social')
                     or linha['cnpj_completo'])[:60],
            'razao': (linha.get('razao_social') or '')[:60],
            'endereco': _endereco_curto(linha),
            'precisao': linha.get('geo_precisao') or 'cep',
            'url': reverse('core:detalhe', args=[linha['cnpj_completo']]),
        })
    return JsonResponse({
        'pontos': pontos,
        'total': int(total or 0),
        'exibidas': len(pontos),
        'limite': limite,
        'raio': raio,
        'filtrado': True,
    })


def buscar_empresas_rapido(request):
    """Busca rápida via AJAX (autocomplete) respeitando os filtros da lista.

    Recebe q (razao social) + os mesmos filtros do formulario da lista:
    uf, municipio, situacao, simples, mei, porte, cnae, cnpj e nome_fantasia.
    Usa o indice trigram existente de c_empresas.razao_social.
    """
    termo = request.GET.get('q', '').strip().upper()
    if len(termo) < 3:
        return JsonResponse({
            'success': False,
            'message': 'Digite pelo menos 3 caracteres',
            'results': []
        })

    uf = request.GET.get('uf', '').strip().upper()
    situacao = request.GET.get('situacao', '').strip().upper()
    simples = request.GET.get('simples', '').strip()
    mei = request.GET.get('mei', '').strip()
    porte = request.GET.get('porte', '').strip()
    if porte not in ('0', '1', '3', '5'):
        porte = ''
    nome_fantasia = request.GET.get('nome_fantasia', '').strip().upper()
    cnpj = (request.GET.get('cnpj', '').strip()
            .replace('.', '').replace('/', '').replace('-', ''))
    municipio = request.GET.get('municipio', '').strip()
    municipio_id = int(municipio) if municipio.isdigit() else None
    cnaes = []
    for bruto in request.GET.getlist('cnae'):
        for parte in str(bruto).split(','):
            parte = parte.strip()
            if parte:
                cnaes.append(parte)
    cnaes = list(dict.fromkeys(cnaes))
    situacao_codigo = SITUACOES.get(situacao) if situacao else None

    filtros_sql, filtros_params = montar_filtros(
        razao_social='',
        nome_fantasia=nome_fantasia,
        cnpj=cnpj,
        uf=uf,
        municipio_id=municipio_id,
        situacao_codigo=situacao_codigo,
        simples=simples,
        mei=mei,
        cnae=cnaes,
        porte=porte,
    )
    # c_cnaes so e' necessario quando o filtro de CNAE vem por descricao.
    usa_cnae_texto = any(
        str(valor).strip() and not any(ch.isdigit() for ch in str(valor))
        for valor in cnaes)
    join_cnaes = ('LEFT JOIN c_cnaes c ON c.cnae = e.cnae_principal'
                  if usa_cnae_texto else '')

    conn = None
    resultados = []
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            sql = f"""
                WITH empresas_encontradas AS MATERIALIZED (
                    SELECT emp.cnpj_basico, emp.razao_social
                    FROM c_empresas emp
                    JOIN c_estabelecimentos e
                      ON e.cnpj_basico = emp.cnpj_basico
                     AND e.cd_matriz_filial = 1
                    {join_cnaes}
                    WHERE emp.razao_social ILIKE %s
                    {filtros_sql}
                    ORDER BY emp.razao_social
                    LIMIT 20
                )
                SELECT
                    e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
                    emp.razao_social,
                    e.nm_fantasia,
                    e.uf,
                    CASE
                        WHEN e.cd_sit_cadastro = 1 THEN 'NULA'
                        WHEN e.cd_sit_cadastro = 2 THEN 'ATIVA'
                        WHEN e.cd_sit_cadastro = 3 THEN 'SUSPENSA'
                        WHEN e.cd_sit_cadastro = 4 THEN 'INAPTA'
                        WHEN e.cd_sit_cadastro = 8 THEN 'BAIXADA'
                        ELSE 'OUTRA'
                    END AS situacao_descricao
                FROM empresas_encontradas emp
                JOIN c_estabelecimentos e
                  ON e.cnpj_basico = emp.cnpj_basico
                 AND e.cd_matriz_filial = 1
                ORDER BY emp.razao_social, e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv
                LIMIT 20
            """
            cur.execute(sql, [f'%{termo}%'] + filtros_params)
            resultados = cur.fetchall()
    except Exception as e:
        logger.exception("Erro na busca rápida: %s", e)
        resultados = []
    finally:
        if conn:
            conn.close()

    results_list = []
    for row in resultados:
        results_list.append({
            'cnpj_completo': row['cnpj_completo'],
            'razao_social': row['razao_social'],
            'nm_fantasia': row['nm_fantasia'],
            'uf': row['uf'],
            'situacao_descricao': row['situacao_descricao'],
        })

    return JsonResponse({
        'success': True,
        'results': results_list,
        'total': len(results_list)
    })


def detalhe_empresa(request, cnpj):
    """Detalhe de uma empresa - COM TODAS AS INFORMAÇÕES"""
    # Log de acesso (detalhe da empresa) - nunca quebra a consulta
    registrar_acesso(request, TIPO_DETALHE_EMPRESA, f'cnpj={cnpj[:20]}')

    next_url = request.GET.get('next', '')
    
    conn = None
    empresa = None
    estabelecimentos = []
    socios = []
    total_socios = 0
    total_filiais = 0
    simples = None
    porte_empresa = None
    
    try:
        conn = get_postgres_connection()
        
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            
            cnpj_basico = cnpj[:8]
            
            # ============================================================
            # 1. DADOS DA MATRIZ (COM TODAS AS INFORMAÇÕES)
            # ============================================================
            sql_empresa = """
                SELECT 
                    -- CNPJ
                    e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
                    e.cnpj_basico,
                    e.cnpj_ordem,
                    e.cnpj_dv,
                    
                    -- Empresa
                    emp.razao_social,
                    emp.nat_juridica,
                    n.nat_juridica AS natureza_juridica_descricao,
                    emp.qual_resp,
                    emp.capital_social,
                    emp.porte_empresa,
                    CASE 
                        WHEN emp.porte_empresa = 0 THEN 'NÃO INFORMADO'
                        WHEN emp.porte_empresa = 1 THEN 'MICRO EMPRESA'
                        WHEN emp.porte_empresa = 3 THEN 'EMPRESA DE PEQUENO PORTE'
                        WHEN emp.porte_empresa = 5 THEN 'DEMAIS'
                        ELSE 'OUTRO'
                    END AS porte_empresa_descricao,
                    emp.ente_fed_resp,
                    
                    -- Estabelecimento
                    e.cd_matriz_filial,
                    e.nm_fantasia,
                    e.cd_sit_cadastro,
                    e.dt_sit_cadastro,
                    e.motivo_sit_cadastro,
                    m.motivo_sit_cadastro AS motivo_sit_cadastro_descricao,
                    e.nm_cidade_ext,
                    e.cd_pais,
                    p.pais AS pais_descricao,
                    e.dt_ini,
                    e.cnae_principal,
                    c.nm_cnae AS cnae_principal_descricao,
                    e.cnae_secundario,
                    
                    -- Endereço
                    e.tip_logradouro,
                    e.logradouro,
                    e.numero,
                    e.complemento,
                    e.bairro,
                    e.cep,
                    e.uf,
                    e.municipio,
                    mun.municipio AS municipio_descricao,
                    cc.latitude,
                    cc.longitude,
                    cc.generico,
                    
                    -- Contato
                    e.ddd_1,
                    e.tel_1,
                    e.ddd_2,
                    e.tel_2,
                    e.ddd_fax,
                    e.fax,
                    e.email,
                    e.sit_esp,
                    e.dt_sit_esp,
                    
                    -- Simples / MEI
                    s.op_simples,
                    s.dt_op_simples,
                    s.dt_exc_simples,
                    s.op_mei,
                    s.dt_op_mei,
                    s.dt_exc_mei,
                    
                    -- Situação
                    CASE 
                        WHEN e.cd_sit_cadastro = 1 THEN 'NULA'
                        WHEN e.cd_sit_cadastro = 2 THEN 'ATIVA'
                        WHEN e.cd_sit_cadastro = 3 THEN 'SUSPENSA'
                        WHEN e.cd_sit_cadastro = 4 THEN 'INAPTA'
                        WHEN e.cd_sit_cadastro = 8 THEN 'BAIXADA'
                        ELSE 'OUTRA'
                    END AS situacao_descricao
                FROM c_estabelecimentos e
                LEFT JOIN c_empresas emp ON e.cnpj_basico = emp.cnpj_basico
                LEFT JOIN c_cnaes c ON e.cnae_principal = c.cnae
                LEFT JOIN c_naturezas n ON emp.nat_juridica = n.cd_nat_juridica
                LEFT JOIN c_motivos m ON e.motivo_sit_cadastro = m.cd_motivo_sit_cadastro
                LEFT JOIN c_municipios mun ON e.municipio = mun.cd_municipio
                LEFT JOIN c_paises p ON e.cd_pais = p.cd_pais
                LEFT JOIN c_simples s ON e.cnpj_basico = s.cnpj_basico
                LEFT JOIN c_ceps cc ON cc.cep = e.cep
                WHERE e.cnpj_basico = %s
                AND e.cd_matriz_filial = 1
            """
            cur.execute(sql_empresa, [cnpj_basico])
            empresa = cur.fetchone()
            
            if not empresa:
                from django.http import Http404
                raise Http404("Empresa não encontrada")
            
            # ============================================================
            # 2. TODOS OS ESTABELECIMENTOS (MATRIZ + FILIAIS)
            # ============================================================
            sql_filiais = """
                SELECT 
                    e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
                    e.cnpj_ordem,
                    e.cnpj_dv,
                    e.cd_matriz_filial,
                    CASE 
                        WHEN e.cd_matriz_filial = 1 THEN 'MATRIZ'
                        WHEN e.cd_matriz_filial = 2 THEN 'FILIAL'
                        ELSE 'OUTRO'
                    END AS tipo,
                    e.nm_fantasia,
                    e.cd_sit_cadastro,
                    e.dt_sit_cadastro,
                    e.motivo_sit_cadastro,
                    m.motivo_sit_cadastro AS motivo_sit_cadastro_descricao,
                    e.dt_ini AS data_abertura,
                    e.cnae_principal,
                    c.nm_cnae AS atividade_principal,
                    e.cnae_secundario,
                    
                    -- Endereço
                    e.tip_logradouro,
                    e.logradouro,
                    e.numero,
                    e.complemento,
                    e.bairro,
                    e.cep,
                    e.uf,
                    e.municipio,
                    mun.municipio AS municipio_descricao,
                    cc.latitude,
                    cc.longitude,
                    cc.generico,
                    e.nm_cidade_ext,
                    e.cd_pais,
                    p.pais AS pais_descricao,
                    
                    -- Contato
                    e.ddd_1,
                    e.tel_1,
                    e.ddd_2,
                    e.tel_2,
                    e.ddd_fax,
                    e.fax,
                    e.email,
                    e.sit_esp,
                    e.dt_sit_esp,
                    
                    CASE 
                        WHEN e.cd_sit_cadastro = 1 THEN 'NULA'
                        WHEN e.cd_sit_cadastro = 2 THEN 'ATIVA'
                        WHEN e.cd_sit_cadastro = 3 THEN 'SUSPENSA'
                        WHEN e.cd_sit_cadastro = 4 THEN 'INAPTA'
                        WHEN e.cd_sit_cadastro = 8 THEN 'BAIXADA'
                        ELSE 'OUTRA'
                    END AS situacao_descricao
                FROM c_estabelecimentos e
                LEFT JOIN c_cnaes c ON e.cnae_principal = c.cnae
                LEFT JOIN c_motivos m ON e.motivo_sit_cadastro = m.cd_motivo_sit_cadastro
                LEFT JOIN c_municipios mun ON e.municipio = mun.cd_municipio
                LEFT JOIN c_paises p ON e.cd_pais = p.cd_pais
                LEFT JOIN c_ceps cc ON cc.cep = e.cep
                WHERE e.cnpj_basico = %s
                ORDER BY e.cnpj_ordem, e.cnpj_dv
            """
            cur.execute(sql_filiais, [cnpj_basico])
            estabelecimentos = cur.fetchall()
            total_filiais = len([e for e in estabelecimentos if e['cd_matriz_filial'] == 2])

            # Link do Google Maps: coordenada do CEP (c_ceps) ou endereco em texto
            # (CEP generico, que cobre o municipio inteiro, usa o endereco).
            # O segundo link busca pelo nome: o endereco fiscal da Receita as
            # vezes diverge do Maps e so o nome acha o ponto (ver core/maps.py).
            empresa['maps_url'] = montar_maps_url(empresa)
            empresa['maps_nome_url'] = montar_maps_nome_url(empresa)
            # WhatsApp so quando um dos telefones e celular (core/telefone.py)
            empresa['whatsapp_url'] = montar_whatsapp(
                empresa.get('ddd_1'), empresa.get('tel_1'),
                empresa.get('ddd_2'), empresa.get('tel_2'),
            )
            for est in estabelecimentos:
                # A razao social vem de c_empresas (uma por cnpj_basico): as
                # filiais so trazem nm_fantasia na consulta delas.
                if not est.get('razao_social'):
                    est['razao_social'] = empresa.get('razao_social')
                est['maps_url'] = montar_maps_url(est)
                est['maps_nome_url'] = montar_maps_nome_url(est)
                est['whatsapp_url'] = montar_whatsapp(
                    est.get('ddd_1'), est.get('tel_1'),
                    est.get('ddd_2'), est.get('tel_2'),
                )
            
            # ============================================================
            # 3. SÓCIOS (COM TODAS AS INFORMAÇÕES)
            # ============================================================
            sql_socios = """
                SELECT 
                    s.id_socio,
                    s.id_tipo_socio,
                    CASE 
                        WHEN s.id_tipo_socio = 1 THEN 'PESSOA JURÍDICA'
                        WHEN s.id_tipo_socio = 2 THEN 'PESSOA FÍSICA'
                        WHEN s.id_tipo_socio = 3 THEN 'ESTRANGEIRO'
                        ELSE 'OUTRO'
                    END AS tipo_socio_descricao,
                    s.nome_ou_razao_social AS nome,
                    s.cnpj_cpf,
                    s.qualif_socio,
                    q.nm_quals AS qualificacao_descricao,
                    s.dt_entrada AS data_entrada,
                    s.cd_pais,
                    p.pais AS pais_socio,
                    s.repr_legal,
                    s.nm_repr AS nome_representante,
                    s.cd_qualif_repr,
                    qr.nm_quals AS qualificacao_representante,
                    s.faixa_etaria,
                    CASE 
                        WHEN s.faixa_etaria = 1 THEN '0-12 anos'
                        WHEN s.faixa_etaria = 2 THEN '13-20 anos'
                        WHEN s.faixa_etaria = 3 THEN '21-30 anos'
                        WHEN s.faixa_etaria = 4 THEN '31-40 anos'
                        WHEN s.faixa_etaria = 5 THEN '41-50 anos'
                        WHEN s.faixa_etaria = 6 THEN '51-60 anos'
                        WHEN s.faixa_etaria = 7 THEN '61-70 anos'
                        WHEN s.faixa_etaria = 8 THEN '71-80 anos'
                        WHEN s.faixa_etaria = 9 THEN '81+ anos'
                        ELSE 'NÃO INFORMADA'
                    END AS faixa_etaria_descricao
                FROM c_socios s
                LEFT JOIN c_qualificacoes q ON s.qualif_socio = q.cd_quals
                LEFT JOIN c_qualificacoes qr ON s.cd_qualif_repr = qr.cd_quals
                LEFT JOIN c_paises p ON s.cd_pais = p.cd_pais
                WHERE s.cnpj_basico = %s
                ORDER BY s.id_socio
            """
            cur.execute(sql_socios, [cnpj_basico])
            socios = cur.fetchall()
            total_socios = len(socios)
            
    except Exception as e:
        logger.exception("Erro ao buscar detalhe da empresa: %s", e)
        from django.http import Http404
        raise Http404("Erro ao buscar empresa")
    finally:
        if conn:
            conn.close()
    
    context = {
        'empresa': empresa,
        'estabelecimentos': estabelecimentos,
        'socios': socios,
        'total_socios': total_socios,
        'total_filiais': total_filiais,
        'total_estabelecimentos': len(estabelecimentos),
        'next_url': next_url,
    }
    
    return render(request, 'core/detalhe.html', context)

def dossie_empresa(request, cnpj):
    """
    Dossie da empresa em PDF (mesma base do detalhe, saida para papel).

    Publica como a consulta. O log de acesso reaproveita o tipo do detalhe
    com 'dossie' no campo detalhe, entao o relatorio de acesso ja mostra
    quantos dossies foram baixados sem precisar de tipo novo em model.
    """
    from django.http import Http404, HttpResponse

    from core.consultas_empresa import carregar_dossie
    from core.dossie_pdf import gerar_pdf_dossie

    registrar_acesso(request, TIPO_DETALHE_EMPRESA, f'dossie cnpj={cnpj[:20]}')

    conn = None
    try:
        conn = get_postgres_connection()
        dados = carregar_dossie(conn, cnpj)
    except LookupError:
        raise Http404('Empresa nao encontrada')
    except Exception as e:
        logger.exception('Erro ao montar dossie de %s: %s', cnpj, e)
        raise Http404('Erro ao montar o dossie')
    finally:
        if conn:
            conn.close()

    pdf = gerar_pdf_dossie(dados)

    nome_arquivo = dados['empresa'].get('cnpj_completo') or cnpj
    resposta = HttpResponse(pdf, content_type='application/pdf')
    resposta['Content-Disposition'] = (
        f'attachment; filename="dossie-{nome_arquivo}.pdf"'
    )
    resposta['Content-Length'] = str(len(pdf))
    return resposta




def _resumo_filtros(filtros, opcoes):
    """Texto curto do recorte para o cabecalho e o PDF."""
    partes = []
    if filtros.get('uf'):
        partes.append(f"UF: {filtros['uf']}")
    if filtros.get('cidade'):
        nome = next((c['nome'] for c in opcoes.get('cidades', [])
                     if str(c['codigo']) == str(filtros['cidade'])), None)
        partes.append(f"Cidade: {nome or filtros['cidade']}")
    if filtros.get('cnaes'):
        nomes = {str(c['cnae']): c['nm_cnae'] for c in opcoes.get('cnaes', [])}
        escolhidos = []
        for codigo in filtros['cnaes']:
            nome = nomes.get(str(codigo))
            escolhidos.append(f"{codigo} - {nome}" if nome else str(codigo))
        partes.append('CNAE: ' + '; '.join(escolhidos))
    if filtros.get('situacao'):
        from core.estatisticas_filtros import SIT_ROTULO
        partes.append(f"Situação: {SIT_ROTULO.get(filtros['situacao'], '')}")
    if filtros.get('porte'):
        from core.estatisticas_filtros import PORTE_NOME
        partes.append(f"Porte: {PORTE_NOME.get(filtros['porte'], '')}")
    return ' | '.join(partes)


def _url_empresas_estatisticas(filtros):
    """Leva o recorte de /estatisticas/ para a lista de empresas."""
    from core.estatisticas_filtros import SIT_LABEL
    from urllib.parse import urlencode
    pares = []
    if filtros.get('uf'):
        pares.append(('uf', filtros['uf']))
    if filtros.get('cidade'):
        pares.append(('municipio', filtros['cidade']))
    for cnae in filtros.get('cnaes') or []:
        pares.append(('cnae', cnae))
    if filtros.get('situacao'):
        pares.append(('situacao', SIT_LABEL.get(filtros['situacao'], '')))
    if filtros.get('porte'):
        pares.append(('porte', filtros['porte']))
    query = urlencode(pares)
    return reverse('core:lista') + (('?' + query) if query else '')


def _url_pdf_estatisticas(filtros):
    from urllib.parse import urlencode
    pares = []
    for k, v in filtros.items():
        if v in (None, '', []):
            continue
        if isinstance(v, (list, tuple)):
            for item in v:
                pares.append((k if k != 'cnaes' else 'cnae', item))
        else:
            pares.append((k, v))
    query = urlencode(pares)
    return reverse('core:estatisticas_pdf') + (('?' + query) if query else '')


def estatisticas(request):
    """
    Exibe estatísticas lendo diretamente da tabela c_estatisticas_totais (em < 5ms).

    Com filtros (UF, cidade, CNAE, situação, porte), lê as categorias
    pré-agregadas `filtro_uf_*`; cidade+CNAE juntos usam consulta estreita
    (as duas dimensões recortam muito).
    """
    from core import estatisticas_filtros as estat_filtros

    conn = None
    context = {}
    filtros = estat_filtros.filtros_do_request(request)
    context['filtros'] = filtros
    try:
        conn = get_postgres_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(r"""
                SELECT categoria, chave, descricao, valor, atualizado_em
                FROM c_estatisticas_totais
                WHERE categoria NOT LIKE 'filtro\_%'
                ORDER BY categoria, valor DESC
            """)
            linhas = cur.fetchall()
            context['opcoes'] = estat_filtros.carregar_opcoes(conn, filtros.get('uf'))
            context['situacoes_opcoes'] = estat_filtros.SITUACOES
            context['portes_opcoes'] = estat_filtros.PORTES
            selecionados = [c for c in context['opcoes']['cnaes']
                            if c['cnae'] in (filtros.get('cnaes') or [])]
            context['cnaes_selecionados'] = selecionados
            recalculo = status_recalculo(conn)

            if not linhas and recalculo is not None and not recalculo['ativo']:
                # Base vazia (carga inicial): o recalculo leva ~40 min e nao
                # pode rodar dentro do request (estoura o timeout de 300 s do
                # gunicorn/nginx). Dispara em background; a pagina avisa e se
                # atualiza sozinha.
                try:
                    iniciar_recalculo_background()
                    context['recalculo_iniciado'] = True
                    recalculo = status_recalculo(conn)
                except Exception as exc:
                    logger.exception("Erro ao disparar o recalculo inicial: %s", exc)
                    context['recalculo_erro_disparo'] = str(exc)

            context['recalculo'] = recalculo

            por_cat = {}
            ultima_data = None
            for r in linhas:
                por_cat.setdefault(r['categoria'], []).append(r)
                if not ultima_data or (r['atualizado_em'] and r['atualizado_em'] > ultima_data):
                    ultima_data = r['atualizado_em']

            geral = {r['chave']: r['valor'] for r in por_cat.get('geral', [])}
            situacoes_dict = {r['chave']: r['valor'] for r in por_cat.get('situacao', [])}
            ufs = por_cat.get('uf', [])

            context['totais'] = {
                'total_matrizes': geral.get('total_matrizes', 0),
                'total_ativas': situacoes_dict.get('ATIVA', 0),
                'total_inaptas': situacoes_dict.get('INAPTA', 0),
                'total_baixadas': situacoes_dict.get('BAIXADA', 0),
                'total_suspensas': situacoes_dict.get('SUSPENSA', 0),
                'total_nulas': situacoes_dict.get('NULA', 0),
                'total_ufs': len(ufs),
            }

            simples_dict = {r['chave']: r['valor'] for r in por_cat.get('simples', [])}
            mei_dict = {r['chave']: r['valor'] for r in por_cat.get('mei', [])}
            context['simples_mei'] = {
                'total_simples': simples_dict.get('S', 0),
                'total_mei': mei_dict.get('S', 0),
            }

            context['top_ufs'] = [
                {'uf': r['chave'], 'total': r['valor']}
                for r in ufs[:10]
            ]

            context['situacoes'] = [
                {'situacao': r['chave'], 'total': r['valor']}
                for r in por_cat.get('situacao', [])
            ]

            context['portes'] = [
                {'porte': r['descricao'], 'total': r['valor']}
                for r in por_cat.get('porte', [])
            ]

            context['top_cnaes'] = [
                {'cnae_principal': r['chave'], 'nm_cnae': r['descricao'], 'total': r['valor']}
                for r in por_cat.get('cnae', [])[:10]
            ]

            context['top_naturezas'] = [
                {'codigo': r['chave'], 'descricao': r['descricao'], 'total': r['valor']}
                for r in por_cat.get('natureza', [])[:10]
            ]

            anos = por_cat.get('ano', [])
            anos.sort(key=lambda x: int(x['chave']) if x['chave'].isdigit() else 0, reverse=True)
            context['por_ano'] = [
                {'ano': int(r['chave']), 'total': r['valor']}
                for r in anos[:15]
            ]

            top_mun = []
            for r in por_cat.get('municipio', [])[:10]:
                partes = (r['descricao'] or '').split('|')
                nome = partes[0] if len(partes) > 0 else 'NÃO INFORMADO'
                uf_mun = partes[1] if len(partes) > 1 else ''
                top_mun.append({
                    'codigo': r['chave'],
                    'nome_municipio': nome,
                    'uf': uf_mun,
                    'total': r['valor']
                })
            context['top_municipios'] = top_mun

            socios_dict = {r['chave']: r['valor'] for r in por_cat.get('socios', [])}
            context['socios'] = {
                'total_socios': socios_dict.get('total_socios', 0),
                'total_empresas_com_socios': socios_dict.get('empresas_com_socios', 0),
            }

            if ultima_data:
                context['ultima_atualizacao'] = ultima_data.strftime('%d/%m/%Y %H:%M:%S')

        # Recorte escolhido pelo usuario: substitui os numeros globais.
        filtros_ativos = any(filtros.values())
        context['filtros_ativos'] = filtros_ativos
        if filtros_ativos and conn is not None:
            try:
                context.update(estat_filtros.consultar(conn, filtros))
                # Sem agregados por natureza/socios/Simples dentro do recorte.
                context['top_naturezas'] = []
                context['socios'] = None
                context['simples_mei'] = None
                context['filtros_resumo'] = _resumo_filtros(
                    filtros, context.get('opcoes') or {})
            except Exception as exc:
                logger.exception('Falha ao aplicar filtros de estatisticas: %s', exc)
                context['filtros_erro'] = (
                    'Nao foi possivel aplicar o recorte agora. '
                    'Tente novamente ou remova os filtros.'
                )
                context['filtros_ativos'] = False

        context['pdf_url'] = _url_pdf_estatisticas(filtros)
        context['empresas_url'] = _url_empresas_estatisticas(filtros)

    except Exception as e:
        logger.exception("Erro ao carregar estatísticas: %s", e)
    finally:
        if conn:
            conn.close()

    # Botao para o admin do ProjetoCargaDados (estatisticas de carga da RFB).
    # Vazio em producao: o template so mostra o botao com a URL preenchida e
    # para superusuario, como o "Recalcular Totais do Banco".
    context['carga_admin_url'] = getattr(settings, 'CARGA_ADMIN_URL', '') or ''

    if request.GET.get('parcial') == '1':
        return render(request, 'core/_estatisticas_resultado.html', context)

    return render(request, 'core/estatisticas.html', context)

def estatisticas_pdf(request):
    """PDF da pagina de estatisticas, respeitando os filtros da querystring."""
    from core import estatisticas_filtros as estat_filtros
    from core.estatisticas_pdf import gerar_pdf_estatisticas

    filtros = estat_filtros.filtros_do_request(request)
    conn = None
    try:
        conn = get_postgres_connection()
        opcoes = estat_filtros.carregar_opcoes(conn, filtros.get('uf'))
        dados = estat_filtros.consultar(conn, filtros)
        resumo = _resumo_filtros(filtros, opcoes)
        pdf = gerar_pdf_estatisticas(dados, resumo=resumo)
    except Exception as exc:
        logger.exception('Falha ao gerar PDF de estatisticas: %s', exc)
        return HttpResponse('Nao foi possivel gerar o PDF agora.',
                            content_type='text/plain; charset=utf-8', status=500)
    finally:
        if conn:
            conn.close()

    resposta = HttpResponse(pdf, content_type='application/pdf')
    resposta['Content-Disposition'] = (
        'attachment; filename="estatisticas-busquecnpj.pdf"')
    return resposta


def health_deep(request):
    """
    Health check profundo: testa conexao real com o Postgres bancocnpj.

    Devolve JSON:
      {"status": "ok", "db": "postgres", "ms": 12}
      {"status": "error", "db": "postgres", "erro": "...", "ms": 3000}

    Sempre HTTP 200 (o menu le o JSON, nao o HTTP code).
    """
    from django.http import JsonResponse

    inicio = time.monotonic()
    conn = None
    try:
        conn = get_postgres_connection()
        # Timeout curto: statement_timeout so vale dentro da transacao
        cur = conn.cursor()
        cur.execute("SET LOCAL statement_timeout = 3000")
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()

        ms = int((time.monotonic() - inicio) * 1000)
        return JsonResponse({'status': 'ok', 'db': 'postgres', 'ms': ms})

    except Exception as exc:
        ms = int((time.monotonic() - inicio) * 1000)
        logger.warning('Health deep cnpj (postgres) falhou: %s', exc)
        return JsonResponse({
            'status': 'error',
            'db': 'postgres',
            'erro': str(exc)[:200],
            'ms': ms,
        })
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

def recalcular_totais_banco():
    """
    Chama a SP de recalculo direto na conexao do request.

    NAO use em view: a SP leva ~40 min na base de 74,4 M e estoura o timeout
    de 300 s do gunicorn/nginx. O caminho normal e `manage.py
    recalcular_totais` (disparado em background pela view do botao).
    """
    inicio = time.time()
    conn = get_postgres_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("CALL sp_recalcular_estatisticas_totais();")
        conn.commit()
    finally:
        conn.close()
    return round(time.time() - inicio, 2)


@login_required
@require_POST
def recalcular_totais(request):
    """
    Dispara o recalculo dos totais em segundo plano.

    A SP troca as tabelas por RENAME (a pagina nunca fica sem dados), mas o
    calculo leva ~40 min - nao pode rodar dentro do request. Quem faz o
    trabalho e o management command `recalcular_totais`, que grava o status
    em c_estatisticas_recalculo.
    """
    if not request.user.is_superuser:
        raise PermissionDenied("Apenas administradores podem recalcular os totais.")

    status = None
    conn = None
    try:
        conn = get_postgres_connection()
        status = status_recalculo(conn)
    except Exception as exc:
        logger.exception("Erro ao ler o status do recalculo: %s", exc)
    finally:
        if conn:
            conn.close()

    if status is None:
        messages.error(
            request,
            'Sem status de recalculo: a tabela c_estatisticas_recalculo nao existe '
            'ou o bancocnpj nao respondeu. Aplique sql/estatisticas_totais.sql '
            '(ou verifique a conexao) e tente de novo.',
        )
        return redirect('core:estatisticas')

    if status['ativo']:
        messages.info(
            request,
            'Ja existe um recalculo em andamento. A pagina se atualiza sozinha '
            'quando ele terminar.',
        )
        return redirect('core:estatisticas')

    try:
        iniciar_recalculo_background()
        messages.success(
            request,
            'Recalculo iniciado em segundo plano (cerca de 40 minutos nesta base). '
            'Os numeros atuais continuam no ar ate a troca das tabelas, no fim.',
        )
    except Exception as exc:
        logger.exception("Erro ao disparar o recalculo dos totais: %s", exc)
        messages.error(request, f"Erro ao disparar o recalculo: {exc}")

    return redirect('core:estatisticas')
