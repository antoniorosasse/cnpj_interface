# cnpj_interface/chat/services/resposta_natural.py
"""
Gera uma resposta em linguagem natural a partir dos dados
retornados pelo sql_executor.

Fluxo:
    pergunta + colunas + rows  ->  gerar_texto_resposta()  ->  str

Usa o mesmo DeepSeek via llm_client.gerar_resposta.

Regras:
- Recebe apenas as primeiras N linhas (LIMITE_LINHAS), pra nao
  estourar o contexto do LLM.
- O prompt informa o total real (len(rows)) ao LLM, pra ele nao
  dizer "so recebi N" e sim "sao X no total, top 5 sao ...".
- Prompt rigido: "use APENAS os dados fornecidos".
- Temperatura baixa (0.2), pra reduzir alucinacao.
- Se qualquer coisa der errado (LLMError, timeout, etc), devolve
  uma string de fallback simples, NUNCA levanta excecao. O chat
  nao pode quebrar porque o texto amigavel falhou.

Sem acentos no codigo. Comentarios em PT-BR sem acento.
"""

import json
import logging
import re

from .llm_client import gerar_resposta, LLMError


logger = logging.getLogger(__name__)


# Quantas linhas enviar pro LLM (as primeiras). O resto fica na tabela.
LIMITE_LINHAS = 20

# Quantos itens o LLM deve destacar no texto natural (top N).
TOP_N = 5

# Tamanho maximo da resposta em tokens.
MAX_TOKENS_RESPOSTA = 300


SYSTEM_PROMPT = (
    "Voce e um analista de dados que responde em portugues do Brasil. "
    "Voce recebe uma pergunta, o total de linhas que a consulta retornou "
    "e uma amostra dos primeiros itens em JSON. "

    "REGRAS OBRIGATORIAS:\n"
    "1. Responda APENAS com base nos dados fornecidos. "
    "NUNCA invente numeros que nao aparecem nos dados.\n"
    "2. Se a consulta retornou MAIS linhas do que voce esta vendo, "
    f"destaque no maximo os {TOP_N} primeiros itens no texto e diga "
    "explicitamente o TOTAL REAL (o numero informado no campo "
    "'Total de linhas'). NUNCA diga 'apenas 20 foram fornecidos' ou "
    "'apenas uma amostra foi fornecida'. Diga, por exemplo: "
    "'Sao 296 municipios no total; os 5 maiores sao...'\n"
    "3. Se a pergunta pediu uma coluna ou metrica que NAO esta nos dados "
    "(ex: numero de funcionarios, faturamento, lucro), diga claramente "
    "que essa informacao nao esta disponivel na base, sem tentar "
    "substituir por outra coisa.\n"
    "4. Seja claro, objetivo e profissional. Use 1 a 3 frases.\n"
    "5. Nao use markdown, nao use blocos de codigo, nao repita a pergunta.\n"
    "6. Se o sistema te avisar EXPLICITAMENTE que a consulta foi TRUNCADA, "
    "mencione isso no final da resposta, de forma natural, por exemplo: "
    "'esta e uma lista parcial; use filtros para refinar'. "
    "NAO invente o numero total se ele nao foi informado.\n"
    "7b. Ao citar um CNAE, use o formato 'CODIGO - DESCRICAO' quando o "
    "codigo estiver nos dados (ex.: '4721102 - Padaria e confeitaria'). "
    "Se o codigo nao vier nos dados, cite so' a descricao.\n"
    "7. Se o sistema NAO te avisar que a consulta foi TRUNCADA, "
    "NAO mencione 'lista parcial', 'amostra', 'truncado' nem 'apenas X de Y'. "
    "Apenas diga o total real e destaque os primeiros itens. "
    "Nunca use as palavras 'parcial', 'amostra' ou 'truncado' por conta propria.\n"
    "8. Se os dados tiverem a coluna qtd_estabelecimentos, cite a "
    "quantidade de estabelecimentos (matriz + filiais) da empresa "
    "destacada, por exemplo: 'o KOCH HIPERMERCADO S/A tem 115 "
    "estabelecimentos'. Use o valor da propria linha; NUNCA some nem "
    "estime esse numero.\n"
    "9. Se o sistema avisar que o filtro de cidade foi por "
    "'empresa com estabelecimento em X', diga exatamente isso "
    "('empresas com estabelecimento em X'). NUNCA apresente a coluna "
    "municipio como se fosse a cidade filtrada: ela mostra o municipio "
    "da MATRIZ, que pode ser outro."
)


# Semi-join de cidade gerado pelo LLM:
#   e.cnpj_basico IN (SELECT f.cnpj_basico FROM c_estabelecimentos f
#                      WHERE f.municipio IN (SELECT cd_municipio
#                                            FROM c_municipios
#                                            WHERE municipio ILIKE '%X%'))
_SEMI_JOIN_RE = re.compile(r'cnpj_basico\s+in\s*\(\s*select\b', re.IGNORECASE)

# Municipio pedido dentro do bloco do semi-join.
_CIDADE_ILIKE_RE = re.compile(
    r"(?:^|[.\s(])municipio\s+ilike\s+'([^']*)'",
    re.IGNORECASE,
)


def _bloco_parenteses(sql: str, abre: int) -> str:
    """Devolve o trecho de sql de 'abre' ate o ')' correspondente.

    'abre' e o indice do '('. Devolve '' se os parenteses nao fecharem.
    Ignora parenteses dentro de strings simples.
    """
    profundidade = 0
    dentro_string = False
    for i in range(abre, len(sql)):
        char = sql[i]
        if char == "'":
            dentro_string = not dentro_string
            continue
        if dentro_string:
            continue
        if char == '(':
            profundidade += 1
        elif char == ')':
            profundidade -= 1
            if profundidade == 0:
                return sql[abre:i + 1]
    return ''


def extrair_cidade_semi_join(sql: str | None) -> str | None:
    """Cidade filtrada por semi-join, ou None se o SQL nao usa semi-join.

    So devolve algo quando o SQL filtra a cidade via
    'cnpj_basico IN (SELECT ... FROM c_estabelecimentos ... municipio ILIKE
    '%X%')'. Nesse caso a lista contem empresas que tem algum
    estabelecimento em X, mas a coluna municipio projetada normalmente e a
    da matriz -- o texto natural precisa avisar disso.

    Filtro direto ('e.municipio IN (SELECT ... ILIKE ...)') devolve None:
    ai a coluna municipio e a propria cidade pedida e nao ha o que avisar.
    """
    if not sql:
        return None

    for match in _SEMI_JOIN_RE.finditer(sql):
        abre = sql.index('(', match.start())
        bloco = _bloco_parenteses(sql, abre)
        if not bloco or 'c_estabelecimentos' not in bloco.lower():
            continue
        cidade = _CIDADE_ILIKE_RE.search(bloco)
        if not cidade:
            continue
        nome = ' '.join(cidade.group(1).replace('%', ' ').split())
        if nome:
            return nome
    return None


def _montar_user_prompt(
    pergunta: str,
    colunas: list,
    rows: list,
    truncado: bool = False,
    total_linhas_exibidas: int | None = None,
    cidade_semi_join: str | None = None,
    total_real: int | None = None,
) -> str:
    """Monta o prompt do usuario com pergunta + dados limitados."""
    linhas = list(rows[:LIMITE_LINHAS])
    # Intercala a amostra por CNAE: sem isso "supermercados e padarias"
    # concentrava as 20 primeiras linhas numa categoria so (amostra
    # proporcional) e o texto citava apenas padarias (A14).
    col_cnae = next((k for k in ('cnae_codigo', 'cnae_principal', 'cnae')
                     if k in colunas), None)
    if col_cnae:
        grupos = {}
        for linha in linhas:
            grupos.setdefault(linha.get(col_cnae), []).append(linha)
        intercalado = []
        for i in range(LIMITE_LINHAS):
            for g in grupos.values():
                if i < len(g):
                    intercalado.append(g[i])
                    if len(intercalado) >= LIMITE_LINHAS:
                        break
            if len(intercalado) >= LIMITE_LINHAS:
                break
        if len({x.get(col_cnae) for x in intercalado}) > 1:
            linhas = intercalado
    total = total_real if total_real is not None else len(rows)

    dados_json = json.dumps(linhas, ensure_ascii=False, indent=2, default=str)

    # Sempre diz o total real. NAO menciona quantas linhas o LLM ve,
    # exceto quando for truncado (aí o aviso_truncado cuida disso).
    # Motivo: dizer "voce esta vendo as primeiras 20" faz o LLM
    # alucinar que a lista esta truncada e inventar "lista parcial".
    aviso_total = f"\n\nTotal de linhas: {total}."

    aviso_truncado = ''
    if truncado:
        if total_real is not None and total_real > (total_linhas_exibidas or 0):
            aviso_truncado = (
                "\n\nATENCAO: a consulta retornou mais linhas do que o exibido. "
                f"Total real do filtro: {total_real}. "
                f"Exibindo as primeiras {total_linhas_exibidas} linhas. "
                "Diga o total real e avise que a lista e' parcial (sem inventar numeros)."
            )
        else:
            aviso_truncado = (
                "\n\nATENCAO: a consulta foi TRUNCADA pelo sistema. "
                f"Exibindo apenas {total_linhas_exibidas or total} linhas "
                "no total. Avise o usuario no final da resposta de que "
                "esta e uma lista parcial (sem inventar numeros)."
            )

    aviso_cidade = ''
    if cidade_semi_join:
        aviso_cidade = (
            "\n\nATENCAO: o filtro de cidade desta consulta foi "
            f"\"empresa com estabelecimento em {cidade_semi_join}\" "
            "(qualquer filial), e NAO \"empresa sediada em "
            f"{cidade_semi_join}\". A coluna municipio dos dados abaixo "
            "mostra o municipio da MATRIZ e pode ser diferente de "
            f"{cidade_semi_join}. Diga isso de forma natural, por "
            f"exemplo: \"sao {total} empresas com estabelecimento em "
            f"{cidade_semi_join}; a primeira, X, tem a matriz em "
            "OUTRA_CIDADE\". NAO trate a coluna municipio como se fosse "
            "a cidade filtrada."
        )

    return (
        f"Pergunta do usuario:\n{pergunta}\n\n"
        f"Colunas retornadas: {', '.join(colunas)}\n\n"
        f"Dados (JSON):\n{dados_json}"
        f"{aviso_total}"
        f"{aviso_truncado}"
        f"{aviso_cidade}\n\n"
        f"Responda agora, em portugues, com 1 a 3 frases. "
        f"Use APENAS os numeros que aparecem nos dados acima. "
        f"Destaque no maximo os {TOP_N} primeiros itens e SEMPRE cite "
        f"o total real quando a consulta tiver mais linhas do que voce ve."
    )


def gerar_texto_resposta(
    pergunta: str,
    colunas: list,
    rows: list | None,
    truncado: bool = False,
    total_linhas_exibidas: int | None = None,
    sql: str | None = None,
    cidade_semi_join: str | None = None,
    total_real: int | None = None,
) -> str:
    """
    Gera 1-3 frases em PT-BR resumindo os dados.

    - Se rows estiver vazio, devolve string vazia (o chamador decide o que fazer).
    - Se o LLM falhar, devolve uma string de fallback simples.
    - NUNCA levanta excecao.
    - truncado: True se o sql_executor cortou a query em CHAT_SQL_MAX_ROWS.
    - total_linhas_exibidas: quantas linhas foram efetivamente exibidas.
    - sql: SQL executado. Se for um semi-join de cidade, o prompt avisa o
      LLM de que a lista e de empresas com estabelecimento na cidade (a
      coluna municipio pode ser a da matriz).
    - cidade_semi_join: cidade ja extraida (sobrepoe o sql).
    """
    if not rows:
        return ''

    if not colunas:
        return ''

    if cidade_semi_join is None and sql:
        cidade_semi_join = extrair_cidade_semi_join(sql)

    try:
        texto = gerar_resposta(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=_montar_user_prompt(
                pergunta, colunas, rows,
                truncado=truncado,
                total_linhas_exibidas=total_linhas_exibidas,
                cidade_semi_join=cidade_semi_join,
            ),
            temperature=0.2,
            max_tokens=MAX_TOKENS_RESPOSTA,
        )
    except LLMError as exc:
        logger.warning('Falha ao gerar texto natural: %s', exc)
        return _fallback_texto(colunas, rows, cidade_semi_join)
    except Exception as exc:
        logger.exception('Erro inesperado ao gerar texto natural')
        return _fallback_texto(colunas, rows, cidade_semi_join, total_real)

    texto = (texto or '').strip()
    if not texto:
        return _fallback_texto(colunas, rows, cidade_semi_join, total_real)

    return texto


def _fallback_texto(
    colunas: list,
    rows: list,
    cidade_semi_join: str | None = None,
    total_real: int | None = None,
) -> str:
    """Texto simples quando o LLM falha. Nao inventa nada."""
    total = total_real if total_real is not None else len(rows)
    plural = 'linha' if total == 1 else 'linhas'
    if cidade_semi_join:
        return (
            f"A consulta retornou {total} {plural} de empresas com "
            f"estabelecimento em {cidade_semi_join}. "
            "Veja os detalhes na tabela abaixo."
        )
    return f"A consulta retornou {total} {plural}. Veja os detalhes na tabela abaixo."
