# Blocos de teste — filtros novos do mapa e do Chat

Complemento à matriz de testes existente. Objetivo: cobrir os campos
materializados em `c_mapa_pontos_cnae` e o contrato Chat/página/mapa/exportação.

Campos cobertos:

```text
municipio, op_simples, op_mei, nat_juridica, porte_empresa,
capital_social (faixa), dt_ini/idade, tem_telefone, tem_email,
tem_socio_pj, qtd_socios, tem_sit_esp, qtd_filiais
```

## J. Página/Lista — filtros de perfil

| ID | Ação | Esperado |
|---|---|---|
| J1 | Filtrar por município Joinville (TOM 8179) | Só estabelecimentos de Joinville |
| J2 | Município + atividade + situação ativa | Combinação aplicada e total coerente |
| J3 | Simples = S | Só optantes; total > 0 em cidade com Simples |
| J4 | Simples = N | Só não optantes |
| J5 | MEI = S | Só MEI; não confundir com Simples |
| J6 | MEI = N | Só não MEI |
| J7 | Natureza jurídica = Sociedade Limitada (2062) | Só naturezas 2062 |
| J8 | Natureza por código (2062) e por texto | Mesmo resultado |
| J9 | Porte = ME / EPP / Demais | Grupos distintos e coerentes |
| J10 | Capital mínimo e máximo | Faixa aplicada; sem resultados fora |
| J11 | Com telefone | Só `tem_telefone = true` |
| J12 | Com e-mail | Só `tem_email = true` |
| J13 | Com sócio PJ | Só `tem_socio_pj = true` |
| J14 | Faixa de quantidade de sócios (ex.: 2 a 5) | Só empresas no intervalo |
| J15 | Com situação especial | Só `tem_sit_esp = true` |
| J16 | Com filiais | Só `qtd_filiais > 0` |
| J17 | Cidade + Simples + MEI + porte + telefone | Combinação completa; total e rótulos |
| J18 | Filtro impossível (cidade + natureza + faixa) | Retorna 0 sem erro 500 |
| J19 | Limpar filtros | Volta ao recorte sem filtros |
| J20 | Paginação com filtros novos | Filtros preservados na URL e nas páginas |

## K. Mapa — grupos, detalhes e performance

| ID | Ação | Esperado |
|---|---|---|
| K1 | Abrir mapa com cidade + atividade | Grupos renderizam |
| K2 | Aplicar Simples e arrastar o mapa | Grupos não desaparecem |
| K3 | Aplicar MEI e mudar 500 m → 300 m | Grupo estável; sem corte de pontos |
| K4 | Cidade + Simples + telefone | Contagem do círculo = quantidade no painel |
| K5 | Clicar em grupo > 1 | Painel abre com todas as empresas da célula |
| K6 | Filtrar cidade e clicar no pino de origem CNPJ | “Abrir ficha” funciona |
| K7 | Ponto fora do raio | Não aparece no mapa nem no total |
| K8 | Zoom 1 km / 500 m | Camada agregada sem erro |
| K9 | Zoom 300 m | Grupos de endereço com filtros de perfil |
| K10 | CEP genérico + município + Simples | Grupo não volta ao centro do CEP se houver endereço |
| K11 | Medir distância | Ativar “Medir distância”, clicar em dois pontos, ver reta e km |
| K12 | Arrastar mapa com filtros e aguardar | Nova resposta substitui a anterior sem loop |

## L. Chat — filtros de perfil na proximidade

| ID | Pergunta | Esperado |
|---|---|---|
| L1 | Padarias ativas em Joinville com Simples | `simples=S`, UF/cidade corretos |
| L2 | MEIs ativos em Joinville a 5 km | `mei=S` + situação ativa |
| L3 | Sociedades limitadas ativas em Joinville | Natureza 2062 |
| L4 | Clínicas em Joinville com telefone | `tem_telefone` |
| L5 | Clínicas em Joinville com e-mail e sócio PJ | Dois filtros simultâneos |
| L6 | Empresas de Joinville com mais de 5 sócios | `socios_min` |
| L7 | Empresas com situação especial em SC | `sit_esp` |
| L8 | Empresas de Joinville com filiais | `qtd_filiais > 0` |
| L9 | Padarias de Joinville com MEI=N e Simples=S | Combinação |
| L10 | Capital entre 100 mil e 500 mil + cidade | `capital_min` + `capital_max` |
| L11 | Município repetido (Bom Jesus) sem UF | Pede/assume desambiguação sem quebrar |
| L12 | Cidade/natureza inexistente | Filtro ignorado com aviso, sem 500 |
| L13 | Link “Abrir consulta neste ponto” | URL preserva os filtros novos |
| L14 | Exportação do Chat | CSV/JSON mantém os filtros de perfil |

## M. Exportação

| ID | Ação | Esperado |
|---|---|---|
| M1 | Exportar lista com município + Simples | Arquivo e total coerentes |
| M2 | Exportar mapa filtrado | Filtros não são perdidos |
| M3 | Exportar consulta do Chat com perfil | `_exportar_chat_proximidade` propaga filtros |
| M4 | Nome de coluna novo na exportação | Cabeçalho e valores legíveis |
| M5 | Filtros inválidos | Exportação recusa com mensagem, sem 500 |

## N. Regressão e performance

| ID | Ação | Esperado |
|---|---|---|
| N1 | Contagem total da tabela | 72.860.777 linhas |
| N2 | Índice único de CNPJ | Sem duplicatas |
| N3 | Consulta Joinville + CNAE + Simples | < 2 s com cache aquecido |
| N4 | Mapa 500 m + cidade + perfil | < 3 s e grupos espalhados |
| N5 | Carga em uma varredura | ≈ 35–45 min + índices |
| N6 | `precalcular_pontos_cnae --status` | Contagens por UF coerentes |
| N7 | A14 (supermercados + padarias) | As duas categorias devem aparecer |
| N8 | C10 (MEIs ativos em Joinville) | Resposta em < 30 s |
| N9 | H1 atualizado | Chat anônimo deve abrir; login não é obrigatório |

## Gaps já conhecidos nesta rodada

- **A14**: “supermercados e padarias” não está trazendo as duas categorias na
  mesma resposta.
- **C10**: “MEIs ativos em Joinville” estourou o timeout de 30 s; repetir e
  medir o plano SQL.
- **H1** mudou: o Chat agora aceita acesso anônimo; o teste antigo de
  redirecionamento para login não vale mais.
- **Régua de distância**: o mapa já tem o botão “Medir distância”; falta apenas
  teste manual/automatizado de dois cliques.

## Automação já adicionada

`core/tests_proximidade_filtros.py`:

- parse de município, Simples, MEI, natureza, porte;
- flags de telefone/e-mail/sócio PJ/situação especial/filiais;
- intervalo de sócios invertido;
- capital máximo;
- parâmetros vazios não marcam o recorte como filtrado;
- presença dos campos no formulário.

`chat/tests/test_planner.py` e `test_proximidade_service.py`:

- normalização dos 12 campos;
- conversão município/natureza;
- extras no link/resumo;
- fallback seguro de compatibilidade;
- exportação do Chat com filtros.
