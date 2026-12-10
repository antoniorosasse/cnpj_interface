# cnpj_interface/chat/services/sql_validator.py
"""
Validador de SQL do chat IA.

Aplica 4 camadas de seguranca:
  1. So permite SELECT (bloqueia DDL/DML)
  2. Nao permite multiplas queries (bloqueia ';' fora de strings)
  3. Forca LIMIT (garante que nenhuma query retorne mais que o limite)
  4. Nao permite funcoes perigosas do Postgres (pg_sleep, dblink, etc)
"""

import re
from dataclasses import dataclass

# ============================================================
# CONSTANTES
# ============================================================

DEFAULT_MAX_ROWS = 1000

PALAVRAS_PROIBIDAS = [
    'DROP', 'CREATE', 'ALTER', 'TRUNCATE', 'RENAME',
    'INSERT', 'UPDATE', 'DELETE', 'MERGE', 'UPSERT',
    'GRANT', 'REVOKE',
    'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'BEGIN', 'START',
    'COPY', 'VACUUM', 'ANALYZE', 'CLUSTER', 'REINDEX',
    'EXPLAIN', 'DO', 'CALL', 'LISTEN', 'NOTIFY', 'LOAD',
    'SET', 'RESET', 'DISCARD',
    'PG_READ_FILE', 'PG_WRITE_FILE', 'PG_LS_DIR', 'PG_STAT_FILE',
    'LO_IMPORT', 'LO_EXPORT',
    'DBLINK', 'POSTGRES_FDW', 'PG_SLEEP',
]

FUNCOES_PERIGOSAS = [
    'PG_SLEEP',
    'PG_TERMINATE_BACKEND',
    'PG_CANCEL_BACKEND',
    'SET_CONFIG',
]

REGEX_SELECT_INICIO = re.compile(r'^\s*(SELECT|WITH)\b', re.IGNORECASE)
REGEX_LIMIT = re.compile(r'\bLIMIT\s+(\d+)\b', re.IGNORECASE)
REGEX_COMENTARIO_LINHA = re.compile(r'--[^\n]*')
REGEX_COMENTARIO_BLOCO = re.compile(r'/\*.*?\*/', re.DOTALL)

# ============================================================
# EXCECOES
# ============================================================

class SQLValidationError(Exception):
    """Levantada quando a query falha na validacao."""
    pass


@dataclass
class ValidationResult:
    """Resultado da validacao."""
    sql: str
    original_sql: str
    teve_limit: bool
    limit_valor: int

# ============================================================
# HELPERS
# ============================================================

def _remover_comentarios(sql: str) -> str:
    """Remove comentarios de linha e de bloco."""
    sql = REGEX_COMENTARIO_BLOCO.sub(' ', sql)
    sql = REGEX_COMENTARIO_LINHA.sub(' ', sql)
    return sql


def _normalizar_espacos(sql: str) -> str:
    """Colapsa espacos em branco multiplos em um unico espaco."""
    return re.sub(r'\s+', ' ', sql).strip()


def _remover_strings(sql: str) -> str:
    """Remove literais de string (ex: 'DROP') para nao gerar falsos positivos."""
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def _tem_multiplas_queries(sql: str) -> bool:
    """Camada 2: detecta ';' que separa queries (ignora ';' dentro de strings)."""
    # remove strings literais para nao confundir ';' dentro delas
    sql_sem_strings = _remover_strings(sql)
    # remove ponto e virgula final (permitido)
    sql_sem_ponto_final = sql_sem_strings.rstrip().rstrip(';')
    return ';' in sql_sem_ponto_final


def _validar_select_only(sql: str) -> None:
    """Camada 1 + 4: so permite SELECT e bloqueia funcoes/palavras perigosas."""
    # Remove strings literais antes de procurar palavras proibidas,
    # senao um WHERE x = 'ALTER' seria rejeitado injustamente.
    sql_normalizado = _normalizar_espacos(_remover_strings(sql)).upper()

    for palavra in PALAVRAS_PROIBIDAS:
        padrao = rf'\b{palavra}\b'
        if re.search(padrao, sql_normalizado):
            raise SQLValidationError(
                f'Palavra proibida detectada: {palavra}. '
                f'Somente consultas SELECT sao permitidas.'
            )

    if not REGEX_SELECT_INICIO.match(sql):
        raise SQLValidationError(
            'A query deve comecar com SELECT ou WITH.'
        )

    for funcao in FUNCOES_PERIGOSAS:
        padrao = rf'\b{funcao}\s*\('
        if re.search(padrao, sql_normalizado):
            raise SQLValidationError(
                f'Funcao proibida detectada: {funcao}().'
            )


# Regex: GROUP BY ou funcao de agregacao no SELECT.
# Usado por _aplicar_limit pra decidir se pode forcar LIMIT.
#
# Motivo: GROUP BY / COUNT / SUM / AVG / MIN / MAX sao "agregacoes",
# e o usuario costuma querer o resultado COMPLETO (ex: "quantos
# municipios tem empresa no Brasil?" -> 5570). Forcar LIMIT 1000
# aqui trunca a resposta sem o usuario saber.
REGEX_AGREGACAO = re.compile(
    r'\bGROUP\s+BY\b'
    r'|\bCOUNT\s*\('
    r'|\bSUM\s*\('
    r'|\bAVG\s*\('
    r'|\bMIN\s*\('
    r'|\bMAX\s*\(',
    re.IGNORECASE,
)


def _intervalo_lista_select(sql: str) -> tuple | None:
    """
    Retorna (inicio, fim) da LISTA DE COLUNAS do SELECT de nivel 0.

    Serve pra limpar subqueries dessa lista antes de procurar
    agregacoes (ver _tem_agregacao).
    """
    profundidade = 0
    i = 0
    n = len(sql)
    inicio = None

    while i < n:
        ch = sql[i]

        if ch == '(':
            profundidade += 1
        elif ch == ')':
            profundidade -= 1
        elif profundidade == 0:
            if inicio is None and sql[i:i + 6].upper() == 'SELECT':
                antes_ok = i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == '_')
                if antes_ok:
                    inicio = i + 6
                    i += 6
                    continue
            elif inicio is not None and sql[i:i + 4].upper() == 'FROM':
                antes_ok = i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == '_')
                depois = i + 4
                depois_ok = depois >= n or not (
                    sql[depois].isalnum() or sql[depois] == '_'
                )
                if antes_ok and depois_ok:
                    return inicio, i

        i += 1

    return None


def _limpar_subqueries(trecho: str) -> str:
    """
    Remove os grupos entre parenteses que contenham SELECT (subqueries).

    Motivo: subqueries correlacionadas na lista de colunas costumam ter
    COUNT/SUM (ex: qtd_estabelecimentos). Sem essa limpeza o regex de
    agregacao acharia o COUNT de dentro da subquery e trataria uma
    LISTAGEM como agregacao, deixando de forcar LIMIT.
    """
    saida = []
    i = 0
    n = len(trecho)

    while i < n:
        ch = trecho[i]

        if ch != '(':
            saida.append(ch)
            i += 1
            continue

        # acha o parentese de fechamento correspondente
        prof = 1
        j = i + 1
        while j < n and prof > 0:
            if trecho[j] == '(':
                prof += 1
            elif trecho[j] == ')':
                prof -= 1
            j += 1

        if 'SELECT' in trecho[i:j].upper():
            i = j  # descarta a subquery inteira
            continue

        saida.append(ch)
        i += 1

    return ''.join(saida)


def _limite_topo(sql):
    """Devolve (inicio, fim, valor) do LIMIT de nivel zero, ou None.

    Ignora LIMIT dentro de subqueries/strings (ex.: LIMIT 2 do fallback
    vetorial). Sem isso o validador lia o LIMIT 2 interno e marcava a
    listagem como truncada em 2 linhas.
    """
    i = 0
    profundidade = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    break
                i += 1
        elif ch == '(':
            profundidade += 1
        elif ch == ')':
            profundidade = max(0, profundidade - 1)
        elif profundidade == 0 and sql[i:i + 5].upper() == 'LIMIT':
            antes = sql[i - 1] if i > 0 else ' '
            depois = sql[i + 5] if i + 5 < n else ' '
            if not (antes.isalnum() or antes == '_') and not (
                    depois.isalnum() or depois == '_'):
                m = re.match(r'LIMIT\s+(\d+)', sql[i:], re.IGNORECASE)
                if m:
                    return i, i + m.end(), int(m.group(1))
        i += 1
    return None


def _tem_agregacao(sql: str) -> bool:
    """
    Retorna True se o SQL tem GROUP BY ou funcao de agregacao
    no SELECT (COUNT, SUM, AVG, MIN, MAX).

    Nesse caso, o validador NAO deve forcar LIMIT: a query ja
    retorna poucas linhas por natureza (1 por grupo), e o usuario
    quer o resultado completo.

    Subqueries na lista de colunas sao ignoradas: uma listagem que
    traz qtd_estabelecimentos via (SELECT COUNT(*) ...) continua
    sendo listagem e precisa de LIMIT.
    """
    intervalo = _intervalo_lista_select(sql)
    if intervalo:
        ini, fim = intervalo
        sql = sql[:ini] + _limpar_subqueries(sql[ini:fim]) + sql[fim:]

    return bool(REGEX_AGREGACAO.search(sql))


def _aplicar_limit(sql: str, max_rows: int = DEFAULT_MAX_ROWS) -> tuple:
    """
    Camada 3: garante que a query tenha LIMIT <= max_rows.

    EXCECAO: se o SQL for uma agregacao (GROUP BY ou COUNT/SUM/AVG/
    MIN/MAX) e NAO tiver LIMIT explicito, NAO adiciona LIMIT. Isso
    evita truncar respostas como "quantos municipios tem empresa no
    Brasil?" (o usuario quer o total real, nao os 1000 primeiros).

    Retorna (sql_final, teve_limit, limit_valor).
    teve_limit = True significa que o validador PRECISOU adicionar/ajustar LIMIT.
    limit_valor = 0 significa "nenhum LIMIT aplicado".
    """
    limite = _limite_topo(sql)

    if limite:
        inicio, fim, limit_atual = limite
        if limit_atual <= max_rows:
            # LIMIT de nivel zero ja existe e e valido.
            return sql, False, limit_atual

        # LIMIT maior que o permitido: reduz para max_rows.
        sql_novo = sql[:inicio] + f'LIMIT {max_rows}' + sql[fim:]
        return sql_novo, True, max_rows

    # Sem LIMIT no SQL. Se for agregacao, respeita (nao adiciona).
    if _tem_agregacao(sql):
        return sql, False, 0

    # Listagem sem LIMIT: adiciona
    sql_novo = sql.rstrip().rstrip(';').rstrip() + f' LIMIT {max_rows}'
    return sql_novo, True, max_rows

# ============================================================
# FUNCAO PUBLICA
# ============================================================

def validar_sql(sql: str, max_rows: int = DEFAULT_MAX_ROWS) -> ValidationResult:
    """
    Valida e sanitiza uma query SQL.

    Retorna ValidationResult em caso de sucesso.
    Levanta SQLValidationError em caso de falha.
    """
    if not sql or not sql.strip():
        raise SQLValidationError('SQL vazio.')

    original_sql = sql.strip()

    # normaliza para analise (sem comentarios)
    sql_sem_comentarios = _remover_comentarios(original_sql)
    sql_limpo = _normalizar_espacos(sql_sem_comentarios)

    if not sql_limpo:
        raise SQLValidationError('SQL vazio apos remover comentarios.')

    # camada 1 + 4: SELECT only + funcoes perigosas
    _validar_select_only(sql_limpo)

    # camada 2: multiplas queries
    if _tem_multiplas_queries(sql_limpo):
        raise SQLValidationError(
            'Multiplas queries detectadas. Envie apenas um SELECT.'
        )

    # camada 3: LIMIT obrigatorio
    sql_final, teve_limit, limit_valor = _aplicar_limit(sql_limpo, max_rows)

    return ValidationResult(
        sql=sql_final,
        original_sql=original_sql,
        teve_limit=teve_limit,
        limit_valor=limit_valor,
    )