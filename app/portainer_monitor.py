import threading
import time
from typing import Dict, List, Optional, Tuple

from .constants import (
    DEBUG_MODE,
    ALERT_DEDUP_ENABLED,
    ALERT_COOLDOWN_SECONDS,
    CONTAINER_ALWAYS_NOTIFY_ALLOWLIST,
    CONTAINER_SEND_RESOLVED_ALERTS,
    PORTAINER_ACTIVE_MONITOR,
    PORTAINER_MONITOR_INTERVAL_SECONDS,
    PORTAINER_MONITOR_ENDPOINTS,
    PORTAINER_MONITOR_DOWN_CONFIRMATIONS,
    PORTAINER_MONITOR_UP_CONFIRMATION_SECONDS,
    PORTAINER_MONITOR_SCOPE,
    PORTAINER_MONITOR_ONLY_SOURCE,
    BLUE_GREEN_NEVER_ALERT,
)
from .portainer import portainer_client
from .dedupe import TTLCache, build_alert_fingerprint
from .formatters import format_container_alert
from .utils import format_timestamp
from .services import send_discord_payload
from .suppression import ContainerSuppressor, build_container_key, build_container_key_by_id


class PortainerMonitor(threading.Thread):
    def __init__(self, dedupe_cache: TTLCache):
        super().__init__(daemon=True)
        self.dedupe_cache = dedupe_cache
        self._stop = threading.Event()
        self._prev_state: Dict[Tuple[int, str], bool] = {}
        self.interval = PORTAINER_MONITOR_INTERVAL_SECONDS
        self.filter_endpoints: Optional[List[str]] = (
            [s.strip().lower() for s in PORTAINER_MONITOR_ENDPOINTS.split(',') if s.strip()]
            if PORTAINER_MONITOR_ENDPOINTS
            else None
        )
        self._running_counts: Dict[Tuple[int, str], int] = {}
        self._down_counts: Dict[Tuple[int, str], int] = {}
        self.down_confirmations = max(1, PORTAINER_MONITOR_DOWN_CONFIRMATIONS)
        self.up_confirmation_seconds = PORTAINER_MONITOR_UP_CONFIRMATION_SECONDS
        self._up_since: Dict[Tuple[int, str], float] = {}
        self._id_to_name: Dict[Tuple[int, str], str] = {}
        self._alerted_stopped: Dict[Tuple[int, str], float] = {}
        self.suppressor = ContainerSuppressor()

    @staticmethod
    def _clean_container_name(name: str) -> str:
        import re
        if not name:
            return name
        cleaned = re.sub(r'^[0-9a-f]{12,}_', '', name, flags=re.IGNORECASE)
        return cleaned

    def stop(self):
        self._stop.set()

    def _should_monitor_endpoint(self, endpoint_id: int, endpoint_name: str) -> bool:
        key_id = str(endpoint_id).lower()
        key_name = str(endpoint_name or '').strip().lower()
        if self.filter_endpoints:
            return key_id in self.filter_endpoints or key_name in self.filter_endpoints
        if PORTAINER_MONITOR_SCOPE == 'map':
            map_values = set(portainer_client.endpoint_map.values())
            in_map_by_id = endpoint_id in map_values
            if in_map_by_id:
                return True
            if key_name in portainer_client.endpoint_map:
                mapped_val = portainer_client.endpoint_map.get(key_name)
                if DEBUG_MODE and mapped_val != endpoint_id:
                    print(f"[DEBUG] PortainerMonitor: nome '{endpoint_name}' está no mapa mas com ID diferente (map={mapped_val}, real={endpoint_id}). Considere atualizar config/portainer_endpoints.json.")
                return True
            if DEBUG_MODE:
                print(f"[DEBUG] PortainerMonitor: ignorando endpoint fora do mapa (eid={endpoint_id}, name={endpoint_name})")
            return False

    def run(self):
        if DEBUG_MODE:
            print(f"[DEBUG] PortainerMonitor iniciado (intervalo={self.interval}s)")
        if not portainer_client.enabled:
            if DEBUG_MODE:
                print("[DEBUG] PortainerMonitor abortado: client desabilitado")
            return

        while not self._stop.is_set():
            try:
                self._loop_once()
            except Exception as exc:
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor erro no loop: {exc}")
            self._stop.wait(self.interval)

    def _loop_once(self):
        if DEBUG_MODE:
            print(f"[DEBUG] PortainerMonitor: iniciando ciclo _loop_once")
        endpoints = portainer_client.list_endpoints()
        if DEBUG_MODE:
            print(f"[DEBUG] PortainerMonitor: list_endpoints retornou {len(endpoints)} endpoints")
        for eid, meta in endpoints.items():
            name = meta.get('Name') or str(eid)
            if not self._should_monitor_endpoint(eid, name):
                continue

            try:
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor: listando containers do endpoint {eid} ({name})")
                all_containers = portainer_client.list_containers(eid, all=True)
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor: retornou {len(all_containers or [])} containers do endpoint {eid}")
            except Exception as exc:
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor falha ao listar containers endpoint {eid}: {exc}")
                continue

            current: Dict[Tuple[int, str], bool] = {}
            current_name_to_cid: Dict[str, str] = {}
            seen_containers = {}
            for entry in all_containers or []:
                cid = entry.get('Id')
                if not cid:
                    continue
                if cid in seen_containers:
                    if DEBUG_MODE:
                        names = entry.get('Names') or []
                        cname = names[0].lstrip('/') if names else cid[:12]
                        print(f"[DEBUG] PortainerMonitor: container duplicado ignorado (eid={eid}, cid={cid[:12]}, name={cname})")
                    continue
                seen_containers[cid] = entry
            
            for entry in seen_containers.values():
                cid = entry.get('Id')
                if not cid:
                    continue
                    
                if DEBUG_MODE:
                    names = entry.get('Names') or []
                    debug_name = names[0].lstrip('/') if names else cid[:12]
                    print(f"[DEBUG] PortainerMonitor: processando container (eid={eid}, cid={cid[:12]}, name={debug_name})")
                    
                state = entry.get('State') or ''
                status = entry.get('Status') or ''
                s_state = str(state).lower()
                s_status = str(status).lower()
                combined = f"{s_state} {s_status}".strip()
                is_paused = 'paused' in combined
                is_exited = 'exited' in combined or 'dead' in combined or 'created' in combined or 'stopped' in combined or 'removing' in combined
                running = ((s_state == 'running') or s_status.startswith('up')) and not (is_paused or is_exited)
                current[(eid, cid)] = running

                _entry_names = entry.get('Names') or []
                if _entry_names:
                    _cname = _entry_names[0].lstrip('/')
                    _cname_clean = self._clean_container_name(_cname)
                    self._id_to_name[(eid, cid)] = _cname_clean
                    current_name_to_cid[_cname_clean.lower()] = cid

                key = (eid, cid)
                if running:
                    self._running_counts[key] = self._running_counts.get(key, 0) + 1
                    self._down_counts[key] = 0
                else:
                    self._running_counts.setdefault(key, 0)
                    self._down_counts[key] = self._down_counts.get(key, 0) + 1

                prev = self._prev_state.get((eid, cid))
                if not running:
                    self._up_since.pop(key, None)
                elif prev is False:
                    self._up_since.setdefault(key, time.time())

                if prev is True and running is False:
                    if self._down_counts.get(key, 0) >= self.down_confirmations:
                        self._emit_down_alert(eid, entry)
                        self._alerted_stopped[key] = time.time()
                    else:
                        if DEBUG_MODE:
                            rn = entry.get('Names', [''])[0].lstrip('/') if entry.get('Names') else (cid[:12])
                            print(f"[DEBUG] PortainerMonitor: queda não confirmada (eid={eid}, name={rn}, down_count={self._down_counts.get(key,0)}, ran_count={self._running_counts.get(key,0)})")

                up_since = self._up_since.get(key)
                if running and up_since is not None:
                    stable_seconds = time.time() - up_since
                    if stable_seconds >= self.up_confirmation_seconds:
                        if DEBUG_MODE:
                            print(f"[DEBUG] PortainerMonitor: UP confirmado por {stable_seconds:.1f}s (eid={eid}, cid={cid[:12]})")
                        self._emit_up_alert(eid, entry)
                        self._up_since.pop(key, None)


            for (peid, pcid), was_running in list(self._prev_state.items()):
                if peid != eid:
                    continue
                if (peid, pcid) not in current:
                    self._up_since.pop((peid, pcid), None)
                if (peid, pcid) not in current and was_running is True:
                    old_name = self._id_to_name.get((peid, pcid), '')
                    if old_name and old_name.lower() in current_name_to_cid:
                        new_cid = current_name_to_cid[old_name.lower()]
                        if new_cid != pcid:
                            if DEBUG_MODE:
                                print(f"[DEBUG] PortainerMonitor: container '{old_name}' recriado (old={pcid[:12]}, new={new_cid[:12]}), ignorando alerta de DOWN")
                            continue
                    key = (peid, pcid)
                    if key in self._alerted_stopped and (time.time() - self._alerted_stopped[key]) < 60:
                        if DEBUG_MODE:
                            print(f"[DEBUG] PortainerMonitor: desaparecimento ignorado - já alertado por stopped recentemente (cid={pcid[:12]})")
                        continue
                    self._down_counts[key] = self._down_counts.get(key, 0) + 1
                    if self._down_counts[key] >= self.down_confirmations:
                        stored_name = self._id_to_name.get((peid, pcid))
                        phantom_names = [f'/{stored_name}'] if stored_name else []
                        phantom = {'Id': pcid, 'Names': phantom_names, 'State': 'exited'}
                        self._emit_down_alert(eid, phantom)
                    else:
                        if DEBUG_MODE:
                            print(f"[DEBUG] PortainerMonitor: desaparecimento não confirmado (eid={eid}, cid={pcid[:12]}, down_count={self._down_counts.get(key,0)}, ran_count={self._running_counts.get(key,0)})")

            for key, val in current.items():
                self._prev_state[key] = val

            now = time.time()
            stale_alerted = [k for k, ts in list(self._alerted_stopped.items()) if (now - ts) > 300]
            for k in stale_alerted:
                del self._alerted_stopped[k]

            stale_keys = [k for k in list(self._running_counts.keys()) if k[0] == eid and k not in current]
            for sk in stale_keys:
                pass

    def _emit_up_alert(self, endpoint_id: int, container_entry: Dict):
        names = container_entry.get('Names') or []
        if names and len(names) > 0:
            container_name = names[0].lstrip('/')
        else:
            container_name = (
                container_entry.get('Name', '').lstrip('/') or
                container_entry.get('Labels', {}).get('com.docker.compose.service', '') or
                f"container-{container_entry.get('Id', 'unknown')[:12]}"
            )
        
        container_name = self._clean_container_name(container_name)

        if DEBUG_MODE:
            print(f"[DEBUG] PortainerMonitor: recuperação detectada - endpoint={endpoint_id} container={container_name}")

        from .suppression import extract_blue_green_base, find_active_sibling
        base_name, color = extract_blue_green_base(container_name) if container_name else (None, None)
        is_blue_green = base_name is not None and color is not None

        alert_data = {
            'status': 'resolved',
            'labels': {
                'alertname': f'ContainerUp - {container_name}',
                'container': container_name,
                'job': 'portainer-monitor',
            },
            'annotations': {
                'description': f'Container {container_name} voltou a funcionar (detectado via Portainer)',
                'summary': f'{container_name} UP',
            },
            'startsAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'values': {'A': 1},
            'valueString': 'value=1',
        }
        mapped_ip = portainer_client.get_host_for_endpoint(endpoint_id)
        enriched_info = {
            'real_ip': mapped_ip,
            'prometheus_source': 'portainer',
            'original_instance': None,
            'clean_host': mapped_ip or 'unknown',
            'timestamp_processed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        severity_config = {
            'emoji': '✅',
            'label': 'CONTAINER ONLINE',
            'color': 65280,
            'gif': '',
        }

        state_raw = (container_entry.get('State') or container_entry.get('Status') or 'running').lower()
        if 'running' in state_raw or 'up' in state_raw:
            state_norm = 'running'
        else:
            state_norm = state_raw

        portainer_result = {
            'enabled': True,
            'verified': True,
            'running': True,
            'status': state_norm,
            'health': container_entry.get('Health', {}).get('Status') if isinstance(container_entry.get('Health'), dict) else None,
            'endpoint_id': endpoint_id,
            'container_id': container_entry.get('Id'),
            'matched_name': container_name,
            'error': None,
        }

        try:
            mapped_ip = enriched_info.get('real_ip')
            cid = container_entry.get('Id')
            key = build_container_key_by_id(mapped_ip, cid)
            current_state = 'running'
            
            should_send, reason = self.suppressor.should_send(
                key, current_state,
                container_name=container_name,
                portainer_client=portainer_client,
                endpoint_id=endpoint_id
            )
            if DEBUG_MODE:
                print(f"[DEBUG] PortainerMonitor UP: suppression check key={key} state={current_state} send={should_send} reason={reason}")
            if not should_send and reason != 'reset_on_running':
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor UP: alerta suprimido (reason={reason})")
                return

            if not CONTAINER_SEND_RESOLVED_ALERTS:
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor UP: supressão resetada; alertas RESOLVED desabilitados")
                return
        except Exception as exc:
            if DEBUG_MODE:
                print(f"[DEBUG] PortainerMonitor UP: erro na supressão por estado: {exc}")

        if is_blue_green and BLUE_GREEN_NEVER_ALERT:
            sibling_running, sibling_name = find_active_sibling(container_name, endpoint_id, portainer_client)
            if sibling_running:
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor UP: container blue/green '{container_name}' resolved suprimido - sibling '{sibling_name}' já estava ativo")
                return

        fp = build_alert_fingerprint('container', alert_data['labels'], enriched_info, alert_status='resolved')
        cname_norm = (container_name or '').strip().lower()
        always_notify = cname_norm in {n.strip().lower() for n in CONTAINER_ALWAYS_NOTIFY_ALLOWLIST}
        if ALERT_DEDUP_ENABLED and not always_notify:
            if self.dedupe_cache.is_within_ttl(fp):
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor UP: alerta suprimido por dedupe: {fp}")
                return
            self.dedupe_cache.touch(fp)

        content = format_container_alert(
            alert_data,
            enriched_info,
            alert_data['labels'],
            alert_data['values'],
            alert_data['status'],
            alert_data['annotations']['description'],
            severity_config,
            lambda v, s, t, d=False: 1,
            portainer_result=portainer_result,
        )


        embed = {
            'color': severity_config['color'],
            'fields': [
                {
                    'name': '✅ Recuperação',
                    'value': f"**Endpoint:** `{endpoint_id}` • **Estado:** `{state_norm}`" + (f" • **Tipo:** `Blue/Green ({color})`" if is_blue_green else ""),
                    'inline': False,
                },
            ],
        }

        if DEBUG_MODE:
            context = "🔵🟢 Blue/Green" if is_blue_green else "regular"
            print(f"[DEBUG] PortainerMonitor: enviando alerta de UP ({context}) para {container_name} (endpoint {endpoint_id})")

        send_discord_payload(content=content, embeds=[embed])

    def _emit_down_alert(self, endpoint_id: int, container_entry: Dict):
        names = container_entry.get('Names') or []
        if names and len(names) > 0:
            container_name = names[0].lstrip('/')
        else:
            container_name = (
                container_entry.get('Name', '').lstrip('/') or
                container_entry.get('Labels', {}).get('com.docker.compose.service', '') or
                f"container-{container_entry.get('Id', 'unknown')[:12]}"
            )
        
        container_name = self._clean_container_name(container_name)

        if DEBUG_MODE:
            print(f"[DEBUG] PortainerMonitor: queda detectada - endpoint={endpoint_id} container={container_name}")

        from .suppression import extract_blue_green_base, find_active_sibling
        base_name, color = extract_blue_green_base(container_name) if container_name else (None, None)
        is_blue_green = base_name is not None and color is not None

        if is_blue_green and BLUE_GREEN_NEVER_ALERT:
            sibling_running, sibling_name = find_active_sibling(container_name, endpoint_id, portainer_client)
            
            if sibling_running:
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor DOWN: container blue/green '{container_name}' suprimido - sibling '{sibling_name}' está ativo")
                return
            else:
                if DEBUG_MODE:
                    print(f"[WARNING] PortainerMonitor DOWN: container blue/green '{container_name}' CAIU e sibling NÃO rodando - ALERTANDO!")

        alert_data = {
            'status': 'firing',
            'labels': {
                'alertname': f'ContainerDown - {container_name}',
                'container': container_name,
                'job': 'portainer-monitor',
            },
            'annotations': {
                'description': f'Container {container_name} está OFFLINE (detectado via Portainer)',
                'summary': f'{container_name} DOWN',
            },
            'startsAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'values': {'A': 0},
            'valueString': 'value=0',
        }
        mapped_ip = portainer_client.get_host_for_endpoint(endpoint_id)
        enriched_info = {
            'real_ip': mapped_ip,
            'prometheus_source': 'portainer',
            'original_instance': None,
            'clean_host': mapped_ip or 'unknown',
            'timestamp_processed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        severity_config = {
            'emoji': '🚨',
            'label': 'CONTAINER OFFLINE',
            'color': 16711680,
            'gif': '',
        }

        state_raw = (container_entry.get('State') or container_entry.get('Status') or 'missing').lower()
        if 'paused' in state_raw:
            state_norm = 'paused'
        elif any(x in state_raw for x in ['missing', 'exited', 'dead', 'created', 'stopped', 'removing']):
            state_norm = 'exited'
        else:
            state_norm = state_raw

        portainer_result = {
            'enabled': True,
            'verified': True,
            'running': False,
            'status': state_norm,
            'health': None,
            'endpoint_id': endpoint_id,
            'container_id': container_entry.get('Id'),
            'matched_name': container_name,
            'error': None,
        }

        try:
            mapped_ip = enriched_info.get('real_ip')
            cid = container_entry.get('Id')
            key = build_container_key_by_id(mapped_ip, cid)
            current_state = 'down' if state_norm not in ['running', 'paused'] else state_norm
            
            should_send, reason = self.suppressor.should_send(
                key, current_state,
                container_name=container_name,
                portainer_client=portainer_client,
                endpoint_id=endpoint_id
            )
            if DEBUG_MODE:
                context = "🔵🟢 Blue/Green" if is_blue_green else "regular"
                print(f"[DEBUG] PortainerMonitor ({context}): suppression check key={key} state={current_state} send={should_send} reason={reason}")
            if not should_send:
                if DEBUG_MODE:
                    if 'blue_green' in reason:
                        print(f"[DEBUG] 🔵🟢 PortainerMonitor: alerta SUPRIMIDO (Blue/Green) - {reason}")
                    else:
                        print(f"[DEBUG] ⏭️ PortainerMonitor: alerta SUPRIMIDO - {reason}")
                return
        except Exception as exc:
            if DEBUG_MODE:
                print(f"[DEBUG] PortainerMonitor: erro na supressão por estado: {exc}")

        fp = build_alert_fingerprint('container', alert_data['labels'], enriched_info, alert_status='firing')
        cname_norm = (container_name or '').strip().lower()
        always_notify = cname_norm in {n.strip().lower() for n in CONTAINER_ALWAYS_NOTIFY_ALLOWLIST}
        if ALERT_DEDUP_ENABLED and not always_notify:
            if self.dedupe_cache.is_within_ttl(fp):
                if DEBUG_MODE:
                    print(f"[DEBUG] PortainerMonitor: alerta suprimido por dedupe: {fp}")
                return
            self.dedupe_cache.touch(fp)

        content = format_container_alert(
            alert_data,
            enriched_info,
            alert_data['labels'],
            alert_data['values'],
            alert_data['status'],
            alert_data['annotations']['description'],
            severity_config,
            lambda v, s, t, d=False: 0,
            portainer_result=portainer_result,
        )

        embed = {
            'color': severity_config['color'],
            'fields': [
                {
                    'name': '🚨 Falha Detectada',
                    'value': f"**Endpoint:** `{endpoint_id}` • **Estado:** `{state_norm}`" + (f" • **Tipo:** `Blue/Green ({color})`" if is_blue_green else ""),
                    'inline': False,
                },
            ],
        }

        if DEBUG_MODE:
            context = "🔵🟢 Blue/Green" if is_blue_green else "regular"
            print(f"[DEBUG] PortainerMonitor: enviando alerta de DOWN ({context}) para {container_name} (endpoint {endpoint_id})")

        send_discord_payload(content=content, embeds=[embed])


def start_portainer_monitor(dedupe_cache: TTLCache):
    if not (PORTAINER_ACTIVE_MONITOR and portainer_client.enabled):
        if DEBUG_MODE:
            print("[DEBUG] PortainerMonitor não iniciado (desativado ou client indisponível)")
        return None
    monitor = PortainerMonitor(dedupe_cache)
    monitor.start()
    return monitor
