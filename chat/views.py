# cnpj_interface/chat/views.py
"""
Views do chat IA.

- chat_view:           pagina HTML do chat
- chat_api_view:       endpoint AJAX do pipeline (pergunta -> SQL -> resultado)
- chat_historico_view: lista as conversas do usuario
- chat_conversa_view:  abre uma conversa especifica
- chat_nova_view:      comeca uma conversa nova
- chat_limpar_view:    (legado) limpa a sessao

Persistencia:
- Conversa / Mensagem ficam no banco 'default' (django_internal)
- A sessao Django guarda apenas o id da conversa atual

Sem acentos no codigo. Comentarios em PT-BR sem acento.
"""

import json
import re
import logging

from django.contrib.auth import get_user_model
from django.http import JsonResponse, Http404
from django.shortcuts import render, get_object_or_404, redirect
from django.views.decorators.http import require_POST


from .services.sql_generator import gerar_sql
from .services.sql_executor import contar_linhas, executar_sql
from .services.planner import parece_proximidade, planejar
from .services.proximidade_service import consultar_proximidade
from .services.resposta_natural import (
    LIMITE_LINHAS,
    gerar_texto_resposta,
    extrair_cidade_semi_join,
)
#from chat.models import Conversa, Mensagem
from . import repo
from .models import LogAcesso
from .signals import _pegar_ip
import time as _time_health
import logging as _logging_health

logger_health = _logging_health.getLogger(__name__)
logger = logging.getLogger(__name__)



# Chave da sessao que guarda o id da conversa atual
SESSION_CONVERSA_ID = 'chat_conversa_id'

# Quantas mensagens (turnos) enviar como contexto pro LLM
MAX_CONTEXTO = 10
# Prefixo dos usuarios tecnicos que representam visitantes anonimos.
# Eles nao tem senha, nao logam e existem so para a conversa ter dono
# (a FK de Conversa.usuario). O contador de uso continua vendo o visitante
# anonimo pelo cookie, nao este usuario tecnico.
PREFIXO_VISITANTE = 'visitante_'


def _usuario_chat(request):
    """Dono tecnico da conversa: o usuario logado ou um visitante da sessao."""
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        return user
    if not request.session.session_key:
        request.session.save()
    username = PREFIXO_VISITANTE + request.session.session_key[:40]
    Usuario = get_user_model()
    visitante, criado = Usuario.objects.get_or_create(
        username=username, defaults={'is_active': False})
    if criado:
        visitante.set_unusable_password()
        visitante.save(update_fields=['password'])
    return visitante


def _conversa_atual(request, usuario=None):
    """Retorna a Conversa atual do usuario/visitante (ou None)."""
    if usuario is None:
        usuario = _usuario_chat(request)
    cid = request.session.get(SESSION_CONVERSA_ID)
    if not cid:
        return None

    conversa = repo.buscar_conversa(cid, user=usuario)
    if conversa is None:
        # Conversa foi apagada (ou pertence a outro user)
        request.session.pop(SESSION_CONVERSA_ID, None)
    return conversa


def _conversa_id(conversa):
    """Extrai o id da conversa (str), independente do backend."""
    if conversa is None:
        return None
    if isinstance(conversa, dict):
        # Mongo: dict com '_id'
        return str(conversa['_id'])
    # Postgres: instancia de Conversa com 'pk'
    return str(conversa.pk)


def _conversa_titulo(conversa):
    """Extrai o titulo da conversa, independente do backend."""
    if conversa is None:
        return ''
    if isinstance(conversa, dict):
        return conversa.get('titulo', '')
    return conversa.titulo


def _historico_para_llm(conversa, limite=MAX_CONTEXTO):
    """
    Le as ultimas N mensagens da conversa no formato do LLM:
        [{'role': 'user', 'content': '...'}, {'role': 'assistant', 'content': '...'}]
    """
    if conversa is None:
        return []

    cid = _conversa_id(conversa)
    if cid is None:
        return []

    # Pega as ultimas (limite) mensagens (ja em ordem cronologica)
    mensagens = repo.ultimas_mensagens(cid, limite=limite * 2)

    historico = []
    for m in mensagens:
        # 'm' pode ser instancia (Postgres) ou dict (Mongo)
        if isinstance(m, dict):
            papel = m.get('papel')
            conteudo = m.get('conteudo', '')
            sql = m.get('sql', '')
        else:
            papel = m.papel
            conteudo = m.conteudo
            sql = m.sql or ''

        if papel == 'user':
            historico.append({'role': 'user', 'content': conteudo})
        elif papel == 'assistant':
            # Assistente: o conteudo e' o SQL gerado
            historico.append({'role': 'assistant', 'content': sql or conteudo})
    return historico


def _contexto_geo_da_conversa(conversa):
    """
    Ultima origem geografica usada na conversa (para "deste endereco").

    Le o campo `plano` da mensagem do assistente (Postgres: JSONField;
    Mongo: dict). Devolve {'latitude','longitude','rotulo','texto'} ou None.
    """
    if conversa is None:
        return None
    cid = _conversa_id(conversa)
    if cid is None:
        return None
    try:
        mensagens = repo.ultimas_mensagens(cid, limite=20)
    except Exception:
        logger.exception('Falha ao ler mensagens para o contexto geo')
        return None

    for mensagem in reversed(list(mensagens or [])):
        if isinstance(mensagem, dict):
            plano = mensagem.get('plano')
        else:
            plano = getattr(mensagem, 'plano', None)
        if not isinstance(plano, dict):
            continue
        origem = plano.get('origem')
        if not isinstance(origem, dict):
            continue
        if origem.get('latitude') is None or origem.get('longitude') is None:
            continue
        return {
            'latitude': origem.get('latitude'),
            'longitude': origem.get('longitude'),
            'rotulo': origem.get('rotulo') or origem.get('texto') or '',
            'texto': origem.get('texto') or '',
        }
    return None


def _enriquecer_datas(colunas, rows, capital_min=None):
    """Acrescenta dt_ini/dt_sit_cadastro (e capital) para as linhas de listagem.

    A tabela do chat mostra data de ativacao e data da situacao cadastral
    (com o tempo AA MM calculado no cliente). O SQL gerado pelo LLM nem
    sempre seleciona essas duas colunas; para nao depender do prompt, busca
    as datas pelo CNPJ completo das linhas retornadas. Uma unica consulta
    auxiliar pequena, sem contar pesquisa.
    """
    colunas = list(colunas or [])
    rows = [dict(r) for r in (rows or [])]
    if not rows or 'cnpj_completo' not in colunas:
        return colunas, rows

    alvos = {}
    for row in rows:
        digitos = re.sub(r'\D', '', str(row.get('cnpj_completo') or ''))
        if len(digitos) == 14:
            alvos[digitos] = (digitos[:8], digitos[8:12], digitos[12:])
    if not alvos:
        return colunas, rows

    conn = None
    dados = {}
    try:
        from core.views import get_postgres_connection
        conn = get_postgres_connection()
        with conn.cursor() as cur:
            valores = ', '.join(['(%s, %s, %s)'] * len(alvos))
            params = []
            for chave in alvos.values():
                params.extend(chave)
            cur.execute(
                "SELECT e.cnpj_basico || e.cnpj_ordem || e.cnpj_dv AS cnpj_completo, "
                "       e.dt_ini, e.dt_sit_cadastro, emp.capital_social "
                "  FROM c_estabelecimentos e "
                "  JOIN (VALUES " + valores + ") v(cnpj_basico, cnpj_ordem, cnpj_dv) "
                "    ON e.cnpj_basico = v.cnpj_basico "
                "   AND e.cnpj_ordem = v.cnpj_ordem "
                "   AND e.cnpj_dv = v.cnpj_dv "
                "  LEFT JOIN c_empresas emp ON emp.cnpj_basico = e.cnpj_basico",
                params)
            for r in cur.fetchall():
                dados[r[0]] = {'dt_ini': r[1], 'dt_sit_cadastro': r[2],
                               'capital_social': r[3]}
    except Exception:
        logger.exception('Falha ao enriquecer datas do resultado do chat')
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    if not dados:
        return colunas, rows
    extras_colunas = ['dt_ini', 'dt_sit_cadastro']
    if capital_min is not None:
        extras_colunas.append('capital_social')
    for coluna in extras_colunas:
        if coluna not in colunas:
            colunas.append(coluna)
    for row in rows:
        digitos = re.sub(r'\D', '', str(row.get('cnpj_completo') or ''))
        dados_linha = dados.get(digitos)
        if not dados_linha:
            continue
        for nome in extras_colunas:
            row[nome] = dados_linha[nome]
    return colunas, rows


def _resposta_proximidade(cid, pergunta, consulta):
    """Salva as mensagens e devolve o JSON da consulta de proximidade."""
    if consulta.get('ok'):
        consulta['colunas'], consulta['rows'] = _enriquecer_datas(
            consulta.get('colunas'), consulta.get('rows'),
            capital_min=(consulta.get('filtros') or {}).get('capital_min'))
        repo.adicionar_mensagem(cid, 'user', pergunta)
        repo.adicionar_mensagem(
            cid,
            'assistant',
            consulta['resumo'],
            resposta_texto=consulta['resumo'],
            plano=consulta.get('plano'),
            colunas=consulta.get('colunas'),
            rows=consulta.get('rows'),
            total_linhas=consulta.get('total'),
            truncado=consulta.get('tem_mais'),
            tempo_ms=consulta.get('tempo_ms'),
        )
        return JsonResponse({
            'ok': True,
            'tipo': 'proximidade',
            'etapa': 'ok',
            'sql': '',
            'resposta_texto': consulta['resumo'],
            'colunas': consulta.get('colunas') or [],
            'rows': consulta.get('rows') or [],
            'total_linhas': consulta.get('total') or 0,
            'truncado': bool(consulta.get('tem_mais')),
            'tempo_ms': consulta.get('tempo_ms') or 0,
            'erro': None,
            'link_proximidade': consulta.get('link') or '',
            'origem': consulta.get('origem') or {},
            'raio_km': consulta.get('raio_km'),
            'filtros_resumo': consulta.get('filtros_resumo') or '',
            'plano': consulta.get('plano') or {},
        })

    # Esclarecimento (falta origem/atividade) ou erro de execucao: vira uma
    # mensagem normal do assistente, sem tabela.
    texto = consulta.get('erro') or 'Nao consegui fazer a consulta de proximidade.'
    repo.adicionar_mensagem(cid, 'user', pergunta)
    repo.adicionar_mensagem(cid, 'assistant', texto, resposta_texto=texto)
    esclarecimento = consulta.get('etapa') == 'esclarecimento'
    return JsonResponse({
        'ok': esclarecimento,
        'tipo': 'proximidade',
        'etapa': consulta.get('etapa') or 'execucao',
        'sql': '',
        'resposta_texto': texto,
        'colunas': [],
        'rows': [],
        'total_linhas': 0,
        'truncado': False,
        'tempo_ms': 0,
        'erro': None if esclarecimento else texto,
    })


def chat_view(request):
    """Renderiza a pagina do chat (com a conversa atual ou nova)."""
    usuario = _usuario_chat(request)
    # Limpa conversas vazias antigas deste usuario (housekeeping leve)
    cid_atual = request.session.get(SESSION_CONVERSA_ID)
    for c in repo.listar_conversas_vazias(user=usuario):
        if c['id'] != cid_atual:
            repo.deletar_conversa(c['id'], user=usuario)

    conversa = _conversa_atual(request, usuario)

    # Se nao tem conversa valida, tenta reusar a mais recente que
    # tenha mensagens. So cria uma nova vazia se nao existir nenhuma
    # com conteudo. Isso evita que o usuario "perca" a conversa atual
    # quando a sessao expira ou o cid aponta pra uma conversa que
    # foi apagada.
    if conversa is None:
        conversas_com_msg = [
            c for c in repo.listar_conversas(user=usuario)
            if c['total_mensagens'] > 0
        ]
        if conversas_com_msg:
            cid_reuso = conversas_com_msg[0]['id']
            request.session[SESSION_CONVERSA_ID] = cid_reuso
            conversa = repo.buscar_conversa(cid_reuso, user=usuario)

        # Fallback: nenhuma conversa com mensagens, cria nova
        if conversa is None:
            novo_id = repo.criar_conversa(user=usuario)
            request.session[SESSION_CONVERSA_ID] = novo_id
            conversa = repo.buscar_conversa(novo_id, user=usuario)

    # Lista de todas as conversas do usuario (pra sidebar)
    conversas = repo.listar_conversas(user=usuario)

    # Mensagens da conversa atual, serializadas pro JS
    cid = _conversa_id(conversa)
    # Layout amplo e' FIXO. ?layout=padrao existe apenas como backup manual
    # (sem link na tela): serve se a gaveta der problema em algum navegador.
    layout_padrao = request.GET.get('layout') == 'padrao'

    mensagens = repo.mensagens_da_conversa(cid) if cid else []

    # Quantidade de linhas da ultima resposta com lista (rotulo do botao de export)
    ultima_lista_linhas = None
    for msg in reversed(list(mensagens)):
        if isinstance(msg, dict):
            tem_sql = bool(msg.get('sql'))
            tem_plano = bool(msg.get('plano'))
            valor = msg.get('total_linhas')
        else:
            tem_sql = bool(getattr(msg, 'sql', ''))
            tem_plano = bool(getattr(msg, 'plano', None))
            valor = getattr(msg, 'total_linhas', None)
        if tem_sql or tem_plano:
            ultima_lista_linhas = valor
            break

    def _serializar_msg(m):
        """Converte uma mensagem (dict do Mongo ou obj do Postgres) em dict."""
        if isinstance(m, dict):
            d = {
                'papel': m.get('papel', ''),
                'conteudo': m.get('conteudo', ''),
            }
            for chave in ('sql', 'resposta_texto', 'colunas', 'rows',
                          'total_linhas', 'truncado', 'tempo_ms', 'erro',
                          'plano'):
                if chave in m and m[chave] is not None:
                    d[chave] = m[chave]
            return d
        else:
            # Instancia do model Postgres
            d = {
                'papel': m.papel,
                'conteudo': m.conteudo,
            }
            if m.sql:
                d['sql'] = m.sql
            if m.resposta_texto:
                d['resposta_texto'] = m.resposta_texto
            if getattr(m, 'colunas', None):
                d['colunas'] = m.colunas
            if getattr(m, 'rows', None):
                d['rows'] = m.rows
            if m.total_linhas is not None:
                d['total_linhas'] = m.total_linhas
            if getattr(m, 'truncado', None) is not None:
                d['truncado'] = m.truncado
            if m.tempo_ms is not None:
                d['tempo_ms'] = m.tempo_ms
            if getattr(m, 'erro', ''):
                d['erro'] = m.erro
            if getattr(m, 'plano', None):
                d['plano'] = m.plano
            return d

    from exportacao.servicos import configuracao, uso_atual
    cfg_chat = configuracao()

    mensagens_json = [_serializar_msg(m) for m in mensagens]

    return render(request, 'chat/chat.html', {
        'conversa': conversa,
        'conversa_id_atual': _conversa_id(conversa),
        'conversas': conversas,
        'mensagens_json': json.dumps(mensagens_json, default=str),
        'ultima_lista_linhas': ultima_lista_linhas,
        'chat_uso': uso_atual(request, 'chat'),
        'chat_dicas': {
            'titulo': cfg_chat.chat_dicas_titulo or 'Dicas',
            'texto': cfg_chat.chat_dicas_texto or '',
        },
        # Layout amplo e' fixo desde 23/11; ?layout=padrao e' backup manual.
        'layout_padrao': layout_padrao,
        # Quantas linhas do resultado o resposta_natural manda pro prompt.
        # Vai pro template pra nota de RAG mostrar numeros reais, sem
        # duplicar o 20 no HTML/JS.
        'linhas_no_prompt': LIMITE_LINHAS,
    })


@require_POST
def chat_api_view(request):
    """
    Recebe {'pergunta': str}, gera SQL, executa e salva o par
    (Mensagem user + Mensagem assistant) na conversa atual.

    Se nao houver conversa na sessao, cria uma.
    """
    # --- parse do body ---
    try:
        body = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(
            {'ok': False, 'erro': 'JSON invalido no corpo da requisicao.'},
            status=400,
        )

    from exportacao.servicos import registrar_uso
    estado_uso = registrar_uso(request, 'chat')
    if not estado_uso['permitido']:
        return JsonResponse({
            'ok': False,
            'erro': (f'Você usou {estado_uso["usados"]} de {estado_uso["limite"]} '
                     'consultas de chat hoje. Crie uma conta gratuita ou compre '
                     'créditos para continuar.'),
        }, status=429)

    usuario = _usuario_chat(request)

    pergunta = (body.get('pergunta') or '').strip()
    if not pergunta:
        return JsonResponse(
            {'ok': False, 'erro': 'Pergunta vazia.'},
            status=400,
        )

    # Guarda de tamanho: pergunta gigante custa 20-30 s de LLM/SQL e nao
    # melhora a resposta. 500 caracteres e' o teto do campo de exportacao.
    if len(pergunta) > 500:
        return JsonResponse({
            'ok': False,
            'erro': ('Pergunta muito longa (limite de 500 caracteres). '
                     'Resuma os filtros e tente de novo.'),
        }, status=400)

    # --- log de acesso (pergunta no chat) ---
    try:
        LogAcesso.objects.create(
            usuario=request.user if request.user.is_authenticated else None,
            tipo=LogAcesso.TIPO_CHAT_PERGUNTA,
            ip=_pegar_ip(request),
            user_agent=(request.META.get('HTTP_USER_AGENT', '') or '')[:300],
            detalhe=pergunta[:500],
        )
    except Exception:
        logger.exception('Falha ao registrar log de pergunta')

    # --- conversa atual (ou cria) ---
    conversa = _conversa_atual(request, usuario)
    if conversa is None:
        novo_id = repo.criar_conversa(user=usuario)
        request.session[SESSION_CONVERSA_ID] = novo_id
        conversa = repo.buscar_conversa(novo_id, user=usuario)

    cid = _conversa_id(conversa)

    # Se for a primeira pergunta, define o titulo
    if not _conversa_titulo(conversa):
        repo.atualizar_titulo(cid, pergunta[:200])

    # --- historico para o LLM ---
    historico = _historico_para_llm(conversa)

    # --- 0) rota de proximidade (ferramenta deterministica) ---
    # A heuristica existe para nao pagar uma chamada de LLM em toda pergunta.
    # Se o planner disser que nao e' geo (ou falhar), cai no pipeline SQL.
    contexto_geo = _contexto_geo_da_conversa(conversa)
    if parece_proximidade(pergunta):
        resultado_plano = planejar(
            pergunta, historico=historico, contexto_geo=contexto_geo)
        if (resultado_plano.get('ok')
                and resultado_plano.get('intencao') == 'proximidade'):
            consulta = consultar_proximidade(
                resultado_plano['plano'], contexto_geo=contexto_geo,
                pergunta=pergunta)
            return _resposta_proximidade(cid, pergunta, consulta)

    # --- 1) gera SQL ---
    geracao = gerar_sql(pergunta=pergunta, historico=historico)

    if not geracao['ok']:
        # Salva a pergunta do usuario mesmo assim (pra ele ver no historico)
        repo.adicionar_mensagem(cid, 'user', pergunta)

        tipo_erro = geracao.get('tipo_erro')

        # Recusa: o LLM disse que a informacao nao existe no schema.
        # Grava a resposta no historico ANTES de devolver, senao a
        # pergunta do usuario fica orfa (sem par de assistente).
        if tipo_erro == 'recusa':
            motivo = geracao.get('erro') or 'Essa informacao nao esta disponivel na base.'
            repo.adicionar_mensagem(cid, 'assistant', motivo)
            return JsonResponse({
                'ok': False,
                'etapa': 'recusa',
                'sql': '',
                'erro': motivo,
                'tipo_erro': 'recusa',
                'tentativas': geracao.get('tentativas', 0),
            })

        # Outros erros de geracao (LLM caiu, SQL invalido, etc)
        return JsonResponse({
            'ok': False,
            'etapa': 'geracao',
            'sql': geracao.get('sql', ''),
            'erro': geracao.get('erro') or 'Nao foi possivel gerar SQL.',
            'tipo_erro': tipo_erro,
            'tentativas': geracao.get('tentativas', 0),
        })

    validation = geracao['validation']

    # --- 2) executa SQL (com o vetor ja injetado pelo gerador) ---
    from .services.sql_validator import ValidationResult
    validation_com_vetor = ValidationResult(
        sql=geracao['sql'],
        original_sql=validation.original_sql,
        teve_limit=validation.teve_limit,
        limit_valor=validation.limit_valor,
    )
    sql_executado = validation_com_vetor.sql
    execucao = executar_sql(validation_com_vetor)

    # --- 2b) Se o Postgres rejeitou por coluna/tabela inexistente,
    # tenta 1x mais passando o erro pro LLM corrigir.
    if not execucao['ok'] and execucao.get('erro') and any(
        s in execucao['erro'].lower() for s in
        ('nao existe', 'não existe', 'does not exist', "doesn't exist")
    ):
        logger.warning('Retry por erro de SQL: %s', execucao['erro'])

        historico_corrigido = list(historico) + [
            {'role': 'assistant', 'content': geracao['sql']},  # <-- usa o SQL com vetor
            {'role': 'user', 'content': (
                f'O SQL acima deu erro no Postgres: {execucao["erro"]}. '
                'Corrija e responda APENAS com o SQL, sem markdown.'
            )},
        ]
        geracao2 = gerar_sql(pergunta=pergunta, historico=historico_corrigido)

        if geracao2['ok']:
            # O gerador2 já injetou o vetor no SQL dele
            from .services.sql_validator import ValidationResult
            validation2_com_vetor = ValidationResult(
                sql=geracao2['sql'],
                original_sql=geracao2['validation'].original_sql,
                teve_limit=geracao2['validation'].teve_limit,
                limit_valor=geracao2['validation'].limit_valor,
            )
            validation = geracao2['validation']  # mantém o original para os metadados
            sql_executado = validation2_com_vetor.sql
            execucao = executar_sql(validation2_com_vetor)

    # Datas de ativacao/situacao para a tabela do painel (independe do LLM).
    if execucao.get('ok') and execucao.get('rows'):
        execucao['colunas'], execucao['rows'] = _enriquecer_datas(
            execucao.get('colunas'), execucao.get('rows'))

    # --- 3) gera texto natural (so se houve dados) ---
    resposta_texto = ''

    # O LIMIT pode vir do proprio SQL gerado pelo LLM (ex: LIMIT 100 numa
    # listagem). Nesse caso o executor NAO marca truncado (ele so marca
    # quando corta em CHAT_SQL_MAX_ROWS), e o texto natural acaba dizendo
    # "N empresas no total" usando o numero do LIMIT, nao o total real.
    # Se a consulta bateu exatamente no LIMIT do SQL, tratamos como truncada.
    truncado_efetivo = execucao['truncado']
    if (
        not truncado_efetivo
        and validation.limit_valor
        and not validation.teve_limit
        and len(execucao.get('rows') or []) >= validation.limit_valor
    ):
        truncado_efetivo = True

    total_real = None
    if truncado_efetivo and execucao.get('ok'):
        # COUNT companheiro; se nao der, segue sem total. O teto era 20 s e
        # dobrava a parede das listagens (L3/L14/A1). 5 s cobre os totais que
        # respondem rapido; acima disso a resposta sai sem "total real" e o
        # texto ja trata None.
        total_real = contar_linhas(sql_executado, timeout_ms=5000)

    if execucao['ok'] and execucao.get('rows'):
        resposta_texto = gerar_texto_resposta(
            pergunta=pergunta,
            colunas=execucao['colunas'],
            rows=execucao['rows'],
            truncado=truncado_efetivo,
            total_linhas_exibidas=execucao['total_linhas'],
            total_real=total_real,
            # Se o SQL filtra a cidade por semi-join (cnpj_basico IN (...)),
            # o texto precisa dizer "empresas com estabelecimento em X":
            # a coluna municipio mostra o municipio da matriz.
            sql=validation.sql,
        )
    elif execucao['ok']:
        cidade_semi_join = extrair_cidade_semi_join(validation.sql)
        if cidade_semi_join:
            resposta_texto = (
                f'Nenhuma empresa com estabelecimento em {cidade_semi_join} '
                'foi encontrada com esses filtros. Tente apenas parte do nome '
                'da cidade e sem acento '
                '(ex: PICARRAS em vez de Balneario Picarras).'
            )
        else:
            resposta_texto = (
                'Nenhuma empresa encontrada com esses filtros. '
                'Se o filtro foi por cidade, tente apenas parte do nome e sem acento '
                '(ex: PICARRAS em vez de Balneario Picarras).'
            )


    # O texto natural pode ignorar o total real; reforca deterministicamente.
    if (total_real is not None and execucao.get('ok')
            and total_real > execucao['total_linhas']):
        exibidas = execucao['total_linhas']
        total_txt = f'{total_real:,}'.replace(',', '.')
        texto = (resposta_texto or '').strip()
        # Troca "Foram encontradas 100..." pelo total real, para o cliente ver
        # o numero correto ja no inicio da resposta.
        padrao = re.compile(
            r'(?i)(foram encontrad[oa]s?|a consulta retornou|encontrei|retornou)'
            r'\s+(?:cerca de\s+)?' + str(exibidas) + r'\b')
        if padrao.search(texto):
            texto = padrao.sub(r'\1 ' + total_txt, texto, count=1)
        else:
            texto = f'Total encontrado: {total_txt}. ' + texto
        aviso = (f' Exibindo as primeiras {exibidas} linhas; '
                 f'lista parcial de {total_txt}.')
        if 'lista parcial' not in texto.lower():
            texto += aviso
        resposta_texto = texto

        # Amostra concentrada num unico CNAE: nao deixar o texto dar a
        # entender que a categoria inteira so' tem aquele CNAE.
        colunas = list(execucao.get('colunas') or [])
        linhas = list(execucao.get('rows') or [])
        codigos = set()
        for linha in linhas:
            for chave in ('cnae_codigo', 'cnae_principal', 'cnae'):
                if chave in colunas:
                    valor = linha.get(chave)
                    if valor not in (None, ''):
                        codigos.add(str(valor))
                    break
        if len(codigos) == 1 and total_real > len(linhas):
            unico = next(iter(codigos))
            aviso_cnae = (f' A amostra de {len(linhas)} linhas ficou concentrada '
                          f'no CNAE {unico}; o total real inclui outros CNAEs.')
            if 'concentrada no CNAE' not in resposta_texto:
                resposta_texto = resposta_texto.rstrip() + aviso_cnae

    # --- 4) salva as duas mensagens ---
    repo.adicionar_mensagem(cid, 'user', pergunta)

    # SQL para exibicao: por padrao, o SQL bruto (com o vetor ainda).
    # Se a execucao deu certo, substitui o vetor por '[VETOR]' (legivel).
    # Definido AQUI (fora do if) pra garantir que sempre exista no
    # resposta = {...} la embaixo (fix do UnboundLocalError).
    sql_exibicao = geracao['sql']
    if execucao['ok'] and '<vetor>' not in sql_exibicao:
        sql_exibicao = re.sub(
            r"'\[[^\]]+\]'::halfvec\(768\)",
            "'[VETOR]'::halfvec(768)",
            sql_exibicao
        )

    if execucao['ok']:
        repo.adicionar_mensagem(
            cid,
            'assistant',
            validation.sql,
            sql=validation.sql,
            resposta_texto=resposta_texto,
            colunas=execucao['colunas'],
            rows=execucao['rows'],
            total_linhas=execucao['total_linhas'],
            truncado=truncado_efetivo,
            tempo_ms=execucao['tempo_ms'],
        )
    else:
        repo.adicionar_mensagem(
            cid,
            'assistant',
            f"[ERRO] {execucao['erro']}",
            sql=validation.sql,
            erro=execucao['erro'],
        )

    resposta = {
        'ok': execucao['ok'],
        'etapa': 'execucao' if not execucao['ok'] else 'ok',
        'sql': sql_exibicao,  # <-- SQL limpo
        'sql_real': geracao['sql'],  # opcional: guarda o real pra debug
        'sql_original': validation.original_sql,
        'teve_limit': validation.teve_limit,
        'limit_valor': validation.limit_valor,
        'resposta_texto': resposta_texto,
        'colunas': execucao['colunas'],
        'rows': execucao['rows'],
        'total_linhas': execucao['total_linhas'],
        'truncado': truncado_efetivo,
        'total_linhas_real': total_real,
        'tempo_ms': execucao['tempo_ms'],
        'erro': execucao['erro'],
    }

    return JsonResponse(resposta)


def chat_historico_view(request):
    """Lista todas as conversas do usuario/visitante."""
    usuario = _usuario_chat(request)
    conversas = repo.listar_conversas(user=usuario, limite=200)
    return render(request, 'chat/historico.html', {
        'conversas': conversas,
    })


def chat_conversa_view(request, conversa_id):
    """Abre uma conversa especifica (troca a conversa atual)."""
    usuario = _usuario_chat(request)
    conversa = repo.buscar_conversa(conversa_id, user=usuario)
    if conversa is None:
        raise Http404('Conversa nao encontrada')
    request.session[SESSION_CONVERSA_ID] = _conversa_id(conversa)
    return redirect('chat:chat')


@require_POST
def chat_nova_view(request):
    """
    Comeca uma conversa nova.

    Se a conversa atual ja estiver vazia (sem mensagens), reusa ela
    em vez de criar outra (evita conversas vazias duplicadas).
    """
    usuario = _usuario_chat(request)
    atual = _conversa_atual(request, usuario)

    if atual is not None:
        cid = _conversa_id(atual)
        if cid and not repo.tem_mensagens(cid):
            # Ja esta numa conversa vazia: nao cria outra
            return redirect('chat:chat')

    novo_id = repo.criar_conversa(user=usuario)
    request.session[SESSION_CONVERSA_ID] = novo_id
    return redirect('chat:chat')


@require_POST
def chat_limpar_view(request):
    """(Legado) Limpa o id da conversa atual da sessao."""
    request.session.pop(SESSION_CONVERSA_ID, None)
    return JsonResponse({'ok': True})


@require_POST
def chat_deletar_view(request, conversa_id):
    """
    Deleta uma conversa do usuario/visitante.
    Se for a conversa atual, limpa a sessao e redireciona.
    """
    usuario = _usuario_chat(request)
    conversa = repo.buscar_conversa(conversa_id, user=usuario)
    if conversa is None:
        raise Http404('Conversa nao encontrada')

    era_atual = (request.session.get(SESSION_CONVERSA_ID) == _conversa_id(conversa))

    repo.deletar_conversa(conversa_id, user=usuario)

    if era_atual:
        request.session.pop(SESSION_CONVERSA_ID, None)

    return redirect('chat:chat')

def health_deep(request):
    """
    Health check profundo do chat: testa Mongo + Postgres (chat_ia).

    Devolve JSON:
      {
        "status": "ok" | "error",
        "mongo":    {"status": "ok"|"error", "ms": N, "erro": "..."},
        "postgres": {"status": "ok"|"error", "ms": N, "erro": "..."},
        "ms": N
      }

    Sempre HTTP 200.
    """
    from django.http import JsonResponse

    inicio = _time_health.monotonic()
    resultado: dict = {'mongo': None, 'postgres': None}

    # ---------- 1) Mongo ----------
    m_inicio = _time_health.monotonic()
    try:
        from . import mongo_models as mm
        # Tenta um count rapido (leve, usa o indice _id)
        mm._get_collection().estimated_document_count()
        resultado['mongo'] = {
            'status': 'ok',
            'ms': int((_time_health.monotonic() - m_inicio) * 1000),
        }
    except Exception as exc:
        logger_health.warning('Health deep chat (mongo) falhou: %s', exc)
        resultado['mongo'] = {
            'status': 'error',
            'erro': str(exc)[:200],
            'ms': int((_time_health.monotonic() - m_inicio) * 1000),
        }

    # ---------- 2) Postgres (chat_ia) ----------
    p_inicio = _time_health.monotonic()
    conn = None
    try:
        import psycopg2
        from .services.sql_executor import _get_config

        cfg = _get_config()
        conn = psycopg2.connect(**cfg)
        conn.set_session(readonly=True, autocommit=False)
        cur = conn.cursor()
        cur.execute("SET LOCAL statement_timeout = 3000")
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()
        conn.rollback()

        resultado['postgres'] = {
            'status': 'ok',
            'ms': int((_time_health.monotonic() - p_inicio) * 1000),
        }
    except Exception as exc:
        logger_health.warning('Health deep chat (postgres) falhou: %s', exc)
        resultado['postgres'] = {
            'status': 'error',
            'erro': str(exc)[:200],
            'ms': int((_time_health.monotonic() - p_inicio) * 1000),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # ---------- Consolidado ----------
    ok = (
        resultado['mongo'] and resultado['mongo']['status'] == 'ok'
        and resultado['postgres'] and resultado['postgres']['status'] == 'ok'
    )
    return JsonResponse({
        'status': 'ok' if ok else 'error',
        'mongo': resultado['mongo'],
        'postgres': resultado['postgres'],
        'ms': int((_time_health.monotonic() - inicio) * 1000),
    })
    