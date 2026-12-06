# Relatório de bateria de testes — 05/12/2026

Ambiente local: `cnpj_interface`, Django 6.1.1, Python 3.13, PostgreSQL 18.
Produção: `busquecnpj.com.br` / `cnpj.service`, VPS `140.150.227.42`.

## Resumo executivo

| Frente | Resultado |
|---|---|
| SQL — listagens A | **16/16 OK** |
| SQL — agregações B | **7/8 OK** (B6 timeout) |
| SQL — filtros C | **8/10 OK** (C1 e C8 timeout) |
| Proximidade D/E | **32/32 sem exceção** (após correções) |
| Filtros novos L | **14/14 sem exceção** |
| Bateria automatizada core | **360 testes OK** |
| Bateria automatizada chat | **478 testes OK** |
| Exportação proximidade | **2 testes OK** |
| Régua do mapa | **OK** (1,49 km entre dois cliques) |

## Dados e produção

```text
c_mapa_pontos_cnae: 72.860.777 linhas
tamanho: 21 GB
índices: 5
cnpj.service: active
página /proximidade/: HTTP 200
mapa filtrado: HTTP 200
```

## Correções aplicadas

### 1. Capital social no motor de pontos

O filtro `capital_min` usava:

```sql
emp2.cnpj_basico = p.cnpj_completo::char(14)
```

Comparava CNPJ completo com `cnpj_basico`, então **sempre retornava zero**.
Agora usa a coluna materializada:

```sql
p.capital_social > %(capital_min)s
```

Resultado:

```text
E4 transportadoras PR, 10 km Curitiba, capital > 500 mil:
antes: 0 resultados / ~47 s
depois: 300 resultados / 1,3 s em produção
```

### 2. UF fora do WHERE do CNAE

A UF estava no mesmo `WHERE` do CNAE, fazendo o planner escolher
`(uf, latitude, longitude)` e varrer todo o bbox. Agora a UF é aplicada no
`COUNT` e no `SELECT` externo:

```text
E4: 1,3 s em produção
L10 clínicas Joinville, capital 100–500 mil: 76 resultados / 2,1 s
```

### 3. Publicação/restauração da VPS

A primeira publicação falhou porque a tabela da VPS estava no schema antigo.
A recuperação foi:

```text
colunas adicionadas na produção
72.860.777 linhas restauradas em 237 s
índices recriados
ANALYZE executado
```

O script `restaura_base_cnpj.sh` foi corrigido para fazer a migração de colunas
antes do restore.

## Bateria SQL detalhada

### A — Listagens: 16/16

Todos os casos A1–A16 executaram. Destaques:

- **A14** “Supermercados e padarias em Joinville/SC” agora retorna as três
  categorias: `1091102`, `4711302` e `4721102`. O SQL gerado contém
  `4711302`; a lista de 100 resultados inclui supermercados.
- **A15** “Naves espaciais em Marte” recusa corretamente, sem inventar CNAE.

### B — Agregações: 7/8

Falha:

- **B6** “Quantas empresas por município em Santa Catarina?” — timeout de 30 s
  no `GROUP BY` de `c_estabelecimentos` por município.

### C — Filtros: 8/10

Passam, entre outros: C10 “MEIs ativos em Joinville/SC” em ~2,1 s e
C5/C6 com idade/capital combinados.

Falham por timeout:

- **C1** capital > R$ 1 milhão em SC;
- **C8** metalúrgicas de SC ordenadas por capital.

As duas varrem `c_estabelecimentos` + `c_empresas` e estouram 30 s.
O plano precisa de índice/reescrita específica; não foi alterado nesta rodada.

## Proximidade e filtros novos

Casos D1–D11, E1–E11 e L1–L14 executaram sem exceção.

Destaques:

- D1: 1.682 indústrias em 10 km de Piçarras; 248 exibidas.
- D2: origem por endereço resolvida; 29 padarias; 20 exibidas.
- D3: clínicas Av. Paulista; 25.072 no raio; 15,6 s.
- D7: farmácias por CNPJ; 19 resultados; 23,3 s.
- E3/E4/E5/E6/E7/E8/E9/E10/E11 responderam.
- L1–L13 aplicaram município, Simples, MEI, natureza, porte, telefone, e-mail,
  sócio PJ, sócios, situação especial, filiais e capital.
- L11 (Bom Jesus sem UF) retornou 0 sem quebrar; precisa de desambiguação.
- L12 (cidade/natureza inexistente) ignorou o filtro inválido com aviso e não
  retornou 500.

## Interface/mapa

- Página `/proximidade/` com filtros: HTTP 200.
- Endpoint de grupos filtrados: HTTP 200.
- Régua: botão “Medir distância” ativado; dois cliques produziram
  `Distância em linha reta: 1,49 km`; botão “Limpar” apareceu.
- Tabela renderizada no painel.
- Abas, CSV/JSON, mobile, tema escuro e histórico **não foram percorridos
  manualmente nesta bateria**; a suíte automatizada cobre parte do backend.

## Testes automatizados

```text
python manage.py test core       -> 360 OK
python manage.py test chat       -> 478 OK
exportacao.tests_proximidade     -> 2 OK
```

## Pendências conhecidas

1. **B6, C1 e C8**: timeouts de 30 s; precisam de índice ou SQL alternativo.
2. **L11**: município repetido sem UF; definir regra de desambiguação.
3. **A14/C10**: passaram na bateria após a carga nova; manter regressão.
4. **UI G/F/H**: completar teste manual de abas, exportações, mobile e tema.
5. **H1**: o Chat agora aceita anônimo; o teste antigo de login obrigatório
   deve ser atualizado.

## Commits desta rodada

```text
cnpj_interface  e5b0f71 fix(proximidade): capital materializado e UF no filtro externo
cnpj_interface  f2755d8 test(filtros): blocos de teste dos novos filtros de perfil
ProjetoCargaDados 72a7a8e fix(publicacao): colunas novas antes do restore
Projetos        5ba5385 docs: recuperacao da publicacao dos pontos
```

---

# Addendum — análise de B6, C1 e C8 (06/12/2026)

## Diagnóstico

### B6 — agregação por município

O plano usava `Index Only Scan` em
`idx_estab_uf_mun_cnae_matriz`, mas fazia **570.698 heap fetches** porque as
páginas de `c_estabelecimentos` ainda não estavam all-visible depois da carga.
Isso levava ~28 s.

### C1 — capital > R$ 1 milhão em SC

O plano começava pelo índice de capital de `c_empresas` e fazia lookup
aleatório em `c_estabelecimentos`; eram ~13 mil buscas por CNPJ, cada uma
trazendo a linha inteira do heap.

### C8 — metalúrgicas de SC por capital

O plano varria o índice de CNAE (42.838 linhas) e fazia um lookup de
`c_empresas` por linha. O custo estava no heap fetch aleatório das duas
tabelas.

## Alternativas avaliadas

1. **Só reescrever o SQL** para materializar a lista de CNPJs antes do join:
   reduz o custo, mas não elimina o heap fetch e exige mexer no gerador para
   cada padrão de pergunta.
2. **Só VACUUM**: resolve B6, mas não C1/C8.
3. **Índices de cobertura** nas duas tabelas + VACUUM: melhor resultado e
   beneficia qualquer SQL que faça lookup por `cnpj_basico`.

## Implementação feita — somente no banco local

Arquivo: `ProjetoCargaDados/scripts/indices_chat_performance.sql`

```sql
CREATE INDEX idx_empresas_cnpj_capital_razao
  ON c_empresas (cnpj_basico)
  INCLUDE (capital_social, razao_social);

CREATE INDEX idx_estab_cnpj_cover
  ON c_estabelecimentos (cnpj_basico)
  INCLUDE (cnpj_ordem, cnpj_dv, uf, cd_matriz_filial,
           nm_fantasia, municipio, cnae_principal);

VACUUM (ANALYZE) c_estabelecimentos;
ANALYZE c_empresas;
```

## Resultado local

| Caso | Antes | Depois |
|---|---:|---:|
| B6 | ~28 s / timeout | **0,33 s** |
| C1 | ~26 s / timeout | **0,17 s** |
| C8 | ~41 s / timeout | **0,63 s** |

## Produção

Nada foi aplicado em produção nesta etapa. A VPS continua com os índices
anteriores; os três casos só devem ser liberados depois de:

1. aprovar a criação dos dois índices de cobertura;
2. rodar em janela de manutenção;
3. rodar `VACUUM (ANALYZE)` em `c_estabelecimentos`;
4. repetir B6/C1/C8 e comparar tempos.
