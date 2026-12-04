import json
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
import telemetria as t
import recuperar_partidas as rp
import atualizar_ranking as ar

# Windows local sem tzdata: fixtures de outubro de 2026, UTC-3.
try:
    rp.ZoneInfo('America/Sao_Paulo')
except Exception:
    rp.ZoneInfo = lambda name: timezone(timedelta(hours=-3))

A='account.a'
B='account.b'
def char(a, team=1):
    return {'accountId':a, 'teamId':team}
def event(kind, sec=0, **kw):
    return {'_T':kind, '_D':f'2026-10-23T12:00:{sec:02d}Z', 'common':{'isGame':1}, **kw}
def frame(events):
    return [event('LogMatchStart',characters=[{'character':char(A)},{'character':char(B,2)}]), *events, event('LogMatchEnd',59)]
def kill(weapon='WeapKar98k_C',sec=20,reason='HeadShot',team=2):
    return event('LogPlayerKillV2',sec,killer=char(A),victim=char(B,team),
      killerDamageInfo={'damageReason':reason,'damageCauserName':weapon},
      finishDamageInfo={},attackId=sec)
class TelemetryTests(unittest.TestCase):
    def test_rivalries_only_count_confirmed_member_kills_on_opposing_teams(self):
        cross=kill(sec=30,reason='TorsoShot')
        team=kill(sec=31,reason='TorsoShot',team=1)
        rivalries=[]
        t.parse_events(frame([cross,cross,team]),{A,B},rivalries)
        self.assertEqual(rivalries,[{'killer_account_id':A,'victim_account_id':B}])

    def test_rivalry_rankings_aggregate_killers_victims_and_coverage(self):
        now=datetime(2026,12,3,16,tzinfo=timezone.utc)
        def record(mid,players,pairs,enemies):
            raw={aid:t.empty_player() for aid in players}
            return {'id':mid,'at':'2026-12-02T12:00:00Z','mode':'squad-fpp','status':'normal',
                    'season_id':'s77','players':{aid:{} for aid in players},
                    'telemetria':{'version':t.VERSION,'players':raw,'rivalries':pairs,'enemy_kills':enemies}}
        cache={'partidas':{
            'one':record('one',[A,B],[{'killer_account_id':A,'victim_account_id':B},
                                      {'killer_account_id':A,'victim_account_id':B},
                                      {'killer_account_id':B,'victim_account_id':A}],
                         [{'killer_account_id':A,'victim_account_id':'account.enemy.1','victim_nick':'TargetOne'},
                          {'killer_account_id':A,'victim_account_id':'account.enemy.1','victim_nick':'TargetOne'},
                          {'killer_account_id':B,'victim_account_id':'account.enemy.2','victim_nick':'TargetTwo'}]),
            'two':record('two',[A,'account.c'],[{'killer_account_id':A,'victim_account_id':'account.c'}],
                         [{'killer_account_id':A,'victim_account_id':'account.enemy.1','victim_nick':'TargetOne'}])}}
        roster={'Alpha':A,'Beta':B,'Gamma':'account.c'}
        report=t.build_report(cache,roster,now,season_id='s77')
        row=report['periodos']['semana']['grupos']['todos']['confrontos_cla']
        self.assertEqual(row['partidas_conhecidas'],2)
        self.assertEqual(row['partidas_analisadas'],2)
        self.assertEqual(row['total_eliminacoes'],4)
        self.assertEqual(row['matadores'][0]['nick'],'Alpha')
        self.assertEqual(row['matadores'][0]['eliminacoes'],3)
        self.assertEqual(row['matadores'][0]['vitimas'][0],{'nick':'Beta','eliminacoes':2})
        self.assertEqual(row['vitimas'][0]['nick'],'Beta')
        self.assertEqual(row['duplas'][0]['eliminacoes'],2)
        targets=report['periodos']['semana']['grupos']['todos']['alvos_cla']
        self.assertEqual(targets['partidas_conhecidas'],2)
        self.assertEqual(targets['partidas_analisadas'],2)
        self.assertEqual(targets['total_eliminacoes'],4)
        self.assertEqual(targets['alvos'][0]['nick'],'TargetOne')
        self.assertEqual(targets['alvos'][0]['eliminacoes'],3)
        self.assertEqual(targets['alvos'][0]['mais_eliminado_por'][0],{'nick':'Alpha','eliminacoes':3})
        self.assertEqual(targets['duplas'][0]['eliminacoes'],3)

    def test_rivalry_backfill_reprocesses_current_season_matches_older_than_30_days(self):
        now=datetime(2026,12,3,16,tzinfo=timezone.utc)
        raw={A:t.empty_player(),B:t.empty_player()}
        record={'id':'old-season-match','at':'2026-09-01T12:00:00Z','mode':'squad-fpp',
                'status':'normal','season_id':'s88','players':{A:{},B:{}},
                'telemetria':{'version':t.VERSION,'players':raw}}
        cache={'partidas':{record['id']:record}}
        calls=[]
        def fetch(match,roster):
            calls.append(match['id'])
            return {'version':t.VERSION,'players':raw,
                    'rivalries':[{'killer_account_id':A,'victim_account_id':B}],
                    'enemy_kills':[{'killer_account_id':A,'victim_account_id':'account.enemy.1','victim_nick':'TargetOne'}]}
        report=t.collect_telemetry(cache,{'Alpha':A,'Beta':B},now,fetch=fetch,season_id='s88')
        self.assertEqual(calls,['old-season-match'])
        season=report['periodos']['temporada']['grupos']['todos']['confrontos_cla']
        self.assertEqual(season['partidas_analisadas'],1)
        self.assertEqual(season['total_eliminacoes'],1)

    def test_enemy_kills_only_list_named_players_killed_by_clan_members(self):
        first=kill(sec=30,reason='TorsoShot')
        first['victim']=char('account.enemy.1',2);first['victim']['name']='TargetOne'
        duplicate=kill(sec=30,reason='TorsoShot')
        duplicate['victim']=dict(first['victim'])
        bot=kill(sec=31,reason='TorsoShot')
        bot['victim']=char('ai.bot-1',2);bot['victim']['name']='Bot'
        no_name=kill(sec=32,reason='TorsoShot')
        no_name['victim']=char('account.enemy.2',2)
        clan_victim=kill(sec=33,reason='TorsoShot')
        reverse=event('LogPlayerKillV2',34,killer=char('account.enemy.3',2),victim=char(A,1),
                      killerDamageInfo={},finishDamageInfo={},attackId=34)
        enemy_kills=[]
        t.parse_events(frame([first,duplicate,bot,no_name,clan_victim,reverse]),{A,B},[],enemy_kills)
        self.assertEqual(enemy_kills,[{'killer_account_id':A,'victim_account_id':'account.enemy.1',
                                       'victim_nick':'TargetOne'}])

    def test_categories_and_kills(self):
        self.assertEqual(t.weapon_category('WeapWinchester_C'),'sniper')
        self.assertEqual(t.weapon_category('WeapFNFal_C'),'dmr')
        self.assertIsNone(t.weapon_category('WeapUnknown_C'))
        events=frame([kill(),kill('WeapMini14_C',21),kill('WeapM416_C',22),kill('WeapUnknown_C',23)])
        p=t.parse_events(events,{A,B})[A]
        self.assertEqual(p['hs'],{'sniper':1,'dmr':1,'outras':1})
        self.assertEqual(p['hs_nao_classificados'],1)

    def test_weapon_shots_hits_and_damage(self):
        shots=[
            event('LogWeaponFireCount',1,character=char(A),weaponId='WeapM416_C',fireCount=10),
            event('LogWeaponFireCount',2,character=char(A),weaponId='WeapM416_C',fireCount=10),
        ]
        def damage(sec,attack_id,amount):
            return event('LogPlayerTakeDamage',sec,attacker=char(A),victim=char(B,2),
                attackId=attack_id,damage=amount,damageTypeCategory='Damage_Gun',
                damageCauserName='WeapM416_C')
        p=t.parse_events(frame(shots+[damage(3,7,50),damage(4,7,20),damage(5,8,80)]),{A})[A]
        self.assertEqual(p['armas']['M416'],
            {'disparos':20,'acertos':2,'dano':150.0,'partidas':1})
    def test_bot_and_player_kill_counts(self):
        bot=kill(sec=10,reason='TorsoShot')
        bot['victim']=char('ai.bot-123',2)
        player=kill(sec=11,reason='TorsoShot')
        team=kill(sec=12,reason='TorsoShot',team=1)
        suicide=event('LogPlayerKillV2',13,killer=char(A),victim=char(A),
            killerDamageInfo={},finishDamageInfo={},attackId=13,isSuicide=True)
        unknown=kill(sec=14,reason='TorsoShot')
        unknown['victim']=char('unknown.1',2)
        parsed=t.parse_events(frame([bot,player,team,suicide,unknown,player]),{A})[A]
        self.assertEqual(parsed['kills_bot'],1)
        self.assertEqual(parsed['kills_player'],1)

    def test_no_teamkill_bodyshot_or_duplicate(self):
        k=kill()
        p=t.parse_events(frame([k,k,kill(sec=21,team=1),kill(sec=22,reason='TorsoShot')]),{A})[A]
        self.assertEqual(p['hs']['sniper'],1)
    def test_early_loot_and_predeath_balance(self):
        pickup=event('LogItemPickup',1,character=char(B,2),item={'itemId':'Item_Heal_FirstAid_C','stackCount':2})
        pickup['common']['isGame']=0.5
        use=event('LogItemUse',2,character=char(B,2),item={'itemId':'Item_Heal_FirstAid_C','stackCount':2})
        after=event('LogItemDrop',30,character=char(B,2),item={'itemId':'Item_Heal_FirstAid_C','stackCount':1})
        p=t.parse_events(frame([pickup,use,kill(),after]),{B})[B]
        self.assertEqual(p['mortes'][0]['saldo_estimado']['cura'],1)
        self.assertFalse(p['mortes'][0]['eventos_inconsistentes'])
        self.assertEqual(p['coletados']['cura'],2)
        self.assertEqual(p['coletados']['kits'],2)
        self.assertEqual(p['usados']['kits'],1)
    def test_inconsistent_and_missing_are_not_zero(self):
        use=event('LogItemUse',2,character=char(B,2),item={'itemId':'Item_Heal_FirstAid_C','stackCount':1})
        p=t.parse_events(frame([use,kill()]),{B,'absent'})
        self.assertTrue(p[B]['mortes'][0]['eventos_inconsistentes'])
        self.assertNotIn('absent',p)
        with self.assertRaises(ValueError):
            t.parse_events([kill()],{A})
    def test_damage_and_redeploy(self):
        dmg=event('LogPlayerTakeDamage',3,victim=char(B,2),damage=37.5,damageTypeCategory='Damage_BlueZone')
        fall=event('LogPlayerTakeDamage',4,victim=char(B,2),damage=12,damageTypeCategory='Damage_Instant_Fall')
        p=t.parse_events(frame([dmg,fall,kill(),event('LogPlayerRedeploy',25,character=char(B,2)),kill(sec=30)]),{B})[B]
        self.assertEqual(p['dano_azul'],37.5)
        self.assertEqual(p['dano_queda'],12)
        self.assertEqual(len(p['mortes']),2)
    def test_period_boundaries_ties_and_coverage(self):
        now=datetime(2026,10,23,16,tzinfo=timezone.utc)
        def m(mid,at,hs=1,covered=True):
            raw=t.empty_player();raw['hs']['sniper']=hs
            raw['kills_bot']=1;raw['kills_player']=2
            return {'id':mid,'at':at,'mode':'squad-fpp','status':'normal','players':{A:{},B:{}},
              **({'telemetria':{'version':t.VERSION,'players':{A:raw,B:raw}}} if covered else {})}
        cache={'partidas':{x['id']:x for x in [
          m('before','2026-10-19T02:59:59Z',9),
          m('start','2026-10-19T03:00:00Z'),
          m('monthbefore','2026-10-01T02:59:59Z',99),
          m('pending','2026-10-22T12:00:00Z',covered=False)]}}
        r=t.build_report(cache,{'Alpha':A,'Beta':B},now)
        g=r['periodos']['semana']['grupos']['todos']
        self.assertEqual(g['partidas_conhecidas'],2)
        self.assertEqual(g['partidas_analisadas'],1)
        self.assertEqual(g['medalhas']['sniper'],['Alpha','Beta'])
        self.assertEqual(g['jogadores'][0]['hs']['sniper'],1)
        self.assertEqual(r['periodos']['mes']['grupos']['todos']['jogadores'][0]['hs']['sniper'],10)
        self.assertEqual(r['periodos']['mes']['grupos']['todos']['jogadores'][0]['kills_bot'],2)
        self.assertEqual(r['periodos']['mes']['grupos']['todos']['jogadores'][0]['kills_player'],4)
        self.assertEqual(r['periodos']['semana']['grupos']['solo']['jogadores'],[])
    def test_retry_and_cache_idempotency(self):
        now=datetime(2026,10,23,16,tzinfo=timezone.utc)
        cache={'partidas':{'m':{'id':'m','at':now.isoformat(),'mode':'squad-fpp','status':'normal','players':{A:{}}}}}
        fetch=lambda m,r: {'version':t.VERSION,'players':{A:t.empty_player()}}
        t.collect_telemetry(cache,{'Alpha':A},now,fetch=fetch)
        def fail(*a): raise AssertionError('cache should avoid fetch')
        report=t.collect_telemetry(cache,{'Alpha':A},now,fetch=fail)
        self.assertEqual(report['periodos']['semana']['grupos']['todos']['partidas_analisadas'],1)
    def test_throwable_use_not_counted_twice(self):
        pickup=event('LogItemPickup',1,character=char(A),item={'itemId':'Item_Weapon_Grenade_C','stackCount':2})
        use=event('LogItemUse',2,character=char(A),item={'itemId':'Item_Weapon_Grenade_C','stackCount':2})
        throw=event('LogPlayerUseThrowable',3,attacker=char(A),weapon={'itemId':'Item_Weapon_Grenade_C'},attackId=1)
        p=t.parse_events(frame([pickup,use,throw,throw]),{A})[A]
        self.assertEqual(p['usados']['granada'],1)
    def test_backfill_balances_month_and_week(self):
        now=datetime(2026,10,23,16,tzinfo=timezone.utc)
        def match(mid,at):
            return {'id':mid,'at':at,'mode':'squad-fpp','status':'normal','players':{A:{}}}
        records=[match('week1','2026-10-23T12:00:00Z'),
                 match('week2','2026-10-22T12:00:00Z'),
                 match('prior','2026-10-15T12:00:00Z')]
        cache={'partidas':{m['id']:m for m in records}}
        def fetch(m,roster):
            raw=t.empty_player()
            raw['hs']['sniper']=1 if m['id'].startswith('week') else 3
            return {'version':t.VERSION,'players':{A:raw}}
        report=t.collect_telemetry(cache,{'Alpha':A},now,max_matches=2,fetch=fetch)
        month=report['periodos']['mes']['grupos']['todos']
        week=report['periodos']['semana']['grupos']['todos']
        self.assertEqual(month['partidas_analisadas'],2)
        self.assertEqual(week['partidas_analisadas'],1)
        self.assertEqual(month['partidas_anteriores_semana'],1)
        self.assertEqual(month['jogadores'][0]['hs']['sniper'],4)
        self.assertEqual(week['jogadores'][0]['hs']['sniper'],1)
    def test_season_scope_and_reset(self):
        now=datetime(2026,10,23,16,tzinfo=timezone.utc)
        def match(mid,damage,season=None):
            raw=t.empty_player();raw['dano_azul']=damage
            raw['kills_bot']=7 if mid=='current' else 0
            raw['kills_player']=3 if mid=='current' else 0
            return {'id':mid,'at':'2026-10-22T12:00:00Z','mode':'squad-fpp','status':'normal',
                'season_id':season,'players':{A:{}},'telemetria':{'version':t.VERSION,'players':{A:raw}}}
        cache={'partidas':{'current':match('current',25),'old':match('old',200,'s42'),'unknown':match('unknown',500)}}
        t.tag_season_matches(cache,'s43',['current'])
        report=t.build_report(cache,{'Alpha':A},now,season_id='s43')
        row=report['periodos']['temporada']['grupos']['todos']['jogadores'][0]
        raw=cache['partidas']['current']['telemetria']['players'][A]
        raw['armas']={'M416':{'disparos':50,'acertos':15,'dano':350.5,'partidas':1}}
        report=t.build_report(cache,{'Alpha':A},now,season_id='s43')
        row=report['periodos']['temporada']['grupos']['todos']['jogadores'][0]
        self.assertEqual(row['dano_azul'],25)
        self.assertEqual(row['kills_bot'],7)
        self.assertEqual(row['kills_player'],3)
        self.assertEqual(row['partidas'],1)
        self.assertEqual(row['armas']['M416'],
            {'disparos':50,'acertos':15,'dano':350.5,'partidas':1})
        self.assertEqual(cache['temporadas']['s43'],['current'])
        self.assertEqual(report['periodos']['semana']['grupos']['todos']['jogadores'][0]['dano_azul'],725)
        fresh=t.build_report(cache,{'Alpha':A},now,season_id='s44')
        self.assertEqual(fresh['periodos']['temporada']['grupos']['todos']['jogadores'],[])
    def test_blue_week_archive_ties(self):
        now=datetime(2026,10,23,16,tzinfo=timezone.utc)
        raw=t.empty_player();raw['dano_azul']=20;raw['kills_bot']=3;raw['kills_player']=2
        record={'id':'m','at':'2026-10-15T12:00:00Z','mode':'squad-fpp','status':'normal','players':{A:{},B:{}},
                'telemetria':{'version':t.VERSION,'players':{A:raw,B:raw}}}
        archive={'semanas':[{'inicio_semana':'2026-10-12T00:00:00-03:00','grupos':{}}]}
        t.archive_blue_awards({'partidas':{'m':record}},archive,{'Alpha':A,'Beta':B},now)
        winners=archive['semanas'][0]['grupos']['todos']['caneta']
        self.assertEqual([p['nick'] for p in winners],['Alpha','Beta'])
        self.assertEqual(winners[0]['valor'],20)
        self.assertEqual(archive['semanas'][0]['grupos']['todos']['botkiller'][0]['valor'],3)
        self.assertEqual(archive['semanas'][0]['grupos']['todos']['playerkiller'][0]['valor'],2)
        self.assertNotIn('tpp',archive['semanas'][0]['grupos'])
    def test_player_kills_merge_and_score_use_only_players(self):
        alpha={'nick':'Alpha','account_id':A,'partidas':20,'kills':40,'wins':2,'win_rate':10.0,
               'top10_rate':50.0,'adr':100.0,'damage_total':2000,'revives':10,'assists':3,
               'scores':{},'resenha':{'roundsPlayed':20}}
        beta={'nick':'Beta','account_id':B,'partidas':20,'kills':30,'wins':1,'win_rate':5.0,
              'top10_rate':25.0,'adr':50.0,'damage_total':1000,'revives':2,'assists':1,
              'scores':{},'resenha':{'roundsPlayed':20}}
        payload={'updated_at':'2026-11-12T12:00:00+00:00','season_id':'season.1',
                 'grupos':{'todos':[alpha,beta]}}
        telemetry={'periodos':{'temporada':{'grupos':{'todos':{
            'partidas_analisadas':12,'partidas_conhecidas':20,
            'jogadores':[{'nick':'Alpha','account_id':A,'partidas':10,'kills_player':5}]
        }}}}}
        ar.merge_player_kills(payload,telemetry)
        self.assertEqual(alpha['kills_player'],5)
        self.assertEqual(alpha['kills_player_partidas'],10)
        self.assertEqual(alpha['kills_player_por_partida'],0.5)
        self.assertEqual(alpha['scores']['mvp'],350.0)
        self.assertEqual(alpha['scores']['participacao'],68)
        self.assertIsNone(beta['kills_player'])
        self.assertEqual(beta['scores']['participacao'],25)
        self.assertEqual(payload['player_kill_coverage']['todos'],
                         {'partidas_analisadas':12,'partidas_conhecidas':20})
        snapshot=ar.build_snapshot(payload)
        self.assertEqual(snapshot['score_version'],3)
        self.assertEqual(snapshot['grupos']['todos'][0]['kills_player'],5)
        previous={'at':'2026-11-11T12:00:00+00:00','season_id':'season.1','score_version':2,
                  'resenha_version':1,'grupos':{'todos':[{'nick':'Alpha','account_id':A}]}}
        with patch.object(ar,'ZoneInfo',lambda name:timezone(timedelta(hours=-3))):
            history=ar.update_history({'snapshots':[previous]},snapshot,datetime(2026,11,12,12,tzinfo=timezone.utc))
        self.assertEqual({item['score_version'] for item in history['snapshots']},{2,3})

    def test_registration_json(self):
        cache=json.loads(Path('jogadores_cache.json').read_text(encoding='utf-8'))
        self.assertTrue(all(isinstance(v,str) and v.startswith('account.') for v in cache.values()))
        import atualizar_ranking as ar
        members=ar.load_members()
        self.assertIn('Alien--__--',members)
        self.assertIn('TODDNH0',members)
if __name__=='__main__': unittest.main()
