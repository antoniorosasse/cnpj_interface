#!/bin/bash
# ============================================================
# snapshot_perf.sh — coleta horaria de performance do PG
# ============================================================
# Le o pg_stat_statements (somente leitura) e anexa o top 100
# queries por total_exec_time num TSV em /home/neto/logs/.
# Nao cria tabela nem escreve no bancocnpj.
#
# Colunas: ts, queryid, calls, total_ms, mean_ms, max_ms, rows,
#          shared_blks_read, shared_blks_hit,
#          shared_blk_read_ms, shared_blk_write_ms, query
#
# Os tempos de I/O (shared_blk_read/write_ms) so preenchem quando
# track_io_timing=on (superuser). Sem ele ficam 0, mas calls/tempos
# de execucao e leitura de blocos continuam valendo.
#
# Snapshots sao cumulativos (pg_stat_statements): para analisar uma
# janela, o delta de calls/total_ms entre duas linhas com o mesmo
# queryid e o consumo do periodo.
#
# Crescimento: ~100 linhas/hora (~720 KB/dia). Rotacionar quando quiser.
#
# Se pg_stat_statements nao estiver instalado, sai em silencio (exit 0):
# o cron pode ficar ligado que a coleta comeca quando a extensao entrar.
#
# Uso: cron horario (0 * * * *).
# ============================================================
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
export ENV_FILE="$REPO_DIR/.env"
VENV_PY="$REPO_DIR/venv/bin/python"

# O .env e' python-dotenv (valores com &, $, * e/ou aspas): le com Python,
# nao com `source` (que quebra nos caracteres especiais do .env local).
eval "$("$VENV_PY" - <<'PY'
from dotenv import dotenv_values
import os
vals = dotenv_values(os.environ['ENV_FILE'])
for k in ('PG_HOST', 'PG_PORT', 'PG_USER', 'PG_PASSWORD', 'PG_DB'):
    v = vals.get(k)
    if v:
        print(f"export {k}={v!r}")
PY
)"
export PGPASSWORD="$PG_PASSWORD"
H="${PG_HOST:-localhost}"; U="$PG_USER"; D="$PG_DB"
PORT="${PG_PORT:-5432}"
SAIDA="/home/neto/logs/perf_statements.tsv"

# Extensao instalada? Se nao, nao coleta (evita erro no cron).
if [ "$(psql -h "$H" -p "$PORT" -U "$U" -d "$D" -Atc "SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements'" 2>/dev/null)" != "1" ]; then
    exit 0
fi

mkdir -p "$(dirname "$SAIDA")"
if [ ! -f "$SAIDA" ]; then
    printf 'ts\tqueryid\tcalls\ttotal_ms\tmean_ms\tmax_ms\trows\tshared_blks_read\tshared_blks_hit\tshared_blk_read_ms\tshared_blk_write_ms\tquery\n' > "$SAIDA"
fi

psql -h "$H" -p "$PORT" -U "$U" -d "$D" -At -F $'\t' <<'SQL' >> "$SAIDA"
SELECT to_char(now(), 'YYYY-MM-DD HH24:MI:SS'),
       queryid, calls,
       round(total_exec_time::numeric, 2),
       round(mean_exec_time::numeric, 2),
       round(max_exec_time::numeric, 2),
       rows,
       shared_blks_read, shared_blks_hit,
       round(shared_blk_read_time::numeric, 2),
       round(shared_blk_write_time::numeric, 2),
       left(regexp_replace(query, E'[\\n\\t]+', ' ', 'g'), 500)
FROM pg_stat_statements
WHERE query NOT ILIKE '%pg_stat_statements%'
  AND calls > 0
ORDER BY total_exec_time DESC
LIMIT 100;
SQL
