import re
import time
import requests

from .constants import (
    DEBUG_MODE, LOKI_PORT, LOKI_SCHEME, LOKI_LOG_FILTER, LOKI_STREAM_LABELS,
    LOKI_LOOKBACK_SECONDS, LOKI_MAX_LINES, LOKI_TIMEOUT_SECONDS,
)


def _esc(value: str) -> str:
    return str(value).replace('\\', '\\\\').replace('"', '\\"')


def build_logql(labels: dict, log_filter: str) -> str | None:
    selectors = [f'{k}="{_esc(labels[k])}"' for k in LOKI_STREAM_LABELS if labels.get(k)]
    if not selectors:
        return None
    query = "{" + ", ".join(selectors) + "}"
    if log_filter:
        # case-insensitive (pega "error", "Error", "ERROR"); backticks evitam escape de aspas/barras
        query += f' |~ `(?i){re.escape(log_filter)}`'
    return query


def fetch_log_lines(labels: dict, annotations: dict | None = None) -> list[str]:
    """Consulta o Loki em instance:LOKI_PORT e retorna as últimas linhas que casam com o filtro."""
    annotations = annotations or {}
    instance = (labels.get('instance') or '').strip()
    if not instance:
        return []
    host = instance.split('://')[-1].split('/')[0].split(':')[0]
    log_filter = labels.get('log_filter') or annotations.get('log_filter') or LOKI_LOG_FILTER
    query = build_logql(labels, log_filter)
    if not query:
        if DEBUG_MODE:
            print(f"[DEBUG] Loki: sem labels de stream ({LOKI_STREAM_LABELS}) para montar a query")
        return []

    now_ns = int(time.time() * 1e9)
    params = {
        'query': query,
        'limit': LOKI_MAX_LINES,
        'direction': 'backward',
        'start': now_ns - LOKI_LOOKBACK_SECONDS * 10**9,
        'end': now_ns,
    }
    url = f"{LOKI_SCHEME}://{host}:{LOKI_PORT}/loki/api/v1/query_range"
    try:
        resp = requests.get(url, params=params, timeout=LOKI_TIMEOUT_SECONDS)
        resp.raise_for_status()
        entries = []
        for stream in resp.json().get('data', {}).get('result', []):
            entries.extend(stream.get('values', []))
        entries.sort(key=lambda e: int(e[0]), reverse=True)
        lines = [e[1].strip() for e in entries[:LOKI_MAX_LINES]]
        if DEBUG_MODE:
            print(f"[DEBUG] Loki: {url} query={query} -> {len(lines)} linha(s)")
        return lines
    except Exception as exc:
        if DEBUG_MODE:
            print(f"[DEBUG] Loki: falha ao consultar {url}: {exc}")
        return []
