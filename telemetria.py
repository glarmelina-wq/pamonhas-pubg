"""Telemetria pós-partida: abates na cabeça, recursos estimados e dano ambiental.
Não salva eventos brutos de terceiros. Ausência de telemetria nunca vira zero.
"""
import gzip
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from recuperar_partidas import download_match, moment, week_start, GROUPS

VERSION = 5
SNIPERS = {'AWM', 'M24', 'Kar98k', 'Win94', 'Winchester', 'MosinNagant', 'L6', 'LynxAMR'}
DMRS = {'SKS', 'Mini14', 'Mk14', 'FNFal', 'QBU88', 'VSS', 'Mk12', 'Dragunov'}
CATEGORIES = ('sniper', 'dmr', 'outras')
ITEMS = {
    'Item_Boost_EnergyDrink_C': 'boost', 'Item_Boost_PainKiller_C': 'boost',
    'Item_Boost_AdrenalineSyringe_C': 'boost',
    'Item_Heal_FirstAid_C': 'cura', 'Item_Heal_MedKit_C': 'cura',
    'Item_Heal_Bandage_C': 'cura', 'Item_Weapon_SmokeBomb_C': 'fumaca',
    'Item_Weapon_Grenade_C': 'granada',
    'Item_Weapon_FlashBang_C': 'granada', 'Item_Weapon_Molotov_C': 'granada',
    'Item_Weapon_BluezoneGrenade_C': 'granada',
}
ITEM_DETAILS = {
    'Item_Heal_FirstAid_C': 'kits',
    'Item_Heal_MedKit_C': 'kits',
}

def weapon_category(name):
    if not isinstance(name, str) or not name.startswith('Weap') or not name.endswith('_C'):
        return None
    weapon = name[4:-2]
    if weapon in SNIPERS:
        return 'sniper'
    if weapon in DMRS:
        return 'dmr'
    # Unknown identifiers are explicitly separate rather than mislabeled as AR/SMG.
    others = {'AK47','M16A4','SCAR-L','M416','HK416','AUG','Groza','BerylM762',
              'Mk47Mutant','G36C','QBZ95','ACE32','FAMAS','P90','MP5K','UMP',
              'UMP9','Vector','UZI','Thompson','BizonPP19','JS9','MP9','MP7',
              'DP28','M249','MG3','Saiga12','S1897','DBS','OriginS12',
              'S686','M1911','M9','NagantM1895','DesertEagle','G18','vz61Skorpion',
              'Sawnoff','Crossbow','Pan','Machete','Cowbar','Sickle','Mortar','PanzerFaust100M'}
    return 'outras' if weapon in others else None

def weapon_name(name):
    """Nome canônico das armas classificadas pelo coletor."""
    if weapon_category(name) is None:
        return None
    return name[4:-2]

def kill_target_type(account_id):
    if not isinstance(account_id, str):
        return None
    normalized = account_id.casefold()
    if normalized.startswith('ai.'):
        return 'bot'
    if normalized.startswith('account.'):
        return 'player'
    return None

def empty_player():
    return {'hs': dict.fromkeys(CATEGORIES, 0), 'hs_nao_classificados': 0,
            'kills_bot': 0, 'kills_player': 0,
            'dano_azul': 0, 'dano_queda': 0, 'mortes_azul': 0,
            'armas': {},
            'coletados': dict.fromkeys(('boost','cura','fumaca','granada','municao','kits'), 0),
            'usados': dict.fromkeys(('boost','cura','fumaca','granada','kits'), 0),
            'mortes': [], 'vida_baixa_sem_cura_estimada': 0}

def parse_events(events, allowed, rivalry_events=None, enemy_kills=None):
    if not isinstance(events, list) or not any(e.get('_T') == 'LogMatchEnd' for e in events):
        raise ValueError('Telemetria incompleta: sem encerramento.')
    rows = {aid: empty_player() for aid in allowed}
    bags = {aid: {} for aid in allowed}
    seen_players = set()
    warnings = set()
    seen_kills = set()
    rivalry_events = rivalry_events if rivalry_events is not None else []
    enemy_kills = enemy_kills if enemy_kills is not None else []
    dead = set()
    started = set()
    thrown = set()
    weapon_hits = set()
    weapon_matches = set()
    def account(character):
        return (character or {}).get('accountId')
    for e in sorted(events, key=lambda x: x.get('_D', '')):
        kind = e.get('_T')
        if kind != 'LogMatchStart' and (e.get('common') or {}).get('isGame', 1) < 0.5:
            continue
        aid = account(e.get('character'))
        if kind == 'LogMatchStart':
            for wrapper in e.get('characters', []):
                who = account(wrapper.get('character', wrapper))
                if who in rows:
                    started.add(who)
                    seen_players.add(who)
        if kind == 'LogPlayerRedeploy' and aid in rows:
            bags[aid] = {}
            dead.discard(aid)
        if kind == 'LogPlayerUseThrowable':
            who = account(e.get('attacker'))
            item_id = (e.get('weapon') or {}).get('itemId', '')
            cat = ITEMS.get(item_id)
            key = (who, e.get('attackId'))
            if who in rows and cat in ('fumaca', 'granada') and key not in thrown:
                thrown.add(key)
                rows[who]['usados'][cat] += 1
                # Throwable consumption can also have LogItemUse: balance is uncertain.
                warnings.add(who)
        if aid in dead and kind.startswith('LogItem'):
            continue
        if aid in rows:
            seen_players.add(aid)
        if kind == 'LogWeaponFireCount':
            owner = account(e.get('character'))
            weapon = weapon_name(e.get('weaponId'))
            shots = e.get('fireCount')
            if owner in rows and weapon and isinstance(shots, int) and shots > 0:
                stats = rows[owner]['armas'].setdefault(
                    weapon, {'disparos':0, 'acertos':0, 'dano':0.0, 'partidas':0})
                stats['disparos'] += shots
                weapon_matches.add((owner, weapon))
                seen_players.add(owner)
        if kind == 'LogPlayerTakeDamage':
            attacker = e.get('attacker') or {}
            attacker_id = account(attacker)
            victim = e.get('victim') or {}
            vid = account(e.get('victim'))
            weapon = weapon_name(e.get('damageCauserName'))
            damage = e.get('damage')
            damage = max(0, damage) if isinstance(damage, (int,float)) else 0
            same_team = (attacker.get('teamId') is not None
                         and attacker.get('teamId') == victim.get('teamId'))
            if attacker_id in rows and attacker_id != vid and not same_team and weapon and damage > 0:
                stats = rows[attacker_id]['armas'].setdefault(
                    weapon, {'disparos':0, 'acertos':0, 'dano':0.0, 'partidas':0})
                stats['dano'] += damage
                attack_id = e.get('attackId')
                hit = (attacker_id, weapon, attack_id)
                if attack_id is not None and hit not in weapon_hits:
                    weapon_hits.add(hit)
                    stats['acertos'] += 1
                weapon_matches.add((attacker_id, weapon))
                seen_players.add(attacker_id)
            if vid in rows:
                seen_players.add(vid)
                if e.get('damageTypeCategory') == 'Damage_BlueZone':
                    rows[vid]['dano_azul'] += damage
                elif e.get('damageTypeCategory') in ('Damage_Instant_Fall', 'Damage_Fall'):
                    rows[vid]['dano_queda'] += damage
        if aid in rows and kind in ('LogItemPickup','LogItemPickupFromLootbox',
                'LogItemPickupFromCarepackage','LogItemPickupFromCustomPackage',
                'LogItemPickupFromVehicleTrunk','LogItemDrop','LogItemUse','LogItemPutToVehicleTrunk'):
            item = e.get('item') or {}
            item_id = item.get('itemId', '')
            category = ITEMS.get(item_id)
            detail = ITEM_DETAILS.get(item_id)
            ammo = item_id.startswith('Item_Ammo_')
            if category or ammo:
                count = item.get('stackCount')
                count = count if isinstance(count,int) and count > 0 else 1
                bag = bags[aid]
                pickup = kind.startswith('LogItemPickup')
                if pickup:
                    bag[item_id] = bag.get(item_id, 0) + count
                    rows[aid]['coletados'][category or 'municao'] += count
                    if detail:
                        rows[aid]['coletados'][detail] += count
                else:
                    # A use consumes one item; stackCount is not necessarily consumed quantity.
                    count = 1 if kind == 'LogItemUse' else count
                    if bag.get(item_id, 0) < count:
                        warnings.add(aid)
                    bag[item_id] = max(0, bag.get(item_id, 0) - count)
                    if kind == 'LogItemUse' and category in ('boost', 'cura'):
                        rows[aid]['usados'][category] += count
                        if detail:
                            rows[aid]['usados'][detail] += count
        if kind == 'LogPlayerPosition' and aid in rows:
            health = (e.get('character') or {}).get('health')
            if isinstance(health,(int,float)) and 0 < health <= 50:
                if sum(n for item,n in bags[aid].items() if ITEMS.get(item) == 'cura') == 0:
                    rows[aid]['vida_baixa_sem_cura_estimada'] += 1
        if kind in ('LogPlayerKillV2','LogPlayerKill'):
            victim = e.get('victim') or {}
            killer = e.get('killer') or {}
            vid, kid = account(victim), account(killer)
            # Different deaths after redeploy count separately; duplicate logs do not.
            identity = (vid, e.get('_D'), e.get('attackId'))
            if identity in seen_kills:
                continue
            seen_kills.add(identity)
            info = (e.get('killerDamageInfo') or {}) if kind == 'LogPlayerKillV2' else e
            if kid in rows and vid and kid != vid:
                seen_players.add(kid)
                killer_team = killer.get('teamId')
                victim_team = victim.get('teamId')
                team_kill = (killer_team is not None and killer_team == victim_team)
                valid_kill = not team_kill and kid not in (e.get('teamKillers_AccountId') or []) and not e.get('isSuicide')
                opposing_teams = (killer_team is not None and victim_team is not None
                                  and killer_team != victim_team)
                if kid in rows and vid in rows and opposing_teams and valid_kill:
                    rivalry_events.append({'killer_account_id':kid, 'victim_account_id':vid})
                target_type = kill_target_type(vid) if valid_kill else None
                victim_name = victim.get('name')
                if (kid in rows and vid not in rows and opposing_teams and target_type == 'player'
                        and isinstance(victim_name,str) and victim_name.strip()):
                    enemy_kills.append({'killer_account_id':kid, 'victim_account_id':vid,
                                         'victim_nick':victim_name.strip()})
                if target_type:
                    rows[kid]['kills_' + target_type] += 1
                    if info.get('damageReason') == 'HeadShot':
                        cat = weapon_category(info.get('damageCauserName'))
                        if cat:
                            rows[kid]['hs'][cat] += 1
                        else:
                            rows[kid]['hs_nao_classificados'] += 1
            if vid in rows:
                seen_players.add(vid)
                finish = (e.get('finishDamageInfo') or {}) if kind == 'LogPlayerKillV2' else e
                if finish.get('damageTypeCategory') == 'Damage_BlueZone':
                    rows[vid]['mortes_azul'] += 1
                balance = {cat: sum(n for item,n in bags[vid].items() if ITEMS.get(item) == cat)
                           for cat in ('boost','cura','fumaca','granada')}
                rows[vid]['mortes'].append({'at':e.get('_D'), 'saldo_estimado':balance,
                                           'eventos_inconsistentes': vid in warnings or vid not in started})
                dead.add(vid)
                bags[vid] = {}
    for owner, weapon in weapon_matches:
        rows[owner]['armas'][weapon]['partidas'] += 1
    # Unobserved members must be retried, never counted as all-zero observations.
    return {aid: {**r, 'eventos_inconsistentes': aid in warnings or aid not in started} for aid,r in rows.items() if aid in seen_players}

def download_events(url):
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname != 'telemetry-cdn.pubg.com':
        raise ValueError('URL de telemetria fora do CDN oficial.')
    req = Request(url, headers={'Accept-Encoding':'gzip','Accept':'application/json'})
    with urlopen(req, timeout=20) as response:
        data = response.read(40_000_001)
        if len(data) > 40_000_000:
            raise ValueError('Telemetria excede limite.')
        if data[:2] == b'\x1f\x8b':
            data = gzip.decompress(data)
        return json.loads(data)

def enrich_match(record, roster):
    payload = download_match(record['id'])
    if not payload:
        raise ValueError('Partida indisponível.')
    url = next((i.get('attributes',{}).get('URL') for i in payload.get('included',[])
                if i.get('type') == 'asset' and i.get('attributes',{}).get('name') == 'telemetry'), None)
    if not url:
        raise ValueError('Sem asset de telemetria.')
    allowed = set(record['players']) & set(roster)
    rivalry_events = []
    enemy_kills = []
    result = parse_events(download_events(url), allowed, rivalry_events, enemy_kills)
    if not allowed.issubset(result):
        raise ValueError('Telemetria sem todos os participantes esperados.')
    return {'version': VERSION, 'players':result, 'rivalries':rivalry_events,
            'enemy_kills':enemy_kills}

def collect_telemetry(cache, resolved, now, max_matches=2000, budget_seconds=600, fetch=None, season_id=None):
    roster = {aid:nick for nick,aid in resolved.items()}
    fetch = fetch or enrich_match
    candidates = []
    for m in cache.get('partidas',{}).values():
        if m.get('status') != 'normal' or moment(m['at']) > now:
            continue
        members = set(m.get('players',{})) & set(roster)
        tele = m.get('telemetria',{})
        recent = moment(m['at']) >= now - timedelta(days=30)
        needs_rivalry_data = len(members) >= 2 and not isinstance(tele.get('rivalries'),list)
        needs_enemy_data = bool(members) and not isinstance(tele.get('enemy_kills'),list)
        season_backfill = bool(season_id and m.get('season_id') == season_id and members
                               and (needs_rivalry_data or needs_enemy_data))
        if not (recent or season_backfill):
            continue
        needs_player_data = (tele.get('version') != VERSION
                             or not members.issubset(tele.get('players',{})))
        if needs_player_data or needs_rivalry_data or needs_enemy_data:
            candidates.append(m)
    candidates.sort(key=lambda m:m['at'], reverse=True)
    # Reserva trabalho para semanas anteriores: o mês não deve esperar toda a semana.
    local = now.astimezone(week_start(now).tzinfo)
    month_start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start_week = week_start(now)
    monthly_backfill = sorted(
        (m for m in candidates if month_start <= moment(m['at']) < start_week),
        key=lambda m: m['at'])
    current = [m for m in candidates if moment(m['at']) >= start_week]
    other = [m for m in candidates if moment(m['at']) < min(month_start, start_week)]
    balanced = []
    for index in range(max(len(monthly_backfill), len(current))):
        if index < len(monthly_backfill):
            balanced.append(monthly_backfill[index])
        if index < len(current):
            balanced.append(current[index])
    candidates = (balanced + other)[:max_matches]
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(0,len(candidates),4):
            if time.monotonic()-started >= budget_seconds:
                break
            futures = {pool.submit(fetch,m,roster):m for m in candidates[i:i+4]}
            for future in as_completed(futures):
                try:
                    futures[future]['telemetria'] = future.result()
                except Exception:
                    pass  # Not success: remains pending and is excluded from rankings.
    return build_report(cache, resolved, now, season_id=season_id)

def build_report(cache, resolved, now, season_id=None):
    roster = {aid:nick for nick,aid in resolved.items()}
    local = now.astimezone(week_start(now).tzinfo)
    current_week = week_start(now)
    month = local.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    periods = [('semana', current_week), ('mes', month)]
    if season_id:
        periods.append(('temporada', None))
    result = {'schema_version':5,'season_id':season_id,'updated_at':now.isoformat(),'periodos':{},
              'aviso':'Somente partidas oficiais com telemetria recuperada. Cobertura parcial; sem dados não significa zero. Semana de segunda a domingo e mês civil no horário de Brasília. Headshots são abates creditados na cabeça, não todos os tiros na cabeça. Saldos de itens são estimativas, sem certeza de mochila vazia. Munição: coleta observada, sem saldo confiável.'}
    for label,start in periods:
        groups = {}
        for group,modes in GROUPS.items():
            totals = {}
            known,covered = 0,0
            rivalry_known,rivalry_covered = 0,0
            rivalry_pairs = {}
            enemy_known,enemy_covered = 0,0
            enemy_pairs = {}
            enemy_names = {}
            before_week = 0
            analyzed_dates = []
            known_dates = []
            for m in cache.get('partidas',{}).values():
                if m.get('status') != 'normal' or m.get('mode') not in modes or moment(m['at']) > now:
                    continue
                if label == 'temporada' and m.get('season_id') != season_id:
                    continue
                if start is not None and moment(m['at']) < start:
                    continue
                members = set(m['players']) & set(roster)
                if not members:
                    continue
                known += 1
                enemy_known += 1
                if len(members) >= 2:
                    rivalry_known += 1
                known_dates.append(m['at'])
                tele = m.get('telemetria', {})
                if tele.get('version') != VERSION:
                    continue
                data = tele.get('players', {})
                if members.issubset(data):
                    covered += 1
                    before_week += int(moment(m['at']) < current_week)
                    analyzed_dates.append(m['at'])
                    pair_events = tele.get('rivalries')
                    if len(members) >= 2 and isinstance(pair_events,list):
                        rivalry_covered += 1
                        for pair in pair_events:
                            killer = pair.get('killer_account_id')
                            victim = pair.get('victim_account_id')
                            if killer in members and victim in members and killer != victim:
                                key = (killer,victim)
                                rivalry_pairs[key] = rivalry_pairs.get(key,0) + 1
                    enemy_events = tele.get('enemy_kills')
                    if isinstance(enemy_events,list):
                        enemy_covered += 1
                        for event in enemy_events:
                            killer = event.get('killer_account_id')
                            victim = event.get('victim_account_id')
                            nickname = event.get('victim_nick')
                            if (killer in members and isinstance(victim,str)
                                    and kill_target_type(victim) == 'player' and victim not in roster
                                    and isinstance(nickname,str) and nickname.strip()):
                                enemy_names[victim] = nickname.strip()
                                key = (killer,victim)
                                enemy_pairs[key] = enemy_pairs.get(key,0) + 1
                for aid in members & set(data):
                    p = totals.setdefault(aid, {'nick':roster[aid], 'account_id':aid,'partidas':0,
                        'hs':dict.fromkeys(CATEGORIES,0), 'recorde_hs':0, 'recorde_partida':None,
                        'hs_nao_classificados':0,'kills_bot':0,'kills_player':0,'dano_azul':0,'dano_queda':0,'mortes_azul':0,
                        'armas':{},
                        'coletados':dict.fromkeys(('boost','cura','fumaca','granada','municao','kits'),0),
                        'usados':dict.fromkeys(('boost','cura','fumaca','granada','kits'),0),
                        'mortes':0,'mortes_validas':0,'mortes_saldo_zero':dict.fromkeys(('boost','cura','fumaca','granada'),0),
                        'eventos_inconsistentes':0, 'vida_baixa_sem_cura_estimada':0})
                    raw = data[aid]
                    p['partidas'] += 1
                    for cat in CATEGORIES:
                        p['hs'][cat] += raw['hs'][cat]
                    hs = sum(raw['hs'].values())
                    if hs > p['recorde_hs']:
                        p['recorde_hs'],p['recorde_partida'] = hs,m['id']
                    for key in ('hs_nao_classificados','kills_bot','kills_player','dano_azul','dano_queda','mortes_azul','vida_baixa_sem_cura_estimada'):
                        p[key] += raw[key]
                    for key in ('coletados','usados'):
                        for cat,v in raw[key].items():
                            p[key][cat] += v
                    for weapon,stats in raw.get('armas',{}).items():
                        current = p['armas'].setdefault(
                            weapon, {'disparos':0, 'acertos':0, 'dano':0.0, 'partidas':0})
                        for metric in ('disparos','acertos','dano','partidas'):
                            current[metric] += stats.get(metric,0)
                    p['eventos_inconsistentes'] += int(raw.get('eventos_inconsistentes',False))
                    for death in raw['mortes']:
                        p['mortes'] += 1
                        if not death['eventos_inconsistentes']:
                            p['mortes_validas'] += 1
                            for cat,v in death['saldo_estimado'].items():
                                p['mortes_saldo_zero'][cat] += int(v == 0)
            rows = sorted(totals.values(),key=lambda p:p['nick'].casefold())
            medals = {}
            for cat in CATEGORIES:
                best = max((p['hs'][cat] for p in rows),default=0)
                medals[cat] = [p['nick'] for p in rows if best > 0 and p['hs'][cat] == best]
            duel_rows = [
                {'matador_account_id':killer, 'matador':roster[killer],
                 'vitima_account_id':victim, 'vitima':roster[victim], 'eliminacoes':count}
                for (killer,victim),count in rivalry_pairs.items()
            ]
            duel_rows.sort(key=lambda row:(-row['eliminacoes'],row['matador'].casefold(),row['vitima'].casefold()))
            killer_totals = {}
            victim_totals = {}
            for duel in duel_rows:
                killer = duel['matador_account_id']; victim = duel['vitima_account_id']; count = duel['eliminacoes']
                killer_totals.setdefault(killer,{'account_id':killer,'nick':roster[killer],'eliminacoes':0,'vitimas':[]})['eliminacoes'] += count
                killer_totals[killer]['vitimas'].append({'nick':roster[victim],'eliminacoes':count})
                victim_totals.setdefault(victim,{'account_id':victim,'nick':roster[victim],'eliminacoes':0,'matadores':[]})['eliminacoes'] += count
                victim_totals[victim]['matadores'].append({'nick':roster[killer],'eliminacoes':count})
            matadores = sorted(killer_totals.values(),key=lambda row:(-row['eliminacoes'],row['nick'].casefold()))
            vitimas = sorted(victim_totals.values(),key=lambda row:(-row['eliminacoes'],row['nick'].casefold()))
            for row in matadores:
                row['vitimas'].sort(key=lambda item:(-item['eliminacoes'],item['nick'].casefold()))
            for row in vitimas:
                row['matadores'].sort(key=lambda item:(-item['eliminacoes'],item['nick'].casefold()))
            enemy_duels = [
                {'matador_account_id':killer, 'matador':roster[killer],
                 'vitima_account_id':victim, 'vitima':enemy_names[victim], 'eliminacoes':count}
                for (killer,victim),count in enemy_pairs.items()
            ]
            enemy_duels.sort(key=lambda row:(-row['eliminacoes'],row['vitima'].casefold(),row['matador'].casefold()))
            target_totals = {}
            for duel in enemy_duels:
                victim = duel['vitima_account_id']; killer = duel['matador_account_id']; count = duel['eliminacoes']
                target_totals.setdefault(victim,{'account_id':victim,'nick':enemy_names[victim],
                    'eliminacoes':0,'mais_eliminado_por':[]})['eliminacoes'] += count
                target_totals[victim]['mais_eliminado_por'].append({'nick':roster[killer],'eliminacoes':count})
            targets = sorted(target_totals.values(),key=lambda row:(-row['eliminacoes'],row['nick'].casefold()))
            for row in targets:
                row['mais_eliminado_por'].sort(key=lambda item:(-item['eliminacoes'],item['nick'].casefold()))
            groups[group] = {'partidas_conhecidas':known,'partidas_analisadas':covered,
                             'jogadores':rows,'medalhas':medals,
                             'confrontos_cla':{'partidas_conhecidas':rivalry_known,
                                'partidas_analisadas':rivalry_covered,
                                'total_eliminacoes':sum(rivalry_pairs.values()),
                                'matadores':matadores,'vitimas':vitimas,'duplas':duel_rows},
                             'alvos_cla':{'partidas_conhecidas':enemy_known,
                                'partidas_analisadas':enemy_covered,
                                'total_eliminacoes':sum(enemy_pairs.values()),
                                'alvos':targets,'duplas':enemy_duels},
                             'partidas_anteriores_semana':before_week,
                             'primeira_partida_analisada':min(analyzed_dates, default=None),
                             'ultima_partida_analisada':max(analyzed_dates, default=None)}
        result['periodos'][label] = {'inicio':start.isoformat() if start else min((m['at'] for m in cache.get('partidas', {}).values() if m.get('season_id') == season_id and m.get('status') == 'normal'), default=None),'ate':now.isoformat(),'grupos':groups}
    return result

def tag_season_matches(cache, season_id, match_ids):
    """A API de estatísticas da temporada confirma a qual temporada cada partida pertence."""
    seasons = cache.setdefault('temporadas', {})
    ids = set(seasons.get(season_id, [])) | set(match_ids)
    seasons[season_id] = sorted(ids)
    for mid, record in cache.get('partidas', {}).items():
        if mid in ids:
            record['season_id'] = season_id

def archive_blue_awards(cache, archive, resolved, now):
    """Acrescenta troféus de telemetria às semanas encerradas."""
    roster = {aid:nick for nick,aid in resolved.items()}
    trophy_fields = {'caneta':'dano_azul', 'botkiller':'kills_bot', 'playerkiller':'kills_player'}
    for week in archive.get('semanas', []):
        start = week_start(moment(week['inicio_semana']))
        end = start + timedelta(days=7)
        if end > now:
            continue
        for group, modes in GROUPS.items():
            totals = {}
            for record in cache.get('partidas', {}).values():
                if record.get('status') != 'normal' or record.get('mode') not in modes or not start <= moment(record['at']) < end:
                    continue
                tele = record.get('telemetria', {})
                if tele.get('version') != VERSION:
                    continue
                for aid, raw in tele.get('players', {}).items():
                    if aid not in roster:
                        continue
                    p = totals.setdefault(aid, {'nick':roster[aid], 'partidas':0, **dict.fromkeys(trophy_fields,0)})
                    p['partidas'] += 1
                    for trophy, field in trophy_fields.items():
                        p[trophy] += raw.get(field, 0)
            for trophy in trophy_fields:
                best = max((p[trophy] for p in totals.values()), default=0)
                if best > 0:
                    winners = sorted(
                        [dict(nick=p['nick'], valor=p[trophy], partidas=p['partidas'])
                         for p in totals.values() if p[trophy] == best],
                        key=lambda p:p['nick'].casefold())
                    week.setdefault('grupos', {}).setdefault(group, {})[trophy] = winners
    return archive
