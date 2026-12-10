# cnpj_interface/chat/services/proximidade_service.py
"""
Ferramenta deterministica de busca por proximidade do chat.

Recebe o plano do `chat.services.planner` (origem, raio, atividades, filtros)
e executa a busca reusando o motor da pagina `/proximidade/`:

    resolver_origem          (core.proximidade)
    resolver_filtro_cnae     (core.cnae_categorias)
    buscar_proximos_filtrado (core.proximidade) - com CNAE/data/capital
    buscar_proximos          (core.proximidade) - sem filtro seletivo

A conexao e' aberta como o usuario de leitura do app (`PG_*` do
settings.DATABASES['postgres']), em sessao read-only e fechada no finally.
Nao usa a role `chat_ia` do executor SQL: ela nao tem GRANT nas tabelas geo.

Nada aqui chama o LLM: a resposta textual e' montada em Python (previsivel e
barata). O planner interpreta a pergunta; esta camada so executa.

Sem acentos no codigo; os textos de resposta tem acento.
"""
import logging
import re
import time
from datetime import date
from urllib.parse import urlencode

import psycopg2
import psycopg2.extras
from django.conf import settings
from django.urls import reverse

from core.cnae_categorias import (
    CATEGORIAS,
    descrever_categorias,
    resolver_filtro_cnae,
)
from core.cnae_atividade import resolver_atividade
from chat.atividade_log import registrar_atividade
from chat.models import AtividadeLog
from core.proximidade import (
    buscar_proximos,
    buscar_proximos_endereco,
    buscar_proximos_filtrado,
    buscar_proximos_pontos_cnae,
    resolver_origem,
    sem_acento,
    sql_sem_acento,
    tem_tabela_total,
)

logger = logging.getLogger(__name__)

RAIO_PADRAO_KM = 10
RAIO_MAX_CHAT = 50  # raios maiores estouram a varredura (E5/E8: 37-57 s)
LIMITE_PADRAO = 248
LIMITE_MAX_CHAT = 1000

# Codigos de porte_empresa (c_empresas) para o extras=dict do motor de pontos.
PORTE_CODIGOS = {'ME': 1, 'EPP': 3, 'DEMAIS': 5}

# plano -> extras/chave do motor/rotulo do resumo, para os filtros booleanos.
FLAGS_EXTRAS = (
    ('com_telefone', 'telefone', 'com telefone'),
    ('com_email', 'email', 'com e-mail'),
    ('socio_pj', 'socio_pj', 'com sócio PJ'),
    ('situacao_especial', 'sit_esp', 'com situação especial'),
    ('com_filiais', 'filiais', 'com filiais'),
)

# Colunas mostradas na tabela do chat (mesmos nomes que o front-end ja usa).
COLUNAS = [
    'cnpj_completo',
    'razao_social',
    'nm_fantasia',
    'municipio_nome',
    'uf',
    'atividade_principal',
    'situacao_descricao',
    'km',
    'telefone_1',
    'email',
    'dt_ini',
]

ROTULOS = {
    'cnpj_completo': 'CNPJ',
    'razao_social': 'Razão social',
    'nm_fantasia': 'Nome fantasia',
    'municipio_nome': 'Município',
    'uf': 'UF',
    'atividade_principal': 'Atividade',
    'situacao_descricao': 'Situação',
    'km': 'km',
    'telefone_1': 'Telefone',
    'email': 'E-mail',
    'dt_ini': 'Data Abertura',
}


# ============================================================
# CONEXAO
# ============================================================

def _abrir_conexao():
    """Conexao read-only com o usuario do app (nao o chat_ia)."""
    cfg = settings.DATABASES['postgres']
    conn = psycopg2.connect(
        host=cfg.get('HOST') or 'localhost',
        port=cfg.get('PORT') or 5432,
        dbname=cfg.get('NAME') or 'bancocnpj',
        user=cfg.get('USER') or 'arosasse',
        password=cfg.get('PASSWORD') or '',
        connect_timeout=5,
    )
    conn.set_session(readonly=True, autocommit=False)
    return conn


# ============================================================
# HELPERS
# ============================================================

def _tem_endereco(cur):
    """True quando c_estab_geo e c_ceps_folga existem (km por endereco)."""
    try:
        return (tem_tabela_total(cur, 'c_estab_geo')
                and tem_tabela_total(cur, 'c_ceps_folga'))
    except Exception:
        return False


def data_ha_anos(anos):
    """
    Data de corte para "abertas ha mais de N anos" (dt_ini < data).

    Usa calendario (nao 365*N) para nao errar ano bissexto; 29/02 vira 28/02.
    """
    hoje = date.today()
    try:
        return hoje.replace(year=hoje.year - int(anos))
    except ValueError:
        return hoje.replace(year=hoje.year - int(anos), day=28)


def _float(valor, casas=2):
    """Decimal/str -> float arredondado (para o JSON e a tabela)."""
    if valor is None:
        return None
    try:
        return round(float(valor), casas)
    except (TypeError, ValueError):
        return None


def _data(valor):
    """date -> 'dd/mm/aaaa' (padrao brasileiro, como o resto da UI)."""
    if valor is None:
        return None
    try:
        return valor.strftime('%d/%m/%Y')
    except (AttributeError, ValueError):
        return str(valor)


def _formatar_linha(linha):
    """Normaliza uma linha dos dois motores para as colunas do chat."""
    linha = linha or {}
    return {
        'cnpj_completo': linha.get('cnpj_completo'),
        'razao_social': linha.get('razao_social'),
        'nm_fantasia': linha.get('nm_fantasia'),
        'municipio_nome': linha.get('municipio_nome'),
        'uf': linha.get('uf'),
        'atividade_principal': linha.get('atividade_principal'),
        'situacao_descricao': linha.get('situacao_descricao'),
        'km': _float(linha.get('km')),
        'telefone_1': linha.get('telefone_1'),
        'email': linha.get('email'),
        'dt_ini': _data(linha.get('dt_ini')),
    }


def _fmt_numero(valor):
    """Inteiro com separador de milhar pt-BR."""
    try:
        return f'{int(valor):,}'.replace(',', '.')
    except (TypeError, ValueError):
        return '0'


# ============================================================
# FILTROS DE PERFIL (extras de c_mapa_pontos_cnae)
# ============================================================

# Erros de "coluna/tabela ausente" (base antiga). Sao os unicos que podem
# virar fallback de compatibilidade; erro de sintaxe/permissao sobe.
_ERROS_ESTRUTURA = (
    psycopg2.errors.UndefinedColumn,
    psycopg2.errors.UndefinedTable,
)

# Codigo de natureza juridica no formato "206-2"/"2062".
_RE_CODIGO_NATUREZA = re.compile(r'^[\d\s./-]+$')
_RE_NAO_DIGITO = re.compile(r'\D+')

# Siglas que o usuario fala mas nao aparecem na descricao de c_naturezas.
# A chave/valor ja estao sem acento e maiusculos: o SQL compara com
# sql_sem_acento (upper(translate(...))), entao o LIKE precisa ser maiusculo.
NATUREZA_ALIASES = {
    'EIRELI': 'EMPRESA INDIVIDUAL DE RESPONSABILIDADE LIMITADA',
    'LTDA': 'LIMITADA',
    'LTD': 'LIMITADA',
    'SA': 'SOCIEDADE ANONIMA',
    'S/A': 'SOCIEDADE ANONIMA',
    'S.A.': 'SOCIEDADE ANONIMA',
    'S/A.': 'SOCIEDADE ANONIMA',
}


def _texto_plano(valor, limite=120):
    """Campo de texto do plano -> str curta ou None."""
    if valor is None:
        return None
    texto = str(valor).strip()
    return texto[:limite] if texto else None


def _int_plano(valor, minimo=0, maximo=100000):
    """Campo inteiro do plano com clamp; invalido -> None."""
    try:
        numero = int(float(valor))
    except (TypeError, ValueError):
        return None
    if numero < minimo or numero > maximo:
        return None
    return numero


def _float_plano(valor, minimo=0):
    """Campo numerico do plano (capital) ou None."""
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    return numero if numero >= minimo else None


def _sn_plano(valor):
    """'S'/'N' do plano (aceita bool/'sim'/'1'); invalido -> None."""
    if isinstance(valor, bool):
        return 'S' if valor else 'N'
    texto = sem_acento(valor)
    if texto in ('S', 'SIM', 'TRUE', '1', 'Y', 'YES'):
        return 'S'
    if texto in ('N', 'NAO', 'FALSE', '0', 'NO'):
        return 'N'
    return None


def _bool_plano(valor):
    """Flag do plano (aceita True/'sim'/'S'/'1'/...); resto False."""
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, (int, float)):
        return valor != 0
    return sem_acento(valor) in ('S', 'SIM', 'TRUE', '1', 'ON', 'YES', 'Y')


def _porte_plano(valor):
    """'ME'/'EPP'/'DEMAIS' do plano (ou codigo 1/3/5); invalido -> None."""
    if isinstance(valor, (int, float)):
        return {1: 'ME', 3: 'EPP', 5: 'DEMAIS'}.get(int(valor))
    return {
        'ME': 'ME', 'MICRO EMPRESA': 'ME', 'MICROEMPRESA': 'ME', '1': 'ME',
        'EPP': 'EPP', 'PEQUENO PORTE': 'EPP',
        'EMPRESA DE PEQUENO PORTE': 'EPP', '3': 'EPP',
        'DEMAIS': 'DEMAIS', 'DEMAIS PORTES': 'DEMAIS', 'GRANDE': 'DEMAIS',
        'GRANDES': 'DEMAIS', '5': 'DEMAIS',
    }.get(sem_acento(valor))


def _tem_tabela(cur, nome):
    """tem_tabela_total sem derrubar a busca quando a introspecao falha."""
    try:
        return bool(tem_tabela_total(cur, nome))
    except Exception as exc:
        logger.warning('Falha ao verificar a tabela %s: %s', nome, exc)
        return False


def _rotulo_municipio(linha):
    """Linha de c_municipios_geo -> 'Nome/UF' (para o resumo)."""
    if not isinstance(linha, dict):
        return ''
    nome = linha.get('nome') or ''
    uf = linha.get('uf') or ''
    return f'{nome}/{uf}' if uf else nome


def _sql_municipio(com_uf=True, limite=1):
    """SELECT de municipio por nome sem acento (a UF e' opcional)."""
    condicao_uf = "AND (%(uf)s = '' OR uf = %(uf)s) " if com_uf else ''
    return (
        'SELECT cd_municipio, nome, uf FROM c_municipios_geo '
        'WHERE (' + sql_sem_acento('nome') + ' = %(nome)s OR '
        + sql_sem_acento('nome_tom') + ' = %(nome)s) '
        + condicao_uf
        + f'ORDER BY cd_municipio LIMIT {int(limite)}'
    )


def _resolver_municipio(cur, municipio, uf=None):
    """
    Nome do municipio -> (codigo TOM, rotulo) consultando c_municipios_geo.

    A comparacao e' sem acento (o banco nao tem unaccent), em `nome` e
    `nome_tom`, respeitando a UF quando informada. Nome repetido em mais de
    um estado (sem UF) usa o primeiro codigo, como pede o contrato do chat.
    Sem a tabela ou sem match devolve (None, None): o filtro e' ignorado.
    """
    texto = _texto_plano(municipio, 100)
    if not texto:
        return None, None
    if not _tem_tabela(cur, 'c_municipios_geo'):
        return None, None
    if texto.isdigit():
        cur.execute(
            'SELECT cd_municipio, nome, uf FROM c_municipios_geo '
            'WHERE cd_municipio = %s LIMIT 1', [int(texto)])
        linha = cur.fetchone()
        if linha:
            return int(linha['cd_municipio']), _rotulo_municipio(linha)
        return None, None
    termo = sem_acento(texto)
    if not termo:
        return None, None
    uf = (str(uf or '').strip().upper() or '')[:2]
    cur.execute(_sql_municipio(com_uf=True, limite=1),
                {'nome': termo, 'uf': uf})
    linha = cur.fetchone()
    if linha:
        return int(linha['cd_municipio']), _rotulo_municipio(linha)
    if uf:
        # A UF do plano pode ter vindo da origem: aceita o nome sem UF apenas
        # quando ele for unico no pais (nao inventa codigo de cidade ambigua).
        cur.execute(_sql_municipio(com_uf=False, limite=2), {'nome': termo})
        linhas = cur.fetchall()
        if len(linhas) == 1:
            return int(linhas[0]['cd_municipio']), _rotulo_municipio(linhas[0])
    return None, None


def _resolver_natureza(cur, natureza):
    """
    Natureza juridica -> (codigo, descricao) consultando c_naturezas.

    Aceita o codigo ("2062"/"206-2") ou a descricao em portugues. Para texto,
    tenta a descricao exata sem acento e depois exige todas as palavras
    significativas (ex.: "sociedade limitada" -> "Sociedade Empresaria
    Limitada"). Valor invalido/tabela ausente devolve (None, None).
    """
    texto = _texto_plano(natureza, 120)
    if not texto:
        return None, None
    if not _tem_tabela(cur, 'c_naturezas'):
        return None, None
    if _RE_CODIGO_NATUREZA.match(texto):
        digitos = _RE_NAO_DIGITO.sub('', texto)
        if not 1 <= len(digitos) <= 4:
            return None, None
        cur.execute(
            'SELECT cd_nat_juridica, nat_juridica FROM c_naturezas '
            'WHERE cd_nat_juridica = %s', [int(digitos)])
        linha = cur.fetchone()
        if linha:
            return int(linha['cd_nat_juridica']), linha.get('nat_juridica')
        return None, None
    termo = sem_acento(texto)
    if not termo:
        return None, None
    termo = NATUREZA_ALIASES.get(termo, termo)
    cur.execute(
        'SELECT cd_nat_juridica, nat_juridica FROM c_naturezas '
        'WHERE ' + sql_sem_acento('nat_juridica') + ' = %(termo)s '
        'ORDER BY cd_nat_juridica LIMIT 1', {'termo': termo})
    linha = cur.fetchone()
    if linha:
        return int(linha['cd_nat_juridica']), linha.get('nat_juridica')
    tokens = [t for t in termo.split() if len(t) >= 3][:6]
    if not tokens:
        return None, None
    condicoes = []
    params = {}
    for indice, token in enumerate(tokens):
        chave = f'p{indice}'
        params[chave] = f'%{token}%'
        condicoes.append(sql_sem_acento('nat_juridica') + f' LIKE %({chave})s')
    cur.execute(
        'SELECT cd_nat_juridica, nat_juridica FROM c_naturezas WHERE '
        + ' AND '.join(condicoes)
        + ' ORDER BY cd_nat_juridica LIMIT 1', params)
    linha = cur.fetchone()
    if linha:
        return int(linha['cd_nat_juridica']), linha.get('nat_juridica')
    return None, None


def _converter_filtros_extras(cur, plano):
    """
    Filtros novos do plano -> dict `extras` de buscar_proximos_pontos_cnae.

    Devolve (extras, rotulos, avisos):
      extras:  so' os filtros aplicaveis (chaves que o motor entende);
      rotulos: textos para o resumo/filtros_resumo e para o link da pagina;
      avisos:  frases dos valores que nao puderam ser convertidos (o filtro
               e' ignorado em vez de quebrar a consulta).
    """
    extras = {}
    rotulos = []
    avisos = []

    municipio = _texto_plano(plano.get('municipio'), 100)
    if municipio:
        codigo, rotulo = _resolver_municipio(cur, municipio, plano.get('uf'))
        if codigo:
            extras['municipio'] = codigo
            rotulos.append('município ' + (rotulo or municipio))
        else:
            avisos.append(
                f'Não encontrei o município "{municipio}", então ele não '
                'entrou no filtro.')

    for campo, chave, rotulo in FLAGS_EXTRAS:
        if _bool_plano(plano.get(campo)):
            extras[chave] = True
            rotulos.append(rotulo)

    simples = _sn_plano(plano.get('simples'))
    if simples:
        extras['simples'] = simples
        rotulos.append('optantes do Simples' if simples == 'S'
                       else 'não optantes do Simples')
    mei = _sn_plano(plano.get('mei'))
    if mei:
        extras['mei'] = mei
        rotulos.append('optantes do MEI' if mei == 'S'
                       else 'não optantes do MEI')

    natureza = _texto_plano(plano.get('natureza_juridica'), 120)
    if natureza:
        codigo, descricao = _resolver_natureza(cur, natureza)
        if codigo:
            extras['natureza'] = codigo
            rotulos.append('natureza jurídica ' + (descricao or natureza))
        else:
            avisos.append(
                f'Não encontrei a natureza jurídica "{natureza}", então ela '
                'não entrou no filtro.')

    porte = _porte_plano(plano.get('porte'))
    if porte:
        extras['porte'] = PORTE_CODIGOS[porte]
        rotulos.append('porte ' + ('demais' if porte == 'DEMAIS' else porte))

    capital_max = _float_plano(plano.get('capital_max'))
    if capital_max:
        extras['capital_max'] = capital_max
        rotulos.append('capital até R$ ' + _fmt_numero(capital_max))

    socios_min = _int_plano(plano.get('socios_min'))
    if socios_min is not None and socios_min <= 0:
        socios_min = None
    socios_max = _int_plano(plano.get('socios_max'))
    if (socios_min is not None and socios_max is not None
            and socios_min > socios_max):
        socios_min, socios_max = socios_max, socios_min
    if socios_min is not None:
        extras['socios_min'] = socios_min
    if socios_max is not None:
        extras['socios_max'] = socios_max
    if socios_min is not None and socios_max is not None:
        rotulos.append(f'com {_fmt_numero(socios_min)} a '
                       f'{_fmt_numero(socios_max)} sócios')
    elif socios_min is not None:
        rotulos.append(f'com pelo menos {_fmt_numero(socios_min)} sócio(s)')
    elif socios_max is not None:
        rotulos.append(f'com no máximo {_fmt_numero(socios_max)} sócio(s)')

    return extras, rotulos, avisos


def _erro_estrutura(exc):
    """True quando a falha e' coluna/tabela ausente (base antiga)."""
    if isinstance(exc, _ERROS_ESTRUTURA):
        return True
    return getattr(exc, 'pgcode', None) in ('42703', '42P01')


def _buscar_pontos_cnae(cur, conn, origem, raio_km, limite, situacao,
                        filtro_cnae, uf, dt_ini_antes_de, capital, extras):
    """
    buscar_proximos_pontos_cnae com fallback de compatibilidade dos extras.

    Se a tabela existir mas ainda nao tiver as colunas novas (UndefinedColumn/
    UndefinedTable), refaz a MESMA consulta sem extras. Qualquer outro erro de
    SQL (sintaxe, permissao) sobe para o handler da consulta: nao e' escondido
    atras do fallback.

    Devolve (linhas, tem_mais, total, extras_ignorados).
    """
    def _executar(extras_):
        return buscar_proximos_pontos_cnae(
            cur, origem['latitude'], origem['longitude'], raio_km,
            limite=limite, situacao=situacao, matrizes=False,
            faixas_cnae=filtro_cnae['faixas'], cnaes=filtro_cnae['cnaes'],
            uf=uf, dt_ini_antes_de=dt_ini_antes_de, capital_min=capital,
            extras=extras_ or None,
        )

    if not extras:
        linhas, tem_mais, total = _executar(None)
        return linhas, tem_mais, total, False
    try:
        linhas, tem_mais, total = _executar(extras)
        return linhas, tem_mais, total, False
    except psycopg2.Error as exc:
        if not _erro_estrutura(exc):
            raise
        logger.warning(
            'c_mapa_pontos_cnae sem as colunas dos filtros extras (%s); '
            'refazendo a consulta sem eles', exc)
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            linhas, tem_mais, total = _executar(None)
        except ValueError:
            # Sem os extras nao sobrou filtro seletivo para o motor de pontos:
            # devolve vazio para o chamador cair na consulta comum (sem filtros
            # de perfil), que e' o fallback de compatibilidade.
            return None, None, None, True
        return linhas, tem_mais, total, True


def _resolver_atividades(atividades, cur=None, embedder=None):
    """
    Expressoes de atividade -> filtro CNAE ({faixas, cnaes, categorias, rotulo}).

    Mesma ordem dos dois caminhos: KB -> codigo CNAE -> ILIKE -> vetor
    (core.cnae_atividade). O fallback so' roda quando `cur` e' passado; a
    proximidade resolve a KB antes de abrir o banco e completa depois.
    """
    termos = [str(t).strip() for t in (atividades or []) if str(t).strip()]
    texto = ' e '.join(termos)
    if not texto:
        return {
            'faixas': [], 'cnaes': [], 'categorias': [], 'rotulo': '',
            'reconhecidas': [], 'nao_reconhecidas': [], 'fonte': 'nenhuma',
            'score': None,
        }
    filtro = resolver_atividade(texto, cur=cur, embedder=embedder)
    if filtro['categorias'] or filtro['faixas'] or filtro['cnaes']:
        return {
            'faixas': sorted({tuple(f) for f in filtro['faixas']}),
            'cnaes': sorted({int(c) for c in filtro['cnaes']}),
            'categorias': list(filtro['categorias']),
            'rotulo': filtro['rotulo'],
            'reconhecidas': termos,
            'nao_reconhecidas': [],
            'fonte': filtro.get('fonte') or 'kb',
            'score': filtro.get('score'),
        }
    return {
        'faixas': [],
        'cnaes': [],
        'categorias': [],
        'rotulo': '',
        'reconhecidas': [],
        'nao_reconhecidas': filtro.get('nao_reconhecidas') or termos,
        'fonte': 'nenhuma',
        'score': None,
    }


def _texto_filtros(uf=None, idade=None, capital=None, situacao=None,
                   extras_rotulos=None):
    """Rotulos dos filtros aplicados, na ordem em que aparecem na resposta."""
    partes = []
    if uf:
        partes.append(f'UF {uf}')
    if situacao == 2:
        partes.append('somente ativas')
    if idade:
        partes.append(f'abertas há mais de {idade} ano(s)')
    if capital:
        partes.append(f'capital social acima de R$ {_fmt_numero(capital)}')
    partes.extend(extras_rotulos or [])
    return ', '.join(partes)


def _resumo(total, exibidas, tem_mais, rotulo, origem_rotulo, raio_km,
            uf=None, idade=None, capital=None, situacao=None,
            total_indisponivel=False, usar_endereco=False,
            extras_rotulos=None, avisos=None):
    """Texto deterministico da resposta (1 a 4 frases)."""
    atividade = rotulo or 'estabelecimentos'
    texto_avisos = ''
    if avisos:
        texto_avisos = ' ' + ' '.join(str(a) for a in avisos)
    if total <= 0:
        return (
            f'Nenhum resultado de {atividade} num raio de {raio_km} km de '
            f'{origem_rotulo} com esses filtros.' + texto_avisos
        )
    # Sem sufixo de genero ("ativos"/"ativas"): a atividade pode ser feminina
    # ("industrias") ou masculina ("supermercados"); o filtro de situacao ja
    # aparece no trecho "Filtros: ...".
    texto = (
        f'Encontrei {_fmt_numero(total)} {atividade} num raio de '
        f'{raio_km} km de {origem_rotulo}.'
    )
    extras = _texto_filtros(uf, idade, capital, situacao, extras_rotulos)
    if extras:
        texto += f' Filtros: {extras}.'
    texto += texto_avisos
    if total_indisponivel:
        texto += ' O total exato não está disponível nesta base.'
    elif tem_mais:
        texto += f' Mostrando os {_fmt_numero(exibidas)} mais próximos.'
    else:
        texto += ' A lista está completa.'
    if usar_endereco:
        texto += (
            ' Distância em linha reta calculada pela posição do endereço '
            'quando disponível; senão, pelo centro do CEP '
            '(não é distância de rota).'
        )
    else:
        texto += (
            ' Distância em linha reta calculada pela coordenada do CEP '
            '(não é distância de rota).'
        )
    return texto


def _link_proximidade(origem_texto, origem, raio_km, situacao,
                      atividade=None, uf=None, idade=None, capital=None,
                      extras=None, pergunta=None, resposta=None, limite=None):
    """
    URL da pagina /proximidade/ com a MESMA consulta do chat.

    Leva origem/raio/situacao e tambem os filtros (atividade/UF/idade/capital
    e os filtros de perfil em `extras`) para a pagina abrir o recorte filtrado,
    e a pergunta/resposta do chat para a pagina mostrar o contexto (painel
    "consulta do chat"). Tudo passa por urlencode; textos sao truncados para
    nao estourar a URL.
    """
    if origem_texto:
        origem_param = origem_texto
    else:
        origem_param = f'{origem["latitude"]:.6f},{origem["longitude"]:.6f}'
    params = {'origem': origem_param, 'raio': str(raio_km)}
    if limite:
        try:
            params['limite'] = str(max(1, min(int(limite), 2000)))
        except (TypeError, ValueError):
            pass
    if situacao == 2:
        params['situacao'] = 'ATIVA'
    if atividade:
        params['atividade'] = atividade
    if uf:
        params['uf'] = uf
    if idade:
        params['idade'] = str(idade)
    if capital:
        params['capital'] = str(int(capital))
    extras = extras or {}
    if extras.get('municipio'):
        params['municipio'] = str(int(extras['municipio']))
    for chave in ('simples', 'mei'):
        if extras.get(chave) in ('S', 'N'):
            params[chave] = extras[chave]
    if extras.get('natureza'):
        params['natureza'] = str(int(extras['natureza']))
    if extras.get('porte'):
        params['porte'] = str(int(extras['porte']))
    if extras.get('capital_max'):
        params['capital_max'] = str(int(float(extras['capital_max'])))
    for chave in ('telefone', 'email', 'socio_pj', 'sit_esp', 'filiais'):
        if extras.get(chave):
            params[chave] = '1'
    for chave in ('socios_min', 'socios_max'):
        if extras.get(chave) is not None:
            params[chave] = str(int(extras[chave]))
    if pergunta:
        params['pergunta'] = str(pergunta)[:500]
    if resposta:
        params['resposta'] = str(resposta)[:600]
    return reverse('core:proximidade') + '?' + urlencode(params)


def _esclarecimento(mensagem):
    return {'ok': False, 'etapa': 'esclarecimento', 'erro': mensagem}


def _mensagem_atividade_nao_reconhecida(termos):
    exemplo = ', '.join(sorted(CATEGORIAS))
    return (
        f'Não reconheci a atividade: {", ".join(termos)}. '
        'Hoje a busca por proximidade entende: indústrias, metalúrgicas, '
        'clínicas médicas e odontológicas, transportadoras, supermercados, '
        'padarias e indústrias extrativas. '
        f'(categorias: {exemplo})'
    )


# ============================================================
# FUNCAO PRINCIPAL
# ============================================================

def consultar_proximidade(plano, contexto_geo=None, conectar=None,
                          limite_max=LIMITE_MAX_CHAT, pergunta=None):
    """
    Executa um plano de proximidade.

    plano: dict normalizado pelo planner.
    contexto_geo: {'latitude','longitude','rotulo'} da ultima consulta geo
                  da conversa (para "deste endereço").
    conectar: injecao para testes (devolve conexao psycopg2-like).
    limite_max: teto de linhas (a tela usa 1.000; o export do chat usa 5.000).
    pergunta: texto original (vai no link da pagina, para mostrar o contexto).

    Devolve dict:
      ok=True:  rows, colunas, total, exibidas, tem_mais, resumo, link,
                origem, raio_km, filtros, tempo_ms, plano
      ok=False: etapa ('esclarecimento'|'origem'|'atividade'|'execucao'), erro
    """
    if not isinstance(plano, dict):
        return _esclarecimento('Plano de consulta inválido.')

    origem_texto = (plano.get('origem') or '').strip() or None
    usar_contexto = bool(plano.get('usar_contexto'))
    raio_km = int(plano.get('raio_km') or RAIO_PADRAO_KM)
    raio_km = max(1, min(100, raio_km))
    if raio_km > RAIO_MAX_CHAT and not (plano.get('uf') or contexto_geo):
        return _esclarecimento(
            f'Um raio de {raio_km} km é grande demais para responder rápido. '
            'Peça até 50 km ou informe a UF para refinar.')
    limite = int(plano.get('limite') or LIMITE_PADRAO)
    limite = max(1, min(int(limite_max or LIMITE_MAX_CHAT), limite))
    situacao = 2 if plano.get('situacao') == 'ativa' else None
    uf = plano.get('uf') or None
    idade = plano.get('idade_min_anos')
    capital = plano.get('capital_min')
    dt_ini_antes_de = data_ha_anos(idade) if idade else None

    # Filtros de perfil (extras=dict do motor de pontos). A conversao de
    # municipio -> TOM e de natureza juridica -> codigo depende do banco, por
    # isso acontece depois de abrir o cursor; valores invalidos sao ignorados
    # com aviso no resumo, sem quebrar a consulta.
    extras = {}
    extras_rotulos = []
    extras_avisos = []
    extras_ignorados = False

    atividades = plano.get('atividades') or []
    # Primeira passada sem banco: KB/codigo CNAE. Se nao resolver, o fallback
    # ILIKE/vetor roda depois de abrir o cursor (mesma regra do SQL).
    filtro_cnae = _resolver_atividades(atividades)

    # --- origem sem precisar de banco
    origem = None
    if usar_contexto and not origem_texto:
        if not contexto_geo:
            return _esclarecimento(
                'Você disse "deste endereço", mas eu ainda não tenho uma '
                'origem nesta conversa. Informe um CNPJ, CEP, cidade/UF ou '
                'endereço (ex.: "Avenida Paulista, 1000, São Paulo/SP").'
            )
        origem = {
            'latitude': float(contexto_geo['latitude']),
            'longitude': float(contexto_geo['longitude']),
            'rotulo': contexto_geo.get('rotulo') or 'origem anterior',
        }
        origem_texto = contexto_geo.get('texto') or origem['rotulo']
    elif not origem_texto:
        return _esclarecimento(
            'Para buscar por proximidade eu preciso da origem: CNPJ completo, '
            'CEP, cidade/UF, endereço ou coordenada "latitude,longitude". '
            'Ex.: "Joinville/SC" ou "Avenida Paulista, 1000, São Paulo/SP".'
        )

    # --- consulta no banco
    conectar = conectar or _abrir_conexao
    try:
        conn = conectar()
    except Exception:
        logger.exception('Falha ao abrir conexao de proximidade')
        return {
            'ok': False,
            'etapa': 'execucao',
            'erro': 'Não foi possível consultar a base agora. Tente novamente.',
        }
    inicio = time.monotonic()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        if atividades and not (
                filtro_cnae['categorias'] or filtro_cnae['faixas']
                or filtro_cnae['cnaes']):
            filtro_cnae = _resolver_atividades(atividades, cur=cur)
            if not (filtro_cnae['categorias'] or filtro_cnae['faixas']
                    or filtro_cnae['cnaes']):
                registrar_atividade(
                    ' e '.join(str(a) for a in atividades),
                    filtro_cnae, AtividadeLog.ORIGEM_CHAT,
                )
                return {
                    'ok': False,
                    'etapa': 'atividade',
                    'erro': _mensagem_atividade_nao_reconhecida(
                        filtro_cnae['nao_reconhecidas'] or atividades),
                }

        if atividades:
            registrar_atividade(
                ' e '.join(str(a) for a in atividades), filtro_cnae,
                AtividadeLog.ORIGEM_CHAT,
            )

        if origem is None:
            origem, erro_origem = resolver_origem(cur, origem_texto)
            if not origem:
                erro = erro_origem or 'Não encontrei essa origem.'
                if 'não encontrad' in erro.lower():
                    erro = (
                        f'Não encontrei a origem "{origem_texto}". '
                        'Se for endereço, inclua cidade/UF '
                        '(ex.: "Avenida Paulista, 1000, São Paulo/SP") '
                        'ou use um CEP.'
                    )
                elif 'ambígu' in erro.lower() or 'ambigu' in erro.lower():
                    erro += ' Informe a UF (ex.: Sobral/CE).'
                else:
                    erro += (' Inclua cidade/UF ou use um CEP '
                             '(ex.: "Avenida Paulista, 1000, São Paulo/SP").')
                return _esclarecimento(erro)

        extras, extras_rotulos, extras_avisos = _converter_filtros_extras(
            cur, plano)

        usar_endereco = _tem_endereco(cur)
        usa_filtro = bool(
            filtro_cnae['faixas'] or filtro_cnae['cnaes']
            or capital or dt_ini_antes_de or extras
        )
        if usa_filtro:
            # Tabela de pontos pre-calculada: contagem/lista exatas sem a
            # varredura pesada de c_estabelecimentos. Fallback para o motor
            # antigo se a tabela ainda nao existir (ex.: ambiente novo).
            linhas = tem_mais = total = None
            try:
                tem_pontos = tem_tabela_total(cur, 'c_mapa_pontos_cnae')
            except Exception:
                logger.warning('Falha ao verificar c_mapa_pontos_cnae')
                tem_pontos = False
            if tem_pontos:
                try:
                    (linhas, tem_mais, total,
                     extras_ignorados) = _buscar_pontos_cnae(
                        cur, conn, origem, raio_km, limite, situacao,
                        filtro_cnae, uf, dt_ini_antes_de, capital, extras)
                except psycopg2.Error:
                    if extras:
                        # Erro real de SQL (sintaxe/permissao): deixa o
                        # handler externo devolver o erro, em vez de cair no
                        # motor antigo e esconder o problema atras de um
                        # resultado sem os filtros pedidos.
                        raise
                    logger.exception(
                        'Tabela de pontos falhou; usando motor antigo')
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    linhas = None
                except Exception:
                    logger.exception(
                        'Tabela de pontos falhou; usando motor antigo')
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    linhas = None
            elif extras:
                # Sem a tabela materializada nao ha como aplicar os filtros de
                # perfil: registra que foram ignorados (o resumo avisa).
                extras_ignorados = True
            if linhas is None and extras:
                extras_ignorados = True
            if linhas is None:
                if extras and not (
                        filtro_cnae['faixas'] or filtro_cnae['cnaes']
                        or capital or dt_ini_antes_de):
                    # So' havia filtros de perfil (que so' a tabela de pontos
                    # entende): refaz a consulta sem eles, mantendo origem,
                    # raio e situacao (compatibilidade com base antiga).
                    busca = (buscar_proximos_endereco if usar_endereco
                             else buscar_proximos)
                    linhas, tem_mais, total = busca(
                        cur,
                        origem['latitude'],
                        origem['longitude'],
                        raio_km,
                        somente_matrizes=False,
                        limite=limite,
                        situacao=situacao,
                    )
                else:
                    linhas, tem_mais, total = buscar_proximos_filtrado(
                        cur,
                        origem['latitude'],
                        origem['longitude'],
                        raio_km,
                        limite=limite,
                        situacao=situacao,
                        matrizes=False,
                        faixas_cnae=filtro_cnae['faixas'],
                        cnaes=filtro_cnae['cnaes'],
                        uf=uf,
                        dt_ini_antes_de=dt_ini_antes_de,
                        capital_min=capital,
                        usar_endereco=usar_endereco,
                    )
        else:
            # Sem filtro seletivo: motor da pagina (total vem da tabela
            # agregada por CEP; so nao existe com filtros de CNAE/data).
            busca = (buscar_proximos_endereco if usar_endereco
                     else buscar_proximos)
            linhas, tem_mais, total = busca(
                cur,
                origem['latitude'],
                origem['longitude'],
                raio_km,
                somente_matrizes=False,
                limite=limite,
                situacao=situacao,
            )
    except ValueError as exc:
        return {'ok': False, 'etapa': 'execucao', 'erro': str(exc)}
    except psycopg2.errors.QueryCanceled:
        return {
            'ok': False,
            'etapa': 'execucao',
            'erro': ('A consulta ficou pesada demais e foi cancelada. '
                     'Tente um raio menor ou informe a UF.'),
        }
    except psycopg2.Error:
        logger.exception('Erro do Postgres na consulta de proximidade')
        return {
            'ok': False,
            'etapa': 'execucao',
            'erro': 'Não foi possível consultar a base agora. Tente novamente.',
        }
    except Exception:
        logger.exception('Erro inesperado na consulta de proximidade')
        return {
            'ok': False,
            'etapa': 'execucao',
            'erro': 'Não foi possível concluir a consulta de proximidade.',
        }
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    tempo_ms = int((time.monotonic() - inicio) * 1000)
    total_indisponivel = total is None
    total_num = int(total or 0)
    rows = [_formatar_linha(linha) for linha in (linhas or [])]
    avisos_resumo = list(extras_avisos or [])
    if extras_ignorados:
        avisos_resumo.append(
            'Alguns filtros de perfil não puderam ser aplicados porque a '
            'tabela de pontos desta base ainda não tem esses campos.')
    filtros_resumo = _texto_filtros(uf, idade, capital, situacao,
                                    extras_rotulos)
    resumo = _resumo(
        total_num, len(rows), bool(tem_mais), filtro_cnae['rotulo'],
        origem.get('rotulo') or origem_texto, raio_km,
        uf=uf, idade=idade, capital=capital, situacao=situacao,
        total_indisponivel=total_indisponivel, usar_endereco=usar_endereco,
        extras_rotulos=extras_rotulos, avisos=avisos_resumo,
    )
    link = _link_proximidade(
        origem_texto, origem, raio_km, situacao,
        atividade=filtro_cnae['rotulo'] or None,
        uf=uf, idade=idade, capital=capital, extras=extras or None,
        pergunta=pergunta, resposta=resumo, limite=limite,
    )

    # Plano publico guardado em Mensagem.plano: alem do que a tela mostra
    # (origem/raio/link), guarda os campos necessarios para REEXECUTAR a
    # consulta depois (export do chat e follow-up "deste endereco").
    plano_publico = {
        'origem': {
            'texto': origem_texto,
            'rotulo': origem.get('rotulo'),
            'latitude': float(origem['latitude']),
            'longitude': float(origem['longitude']),
        },
        'raio_km': raio_km,
        'atividades': atividades,
        'situacao': plano.get('situacao') or 'todas',
        'uf': plano.get('uf'),
        'idade_min_anos': idade,
        'capital_min': capital,
        'municipio': plano.get('municipio'),
        'municipio_codigo': extras.get('municipio'),
        'simples': extras.get('simples'),
        'mei': extras.get('mei'),
        'natureza_juridica': plano.get('natureza_juridica'),
        'natureza_codigo': extras.get('natureza'),
        'porte': _porte_plano(plano.get('porte')),
        'porte_codigo': extras.get('porte'),
        'capital_max': extras.get('capital_max'),
        'com_telefone': bool(extras.get('telefone')),
        'com_email': bool(extras.get('email')),
        'socio_pj': bool(extras.get('socio_pj')),
        'situacao_especial': bool(extras.get('sit_esp')),
        'com_filiais': bool(extras.get('filiais')),
        'socios_min': extras.get('socios_min'),
        'socios_max': extras.get('socios_max'),
        'extras_ignorados': extras_ignorados,
        'limite': limite,
        'usar_endereco': usar_endereco,
        'filtros_resumo': filtros_resumo,
        'categorias': filtro_cnae['categorias'],
        'link_proximidade': link,
    }

    return {
        'ok': True,
        'rows': rows,
        'colunas': list(COLUNAS),
        'total': total_num,
        'exibidas': len(rows),
        'tem_mais': bool(tem_mais),
        'resumo': resumo,
        'link': link,
        'origem': plano_publico['origem'],
        'raio_km': raio_km,
        'filtros': {
            'uf': uf,
            'idade_min_anos': idade,
            'capital_min': capital,
            'situacao': situacao,
            'categorias': filtro_cnae['categorias'],
            'extras': extras or None,
            'extras_rotulos': list(extras_rotulos),
            'extras_ignorados': extras_ignorados,
        },
        'filtros_resumo': filtros_resumo,
        'tempo_ms': tempo_ms,
        'plano': plano_publico,
    }
