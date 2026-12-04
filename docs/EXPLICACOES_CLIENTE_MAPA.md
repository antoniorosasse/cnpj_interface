# Explicações para o cliente — mapa da Proximidade

Rascunho para virar texto de ajuda/tooltips dentro do produto. Não publicar
como está sem revisão comercial.

## 1. O que cada marcador significa

- **Pino de partida:** ponto de origem da busca.
- **Ponto escuro pequeno:** uma empresa com endereço localizado.
- **Anel escuro vazado:** uma empresa cuja coordenada é a referência média da
  rua, não do número exato.
- **Círculo verde com número:** várias empresas na mesma coordenada ou na mesma
  célula da grade do mapa.
- **Círculo laranja:** empresas sem endereço individualizado, agrupadas pelo
  centro do CEP.

## 2. Por que empresas aparecem agrupadas

O agrupamento é por **coordenada**, não por CEP.

Em cada nível de zoom o mapa usa uma grade:

- no zoom de rua, a célula é pequena e separa empresas próximas;
- no zoom afastado, a célula é maior e forma grupos.

Duas empresas entram no mesmo grupo quando a coordenada delas cai na mesma
célula. Isso normalmente acontece quando:

- estão no mesmo endereço ou prédio;
- compartilham a mesma coordenada de referência da rua;
- não têm endereço individualizado e usam o centro do CEP.

O número no círculo é a quantidade de empresas naquele ponto/célula. Clique
para abrir a lista completa no painel lateral.

## 3. De onde vem a coordenada

- **Endereço localizado:** coordenada do endereço no CNEFE 2022 (IBGE),
  casada com o CEP, logradouro e número da Receita.
- **Referência da rua:** quando o número exato não foi encontrado, usa a média
  dos endereços daquele logradouro no CEP.
- **Centro do CEP:** quando não há endereço utilizável; é a média dos endereços
  do CEP e pode ficar a centenas de metros do número real.
- **Divergência CNEFE:** há casos em que o próprio CNEFE posiciona o número em
  um ponto deslocado. O mapa mantém a coordenada da fonte e sinaliza quando a
  posição é aproximada; casos recorrentes serão tratados com fallback.

## 4. Distância

A distância mostrada é **em linha reta**, calculada a partir da coordenada do
endereço quando disponível; sem endereço, a partir do centro do CEP.

Ela **não é distância de rota** e não considera trânsito, barreiras ou vias.

## 5. Por que as áreas mudam ao afastar o mapa

Em escalas de 1 km, 500 m e 300 m o mapa usa uma grade agregada para responder
rápido em qualquer cidade, inclusive capitais densas.

- **1 km e 500 m:** concentração por área (grade pré-calculada);
- **300 m:** grupos de empresas e pontos de endereço;
- **ruas e zoom de detalhe:** grupos de endereço e pontos individuais.

Áreas agregadas não mostram empresas individuais: elas mostram a concentração.
Use o zoom de rua ou o painel para ver as empresas.

## 6. Busca dentro do raio

A busca por nome/CNPJ no mapa considera o **raio pesquisado**.

- só sugere empresas dentro do recorte;
- ao clicar na sugestão, abre exatamente aquele CNPJ, sem refazer busca por nome;
- o pino vermelho abre a ficha da empresa.

Se a empresa procurada estiver fora do raio, aumente o raio ou refaça a busca
com outra origem.

## 7. Filtros

Os filtros de situação, atividade, UF, capital e idade valem para o mapa e para
a lista. Quando o filtro é muito complexo, o mapa pode mostrar a concentração
agregada em vez dos pontos individuais; nesse caso use “Mostrar todas” na
página.

## 8. Atualização dos dados

A base é atualizada mensalmente a partir dos dados públicos da Receita
Federal, do CNEFE e dos CEPs. As coordenadas e os grupos são recalculados na
carga seguinte.

## 9. Limitações conhecidas

- endereço fiscal da Receita pode divergir do endereço comercial no Google
  Maps;
- CEP pode cobrir um trecho grande ou o município inteiro;
- CNEFE pode repetir coordenadas para vários estabelecimentos;
- empresa baixada/inapta continua aparecendo se o filtro permitir;
- posição aproximada é indicada no painel; não deve ser tratada como endereço
  exato para fins de rota ou entrega.
