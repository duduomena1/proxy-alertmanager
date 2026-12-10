from flask import Flask, request
import os
import json
from datetime import datetime, timezone

from .constants import ALERT_CONFIGS, APP_PORT, DEBUG_MODE, SEVERITY_LEVELS, ALERT_DEDUP_ENABLED, ALERT_COOLDOWN_SECONDS, ALERT_CACHE_MAX
from .constants import CONTAINER_ALWAYS_NOTIFY_ALLOWLIST
from .constants import CONTAINER_SUPPRESS_REPEATS
from .constants import PORTAINER_MONITOR_ONLY_SOURCE
from .capacity import capacity_lines, CAPACITY_ANNOTATIONS
from .dedupe import TTLCache, build_alert_fingerprint
from .utils import format_timestamp, extract_metric_value_enhanced, format_metric_value, _is_meaningful
from .enrichment import extract_real_ip_and_source, build_server_location
from .detection import detect_alert_type, get_severity_level, get_severity_config, is_container_alert
from .formatters import extract_container_info, format_container_alert
from .portainer import portainer_client
from .loki import fetch_log_lines
from .constants import LOKI_FETCH_LOGS
from .portainer_monitor import start_portainer_monitor
from .services import send_discord_payload
from .suppression import ContainerSuppressor, compute_state, build_container_key


def create_app():
    app = Flask(__name__)
    dedupe_cache = TTLCache(ttl_seconds=ALERT_COOLDOWN_SECONDS, max_size=ALERT_CACHE_MAX)
    container_suppressor = ContainerSuppressor()

    @app.route('/health', methods=['GET'])
    def health():
        return {'status': 'ok', 'service': 'grafana-discord-proxy'}, 200

    @app.route('/alert', methods=['POST'])
    def alert():
        try:
            data = request.json
            if DEBUG_MODE:
                _al = data.get('alerts', []) if isinstance(data, dict) else []
                _desc = ", ".join(f"{a.get('labels', {}).get('alertname', '?')}[{a.get('status', '?')}]" for a in _al)
                print(f"[DEBUG] 📥 Grafana: {len(_al)} alerta(s) recebido(s): {_desc}")

            if 'alerts' in data and len(data['alerts']) > 0:
                return handle_grafana_alert(data)

            return handle_legacy_alert(data)
        except Exception as e:
            if DEBUG_MODE:
                print(f"[ERROR] {str(e)}")
            return f'Error: {str(e)}', 500

    try:
        start_portainer_monitor(dedupe_cache)
    except Exception as exc:
        if DEBUG_MODE:
            print(f"[DEBUG] Falha ao iniciar PortainerMonitor: {exc}")

    @app.route('/alert_minimal', methods=['POST'])
    def alert_minimal():
        try:
            if request.is_json:
                data = request.json
                text_content = data.get('message', str(data))
            else:
                text_content = request.get_data(as_text=True)

            if DEBUG_MODE:
                print(f"[DEBUG] Received minimal template data: {repr(text_content[:500])}...")

            alerts = parse_minimal_template_data(text_content)

            if alerts:
                if DEBUG_MODE:
                    print(f"[DEBUG] Processados {len(alerts)} alertas dos templates minimalistas")
                    for alert in alerts:
                        print(f"[DEBUG] - {alert['alert_type']}: {alert['host_info']['ip']} = {alert['metric_value']}")

                message = format_enhanced_alert_message(alerts)
                resp = send_discord_payload(content=message)
                return '', resp.status_code
            else:
                resp = send_discord_payload(content=f"📢 **ALERTA RECEBIDO**\n```\n{text_content}\n```")
                return '', resp.status_code

        except Exception as e:
            if DEBUG_MODE:
                print(f"[DEBUG] Erro ao processar template minimal: {e}")

            resp = send_discord_payload(content=f"⚠️ **ALERTA** (processamento simplificado)\n```\n{request.get_data(as_text=True)}\n```")
            return '', resp.status_code
    
    @app.route('/alert_hetrix', methods=['POST'])
    def alert_hetrix():
        try:
            data = request.get_json(silent=True) or {}
            if DEBUG_MODE:
                print(f"[DEBUG] Received Hetrix data: {data}")

            monitor_name = data.get('monitor_name') or 'Monitor não identificado'
            monitor_status = (data.get('monitor_status') or '').lower()

            if monitor_status == 'online':
                severity_key = 'hetrix_up'
            elif monitor_status == 'offline':
                severity_key = 'hetrix_down'
            else:
                severity_key = 'hetrix_default'

            severity_config = SEVERITY_LEVELS.get(severity_key, SEVERITY_LEVELS.get('hetrix_default'))
            status_label = severity_config['label'] if monitor_status in ('online', 'offline') else (data.get('monitor_status') or 'DESCONHECIDO').upper()

            content = (
                f"{severity_config['emoji']} **ALERTA HETRIX** - `{monitor_name}`\n\n"
                f"**Status:** `{status_label}`"
            )

            embed = {
                "color": severity_config['color'],
                "fields": [
                    {
                        "name": "📡 HetrixTools",
                        "value": f"**Monitor:** {monitor_name}\n**Status:** {status_label}",
                        "inline": False,
                    }
                ],
            }
            if severity_config.get('gif'):
                embed["image"] = {"url": severity_config['gif']}

            resp = send_discord_payload(content=content, embeds=[embed])
            return '', resp.status_code
        except Exception as e:
            if DEBUG_MODE:
                print(f"[ERROR] Hetrix alert error: {str(e)}")
            return f'Error: {str(e)}', 500

    @app.route('/alert_uptimekuma', methods=['POST'])
    def alert_uptimekuma():
        try:
            data = request.get_json(force=True, silent=True) or {}
            if not data:
                raw = request.get_data(as_text=True)
                if DEBUG_MODE:
                    print(f"[DEBUG] Received Uptime Kuma data: {data}")
                try:
                    data = json.loads(raw) if raw else{}
                except Exception:
                    data = {}

            if DEBUG_MODE:
                print(f"[DEBUG] Received Uptime Kuma data: {data}")

            message = data.get('message') or 'Sem mensagem informada'

            # Uptime Kuma (webhook padrão) envia opcionalmente heartbeat/monitor;
            # usamos para deixar o alerta mais rico, mas sem depender deles.
            heartbeat = data.get('heartbeat') or {}
            monitor = data.get('monitor') or {}
            monitor_name = monitor.get('name') if isinstance(monitor, dict) else None
            status_value = heartbeat.get('status') if isinstance(heartbeat, dict) else None

            if status_value == 1:
                severity_key = 'uptimekuma_up'
            elif status_value == 0:
                severity_key = 'uptimekuma_down'
            else:
                severity_key = 'uptimekuma_default'

            severity_config = SEVERITY_LEVELS.get(severity_key, SEVERITY_LEVELS.get('uptimekuma_default'))

            title = f"{severity_config['emoji']} **ALERTA UPTIME KUMA**"
            if monitor_name:
                title += f" - `{monitor_name}`"

            content_lines = [
                title,
                "",
                f"**Status:** `{severity_config['label']}`",
                f"**Mensagem:** {message}",
            ]
            if heartbeat.get('time'):
                content_lines.append(f"**Hora:** `{format_timestamp(heartbeat.get('time'))}`")
            content = "\n".join(content_lines)

            embed = {
                "color": severity_config['color'],
                "fields": [
                    {
                        "name": "📡 Uptime Kuma",
                        "value": f"**Status:** {severity_config['label']}\n**Mensagem:** {message}",
                        "inline": False,
                    }
                ],
            }
            if severity_config.get('gif'):
                embed["image"] = {"url": severity_config['gif']}

            resp = send_discord_payload(content=content, embeds=[embed])
            return '', resp.status_code
        except Exception as e:
            if DEBUG_MODE:
                print(f"[ERROR] Uptime Kuma alert error: {str(e)}")
            return f'Error: {str(e)}', 500

    @app.route('/dedupe/reset/loki', methods=['POST'])
    def reset_loki_dedupe():
        """Limpa só o cooldown de dedupe dos alertas Loki (chaves 'loki|...').
        Se DEDUPE_RESET_TOKEN estiver definido, exige o header X-Reset-Token."""
        token = os.getenv('DEDUPE_RESET_TOKEN', '')
        if token and request.headers.get('X-Reset-Token') != token:
            return 'Unauthorized', 401
        removed = dedupe_cache.clear(prefix='loki|')
        if DEBUG_MODE:
            print(f"[DEBUG] 🧹 Dedupe Loki resetado: {removed} entrada(s) removida(s)")
        return {'status': 'ok', 'removed': removed}, 200

    @app.route('/alert_loki', methods=['POST'])
    def alert_loki():
        """Recebe alertas do Loki Ruler (Alertmanager API v2: lista de alertas)
        ou no formato webhook ({"alerts": [...]})."""
        try:
            data = request.get_json(force=True, silent=True)
            if isinstance(data, dict):
                alerts = data.get('alerts') or []
            elif isinstance(data, list):
                alerts = data
            else:
                alerts = []

            if DEBUG_MODE:
                names = ", ".join(a.get('labels', {}).get('alertname', '?') for a in alerts)
                print(f"[DEBUG] 📥 Loki: {len(alerts)} alerta(s) recebido(s): {names}")
                for a in alerts:
                    print(f"[DEBUG] Loki labels={json.dumps(a.get('labels', {}), ensure_ascii=False)[:800]} annotations={json.dumps(a.get('annotations', {}), ensure_ascii=False)[:1500]}")

            if not alerts:
                return 'Nenhum alerta no payload', 400

            severity_map = {'critical': 'high', 'error': 'high', 'warning': 'medium', 'warn': 'medium'}
            sent = 0
            for alert in alerts:
                labels = alert.get('labels', {}) or {}
                annotations = alert.get('annotations', {}) or {}
                alertname = labels.get('alertname', 'Alerta Loki')

                status = (alert.get('status') or '').lower()
                if not status:
                    ends_at = alert.get('endsAt') or ''
                    status = 'resolved' if ends_at and not ends_at.startswith('0001') and ends_at < datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S') else 'firing'
                is_firing = status == 'firing'

                level = severity_map.get(str(labels.get('severity', '')).lower(), 'low') if is_firing else 'resolved'
                sev = get_severity_config(level, 'default')

                if ALERT_DEDUP_ENABLED:
                    stream = "|".join(f"{k}={labels[k]}" for k in sorted(labels) if k not in ('severity',))
                    fp = f"loki|{stream}|{status}"
                    if dedupe_cache.check_and_touch(fp):
                        if DEBUG_MODE:
                            print(f"[DEBUG] ⏭️ SUPRIMIDO (dedupe Loki): {alertname} fp={fp}")
                        continue

                description = (annotations.get('description') or annotations.get('summary') or annotations.get('message') or 'Sem descrição disponível')
                fields = [{
                    "name": "📊 Detalhes",
                    "value": f"**Alert:** {alertname}\n**Severidade:** {sev['label']}\n**Status:** {status.upper()}",
                    "inline": True,
                }]
                extra = {k: v for k, v in labels.items() if k not in ('alertname', 'severity', 'grafana_folder', 'LOKI') and v}
                if extra:
                    fields.append({
                        "name": "🏷️ Labels",
                        "value": "\n".join(f"**{k}:** `{v}`" for k, v in extra.items())[:1024],
                        "inline": False,
                    })
                if is_firing and LOKI_FETCH_LOGS:
                    log_lines = fetch_log_lines(labels, annotations)
                    if log_lines:
                        log_text = "\n".join(l[:300] for l in log_lines)
                        fields.append({
                            "name": "🧾 Trecho do log",
                            "value": f"```\n{log_text[:980]}\n```",
                            "inline": False,
                        })

                shown = {'description', 'summary', 'message'}
                for k, v in annotations.items():
                    if k in shown or not v:
                        continue
                    text = str(v)
                    fields.append({
                        "name": f"📝 {k}"[:256],
                        "value": (f"```\n{text[:1000]}\n```" if len(text) > 40 or '\n' in text else text)[:1024],
                        "inline": False,
                    })
                if alert.get('generatorURL'):
                    fields.append({"name": "🔗 Link", "value": f"[Abrir no Loki/Grafana]({alert['generatorURL']})", "inline": False})

                embed = {
                    "title": f"📜 ALERTA DE LOG (LOKI) {sev['emoji']}",
                    "color": sev['color'],
                    "description": f"**Alerta:** {alertname[:512]}\n{str(description)[:3000]}",
                    "fields": fields,
                    "footer": {"text": f"Início: {format_timestamp(alert.get('startsAt', 'N/A'))}"},
                }
                if sev.get('gif'):
                    embed["image"] = {"url": sev['gif']}

                resp = send_discord_payload(embeds=[embed])
                sent += 1
                if DEBUG_MODE:
                    print(f"[DEBUG] ✅ Loki enviado: {alertname} [{status}], status: {resp.status_code}")

            return '', 200
        except Exception as e:
            if DEBUG_MODE:
                print(f"[ERROR] Loki alert error: {str(e)}")
            return f'Error: {str(e)}', 500

    def enrich_alert_data(alert_data):
        for alert in alert_data.get('alerts', []):
            labels = alert.get('labels', {})
            annotations = alert.get('annotations', {})
            ip_info = extract_real_ip_and_source(labels, annotations)
            alert['enriched_data'] = {
                'real_ip': ip_info['real_ip'],
                'prometheus_source': ip_info['prometheus_source'],
                'original_instance': ip_info['original_instance'],
                'clean_host': ip_info['clean_host'],
                'timestamp_processed': os.getenv('TIMESTAMP', ''),
            }
            if is_container_alert(labels):
                alert['enriched_data']['container_context'] = extract_container_info(labels)
        return alert_data

    def get_metric_value(values, value_string=None, alert_type="default", debug_mode=False, description=""):
        return extract_metric_value_enhanced(values, value_string, alert_type, debug_mode, description=description)

    def build_portainer_embed_value(result):
        if not result or not result.get('enabled'):
            return None

        if result.get('verified'):
            running = result.get('running')
            status_raw = (result.get('status') or ('running' if running else 'unknown')).lower()
            if status_raw in ['missing', 'exited', 'dead', 'created', 'paused']:
                status = 'stopped'
            elif running:
                status = 'running'
            else:
                status = status_raw
            emoji = "🟢" if running else "🔴"
            lines = [f"{emoji} Estado: `{status}`"]

            health = result.get('health')
            if health:
                lines.append(f"🩺 Health: `{health}`")

            matched = result.get('matched_name')
            if matched:
                lines.append(f"📛 Nome: `{matched}`")

            return "\n".join(lines)

        reason = result.get('error') or 'não verificado'
        return f"ℹ️ {reason}"

    def handle_grafana_alert(data):
        enriched_data = enrich_alert_data(data)
        processed_alerts = []

        for alert_data in enriched_data['alerts']:
            labels = alert_data.get('labels', {})
            annotations = alert_data.get('annotations', {})
            values = alert_data.get('values', {})
            value_string = alert_data.get('valueString', '')
            enriched_info = alert_data.get('enriched_data', {})

            alertname = labels.get('alertname', 'Alerta')
            alert_type = detect_alert_type(labels, annotations, alertname)
            config = ALERT_CONFIGS.get(alert_type, ALERT_CONFIGS['default'])

            real_ip = enriched_info.get('real_ip')
            clean_host = enriched_info.get('clean_host', 'unknown')
            device = labels.get('device', labels.get('container', labels.get('job', 'N/A')))
            mountpoint = labels.get('mountpoint', '/')

            debug_enabled = os.getenv("DEBUG_MODE", "False").lower() == "true"

            description = annotations.get('description', '').replace('"', '').strip() or annotations.get('summary', 'Sem descrição disponível')
            metric_value = get_metric_value(values, value_string, alert_type, debug_enabled, description=description)

            alert_status = alert_data.get('status', 'unknown')
            is_firing = alert_status == 'firing'

            if is_firing:
                severity_level = get_severity_level(metric_value, alert_type)
            else:
                severity_level = "resolved"

            severity_config = get_severity_config(severity_level, alert_type)

            location_info = build_server_location(enriched_info, labels)
            server_display = location_info.get('display')
            prometheus_display = location_info.get('prometheus')

            if not server_display:
                rulename = labels.get('rulename', '').strip()
                if rulename:
                    server_display = rulename
                elif alertname and alertname not in ['Alerta', 'DatasourceError']:
                    server_display = alertname
                else:
                    server_display = 'Não identificado'

            value_text = format_metric_value(metric_value, config['unit'])
            capacity_details = capacity_lines(alert_type, annotations)

            portainer_result = None

            if alert_type == 'container':
                if PORTAINER_MONITOR_ONLY_SOURCE:
                    if DEBUG_MODE:
                        container_name = labels.get('container') or labels.get('container_name') or 'unknown'
                        print(f"[DEBUG] Alerta de container '{container_name}' do Grafana IGNORADO (PORTAINER_MONITOR_ONLY_SOURCE=true)")
                    continue

                content = format_container_alert(
                    alert_data,
                    enriched_info,
                    labels,
                    values,
                    alert_status,
                    description,
                    severity_config,
                    get_metric_value,
                    portainer_result=None,
                )

                try:
                    current_state = compute_state(portainer_result, metric_value, alert_status)
                    container_info = alert_data.get('enriched_data', {}).get('container_context', {})
                    container_name = container_info.get('container_name') or labels.get('container') or labels.get('container_name')
                    host_key = real_ip or clean_host
                    key = build_container_key(host_key, labels)
                    
                    endpoint_id = None
                    if portainer_client.enabled and portainer_result:
                        host_for_endpoint = real_ip if real_ip and real_ip != 'unknown' else clean_host
                        if host_for_endpoint and host_for_endpoint != 'unknown':
                            endpoint_id = portainer_client.resolve_endpoint(host_for_endpoint)
                    
                    should_send, reason = container_suppressor.should_send(
                        key, current_state, 
                        container_name=container_name,
                        portainer_client=portainer_client if portainer_client.enabled else None,
                        endpoint_id=endpoint_id
                    )
                    if DEBUG_MODE:
                        print(f"[DEBUG] Suppression check para '{container_name}': state={current_state}, send={should_send}, reason={reason}")
                    if not should_send:

                        if DEBUG_MODE:
                            if 'blue_green' in reason:
                                print(f"[DEBUG] 🔵🟢 Alerta SUPRIMIDO (Blue/Green): {reason}")
                            else:
                                print(f"[DEBUG] ⏭️ Alerta SUPRIMIDO: {reason}")
                        continue
                except Exception as exc:
                    if DEBUG_MODE:
                        print(f"[DEBUG] Erro na supressão de container: {exc}")

            elif alert_type in ('disk', 'cpu', 'memory'):
                content = None  # Estes alertas são enviados somente como card.

            else:
                lines = [
                    f"{config['emoji']} **ALERTA DE {config['name']}** {severity_config['emoji']}",
                    "",
                    f"**Nível:** `{severity_config['label']}`",
                ]
                if server_display:
                    lines.append(f"**Host:** `{server_display}`")
                if _is_meaningful(device):
                    lines.append(f"**Componente:** `{device}`")
                if value_text:
                    lines.append(f"**Valor:** `{value_text}`")
                lines.extend([
                    "",
                    f"**📝 Descrição:** {description}",
                    f"**Status:** `{alert_status.upper()}` • **Hora:** `{format_timestamp(alert_data.get('startsAt', 'N/A'))}`",
                ])
                content = "\n".join(lines)

            embed = {
                "color": severity_config['color'],
                "fields": [
                    {
                        "name": "📊 Detalhes Técnicos",
                        "value": f"**Alert:** {alertname}\n**Instance:** {labels.get('instance', 'N/A')}\n**Severidade:** {severity_config['label']}",
                        "inline": True,
                    }
                ],
            }

            if alert_type in ('disk', 'cpu', 'memory'):
                resource_lines = []
                if server_display:
                    resource_lines.append(f"**Servidor:** {server_display}")
                if prometheus_display:
                    resource_lines.append(f"**Prometheus:** {prometheus_display}")
                if alert_type == 'disk':
                    if _is_meaningful(mountpoint):
                        resource_lines.append(f"**Montagem:** `{mountpoint}`")
                    if _is_meaningful(device):
                        resource_lines.append(f"**Dispositivo:** `{device}`")
                embed = {
                    "title": f"{config['emoji']} ALERTA DE {config['name']} {severity_config['emoji']}",
                    "color": severity_config['color'],
                    "description": f"**Alerta:** {alertname[:512]}\n**Nível:** {severity_config['label']} • **Status:** {alert_status.upper()}",
                    "fields": [],
                    "footer": {"text": f"Início: {format_timestamp(alert_data.get('startsAt', 'N/A'))}"},
                }
                if description and description != 'Sem descrição disponível':
                    embed['description'] += f"\n{description[:3000]}"
                if resource_lines:
                    embed['fields'].append({
                        "name": "🌐 Recurso",
                        "value": "\n".join(resource_lines)[:1024],
                        "inline": False,
                    })
                embed['fields'].append({
                    "name": "📈 Uso e capacidade",
                    "value": "\n".join([f"**Uso atual:** {value_text}"] + capacity_details),
                    "inline": False,
                })

            elif alert_type == 'container':
                container_info = alert_data.get('enriched_data', {}).get('container_context', {})
                container_name = container_info.get('container_name', device)
                if metric_value == 1:
                    container_status = "🟢 ONLINE"
                elif metric_value == 0:
                    container_status = "🔴 OFFLINE"
                else:
                    container_status = "⚠️ DESCONHECIDO"

                embed["fields"].append({
                    "name": "🐳 Container Info",
                    "value": f"**Nome:** {container_name}\n**Estado:** {container_status}\n**Tipo:** {container_info.get('instance_type', 'Container')}",
                    "inline": True,
                })

                mapped_ip = None
                if portainer_result and portainer_result.get('endpoint_id') is not None:
                    mapped_ip = portainer_client.get_host_for_endpoint(portainer_result.get('endpoint_id'))
                server_location = mapped_ip if mapped_ip else (real_ip if real_ip else clean_host)
                node_info = container_info.get('node', 'N/A')
                embed["fields"].append({
                    "name": "🌐 Localização",
                    "value": f"**Host:** {server_location}\n**Node:** {node_info}\n**Namespace:** {container_info.get('namespace', 'N/A')}",
                    "inline": True,
                })

                portainer_embed_value = build_portainer_embed_value(portainer_result)
                if portainer_embed_value:
                    embed["fields"].append({
                        "name": "🔁 Portainer",
                        "value": portainer_embed_value,
                        "inline": True,
                    })
            else:
                threshold_text = "N/A"
                if severity_level in SEVERITY_LEVELS and 'threshold_min' in SEVERITY_LEVELS[severity_level]:
                    threshold_text = f"{SEVERITY_LEVELS[severity_level]['threshold_min']}-{SEVERITY_LEVELS[severity_level]['threshold_max']}%"

                embed["fields"].append({
                    "name": "📈 Métricas",
                    "value": "\n".join([f"**Valor:** {value_text}", f"**Limite:** {threshold_text}"] + capacity_details),
                    "inline": True,
                })

                host_lines = []
                if server_display:
                    host_lines.append(f"**Host:** {server_display}")
                if prometheus_display:
                    host_lines.append(f"**Prometheus:** {prometheus_display}")
                if host_lines:
                    embed["fields"].append({
                        "name": "🌐 Host",
                        "value": "\n".join(host_lines),
                        "inline": True,
                    })

            if severity_config['gif']:
                embed["image"] = {"url": severity_config['gif']}

            ignored_labels = {'alertname', 'severity', 'instance', 'job', 'host_ip', 'real_host', 'container', 'container_name', 'pod', 'pod_name', 'name', 'namespace', 'node', 'image', 'device', 'mountpoint', 'fstype', 'prometheus_server', 'service_type', 'environment'}
            extra_labels = {k: v for k, v in labels.items() if k not in ignored_labels and v and str(v).lower() not in ['n/a', 'unknown', 'none', 'null', '']}
            
            ignored_annotations = {'description', 'summary', 'message'} | CAPACITY_ANNOTATIONS
            extra_annotations = {k: v for k, v in annotations.items() if k not in ignored_annotations and v and str(v).lower() not in ['n/a', 'unknown', 'none', 'null', '']}
            
            if extra_labels and alert_type not in ('disk', 'cpu', 'memory'):
                labels_str = "\n".join([f"**{k}:** `{v}`" for k, v in extra_labels.items()])
                if len(labels_str) > 1024:
                    labels_str = labels_str[:1020] + "..."
                embed["fields"].append({
                    "name": "🏷️ Outras Labels",
                    "value": labels_str,
                    "inline": False,
                })

            if extra_annotations:
                ann_str = "\n".join([f"**{k}:** {v}" if not str(v).startswith('http') else f"**{k}:** [Acessar Link]({v})" for k, v in extra_annotations.items()])
                if len(ann_str) > 1024:
                    ann_str = ann_str[:1020] + "..."
                embed["fields"].append({
                    "name": "📝 Outras Anotações",
                    "value": ann_str,
                    "inline": False,
                })
            always_notify = False
            if alert_type == 'container':
                cinfo = alert_data.get('enriched_data', {}).get('container_context', {})
                cname = cinfo.get('container_name') or labels.get('container') or labels.get('container_name')
                cname_norm = (cname or '').strip().lower()
                always_notify = cname_norm in {n.strip().lower() for n in CONTAINER_ALWAYS_NOTIFY_ALLOWLIST}

            processed_alerts.append({
                "content": content,
                "embed": embed,
                "type": alert_type,
                "status": alert_status,
                "labels": labels,
                "enriched": enriched_info,
                "always_notify": always_notify,
            })

        for alert in processed_alerts:
            if ALERT_DEDUP_ENABLED and not alert.get('always_notify', False):
                fp = build_alert_fingerprint(alert['type'], alert['labels'], alert['enriched'], alert_status=alert['status'], include_alertname=True)
                if dedupe_cache.check_and_touch(fp):
                    if DEBUG_MODE:
                        print(f"[DEBUG] ⏭️ SUPRIMIDO (dedupe): {alert['labels'].get('alertname', '?')} fp={fp}")
                    continue
            payload_embeds = [alert["embed"]]
            if DEBUG_MODE:
                print(f"[DEBUG] 📤 Enviando {alert['type']}: {alert['labels'].get('alertname', '?')} [{alert['status']}]")

            resp = send_discord_payload(content=alert["content"], embeds=payload_embeds)
            if DEBUG_MODE:
                print(f"[DEBUG] ✅ Enviado {alert['labels'].get('alertname', '?')}, status: {resp.status_code}")

        return '', 200

    def handle_legacy_alert(data):
        title = data.get('title', 'Alerta!')
        message = data.get('message', '')
        eval_matches = data.get('evalMatches', [])
        metric_info = ""
        gif_url = data.get('gif', '')

        for match in eval_matches:
            metric = match.get('metric', 'Métrica')
            value = match.get('value', 'N/A')
            tags = match.get('tags', {})
            tagstr = ', '.join([f"{k}: {v}" for k, v in tags.items()])
            metric_info += f"\n**{metric}**: `{value}` {tagstr}"

        payload_embeds = []
        if gif_url:
            payload_embeds.append({"image": {"url": gif_url}})

        resp = send_discord_payload(content=f"🚨 **{title}**\n{message}{metric_info}", embeds=payload_embeds)
        return '', resp.status_code

    import re

    def parse_minimal_template_data(text):
        alerts = []
        patterns = [
            r'CPU_ALERT_START(.*?)CPU_ALERT_END',
            r'MEMORY_ALERT_START(.*?)MEMORY_ALERT_END',
            r'CONTAINER_ALERT_START(.*?)CONTAINER_ALERT_END',
            r'DISK_ALERT_START(.*?)DISK_ALERT_END',
        ]
        for pattern in patterns:
            matches = re.findall(pattern, text, re.DOTALL)
            for match in matches:
                alert_data = parse_alert_block(match)
                if alert_data:
                    alerts.append(alert_data)
        return alerts

    def detect_alert_type_from_name(alertname):
        alertname = alertname.lower()
        container_keywords = ['container', 'docker', 'pod', 'kubelet', 'cadvisor']
        if any(keyword in alertname for keyword in container_keywords):
            return 'container'
        elif 'cpu' in alertname:
            return 'cpu'
        elif 'memory' in alertname or 'memoria' in alertname:
            return 'memory'
        elif 'disk' in alertname or 'disco' in alertname:
            return 'disk'
        else:
            return 'system'

    def extract_host_info_minimal(labels):
        for key in ['host_ip', 'real_host', '__address__', 'instance']:
            if labels.get(key):
                value = labels[key]
                ip_match = re.match(r'^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})', value)
                if ip_match:
                    return {'ip': ip_match.group(1), 'raw': value, 'source': key}
                else:
                    return {'ip': value, 'raw': value, 'source': key}
        return {'ip': 'unknown', 'raw': 'unknown', 'source': 'none'}

    def extract_metric_value_minimal(values, valuestring):
        if values:
            for key in ['A', 'B', 'C']:
                if key in values:
                    try:
                        return float(values[key])
                    except Exception:
                        pass
        if valuestring and valuestring != 'unknown':
            number_match = re.search(r'(\d+(?:\.\d+)?)', str(valuestring))
            if number_match:
                try:
                    return float(number_match.group(1))
                except Exception:
                    pass
        return 0.0

    def analyze_container_status(labels, metric_value, alert_status):
        container_name = (
            labels.get('container') or labels.get('container_name') or labels.get('pod') or labels.get('name', 'Container Desconhecido')
        )
        if metric_value == 0:
            if alert_status.lower() == 'firing':
                status_type = "DOWN"; status_icon = "🔴"; status_description = "Container está PARADO e não responde"; severity = "CRÍTICO"
            else:
                status_type = "RECOVERING"; status_icon = "🔄"; status_description = "Container estava parado mas pode estar reiniciando"; severity = "ATENÇÃO"
        elif metric_value == 1:
            status_type = "UP"; status_icon = "🟢"; status_description = "Container está funcionando normalmente"; severity = "OK"
        else:
            status_type = "UNKNOWN"; status_icon = "❓"; status_description = f"Status desconhecido (valor: {metric_value})"; severity = "DESCONHECIDO"

        namespace = labels.get('namespace', labels.get('kube_namespace', 'default'))
        node = labels.get('node', labels.get('kubernetes_node', labels.get('node_name', 'N/A')))
        image = labels.get('image', labels.get('container_image', 'N/A'))
        job = labels.get('job', 'N/A')

        return {
            'container_name': container_name,
            'status_type': status_type,
            'status_icon': status_icon,
            'status_description': status_description,
            'severity': severity,
            'namespace': namespace,
            'node': node,
            'image': image,
            'job': job,
            'should_alert': status_type in ['DOWN', 'UNKNOWN'] and alert_status.lower() == 'firing',
        }

    def parse_alert_block(block):
        lines = block.strip().split('\n')
        data = {}
        labels = {}
        values = {}
        for line in lines:
            line = line.strip()
            if ':' in line:
                key, value = line.split(':', 1)
                key = key.strip(); value = value.strip()
                if not value or value.lower() in ['', 'n/a', 'null', 'none']:
                    continue
                if key in ['alertname', 'status', 'startsAt', 'valuestring']:
                    data[key] = value
                elif key.startswith('value_'):
                    metric_key = key.replace('value_', '')
                    try:
                        values[metric_key] = float(value)
                    except Exception:
                        values[metric_key] = value
                elif key in ['container', 'container_name', 'pod', 'pod_name', 'name', 'namespace', 'image', 'node', 'kubernetes_node']:
                    labels[key] = value
                else:
                    labels[key] = value

        alertname = data.get('alertname', '').lower()
        alert_type = detect_alert_type_from_name(alertname)
        host_info = extract_host_info_minimal(labels)
        metric_value = extract_metric_value_minimal(values, data.get('valuestring', ''))
        return {
            'alert_type': alert_type,
            'alertname': data.get('alertname', 'Unknown Alert'),
            'status': data.get('status', 'unknown'),
            'startsAt': data.get('startsAt', ''),
            'host_info': host_info,
            'metric_value': metric_value,
            'labels': labels,
            'values': values,
            'raw_data': data,
        }

    def format_enhanced_alert_message(alerts):
        if not alerts:
            return "⚠️ **Alerta recebido mas não foi possível processar os dados**"
        message_parts = []
        filtered_alerts = []
        for alert in alerts:
            if alert['alert_type'] == 'container':
                container_analysis = analyze_container_status(alert['labels'], alert['metric_value'], alert['status'])
                if container_analysis['should_alert']:
                    filtered_alerts.append(alert)
                    if DEBUG_MODE:
                        print(f"[DEBUG] Container {container_analysis['status_type']} detectado: {container_analysis['container_name']} = {alert['metric_value']}")
                else:
                    if DEBUG_MODE:
                        print(f"[DEBUG] Container {container_analysis['status_type']} ignorado: {container_analysis['container_name']} = {alert['metric_value']}")
            else:
                filtered_alerts.append(alert)

        if not filtered_alerts:
            return "ℹ️ **Nenhum alerta crítico para processar** (containers UP ou alertas resolvidos ignorados)"

        alerts_by_type = {}
        for alert in filtered_alerts:
            alerts_by_type.setdefault(alert['alert_type'], []).append(alert)

        for alert_type, type_alerts in alerts_by_type.items():
            config = ALERT_CONFIGS.get(alert_type, ALERT_CONFIGS['default'])
            message_parts.append(f"\n{config['emoji']} **ALERTAS DE {config['name'].upper()}**")
            message_parts.append("=" * 50)
            for alert in type_alerts:
                host = alert['host_info']
                labels = alert['labels']
                message_parts.append(f"\n📍 **Servidor:** {host['ip']} (`{host['source']}`)")
                message_parts.append(f"🚨 **Status:** {alert['status'].upper()}")
                if alert_type == 'disk':
                    device = labels.get('device', 'N/A'); mountpoint = labels.get('mountpoint', 'N/A'); fstype = labels.get('fstype', 'N/A')
                    message_parts.append(f"💿 **Dispositivo:** {device}")
                    message_parts.append(f"📁 **Ponto de Montagem:** {mountpoint}")
                    if fstype != 'N/A':
                        message_parts.append(f"🗂️ **Filesystem:** {fstype}")
                    if alert['metric_value'] > 0:
                        message_parts.append(f"📊 **Uso do Disco:** {alert['metric_value']}{config['unit']}")
                elif alert_type == 'container':
                    container_name = labels.get('container') or labels.get('container_name') or labels.get('name') or labels.get('pod') or labels.get('pod_name') or 'Container Desconhecido'
                    if alert['metric_value'] == 0:
                        container_status = "🔴 **CONTAINER PARADO/OFFLINE**"; status_detail = "❌ **CRÍTICO** - Container não está respondendo"
                    elif alert['status'].lower() == 'firing':
                        container_status = "� **CONTAINER COM PROBLEMAS**"; status_detail = "⚠️ **ALERTA** - Container pode estar instável"
                    else:
                        container_status = "❓ **STATUS DESCONHECIDO**"; status_detail = f"ℹ️ Valor da métrica: {alert['metric_value']}"
                    namespace = labels.get('namespace', labels.get('kube_namespace', 'default'))
                    node = labels.get('node', labels.get('kubernetes_node', labels.get('node_name', 'N/A')))
                    image = labels.get('image', labels.get('container_image', 'N/A'))
                    message_parts.append(f"🐳 **Container:** `{container_name}`")
                    message_parts.append(f"{container_status}")
                    if namespace != 'default':
                        message_parts.append(f"📦 **Namespace:** `{namespace}`")
                    if node != 'N/A':
                        message_parts.append(f"🖥️ **Node:** `{node}`")
                    if image != 'N/A':
                        image_name = image.split('/')[-1] if '/' in image else image
                        if len(image_name) > 35:
                            image_name = image_name[:32] + "..."
                        message_parts.append(f"�️ **Image:** `{image_name}`")
                elif alert_type in ['cpu', 'memory']:
                    if alert['metric_value'] > 0:
                        severity = "🔥 CRÍTICO" if alert['metric_value'] >= 90 else "🚧 ALERTA" if alert['metric_value'] >= 80 else "⚠️ ATENÇÃO"
                        message_parts.append(f"📊 **Uso de {config['name']}:** {alert['metric_value']}{config['unit']} ({severity})")
                message_parts.append(f"⏰ **Início:** {alert['startsAt']}")
                prometheus_info = []
                if labels.get('prometheus_server'):
                    prometheus_info.append(f"Prometheus: {labels['prometheus_server']}")
                if labels.get('job'):
                    prometheus_info.append(f"Job: {labels['job']}")
                if labels.get('service_type'):
                    prometheus_info.append(f"Service: {labels['service_type']}")
                if labels.get('environment'):
                    prometheus_info.append(f"Env: {labels['environment']}")
                if prometheus_info:
                    message_parts.append(f"🔧 **Config:** {' | '.join(prometheus_info)}")
                important_labels = []
                if alert_type == 'disk':
                    for key in ['host_ip', 'real_host', 'device', 'mountpoint', 'fstype']:
                        if labels.get(key):
                            important_labels.append(f"{key}: {labels[key]}")
                elif alert_type == 'container':
                    for key in ['host_ip', 'real_host', 'container', 'container_name']:
                        if labels.get(key):
                            important_labels.append(f"{key}: {labels[key]}")
                else:
                    for key in ['host_ip', 'real_host', 'prometheus_server', 'service_type', 'environment']:
                        if labels.get(key):
                            important_labels.append(f"{key}: {labels[key]}")
                if important_labels:
                    message_parts.append(f"🏷️ **Labels:** {' | '.join(important_labels[:4])}")
                message_parts.append("-" * 30)
        return "\n".join(message_parts)

    return app
