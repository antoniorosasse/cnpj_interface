# /home/neto/cnpj_interface/core/proximidade.py
"""
Busca por proximidade: estabelecimentos num raio de X km de um ponto.

Nao ha PostGIS no servidor (conferido em 2026-08: PG 18 local e PG 16 na VPS
sem a extensao, e cube/earthdistance tambem nao instalados). A busca entao e
SQL puro:

    1. caixa (bbox) calculada em Python -> varredura de c_ceps usando
       latitude/longitude (1,26 milhao de linhas, ~150-250 ms)
    2. join por cep com c_estabelecimentos (indice idx_estabelecimentos_cep)
    3. distancia haversine exata nas linhas da caixa
    4. keyset por (km, cnpj_basico, cnpj_ordem, cnpj_dv), sem OFFSET

A origem pode ser: coordenada "-26.9,-48.7", CEP (8 digitos), CNPJ (14
digitos, usa o endereco da matriz), cidade ("Joinville" ou "Joinville/SC") ou
endereco ("Rua do Principe, Joinville/SC" / "Rua do Principe, 89201-000").

Acentos: o banco nao tem a extensao unaccent (pg_extension so traz pg_trgm e
vector, conferido em 2026-11), entao a comparacao de nomes usa
translate()+upper() em SQL (ver `sql_sem_acento`) contra o texto normalizado em
Python por `sem_acento`. Assim "Picarras" acha "Balneario Picarras".

Total de paginas: o COUNT exato no raio custa 5-15 s (bitmap scan em 74,4 M de
estabelecimentos), entao a contagem vem da tabela agregada `c_ceps_estab`
(cep, n_matrizes, n_total), criada por
`ProjetoCargaDados: manage.py contar_estab_por_cep`. Sem essa tabela a busca
continua funcionando e a paginacao mostra "Pagina X" sem o total.

Filtro de situacao (`situacao=` na querystring, codigo cd_sit_cadastro): o total
sai de `c_ceps_estab_sit` (cep, cd_sit_cadastro, n_matrizes, n_total), criada por
`ProjetoCargaDados: manage.py contar_estab_por_cep_situacao`. A tabela sem
situacao (`c_ceps_estab`) nao serve para o filtro. Se `c_ceps_estab_sit` nao
existir, a tela cai para "Pagina X" (sem total) e continua funcionando.

Busca filtrada (`buscar_proximos_filtrado`, desde 25/11/2026): quando a
pergunta traz CNAE, data de abertura ou capital social, os CEPs do bbox sao
lidos em Python e passados como array (`= ANY(%(ceps)s)`); o filtro roda num
CTE MATERIALIZED antes da distancia. A ordem importa: com a varredura do raio
(ceps primeiro) + filtro de CNAE a consulta estourou 30 s, e a CTE de CEPs
sem array tem estimativa ~20x menor que o real (147 x 3.275 em Curitiba/5 km),
o que leva o planner a um hash join de 74 M de linhas. O total exato vem de
`count(*) OVER ()` na mesma consulta. Nessa funcao as filiais entram por
padrao (o raio de supermercado/padaria e' lead); a pagina continua com o
checkbox "somente matrizes". Medido em dev (25/11/2026): 4 a 22 s no
primeiro acesso (banco frio e I/O-bound) e 1,8 a 3,2 s na segunda execucao nos
3 casos sem capital; o caso com capital social e' o pior (17 a 22 s). Um indice
nao-parcial em cnae_principal foi testado e nao mudou o tempo: o gargalo e'
I/O aleatorio no heap ao varrer o raio (ver README).

Cursor do keyset: o km vai e volta na querystring com `repr(float)`
(round-trip exato; ver `km_para_texto`). Arredondar o km (f'{km:.6f}', que era o
codigo ate 2026-11) quebra a paginacao quando varias linhas empatam no mesmo km
- que e o caso normal, porque o km e do CEP e um CEP concentra milhares de
empresas: para cima o cursor pula o resto do grupo (perde linhas), para baixo
ele fica antes do grupo e a mesma pagina se repete para sempre.
"""
import json
import math
import re
import time
from functools import lru_cache
import unicodedata

from core.maps import montar_maps_url

RAIO_PADRAO_KM = 10
RAIO_MIN_KM = 1
RAIO_MAX_KM = 100
LIMITE_PAGINA = 20

# Ordenacao pelo km do ENDERECO (ordem=endereco na tela). A janela de CEPs
# continua sendo o que segura o custo: ela cresce por km_cep menos a folga do
# CEP (c_ceps_folga), de modo que um CEP fora da janela nao pode ter endereco
# mais perto que o corte. Folga acima de FOLGA_MAX_ORDEM_ENDERECO (1 km) nao
# usa a coordenada do endereco: cai no km do CEP (CEP generico/rural, onde o
# endereco nao ajuda). ALVO_JANELA: quantas linhas a janela precisa cobrir
# antes de cortar (margem para o keyset). Medido em Joinville/5 km: 0,50 s
# com a janela materializada, contra 1,0 s sem materializar.
FOLGA_MAX_ORDEM_ENDERECO = 1.0
ALVO_JANELA_ENDERECO = 60

# Mapa da /proximidade/ (densidade do raio): a coordenada da empresa e a do
# CEP, e um CEP concentra centenas/milhares de empresas no mesmo ponto. Um
# marcador por empresa empilharia tudo em uma bolinha (medido: as 20 linhas da
# pagina 1 caem em 1-2 coordenadas). Entao o mapa agrega em grade: cada celula
# tem a soma das empresas. Graus testados em (0.005 = ~550 m, 0.01 = ~1,1 km,
# 0.02 = ~2,2 km); o primeiro que couber em MAX_CELULAS_DENSIDADE vence.
GRADES_DENSIDADE = (0.005, 0.01, 0.02)
MAX_CELULAS_DENSIDADE = 3000

# Caixa usada para achar o logradouro a partir do centro do municipio: os CEPs
# nao tem indice geografico, entao primeiro recortamos a caixa (varredura de
# c_ceps, ~250 ms) e so depois aplicamos translate() nas linhas que sobraram.
RAIO_BUSCA_LOGRADOURO_KM = 60

# Tempo (s) que o resultado de to_regclass fica em memoria no processo.
TTL_TABELA_TOTAL = 300
_tabela_total_cache = None  # (valor, expira_em)

# Margem (em linhas) da janela de CEPs por km (ver SQL_PROXIMOS). A janela
# mantem so os CEPs ate cobrir as linhas da pagina; a margem cobre diferenca
# entre a contagem agregada (c_ceps_estab/_sit) e a realidade quando a tabela
# esta um pouco defasada, sem varrer o raio inteiro. Contagem subestimada so
# traz CEPs a mais (seguro); superestimada e absorvida pela margem.
MARGEM_JANELA_KM = 200

# Quantos cursores o historico de paginacao guarda (cada um vira ~22 chars na URL).
HIST_MAXIMO = 60

# 1 grau de latitude ~ 111,32 km em qualquer lugar; em longitude encolhe
# conforme a latitude (cos).
KM_POR_GRAU_LAT = 111.32

RE_COORDENADA = re.compile(r'^\s*(-?\d{1,3}(?:[.,]\d+)?)\s*,\s*(-?\d{1,3}(?:[.,]\d+)?)\s*$')
RE_CEP = re.compile(r'^\d{5}-?\d{3}$')
RE_CEP_NO_TEXTO = re.compile(r'\b\d{5}-\d{3}\b|\b\d{8}\b')
RE_SO_NUMERO = re.compile(r'^\d{1,6}$')

# Separadores do endereco: virgula, ponto-e-virgula, hifen solto ou " - ".
RE_PARTES_ENDERECO = re.compile(r'[,;]|\s+-\s+|\s+-\s*|\s*-\s+')

# Prefixos que atrapalham o LIKE quando a base grafa o logradouro sem eles.
TIPOS_LOGRADOURO = (
    'RUA', 'R', 'AVENIDA', 'AV', 'ALAMEDA', 'AL', 'TRAVESSA', 'TV', 'TRAV',
    'RODOVIA', 'ROD', 'ESTRADA', 'EST', 'PRACA', 'PCA', 'LARGO', 'LGO',
    'VIELA', 'SERVIDAO', 'PASSAGEM', 'VIA', 'BECO',
)

# 24 acentuadas minusculas + 24 maiusculas -> mesmas 24 letras sem acento e em
# caixa alta. Fazer a conversao em uma unica chamada evita depender do locale do
# cluster (aqui o upper() do Postgres esta em locale C, que nao sobe acentuada).
_ACENTOS = ('áàâãäéèêëíìîïóòôõöúùûüçñ'
            'ÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇÑ')
_SEM_ACENTO = ('AAAAAEEEEIIIIOOOOOUUUUCN'
               'AAAAAEEEEIIIIOOOOOUUUUCN')


def sql_sem_acento(coluna):
    """Expressao SQL: maiuscula, sem acento (para LIKE/igualdade em nomes)."""
    return f"upper(translate({coluna}, '{_ACENTOS}', '{_SEM_ACENTO}'))"


def sem_acento(texto):
    """Maiuscula, sem acento e com espacos colapsados (lado Python)."""
    if not texto:
        return ''
    decomposto = unicodedata.normalize('NFKD', str(texto))
    limpo = ''.join(c for c in decomposto if not unicodedata.combining(c))
    return re.sub(r'\s+', ' ', limpo).strip().upper()


# Abreviacoes comuns de tipo de logradouro que o cliente digita no chat/mapa.
ABREVIACOES_LOGRADOURO = {
    'AV': 'AVENIDA', 'AVE': 'AVENIDA', 'R': 'RUA', 'AL': 'ALAMEDA',
    'TV': 'TRAVESSA', 'EST': 'ESTRADA', 'ROD': 'RODOVIA', 'PC': 'PRACA',
    'PCA': 'PRACA', 'LGO': 'LARGO', 'VL': 'VILA', 'JD': 'JARDIM',
}


def normalizar_logradouro_busca(texto):
    """Normaliza 'Av. Paulista' -> 'AVENIDA PAULISTA' para o LIKE do banco."""
    termo = re.sub(r'[^A-Z0-9 ]+', ' ', sem_acento(texto))
    tokens = [ABREVIACOES_LOGRADOURO.get(t, t) for t in termo.split()]
    return ' '.join(tokens).strip()


SQL_CIDADE_EXATA = f"""
    SELECT cd_municipio, cd_ibge, nome, uf, latitude, longitude, n_ceps
      FROM c_municipios_geo
     WHERE {sql_sem_acento('nome')} = %(nome)s
       AND (%(uf)s = '' OR uf = %(uf)s)
       AND latitude IS NOT NULL
     ORDER BY n_ceps DESC
     LIMIT 5
"""

SQL_CIDADE_PARCIAL = f"""
    SELECT cd_municipio, cd_ibge, nome, uf, latitude, longitude, n_ceps
      FROM c_municipios_geo
     WHERE {sql_sem_acento('nome')} LIKE %(nome)s
       AND (%(uf)s = '' OR uf = %(uf)s)
       AND latitude IS NOT NULL
     ORDER BY n_ceps DESC
     LIMIT 5
"""

# Logradouro dentro da caixa do municipio. O BETWEEN vem antes do translate de
# proposito: o planner descarta as linhas fora da caixa sem chamar a funcao.
# O municipio e filtrado por id_municipio (IBGE), nao por nome: 19.120 CEPs tem
# nome_municipio com grafia diferente da de c_municipios_geo.
SQL_LOGRADOURO = f"""
    SELECT count(*) AS n_ceps,
           avg(latitude) AS latitude,
           avg(longitude) AS longitude,
           min(nome_municipio) AS nome_municipio,
           min(uf) AS uf
      FROM c_ceps
     WHERE latitude IS NOT NULL
       AND longitude IS NOT NULL
       AND latitude BETWEEN %(lat_min)s AND %(lat_max)s
       AND longitude BETWEEN %(lon_min)s AND %(lon_max)s
       AND (%(uf)s = '' OR uf = %(uf)s)
       AND (%(ibge)s = 0 OR id_municipio = %(ibge)s)
       AND {sql_sem_acento('logradouro')} LIKE %(termo)s
"""

# Media das coordenadas do ENDERECO (c_estab_geo/CNEFE) das empresas do
# logradouro. A media dos CEPs pode cair fora da rua quando o logradouro e'
# longo/curvo ou tem CEP com coordenada ruim (caso Rua do Principe,
# Joinville/SC: media dos CEPs -26.3051/-48.8364 x enderecos -26.30296/-48.84527,
# ~1 km fora). Usada quando ha pelo menos N_GEO_MIN enderecos casados.
SQL_LOGRADOURO_GEO = f"""
    WITH ceps AS MATERIALIZED (
        SELECT cep
          FROM c_ceps
         WHERE latitude IS NOT NULL
           AND longitude IS NOT NULL
           AND latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND longitude BETWEEN %(lon_min)s AND %(lon_max)s
           AND (%(uf)s = '' OR uf = %(uf)s)
           AND (%(ibge)s = 0 OR id_municipio = %(ibge)s)
           AND {sql_sem_acento('logradouro')} LIKE %(termo)s
    )
    SELECT count(*) AS n_geo,
           avg(g.latitude) AS latitude,
           avg(g.longitude) AS longitude
      FROM c_estabelecimentos e
      JOIN c_estab_geo g
        ON g.cnpj_completo = e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv
     WHERE e.cep IN (SELECT cep FROM ceps)
       AND {sql_sem_acento('e.logradouro')} LIKE %(termo)s
"""

# Minimo de enderecos casados para trocar a media dos CEPs pela dos enderecos.
N_GEO_MIN = 5
# Acima deste numero de CEPs o join com c_estab_geo fica caro demais; fica
# a media dos CEPs (avenida longa/reta).
N_CEPS_GEO_MAX = 20

SQL_CEP = """
    SELECT cep, latitude, longitude, nome_municipio, uf
      FROM c_ceps
     WHERE cep = %(cep)s
       AND latitude IS NOT NULL
       AND longitude IS NOT NULL
"""

# CNPJ -> coordenada do CEP da matriz; se o CEP nao tiver coordenada, cai no
# centroide do municipio (c_municipios_geo).
SQL_CNPJ = """
    SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
           e.uf,
           c.latitude,
           c.longitude,
           g.latitude AS geo_latitude,
           g.longitude AS geo_longitude,
           g.precisao AS geo_precisao,
           COALESCE(c.nome_municipio, mg.nome) AS municipio_nome,
           mg.latitude  AS mun_latitude,
           mg.longitude AS mun_longitude
      FROM c_estabelecimentos e
      LEFT JOIN c_ceps c ON c.cep = e.cep
      LEFT JOIN c_estab_geo g
        ON g.cnpj_completo = e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv
      LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
     WHERE e.cnpj_basico = %(basico)s
       AND e.cnpj_ordem = %(ordem)s
       AND e.cnpj_dv = %(dv)s
     LIMIT 1
"""


def _float(valor):
    """Converte '26,9' ou '26.9' em float; None quando nao der."""
    if valor is None:
        return None
    try:
        return float(str(valor).replace(',', '.'))
    except (TypeError, ValueError):
        return None


def _origem_cidade(cur, texto):
    """Cidade ('Joinville' ou 'Joinville/SC') -> centroide do municipio."""
    if '/' in texto:
        nome, _, uf = texto.partition('/')
    else:
        nome, uf = texto, ''
    nome = sem_acento(nome)
    uf = uf.strip().upper()[:2]

    cur.execute(SQL_CIDADE_EXATA, {'nome': nome, 'uf': uf})
    linhas = cur.fetchall()
    if not linhas:
        cur.execute(SQL_CIDADE_PARCIAL, {'nome': f'%{nome}%', 'uf': uf})
        linhas = cur.fetchall()

    if not linhas:
        return None, f'Cidade "{texto}" não encontrada. Tente "Joinville/SC".'

    municipios = {(linha['nome'], linha['uf']) for linha in linhas}
    if len(municipios) > 1:
        opcoes = ', '.join(f'{nome_mun}/{uf_mun}' for nome_mun, uf_mun in sorted(municipios)[:4])
        return None, (f'"{texto}" é ambíguo: {opcoes}. '
                      'Informe a UF (ex.: Sobral/CE).')

    linha = linhas[0]
    latitude = _float(linha['latitude'])
    longitude = _float(linha['longitude'])
    if latitude is None or longitude is None:
        return None, f'O município {linha["nome"]}/{linha["uf"]} não tem coordenada na base.'

    return {
        'latitude': latitude,
        'longitude': longitude,
        'rotulo': f'{linha["nome"]}/{linha["uf"]} (centro do município)',
        'nome': sem_acento(linha['nome']),
        'uf': linha['uf'],
        'cd_ibge': linha.get('cd_ibge') or 0,
    }, None


def _limpar_logradouro(parte):
    """Tira o numero do imovel do fim da parte ('Rua X, 500' -> 'Rua X')."""
    limpo = re.sub(r'[\s,]+\d{1,6}\s*$', '', parte or '').strip()
    return re.sub(r'\s+', ' ', limpo)


def _remover_tipo_logradouro(termo):
    """'RUA SETE DE SETEMBRO' -> 'SETE DE SETEMBRO' (a base as vezes omite o tipo).

    So vale quando sobra mais de uma palavra: com uma so ("AVENIDA BRASIL" ->
    "BRASIL") o LIKE passaria a casar Rua Brasil, Assis Brasil, Brasília e
    Vital Brasil juntos e a media cairia numa coordenada que nao e de nenhuma
    delas.
    """
    palavras = termo.split()
    sobra = ''
    if len(palavras) > 2 and palavras[0] in TIPOS_LOGRADOURO:
        sobra = palavras[1:]
    elif len(palavras) > 2 and palavras[1] in TIPOS_LOGRADOURO:
        sobra = palavras[2:]
    return ' '.join(sobra) if len(sobra) > 1 else ''


def _achar_cidade_no_texto(cur, partes):
    """Indice da parte que e um municipio (prefere as que tem '/UF')."""
    ordem = [i for i, parte in enumerate(partes) if '/' in parte]
    ordem += [i for i in range(len(partes) - 1, -1, -1) if i not in ordem]
    for indice in ordem:
        cidade, _erro = _origem_cidade(cur, partes[indice])
        if cidade:
            return indice, cidade
    return None, None


def _origem_endereco(cur, texto):
    """
    'Rua do Principe, 500, Joinville/SC' ou 'Rua do Principe, 89201-000'.

    A base nao guarda numero de imovel: a coordenada devolvida e a media dos
    CEPs do logradouro (o "meio" da rua), nao o numero exato.
    """
    partes = [p.strip() for p in RE_PARTES_ENDERECO.split(texto) if p.strip()]
    if len(partes) < 2:
        return None, None

    # 1) CEP no meio do texto: resposta exata, sem procurar logradouro.
    achado = RE_CEP_NO_TEXTO.search(texto)
    if achado:
        cep = achado.group(0).replace('-', '')
        cur.execute(SQL_CEP, {'cep': cep})
        linha = cur.fetchone()
        latitude = _float(linha['latitude']) if linha else None
        if latitude is not None and _float(linha['longitude']) is not None:
            logradouro = _limpar_logradouro(partes[0])
            rotulo = f'{logradouro} - ' if logradouro else ''
            rotulo += f'CEP {achado.group(0)}'
            if linha['nome_municipio']:
                rotulo += f' ({linha["nome_municipio"]}'
                rotulo += f'/{linha["uf"]})' if linha['uf'] else ')'
            return {
                'latitude': latitude,
                'longitude': _float(linha['longitude']),
                'rotulo': rotulo,
                'tipo': 'endereco',
            }, None

    # 2) Logradouro + cidade/UF.
    indice_cidade, cidade = _achar_cidade_no_texto(cur, partes)
    if not cidade:
        return None, ('Não encontrei a cidade no endereço. Use '
                      '"Rua do Príncipe, 500, Joinville/SC" ou informe só a cidade.')

    logradouro = ''
    for indice, parte in enumerate(partes):
        if indice == indice_cidade or RE_SO_NUMERO.match(parte):
            continue
        logradouro = _limpar_logradouro(parte)
        if logradouro:
            break
    if not logradouro:
        return None, ('Informe o logradouro antes da cidade '
                      '(ex.: "Rua do Príncipe, Joinville/SC").')

    caixa = caixa_geografica(cidade['latitude'], cidade['longitude'],
                             RAIO_BUSCA_LOGRADOURO_KM)
    normalizado = normalizar_logradouro_busca(logradouro)
    termos = [normalizado]
    # Variante sem tipo para bases que guardam o nome sem "RUA/AVENIDA".
    sem_tipo = _remover_tipo_logradouro(normalizado)
    if sem_tipo:
        termos.append(sem_tipo)
    # Variante abreviada (banco pode ter "AV PAULISTA" em vez de "AVENIDA").
    abreviado = re.sub(
        r'^(AVENIDA|RUA|ALAMEDA|TRAVESSA|ESTRADA|RODOVIA|PRACA|LARGO)\s+',
        lambda m: {'AVENIDA': 'AV', 'RUA': 'R', 'ALAMEDA': 'AL',
                   'TRAVESSA': 'TV', 'ESTRADA': 'EST',
                   'RODOVIA': 'ROD', 'PRACA': 'PC',
                   'LARGO': 'LGO'}.get(m.group(1), m.group(1)) + ' ',
        normalizado)
    if abreviado != normalizado:
        termos.append(abreviado)
    termos = list(dict.fromkeys(t for t in termos if t))

    # So procura dentro do municipio informado: cair para a UF inteira trazia
    # homonimo de outra cidade (ex.: "Rua das Palmeiras, Joinville/SC" virava
    # Blumenau/SC, a 100 km). Municipio e id_municipio IBGE, nao o nome.
    params = {
        **caixa,
        'uf': cidade.get('uf') or '',
        'ibge': cidade.get('cd_ibge') or 0,
    }
    linha = None
    for termo in termos:
        cur.execute(SQL_LOGRADOURO, {**params, 'termo': f'%{termo}%'})
        linha = cur.fetchone()
        if linha and linha['n_ceps']:
            break

    if not linha or not linha['n_ceps'] or _float(linha['latitude']) is None:
        return None, (f'Não encontrei o logradouro "{logradouro}" em '
                      f'{cidade["rotulo"].split(" (")[0]}. '
                      'Tente só a cidade ou um CEP.')

    # Tenta a media dos ENDERECOS (CNEFE). A media dos CEPs fica no meio
    # geometrico dos centroides e, em rua longa/curva, cai fora da rua.
    latitude = float(linha['latitude'])
    longitude = float(linha['longitude'])
    rotulo_geo = f'média de {linha["n_ceps"]} CEPs do logradouro'
    try:
        # Logradouro com muitos CEPs (avenida longa: Avenida Paulista tem 86)
        # faz o join com c_estab_geo varrer dezenas de milhares de enderecos
        # (medido: 29 s). Nesses casos a media dos CEPs ja e' boa e barata.
        if (int(linha['n_ceps']) <= N_CEPS_GEO_MAX
                and tem_tabela_total(cur, 'c_estab_geo')):
            # A RFB grava o logradouro SEM o tipo ("DO PRINCIPE", nao "RUA DO
            # PRINCIPE"); por isso tenta os dois termos e usa o que tiver
            # enderecos suficientes (o primeiro pode casar so 5 ruas/CEP).
            # O termo sem o tipo ("DO PRINCIPE") e' o que casa com a RFB;
            # tenta ele primeiro para nao pagar duas consultas.
            for termo_geo in reversed(termos):
                cur.execute(SQL_LOGRADOURO_GEO,
                            {**params, 'termo': f'%{termo_geo}%'})
                geo = cur.fetchone()
                if (geo and geo.get('n_geo')
                        and _float(geo.get('latitude')) is not None
                        and int(geo['n_geo']) >= N_GEO_MIN):
                    latitude = float(geo['latitude'])
                    longitude = float(geo['longitude'])
                    rotulo_geo = 'média dos endereços do logradouro'
                    break
    except Exception:
        # Sem c_estab_geo (ou consulta falhou): mantem a media dos CEPs.
        pass

    municipio = linha['nome_municipio'] or cidade['rotulo'].split('/')[0]
    rotulo_uf = f'/{linha["uf"]}' if linha['uf'] else ''
    return {
        'latitude': latitude,
        'longitude': longitude,
        'rotulo': f'{logradouro} - {municipio}{rotulo_uf} ({rotulo_geo})',
        'tipo': 'endereco',
    }, None


def resolver_origem(cur, texto):
    """
    Traduz o texto digitado em uma coordenada.

    Devolve (origem, erro): origem = {'latitude', 'longitude', 'rotulo'}.
    """
    texto = (texto or '').strip()
    # O chat pode mandar "CEP 89201-000"; a origem aceita o prefixo.
    texto = re.sub(r'^\s*cep\s*[:\-]?\s*', '', texto, flags=re.IGNORECASE).strip()
    if not texto:
        return None, 'Informe um CNPJ, CEP, cidade ou coordenada.'

    coordenada = RE_COORDENADA.match(texto)
    if coordenada:
        lat = _float(coordenada.group(1))
        lon = _float(coordenada.group(2))
        if lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            return None, 'Coordenada inválida. Use "latitude,longitude" (ex.: -26.9,-48.7).'
        return {'latitude': lat, 'longitude': lon,
                'rotulo': f'coordenada {lat:.5f}, {lon:.5f}'}, None

    if RE_CEP.match(texto):
        cep = texto.replace('-', '').replace('.', '')
        cur.execute(SQL_CEP, {'cep': cep})
        linha = cur.fetchone()
        if not linha:
            return None, (f'CEP {texto} não tem coordenada na base. '
                          'Tente a cidade (ex.: Joinville/SC).')
        return {
            'latitude': float(linha['latitude']),
            'longitude': float(linha['longitude']),
            'rotulo': (f'CEP {texto} - {linha["nome_municipio"] or ""}'
                       f'{"/" + linha["uf"] if linha["uf"] else ""}'),
        }, None

    digitos = ''.join(c for c in texto if c.isdigit())
    if len(digitos) == 14:
        cur.execute(SQL_CNPJ, {'basico': digitos[:8], 'ordem': digitos[8:12],
                               'dv': digitos[12:]})
        linha = cur.fetchone()
        if not linha:
            return None, f'CNPJ {texto} não encontrado.'
        rotulo_cnpj = (f'CNPJ {digitos} - {linha["municipio_nome"] or ""}'
                       f'{"/" + linha["uf"] if linha["uf"] else ""}')
        # Prefere a coordenada do endereco (CNEFE) ao centroide do CEP:
        # e o mesmo ponto que a lista e o mapa mostram para a empresa.
        latitude = _float(linha.get('geo_latitude'))
        longitude = _float(linha.get('geo_longitude'))
        if (latitude is not None and longitude is not None
                and not coordenada_em_terra(latitude, longitude)):
            latitude = longitude = None
        if latitude is None or longitude is None:
            latitude = _float(linha['latitude'])
            longitude = _float(linha['longitude'])
        if latitude is not None and longitude is not None:
            return {'latitude': latitude, 'longitude': longitude,
                    'rotulo': rotulo_cnpj, 'cnpj': digitos}, None
        latitude = _float(linha['mun_latitude'])
        longitude = _float(linha['mun_longitude'])
        if latitude is not None and longitude is not None:
            return {'latitude': latitude, 'longitude': longitude,
                    'rotulo': f'{rotulo_cnpj} (centro do município)'}, None
        return None, (f'O CNPJ {texto} não tem endereço com coordenada. '
                      'Tente a cidade (ex.: Joinville/SC).')

    # Endereco ("Rua X, 500, Cidade/UF") antes de cidade: um nome de municipio
    # nao tem virgula, entao o formato com partes so aparece em endereco.
    if RE_PARTES_ENDERECO.search(texto):
        origem_endereco, erro_endereco = _origem_endereco(cur, texto)
        if origem_endereco:
            return origem_endereco, None
        origem_cidade, erro_cidade = _origem_cidade(cur, texto)
        if origem_cidade:
            return origem_cidade, None
        return None, erro_endereco or erro_cidade

    return _origem_cidade(cur, texto)


@lru_cache(maxsize=1)
def _poligonos_terra_brasil():
    """Poligonos de terra do Brasil (BC250 lml_pais_a, simplificado)."""
    from pathlib import Path
    from django.conf import settings
    caminho = Path(settings.BASE_DIR) / 'static' / 'mapa' / 'land_br.geojson'
    if not caminho.exists():
        return ()
    try:
        dados = json.loads(caminho.read_text())
    except (OSError, ValueError):
        return ()
    poligonos = []
    for feicao in dados.get('features') or []:
        geom = feicao.get('geometry') or {}
        partes = ([geom.get('coordinates')] if geom.get('type') == 'Polygon'
                  else geom.get('coordinates') or [])
        for parte in partes:
            if not parte:
                continue
            anel = parte[0]
            if len(anel) < 4:
                continue
            lons = [p[0] for p in anel]
            lats = [p[1] for p in anel]
            poligonos.append((min(lons), min(lats), max(lons), max(lats), anel))
    return tuple(poligonos)


@lru_cache(maxsize=1)
def _land_edges_por_banda():
    """Arestas dos poligonos de terra em faixas de 0.01 grau.

    Evita varrer todas as arestas da costa para cada ponto: o teste de raio
    consulta somente as arestas que cruzam a faixa de latitude do ponto.
    """
    bandas = {}
    for _min_lon, _min_lat, _max_lon, _max_lat, anel in _poligonos_terra_brasil():
        for i in range(len(anel) - 1):
            x1, y1 = anel[i]
            x2, y2 = anel[i + 1]
            lo, hi = (y1, y2) if y1 <= y2 else (y2, y1)
            b0 = int((lo + 90.0) / 0.01)
            b1 = int((hi + 90.0) / 0.01)
            for b in range(b0, min(b1, b0 + 100) + 1):
                bandas.setdefault(b, []).append((x1, y1, x2, y2))
    return bandas


@lru_cache(maxsize=20000)
def coordenada_em_terra(lat, lon):
    """True quando (lat,lon) esta em terra firme (mascara BC250 do Brasil)."""
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return True
    banda = int((lat + 90.0) / 0.01)
    dentro = False
    for x1, y1, x2, y2 in _land_edges_por_banda().get(banda, ()):
        if ((y1 > lat) != (y2 > lat)) and (
                lon < (x2 - x1) * (lat - y1) / ((y2 - y1) or 1e-15) + x1):
            dentro = not dentro
    return dentro


def caixa_geografica(latitude, longitude, raio_km):
    """bbox que contem o circulo do raio (folga suficiente para o haversine)."""
    delta_lat = raio_km / KM_POR_GRAU_LAT
    # cos(lat) pode chegar a zero perto dos polos: protege o divisor
    cos_lat = max(math.cos(math.radians(latitude)), 0.01)
    delta_lon = raio_km / (KM_POR_GRAU_LAT * cos_lat)
    return {
        'lat_min': latitude - delta_lat,
        'lat_max': latitude + delta_lat,
        'lon_min': longitude - delta_lon,
        'lon_max': longitude + delta_lon,
    }


# CTE `ceps` (fallback): todos os CEPs do raio, ordenados por km. E o
# comportamento historico - funciona sempre, mas o planner do PostgreSQL 16
# faz um Hash Join em c_municipios_geo que quebra a ordem `c.km`, forca um
# Sort completo do raio inteiro e estoura o statement_timeout em regiao densa
# (Curitiba/10 km: 521 mil estabelecimentos). Por isso, com a tabela agregada
# disponivel, usar CTE_CEPS_JANELA (ver comentario la).
CTE_CEPS_TODOS = """
    , ceps AS MATERIALIZED (
        SELECT * FROM ceps_todos
         {filtro_km_min}
         ORDER BY km
    )
"""

# CTE `ceps` (janela por km): mantem so os CEPs dos grupos de km que podem
# conter as linhas da pagina. A ordenacao final e (km, cnpj_basico, ...); como
# km e do CEP, as linhas de um mesmo km saem contiguas. Com a contagem por CEP
# (c_ceps_estab / c_ceps_estab_sit, as mesmas tabelas do total), soma-se quantas
# empresas cabem em cada km e corta-se assim que a pagina ja esta coberta.
#   - pagina 1: acumulado antes do grupo < limite + margem.
#   - pagina N (cursor): idem, somando a contagem do km do cursor (as linhas
#     antes dele naquele grupo serao descartadas pelo keyset).
# E um superset do resultado real: o ORDER BY/LIMIT/keyset da query principal
# continua decidindo as linhas. Sem isso, o PG16 ordena o raio inteiro.
#
# Parametros de format:
#   {filtro_km_min}    poda opcional (WHERE km >= depois_km) - quando ha cursor
#   {tabela_contagem}  c_ceps_estab ou c_ceps_estab_sit
#   {coluna_contagem}  n_matrizes ou n_total
#   {filtro_contagem}  restricao extra da tabela de contagem (situacao)
#   {limite_janela}    expressao SQL: quantas linhas a janela precisa cobrir
CTE_CEPS_JANELA = """
    , ceps_contagem AS (
        SELECT t.cep, t.km, coalesce(ce.{coluna_contagem}, 0) AS n_aqui
          FROM (SELECT * FROM ceps_todos {filtro_km_min}) t
          LEFT JOIN {tabela_contagem} ce ON ce.cep = t.cep {filtro_contagem}
    )
    , ceps_km AS (
        SELECT km, sum(n_km) OVER (ORDER BY km) - n_km AS acum_antes
          FROM (SELECT km, sum(n_aqui) AS n_km FROM ceps_contagem GROUP BY km) g
    )
    , ceps AS MATERIALIZED (
        SELECT c.cep, c.latitude, c.longitude, c.nome_municipio, c.km
          FROM ceps_todos c
          JOIN ceps_km k USING (km)
         WHERE k.acum_antes < {limite_janela}
         ORDER BY c.km
    )
"""


SQL_PROXIMOS = """
    WITH ceps_todos AS MATERIALIZED (
        SELECT c.cep,
               c.latitude,
               c.longitude,
               c.nome_municipio,
               6371 * acos(least(1.0,
                   cos(radians(%(lat)s)) * cos(radians(c.latitude)) *
                   cos(radians(c.longitude) - radians(%(lon)s)) +
                   sin(radians(%(lat)s)) * sin(radians(c.latitude))
               )) AS km
          FROM c_ceps c
         WHERE c.latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND c.longitude BETWEEN %(lon_min)s AND %(lon_max)s
    )
    -- O total do raio precisa de TODOS os CEPs (ceps_todos); a busca usa uma
    -- CTE `ceps` propria: janela por km quando ha tabela agregada (ver
    -- CTE_CEPS_JANELA), senao todos os CEPs ordenados por km (CTE_CEPS_TODOS).
    {cte_ceps}
    {cte_total}
    SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
           e.cnpj_basico,
           e.cnpj_ordem,
           e.cnpj_dv,
           e.cd_matriz_filial,
           e.nm_fantasia,
           e.logradouro,
           e.numero,
           e.bairro,
           e.uf,
           COALESCE(mg.nome, c.nome_municipio) AS municipio_nome,
           e.ddd_1 || e.tel_1 AS telefone_1,
           e.email,
           e.cnae_principal,
           cn.nm_cnae AS atividade_principal,
           e.cd_sit_cadastro,
           CASE e.cd_sit_cadastro
               WHEN 1 THEN 'NULA'
               WHEN 2 THEN 'ATIVA'
               WHEN 3 THEN 'SUSPENSA'
               WHEN 4 THEN 'INAPTA'
               WHEN 8 THEN 'BAIXADA'
           END AS situacao_descricao,
           c.latitude,
           c.longitude,
           c.km
           {col_total}
      FROM ceps c
      JOIN c_estabelecimentos e ON e.cep = c.cep
      LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
      LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
     WHERE c.km <= %(raio)s
       {filtro_matriz}
       {filtro_situacao}
       {filtro_keyset}
     ORDER BY c.km, e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv
     LIMIT %(limite)s
"""

# Busca filtrada (chat e filtros que a pagina ainda nao tem): os CEPs do
# bbox sao lidos ANTES, em Python (uma consulta barata em c_ceps), e passados
# como array no `= ANY(%(ceps)s)`. Assim o planner nao tem a estimativa errada
# da CTE (ele achava 147 CEPs onde havia 3.275 em Curitiba/5 km e trocava o
# nested loop por um hash join que varria 74 M de linhas).
#
# A ordem foi medida em 25/11/2026 (base de 74,4 M, banco local):
#   - filtro no join do raio com CNAE: estourou 30 s;
#   - candidato por CNAE antes do raio: varre o estado inteiro (e filial nao
#     tem indice de cnae) -> timeout;
#   - CEPs do raio + array + filtro: 1,5 a 3 s quentes nos casos do chat.
#
# `cand_estab` MATERIALIZED garante que o filtro de estabelecimento roda
# primeiro. O capital social vira um EXISTS correlacionado (lookup por
# cnpj_basico so nos candidatos): como JOIN o planner comeca por c_empresas
# (71 M) e a consulta chega a 22 s.
#
# `count(*) OVER ()` traz o total exato com os mesmos filtros na mesma
# passada. Cuidado: o total conta estabelecimentos, nao empresas - com
# filiais incluidas (padrao do chat) a mesma empresa pode aparecer mais de
# uma vez.
#
# Modo ENDERECO (usar_endereco=True): junta c_estab_geo (CNEFE) e usa a
# coordenada do endereco quando existe E a folga do CEP (c_ceps_folga) e' de
# ate 1 km; senao continua o centroide do CEP. O bbox dos CEPs e' aberto em
# FOLGA_MAX_ORDEM_ENDERECO para nao perder enderecos que caem dentro do raio
# mas cujo CEP esta fora da caixa. O km da linha passa a ser o do endereco
# (e o keyset/total acompanham).
SQL_CEPS_CAIXA = """
    SELECT cep
      FROM c_ceps
     WHERE latitude BETWEEN %(lat_min)s AND %(lat_max)s
       AND longitude BETWEEN %(lon_min)s AND %(lon_max)s
"""

SQL_PROXIMOS_FILTRADO = """
    WITH cand_estab AS MATERIALIZED (
        SELECT e.cnpj_basico,
               e.cnpj_ordem,
               e.cnpj_dv,
               e.cep,
               e.cd_matriz_filial,
               e.nm_fantasia,
               e.logradouro,
               e.numero,
               e.bairro,
               e.uf,
               e.municipio,
               e.ddd_1,
               e.tel_1,
               e.email,
               e.cnae_principal,
               e.cd_sit_cadastro,
               e.dt_ini
          FROM c_estabelecimentos e
         WHERE e.cep = ANY(%(ceps)s)
           {filtros}
    )
    , cand_km AS (
        SELECT e.*,
               {campos_coordenada}
               c.nome_municipio AS cep_municipio,
               {campos_km}
               {campo_precisao_cand}
          FROM cand_estab e
          JOIN c_ceps c ON c.cep = e.cep
          {join_endereco}
    )
    SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
           e.cnpj_basico,
           e.cnpj_ordem,
           e.cnpj_dv,
           e.cd_matriz_filial,
           e.nm_fantasia,
           e.logradouro,
           e.numero,
           e.bairro,
           e.uf,
           COALESCE(mg.nome, e.cep_municipio) AS municipio_nome,
           e.ddd_1 || e.tel_1 AS telefone_1,
           e.email,
           e.cnae_principal,
           cn.nm_cnae AS atividade_principal,
           e.cd_sit_cadastro,
           CASE e.cd_sit_cadastro
               WHEN 1 THEN 'NULA'
               WHEN 2 THEN 'ATIVA'
               WHEN 3 THEN 'SUSPENSA'
               WHEN 4 THEN 'INAPTA'
               WHEN 8 THEN 'BAIXADA'
           END AS situacao_descricao,
           e.dt_ini,
           e.latitude,
           e.longitude,
           e.km
           {campo_precisao}
           {col_total}
      FROM cand_km e
      LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
      LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
     WHERE e.km <= %(raio)s
       {filtro_depois}
     ORDER BY {ordem_campo}, e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv
     LIMIT %(limite_mais)s
"""

# Teto e timeout da busca filtrada. O teto de 5.000 e' o mesmo do export do
# chat; a tela usa 1.000 (CHAT_SQL_MAX_ROWS). O timeout e' maior que o da
# pagina porque o candidato filtrado pode ser grande (atividade comum em
# capital) - mesmo assim, acima disso o certo e' refinar o filtro.
LIMITE_MAX_FILTRADO = 5000
# Teto do mapa filtrado: o ponto ja vem da tabela pre-calculada, entao da'
# para desenhar ate 30 mil pontos (agrupados no cliente) sem nova consulta.
LIMITE_MAPA_FILTRADO = 30000
TIMEOUT_FILTRADO_MS = 25000

# CEPs do bbox passados como array no `= ANY`. Em capital densa 5 km ja da
# ~3.300 (Curitiba) a ~9.500 (Av. Paulista); 50 mil cobre ate ~10 km nesses
# casos. Acima disso o array fica grande demais e o certo e' reduzir o raio
# (medido em 25/11/2026).
MAX_CEPS_FILTRADO = 50000

# Soma das contagens por CEP: c_ceps_estab (ProjetoCargaDados:
# contar_estab_por_cep) evita o COUNT no raio, que custa 5-15 s. O ANY(ARRAY)
# mantem 1 busca no indice por CEP; com JOIN o planner le a tabela inteira
# (~130 MB) e o raio de 100 km passa de 1,2 s para ~430 ms.
SQL_TOTAL_RAIO = """
    , total AS (
        SELECT coalesce(sum(ce.{coluna}), 0)::bigint AS n
          FROM c_ceps_estab ce
         WHERE ce.cep = ANY(ARRAY(SELECT c.cep FROM {cte_ceps} c
                                   WHERE c.km <= %(raio)s))
    )
"""

# Mesma ideia com o filtro de situacao: c_ceps_estab_sit tem uma linha por
# (cep, cd_sit_cadastro), entao a soma ja vem restrita a situacao pedida.
# Criada por ProjetoCargaDados: manage.py contar_estab_por_cep_situacao.
SQL_TOTAL_RAIO_SIT = """
    , total AS (
        SELECT coalesce(sum(ce.{coluna}), 0)::bigint AS n
          FROM c_ceps_estab_sit ce
         WHERE ce.cep = ANY(ARRAY(SELECT c.cep FROM {cte_ceps} c
                                   WHERE c.km <= %(raio)s))
           AND ce.cd_sit_cadastro = %(situacao)s
    )
"""

# ---------------------------------------------------------------------------
# Salto para uma pagina qualquer ("Ir para a pagina N")
# ---------------------------------------------------------------------------
# A listagem e keyset (km, cnpj), entao nao existe "pular N paginas" de graca:
# um OFFSET no raio custou de 4 s a 23 s (medido em 06/11/2026, Joinville/SC,
# 10 km, 150 mil matrizes), porque o km e calculado sobre todos os
# estabelecimentos do raio. O caminho barato usa o fato de o km ser do CEP:
#   1) a tabela agregada diz quantas empresas tem cada CEP; acumulando por km
#      descobrimos em qual CEP cai a linha pedida (~0,4 s);
#   2) dentro daquele CEP (indice idx_estabelecimentos_cep) um OFFSET pequeno
#      devolve o CNPJ da linha (~0,4 s).
# O resultado e o cursor keyset da linha ANTERIOR a primeira da pagina, que e
# exatamente o que buscar_proximos espera em `depois`.
# ---------------------------------------------------------------------------
# Ordem por distancia do ENDERECO (ordem=endereco)
# ---------------------------------------------------------------------------
# O km do CEP e o que sustenta a paginacao rapida: todas as empresas de um CEP
# dividem o mesmo km, entao a janela cumulativa por km e exata. Com o km do
# endereco (c_estab_geo) isso deixa de valer, e a janela passa a usar
# `km_cep - folga_cep` como limite inferior: se `km_cep - folga` ja passou do
# corte, nenhum endereco daquele CEP pode estar mais perto. A folga vem de
# c_ceps_folga (ProjetoCargaDados: carregar_folga_ceps) e e limitada a
# FOLGA_MAX_ORDEM_ENDERECO; CEP com folga maior continua ordenando pelo km do
# CEP (o endereco nao ajudaria mesmo).
#
# A janela e MATERIALIZED de proposito: sem isso o planner faz o join com
# c_estabelecimentos para todos os CEPs do raio e so depois corta (~1,0 s em
# Joinville/5 km, contra ~0,50 s com a materializacao).
SQL_PROXIMOS_ENDERECO = """
    WITH ceps_todos AS MATERIALIZED (
        SELECT c.cep,
               c.latitude,
               c.longitude,
               c.generico,
               c.nome_municipio,
               coalesce(f.folga_km, 0)::float AS folga,
               6371 * acos(least(1.0,
                   cos(radians(%(lat)s)) * cos(radians(c.latitude)) *
                   cos(radians(c.longitude) - radians(%(lon)s)) +
                   sin(radians(%(lat)s)) * sin(radians(c.latitude))
               )) AS km
          FROM c_ceps c
          LEFT JOIN c_ceps_folga f ON f.cep = c.cep
         WHERE c.latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND c.longitude BETWEEN %(lon_min)s AND %(lon_max)s
    )
    , contagem AS MATERIALIZED (
        SELECT t.*, coalesce(ce.{coluna_contagem}, 0) AS n
          FROM ceps_todos t
          LEFT JOIN {tabela_contagem} ce ON ce.cep = t.cep {filtro_contagem}
         WHERE t.km >= %(km_min)s
    )
    , acumulado AS (
        SELECT km, sum(n) OVER (ORDER BY km) - n AS antes
          FROM (SELECT km, sum(n) AS n FROM contagem GROUP BY km) g
    )
    , corte AS (
        SELECT coalesce(min(km), 1e9) AS km_corte
          FROM acumulado WHERE antes >= %(alvo)s
    )
    , extensao AS (
        SELECT coalesce(max(least(folga, %(folga_max)s)), 0) AS ext
          FROM contagem WHERE km <= (SELECT km_corte FROM corte)
    )
    , janela AS MATERIALIZED (
        SELECT * FROM contagem
         WHERE km <= (SELECT km_corte + ext FROM corte, extensao)
           AND km <= %(raio)s
    )
    {cte_total}
    , base AS (
        SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
               e.cnpj_basico,
               e.cnpj_ordem,
               e.cnpj_dv,
               e.cd_matriz_filial,
               e.nm_fantasia,
               e.logradouro,
               e.numero,
               e.bairro,
               e.uf,
               COALESCE(mg.nome, c.nome_municipio) AS municipio_nome,
               e.ddd_1 || e.tel_1 AS telefone_1,
               e.email,
               e.cnae_principal,
               cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               CASE e.cd_sit_cadastro
                   WHEN 1 THEN 'NULA'
                   WHEN 2 THEN 'ATIVA'
                   WHEN 3 THEN 'SUSPENSA'
                   WHEN 4 THEN 'INAPTA'
                   WHEN 8 THEN 'BAIXADA'
               END AS situacao_descricao,
               CASE WHEN g.latitude IS NOT NULL
                    THEN g.latitude ELSE c.latitude END AS latitude,
               CASE WHEN g.latitude IS NOT NULL
                    THEN g.longitude ELSE c.longitude END AS longitude,
               c.latitude  AS latitude_cep,
               c.longitude AS longitude_cep,
               c.km AS km_cep,
               c.generico AS cep_generico,
               CASE WHEN g.latitude IS NOT NULL
                    THEN 6371 * acos(least(1.0,
                         cos(radians(%(lat)s)) * cos(radians(g.latitude)) *
                         cos(radians(g.longitude) - radians(%(lon)s)) +
                         sin(radians(%(lat)s)) * sin(radians(g.latitude))
                    ))
                    ELSE c.km
               END AS km,
               g.precisao AS geo_precisao
               {col_total}
          FROM janela c
          JOIN c_estabelecimentos e ON e.cep = c.cep
          LEFT JOIN c_estab_geo g
                 ON g.cnpj_completo = e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
         WHERE TRUE
           {filtro_matriz}
           {filtro_situacao}
    )
    SELECT * FROM base
     WHERE (%(depois_km)s IS NULL
            OR (km, cnpj_basico, cnpj_ordem, cnpj_dv) >
               (%(depois_km)s, %(depois_basico)s, %(depois_ordem)s, %(depois_dv)s))
     ORDER BY km, cnpj_basico, cnpj_ordem, cnpj_dv
     LIMIT %(limite)s
"""


def buscar_proximos_endereco(cur, latitude, longitude, raio_km, somente_matrizes,
                             depois=None, limite=LIMITE_PAGINA, situacao=None):
    """
    Como buscar_proximos, mas ordenando pelo km do ENDERECO (c_estab_geo).

    O km devolvido em cada linha e o do endereco quando existe (precisao
    'exato'/'rua' e folga do CEP <= 1 km); senao e o do CEP, como antes. O
    keyset continua sendo (km, cnpj) - so muda a origem do km.
    """
    params = {
        'lat': latitude,
        'lon': longitude,
        'raio': raio_km,
        'limite': limite + 1,
        'alvo': ALVO_JANELA_ENDERECO,
        'folga_max': FOLGA_MAX_ORDEM_ENDERECO,
        'km_min': 0.0,
    }
    params.update(caixa_geografica(latitude, longitude, raio_km))

    if depois:
        params.update({
            'depois_km': depois[0],
            'depois_basico': depois[1][:8],
            'depois_ordem': depois[1][8:12],
            'depois_dv': depois[1][12:14],
        })
        # Poda: um CEP cujo km - folga ja passou do cursor nao contribui.
        params['km_min'] = depois[0] - FOLGA_MAX_ORDEM_ENDERECO
    else:
        params['depois_km'] = None
        params['depois_basico'] = None
        params['depois_ordem'] = None
        params['depois_dv'] = None

    filtro_matriz = 'AND e.cd_matriz_filial = 1' if somente_matrizes else ''
    filtro_situacao = ''
    if situacao:
        filtro_situacao = 'AND e.cd_sit_cadastro = %(situacao)s'
        params['situacao'] = situacao
        tabela_contagem = 'c_ceps_estab_sit'
        filtro_contagem = 'AND ce.cd_sit_cadastro = %(situacao)s'
        coluna_contagem = 'n_matrizes' if somente_matrizes else 'n_total'
        cte_total = SQL_TOTAL_RAIO_SIT.format(coluna=coluna_contagem,
                                              cte_ceps='ceps_todos')
        col_total = ', (SELECT n FROM total) AS total_raio'
    else:
        tabela_contagem = 'c_ceps_estab'
        filtro_contagem = ''
        coluna_contagem = 'n_matrizes' if somente_matrizes else 'n_total'
        cte_total = SQL_TOTAL_RAIO.format(coluna=coluna_contagem,
                                          cte_ceps='ceps_todos')
        col_total = ', (SELECT n FROM total) AS total_raio'

    sql = SQL_PROXIMOS_ENDERECO.format(
        tabela_contagem=tabela_contagem,
        coluna_contagem=coluna_contagem,
        filtro_contagem=filtro_contagem,
        cte_total=cte_total,
        col_total=col_total,
        filtro_matriz=filtro_matriz,
        filtro_situacao=filtro_situacao,
    )
    cur.execute("SET LOCAL statement_timeout = 5000")
    cur.execute(sql, params)
    linhas = cur.fetchall()
    tem_mais = len(linhas) > limite
    linhas = list(linhas[:limite])

    if linhas:
        basicos = sorted({linha['cnpj_basico'] for linha in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)
            linha['geo_precisao'] = linha.get('geo_precisao')

    if linhas and linhas[0].get('total_raio') is not None:
        total = linhas[0]['total_raio']
    else:
        total = 0 if depois is None else None

    return linhas, tem_mais, total



def buscar_proximos_filtrado_raio_endereco(
        cur, latitude, longitude, raio_km, limite=248,
        matrizes=True, situacao=None, faixas_cnae=None, cnaes=None, uf=None,
        dt_ini_antes_de=None, capital_min=None, depois=None, contar=True):
    """Busca filtrada com RAIO e TOTAL pela coordenada do endereco (CNEFE).

    Diferente de buscar_proximos_filtrado (que mantem o raio no CEP), aqui
    entram as empresas cujo ENDERECO esta dentro do raio, mesmo que o centro
    do CEP esteja fora. Quem nao tem linha em c_estab_geo continua entrando
    pelo centro do CEP (fallback). O total e o keyset usam a mesma distancia
    exibida.

    Estrategia de performance:
      - geo: c_estab_geo recortado por bbox e pela distancia (indice
        (latitude, longitude)); so depois junta c_estabelecimentos;
      - fallback: c_ceps recortado por bbox/distancia + NOT EXISTS em
        c_estab_geo;
      - as duas correntes sao unidas por (km, cnpj) e paginadas por keyset.
    """
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km}
    filtros = []
    if matrizes:
        filtros.append('e.cd_matriz_filial = 1')
    if situacao not in (None, ''):
        params['situacao'] = int(situacao)
        filtros.append('e.cd_sit_cadastro = %(situacao)s')
    if uf:
        params['uf'] = str(uf).strip().upper()[:2]
        filtros.append('e.uf = %(uf)s')
    if dt_ini_antes_de is not None:
        params['dt_ini_antes_de'] = dt_ini_antes_de
        filtros.append('e.dt_ini < %(dt_ini_antes_de)s')
    partes_cnae = []
    for i, (inicio, fim) in enumerate(faixas_cnae or []):
        params[f'cnae_min_{i}'] = inicio
        params[f'cnae_max_{i}'] = fim
        partes_cnae.append(
            f'e.cnae_principal BETWEEN %(cnae_min_{i})s AND %(cnae_max_{i})s')
    if cnaes:
        params['cnaes'] = list(cnaes)
        partes_cnae.append('e.cnae_principal = ANY(%(cnaes)s)')
    if partes_cnae:
        filtros.append('(' + ' OR '.join(partes_cnae) + ')')
    if capital_min is not None:
        params['capital_min'] = float(capital_min)
        filtros.append(
            'EXISTS (SELECT 1 FROM c_empresas emp '
            'WHERE emp.cnpj_basico = e.cnpj_basico '
            'AND emp.capital_social > %(capital_min)s)')
    filtro = (' AND ' + ' AND '.join(filtros)) if filtros else ''

    delta_lat = raio_km / 111.32
    delta_lon = raio_km / (111.32 * max(0.01, math.cos(math.radians(latitude))))
    params.update({
        'lat_min': latitude - delta_lat, 'lat_max': latitude + delta_lat,
        'lon_min': longitude - delta_lon, 'lon_max': longitude + delta_lon,
    })
    haversine_g = (
        '6371 * 2 * asin(sqrt(power(sin(radians((g.latitude - %(lat)s) / 2)), 2)'
        ' + cos(radians(%(lat)s)) * cos(radians(g.latitude))'
        ' * power(sin(radians((g.longitude - %(lon)s) / 2)), 2)))'
    )
    haversine_c = (
        '6371 * 2 * asin(sqrt(power(sin(radians((c.latitude - %(lat)s) / 2)), 2)'
        ' + cos(radians(%(lat)s)) * cos(radians(c.latitude))'
        ' * power(sin(radians((c.longitude - %(lon)s) / 2)), 2)))'
    )
    base = f"""
        WITH geo AS MATERIALIZED (
            SELECT cnpj_completo, latitude, longitude, precisao,
                   {haversine_g} AS km
              FROM c_estab_geo g
             WHERE g.latitude BETWEEN %(lat_min)s AND %(lat_max)s
               AND g.longitude BETWEEN %(lon_min)s AND %(lon_max)s
               AND {haversine_g} <= %(raio)s
        ), addr AS MATERIALIZED (
            SELECT substr(g.cnpj_completo, 1, 8) AS cnpj_basico,
                   substr(g.cnpj_completo, 9, 4) AS cnpj_ordem,
                   substr(g.cnpj_completo, 13, 2) AS cnpj_dv,
                   g.km, g.latitude, g.longitude, g.precisao
              FROM geo g
              JOIN c_estabelecimentos e
                ON e.cnpj_basico = substr(g.cnpj_completo, 1, 8)
               AND e.cnpj_ordem = substr(g.cnpj_completo, 9, 4)
               AND e.cnpj_dv = substr(g.cnpj_completo, 13, 2)
             WHERE TRUE {filtro}
        ), cep AS MATERIALIZED (
            SELECT e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
                   {haversine_c} AS km,
                   c.latitude, c.longitude, 'cep'::text AS precisao
              FROM c_ceps c
              JOIN c_estabelecimentos e ON e.cep = c.cep
             WHERE c.latitude BETWEEN %(lat_min)s AND %(lat_max)s
               AND c.longitude BETWEEN %(lon_min)s AND %(lon_max)s
               AND {haversine_c} <= %(raio)s
               AND NOT EXISTS (
                   SELECT 1 FROM c_estab_geo g2
                    WHERE g2.cnpj_completo = e.cnpj_basico
                      || e.cnpj_ordem || e.cnpj_dv)
               {filtro}
        ), todos AS (
            SELECT * FROM addr UNION ALL SELECT * FROM cep
        )
    """
    cursor_sql = ''
    if depois:
        try:
            depois_km, depois_cnpj = depois
            depois_km = float(depois_km)
            if len(str(depois_cnpj)) != 14:
                raise ValueError
            params.update({
                'depois_km': depois_km,
                'depois_basico': str(depois_cnpj)[:8],
                'depois_ordem': str(depois_cnpj)[8:12],
                'depois_dv': str(depois_cnpj)[12:14],
            })
            cursor_sql = (
                ' AND (t.km, t.cnpj_basico, t.cnpj_ordem, t.cnpj_dv) > '
                '(%(depois_km)s, %(depois_basico)s, %(depois_ordem)s, %(depois_dv)s)')
        except (TypeError, ValueError):
            depois = None

    # O union addr/cep materializado e pequeno; forcar nested loop evita o
    # planner varrer c_estabelecimentos/c_estab_geo em hash/seq para a pagina.
    try:
        cur.execute('SET LOCAL enable_seqscan = off')
        cur.execute('SET LOCAL enable_hashjoin = off')
        cur.execute('SET LOCAL enable_mergejoin = off')
    except Exception:
        pass

    total = None
    if contar:
        cur.execute(f'{base} SELECT count(*) AS total FROM todos', params)
        total = int(cur.fetchone()['total'] or 0)

    sql = base + f"""
        SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
               e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.cd_matriz_filial, e.nm_fantasia, e.logradouro, e.numero,
               e.bairro, e.uf,
               COALESCE(mg.nome, c.nome_municipio) AS municipio_nome,
               e.ddd_1 || e.tel_1 AS telefone_1, e.email,
               e.cnae_principal, cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               CASE e.cd_sit_cadastro
                   WHEN 1 THEN 'NULA' WHEN 2 THEN 'ATIVA'
                   WHEN 3 THEN 'SUSPENSA' WHEN 4 THEN 'INAPTA'
                   WHEN 8 THEN 'BAIXADA' END AS situacao_descricao,
               e.dt_ini,
               t.km, t.latitude, t.longitude, t.precisao AS geo_precisao,
               t.km AS km_endereco
          FROM todos t
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = t.cnpj_basico
           AND e.cnpj_ordem = t.cnpj_ordem
           AND e.cnpj_dv = t.cnpj_dv
          JOIN c_ceps c ON c.cep = e.cep
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
         WHERE TRUE {cursor_sql}
         ORDER BY t.km, t.cnpj_basico, t.cnpj_ordem, t.cnpj_dv
         LIMIT %(limite)s
    """
    params['limite'] = limite + 1
    cur.execute(sql, params)
    linhas = list(cur.fetchall())
    tem_mais = len(linhas) > limite
    linhas = linhas[:limite]
    if linhas:
        basicos = sorted({linha['cnpj_basico'] for linha in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)
    if total is None:
        total = 0 if depois is None else None
    return linhas, tem_mais, total

SQL_CEP_DO_INDICE = """
    WITH ceps AS MATERIALIZED (
        SELECT c.cep,
               6371 * acos(least(1.0,
                   cos(radians(%(lat)s)) * cos(radians(c.latitude)) *
                   cos(radians(c.longitude) - radians(%(lon)s)) +
                   sin(radians(%(lat)s)) * sin(radians(c.latitude))
               )) AS km
          FROM c_ceps c
         WHERE c.latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND c.longitude BETWEEN %(lon_min)s AND %(lon_max)s
    )
    , contagem AS (
        SELECT c.cep, c.km, ce.{coluna} AS n
          FROM ceps c
          JOIN {tabela} ce ON ce.cep = c.cep
         WHERE c.km <= %(raio)s
           {filtro_situacao}
    )
    , acumulado AS (
        SELECT cep, km, sum(n) OVER (ORDER BY km, cep) - n AS antes
          FROM contagem
    )
    SELECT cep, km, antes
      FROM acumulado
     WHERE antes <= %(alvo)s
     ORDER BY antes DESC
     LIMIT 1
"""

# CNPJ que ocupa a posicao `resto` dentro do CEP achado acima (0 = primeiro).
SQL_CNPJ_NA_POSICAO = """
    SELECT cnpj_basico || cnpj_ordem || cnpj_dv AS cnpj_completo
      FROM c_estabelecimentos
     WHERE cep = %(cep)s
       {filtro_matriz}
       {filtro_situacao}
     ORDER BY cnpj_basico, cnpj_ordem, cnpj_dv
     OFFSET %(resto)s
     LIMIT 1
"""

# Retornos de cursor_para_pagina que nao sao um cursor.
PAGINA_ALEM_DO_FIM = 'fim'
PAGINA_SEM_TABELA = 'sem-tabela'


def tem_tabela_total(cur, nome='c_ceps_estab'):
    """
    A tabela agregada `nome` existe? (cache de TTL_TABELA_TOTAL s por nome)

    c_ceps_estab serve ao total sem filtro; c_ceps_estab_sit, ao total com
    filtro de situacao.
    """
    global _tabela_total_cache
    agora = time.time()
    if not isinstance(_tabela_total_cache, dict):
        _tabela_total_cache = {}
    item = _tabela_total_cache.get(nome)
    if item and item[1] > agora:
        return item[0]
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS existe", [nome])
    linha = cur.fetchone()
    existe = bool(linha['existe']) if linha else False
    _tabela_total_cache[nome] = (existe, agora + TTL_TABELA_TOTAL)
    return existe


def buscar_proximos(cur, latitude, longitude, raio_km, somente_matrizes,
                    depois=None, limite=LIMITE_PAGINA, situacao=None):
    """
    Estabelecimentos ate raio_km do ponto, ordenados do mais perto.

    depois = (km, cnpj_completo) do ultimo resultado da pagina anterior.
    situacao = codigo cd_sit_cadastro (1 nula, 2 ativa, 3 suspensa, 4 inapta,
    8 baixada) ou None para todas.
    Com `depois`, a CTE de CEPs e podada em km >= depois_km (o total do raio
    continua saindo de ceps_todos): mesma lista, sem varrer o raio inteiro.
    Havendo a tabela agregada, a CTE de CEPs ainda usa a janela por km
    (CTE_CEPS_JANELA): so entram os grupos de km que cobrem a pagina, e o
    PostgreSQL 16 nao precisa ordenar o raio inteiro (ver o comentario da
    constante). Sem a tabela agregada, cai em CTE_CEPS_TODOS (comportamento
    antigo, correto porem sem essa poda).
    Devolve (linhas, tem_mais, total) - total e None quando a tabela agregada
    nao existe: c_ceps_estab sem filtro, c_ceps_estab_sit com filtro de
    situacao (ver o docstring do modulo).
    """
    params = {
        'lat': latitude,
        'lon': longitude,
        'raio': raio_km,
        'limite': limite + 1,
    }
    params.update(caixa_geografica(latitude, longitude, raio_km))

    filtro_matriz = 'AND e.cd_matriz_filial = 1' if somente_matrizes else ''
    filtro_situacao = ''
    if situacao:
        filtro_situacao = 'AND e.cd_sit_cadastro = %(situacao)s'
        params['situacao'] = situacao
    filtro_keyset = ''
    filtro_km_min = ''
    if depois:
        filtro_keyset = ('AND (c.km, e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv) > '
                         '(%(depois_km)s, %(depois_basico)s, %(depois_ordem)s, %(depois_dv)s)')
        # Poda da CTE de CEPs: toda linha que passa no keyset tem
        # km >= depois_km, entao descartar os CEPs mais proximos que o cursor
        # nao muda o resultado. Sem isso o custo cresce com a pagina (o
        # planner percorre os CEPs em ordem e joga fora tudo antes do cursor):
        # Joinville/10 km ia de 0,4 s na pagina 2 para 9 s na ultima.
        filtro_km_min = 'WHERE km >= %(depois_km)s'
        cnpj = depois[1]
        params.update({
            'depois_km': depois[0],
            'depois_basico': cnpj[:8],
            'depois_ordem': cnpj[8:12],
            'depois_dv': cnpj[12:14],
        })

    # Total: c_ceps_estab (sem filtro) ou c_ceps_estab_sit (com filtro de
    # situacao). Sem a tabela correspondente, a tela fica em "Pagina X".
    coluna_contagem = 'n_matrizes' if somente_matrizes else 'n_total'
    if situacao:
        com_total = tem_tabela_total(cur, 'c_ceps_estab_sit')
        cte_total = SQL_TOTAL_RAIO_SIT
        tabela_contagem = 'c_ceps_estab_sit'
    else:
        com_total = tem_tabela_total(cur, 'c_ceps_estab')
        cte_total = SQL_TOTAL_RAIO
        tabela_contagem = 'c_ceps_estab'

    # CTE `ceps`: com a tabela agregada, usa a janela por km (CTE_CEPS_JANELA)
    # para nao ordenar o raio inteiro no PG16 (ver comentario da constante).
    # A contagem usada na janela e a mesma do total (mesma tabela e coluna),
    # entao a janela e exatamente "as linhas que o total conta ate aqui".
    if com_total:
        filtro_contagem = ('AND ce.cd_sit_cadastro = %(situacao)s'
                           if situacao else '')
        if depois:
            # Janela = km do cursor inteiro + o que falta pra pagina. O grupo
            # do km do cursor entra por inteiro porque o keyset ainda vai
            # descartar as linhas antes do cifrao dele.
            filtro_contagem_cb = ('AND cb.cd_sit_cadastro = %(situacao)s'
                                  if situacao else '')
            limite_janela = (
                'coalesce((SELECT sum(coalesce(cb.{col}, 0)) '
                'FROM ceps_todos tb '
                'LEFT JOIN {tab} cb ON cb.cep = tb.cep {filtro_cb} '
                'WHERE tb.km = %(depois_km)s), 0) + %(limite)s + {margem}'
            ).format(col=coluna_contagem, tab=tabela_contagem,
                     filtro_cb=filtro_contagem_cb, margem=MARGEM_JANELA_KM)
        else:
            limite_janela = '%(limite)s + {}'.format(MARGEM_JANELA_KM)
        cte_ceps = CTE_CEPS_JANELA.format(
            filtro_km_min=filtro_km_min,
            tabela_contagem=tabela_contagem,
            coluna_contagem=coluna_contagem,
            filtro_contagem=filtro_contagem,
            limite_janela=limite_janela,
        )
    else:
        # Sem tabela agregada nao ha como medir a janela: mantem o
        # comportamento antigo (todos os CEPs do raio, ordenados por km).
        cte_ceps = CTE_CEPS_TODOS.format(filtro_km_min=filtro_km_min)

    sql = SQL_PROXIMOS.format(
        cte_ceps=cte_ceps,
        filtro_matriz=filtro_matriz,
        filtro_situacao=filtro_situacao,
        filtro_keyset=filtro_keyset,
        cte_total=(cte_total.format(
            coluna=coluna_contagem,
            cte_ceps='ceps_todos')
            if com_total else ''),
        col_total=', (SELECT n FROM total) AS total_raio' if com_total else '',
    )
    cur.execute("SET LOCAL statement_timeout = 15000")
    cur.execute(sql, params)
    linhas = cur.fetchall()
    tem_mais = len(linhas) > limite
    linhas = list(linhas[:limite])
    if com_total and linhas:
        total = linhas[0]['total_raio']
    else:
        # Sem linhas a CTE nao devolve o total; na primeira pagina (sem cursor)
        # o vazio significa zero estabelecimentos no raio, e isso ja e o total.
        total = 0 if (com_total and depois is None) else None

    if linhas:
        # Razao social vem de c_empresas: consulta a parte para nao fazer
        # o join dentro da CTE (que nao tem LIMIT e veria a cidade inteira).
        basicos = sorted({linha['cnpj_basico'] for linha in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)

    return linhas, tem_mais, total


def buscar_proximos_filtrado(cur, latitude, longitude, raio_km, limite=248,
                             situacao=None, matrizes=False,
                             faixas_cnae=None, cnaes=None, uf=None,
                             dt_ini_antes_de=None, capital_min=None,
                             depois=None, contar=True, usar_endereco=False,
                             ordenar_por_endereco=False):
    """
    Estabelecimentos ate raio_km do ponto, com filtros seletivos.

    Diferente de `buscar_proximos` (que varre todos os CEPs do raio e usa a
    tabela agregada para o total), aqui o filtro entra antes da distancia:

      1. os CEPs do bbox sao lidos em Python (uma consulta barata em c_ceps);
      2. `cand_estab` MATERIALIZED filtra c_estabelecimentos por
         `cep = ANY(ceps)` + filtros (CNAE, UF, situacao, dt_ini);
      3. se houver capital social, o filtro e' um EXISTS correlacionado por
         cnpj_basico (se virar JOIN, o planner comeca por c_empresas (71 M)
         e a consulta chega a 22 s);
      4. a distancia haversine e o total (`count(*) OVER ()`) saem na mesma
         consulta.

    Parametros:
      raio_km         1..100 (clampado); na pratica o filtro limita pelo
                      numero de CEPs do bbox (MAX_CEPS_FILTRADO, ~10 km em
                      capital). Acima disso levanta ValueError.
      limite          1..LIMITE_MAX_FILTRADO (default 248 = "as N mais proximas")
      situacao        codigo cd_sit_cadastro (2 = ativa) ou None
      matrizes        True = so matriz; False (default) = matriz + filial.
                      O chat usa False porque filial de supermercado/padaria
                      tambem e' lead; a pagina usa True no checkbox.
      faixas_cnae     lista de (min, max) inteiros, ex.: [(2400000, 2599999)]
      cnaes           lista de subclasses explicitas, ex.: [8630501, ...]
      uf              sigla (filtra e.uf)
      dt_ini_antes_de date: "abertas ha mais de X anos" (dt_ini < data)
      capital_min     numero: "capital social acima de R$ X" (> capital_min)
      depois          cursor keyset (km, cnpj_completo) da ultima linha da
                      pagina anterior (None = primeira pagina); usado pela
                      pagina e pelo export para paginar sem OFFSET
      contar          True (default) devolve o total exato via count(*) OVER ();
                      False nao calcula o total (export em blocos, onde o custo
                      de contar cada bloco nao compensa) e devolve total=None
      usar_endereco   True = km/coordenada do ENDERECO (c_estab_geo/CNEFE)
                      quando existe e a folga do CEP e' <= 1 km; senao do CEP.
                      Quem chama deve conferir se c_estab_geo e c_ceps_folga
                      existem (a pagina usa _resolver_ordem).

    Sem pelo menos um de faixas_cnae/cnaes/capital_min/dt_ini_antes_de a
    funcao levanta ValueError: `uf`/`situacao` sozinhos nao sao seletivos o
    bastante e o caminho correto e' `buscar_proximos`.

    Devolve (linhas, tem_mais, total):
      linhas   list[dict] com cnpj_completo, razao_social, municipio_nome,
               atividade_principal, situacao_descricao, dt_ini, latitude,
               longitude, km, maps_url etc. (campos de `buscar_proximos` +
               capital_social)
      tem_mais True quando total > limite
      total    total exato da consulta com os mesmos filtros (count(*) OVER ())
    """
    faixas = [(int(a), int(b)) for a, b in (faixas_cnae or [])
              if a is not None and b is not None]
    lista_cnaes = sorted({int(c) for c in (cnaes or []) if c is not None})
    if not faixas and not lista_cnaes and capital_min is None and dt_ini_antes_de is None:
        raise ValueError(
            'buscar_proximos_filtrado exige filtro de CNAE, data de abertura '
            'ou capital social; sem filtro seletivo use buscar_proximos.'
        )

    raio_km = max(RAIO_MIN_KM, min(RAIO_MAX_KM, int(raio_km)))
    limite = max(1, min(LIMITE_MAX_FILTRADO, int(limite)))

    # No modo endereco o bbox dos CEPs abre FOLGA_MAX_ORDEM_ENDERECO: um
    # endereco pode estar dentro do raio mesmo com o centroide do CEP um pouco
    # fora da caixa (a folga e' o desvio maximo endereco x centroide no CEP).
    raio_caixa = raio_km
    if usar_endereco:
        raio_caixa = min(RAIO_MAX_KM, raio_km + FOLGA_MAX_ORDEM_ENDERECO)
    caixa = caixa_geografica(latitude, longitude, raio_caixa)
    params = {
        'lat': latitude,
        'lon': longitude,
        'raio': raio_km,
        'limite_mais': limite + 1,
    }
    params.update(caixa)
    if usar_endereco:
        params['folga_max'] = FOLGA_MAX_ORDEM_ENDERECO

    # CEPs do bbox lidos antes e passados como array. O `= ANY(array)` usa o
    # indice de cep sem depender da estimativa do planner (que errava feio na
    # CTE: 147 x 3.275 CEPs em Curitiba/5 km).
    cur.execute(SQL_CEPS_CAIXA, caixa)
    ceps = [linha['cep'] for linha in cur.fetchall()]
    if not ceps:
        return [], False, 0
    if len(ceps) > MAX_CEPS_FILTRADO:
        raise ValueError(
            'A área de busca é grande demais para esse filtro: '
            f'{len(ceps):,} CEPs no raio. '
            'Reduza o raio para cerca de 10 km ou informe a UF/cidade.'
        )
    params['ceps'] = ceps

    filtros = []
    if matrizes:
        filtros.append('AND e.cd_matriz_filial = 1')
    if situacao not in (None, ''):
        params['situacao'] = int(situacao)
        filtros.append('AND e.cd_sit_cadastro = %(situacao)s')
    if uf:
        params['uf'] = str(uf).strip().upper()[:2]
        filtros.append('AND e.uf = %(uf)s')
    if dt_ini_antes_de is not None:
        params['dt_ini_antes_de'] = dt_ini_antes_de
        filtros.append('AND e.dt_ini < %(dt_ini_antes_de)s')

    # CNAE: faixas (divisao/secao) e/ou subclasses explicitas, ligadas por OR
    # dentro do mesmo filtro. Um OR de BETWEEN por divisao nao escala (medido:
    # 11,6 s com BETWEENs separados x 0,7 s com a faixa unica), por isso a
    # taxonomia ja entrega divisoes consecutivas num intervalo so.
    partes_cnae = []
    for indice, (inicio, fim) in enumerate(faixas):
        params[f'cnae_min_{indice}'] = inicio
        params[f'cnae_max_{indice}'] = fim
        partes_cnae.append(
            f'e.cnae_principal BETWEEN %(cnae_min_{indice})s '
            f'AND %(cnae_max_{indice})s'
        )
    if lista_cnaes:
        params['cnaes'] = lista_cnaes
        partes_cnae.append('e.cnae_principal = ANY(%(cnaes)s)')
    if partes_cnae:
        filtros.append('AND (' + ' OR '.join(partes_cnae) + ')')

    # Capital social entra como EXISTS correlacionado: o lookup por
    # cnpj_basico (PK) roda so nos candidatos. Medido em 25/11/2026
    # (Curitiba/10 km, transportadoras): 22 s com JOIN/hash contra c_empresas
    # (71 M) x 8,4 s com EXISTS.
    if capital_min is not None:
        params['capital_min'] = float(capital_min)
        filtros.append(
            'AND EXISTS (SELECT 1 FROM c_empresas emp '
            'WHERE emp.cnpj_basico = e.cnpj_basico '
            'AND emp.capital_social > %(capital_min)s)'
        )

    filtro_depois = ''
    if depois:
        try:
            depois_km, depois_cnpj = depois
            depois_km = float(depois_km)
            if len(str(depois_cnpj)) == 14:
                campo_depois = 'e.km_endereco' if ordenar_por_endereco else 'e.km'
                filtro_depois = (
                    f'AND ({campo_depois}, e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv) > '
                    '(%(depois_km)s, %(depois_basico)s, %(depois_ordem)s, '
                    '%(depois_dv)s)'
                )
                params.update({
                    'depois_km': depois_km,
                    'depois_basico': str(depois_cnpj)[:8],
                    'depois_ordem': str(depois_cnpj)[8:12],
                    'depois_dv': str(depois_cnpj)[12:14],
                })
        except (TypeError, ValueError):
            filtro_depois = ''

    if usar_endereco:
        campos_coordenada = (
            'CASE WHEN g.latitude IS NOT NULL '
            'AND coalesce(f.folga_km, 0) <= %(folga_max)s\n'
            '                    THEN g.latitude ELSE c.latitude END AS latitude,\n'
            '               CASE WHEN g.latitude IS NOT NULL '
            'AND coalesce(f.folga_km, 0) <= %(folga_max)s\n'
            '                    THEN g.longitude ELSE c.longitude END AS longitude,\n'
            '               g.latitude AS latitude_endereco,\n'
            '               g.longitude AS longitude_endereco,\n'
            '               g.precisao AS precisao_endereco,'
        )
        haversine_g = (
            '6371 * acos(least(1.0,\n'
            '                       cos(radians(%(lat)s)) * cos(radians(g.latitude)) *\n'
            '                       cos(radians(g.longitude) - radians(%(lon)s)) +\n'
            '                       sin(radians(%(lat)s)) * sin(radians(g.latitude))\n'
            '                   ))'
        )
        haversine_c = (
            '6371 * acos(least(1.0,\n'
            '                       cos(radians(%(lat)s)) * cos(radians(c.latitude)) *\n'
            '                       cos(radians(c.longitude) - radians(%(lon)s)) +\n'
            '                       sin(radians(%(lat)s)) * sin(radians(c.latitude))\n'
            '                   ))'
        )
        campos_km = (
            'CASE WHEN g.latitude IS NOT NULL '
            'AND coalesce(f.folga_km, 0) <= %(folga_max)s\n'
            f'                    THEN {haversine_g}\n'
            f'                    ELSE {haversine_c} END AS km,\n'
            f'               {haversine_c} AS km_cep,\n'
            '               CASE WHEN g.latitude IS NOT NULL\n'
            f'                    THEN {haversine_g}\n'
            f'                    ELSE {haversine_c} END AS km_endereco'
        )
        campo_precisao_cand = (
            ",\n               CASE WHEN g.latitude IS NOT NULL "
            "AND coalesce(f.folga_km, 0) <= %(folga_max)s "
            "THEN g.precisao ELSE 'cep' END AS geo_precisao"
        )
        join_endereco = (
            'LEFT JOIN c_estab_geo g\n'
            '                 ON g.cnpj_completo = e.cnpj_basico || e.cnpj_ordem '
            '|| e.cnpj_dv\n'
            '          LEFT JOIN c_ceps_folga f ON f.cep = e.cep'
        )
        campo_precisao = (',\n           e.geo_precisao,'
                          '\n           e.latitude_endereco,'
                          '\n           e.longitude_endereco,'
                          '\n           e.precisao_endereco,'
                          '\n           e.km_cep,'
                          '\n           e.km_endereco')
    else:
        campos_coordenada = 'c.latitude,\n               c.longitude,'
        campos_km = (
            '6371 * acos(least(1.0,\n'
            '                   cos(radians(%(lat)s)) * cos(radians(c.latitude)) *\n'
            '                   cos(radians(c.longitude) - radians(%(lon)s)) +\n'
            '                   sin(radians(%(lat)s)) * sin(radians(c.latitude))\n'
            '               )) AS km'
        )
        campo_precisao_cand = ''
        join_endereco = ''
        campo_precisao = ''

    sql = SQL_PROXIMOS_FILTRADO.format(
        filtros='\n           '.join(filtros),
        filtro_depois=filtro_depois,
        col_total=(', count(*) OVER () AS total_filtrado' if contar else ''),
        campos_coordenada=campos_coordenada,
        campos_km=campos_km,
        campo_precisao_cand=campo_precisao_cand,
        join_endereco=join_endereco,
        campo_precisao=campo_precisao,
        ordem_campo=('e.km_endereco' if ordenar_por_endereco else 'e.km'),
    )

    cur.execute(f'SET LOCAL statement_timeout = {TIMEOUT_FILTRADO_MS}')
    cur.execute(sql, params)
    linhas = cur.fetchall()

    if ordenar_por_endereco:
        for linha in linhas:
            linha['km'] = (linha.get('km_endereco')
                           if linha.get('km_endereco') is not None
                           else linha.get('km'))
            if linha.get('precisao_endereco'):
                linha['geo_precisao'] = linha['precisao_endereco']

    if contar:
        total = int(linhas[0]['total_filtrado']) if linhas else 0
        tem_mais = total > limite
    else:
        total = None
        tem_mais = len(linhas) > limite
    linhas = list(linhas[:limite])

    if linhas:
        # Razao social e capital vem de c_empresas so para as linhas da pagina
        # (o join no candidato inteiro materializaria texto de milhares de
        # empresas sem necessidade).
        basicos = sorted({linha['cnpj_basico'] for linha in linhas})
        cur.execute('SELECT cnpj_basico, razao_social, capital_social '
                    'FROM c_empresas WHERE cnpj_basico = ANY(%s)', [basicos])
        dados = {r['cnpj_basico']: r for r in cur.fetchall()}
        for linha in linhas:
            empresa = dados.get(linha['cnpj_basico']) or {}
            linha['razao_social'] = empresa.get('razao_social')
            linha['capital_social'] = empresa.get('capital_social')
            linha['maps_url'] = montar_maps_url(linha)

    return linhas, tem_mais, total


# ---------------------------------------------------------------------------


def buscar_proximos_pontos_cnae(cur, latitude, longitude, raio_km,
                                limite=248, situacao=None, matrizes=False,
                                faixas_cnae=None, cnaes=None, uf=None,
                                dt_ini_antes_de=None, capital_min=None,
                                extras=None, depois=None):
    """Busca filtrada exata usando c_mapa_pontos_cnae (um ponto/CNPJ).

    A tabela ja tem CNAE/situacao/matriz/coordenada. O join com
    c_estabelecimentos so entra quando o filtro pede data/capital; assim a
    contagem e a pagina nao materializam 25 mil linhas para devolver 248.
    """
    faixas = [(int(a), int(b)) for a, b in (faixas_cnae or [])
              if a is not None and b is not None]
    lista_cnaes = sorted({int(c) for c in (cnaes or []) if c is not None})
    extras = extras or {}
    if (not faixas and not lista_cnaes and capital_min is None
            and dt_ini_antes_de is None and not any(
                v for k, v in extras.items()
                if k in ('municipio','simples','mei','natureza','porte',
                         'capital_max','telefone','email','socio_pj',
                         'sit_esp','filiais','socios_min','socios_max')
                and v is not None and v is not False and v != '')):
        raise ValueError('sem filtro seletivo')
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km,
              'limite': limite + 1}
    params.update(caixa_geografica(latitude, longitude, raio_km))
    filtros = []
    if situacao is not None:
        params['situacao'] = situacao
        filtros.append('p.cd_sit_cadastro = %(situacao)s')
    if matrizes:
        filtros.append('p.cd_matriz_filial = 1')
    # A UF fica FORA do WHERE do CTE de candidatos. Se ela entra no mesmo
    # WHERE do CNAE, o planner escolhe o indice (uf,latitude,longitude) e
    # varre o bbox inteiro (ex.: transporte em Curitiba levava ~100 s). O
    # filtro de UF e aplicado no COUNT e no SELECT externo.
    if uf:
        params['uf'] = str(uf).strip().upper()[:2]
    partes = []
    for i, (a, b) in enumerate(faixas):
        params[f'a{i}'] = a
        params[f'b{i}'] = b
        partes.append(f'p.cnae_subclasse BETWEEN %(a{i})s AND %(b{i})s')
    if lista_cnaes:
        params['cnaes'] = lista_cnaes
        partes.append('p.cnae_subclasse = ANY(%(cnaes)s)')
    if partes:
        filtros.append('(' + ' OR '.join(partes) + ')')
    filtros.extend(filtros_extras_pontos(extras, params))

    precisa_estab = False
    join_estab = ''
    # dt_ini e capital_social ja estao materializados na tabela de pontos.
    if dt_ini_antes_de is not None:
        params['dt_ini_antes_de'] = dt_ini_antes_de
        filtros.append('p.dt_ini < %(dt_ini_antes_de)s')
    if capital_min is not None:
        params['capital_min'] = float(capital_min)
        filtros.append('p.capital_social > %(capital_min)s')
    hav = ('6371 * 2 * asin(sqrt(power(sin(radians((p.latitude - %(lat)s) / 2)), 2)'
           ' + cos(radians(%(lat)s)) * cos(radians(p.latitude))'
           ' * power(sin(radians((p.longitude - %(lon)s) / 2)), 2)))')
    where = ' AND '.join(filtros)
    cursor_sql = ''
    if depois:
        try:
            depois_km, depois_cnpj = depois
            depois_cnpj = str(depois_cnpj)
            if len(depois_cnpj) != 14:
                raise ValueError
            params.update({'depois_km': float(depois_km),
                           'depois_cnpj': depois_cnpj})
            cursor_sql = (' AND ({hav}, p.cnpj_completo) > '
                          '(%(depois_km)s, %(depois_cnpj)s)').format(hav=hav)
        except (TypeError, ValueError):
            depois = None
    base = f"""
        WITH pontos AS MATERIALIZED (
            SELECT p.cnpj_completo, p.latitude, p.longitude, p.uf, {hav} AS km
              FROM c_mapa_pontos_cnae p {join_estab}
             WHERE {where}
               AND p.latitude BETWEEN %(lat_min)s AND %(lat_max)s
               AND p.longitude BETWEEN %(lon_min)s AND %(lon_max)s
               AND {hav} <= %(raio)s
               {cursor_sql}
             ORDER BY km, p.cnpj_completo
             LIMIT %(limite)s
        )
    """
    # O count precisa de todos os pontos, nao do LIMIT/cursor da pagina.
    params_count = {k: v for k, v in params.items()
                    if k not in ('depois_km', 'depois_cnpj')}
    params_count['limite'] = 10 ** 9
    base_count = base.replace(cursor_sql, '') if cursor_sql else base
    where_uf = ' WHERE uf = %(uf)s' if uf else ''
    cur.execute(base_count + f'SELECT count(*) AS total FROM pontos{where_uf}',
                params_count)
    total = int(cur.fetchone()['total'] or 0)
    cur.execute(base + f"""
        SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
               e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.cd_matriz_filial, e.nm_fantasia, e.logradouro, e.numero,
               e.bairro, e.uf,
               COALESCE(mg.nome, '') AS municipio_nome,
               e.ddd_1 || e.tel_1 AS telefone_1, e.email,
               e.cnae_principal, cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               CASE e.cd_sit_cadastro
                   WHEN 1 THEN 'NULA' WHEN 2 THEN 'ATIVA'
                   WHEN 3 THEN 'SUSPENSA' WHEN 4 THEN 'INAPTA'
                   WHEN 8 THEN 'BAIXADA' END AS situacao_descricao,
               e.dt_ini, p.latitude, p.longitude, p.km,
               'exato'::text AS geo_precisao,
               NULL::text AS latitude_endereco,
               NULL::text AS longitude_endereco,
               NULL::text AS precisao_endereco
          FROM pontos p
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = substr(p.cnpj_completo, 1, 8)
           AND e.cnpj_ordem = substr(p.cnpj_completo, 9, 4)
           AND e.cnpj_dv = substr(p.cnpj_completo, 13, 2)
          JOIN c_empresas emp ON emp.cnpj_basico = e.cnpj_basico
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
         {'WHERE p.uf = %(uf)s' if uf else ''}
         ORDER BY p.km, p.cnpj_completo
         LIMIT %(limite)s
    """, params)
    linhas = list(cur.fetchall())
    tem_mais = total > limite
    linhas = linhas[:limite]
    if linhas:
        basicos = sorted({linha['cnpj_basico'] for linha in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)
    return linhas, tem_mais, total




def buscar_proximos_pontos_sem_cnae(cur, latitude, longitude, raio_km,
                                    limite=20, situacao=None, matrizes=False,
                                    depois=None, contar=True):
    """Busca sem filtro de CNAE na tabela de pontos (lista + total exato).

    Usada pela pagina no recorte sem atividade. A CTE `pontos` faz a
    paginacao keyset por (km, cnpj) e o join de nomes so roda nas linhas da
    pagina. `contar=False` evita o COUNT em raios muito grandes.
    """
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km,
              'limite': limite + 1,
              **caixa_geografica(latitude, longitude, raio_km)}
    filtros = []
    if situacao is not None:
        params['situacao'] = situacao
        filtros.append('p.cd_sit_cadastro = %(situacao)s')
    if matrizes:
        filtros.append('p.cd_matriz_filial = 1')
    hav = ('6371 * 2 * asin(sqrt(power(sin(radians((p.latitude - %(lat)s) / 2)), 2)'
           ' + cos(radians(%(lat)s)) * cos(radians(p.latitude))'
           ' * power(sin(radians((p.longitude - %(lon)s) / 2)), 2)))')
    cursor_sql = ''
    if depois:
        try:
            depois_km, depois_cnpj = depois
            depois_cnpj = str(depois_cnpj)
            if len(depois_cnpj) != 14:
                raise ValueError
            params.update({'depois_km': float(depois_km),
                           'depois_cnpj': depois_cnpj})
            cursor_sql = (' AND ({hav}, p.cnpj_completo) > '
                          '(%(depois_km)s, %(depois_cnpj)s)').format(hav=hav)
        except (TypeError, ValueError):
            depois = None
    where = ' AND '.join(filtros + [
        f'{hav} <= %(raio)s',
        'p.latitude BETWEEN %(lat_min)s AND %(lat_max)s',
        'p.longitude BETWEEN %(lon_min)s AND %(lon_max)s',
    ])
    total = None
    if contar:
        cur.execute(f"""
            SELECT count(*) AS n
              FROM c_mapa_pontos_cnae p
             WHERE {where}
        """, params)
        total = int(cur.fetchone()['n'] or 0)
    cur.execute(f"""
        WITH pontos AS MATERIALIZED (
            SELECT p.cnpj_completo, p.latitude, p.longitude, {hav} AS km
              FROM c_mapa_pontos_cnae p
             WHERE {where}
               {cursor_sql}
             ORDER BY km, p.cnpj_completo
             LIMIT %(limite)s
        )
        SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
               e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.cd_matriz_filial, e.nm_fantasia, e.logradouro, e.numero,
               e.bairro, e.uf,
               COALESCE(mg.nome, '') AS municipio_nome,
               e.ddd_1 || e.tel_1 AS telefone_1, e.email,
               e.cnae_principal, cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               CASE e.cd_sit_cadastro
                   WHEN 1 THEN 'NULA' WHEN 2 THEN 'ATIVA'
                   WHEN 3 THEN 'SUSPENSA' WHEN 4 THEN 'INAPTA'
                   WHEN 8 THEN 'BAIXADA' END AS situacao_descricao,
               e.dt_ini, p.latitude, p.longitude, p.km,
               'exato'::text AS geo_precisao,
               NULL::text AS latitude_endereco,
               NULL::text AS longitude_endereco,
               NULL::text AS precisao_endereco
          FROM pontos p
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = substr(p.cnpj_completo, 1, 8)
           AND e.cnpj_ordem = substr(p.cnpj_completo, 9, 4)
           AND e.cnpj_dv = substr(p.cnpj_completo, 13, 2)
          JOIN c_empresas emp ON emp.cnpj_basico = e.cnpj_basico
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
         ORDER BY p.km, p.cnpj_completo
    """, params)
    linhas = list(cur.fetchall())
    tem_mais = len(linhas) > limite
    linhas = linhas[:limite]
    if linhas:
        basicos = sorted({l['cnpj_basico'] for l in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)
    return linhas, tem_mais, total


def filtros_extras_pontos(filtros, params, alias='p'):
    """Condicoes dos campos materializados em c_mapa_pontos_cnae."""
    cond = []
    if not filtros:
        return cond
    if filtros.get('municipio'):
        params['municipio'] = int(filtros['municipio'])
        cond.append(f'{alias}.municipio = %(municipio)s')
    if filtros.get('simples'):
        params['simples'] = filtros['simples']
        cond.append(f'{alias}.op_simples = %(simples)s')
    if filtros.get('mei'):
        params['mei'] = filtros['mei']
        cond.append(f'{alias}.op_mei = %(mei)s')
    if filtros.get('natureza'):
        params['natureza'] = int(filtros['natureza'])
        cond.append(f'{alias}.nat_juridica = %(natureza)s')
    if filtros.get('porte'):
        params['porte'] = int(filtros['porte'])
        cond.append(f'{alias}.porte_empresa = %(porte)s')
    if filtros.get('capital_max'):
        params['capital_max'] = float(filtros['capital_max'])
        cond.append(f'coalesce({alias}.capital_social, 0) <= %(capital_max)s')
    if filtros.get('telefone'):
        cond.append(f'{alias}.tem_telefone = true')
    if filtros.get('email'):
        cond.append(f'{alias}.tem_email = true')
    if filtros.get('socio_pj'):
        cond.append(f'{alias}.tem_socio_pj = true')
    if filtros.get('sit_esp'):
        cond.append(f'{alias}.tem_sit_esp = true')
    if filtros.get('filiais'):
        cond.append(f'{alias}.qtd_filiais > 0')
    if filtros.get('socios_min') is not None:
        params['socios_min'] = int(filtros['socios_min'])
        cond.append(f'{alias}.qtd_socios >= %(socios_min)s')
    if filtros.get('socios_max') is not None:
        params['socios_max'] = int(filtros['socios_max'])
        cond.append(f'{alias}.qtd_socios <= %(socios_max)s')
    return cond


def buscar_pontos_grupo_filtrado(cur, grid, glat, glon,
                                    situacao=None, matrizes=False,
                                    faixas_cnae=None, cnaes=None, uf=None,
                                    origem_lat=None, origem_lon=None,
                                    raio_busca=None, dt_ini_antes_de=None,
                                    capital_min=None, extras=None, limite=300):
    """Empresas de uma celula do mapa filtrado, usando endereco quando existe.

    A bbox da tabela de pontos e usada apenas para achar candidatos baratos;
    a coordenada final prefere c_estab_geo (CNEFE) e cai no ponto da tabela
    quando nao ha endereco.
    """
    faixas = [(int(a), int(b)) for a, b in (faixas_cnae or [])]
    lista_cnaes = sorted({int(c) for c in (cnaes or []) if c is not None})
    centro_lat = int(glat) * float(grid)
    centro_lon = int(glon) * float(grid)
    margem = 0.05
    params = {'grid': float(grid), 'glat': int(glat), 'glon': int(glon),
              'limite': max(1, min(int(limite), 500)),
              'p_lat_min': centro_lat - margem, 'p_lat_max': centro_lat + margem,
              'p_lon_min': centro_lon - margem, 'p_lon_max': centro_lon + margem}
    filtros_p = []
    if situacao is not None:
        params['situacao'] = situacao
        filtros_p.append('p.cd_sit_cadastro = %(situacao)s')
    if matrizes:
        filtros_p.append('p.cd_matriz_filial = 1')
    if uf:
        params['uf'] = str(uf).strip().upper()[:2]
        filtros_p.append('p.uf = %(uf)s')
    partes = []
    for i, (a, b) in enumerate(faixas):
        params[f'a{i}'] = a
        params[f'b{i}'] = b
        partes.append(f'p.cnae_subclasse BETWEEN %(a{i})s AND %(b{i})s')
    if lista_cnaes:
        params['cnaes'] = lista_cnaes
        partes.append('p.cnae_subclasse = ANY(%(cnaes)s)')
    if partes:
        filtros_p.append('(' + ' OR '.join(partes) + ')')
    joins = []
    # dt_ini e capital_social ja' estao materializados em c_mapa_pontos_cnae:
    # filtrar direto na tabela de pontos evita o JOIN por substr() em
    # c_estabelecimentos/c_empresas (que custava dezenas de segundos).
    if capital_min is not None:
        params['capital_min'] = float(capital_min)
        filtros_p.append('p.capital_social >= %(capital_min)s')
    if dt_ini_antes_de is not None:
        params['dt_ini_antes_de'] = dt_ini_antes_de
        filtros_p.append('p.dt_ini <= %(dt_ini_antes_de)s')
    filtros_p.extend(filtros_extras_pontos(extras, params))
    filtros_p.append('p.latitude BETWEEN %(p_lat_min)s AND %(p_lat_max)s '
                     'AND p.longitude BETWEEN %(p_lon_min)s AND %(p_lon_max)s')
    coord = 'COALESCE(g.latitude, p.latitude)'
    lon = 'COALESCE(g.longitude, p.longitude)'
    filtros = [f'round({coord} / %(grid)s)::bigint = %(glat)s',
               f'round({lon} / %(grid)s)::bigint = %(glon)s']
    if origem_lat is not None and origem_lon is not None and raio_busca:
        params.update({'origem_lat': float(origem_lat),
                       'origem_lon': float(origem_lon),
                       'raio_busca': float(raio_busca)})
        filtros.append(
            '6371 * 2 * asin(sqrt('
            'power(sin(radians((COALESCE(g.latitude, p.latitude) - %(origem_lat)s) / 2)), 2)'
            ' + cos(radians(%(origem_lat)s))'
            ' * cos(radians(COALESCE(g.latitude, p.latitude)))'
            ' * power(sin(radians((COALESCE(g.longitude, p.longitude) - %(origem_lon)s) / 2)), 2)'
            ')) <= %(raio_busca)s')
    where_p = ' AND '.join(filtros_p)
    where = ' AND '.join(filtros)
    joins_sql = ' '.join(joins)
    join_geo = ('LEFT JOIN c_estab_geo g '
                'ON g.cnpj_completo = p.cnpj_completo::text')
    cur.execute(f"""
        WITH cand AS MATERIALIZED (
            SELECT p.cnpj_completo,
                   {coord} AS latitude,
                   {lon} AS longitude,
                   g.precisao AS geo_precisao
              FROM c_mapa_pontos_cnae p
              {join_geo}
              {joins_sql}
             WHERE {where_p}
        ), sel AS MATERIALIZED (
            SELECT c.cnpj_completo, c.latitude, c.longitude, c.geo_precisao
              FROM cand c
             WHERE {where.replace(coord, 'c.latitude').replace(lon, 'c.longitude')}
             LIMIT %(limite)s
        )
        SELECT s.cnpj_completo, s.latitude, s.longitude,
               s.geo_precisao,
               e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.nm_fantasia, e.logradouro, e.numero, e.bairro, e.uf,
               e.cep,
               COALESCE(mg.nome, '') AS municipio_nome,
               e.ddd_1 || e.tel_1 AS telefone_1, e.email,
               e.cnae_principal, cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               CASE e.cd_sit_cadastro
                   WHEN 1 THEN 'NULA' WHEN 2 THEN 'ATIVA'
                   WHEN 3 THEN 'SUSPENSA' WHEN 4 THEN 'INAPTA'
                   WHEN 8 THEN 'BAIXADA' END AS situacao_descricao,
               e.dt_ini, 0.0::float8 AS km,
               s.geo_precisao AS precisao_endereco
          FROM sel s
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = substr(s.cnpj_completo, 1, 8)
           AND e.cnpj_ordem = substr(s.cnpj_completo, 9, 4)
           AND e.cnpj_dv = substr(s.cnpj_completo, 13, 2)
          JOIN c_empresas emp ON emp.cnpj_basico = e.cnpj_basico
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
    """, params)
    linhas = list(cur.fetchall())
    if linhas:
        basicos = sorted({l['cnpj_basico'] for l in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['cnpj_completo'] = (linha['cnpj_basico'] + linha['cnpj_ordem']
                                      + linha['cnpj_dv'])
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['geo_precisao'] = linha.get('geo_precisao') or 'exato'
            linha['latitude_endereco'] = None
            linha['longitude_endereco'] = None
            linha['maps_url'] = montar_maps_url(linha)
    return linhas


def buscar_grupos_mapa_filtrado(cur, lat_min, lat_max, lon_min, lon_max,
                                grid, situacao=None, matrizes=False,
                                faixas_cnae=None, cnaes=None, uf=None,
                                origem_lat=None, origem_lon=None,
                                raio_busca=None, dt_ini_antes_de=None,
                                capital_min=None, extras=None, limite=1000,
                                usar_endereco=True):
    """Grupos pre-agregados dos filtros na area visivel do mapa.

    A tabela c_mapa_pontos_cnae guarda o centro do CEP quando o endereco nao
    entra (CEP generico). Para o mapa, prefere-se c_estab_geo (CNEFE) e usa-se
    o ponto da tabela apenas como fallback. A primeira CTE filtra candidatos
    pela bbox da tabela (mais barata) antes do join com c_estab_geo.
    """
    faixas = [(int(a), int(b)) for a, b in (faixas_cnae or [])]
    lista_cnaes = sorted({int(c) for c in (cnaes or []) if c is not None})
    margem = 0.05
    params = {'lat_min': lat_min, 'lat_max': lat_max,
              'lon_min': lon_min, 'lon_max': lon_max,
              'p_lat_min': lat_min - margem, 'p_lat_max': lat_max + margem,
              'p_lon_min': lon_min - margem, 'p_lon_max': lon_max + margem,
              'grid': float(grid), 'limite': max(1, min(int(limite), 3000))}
    filtros_p = []
    if situacao is not None:
        params['situacao'] = situacao
        filtros_p.append('p.cd_sit_cadastro = %(situacao)s')
    if matrizes:
        filtros_p.append('p.cd_matriz_filial = 1')
    if uf:
        params['uf'] = str(uf).strip().upper()[:2]
        # uf fica FORA da varredura do bbox: com filtro de uf o planner
        # escolhia idx_mapa_pontos_uf_geo e varria 1,5 M linhas com heap
        # (117 s na densidade). Aplicamos depois, sobre o resultado barato.
    partes = []
    for i, (a, b) in enumerate(faixas):
        params[f'a{i}'] = a
        params[f'b{i}'] = b
        partes.append(f'p.cnae_subclasse BETWEEN %(a{i})s AND %(b{i})s')
    if lista_cnaes:
        params['cnaes'] = lista_cnaes
        partes.append('p.cnae_subclasse = ANY(%(cnaes)s)')
    if partes:
        filtros_p.append('(' + ' OR '.join(partes) + ')')
    joins = []
    # dt_ini e capital_social ja' estao materializados em c_mapa_pontos_cnae:
    # filtrar direto na tabela de pontos evita o JOIN por substr() em
    # c_estabelecimentos/c_empresas (que custava dezenas de segundos).
    if capital_min is not None:
        params['capital_min'] = float(capital_min)
        filtros_p.append('p.capital_social >= %(capital_min)s')
    if dt_ini_antes_de is not None:
        params['dt_ini_antes_de'] = dt_ini_antes_de
        filtros_p.append('p.dt_ini <= %(dt_ini_antes_de)s')
    filtros_p.extend(filtros_extras_pontos(extras, params))
    filtros_p.append('p.latitude BETWEEN %(p_lat_min)s AND %(p_lat_max)s '
                     'AND p.longitude BETWEEN %(p_lon_min)s AND %(p_lon_max)s')
    if usar_endereco:
        coord_sql = 'COALESCE(g.latitude, p.latitude)'
        lon_sql = 'COALESCE(g.longitude, p.longitude)'
        join_geo = ('LEFT JOIN c_estab_geo g '
                    'ON g.cnpj_completo = p.cnpj_completo::text')
    else:
        # Densidade/heat nao precisa do endereco CNEFE: o centro do CEP basta.
        coord_sql = 'p.latitude'
        lon_sql = 'p.longitude'
        join_geo = ''
    filtros = [f'{coord_sql} BETWEEN %(lat_min)s AND %(lat_max)s '
               f'AND {lon_sql} BETWEEN %(lon_min)s AND %(lon_max)s']
    if uf:
        filtros.append('uf = %(uf)s')
    if origem_lat is not None and origem_lon is not None and raio_busca:
        params.update({'origem_lat': float(origem_lat),
                       'origem_lon': float(origem_lon),
                       'raio_busca': float(raio_busca)})
        filtros.append(
            f'6371 * 2 * asin(sqrt('
            f'power(sin(radians(({coord_sql} - %(origem_lat)s) / 2)), 2)'
            f' + cos(radians(%(origem_lat)s)) * cos(radians({coord_sql}))'
            f' * power(sin(radians(({lon_sql} - %(origem_lon)s) / 2)), 2)'
            f')) <= %(raio_busca)s')
    where_p = ' AND '.join(filtros_p)
    where = ' AND '.join(filtros)
    joins_sql = ' '.join(joins)
    cur.execute(f"""
        WITH cand AS MATERIALIZED (
            SELECT p.cnpj_completo, p.uf AS uf,
                   {coord_sql} AS latitude,
                   {lon_sql} AS longitude
              FROM c_mapa_pontos_cnae p
              LEFT JOIN c_estab_geo g
                ON g.cnpj_completo = p.cnpj_completo::text
              {joins_sql}
             WHERE {where_p}
        )
        , agrupado AS (
            SELECT round(latitude / %(grid)s)::bigint AS glat,
                   round(longitude / %(grid)s)::bigint AS glon,
                   avg(latitude) AS lat, avg(longitude) AS lon,
                   count(*)::bigint AS n
              FROM cand
             WHERE {where.replace(coord_sql, 'latitude').replace(lon_sql, 'longitude')}
             GROUP BY 1, 2
        )
        SELECT glat, glon, lat, lon, n
          FROM agrupado
         -- Amostra espacial deterministica: nao escolhe so as celulas mais
         -- densas (o que amontoava os circulos no centro da cidade).
         ORDER BY md5(glat::text || ':' || glon::text)
         LIMIT %(limite)s
    """, params)
    return [{'lat': float(r['lat']), 'lon': float(r['lon']),
             'glat': int(r['glat']), 'glon': int(r['glon']),
             'n': int(r['n'])} for r in cur.fetchall()]


def buscar_pontos_mapa_cnae_bbox(cur, lat_min, lat_max, lon_min, lon_max,
                                 limite=1500, situacao=None, matrizes=False,
                                 faixas_cnae=None, cnaes=None, uf=None,
                                 origem_lat=None, origem_lon=None,
                                 raio_busca=None, extras=None,
                                 permitir_sem_filtro=False):
    """Pontos filtrados da tabela exata dentro da caixa visivel do mapa.

    Primeiro acha os N CNPJs na tabela de pontos (indice UF/lat/lon) e so
    depois faz o join com nomes/enderecos. Sem essa CTE o join rodava em mais
    de um milhao de linhas e demorava dezenas de segundos.
    """
    faixas = [(int(a), int(b)) for a, b in (faixas_cnae or [])]
    lista_cnaes = sorted({int(c) for c in (cnaes or []) if c is not None})
    if (not faixas and not lista_cnaes and not permitir_sem_filtro
            and not extras):
        raise ValueError('sem filtro seletivo')
    params = {'lat_min': lat_min, 'lat_max': lat_max,
              'lon_min': lon_min, 'lon_max': lon_max,
              'limite': max(1, min(int(limite), 3000))}
    filtros = []
    if situacao is not None:
        params['situacao'] = situacao
        filtros.append('p.cd_sit_cadastro = %(situacao)s')
    if matrizes:
        filtros.append('p.cd_matriz_filial = 1')
    if uf:
        params['uf'] = str(uf).strip().upper()[:2]
        filtros.append('p.uf = %(uf)s')
    partes = []
    for i, (a, b) in enumerate(faixas):
        params[f'a{i}'] = a
        params[f'b{i}'] = b
        partes.append(f'p.cnae_subclasse BETWEEN %(a{i})s AND %(b{i})s')
    if lista_cnaes:
        params['cnaes'] = lista_cnaes
        partes.append('p.cnae_subclasse = ANY(%(cnaes)s)')
    if partes:
        filtros.append('(' + ' OR '.join(partes) + ')')
    filtros.extend(filtros_extras_pontos(extras, params))
    coord = ('p.latitude BETWEEN %(lat_min)s AND %(lat_max)s '
             'AND p.longitude BETWEEN %(lon_min)s AND %(lon_max)s')
    where = ' AND '.join(filtros + [coord])
    cur.execute(f"""
        WITH pontos AS MATERIALIZED (
            SELECT p.cnpj_completo, p.latitude, p.longitude
              FROM c_mapa_pontos_cnae p
             WHERE {where}
             LIMIT %(limite)s
        )
        SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo,
               e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.cd_matriz_filial, e.nm_fantasia, e.logradouro, e.numero,
               e.bairro, e.uf,
               COALESCE(mg.nome, '') AS municipio_nome,
               e.ddd_1 || e.tel_1 AS telefone_1, e.email,
               e.cnae_principal, cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               CASE e.cd_sit_cadastro
                   WHEN 1 THEN 'NULA' WHEN 2 THEN 'ATIVA'
                   WHEN 3 THEN 'SUSPENSA' WHEN 4 THEN 'INAPTA'
                   WHEN 8 THEN 'BAIXADA' END AS situacao_descricao,
               e.dt_ini, p.latitude, p.longitude, 0.0::float8 AS km,
               'exato'::text AS geo_precisao,
               CASE WHEN g.precisao = 'exato' THEN g.latitude END AS latitude_endereco,
               CASE WHEN g.precisao = 'exato' THEN g.longitude END AS longitude_endereco,
               CASE WHEN g.precisao = 'exato' THEN g.precisao END AS precisao_endereco
          FROM pontos p
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = substr(p.cnpj_completo, 1, 8)
           AND e.cnpj_ordem = substr(p.cnpj_completo, 9, 4)
           AND e.cnpj_dv = substr(p.cnpj_completo, 13, 2)
          JOIN c_empresas emp ON emp.cnpj_basico = e.cnpj_basico
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
          LEFT JOIN c_estab_geo g ON g.cnpj_completo = p.cnpj_completo::text
    """, params)
    linhas = list(cur.fetchall())
    if linhas:
        basicos = sorted({l['cnpj_basico'] for l in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            if (linha.get('latitude_endereco') is not None
                    and not coordenada_em_terra(linha['latitude_endereco'],
                                                linha['longitude_endereco'])):
                # CNEFE casou o endereco no mar: volta para a coordenada
                # oficial do CEP (que normalmente esta em terra).
                linha['latitude_endereco'] = None
                linha['longitude_endereco'] = None
                linha['precisao_endereco'] = None
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)
    return linhas


def buscar_pontos_mapa_amostra(cur, latitude, longitude, raio_km,
                                 somente_matrizes=True, situacao=None,
                                 limite=500):
    """Pontos de endereco para o mapa, AMOSTRADOS por area visivel.

    A consulta normal de proximidade devolve os N mais proximos; em Piçarras
    isso concentra os 300 pontos em menos de 1 km ao redor da origem. Para o
    mapa precisamos de pontos espalhados: amostra por hash do CNPJ (barato),
    escolhe um ponto por celula de ~220 m e limita o resultado. Sem essa
    amostragem Penha (6 km) nunca aparecia no zoom inicial.
    """
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km,
              'limite': limite}
    params.update(caixa_geografica(latitude, longitude, raio_km))
    if raio_km > 15:
        params['amostra'] = 32
    elif raio_km > 8:
        params['amostra'] = 16
    elif raio_km > 4:
        params['amostra'] = 8
    elif raio_km > 2:
        params['amostra'] = 4
    else:
        params['amostra'] = 1
    filtros = []
    if somente_matrizes:
        filtros.append('e.cd_matriz_filial = 1')
    if situacao:
        params['situacao'] = situacao
        filtros.append('e.cd_sit_cadastro = %(situacao)s')
    filtro = (' AND ' + ' AND '.join(filtros)) if filtros else ''
    hav_g = ('6371 * 2 * asin(sqrt(power(sin(radians((g.latitude - %(lat)s) / 2)), 2)'
             ' + cos(radians(%(lat)s)) * cos(radians(g.latitude))'
             ' * power(sin(radians((g.longitude - %(lon)s) / 2)), 2)))')
    sql = f"""
        WITH geo AS MATERIALIZED (
            SELECT g.cnpj_completo, g.latitude, g.longitude, g.precisao,
                   {hav_g} AS km,
                   round(g.latitude / 0.002)::int AS cel_lat,
                   round(g.longitude / 0.002)::int AS cel_lon
              FROM c_estab_geo g
             WHERE g.latitude BETWEEN %(lat_min)s AND %(lat_max)s
               AND g.longitude BETWEEN %(lon_min)s AND %(lon_max)s
               AND abs(hashtext(g.cnpj_completo::text)) %% %(amostra)s = 0
               AND {hav_g} <= %(raio)s
        ), pontos AS (
            SELECT DISTINCT ON (g.cel_lat, g.cel_lon)
                   e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
                   g.latitude, g.longitude, g.precisao AS geo_precisao, g.km,
                   e.nm_fantasia, e.logradouro, e.numero, e.bairro, e.uf,
                   mg.nome AS municipio_nome
              FROM geo g
              JOIN c_estabelecimentos e
                ON e.cnpj_basico = substr(g.cnpj_completo, 1, 8)
               AND e.cnpj_ordem = substr(g.cnpj_completo, 9, 4)
               AND e.cnpj_dv = substr(g.cnpj_completo, 13, 2)
              LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
             WHERE TRUE {filtro}
             ORDER BY g.cel_lat, g.cel_lon, g.km
        )
        SELECT * FROM pontos
         ORDER BY md5(cnpj_basico || cnpj_ordem || cnpj_dv)
         LIMIT %(limite)s
    """
    cur.execute('SET statement_timeout = 4000')
    try:
        cur.execute(sql, params)
        linhas = list(cur.fetchall())
    finally:
        try:
            cur.execute('SET statement_timeout = 0')
        except Exception:
            pass
    if linhas:
        basicos = sorted({linha['cnpj_basico'] for linha in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['cnpj_completo'] = (linha['cnpj_basico'] + linha['cnpj_ordem']
                                      + linha['cnpj_dv'])
            linha['maps_url'] = montar_maps_url(linha)
    return linhas



def buscar_detalhes_grupo_endereco(cur, grid, glat, glon,
                                     somente_matrizes=True, situacao=None,
                                     limite=200):
    """Empresas de uma celula exata do agrupamento do mapa."""
    params = {'grid': float(grid), 'glat': int(glat), 'glon': int(glon),
              'limite': limite,
              'lat_min': (int(glat) - 0.5) * float(grid),
              'lat_max': (int(glat) + 0.5) * float(grid),
              'lon_min': (int(glon) - 0.5) * float(grid),
              'lon_max': (int(glon) + 0.5) * float(grid)}
    filtros = ["g.precisao IN ('exato', 'rua')"]
    if somente_matrizes:
        filtros.append('e.cd_matriz_filial = 1')
    if situacao:
        params['situacao'] = situacao
        filtros.append('e.cd_sit_cadastro = %(situacao)s')
    cur.execute(f"""
        SELECT g.cnpj_completo, g.latitude, g.longitude,
               g.precisao AS geo_precisao,
               e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.nm_fantasia, e.logradouro, e.numero, e.bairro, e.uf,
               cc.logradouro AS cep_logradouro,
               COALESCE(cc.generico, false) AS cep_generico,
               COALESCE(mg.nome, '') AS municipio_nome,
               e.ddd_1 || e.tel_1 AS telefone_1, e.email,
               e.cnae_principal, cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               CASE e.cd_sit_cadastro
                   WHEN 1 THEN 'NULA' WHEN 2 THEN 'ATIVA'
                   WHEN 3 THEN 'SUSPENSA' WHEN 4 THEN 'INAPTA'
                   WHEN 8 THEN 'BAIXADA' END AS situacao_descricao,
               e.dt_ini, 0.0::float8 AS km
          FROM c_estab_geo g
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = substr(g.cnpj_completo, 1, 8)
           AND e.cnpj_ordem = substr(g.cnpj_completo, 9, 4)
           AND e.cnpj_dv = substr(g.cnpj_completo, 13, 2)
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
          LEFT JOIN c_ceps cc ON cc.cep = e.cep
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
         WHERE g.latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND g.longitude BETWEEN %(lon_min)s AND %(lon_max)s
           AND round(g.latitude / %(grid)s)::bigint = %(glat)s
           AND round(g.longitude / %(grid)s)::bigint = %(glon)s
           AND {' AND '.join(filtros)}
         ORDER BY e.numero, g.cnpj_completo
         LIMIT %(limite)s
    """, params)
    linhas = list(cur.fetchall())
    if linhas:
        basicos = sorted({l['cnpj_basico'] for l in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['cnpj_completo'] = (linha['cnpj_basico'] + linha['cnpj_ordem']
                                      + linha['cnpj_dv'])
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)
    return linhas


def buscar_grupos_cep_sem_endereco(cur, latitude, longitude, raio_km,
                                      somente_matrizes=True, situacao=None,
                                      limite=300):
    """Empresas sem endereco exato/rua, agrupadas pelo centro do CEP.

    No zoom de rua elas nao entram na camada de pontos (nao ha coordenada
    confiavel); em vez de desaparecerem, viram bolhas de contagem por CEP.
    """
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km,
              'limite': limite,
              **caixa_geografica(latitude, longitude, raio_km)}
    filtros = []
    if somente_matrizes:
        filtros.append('e.cd_matriz_filial = 1')
    if situacao:
        params['situacao'] = situacao
        filtros.append('e.cd_sit_cadastro = %(situacao)s')
    filtro = (' AND ' + ' AND '.join(filtros)) if filtros else ''
    hav = ('6371 * 2 * asin(sqrt(power(sin(radians((c.latitude - %(lat)s) / 2)), 2)'
           ' + cos(radians(%(lat)s)) * cos(radians(c.latitude))'
           ' * power(sin(radians((c.longitude - %(lon)s) / 2)), 2)))')
    cur.execute(f"""
        SELECT c.cep, c.latitude, c.longitude, count(*)::bigint AS n
          FROM c_estabelecimentos e
          JOIN c_ceps c ON c.cep = e.cep
          LEFT JOIN c_estab_geo g
            ON g.cnpj_completo = e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv
         WHERE c.latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND c.longitude BETWEEN %(lon_min)s AND %(lon_max)s
           AND {hav} <= %(raio)s
           AND (g.cnpj_completo IS NULL
                OR g.precisao IS NULL
                OR g.precisao NOT IN ('exato', 'rua'))
           {filtro}
         GROUP BY c.cep, c.latitude, c.longitude
         ORDER BY n DESC
         LIMIT %(limite)s
    """, params)
    return [{'cep': str(r['cep']), 'lat': float(r['latitude']),
             'lon': float(r['longitude']), 'n': int(r['n'])}
            for r in cur.fetchall()]


def buscar_grupos_mapa_endereco(cur, latitude, longitude, raio_km, grid,
                                   somente_matrizes=True, situacao=None,
                                   limite=1000):
    """Agrupa pontos de endereco na grade do zoom, no servidor.

    Devolve so as celulas (contagem e media das coordenadas), nao os milhares
    de estabelecimentos. O cliente desenha os grupos prontos.
    """
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km,
              'grid': float(grid), 'limite': limite,
              **caixa_geografica(latitude, longitude, raio_km)}
    filtros = ['g.precisao IN (\'exato\', \'rua\')']
    if somente_matrizes:
        filtros.append('e.cd_matriz_filial = 1')
    if situacao:
        params['situacao'] = situacao
        filtros.append('e.cd_sit_cadastro = %(situacao)s')
    filtro = ' AND '.join(filtros)
    hav = ('6371 * 2 * asin(sqrt(power(sin(radians((g.latitude - %(lat)s) / 2)), 2)'
           ' + cos(radians(%(lat)s)) * cos(radians(g.latitude))'
           ' * power(sin(radians((g.longitude - %(lon)s) / 2)), 2)))')
    cur.execute(f"""
        SELECT avg(g.latitude) AS lat, avg(g.longitude) AS lon,
               round(g.latitude / %(grid)s)::bigint AS glat,
               round(g.longitude / %(grid)s)::bigint AS glon,
               count(*)::bigint AS n,
               count(*) FILTER (WHERE g.precisao = 'exato')::bigint AS n_exato,
               count(*) FILTER (WHERE g.precisao = 'rua')::bigint AS n_rua
          FROM c_estab_geo g
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = substr(g.cnpj_completo, 1, 8)
           AND e.cnpj_ordem = substr(g.cnpj_completo, 9, 4)
           AND e.cnpj_dv = substr(g.cnpj_completo, 13, 2)
         WHERE g.latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND g.longitude BETWEEN %(lon_min)s AND %(lon_max)s
           AND {hav} <= %(raio)s
           AND {filtro}
         GROUP BY round(g.latitude / %(grid)s)::bigint,
                  round(g.longitude / %(grid)s)::bigint
         ORDER BY n DESC
         LIMIT %(limite)s
    """, params)
    return [{'lat': float(r['lat']), 'lon': float(r['lon']),
             'glat': int(r['glat']), 'glon': int(r['glon']),
             'n': int(r['n']), 'n_exato': int(r['n_exato']),
             'n_rua': int(r['n_rua'])} for r in cur.fetchall()]


def buscar_pontos_mapa_endereco_todos(cur, latitude, longitude, raio_km,
                                     somente_matrizes=True, situacao=None,
                                     limite=1500):
    """Todos os pontos de endereco dentro da vista (sem amostragem).

    Usado no zoom de rua (a partir de ~300 m): os CNPJs com precisao exata
    ou de rua nao podem aparecer/desaparecer conforme o hash da amostra.
    """
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km,
              'limite': limite, **caixa_geografica(latitude, longitude, raio_km)}
    filtros = []
    if somente_matrizes:
        filtros.append('e.cd_matriz_filial = 1')
    if situacao:
        params['situacao'] = situacao
        filtros.append('e.cd_sit_cadastro = %(situacao)s')
    filtro = (' AND ' + ' AND '.join(filtros)) if filtros else ''
    hav = ('6371 * 2 * asin(sqrt(power(sin(radians((g.latitude - %(lat)s) / 2)), 2)'
           ' + cos(radians(%(lat)s)) * cos(radians(g.latitude))'
           ' * power(sin(radians((g.longitude - %(lon)s) / 2)), 2)))')
    cur.execute(f"""
        SELECT g.cnpj_completo, g.latitude, g.longitude,
               g.precisao AS geo_precisao, {hav} AS km,
               e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.nm_fantasia, e.logradouro, e.numero, e.bairro, e.uf,
               e.ddd_1 || e.tel_1 AS telefone_1, e.email,
               e.cnae_principal, cn.nm_cnae AS atividade_principal,
               e.cd_sit_cadastro,
               COALESCE(mg.nome, '') AS municipio_nome,
               e.dt_ini
          FROM c_estab_geo g
          JOIN c_estabelecimentos e
            ON e.cnpj_basico = substr(g.cnpj_completo, 1, 8)
           AND e.cnpj_ordem = substr(g.cnpj_completo, 9, 4)
           AND e.cnpj_dv = substr(g.cnpj_completo, 13, 2)
          LEFT JOIN c_cnaes cn ON cn.cnae = e.cnae_principal
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
         WHERE g.latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND g.longitude BETWEEN %(lon_min)s AND %(lon_max)s
           AND {hav} <= %(raio)s {filtro}
         ORDER BY md5(g.cnpj_completo::text)
         LIMIT %(limite)s
    """, params)
    linhas = list(cur.fetchall())
    if linhas:
        basicos = sorted({l['cnpj_basico'] for l in linhas})
        cur.execute('SELECT cnpj_basico, razao_social FROM c_empresas '
                    'WHERE cnpj_basico = ANY(%s)', [basicos])
        razoes = {r['cnpj_basico']: r['razao_social'] for r in cur.fetchall()}
        for linha in linhas:
            linha['razao_social'] = razoes.get(linha['cnpj_basico'])
            linha['maps_url'] = montar_maps_url(linha)
    return linhas


def buscar_pontos_mapa_amostra_cep(cur, latitude, longitude, raio_km,
                                    somente_matrizes=True, situacao=None,
                                    limite=500):
    """Fallback do mapa: pontos por CEP espalhados pela area visivel.

    Cidades muito densas estouram a amostragem de enderecos (c_estab_geo).
    Aqui lemos os CEPs da caixa (poucos milhares), escolhemos no Python um
    CEP por celula de ~550 m e buscamos um estabelecimento por CEP. E' barato
    e espalha os pontos por toda a cidade, sem pegar so os mais proximos.
    """
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km}
    params.update(caixa_geografica(latitude, longitude, raio_km))
    cur.execute("""
        SELECT cep, latitude, longitude
          FROM c_ceps
         WHERE latitude BETWEEN %(lat_min)s AND %(lat_max)s
           AND longitude BETWEEN %(lon_min)s AND %(lon_max)s
    """, params)
    candidatos = list(cur.fetchall())

    def distancia(lat, lon):
        from math import radians, sin, cos, asin, sqrt
        dlat = radians(float(lat) - latitude)
        dlon = radians(float(lon) - longitude)
        a = (sin(dlat / 2) ** 2
             + cos(radians(latitude)) * cos(radians(float(lat)))
             * sin(dlon / 2) ** 2)
        return 6371 * 2 * asin(sqrt(a))

    # Uma celula de ~550 m; se houver mais celulas que o limite, distribui.
    celulas = {}
    for c in candidatos:
        lat = float(c['latitude']); lon = float(c['longitude'])
        d = distancia(lat, lon)
        if d > raio_km:
            continue
        chave = (round(lat / 0.005), round(lon / 0.005))
        if chave not in celulas or d < celulas[chave][0]:
            celulas[chave] = (d, c['cep'], lat, lon)
    escolhidos = list(celulas.values())
    if len(escolhidos) > limite:
        passo = len(escolhidos) / float(limite)
        escolhidos = [escolhidos[int(i * passo)] for i in range(limite)]

    if not escolhidos:
        return []
    coords = {c[1]: (c[2], c[3], c[0]) for c in escolhidos}
    ceps = sorted(coords)
    filtros = []
    if somente_matrizes:
        filtros.append('e.cd_matriz_filial = 1')
    if situacao:
        params['situacao'] = situacao
        filtros.append('e.cd_sit_cadastro = %(situacao)s')
    filtro = (' AND ' + ' AND '.join(filtros)) if filtros else ''
    params['ceps'] = ceps
    cur.execute(f"""
        SELECT e.cep, e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv,
               e.nm_fantasia, emp.razao_social,
               e.logradouro, e.numero, e.bairro, e.uf,
               mg.nome AS municipio_nome
          FROM unnest(%(ceps)s::text[]) AS c(cep)
          JOIN LATERAL (
              SELECT e.*
                FROM c_estabelecimentos e
               WHERE e.cep = c.cep {filtro}
               ORDER BY e.cnpj_basico, e.cnpj_ordem, e.cnpj_dv
               LIMIT 1
          ) e ON TRUE
          JOIN c_empresas emp ON emp.cnpj_basico = e.cnpj_basico
          LEFT JOIN c_municipios_geo mg ON mg.cd_municipio = e.municipio
    """, params)
    linhas = []
    for r in cur.fetchall():
        cep = r['cep']
        if cep not in coords:
            continue
        lat, lon, km = coords[cep]
        item = dict(r)
        item.update({
            'latitude': lat, 'longitude': lon, 'km': km,
            'geo_precisao': 'cep',
            'cnpj_completo': (r['cnpj_basico'] + r['cnpj_ordem'] + r['cnpj_dv']),
        })
        item['maps_url'] = montar_maps_url(item)
        linhas.append(item)
    return linhas


# Densidade do raio (mapa da /proximidade/)
# ---------------------------------------------------------------------------
# Mesma varredura da busca (bbox em c_ceps + haversine), mas agrupada em grade
# e somando a contagem por CEP (c_ceps_estab / c_ceps_estab_sit). Nao usa
# c_estabelecimentos: o mapa mostra concentracao, nao linha a linha, e o
# agregado por CEP e o que mantem o custo igual ao da propria busca.
# floor() em vez de round(): com parametro float o Postgres usa divisao em
# double precision, e round(double, int) nao existe (so round(numeric, int)).
SQL_DENSIDADE = """
    SELECT floor(c.latitude / %(grao)s) * %(grao)s AS lat,
           floor(c.longitude / %(grao)s) * %(grao)s AS lon,
           sum(ce.{coluna})::bigint AS n
      FROM c_ceps c
      JOIN {tabela} ce ON ce.cep = c.cep
     WHERE c.latitude BETWEEN %(lat_min)s AND %(lat_max)s
       AND c.longitude BETWEEN %(lon_min)s AND %(lon_max)s
       AND 6371 * acos(least(1.0,
              cos(radians(%(lat)s)) * cos(radians(c.latitude)) *
              cos(radians(c.longitude) - radians(%(lon)s)) +
              sin(radians(%(lat)s)) * sin(radians(c.latitude))
           )) <= %(raio)s
       {filtro_situacao}
     GROUP BY 1, 2
     ORDER BY n DESC
"""


def buscar_celulas_mapa(cur, latitude, longitude, raio_km, zoom,
                         somente_matrizes=True, situacao=None):
    """Celulas agregadas para o mapa por nivel de detalhe.

    Usa as contagens prontas por CEP (c_ceps_estab / c_ceps_estab_sit) e
    agrupa os CEPs numa grade que fica mais fina conforme o zoom. Devolve
    {'grao','celulas','limite','total_empresas'} ou None se faltar a tabela.
    """
    if situacao:
        if not tem_tabela_total(cur, 'c_ceps_estab_sit'):
            return None
        tabela = 'c_ceps_estab_sit'
        filtro_situacao = 'AND ce.cd_sit_cadastro = %(situacao)s'
    else:
        if not tem_tabela_total(cur, 'c_ceps_estab'):
            return None
        tabela = 'c_ceps_estab'
        filtro_situacao = ''
    coluna = 'n_matrizes' if somente_matrizes else 'n_total'
    if zoom <= 9:
        grao, limite = 0.1, 300
    elif zoom <= 11:
        grao, limite = 0.05, 400
    elif zoom <= 12:
        grao, limite = 0.02, 500
    else:
        grao, limite = 0.01, 500
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km,
              'grao': grao, 'limite': limite}
    params.update(caixa_geografica(latitude, longitude, raio_km))
    if situacao:
        params['situacao'] = situacao
    sql = f"""
        WITH celulas AS MATERIALIZED (
            SELECT round(c.latitude / %(grao)s)::int AS clat,
                   round(c.longitude / %(grao)s)::int AS clon,
                   sum(coalesce(ce.{coluna}, 0))::bigint AS n
              FROM c_ceps c
              JOIN {tabela} ce ON ce.cep = c.cep {filtro_situacao}
             WHERE c.latitude BETWEEN %(lat_min)s AND %(lat_max)s
               AND c.longitude BETWEEN %(lon_min)s AND %(lon_max)s
             GROUP BY 1, 2
            HAVING sum(coalesce(ce.{coluna}, 0)) > 0
        )
        SELECT (clat + 0.5) * %(grao)s AS lat,
               (clon + 0.5) * %(grao)s AS lon,
               n
          FROM celulas
         ORDER BY n DESC
         LIMIT %(limite)s
    """
    cur.execute('SET statement_timeout = 8000')
    try:
        cur.execute(sql, params)
        linhas = list(cur.fetchall())
    finally:
        try:
            cur.execute('SET statement_timeout = 0')
        except Exception:
            pass
    celulas = [[round(float(r['lat']), 5), round(float(r['lon']), 5),
                int(r['n'])] for r in linhas if r['n']]
    return {'grao': grao, 'celulas': celulas, 'limite': limite,
            'total_empresas': sum(c[2] for c in celulas)}


def buscar_densidade(cur, latitude, longitude, raio_km, somente_matrizes,
                     situacao=None):
    """
    Celulas da grade com a contagem de empresas no raio, para o mapa.

    Devolve {'grao', 'celulas', 'truncado'} - celulas = [[lat, lon, n], ...],
    lat/lon arredondados em 5 casas (o suficiente para o marcador). None quando
    falta a tabela agregada correspondente (mesma degradacao do total: sem
    c_ceps_estab nao ha contagem pronta e o COUNT no raio custa 5-15 s).

    A grade comeca em 0.005 grau (~550 m) e engrossa se passar de
    MAX_CELULAS_DENSIDADE: o payload do mapa fica pequeno e as areas mais
    densas continuam visiveis. `truncado` avisa a tela quando nem o grao mais
    grosso coube (ficam so as celulas mais densas).
    """
    if situacao:
        if not tem_tabela_total(cur, 'c_ceps_estab_sit'):
            return None
        tabela = 'c_ceps_estab_sit'
        filtro_situacao = 'AND ce.cd_sit_cadastro = %(situacao)s'
    else:
        if not tem_tabela_total(cur, 'c_ceps_estab'):
            return None
        tabela = 'c_ceps_estab'
        filtro_situacao = ''

    coluna = 'n_matrizes' if somente_matrizes else 'n_total'
    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km}
    params.update(caixa_geografica(latitude, longitude, raio_km))
    if situacao:
        params['situacao'] = situacao
    sql = SQL_DENSIDADE.format(tabela=tabela, coluna=coluna,
                               filtro_situacao=filtro_situacao)

    cur.execute("SET LOCAL statement_timeout = 15000")
    celulas = []
    grao = GRADES_DENSIDADE[0]
    for grao in GRADES_DENSIDADE:
        cur.execute(sql, {**params, 'grao': grao})
        celulas = [
            [round(float(linha['lat']), 5), round(float(linha['lon']), 5),
             int(linha['n'])]
            for linha in cur.fetchall() if linha['n']
        ]
        if len(celulas) <= MAX_CELULAS_DENSIDADE:
            break

    truncado = len(celulas) > MAX_CELULAS_DENSIDADE
    if truncado:
        celulas = celulas[:MAX_CELULAS_DENSIDADE]
    return {'grao': grao, 'celulas': celulas, 'truncado': truncado}


def cursor_para_pagina(cur, latitude, longitude, raio_km, somente_matrizes,
                       numero, situacao=None, limite=LIMITE_PAGINA):
    """
    Cursor keyset da linha anterior a primeira da pagina `numero`.

    Existe porque a paginacao e keyset (nao ha como pular N paginas com
    OFFSET barato dentro do raio). Devolve:
      None                  -> pagina 1 (comeco da lista, sem cursor);
      PAGINA_ALEM_DO_FIM    -> a posicao pedida passa do fim do raio;
      PAGINA_SEM_TABELA     -> falta a tabela agregada (sem ela nao ha posicao);
      (km, cnpj_completo)   -> cursor para buscar_proximos(depois=...).

    situacao = codigo cd_sit_cadastro (2 ativa, ...) ou None para todas, igual
    a buscar_proximos - e a mesma tabela agregada que da o total, entao o salto
    sempre cai dentro do "de X paginas" que a tela mostra.
    """
    if numero <= 1:
        return None

    coluna = 'n_matrizes' if somente_matrizes else 'n_total'
    tabela = 'c_ceps_estab_sit' if situacao else 'c_ceps_estab'
    if not tem_tabela_total(cur, tabela):
        return PAGINA_SEM_TABELA

    # Linha (0-based) imediatamente antes da primeira da pagina pedida.
    alvo = (numero - 1) * limite - 1
    if alvo < 0:
        return None

    params = {'lat': latitude, 'lon': longitude, 'raio': raio_km, 'alvo': alvo}
    params.update(caixa_geografica(latitude, longitude, raio_km))
    filtro_situacao = ''
    if situacao:
        filtro_situacao = 'AND ce.cd_sit_cadastro = %(situacao)s'
        params['situacao'] = situacao

    cur.execute("SET LOCAL statement_timeout = 15000")
    cur.execute(SQL_CEP_DO_INDICE.format(
        tabela=tabela, coluna=coluna, filtro_situacao=filtro_situacao), params)
    linha = cur.fetchone()
    if not linha:
        return PAGINA_ALEM_DO_FIM

    resto = alvo - int(linha['antes'])
    params_cnpj = {'cep': linha['cep'], 'resto': resto}
    filtro_situacao = ''
    if situacao:
        filtro_situacao = 'AND cd_sit_cadastro = %(situacao)s'
        params_cnpj['situacao'] = situacao

    cur.execute(SQL_CNPJ_NA_POSICAO.format(
        filtro_matriz='AND cd_matriz_filial = 1' if somente_matrizes else '',
        filtro_situacao=filtro_situacao), params_cnpj)
    posicao = cur.fetchone()
    if not posicao:
        return PAGINA_ALEM_DO_FIM

    return (float(linha['km']), posicao['cnpj_completo'])


def km_para_texto(km):
    """
    km -> texto de querystring/token que volta identico no float().

    `repr(float)` faz round-trip exato. Nao use f'{km:.6f}': arredondar o km
    quebra o keyset quando varias linhas empatam no mesmo km (o km e do CEP, e
    um CEP concentra milhares de empresas). Arredondando para cima o cursor
    salta o resto do grupo e perde linhas; para baixo ele fica antes do grupo e
    a mesma pagina se repete para sempre.
    """
    return repr(float(km))


def token_cursor(depois):
    """Cursor keyset -> token do historico ('-' quando a pagina e a primeira)."""
    if not depois:
        return '-'
    return f'{km_para_texto(depois[0])}|{depois[1]}'


def cursor_do_token(token):
    """Token do historico -> cursor keyset (None = comeco)."""
    if not token or token == '-':
        return None
    km, _, cnpj = token.partition('|')
    try:
        return (float(km), cnpj)
    except (TypeError, ValueError):
        return None


def hist_de_texto(texto):
    """Querystring 'hist' -> lista de tokens (limita o tamanho da URL)."""
    tokens = [t for t in (texto or '').split(';') if t]
    return tokens[-HIST_MAXIMO:]


def hist_para_texto(hist):
    return ';'.join(hist)
