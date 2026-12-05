# cnpj_interface/chat/tests/test_proximidade_service.py
"""
Testes da ferramenta de proximidade do chat (deterministica, sem LLM).

A conexao e' injetada (`conectar=`); `resolver_origem` e o motor de busca sao
mockados para testar o contrato: esclarecimentos, filtros, resumo e link.
"""
from datetime import date
from unittest.mock import patch

import psycopg2
from django.test import SimpleTestCase

from chat.services import proximidade_service as svc


class FakeConn:
    """Conexao minima: o servico so usa cursor/rollback/close."""

    def cursor(self, **kwargs):
        return object()

    def rollback(self):
        pass

    def close(self):
        pass


def _conectar():
    return FakeConn()


LINHA_MOTOR = {
    'cnpj_completo': '84709955000102',
    'razao_social': 'CIA INDUSTRIAL H. CARLOS SCHNEIDER',
    'nm_fantasia': 'SCHNEIDER',
    'municipio_nome': 'Joinville',
    'uf': 'SC',
    'atividade_principal': 'Metalurgia de outros metais não-ferrosos',
    'situacao_descricao': 'ATIVA',
    'km': '0.45',
    'telefone_1': '4733334444',
    'email': 'contato@exemplo.com',
    'dt_ini': date(1969, 1, 2),
}


class DataHaAnosTests(SimpleTestCase):
    def test_ano_normal_e_bissexto(self):
        self.assertEqual(svc.data_ha_anos(3).year, date.today().year - 3)
        # 29/02 -> 28/02 (nao levanta ValueError)
        with patch.object(svc, 'date') as mock_date:
            mock_date.today.return_value = date(2028, 2, 29)
            mock_date.side_effect = lambda *a, **k: date(*a, **k)
            self.assertEqual(svc.data_ha_anos(3), date(2025, 2, 28))


class ResolverAtividadesTests(SimpleTestCase):
    def setUp(self):
        self._alias_patcher = patch(
            "core.cnae_atividade._alias_publicado", return_value=None)
        self._alias_patcher.start()
        self.addCleanup(self._alias_patcher.stop)
    def test_metalurgicas(self):
        filtro = svc._resolver_atividades(['indústrias metalúrgicas'])
        self.assertEqual(filtro['categorias'], ['metalurgica'])
        self.assertEqual(filtro['faixas'], [(2400000, 2599999)])
        self.assertEqual(filtro['nao_reconhecidas'], [])

    def test_supermercados_e_padarias(self):
        filtro = svc._resolver_atividades(['supermercados e padarias'])
        self.assertEqual(set(filtro['categorias']), {'supermercados', 'padarias'})
        self.assertEqual(set(filtro['cnaes']),
                         {4711302, 1091102, 4721101, 4721102})

    def test_atividade_desconhecida(self):
        filtro = svc._resolver_atividades(['naves espaciais'])
        self.assertEqual(filtro['categorias'], [])
        self.assertEqual(filtro['nao_reconhecidas'], ['naves espaciais'])


class ResumoTests(SimpleTestCase):
    def test_resumo_com_total_e_filtros(self):
        texto = svc._resumo(
            1228, 248, True, 'indústrias metalúrgicas', 'Joinville/SC', 10,
            uf='SC', idade=3, capital=None, situacao=2)
        self.assertIn('1.228', texto)
        self.assertIn('Joinville/SC', texto)
        self.assertIn('10 km', texto)
        self.assertIn('metalúrgicas', texto)
        self.assertIn('mais próximos', texto)
        self.assertIn('linha reta', texto)

    def test_resumo_sem_resultado(self):
        texto = svc._resumo(0, 0, False, 'padarias', 'Curitiba/PR', 5)
        self.assertIn('Nenhum resultado', texto)

    def test_resumo_total_indisponivel(self):
        texto = svc._resumo(10, 10, False, 'padarias', 'Curitiba/PR', 5,
                            total_indisponivel=True)
        self.assertIn('total exato não está disponível', texto)


class LinkProximidadeTests(SimpleTestCase):
    def test_link_usa_texto_da_origem(self):
        link = svc._link_proximidade(
            'Joinville/SC',
            {'latitude': -26.3, 'longitude': -48.8}, 10, 2)
        self.assertIn('/proximidade/', link)
        self.assertIn('origem=Joinville%2FSC', link)
        self.assertIn('raio=10', link)
        self.assertIn('situacao=ATIVA', link)

    def test_link_sem_texto_usa_coordenada(self):
        link = svc._link_proximidade(
            None, {'latitude': -23.561, 'longitude': -46.655}, 5, None)
        self.assertIn('origem=-23.561000%2C-46.655000', link)
        self.assertNotIn('situacao=', link)


class LinkComFiltrosTests(SimpleTestCase):
    def test_link_leva_filtros_e_contexto_do_chat(self):
        link = svc._link_proximidade(
            'Joinville/SC',
            {'latitude': -26.3, 'longitude': -48.8}, 10, 2,
            atividade='indústrias metalúrgicas', uf='SC', idade=3,
            capital=500000, pergunta='Metalúrgicas num raio de 10 km?',
            resposta='Encontrei 1.202 empresas.',
        )
        self.assertIn('atividade=ind%C3%BAstrias+metal%C3%BArgicas', link)
        self.assertIn('uf=SC', link)
        self.assertIn('idade=3', link)
        self.assertIn('capital=500000', link)
        self.assertIn('pergunta=Metal%C3%BArgicas', link)
        self.assertIn('resposta=Encontrei+1.202', link)


class AtividadePorCodigoTests(SimpleTestCase):
    def test_codigo_cnae_vira_filtro(self):
        filtro = svc._resolver_atividades(['8630504'])
        self.assertEqual(filtro['cnaes'], [8630504])
        self.assertIn('CNAE 8630504', filtro['rotulo'])


class ConsultarProximidadeTests(SimpleTestCase):
    """Contrato de consultar_proximidade (motor e origem mockados)."""

    def setUp(self):
        # `tem_tabela_total` tem cache de modulo; outro teste do suite pode
        # te-lo deixado True (banco real) e o fake cursor nao suporta o
        # caminho por endereco. Isola o cache por teste.
        from core import proximidade
        self._cache_original = proximidade._tabela_total_cache
        proximidade._tabela_total_cache = {}
        self.addCleanup(
            setattr, proximidade, '_tabela_total_cache', self._cache_original)
        # Nao gravar AtividadeLog em SimpleTestCase (sem banco).
        self._log_patcher = patch(
            "chat.services.proximidade_service.registrar_atividade")
        self._log_patcher.start()
        self.addCleanup(self._log_patcher.stop)
        self._alias_patcher = patch(
            "core.cnae_atividade._alias_publicado", return_value=None)
        self._alias_patcher.start()
        self.addCleanup(self._alias_patcher.stop)

    def test_sem_origem_pede_esclarecimento(self):
        resultado = svc.consultar_proximidade(
            {'origem': None, 'usar_contexto': False, 'raio_km': 10,
             'atividades': ['indústrias']},
            conectar=_conectar)
        self.assertFalse(resultado['ok'])
        self.assertEqual(resultado['etapa'], 'esclarecimento')
        self.assertIn('origem', resultado['erro'])

    def test_contexto_ausente_pede_esclarecimento(self):
        resultado = svc.consultar_proximidade(
            {'origem': None, 'usar_contexto': True, 'raio_km': 5,
             'atividades': ['padarias']},
            contexto_geo=None, conectar=_conectar)
        self.assertFalse(resultado['ok'])
        self.assertEqual(resultado['etapa'], 'esclarecimento')
        self.assertIn('deste endereço', resultado['erro'])

    def test_atividade_desconhecida(self):
        resultado = svc.consultar_proximidade(
            {'origem': 'Joinville/SC', 'usar_contexto': False, 'raio_km': 10,
             'atividades': ['naves espaciais']},
            conectar=_conectar)
        self.assertFalse(resultado['ok'])
        self.assertEqual(resultado['etapa'], 'atividade')
        self.assertIn('Não reconheci', resultado['erro'])

    @patch('chat.services.proximidade_service.tem_tabela_total',
           return_value=True)
    @patch('chat.services.proximidade_service.buscar_proximos_filtrado')
    @patch('chat.services.proximidade_service.resolver_origem')
    def test_usa_endereco_quando_ceps_geo_existem(
            self, mock_origem, mock_buscar, mock_tabela):
        mock_origem.return_value = (
            {'latitude': -26.3, 'longitude': -48.8,
             'rotulo': 'Joinville/SC'}, None)
        mock_buscar.return_value = ([LINHA_MOTOR], False, 1)
        resultado = svc.consultar_proximidade(
            {'origem': 'Joinville/SC', 'usar_contexto': False, 'raio_km': 10,
             'atividades': ['indústrias metalúrgicas'], 'situacao': 'ativa',
             'limite': 10}, conectar=_conectar)
        self.assertTrue(resultado['ok'])
        self.assertTrue(mock_buscar.call_args.kwargs['usar_endereco'])
        self.assertIn('posição do endereço', resultado['resumo'])
        self.assertTrue(resultado['plano']['usar_endereco'])

    @patch('chat.services.proximidade_service.buscar_proximos_filtrado')
    @patch('chat.services.proximidade_service.resolver_origem')
    def test_executa_com_filtro_cnae(self, mock_origem, mock_buscar):
        mock_origem.return_value = (
            {'latitude': -26.3, 'longitude': -48.8,
             'rotulo': 'Joinville/SC'}, None)
        mock_buscar.return_value = ([LINHA_MOTOR], True, 1228)

        resultado = svc.consultar_proximidade(
            {'origem': 'Joinville/SC', 'usar_contexto': False, 'raio_km': 10,
             'atividades': ['indústrias metalúrgicas'], 'situacao': 'ativa',
             'uf': 'SC', 'idade_min_anos': 3, 'capital_min': None,
             'limite': 248},
            conectar=_conectar)

        self.assertTrue(resultado['ok'])
        self.assertEqual(resultado['total'], 1228)
        self.assertEqual(resultado['exibidas'], 1)
        self.assertTrue(resultado['tem_mais'])
        self.assertEqual(resultado['rows'][0]['km'], 0.45)
        self.assertEqual(resultado['rows'][0]['dt_ini'], '02/01/1969')
        self.assertIn('/proximidade/', resultado['link'])
        self.assertEqual(resultado['plano']['origem']['rotulo'], 'Joinville/SC')

        kwargs = mock_buscar.call_args.kwargs
        self.assertEqual(kwargs['faixas_cnae'], [(2400000, 2599999)])
        self.assertEqual(kwargs['situacao'], 2)
        self.assertEqual(kwargs['uf'], 'SC')
        self.assertEqual(kwargs['limite'], 248)
        self.assertEqual(kwargs['dt_ini_antes_de'].year, date.today().year - 3)

    @patch('chat.services.proximidade_service.buscar_proximos')
    @patch('chat.services.proximidade_service.resolver_origem')
    def test_sem_filtro_usa_o_motor_da_pagina(self, mock_origem, mock_buscar):
        mock_origem.return_value = (
            {'latitude': -26.3, 'longitude': -48.8,
             'rotulo': 'Joinville/SC'}, None)
        mock_buscar.return_value = ([], False, 0)

        resultado = svc.consultar_proximidade(
            {'origem': 'Joinville/SC', 'usar_contexto': False, 'raio_km': 5,
             'atividades': [], 'situacao': 'todas', 'limite': 100},
            conectar=_conectar)

        self.assertTrue(resultado['ok'])
        self.assertEqual(resultado['total'], 0)
        mock_buscar.assert_called_once()
        self.assertEqual(mock_buscar.call_args.kwargs['somente_matrizes'], False)

    @patch('chat.services.proximidade_service.buscar_proximos_filtrado')
    @patch('chat.services.proximidade_service.resolver_origem')
    def test_origem_ambigua_pede_esclarecimento(self, mock_origem, mock_buscar):
        mock_origem.return_value = (
            None, '"Av. Paulista" é ambíguo: informe a UF.')
        resultado = svc.consultar_proximidade(
            {'origem': 'Av. Paulista', 'usar_contexto': False, 'raio_km': 5,
             'atividades': ['clínicas médicas e odontológicas']},
            conectar=_conectar)
        self.assertFalse(resultado['ok'])
        self.assertEqual(resultado['etapa'], 'esclarecimento')
        self.assertIn('ambíguo', resultado['erro'])
        mock_buscar.assert_not_called()

    @patch('chat.services.proximidade_service.buscar_proximos_filtrado')
    def test_deste_endereco_reusa_contexto_sem_resolver(self, mock_buscar):
        mock_buscar.return_value = ([LINHA_MOTOR], False, 1)
        with patch('chat.services.proximidade_service.resolver_origem') as mock_origem:
            resultado = svc.consultar_proximidade(
                {'origem': None, 'usar_contexto': True, 'raio_km': 5,
                 'atividades': ['supermercados e padarias'], 'limite': 10},
                contexto_geo={'latitude': -25.4, 'longitude': -49.2,
                              'rotulo': 'Curitiba/PR', 'texto': 'Curitiba/PR'},
                conectar=_conectar)
        self.assertTrue(resultado['ok'])
        mock_origem.assert_not_called()
        self.assertEqual(resultado['origem']['rotulo'], 'Curitiba/PR')


# ============================================================
# FILTROS DE PERFIL (extras de c_mapa_pontos_cnae)
# ============================================================

class FakeCursor:
    """Cursor minimo dos lookups: fila de respostas para fetchone/fetchall."""

    def __init__(self, *respostas):
        self.respostas = list(respostas)
        self.executadas = []

    def execute(self, sql, params=None):
        self.executadas.append((str(sql), params))

    def _proxima(self):
        return self.respostas.pop(0) if self.respostas else None

    def fetchone(self):
        resposta = self._proxima()
        if isinstance(resposta, list):
            return resposta[0] if resposta else None
        return resposta

    def fetchall(self):
        resposta = self._proxima()
        if resposta is None:
            return []
        return resposta if isinstance(resposta, list) else [resposta]


LINHA_MUNICIPIO = {'cd_municipio': 8179, 'nome': 'Joinville', 'uf': 'SC'}
LINHA_NATUREZA = {'cd_nat_juridica': 2062,
                  'nat_juridica': 'Sociedade Empresária Limitada'}

ALVO_TEM_TABELA = 'chat.services.proximidade_service._tem_tabela'
ALVO_MUNICIPIO = 'chat.services.proximidade_service._resolver_municipio'
ALVO_NATUREZA = 'chat.services.proximidade_service._resolver_natureza'
ALVO_CONVERTER = 'chat.services.proximidade_service._converter_filtros_extras'
ALVO_RESOLVER_ORIGEM = 'chat.services.proximidade_service.resolver_origem'
ALVO_PONTOS = 'chat.services.proximidade_service.buscar_proximos_pontos_cnae'
ALVO_BUSCAR_PROXIMOS = 'chat.services.proximidade_service.buscar_proximos'
ALVO_TABELA_TOTAL = 'chat.services.proximidade_service.tem_tabela_total'


class ResolverMunicipioTests(SimpleTestCase):
    """municipio do plano (texto) -> codigo TOM em c_municipios_geo."""

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_nome_por_uf(self, mock_tabela):
        cur = FakeCursor(LINHA_MUNICIPIO)
        codigo, rotulo = svc._resolver_municipio(cur, 'Joinville', 'SC')
        self.assertEqual(codigo, 8179)
        self.assertEqual(rotulo, 'Joinville/SC')
        sql, params = cur.executadas[0]
        self.assertIn('c_municipios_geo', sql)
        self.assertEqual(params['nome'], 'JOINVILLE')
        self.assertEqual(params['uf'], 'SC')

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_acento_e_nome_tom(self, mock_tabela):
        cur = FakeCursor({'cd_municipio': 8047,
                          'nome': 'Balneário Piçarras', 'uf': 'SC'})
        codigo, rotulo = svc._resolver_municipio(cur, 'Balneario Picarras')
        self.assertEqual(codigo, 8047)
        self.assertEqual(rotulo, 'Balneário Piçarras/SC')
        self.assertEqual(cur.executadas[0][1]['nome'], 'BALNEARIO PICARRAS')

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_nome_ambiguo_usa_o_primeiro(self, mock_tabela):
        cur = FakeCursor([{'cd_municipio': 100, 'nome': 'Bom Jesus',
                           'uf': 'PI'},
                          {'cd_municipio': 200, 'nome': 'Bom Jesus',
                           'uf': 'RS'}])
        codigo, rotulo = svc._resolver_municipio(cur, 'Bom Jesus')
        self.assertEqual(codigo, 100)
        self.assertEqual(rotulo, 'Bom Jesus/PI')

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_uf_fora_aceita_nome_unico_sem_uf(self, mock_tabela):
        cur = FakeCursor(None, [LINHA_MUNICIPIO])
        codigo, rotulo = svc._resolver_municipio(cur, 'Joinville', 'PR')
        self.assertEqual(codigo, 8179)
        self.assertEqual(rotulo, 'Joinville/SC')
        self.assertEqual(len(cur.executadas), 2)

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_nome_sem_uf_ambiguo_nao_inventa(self, mock_tabela):
        cur = FakeCursor(None, [
            {'cd_municipio': 100, 'nome': 'Bom Jesus', 'uf': 'PI'},
            {'cd_municipio': 200, 'nome': 'Bom Jesus', 'uf': 'RS'},
        ])
        self.assertEqual(svc._resolver_municipio(cur, 'Bom Jesus', 'PR'),
                         (None, None))

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_nome_inexistente(self, mock_tabela):
        cur = FakeCursor(None, [])
        self.assertEqual(
            svc._resolver_municipio(cur, 'Cidade Que Nao Existe', 'SC'),
            (None, None))

    @patch(ALVO_TEM_TABELA, return_value=False)
    def test_sem_tabela_ignora(self, mock_tabela):
        cur = FakeCursor()
        self.assertEqual(svc._resolver_municipio(cur, 'Joinville', 'SC'),
                         (None, None))
        self.assertEqual(cur.executadas, [])

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_codigo_numerico(self, mock_tabela):
        cur = FakeCursor(LINHA_MUNICIPIO)
        codigo, rotulo = svc._resolver_municipio(cur, '8179')
        self.assertEqual(codigo, 8179)
        self.assertEqual(rotulo, 'Joinville/SC')


class ResolverNaturezaTests(SimpleTestCase):
    """natureza juridica (texto/codigo) -> codigo inteiro em c_naturezas."""

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_texto_casa_por_palavras(self, mock_tabela):
        cur = FakeCursor(None, LINHA_NATUREZA)
        codigo, descricao = svc._resolver_natureza(cur, 'sociedade limitada')
        self.assertEqual(codigo, 2062)
        self.assertEqual(descricao, 'Sociedade Empresária Limitada')
        self.assertEqual(len(cur.executadas), 2)  # exato + todas as palavras
        sql, params = cur.executadas[1]
        self.assertIn('LIKE', sql)
        self.assertEqual(sorted(params.values()),
                         ['%LIMITADA%', '%SOCIEDADE%'])

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_texto_exato_na_primeira(self, mock_tabela):
        cur = FakeCursor(LINHA_NATUREZA)
        codigo, descricao = svc._resolver_natureza(
            cur, 'Sociedade Empresária Limitada')
        self.assertEqual(codigo, 2062)
        self.assertEqual(len(cur.executadas), 1)
        self.assertEqual(cur.executadas[0][1]['termo'],
                         'SOCIEDADE EMPRESARIA LIMITADA')

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_codigo_com_hifen(self, mock_tabela):
        cur = FakeCursor(LINHA_NATUREZA)
        codigo, descricao = svc._resolver_natureza(cur, '206-2')
        self.assertEqual(codigo, 2062)
        self.assertIn('cd_nat_juridica =', cur.executadas[0][0])
        self.assertEqual(cur.executadas[0][1], [2062])

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_texto_invalido(self, mock_tabela):
        cur = FakeCursor(None, None)
        self.assertEqual(svc._resolver_natureza(cur, 'naves espaciais'),
                         (None, None))

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_codigo_invalido_nao_consulta(self, mock_tabela):
        cur = FakeCursor()
        self.assertEqual(svc._resolver_natureza(cur, '999-99'), (None, None))
        self.assertEqual(cur.executadas, [])

    @patch(ALVO_TEM_TABELA, return_value=False)
    def test_sem_tabela_ignora(self, mock_tabela):
        cur = FakeCursor()
        self.assertEqual(svc._resolver_natureza(cur, 'sociedade limitada'),
                         (None, None))
        self.assertEqual(cur.executadas, [])


class ConverterFiltrosExtrasTests(SimpleTestCase):
    """plano normalizado -> extras=dict de buscar_proximos_pontos_cnae."""

    @patch(ALVO_NATUREZA)
    @patch(ALVO_MUNICIPIO)
    def test_monta_extras_e_rotulos(self, mock_municipio, mock_natureza):
        mock_municipio.return_value = (8179, 'Joinville/SC')
        mock_natureza.return_value = (2062, 'Sociedade Empresária Limitada')
        plano = {
            'municipio': 'Joinville', 'uf': 'SC', 'simples': 'S',
            'mei': 'N', 'natureza_juridica': 'sociedade limitada',
            'porte': 'ME', 'com_telefone': True, 'com_email': True,
            'socio_pj': True, 'situacao_especial': True, 'com_filiais': True,
            'socios_min': 2, 'socios_max': 5,
        }
        extras, rotulos, avisos = svc._converter_filtros_extras(object(), plano)
        self.assertEqual(extras, {
            'municipio': 8179, 'telefone': True, 'email': True,
            'socio_pj': True, 'sit_esp': True, 'filiais': True,
            'simples': 'S', 'mei': 'N', 'natureza': 2062, 'porte': 1,
            'socios_min': 2, 'socios_max': 5,
        })
        self.assertEqual(avisos, [])
        self.assertIn('município Joinville/SC', rotulos)
        self.assertIn('optantes do Simples', rotulos)
        self.assertIn('não optantes do MEI', rotulos)
        self.assertIn('natureza jurídica Sociedade Empresária Limitada',
                      rotulos)
        self.assertIn('porte ME', rotulos)
        self.assertIn('com telefone', rotulos)
        self.assertIn('com e-mail', rotulos)
        self.assertIn('com sócio PJ', rotulos)
        self.assertIn('com situação especial', rotulos)
        self.assertIn('com filiais', rotulos)
        self.assertIn('com 2 a 5 sócios', rotulos)

    @patch(ALVO_NATUREZA)
    @patch(ALVO_MUNICIPIO)
    def test_plano_sem_filtros_nao_consulta(self, mock_municipio,
                                            mock_natureza):
        extras, rotulos, avisos = svc._converter_filtros_extras(object(), {})
        self.assertEqual(extras, {})
        self.assertEqual(rotulos, [])
        self.assertEqual(avisos, [])
        mock_municipio.assert_not_called()
        mock_natureza.assert_not_called()

    @patch(ALVO_NATUREZA, return_value=(None, None))
    @patch(ALVO_MUNICIPIO, return_value=(None, None))
    def test_valores_invalidos_viram_aviso(self, mock_municipio,
                                           mock_natureza):
        extras, rotulos, avisos = svc._converter_filtros_extras(object(), {
            'municipio': 'Cidade Xyz', 'natureza_juridica': 'naves espaciais',
            'porte': 'MEI', 'simples': 'talvez',
        })
        self.assertEqual(extras, {})
        self.assertEqual(rotulos, [])
        self.assertEqual(len(avisos), 2)
        self.assertIn('município "Cidade Xyz"', avisos[0])
        self.assertIn('natureza jurídica "naves espaciais"', avisos[1])

    @patch(ALVO_NATUREZA)
    @patch(ALVO_MUNICIPIO)
    def test_porte_demais_e_rotulos_de_socios(self, mock_municipio,
                                              mock_natureza):
        mock_municipio.return_value = (None, None)
        mock_natureza.return_value = (None, None)
        extras, rotulos, avisos = svc._converter_filtros_extras(
            object(), {'porte': 'DEMAIS', 'socios_min': 3})
        self.assertEqual(extras, {'porte': 5, 'socios_min': 3})
        self.assertIn('porte demais', rotulos)
        self.assertIn('com pelo menos 3 sócio(s)', rotulos)
        extras, rotulos, avisos = svc._converter_filtros_extras(
            object(), {'socios_max': 5})
        self.assertEqual(extras, {'socios_max': 5})
        self.assertIn('com no máximo 5 sócio(s)', rotulos)

    @patch(ALVO_MUNICIPIO, return_value=(None, None))
    def test_socios_min_zero_nao_filtra(self, mock_municipio):
        extras, rotulos, avisos = svc._converter_filtros_extras(
            object(), {'socios_min': 0})
        self.assertEqual(extras, {})
        self.assertEqual(rotulos, [])

    def test_capital_max_defensivo(self):
        extras, rotulos, avisos = svc._converter_filtros_extras(
            object(), {'capital_max': 500000})
        self.assertEqual(extras, {'capital_max': 500000.0})
        self.assertIn('capital até R$ 500.000', rotulos)


class ResumoComExtrasTests(SimpleTestCase):
    def test_resumo_inclui_rotulos_e_avisos(self):
        texto = svc._resumo(
            10, 10, False, 'padarias', 'Curitiba/PR', 5,
            extras_rotulos=['com telefone', 'porte ME'],
            avisos=['Não encontrei o município "X", então ele não entrou no '
                    'filtro.'])
        self.assertIn('Filtros: com telefone, porte ME', texto)
        self.assertIn('Não encontrei o município "X"', texto)

    def test_resumo_sem_resultado_ainda_mostra_aviso(self):
        texto = svc._resumo(
            0, 0, False, 'padarias', 'Curitiba/PR', 5,
            avisos=['Alguns filtros não puderam ser aplicados.'])
        self.assertIn('Nenhum resultado', texto)
        self.assertIn('Alguns filtros não puderam ser aplicados.', texto)


class LinkComExtrasTests(SimpleTestCase):
    def test_link_leva_filtros_de_perfil(self):
        link = svc._link_proximidade(
            'Joinville/SC',
            {'latitude': -26.3, 'longitude': -48.8}, 10, None,
            extras={'municipio': 8179, 'simples': 'S', 'mei': 'N',
                    'natureza': 2062, 'porte': 3, 'capital_max': 500000,
                    'telefone': True, 'email': True, 'socio_pj': True,
                    'sit_esp': True, 'filiais': True, 'socios_min': 2,
                    'socios_max': 5})
        for trecho in ('municipio=8179', 'simples=S', 'mei=N',
                       'natureza=2062', 'porte=3',
                       'capital_max=500000', 'telefone=1', 'email=1',
                       'socio_pj=1', 'sit_esp=1', 'filiais=1',
                       'socios_min=2', 'socios_max=5'):
            self.assertIn(trecho, link)


class ConsultarProximidadeFiltrosTests(SimpleTestCase):
    """consultar_proximidade: extras no motor de pontos + compatibilidade."""

    def setUp(self):
        from core import proximidade
        self._cache_original = proximidade._tabela_total_cache
        proximidade._tabela_total_cache = {}
        self.addCleanup(
            setattr, proximidade, '_tabela_total_cache', self._cache_original)
        self._log_patcher = patch(
            "chat.services.proximidade_service.registrar_atividade")
        self._log_patcher.start()
        self.addCleanup(self._log_patcher.stop)

    def _plano(self):
        return {
            'origem': 'Joinville/SC', 'usar_contexto': False, 'raio_km': 10,
            'atividades': [], 'situacao': 'todas', 'limite': 10,
            'municipio': 'Joinville', 'simples': 'S', 'com_telefone': True,
            'socios_min': 2,
        }

    def _origem(self):
        return ({'latitude': -26.3, 'longitude': -48.8,
                 'rotulo': 'Joinville/SC'}, None)

    @patch(ALVO_CONVERTER)
    @patch(ALVO_TABELA_TOTAL, return_value=True)
    @patch(ALVO_PONTOS)
    @patch(ALVO_RESOLVER_ORIGEM)
    def test_extras_vao_para_o_motor_e_para_o_link(
            self, mock_origem, mock_pontos, mock_tabela, mock_converter):
        mock_origem.return_value = self._origem()
        mock_pontos.return_value = ([LINHA_MOTOR], False, 1)
        extras = {'municipio': 8179, 'simples': 'S', 'telefone': True}
        mock_converter.return_value = (
            extras, ['município Joinville/SC', 'optantes do Simples',
                     'com telefone'], [])

        resultado = svc.consultar_proximidade(self._plano(), conectar=_conectar)

        self.assertTrue(resultado['ok'])
        self.assertEqual(mock_pontos.call_args.kwargs['extras'], extras)
        self.assertIn('município Joinville/SC', resultado['filtros_resumo'])
        self.assertIn('Filtros: município Joinville/SC',
                      resultado['resumo'])
        self.assertIn('municipio=8179', resultado['link'])
        self.assertIn('simples=S', resultado['link'])
        self.assertIn('telefone=1', resultado['link'])
        self.assertEqual(resultado['plano']['municipio_codigo'], 8179)
        self.assertFalse(resultado['filtros']['extras_ignorados'])

    @patch(ALVO_CONVERTER)
    @patch(ALVO_TABELA_TOTAL, return_value=True)
    @patch(ALVO_PONTOS)
    @patch(ALVO_RESOLVER_ORIGEM)
    def test_coluna_nova_ausente_refaz_sem_extras(
            self, mock_origem, mock_pontos, mock_tabela, mock_converter):
        mock_origem.return_value = self._origem()
        mock_pontos.side_effect = [
            psycopg2.errors.UndefinedColumn('coluna municipio nao existe'),
            ([LINHA_MOTOR], False, 1),
        ]
        mock_converter.return_value = (
            {'municipio': 8179}, ['município Joinville/SC'], [])

        resultado = svc.consultar_proximidade(self._plano(), conectar=_conectar)

        self.assertTrue(resultado['ok'])
        self.assertEqual(mock_pontos.call_count, 2)
        self.assertIsNone(mock_pontos.call_args.kwargs['extras'])
        self.assertTrue(resultado['filtros']['extras_ignorados'])
        self.assertIn('tabela de pontos', resultado['resumo'])

    @patch(ALVO_CONVERTER)
    @patch(ALVO_TABELA_TOTAL, return_value=True)
    @patch(ALVO_PONTOS)
    @patch(ALVO_RESOLVER_ORIGEM)
    def test_erro_de_sintaxe_nao_e_escondido(
            self, mock_origem, mock_pontos, mock_tabela, mock_converter):
        mock_origem.return_value = self._origem()
        mock_pontos.side_effect = psycopg2.errors.SyntaxError(
            'erro de sintaxe')
        mock_converter.return_value = (
            {'municipio': 8179}, ['município Joinville/SC'], [])

        resultado = svc.consultar_proximidade(self._plano(), conectar=_conectar)

        self.assertFalse(resultado['ok'])
        self.assertEqual(resultado['etapa'], 'execucao')
        # nao caiu no fallback sem extras (que daria resultado sem filtro)
        self.assertEqual(mock_pontos.call_count, 1)

    @patch(ALVO_CONVERTER)
    @patch(ALVO_TABELA_TOTAL, return_value=False)
    @patch(ALVO_BUSCAR_PROXIMOS)
    @patch(ALVO_RESOLVER_ORIGEM)
    def test_tabela_ausente_cai_para_motor_sem_extras(
            self, mock_origem, mock_buscar, mock_tabela, mock_converter):
        mock_origem.return_value = self._origem()
        mock_buscar.return_value = ([], False, 0)
        mock_converter.return_value = (
            {'municipio': 8179}, ['município Joinville/SC'], [])

        resultado = svc.consultar_proximidade(self._plano(), conectar=_conectar)

        self.assertTrue(resultado['ok'])
        mock_buscar.assert_called_once()
        self.assertTrue(resultado['filtros']['extras_ignorados'])
        self.assertIn('tabela de pontos', resultado['resumo'])

    @patch('chat.services.proximidade_service._resolver_atividades')
    @patch(ALVO_CONVERTER)
    @patch(ALVO_TABELA_TOTAL, return_value=True)
    @patch(ALVO_PONTOS)
    @patch(ALVO_RESOLVER_ORIGEM)
    def test_sem_extras_motor_recebe_extras_none(
            self, mock_origem, mock_pontos, mock_tabela, mock_converter,
            mock_atividades):
        mock_origem.return_value = self._origem()
        mock_pontos.return_value = ([LINHA_MOTOR], False, 1)
        mock_converter.return_value = ({}, [], [])
        mock_atividades.return_value = {
            'faixas': [(2400000, 2599999)], 'cnaes': [], 'categorias': [],
            'rotulo': 'indústrias metalúrgicas', 'reconhecidas': [],
            'nao_reconhecidas': [], 'fonte': 'kb', 'score': None,
        }

        plano = self._plano()
        plano.update({'atividades': ['indústrias metalúrgicas']})
        resultado = svc.consultar_proximidade(plano, conectar=_conectar)

        self.assertTrue(resultado['ok'])
        self.assertIsNone(mock_pontos.call_args.kwargs['extras'])
        self.assertFalse(resultado['filtros']['extras_ignorados'])

    @patch('chat.services.proximidade_service._tem_endereco',
           return_value=False)
    @patch(ALVO_CONVERTER)
    @patch(ALVO_TABELA_TOTAL, return_value=True)
    @patch(ALVO_PONTOS)
    @patch(ALVO_BUSCAR_PROXIMOS)
    @patch(ALVO_RESOLVER_ORIGEM)
    def test_coluna_ausente_sem_outro_filtro_cai_no_motor_comum(
            self, mock_origem, mock_buscar, mock_pontos, mock_tabela,
            mock_converter, mock_tem_endereco):
        mock_origem.return_value = self._origem()
        # tabela antiga (sem municipio) e, sem os extras, nao sobra filtro
        # seletivo para o motor de pontos (ValueError "sem filtro seletivo")
        mock_pontos.side_effect = [
            psycopg2.errors.UndefinedColumn('coluna municipio nao existe'),
            ValueError('sem filtro seletivo'),
        ]
        mock_buscar.return_value = ([LINHA_MOTOR], False, 1)
        mock_converter.return_value = (
            {'municipio': 8179}, ['município Joinville/SC'], [])

        resultado = svc.consultar_proximidade(self._plano(), conectar=_conectar)

        self.assertTrue(resultado['ok'])
        self.assertEqual(mock_pontos.call_count, 2)
        mock_buscar.assert_called_once()
        self.assertTrue(resultado['filtros']['extras_ignorados'])
        self.assertIn('tabela de pontos', resultado['resumo'])


class NaturezaAliasesTests(SimpleTestCase):
    """Siglas comuns (EIRELI/LTDA/SA) que nao estao na descricao oficial."""

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_eireli(self, mock_tabela):
        cur = FakeCursor(None, {'cd_nat_juridica': 2305,
                                'nat_juridica': 'Empresa Individual de '
                                'Responsabilidade Limitada'})
        codigo, _ = svc._resolver_natureza(cur, 'EIRELI')
        self.assertEqual(codigo, 2305)
        params = cur.executadas[1][1]
        self.assertEqual(sorted(params.values()), [
            '%EMPRESA%', '%INDIVIDUAL%', '%LIMITADA%',
            '%RESPONSABILIDADE%',
        ])

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_ltda(self, mock_tabela):
        cur = FakeCursor(None, {'cd_nat_juridica': 2062,
                                'nat_juridica': 'Sociedade Empresária '
                                'Limitada'})
        codigo, _ = svc._resolver_natureza(cur, 'LTDA')
        self.assertEqual(codigo, 2062)
        self.assertEqual(cur.executadas[1][1], {'p0': '%LIMITADA%'})

    @patch(ALVO_TEM_TABELA, return_value=True)
    def test_sa(self, mock_tabela):
        cur = FakeCursor(None, {'cd_nat_juridica': 2046,
                                'nat_juridica': 'Sociedade Anônima Aberta'})
        codigo, _ = svc._resolver_natureza(cur, 'S.A.')
        self.assertEqual(codigo, 2046)
        self.assertEqual(sorted(cur.executadas[1][1].values()),
                         ['%ANONIMA%', '%SOCIEDADE%'])
