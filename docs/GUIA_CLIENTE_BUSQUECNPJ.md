# Guia do cliente — BusqueCNPJ

**Status:** rascunho para revisão comercial. Serve de base para a ajuda dentro
do produto (Empresas, Chat IA e Proximidade) e para respostas de suporte.
**Público:** cliente final e equipe de atendimento.
**Não publicar como está sem revisão de produto/comercial.**

---

## 1. O que é o BusqueCNPJ

O BusqueCNPJ é uma ferramenta de prospecção B2B sobre a base pública de
empresas brasileiras. Permite:

- pesquisar empresas por razão social, nome fantasia, CNPJ, CNAE, UF, cidade,
  situação cadastral, Simples, MEI e porte;
- ver a ficha cadastral e os estabelecimentos de uma empresa;
- buscar empresas por proximidade a partir de um endereço, empresa ou
  coordenada;
- consultar a base em linguagem natural pelo Chat IA;
- exportar resultados em CSV/JSON, conforme o plano/limite do cliente.

A base combina dados públicos da Receita Federal com CNEFE/IBGE (endereços) e
CEPs. A atualização é mensal.

---

## 2. Empresas

### 2.1 Busca e filtros

A página **Empresas** permite combinar:

- razão social;
- nome fantasia;
- CNPJ (parcial ou completo);
- UF;
- cidade;
- situação cadastral (ativa, baixada, suspensa, inapta, nula);
- Simples Nacional;
- MEI;
- porte;
- CNAE.

Os filtros podem ser combinados. A lista é paginada e ordenada por CNPJ ou
razão social.

### 2.2 Ficha da empresa

A ficha mostra, entre outros:

- razão social e nome fantasia;
- CNPJ;
- situação cadastral e data da situação;
- data de abertura;
- porte, Simples e MEI;
- capital social;
- CNAE principal e secundários;
- endereço e contatos;
- sócios;
- filiais e matriz.

Também oferece:

- **Baixar dossiê em PDF**;
- **Maps pelo endereço**;
- **Maps pelo nome**;
- WhatsApp, quando o telefone parece celular.

### 2.3 Endereço fiscal × endereço comercial

O endereço da Receita é **fiscal**. Ele pode divergir do endereço comercial
usado no Google Maps e em outros mapas.

Por isso existem dois links:

- **Maps pelo endereço:** usa rua, número, bairro, município e UF;
- **Maps pelo nome:** busca o estabelecimento pelo nome e município.

Nenhum dos dois é garantia de posição exata; são ferramentas de apoio.

### 2.4 Exportação

A exportação em CSV/JSON respeita o plano, o saldo de créditos e os limites de
uso. Pessoas não autenticadas recebem apenas uma amostra. O arquivo completo
deve ser usado conforme o contrato do cliente.

---

## 3. Chat IA

### 3.1 O que o Chat faz

O Chat IA recebe perguntas em português e monta consultas sobre a base. Ele
pode responder perguntas como:

- “Quantas padarias ativas existem em Joinville?”
- “Liste as metalúrgicas de Caxias do Sul.”
- “Encontre confecções ativas em um raio de 10 km de Piçarras.”
- “Quais são as maiores empresas de Curitiba por capital social?”

Quando a pergunta envolve localização, o Chat usa o mesmo motor de proximidade
do mapa.

### 3.2 Resultado

Cada resposta pode ter:

- texto explicativo;
- SQL utilizado;
- tabela de resultados;
- gráfico, quando aplicável;
- exportação CSV/JSON;
- painel lateral com os resultados da conversa.

O Chat não altera a base. As consultas são somente de leitura.

### 3.3 Limitações

- a interpretação é automática e pode precisar de reformulação;
- perguntas muito vagas podem receber esclarecimento;
- “perto de” depende de uma origem e de um raio informados ou inferidos;
- distâncias são em linha reta, não de rota;
- a resposta reflete a base carregada no mês, não dados em tempo real;
- o Chat não substitui análise contábil, jurídica ou de crédito.

### 3.4 Acesso e histórico

O Chat pode ser usado sem login. Nesse caso, a conversa fica vinculada à sessão
do navegador. Ao criar conta e entrar, o cliente passa a ver o histórico da
própria conta.

O uso do Chat é contado conforme o plano e os limites de consulta.

---

## 4. Proximidade

### 4.1 Como a busca funciona

A origem pode ser:

- um endereço;
- uma empresa;
- uma coordenada;
- um município.

A busca retorna empresas dentro de um raio, com distância em **linha reta**.
Ela não considera rota, trânsito, rio, rodovia ou tempo de deslocamento.

### 4.2 Origem por endereço

A ferramenta aceita logradouro, número, bairro e cidade/UF. O número é usado
como referência, mas a base trabalha com coordenadas de endereço/CEP; em ruas
longas a coordenada pode ser aproximada.

### 4.3 Marcadores do mapa

| Símbolo | Significado |
|---|---|
| Pino teal (alfinete de geolocalização) | ponto de partida da busca |
| Círculo tracejado teal | o raio pesquisado |
| Área **laranja** (translúcida, tamanho pela densidade) | concentração de empresas por área — é uma grade de calor, **não** são empresas individuais |
| Bolha **âmbar** com número | empresas **sem endereço exato**, agrupadas pelo centro do CEP; o número é a quantidade |
| Bolha **verde** com número | empresas agrupadas na mesma coordenada (endereço); o número é a quantidade |
| Ponto **verde-escuro** | uma única empresa com endereço localizado |
| Anel **vazado escuro** | uma única empresa com referência da rua (não o número exato) |

Clicar numa bolha abre o painel lateral com a lista de empresas daquele ponto.
Clicar numa área laranja abre a consulta de empresas naquele local (raio de
1 km), em nova aba.

### 4.4 Por que empresas aparecem agrupadas

O agrupamento é por **coordenada**, não por CEP.

Em cada nível de zoom o mapa usa uma grade. Duas empresas entram no mesmo
grupo quando suas coordenadas caem na mesma célula. Isso normalmente acontece
quando:

- estão no mesmo endereço ou prédio;
- compartilham a mesma coordenada de referência de rua;
- não têm endereço individualizado e usam o centro do CEP.

O número no círculo é a quantidade de empresas naquele ponto/célula. Clique
para abrir o painel lateral com a lista.

### 4.5 Zoom e nível de detalhe

- **1 km / 500 m:** concentração por área (grade agregada);
- **300 m:** grupos de empresas e pontos de endereço;
- **ruas e zoom de detalhe:** grupos de endereço e pontos individuais;
- **áreas laranjas:** concentração por área, não empresas individuais.

A mudança de zoom pode alterar a forma de apresentação, mas o recorte do raio
pesquisado é mantido.

### 4.6 De onde vem a coordenada

- **Endereço localizado:** CNEFE/IBGE, casado com CEP, logradouro e número.
- **Referência da rua:** média dos endereços do logradouro no CEP.
- **Centro do CEP:** média dos endereços do CEP; pode ficar a centenas de
  metros do número real.
- **Divergência CNEFE:** quando a própria fonte posiciona o número em local
  divergente, o mapa mantém a coordenada da fonte e sinaliza aproximação;
  casos recorrentes podem receber fallback.

### 4.7 Busca por nome/CNPJ dentro do raio

A busca do mapa considera o raio pesquisado:

- só sugere empresas dentro do recorte;
- ao clicar em uma sugestão, abre exatamente aquele CNPJ;
- o pino vermelho abre a ficha da empresa.

Se a empresa estiver fora do raio, aumente o raio ou refaça a busca com outra
origem.

### 4.8 Filtros

Os filtros de situação, atividade, UF, capital e idade valem para a lista e
para o mapa. Em filtros muito complexos, o mapa pode mostrar concentração
agregada em vez de pontos individuais; use “Mostrar todas” na página.

### 4.9 Limitações

- distância é em linha reta, não de rota;
- CEP pode cobrir trecho grande ou município inteiro;
- CNEFE pode repetir coordenadas para vários estabelecimentos;
- endereço fiscal pode divergir do endereço comercial;
- posição aproximada é sinalizada e não deve ser usada como endereço exato
  para entrega ou rota.

### 4.10 Quantidades mostradas

- **Lista:** 20 empresas por página, com paginação.
- **Mapa:** até **2.000** empresas são carregadas automaticamente. Quando o
  recorte tem mais, aparece o botão **“Mostrar todas no mapa”**, que carrega
  até **30.000**.
- **Zoom de rua (pontos de endereço):** até **500** pontos por visão.
- **Zoom afastado (áreas de concentração):** até **2.000** células da grade.
- **Chat:** mostra a quantidade pedida na pergunta (ex.: “10 padarias” → 10),
  até o limite de 248 por padrão. O raio no chat vai até **50 km**; acima
  disso ele pede para refinar (UF ou raio menor).
- **Matriz e filiais:** o mapa e a lista mostram estabelecimentos. A opção
  “somente matrizes” restringe o resultado à matriz da empresa.

---

## 5. Contadores, limites e créditos

- **Empresas:** cada consulta de lista é contada conforme o plano.
- **Proximidade:** cada consulta de raio é contada conforme o plano.
- **Chat:** cada pergunta é contada conforme o plano.
- **Exportação:** consome créditos conforme a quantidade de linhas.

Os limites podem ser globais, por usuário ou por IP. Staff e administradores
podem ter limites próprios. O contador não bloqueia quem tem limite ilimitado,
mas continua registrando o uso.

---

## 6. Privacidade e uso responsável

- A base é pública; o sistema não acessa dados privados de terceiros.
- Dados de contato e endereço devem ser usados conforme a LGPD e o contrato.
- Não use a ferramenta para assédio, spam ou enriquecimento ilegal de dados.
- Exportações e consultas ficam registradas para auditoria e controle de uso.
- O login é pessoal; não compartilhe credenciais.

---

## 7. Atualização dos dados

A base é atualizada mensalmente a partir dos arquivos públicos da Receita
Federal, do CNEFE e dos CEPs. A carga inclui:

1. empresas e estabelecimentos;
2. CNAEs, municípios e CEPs;
3. endereços CNEFE;
4. totais por CEP;
5. tabelas agregadas do mapa;
6. tiles pré-calculados de 1 km/500 m.

Os dados refletem a competência do arquivo carregado, não alterações
cadastrais feitas depois.

---

## 8. Textos sugeridos para ajuda dentro do produto

### 8.1 Marcadores

> Pino teal = ponto de partida. Área laranja = concentração por área (não são
> empresas individuais). Bolha com número = grupo de empresas: âmbar quando o
> agrupamento é pelo centro do CEP, verde quando há endereço. Ponto escuro =
> uma empresa com endereço localizado; anel vazado = referência da rua.

### 8.2 Grupos

> O número no círculo é a quantidade de empresas naquele ponto ou célula do
> mapa. Clique para ver a lista.

### 8.3 Distância

> A distância é em linha reta, calculada pela coordenada do endereço ou pelo
> centro do CEP. Não é distância de rota.

### 8.4 Coordenada aproximada

> A posição é aproximada. O endereço fiscal pode divergir do endereço
> comercial, e o CEP pode cobrir uma área grande.

### 8.5 Áreas

> As áreas mostram concentração de empresas em uma grade. Elas não são
> empresas individuais; aproxime para ver os pontos.

### 8.6 Chat

> O Chat consulta a base pública em linguagem natural. A resposta reflete os
> dados do mês carregado e pode precisar de ajuste na pergunta.

---

## 9. Perguntas frequentes

**Por que a empresa não aparece no mapa?**
Pode estar fora do raio, sem coordenada utilizável ou em área em que o CEP é
genérico. Verifique o raio, a origem e os filtros.

**Por que várias empresas aparecem no mesmo ponto?**
Porque compartilham a mesma coordenada, referência de rua ou centro de CEP.

**Por que a posição não é a rua exata?**
O endereço da Receita é fiscal e a coordenada pode ser aproximada; veja o aviso
no painel.

**A distância considera o trajeto?**
Não. É linha reta.

**Os dados são em tempo real?**
Não. A base é mensal.

**Preciso de login para consultar?**
Empresas, Proximidade e Chat podem ser usados sem login, com os limites do
plano. O histórico do Chat fica na sessão; ao entrar, fica na conta.

---

## 10. Pendências deste documento

- revisar linguagem com o comercial;
- definir o que será texto de ajuda, tooltip ou página de FAQ;
- incluir prints/screenshots atualizados;
- validar limites e créditos com o modelo comercial;
- transformar os textos da seção 8 em componentes da interface.
