# Página de manutenção

A página fica em `core/templates/core/manutencao.html` e é servida pelo
middleware `core/maintenance.py`, sem consultar banco nem views.

## Ativar

```bash
touch ~/cnpj_interface/MANUTENCAO
```

A próxima requisição já responde **HTTP 503** com a página.

Também é possível ativar por ambiente:

```bash
MANUTENCAO_ATIVA=1
```

Nesse caso é necessário reiniciar o serviço, e remover o arquivo não desativa
enquanto a variável estiver valendo.

## Desativar

```bash
rm ~/cnpj_interface/MANUTENCAO
```

A próxima requisição volta ao site normal.

## O que continua acessível

- `/health/`
- `/health/deep/`
- `/static/`
- `/media/`
- `/.well-known/`

Esses caminhos são necessários para health check, deploy e renovação TLS.

## Parâmetros

| Variável | Padrão |
|---|---|
| `MANUTENCAO_ATIVA` | vazio/0 |
| `MANUTENCAO_ARQUIVO` | `BASE_DIR/MANUTENCAO` |
| `MANUTENCAO_PAGINA` | `BASE_DIR/core/templates/core/manutencao.html` |

## Produção

O nginx continua apontando para o gunicorn; não é necessário alterar
`/etc/nginx`. Para atualizar a página, basta fazer o deploy normal.
