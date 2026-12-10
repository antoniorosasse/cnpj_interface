# cnpj_interface/chat/services/sql_executor.py
"""
Executor de SQL do chat IA.

Conecta no Postgres como usuario read-only (chat_ia), roda o SQL
ja validado pelo sql_validator e devolve as linhas como list[dict].

Camadas de seguranca:
  - Conexao com readonly=True (redundante com GRANT SELECT do Postgres)
  - statement_timeout por query (CHAT_SQL_TIMEOUT)
  - Limite de linhas (CHAT_SQL_MAX_ROWS)
  - Fecha conexao sempre (finally)

Sem acentos no codigo. Comentarios em PT-BR sem acento.
"""

import os
import time
import logging
import re

import psycopg2
import psycopg2.extras
from django.conf import settings

from .sql_validator import ValidationResult
from typing import Optional


logger = logging.getLogger(__name__)


# ============================================================
# CONFIGURACAO (lida do .env / settings)
# ============================================================

def _get_config() -> dict:
    """Le a config do usuario read-only, com fallback para PG_*."""
    return {
        'host': os.getenv('CHAT_PG_HOST') or getattr(settings, 'PG_HOST', None) or 'localhost',
        'port': int(os.getenv('CHAT_PG_PORT') or getattr(settings, 'PG_PORT', None) or 5432),
        'dbname': os.getenv('CHAT_PG_DB') or getattr(settings, 'PG_DB', None) or 'bancocnpj',
        'user': os.getenv('CHAT_PG_USER') or 'chat_ia',
        'password': os.getenv('CHAT_PG_PASSWORD') or '',
        'connect_timeout': 5,
    }


def _get_timeout() -> int:
    return int(os.getenv('CHAT_SQL_TIMEOUT', '10'))


def _timeout_para_sql(sql: str) -> int:
    """Timeout em ms: agregacao (GROUP BY) pode varrer a base inteira.

    Ex.: "empresas ativas por UF" leva ~25 s e devolve 28 linhas; o timeout
    de listagem (30 s) e' apertado e derrubava a resposta. Agregacoes sem
    LIMIT ganham um teto maior; listagens continuam com o timeout normal.
    """
    timeout_ms = _get_timeout() * 1000
    upper = (sql or '').upper()
    if ' GROUP BY ' in upper and ' LIMIT ' not in upper:
        timeout_ms = max(timeout_ms, 45000)
    return timeout_ms


def _get_max_rows() -> int:
    return int(os.getenv('CHAT_SQL_MAX_ROWS', '1000'))


# ============================================================
# EXCECOES
# ============================================================

class SQLExecutionError(Exception):
    """Erro ao executar SQL no Postgres."""
    pass


# ============================================================
# FUNCAO PRINCIPAL
# ============================================================

def executar_sql(validation: Optional[ValidationResult],
                 max_rows: Optional[int] = None) -> dict:
    """
    Executa o SQL de um ValidationResult e devolve as linhas.

    Retorna dict:
      {
        'ok': bool,
        'rows': list[dict],
        'colunas': list[str],
        'erro': str | None,
        'tempo_ms': int,
        'total_linhas': int,
        'truncado': bool,
      }

    max_rows: teto de linhas desta execucao. None = CHAT_SQL_MAX_ROWS (tela).
    O export do chat passa um teto maior, sem mudar o comportamento da tela.
    """
    if validation is None or not validation.sql:
        return {
            'ok': False,
            'rows': [],
            'colunas': [],
            'erro': 'ValidationResult vazio.',
            'tempo_ms': 0,
            'total_linhas': 0,
            'truncado': False,
        }

    sql = validation.sql
    # C10: o LLM as vezes gera `cnpj_basico IN (SELECT ... c_simples op_mei='S')`,
    # que forca hash de 26M linhas. A reescrita para EXISTS so' era aplicada no
    # caminho de contagem; aqui vale para o SQL executado tambem.
    sql = _reescrever_ordem_capital_cte(sql)
    sql = _reescrever_socios_para_pontos(sql)
    sql = _simples_in_para_exists(sql)
    sql = _socios_group_by_para_count(sql)
    max_rows = max_rows or _get_max_rows()
    timeout_ms = _timeout_para_sql(sql)
    cfg = _get_config()

    if not cfg['password']:
        return {
            'ok': False,
            'rows': [],
            'colunas': [],
            'erro': 'CHAT_PG_PASSWORD nao configurada no .env.',
            'tempo_ms': 0,
            'total_linhas': 0,
            'truncado': False,
        }

    conn = None
    cursor = None
    inicio = time.monotonic()

    try:
        conn = psycopg2.connect(**cfg)
        # Modo read-only: qualquer tentativa de escrita falha no proprio PG
        conn.set_session(readonly=True, autocommit=False)

        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        # statement_timeout so vale para a transacao atual
        cursor.execute(f'SET LOCAL statement_timeout = {timeout_ms}')

        # Executa o SELECT
        cursor.execute(sql)

        # Nome das colunas
        colunas = [d.name for d in cursor.description] if cursor.description else []

        # Pega ate max_rows+1 para detectar truncamento
        rows_raw = cursor.fetchmany(max_rows + 1)
        truncado = len(rows_raw) > max_rows
        if truncado:
            rows_raw = rows_raw[:max_rows]

        # RealDictRow -> dict comum (mais facil de serializar)
        rows = [dict(r) for r in rows_raw]

        conn.rollback()  # nada para commitar, mas fecha a transacao limpa

        tempo_ms = int((time.monotonic() - inicio) * 1000)

        return {
            'ok': True,
            'rows': rows,
            'colunas': colunas,
            'erro': None,
            'tempo_ms': tempo_ms,
            'total_linhas': len(rows),
            'truncado': truncado,
        }

    except psycopg2.errors.QueryCanceled as exc:
        logger.warning('Query cancelada por timeout: %s', exc)
        return {
            'ok': False,
            'rows': [],
            'colunas': [],
            'erro': (f'Query excedeu o tempo limite de {_get_timeout()}s. '
                     'Refine o filtro (cidade, atividade ou periodo) e tente '
                     'de novo.'),
            'tempo_ms': int((time.monotonic() - inicio) * 1000),
            'total_linhas': 0,
            'truncado': False,
        }

    except psycopg2.Error as exc:
        logger.exception('Erro do Postgres ao executar SQL')
        return {
            'ok': False,
            'rows': [],
            'colunas': [],
            'erro': f'Erro no Postgres: {exc.pgerror or exc}',
            'tempo_ms': int((time.monotonic() - inicio) * 1000),
            'total_linhas': 0,
            'truncado': False,
        }

    except Exception as exc:
        logger.exception('Erro inesperado ao executar SQL')
        return {
            'ok': False,
            'rows': [],
            'colunas': [],
            'erro': f'Erro inesperado: {exc}',
            'tempo_ms': int((time.monotonic() - inicio) * 1000),
            'total_linhas': 0,
            'truncado': False,
        }

    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _pos_top_level(sql, palavra):
    """Posicao do primeiro keyword no nivel zero (fora de strings/parenteses)."""
    alvo = palavra.upper()
    i = 0
    profundidade = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < len(sql):
                if sql[i] == "'":
                    if i + 1 < len(sql) and sql[i + 1] == "'":
                        i += 2
                        continue
                    break
                i += 1
        elif ch == '(':
            profundidade += 1
        elif ch == ')':
            profundidade = max(0, profundidade - 1)
        elif profundidade == 0 and sql[i:i + len(alvo)].upper() == alvo:
            antes = sql[i - 1] if i > 0 else ' '
            depois = sql[i + len(alvo)] if i + len(alvo) < len(sql) else ' '
            if not (antes.isalnum() or antes == '_') and not (
                    depois.isalnum() or depois == '_'):
                return i
        i += 1
    return -1


def _simples_in_para_exists(sql):
    """Troca `cnpj_basico IN (SELECT ... c_simples op_mei='S')` por EXISTS."""
    padrao = re.compile(
        r'\b([\w.]+)\.cnpj_basico\s+IN\s*\(\s*SELECT\s+cnpj_basico\s+'
        r'FROM\s+c_simples\s+WHERE\s+op_mei\s*=\s*\'S\'\s*\)',
        re.IGNORECASE)
    return padrao.sub(
        lambda m: (f'EXISTS (SELECT 1 FROM c_simples s '
                   f'WHERE s.cnpj_basico = {m.group(1)}.cnpj_basico '
                   f'AND s.op_mei = \'S\')'),
        sql)


def _reescrever_ordem_capital_cte(sql):
    """C8 ('ordene por capital'): o PG 18 inline a subquery OFFSET 0, e o plano
    vira 29 s. Converte para CTE MATERIALIZED (0,76 s). So' a forma com
    OFFSET 0, quando ainda nao ha CTE."""
    if 'MATERIALIZED' in sql.upper():
        return sql
    if sql.upper().lstrip().startswith('WITH '):
        return sql
    if not re.search(r'ORDER\s+BY\s+(?:[\w.]+\.)?capital_social\s+DESC', sql, re.I):
        return sql
    m = re.search(
        r'FROM\s*\(\s*(SELECT\s+[\s\S]*?FROM\s+c_estabelecimentos\s+\w+'
        r'\s+WHERE\s+[\s\S]*?)\s+OFFSET\s+0\s*\)\s+(\w+)',
        sql, re.I)
    if not m:
        return sql
    inner, alias = m.group(1), m.group(2)
    return (f'WITH {alias} AS MATERIALIZED ( {inner} ) '
            + sql[:m.start()]
            + f' FROM {alias} '
            + sql[m.end():])


def _reescrever_socios_para_pontos(sql):
    """L6 ('mais de N socios'): o SQL agrega c_socios (28,7 M) ou conta por
    linha. Troca por FROM c_mapa_pontos_cnae (qtd_socios materializado), que
    com o indice parcial idx_mapa_qtd_socios responde em ~2 s.

    So' dispara quando o SQL de fato usa c_socios (nao em 'mais de N filiais'
    nem em agregacao COUNT de outro tipo)."""
    if re.match(r'^\s*SELECT\s+COUNT\s*\(', sql, re.I):
        return sql  # agregacao: nao vira lista
    if 'c_socios' not in sql.lower():
        return sql  # so quando o filtro de socios veio de c_socios
    m = re.search(r'HAVING\s+COUNT\(\*\)\s*(>=?|<=?|<>|>|<)\s*(\d+)', sql, re.I)
    if not m:
        m = re.search(r'COUNT\(\*\)\s+FROM\s+c_socios[^)]*\)\s*(>=?|<=?|<>|>|<)\s*(\d+)', sql, re.I)
    if not m:
        return sql
    op, n = m.group(1), m.group(2)
    cidade = re.search(r"municipio\s+ILIKE\s+'%([^%]+)%'", sql, re.I)
    uf = re.search(r"e\.uf\s*=\s*'([A-Za-z]{2})'", sql, re.I)
    situacao = re.search(r"cd_sit_cadastro\s*=\s*(\d+)", sql, re.I)
    conds = ['p.cd_matriz_filial = 1']
    if cidade:
        conds.append(f"p.municipio IN (SELECT cd_municipio FROM c_municipios "
                      f"WHERE municipio ILIKE '%{cidade.group(1)}%')")
    elif uf:
        conds.append(f"p.uf = '{uf.group(1).upper()}'")
    else:
        return sql
    if situacao:
        conds.append(f'p.cd_sit_cadastro = {situacao.group(1)}')
    conds.append(f'p.qtd_socios {op} {n}')
    return f"""SELECT p.cnpj_completo, substr(p.cnpj_completo,1,8) AS cnpj_basico,
       emp.razao_social, e.nm_fantasia, m.municipio, p.uf,
       p.cnae_subclasse AS cnae_codigo, c.nm_cnae AS cnae_nome, p.dt_ini,
       p.qtd_socios,
       CASE p.cd_sit_cadastro WHEN 2 THEN 'ATIVA' WHEN 3 THEN 'SUSPENSA'
         WHEN 4 THEN 'INAPTA' WHEN 8 THEN 'BAIXADA' ELSE 'NULA' END AS situacao
  FROM c_mapa_pontos_cnae p
  JOIN c_empresas emp ON emp.cnpj_basico = substr(p.cnpj_completo, 1, 8)
  JOIN c_estabelecimentos e ON e.cnpj_basico = substr(p.cnpj_completo,1,8)
     AND e.cnpj_ordem = substr(p.cnpj_completo,9,4)
     AND e.cnpj_dv = substr(p.cnpj_completo,13,2)
  LEFT JOIN c_municipios m ON m.cd_municipio = p.municipio
  LEFT JOIN c_cnaes c ON c.cnae = p.cnae_subclasse
 WHERE {' AND '.join(conds)}
 LIMIT 100"""


def _socios_group_by_para_count(sql):
    """Troca `cnpj_basico IN (SELECT ... c_socios GROUP BY HAVING COUNT(*)>N)`
    por subquery correlacionada `(SELECT COUNT(*) ... ) op N`, que usa o
    indice idx_socios_cnpj_basico e para cedo (L6: 37 s -> segundos)."""
    padrao = re.compile(
        r'\b([\w.]+)\.cnpj_basico\s+IN\s*\(\s*SELECT\s+s\.cnpj_basico'
        r'\s+FROM\s+c_socios\s+s\s+GROUP\s+BY\s+s\.cnpj_basico'
        r'\s+HAVING\s+COUNT\(\*\)\s*(>=?|>)\s*(\d+)\s*\)',
        re.IGNORECASE)
    # So' > e >=: com <=/< o (SELECT COUNT(*)) contaria tambem quem nao
    # tem socio (COUNT=0), mudando o resultado do GROUP BY.
    return padrao.sub(
        lambda m: (f'(SELECT COUNT(*) FROM c_socios s '
                   f'WHERE s.cnpj_basico = {m.group(1)}.cnpj_basico) '
                   f'{m.group(2)} {m.group(3)}'),
        sql)


def _simples_join_para_exists(sql):
    """No COUNT, troca JOIN c_simples por EXISTS (MEI).

    O JOIN forca o COUNT a passar por 26M de linhas de simples; o EXISTS
    permite nested-loop pelo indice de cnpj_basico e cai de ~34 s para ~3 s.
    """
    m = re.search(
        r'\bJOIN\s+c_simples\s+(\w+)\s+ON\s+\1\.cnpj_basico\s*=\s*([\w.]+)\.cnpj_basico',
        sql, re.IGNORECASE)
    if not m:
        return sql
    alias, base = m.group(1), m.group(2)
    sql = sql[:m.start()] + sql[m.end():]
    exists = (f"EXISTS (SELECT 1 FROM c_simples {alias} "
              f"WHERE {alias}.cnpj_basico = {base}.cnpj_basico "
              f"AND {alias}.op_mei = 'S')")
    # Substitui a condicao do alias removido pelo EXISTS.
    sql = re.sub(
        r"\bAND\s+" + re.escape(alias) + r"\.op_mei\s*=\s*'S'",
        'AND ' + exists, sql, count=1, flags=re.IGNORECASE)
    return sql


def _limpar_para_contagem(sql):
    """Transforma um SELECT de listagem em SELECT COUNT(*), sem ORDER/LIMIT."""
    if not sql or not sql.lstrip().upper().startswith('SELECT'):
        return None
    sql = sql.strip().rstrip(';')
    upper = sql.upper()
    pos_order = _pos_top_level(sql, 'ORDER BY')
    pos_limit = _pos_top_level(sql, 'LIMIT')
    fim = len(sql)
    for pos in (pos_order, pos_limit):
        if pos >= 0:
            fim = min(fim, pos)
    if fim <= 0:
        return None
    # Agregacao nao tem "total de linhas da listagem" para contar.
    if ' GROUP BY ' in upper:
        return None
    # UNION/DISTINCT impedem o COUNT(*) direto no corpo: envolve a consulta
    # original e conta as linhas que ela devolveria. Sem isso a busca de
    # CNAE com ILIKE+vetor (UNION) ficava sem total real.
    if ' UNION ' in upper or ' DISTINCT ' in upper:
        interna = sql[:fim].strip()
        if not interna:
            return None
        return 'SELECT COUNT(*) AS total FROM (' + interna + ') AS sub'
    pos_from = _pos_top_level(sql, 'FROM')
    if pos_from < 0:
        return None
    corpo = sql[pos_from:fim].strip()
    if not corpo:
        return None

    # Se o WHERE so' usa a tabela base, remove JOINs de exibicao do COUNT.
    # Ex.: listagem de Curitiba faz JOIN em c_empresas/c_cnaes/c_municipios
    # apenas para as colunas; o COUNT fica 0,2 s em vez de 40 s.
    pos_where = _pos_top_level(corpo, 'WHERE')
    pos_join = _pos_top_level(corpo, 'JOIN')
    if pos_where > 0 and pos_join > pos_where:
        pass
    if pos_where > 0 and pos_join > 0 and pos_join < pos_where:
        where_sql = corpo[pos_where:]
        aliases = re.findall(r'\bJOIN\s+[\w.]+\s+(\w+)\b', corpo[pos_join:pos_where],
                             re.IGNORECASE)
        if aliases and not any(re.search(r'\b' + re.escape(a) + r'\.',
                                         where_sql) for a in aliases):
            corpo = corpo[:pos_join] + where_sql
    # Cidade por codigo IBGE: o UF e' redundante no COUNT e atrapalha o
    # indice (municipio, sit, dt_ini). Remove so' no COUNT.
    if re.search(r'\.municipio\s*=\s*\(\s*SELECT', corpo, re.IGNORECASE):
        corpo = re.sub(r"\bAND\s+\w+\.uf\s*=\s*'[A-Z]{2}'",
                       '', corpo, count=1, flags=re.IGNORECASE)
    corpo = _simples_in_para_exists(corpo)
    corpo = _simples_join_para_exists(corpo)
    return 'SELECT COUNT(*) AS total ' + corpo


def contar_linhas(sql, timeout_ms=5000):
    """Conta as linhas de um SELECT de listagem; None se nao der para contar."""
    count_sql = _limpar_para_contagem(sql)
    if not count_sql:
        return None
    cfg = _get_config()
    if not cfg['password']:
        return None
    conn = None
    try:
        conn = psycopg2.connect(**cfg)
        conn.set_session(readonly=True, autocommit=False)
        cur = conn.cursor()
        cur.execute(f'SET LOCAL statement_timeout = {int(timeout_ms)}')
        cur.execute(count_sql)
        valor = cur.fetchone()[0]
        conn.rollback()
        return int(valor) if valor is not None else None
    except Exception:
        logger.exception('Falha ao contar o total real da listagem')
        return None
    finally:
        if conn is not None:
            conn.close()
