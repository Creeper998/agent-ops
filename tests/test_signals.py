"""All inputs and every explicit write live in an isolated workspace."""
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from agent_ops import signals
from agent_ops.paths import WorkspacePaths


class SignalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.wp = WorkspacePaths.from_env(root, root/'package', root/'home')
        self.now = datetime.now(timezone.utc)
        self.cron = ''
        self.autos = []
        self.calls = []

    def test_r4_evidence_residue(self):
        previous=self.report()["snapshot"]
        directory=self.wp.local_dir/"test-evidence"
        directory.mkdir(parents=True)
        import hashlib
        raw=b"<testsuite/>"
        receipt=directory/(hashlib.sha256(raw).hexdigest()+".xml")
        receipt.write_bytes(raw)
        t=(self.now-timedelta(days=8)).timestamp()
        for path in (receipt,directory): os.utime(path,(t,t))
        current=self.report()
        events=current["signals"]+signals.baseline_diff(previous,current["snapshot"])
        self.assertFalse(any("test-evidence" in e["key"] for e in events))

    def test_r4_watchdog_latest_error(self):
        log=self.wp.workspace_root/"audit.log"
        self.cron=f"0 1 * * * agent-ops audit >> {log}"
        def proof(contents):
            self.write(log,contents)
            e=next(e for e in self.report()["signals"] if e["kind"]=="cron-error")
            self.assertNotIn("private-detail",str(e))
            return e.get("error_fingerprint",e["evidence"])
        old="Traceback (most recent call last):\nValueError: private-detail-A\n"
        new="Traceback (most recent call last):\nValueError: private-detail-B\n"
        self.assertNotEqual(proof(old),proof(old+new))
        self.assertEqual(proof(old+new),proof(new))

    def test_r4_schedule_evidence_ignores_prose_but_tracks_time(self):
        text="## 11. 自动化\n每周日北京时间 21:05 执行 `weekly-deep-audit`\n"
        def fingerprint(day,hour,spec=text):
            self.write(self.wp.spec_file,spec)
            self.autos=[{"name":"weekly-deep-audit","enabled":True,"timezone":"Asia/Shanghai",
                         "rrule":f"FREQ=WEEKLY;BYDAY={day};BYHOUR={hour};BYMINUTE=5"}]
            e=next(e for e in self.report()["signals"] if e["kind"]=="spec-cron-drift")
            return e.get("schedule_fingerprint",e["evidence"])
        self.assertNotEqual(fingerprint("MO",21),fingerprint("TU",21))
        self.assertNotEqual(fingerprint("TU",21),fingerprint("TU",22))
        self.assertEqual(fingerprint("TU",22),fingerprint("TU",22,"\n"+text))

    def runner(self, args):
        self.calls.append(args)
        if args == ['crontab', '-l']:
            return 0, self.cron
        if args == ['orca', 'automations', 'list', '--environment', 'local', '--json']:
            return 0, json.dumps({'result': {'automations': self.autos}})
        self.fail(args)

    def report(self):
        return signals.collect(self.wp, runner=self.runner, now=self.now)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(signals.main(args, self.wp, self.runner), 0)
        return out.getvalue()

    def write(self, path, text, age=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if age is not None:
            ts = self.now.timestamp()-age
            os.utime(path, (ts, ts))
        return path

    def kinds(self):
        return {e['kind'] for e in self.report()['signals']}

    def test_readonly_and_relative(self):
        with contextlib.chdir(self.wp.workspace_root), patch.dict(os.environ, AGENT_OPS_WORKSPACE='.'):
            self.assertEqual(WorkspacePaths.from_env().workspace_root, self.wp.workspace_root)
        self.assertIn('首次采集', self.cli())
        self.assertIn('0 新盲区信号', self.cli('--no-write'))
        self.assertFalse(json.loads(self.cli('--json'))['deep_audit_recommended'])
        self.assertEqual(json.loads(self.cli('list-ignored')), [])
        self.assertFalse(self.wp.local_dir.exists())

    def test_baseline_diff(self):
        old = self.report()['snapshot']
        old['repos']['pilot'] = {'branches':['old'], 'worktrees':['one']}
        old['local']['data'] = {'bytes': 0}
        cur = copy.deepcopy(old)
        cur['repos']['pilot'] = {'branches':['new'], 'worktrees':['two']}
        cur['local']['data']['bytes'] = 5*signals.MIB
        cur['local']['new'] = cur['local']['backups'] = {'bytes':0}
        cur['stale_tasks'] = ['slow']
        cur['photo']['bytes'] += 50*signals.MIB
        cur['codex']['bytes'] += 50*signals.MIB-1
        self.assertEqual({e['id'] for e in signals.baseline_diff(old,cur)}, {
            'baseline-removed:pilot/branches/old','baseline-removed:pilot/worktrees/one',
            'baseline-added:pilot/branches/new','baseline-added:pilot/worktrees/two',
            'baseline-added:.local/new','baseline-growth:.local/data','baseline-growth:photo',
            'baseline-added:stale-tasks/slow'})

    def test_snapshot_git_and_residue(self):
        name = "demo-web"
        repo = self.wp.workspace_root/name
        (repo/'.git').mkdir(parents=True)
        def git(args):
            if args[0] != 'git':
                return self.runner(args)
            self.assertIn('--no-optional-locks',args)
            return 0, {'worktree': f'worktree {repo}\0\0worktree {repo}/tree\0\0',
                       'symbolic-ref':'origin/trunk','for-each-ref':'topic\ntrunk\n',
                       'status':' M a\0R  b\0old\0?? other\0'}[args[4]]
        for name2 in ('abandoned','ok.log','rsi-data.jsonl'):
            self.write(self.wp.local_dir/name2,'x',8*signals.DAY)
        for name2 in ('topic.md','归档/old.md','参考/ref.md'):
            self.write(self.wp.task_state_dir/name2,'x',8*signals.DAY)
        r = signals.collect(self.wp, now=self.now, runner=git)
        self.assertEqual(r['snapshot']['repos'][name],dict(branches=['topic'], worktrees=[name+'/tree'],
                                                         dirty=dict(modified=2,untracked=1)))
        self.assertEqual(r['snapshot']['stale_tasks'], ['topic.md'])
        self.assertEqual({e['key'] for e in r['signals'] if e['kind']=='local-residue'}, {'abandoned'})

    def test_save_after_comparing_and_ignore(self):
        self.cli('--save-baseline')
        self.write(self.wp.local_dir/'new', 'test')
        args = ('--kind','BASELINE-ADDED','--key','.local/new')
        self.cli('ignore', *args, '--reason', '预期')
        self.cli('ignore', *args, '--reason', '已核实')
        self.assertEqual(len(json.loads(self.cli('list-ignored'))), 1)
        report = self.report()
        self.assertFalse(report['deep_audit_recommended'])
        self.assertEqual(report['ignored'], [dict(id='baseline-added:.local/new',reason='已核实')])
        self.cli('unignore',*args)
        report = json.loads(self.cli('--json','--write','--save-baseline'))
        self.assertTrue(report['deep_audit_recommended'])
        self.assertEqual(json.loads(self.wp.signals_bundle_json_file.read_text()),report)
        self.assertEqual(self.wp.signals_bundle_file.read_text(),signals.markdown(report))
        self.assertFalse(self.report()['deep_audit_recommended'])

    def test_parameter_errors(self):
        for args in [('--days','0'),('--days','nan'),('--write','--no-write'),
                     ('ignore','--kind',' ','--key','ok','--reason','why'),
                     ('ignore','--kind','ok','--key','two\nlines','--reason','why'),
                     ('ignore','--kind','ok','--key','ok','--reason','x\n')]:
            with self.subTest(args=args), self.assertRaises(SystemExit) as err, contextlib.redirect_stderr(io.StringIO()):
                self.cli(*args)
            self.assertEqual(err.exception.code, 2)
        self.assertFalse(self.wp.local_dir.exists())

    def test_cron_and_errors(self):
        log = self.write(self.wp.workspace_root/'audit log', 'failed=0 失败 0 0 failures')
        self.cron = (f"0 1 * * * /bin/sh -c '/bin/agent-ops audit >> \"{log}\" 2>&1'\n"
                     f'30 5 * * * agent-ops audit > "{log}"\n'
                     f'0 1 * * 0 agent-ops prune > {log.parent}/missing\n'
                     f'0 1 * * * agent-ops sync > {log.parent}/../invalid\n')
        jobs = self.report()['cron']
        self.assertEqual([j['threshold_hours'] for j in jobs], [20,192,30])
        self.assertEqual([j['status'] for j in jobs], ['ok','pending-or-missing','pending-or-missing'])
        self.assertIsNone(jobs[-1]['log'])
        self.assertEqual(self.kinds(),set())
        self.write(log,'failed=9\n'+'x'*40000)
        self.assertEqual(self.kinds(),set())
        for text in ('failed=10','Error: boom','PermissionError','command not found','syntax error',
                     'Traceback (most recent call last):'):
            self.write(log,text,21*3600)
            self.assertEqual(self.kinds(),{'cron-error','cron-stale'})
        self.assertTrue(self.report()['deep_audit_recommended'])

    def test_unavailable_and_spec(self):
        self.write(self.wp.spec_file,'[broken](./scripts/x.py) [ok](#section) [net](https://x) [tmp](./<x>)\n'
                   '## 11. 自动化\n每天 09:00 Orca daily-morning-audit\n## 12. 其他\n')
        self.cron = '30 8 * * * agent-ops audit > /nonexistent/cron.log'
        r = self.report()
        self.assertEqual(self.kinds(),{'broken-spec-link','spec-cron-drift'})
        evidence = next(e['evidence'] for e in r['signals'] if e['kind']=='spec-cron-drift')
        self.assertIn('第 3 行',evidence)
        self.assertIn('30 8', evidence)
        self.autos = [{'name':'daily-morning-audit','enabled':True}]
        self.assertEqual(self.kinds(),{'broken-spec-link'})
        def timeout(args):
            raise subprocess.TimeoutExpired(args, 15)
        r = signals.collect(self.wp, runner=timeout)
        self.assertIsNone(r['cron'])
        self.assertTrue(r['unavailable'])
        self.assertNotIn('spec-cron-drift',{e['kind'] for e in r['signals']})

    def test_friction_privacy_thresholds_and_window(self):
        ts = (self.now-timedelta(hours=1)).replace(tzinfo=None).isoformat()
        def usage(pct):
            return {'type':'event_msg','timestamp':ts,'payload':{'type':'token_count',
                    'rate_limits':{'primary':{'used_percent':pct}},
                    'info':{'total_token_usage':{'input_tokens':100,'cached_input_tokens':84}}}}
        head = [dict(type='session_meta',timestamp=ts,payload={'cwd':'/private/path/src'}),usage(10)]
        end = dict(usage(16),timestamp=self.now.isoformat())
        session = self.wp.codex_sessions_dir/'y'/'example.jsonl'
        self.write(session, '\n'.join(map(json.dumps,head))+'\n'+'private prose'*60000+'\n'+json.dumps(end))
        metrics = [dict(ts=ts,task='test',kind='ops',ci_first_pass=False,duration_min=35,
                        codex_quota_delta_pct=4,codex_input_tokens=0,codex_cache_hit_pct=1),
                   dict(ts=(self.now-timedelta(days=9)).isoformat(),kind='ops')]
        self.write(self.wp.metrics_file, '\n'.join(map(json.dumps,metrics)))
        self.write(self.wp.task_queue_file, json.dumps(dict(id='item',status='blocked',
                   updated_at=(self.now-timedelta(hours=25)).replace(tzinfo=None).isoformat())))
        r = self.report()
        self.assertEqual(self.kinds(),signals.FRICTION|{'queue-stalled'})
        self.assertEqual(len(r['signals']),6)
        self.assertEqual(r['top'][0]['cwd'],'src')
        self.assertAlmostEqual(r['top'][0]['duration_min'],60)
        self.assertEqual(r['top'][0]['quota_pct'],6)
        self.assertNotIn('/private/',json.dumps(r))
        self.assertNotIn('private prose',json.dumps(r))

    def test_single_and_weekly_heartbeat_boundaries(self):
        p = self.wp.workspace_root/'heartbeat'
        for schedule, threshold in [('0 2 * * *', 30), ('0 2 * * 1', 192),
                                    ('0 */12 * * *', 20)]:
            with self.subTest(schedule=schedule):
                self.cron = f'{schedule} agent-ops sync >> {p}'
                self.write(p, 'ok', threshold*3600 - 1)
                self.assertEqual(self.report()['cron'][0]['status'], 'ok')
                self.write(p, 'ok', threshold*3600 + 1)
                self.assertIn('cron-stale', self.kinds())

    def test_cron_percent_before_shell_parsing_and_missing_log(self):
        log = self.wp.workspace_root / 'missing.log'
        for schedule, fmt, unsafe in [
                ('0 1 * * *', '"+%Y-%m-%d"', True), ('@hourly', r'\\%%', True),
                ('@weekly', r'\\%', True), ('@midnight', r'\%', False),
                ('@daily', r'\\\%', False), ('0 1 * * *', '-Iseconds', False)]:
            with self.subTest(schedule=schedule, fmt=fmt):
                self.cron = (f'# example %\nDATE_FMT="+%Y"\n'
                             f'{schedule} date -u {fmt} && agent-ops signals >> {log}')
                report = self.report()
                self.assertEqual(report['cron'][0]['status'], 'pending-or-missing')
                events = [s for s in report['signals'] if s['kind'] == 'cron-syntax']
                self.assertEqual(len(events), int(unsafe))
                self.assertEqual(report['deep_audit_recommended'], unsafe)
                if unsafe:
                    self.assertEqual(events[0]['severity'], 'high')
                    self.assertIn('第 3 行', events[0]['evidence'])

    def test_cron_percent_in_other_commands(self):
        self.cron = '@daily date +%Y'
        self.assertEqual(self.kinds(), {'cron-syntax'})

    def test_calendar_and_reboot_aliases(self):
        log = self.write(self.wp.workspace_root / 'audit.log', 'ok', 90 * signals.DAY)
        for alias, schedule in [('@reboot', '@reboot'), ('@monthly', '0 0 1 * *'),
                                ('@yearly', '0 0 1 1 *'), ('@annually', '0 0 1 1 *')]:
            with self.subTest(alias=alias):
                self.cron = f'{alias} agent-ops audit >> {log} && date +%Y'
                report = self.report()
                self.assertEqual([s['kind'] for s in report['signals']], ['cron-syntax'])
                job, = report['cron']
                self.assertEqual(job['schedules'], [schedule])
                self.assertIsNone(job['threshold_hours'])
                self.assertEqual(job['status'], 'unknown-cadence')

    def test_cron_percent_with_invalid_shell_or_healthy_log(self):
        self.cron = '@daily agent-ops audit "+%Y'
        report = self.report()
        self.assertEqual(report['cron'], [])
        self.assertEqual([s['kind'] for s in report['signals']], ['cron-syntax'])

        log = self.write(self.wp.workspace_root / 'audit.log', 'ok')
        self.cron = rf'@daily date "+\%Y-%m" && agent-ops audit >> {log}'
        report = self.report()
        self.assertEqual(report['cron'][0]['status'], 'ok')
        event, = report['signals']
        self.assertEqual(event['kind'], 'cron-syntax')
        self.assertIn('第 12 列', event['evidence'])

    def test_cron_percent_duplicate_locations_and_ignore(self):
        self.cron = '@daily /usr/bin/date +%Y'
        original, = self.report()['signals']
        self.cron = '0\t0  * * *   /usr/bin/date\t +%Y\n@midnight /usr/bin/date   +%Y'
        event, = self.report()['signals']
        self.assertEqual(event['key'], original['key'])
        for fragment in ('date', '第 1 行命令第 17 列', '第 2 行命令第 18 列'):
            self.assertIn(fragment, event['evidence'])
        self.assertNotIn('/usr/bin', event['evidence'])
        self.cli('ignore', '--kind', 'cron-syntax', '--key', original['key'], '--reason', '已核实')
        self.cron += '\n@weekly /usr/bin/date +%Y\n@daily /usr/bin/date +%m'
        report = self.report()
        self.assertEqual(report['ignored'], [dict(id=original['id'], reason='已核实')])
        self.assertEqual([s['kind'] for s in report['signals']], ['cron-syntax', 'cron-syntax'])

    def test_unsafe_log_paths_and_shell_input_are_never_executed(self):
        marker = self.wp.workspace_root/'touched'
        for raw in ['relative.log', '/tmp/../bad', f'$(touch {marker})',
                    '`date`', '$HOME/log', '//host/share']:
            with self.subTest(raw=raw):
                self.cron = f'0 1 * * * agent-ops audit > {raw}'
                self.assertIsNone(self.report()['cron'][0]['log'])
        self.assertFalse(marker.exists())
        self.assertTrue(all(cmd == ['crontab', '-l'] for cmd in self.calls))

    def test_session_reads_only_bounded_head_and_tail(self):
        meta = json.dumps(dict(type='session_meta', payload={'cwd':'/private/code'},
                               timestamp='2026-01-01T00:00:00')).encode() + b'\n'
        end = json.dumps(dict(timestamp='2026-01-01T01:00:00Z')).encode()
        data = meta + b'x'*(signals.WINDOW*3) + b'\n' + end
        reads = []
        class Measured(io.BytesIO):
            def read(self, size=-1):
                reads.append(size)
                return super().read(size)

        with patch.object(Path, 'open', return_value=Measured(data)):
            row = signals.session_stats(Path('session.jsonl'), len(data))
        self.assertEqual(reads, [signals.WINDOW, signals.WINDOW])
        self.assertEqual(row['duration_min'], 60)
        self.assertEqual(row['cwd'], 'code')

    def test_gate_age_and_budget(self):
        fresh = self.report()
        e = signals.signal('low-cache','a','low','标题','evidence','action')
        self.assertFalse(signals.gate([e]*2,None,self.now))
        self.assertTrue(signals.gate([e]*3,None,self.now))
        baseline = fresh['snapshot'].copy()
        baseline['at'] = (self.now-timedelta(days=14)).replace(tzinfo=None).isoformat()
        self.write(self.wp.signals_baseline_file,json.dumps(baseline))
        self.assertTrue(self.report()['deep_audit_recommended'])
        fresh['signals'] = [dict(e,key=str(i)+'长'*50) for i in range(1000)]
        md = signals.markdown(fresh)
        self.assertLessEqual(len(md.encode()),8192)
        self.assertIn('省略',md)

    def test_corrupt_states_degrade_and_rebuild(self):
        baseline = self.wp.signals_baseline_file
        ignores = self.wp.signals_ignore_file
        self.wp.local_dir.mkdir()
        for payload in (b'', b'{bad', b'\xff', b'null', b'{"repos":42}', b'["wrong"]'):
            with self.subTest(payload=payload):
                baseline.write_bytes(payload)
                ignores.write_bytes(payload)
                report = json.loads(self.cli('--json'))
                self.assertIsNone(report['baseline_at'])
                self.assertEqual({s['key'] for s in report['signals']
                                  if s['kind'] == 'signals-state-corrupt'}, {baseline.name, ignores.name})
                self.assertEqual(baseline.read_bytes(), payload)
                self.assertEqual(ignores.read_bytes(), payload)
                self.cli('--save-baseline')
                with contextlib.redirect_stderr(io.StringIO()):
                    self.cli('ignore', '--kind', 'one', '--key', 'two', '--reason', '可忽略')
                self.assertNotIn('signals-state-corrupt', self.kinds())
                self.assertEqual(json.loads(self.cli('list-ignored'))[0]['key'], 'two')
                ignores.write_bytes(payload)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.cli('unignore', '--kind', 'one', '--key', 'two')
                self.assertEqual(json.loads(ignores.read_text()), [])

    def test_malformed_nested_baseline_and_nonregular_state(self):
        snapshot = self.report()['snapshot']
        snapshot['stale_tasks'] = 'not-a-list'
        self.write(self.wp.signals_baseline_file, json.dumps(snapshot))
        os.mkfifo(self.wp.signals_ignore_file)
        report = self.report()
        self.assertEqual(len([s for s in report['signals'] if s['kind']=='signals-state-corrupt']), 2)
        self.assertIsNone(report['baseline_at'])
        with contextlib.redirect_stderr(io.StringIO()):
            self.cli('unignore', '--kind', 'x', '--key', 'y')
        self.assertTrue(self.wp.signals_ignore_file.is_file())

    def test_real_sync_errors_and_clean_summaries(self):
        log = self.wp.workspace_root/'sync.log'
        self.cron = f'0 1 * * * agent-ops sync >> {log}'
        for text in ('summary errors=1', '- [error] repo', 'fetch failed: timed out',
                     'signals 采集失败：写入异常'):
            with self.subTest(text=text):
                self.write(log, text)
                self.assertIn('cron-error', self.kinds())
        self.write(log, 'failed=0 errors=0 失败 0 0 failures')
        self.assertNotIn('cron-error', self.kinds())

    def test_cron_shell_redirects_and_parent_symlink(self):
        root = self.wp.workspace_root
        (root/'real').mkdir()
        (root/'link').symlink_to(root/'real', target_is_directory=True)
        log = self.write(root/'link'/'audit.log','Error: broken')
        for command in [
                f"/bin/sh -c 'agent-ops audit' >> {log} 2>&1",
                f"LANG=C /bin/bash -lc 'X=Y agent-ops audit' &>> {log} 2>/dev/null",
                f"X=Y agent-ops audit &> {log} >/dev/null",
                f"X=Y agent-ops audit >> {log} 2>/dev/null",
                f"/bin/sh -c 'agent-ops audit >> {log}' > /dev/null"]:
            with self.subTest(command=command):
                self.cron = '0 1 * * * ' + command
                report = self.report()
                self.assertEqual(report['cron'][0]['log'],str(log))
                self.assertIn('cron-error',{s['kind'] for s in report['signals']})
        (root/'linked.log').symlink_to(log)
        for path in (root/'linked.log', root/'real'):
            self.assertFalse(signals.safe_log_path(path))

    def test_tail_start_respects_line_boundary(self):
        path = self.wp.workspace_root/'cron.log'
        self.cron = f'0 1 * * * agent-ops audit > {path}'
        tail = 'Error: sample'.ljust(32767)+'\n'
        for prefix, error in [('not an ',False), ('previous line\n',True)]:
            self.write(path, prefix + tail)
            self.assertEqual('cron-error' in self.kinds(), error)
        self.write(path, 'middle '*5000+'\nError: actual error')
        self.assertIn('cron-error',self.kinds())

    def test_declared_runtime_paths_are_active(self):
        self.cli('--save-baseline')
        for path in (self.wp.cooldown_file,self.wp.task_queue_notify_file):
            self.write(path, '{}', 8*signals.DAY)
        report = self.report()
        self.assertFalse(report['deep_audit_recommended'])
        self.assertFalse(report['signals'])
        for key in vars(WorkspacePaths):
            if isinstance(getattr(WorkspacePaths,key),property):
                path = getattr(self.wp,key)
                if path.parent == self.wp.local_dir:
                    self.assertTrue(signals.active(path.name), path)

    def test_relative_spec_and_dangling_link(self):
        root = self.wp.workspace_root
        (root/'dangling').symlink_to(root.parent/'nonexistent-target')
        self.write(self.wp.spec_file, '[missing](./missing) [link](./dangling) [outside](../elsewhere)')
        with contextlib.chdir(root):
            relative = WorkspacePaths(Path('.'),self.wp.package_root,self.wp.home_dir)
            report = signals.collect(relative, now=self.now,runner=self.runner)
        self.assertEqual({s['key'] for s in report['signals'] if s['kind']=='broken-spec-link'},
                         {'./missing','./dangling'})

    def test_metrics_title_and_blank_lines(self):
        task = dict(kind='ops', task=' 修复 401/429\n熔断 ',ts=self.now.isoformat(),duration_min=50)
        self.write(self.wp.metrics_file,' \n'+json.dumps(task)+'\n\t\n'+json.dumps(dict(task,task='/'))+'\n')
        report = self.report()
        self.assertFalse(report['unavailable'])
        self.assertEqual({r['name'] for r in report['top']},{'修复 401/429 熔断','/'})

    def test_symlink_sources_and_disappearing_inputs(self):
        source = self.write(self.wp.workspace_root/'target','[bad](./bad)')
        self.wp.spec_file.symlink_to(source)
        self.wp.local_dir.mkdir()
        self.wp.metrics_file.symlink_to(source)
        report = self.report()
        self.assertIn('协作规范不可读',report['unavailable'])
        self.assertIn('RSI 遥测不可读',report['unavailable'])
        self.assertFalse(report['signals'])
        with patch.object(Path,'iterdir',side_effect=FileNotFoundError):
            self.assertFalse(self.report()['snapshot']['local'])
        with patch.object(signals,'regular_text',side_effect=FileNotFoundError):
            report = self.report()
            self.assertFalse(report['signals'])
        self.wp.metrics_file.unlink()
        self.wp.local_dir.rmdir()
        external = self.wp.workspace_root/'external'
        self.write(external/'residue','data',10*signals.DAY)
        self.wp.local_dir.symlink_to(external, target_is_directory=True)
        self.assertFalse(self.report()['snapshot']['local'])
        self.assertFalse((external/'signals.lock').exists())

    def test_cron_unsafe_inner_redirect_and_separate_stderr_file(self):
        root = self.wp.workspace_root
        outer = self.write(root / 'outer.log', 'ok')
        target = self.write(root / 'target.log', 'Error: inner')
        linked = root / 'linked.log'
        linked.symlink_to(target)
        # Unsafe inner symlink redirect must NOT fall back to outer.log
        self.cron = f"0 1 * * * /bin/sh -c 'agent-ops audit >> {linked}' >> {outer} 2>&1"
        report = self.report()
        self.assertIsNone(report['cron'][0]['log'])
        self.assertIn('audit 缺少可检查的绝对日志路径', report['unavailable'])
        # Separate 2>> err.log must NOT overwrite primary stdout sync.log
        sync_log = self.write(root / 'sync.log', '[SYNC] errors=1\n  - [error] repo: fetch failed: fatal: boom')
        sync_err = self.write(root / 'sync.err', '')
        self.cron = f"0 1 * * * agent-ops sync >> {sync_log} 2>> {sync_err}"
        report = self.report()
        self.assertEqual(report['cron'][0]['log'], str(sync_log))
        self.assertIn('cron-error', {s['kind'] for s in report['signals']})

    def test_dangling_dir_symlink_symlink_workspace_inline_code_and_loop_error(self):
        root = self.wp.workspace_root
        (root / 'docs-link').symlink_to(root.parent / 'nonexistent-dir')
        self.write(
            self.wp.spec_file,
            "## 11. 自动化\n"
            "- 用 `agent-ops` 在 09:00 运行 `daily-morning-audit`\n"
            "- 示例 `[文本](./demo-example.md)` 不应报断链，真实 [指南](./docs-link/guide.md) 应报断链\n",
        )
        with tempfile.TemporaryDirectory() as outer_dir:
            outer = Path(outer_dir)
            symlink_ws = outer / 'ws-symlink'
            symlink_ws.symlink_to(root, target_is_directory=True)
            swp = WorkspacePaths(symlink_ws, self.wp.package_root, self.wp.home_dir)
            report = signals.collect(swp, now=self.now, runner=self.runner)
            self.assertNotIn('协作规范不可读', report['unavailable'])
            broken = {s['key'] for s in report['signals'] if s['kind'] == 'broken-spec-link'}
            self.assertEqual(broken, {'./docs-link/guide.md'})
            drifts = {s['key'] for s in report['signals'] if s['kind'] == 'spec-cron-drift'}
            self.assertEqual(drifts, {'daily-morning-audit'})
            # Symlink loop in AGENT_OPS_WORKSPACE returns exit code 1 cleanly without traceback
            loop = outer / 'loop-ws'
            loop.symlink_to(loop)
            err = io.StringIO()
            with patch.dict(os.environ, {'AGENT_OPS_WORKSPACE': str(loop)}), contextlib.redirect_stderr(err):
                rc = signals.main([], runner=self.runner)
            self.assertEqual(rc, 1)
            self.assertIn('signals 采集失败：', err.getvalue())

    def test_resolve_cli_binary_and_default_runners(self):
        from agent_ops import paths, quota, worktrees
        from agent_ops.queue import notify as queue_notify

        home = self.wp.home_dir
        orca_bin = home / '.orca' / 'cli' / 'bin' / 'orca'
        agy_bin = home / '.local' / 'bin' / 'agy'
        orca_bin.mkdir(parents=True)
        agy_bin.mkdir(parents=True)

        host_dir = self.wp.workspace_root / 'host-bin'
        host_dir.mkdir(parents=True)
        host_orca = host_dir / 'orca'
        host_orca.write_text('#!/bin/sh\n')
        host_orca.chmod(0o755)
        host_agy = host_dir / 'agy'
        host_agy.write_text('#!/bin/sh\n')
        host_agy.chmod(0o755)

        # Explicit home_dir without env must NOT leak host os.environ PATH or ORCA_CLI_COMMAND
        with patch.dict(os.environ, {'PATH': f'{host_dir}:/usr/bin:/bin', 'ORCA_CLI_COMMAND': str(host_orca)}, clear=False):
            # Directories must be rejected
            self.assertEqual(paths.resolve_cli_binary('orca', home_dir=home), 'orca')
            self.assertEqual(paths.resolve_cli_binary('agy', home_dir=home), 'agy')
            orca_bin.rmdir()
            agy_bin.rmdir()
            # Non-executable files must be rejected even if os.access returns True (e.g. root)
            orca_bin.write_text('#!/bin/sh\n')
            orca_bin.chmod(0o644)
            agy_bin.write_text('#!/bin/sh\n')
            agy_bin.chmod(0o644)
            with patch('os.access', return_value=True):
                self.assertEqual(paths.resolve_cli_binary('orca', home_dir=home), 'orca')
                self.assertEqual(paths.resolve_cli_binary('agy', home_dir=home), 'agy')
            # Executable files in home_dir are resolved without reading host env
            orca_bin.chmod(0o755)
            agy_bin.chmod(0o755)
            self.assertEqual(paths.resolve_cli_binary('orca', home_dir=home), str(orca_bin))
            self.assertEqual(paths.resolve_cli_binary('agy', home_dir=home), str(agy_bin))
            self.assertEqual(paths.resolve_cli_binary('nonexistent-xyz-bin', home_dir=home), 'nonexistent-xyz-bin')

        custom_dir = self.wp.workspace_root / 'custom-bin'
        custom_orca = custom_dir / 'my-orca'
        custom_dir.mkdir(parents=True)
        custom_orca.write_text('#!/bin/sh\n')
        custom_orca.chmod(0o755)
        bad_orca = custom_dir / 'bad-orca'
        bad_orca.write_text('nope')
        bad_orca.chmod(0o644)
        with contextlib.chdir(self.wp.workspace_root):
            rel_cmd = './custom-bin/my-orca'
            resolved = paths.resolve_cli_binary(
                'orca', home_dir=home, env={'PATH': '/usr/bin:/bin', 'ORCA_CLI_COMMAND': rel_cmd}
            )
            self.assertEqual(resolved, str(custom_orca.resolve()))
        self.assertEqual(
            paths.resolve_cli_binary('orca', home_dir=home, env={'PATH': '/usr/bin:/bin', 'ORCA_CLI_COMMAND': str(bad_orca)}),
            str(orca_bin),
        )
        self.assertEqual(
            paths.resolve_cli_binary(
                'orca', home_dir=home, env={'PATH': f'{custom_dir}:/usr/bin:/bin', 'ORCA_CLI_COMMAND': 'my-orca'}
            ),
            str(custom_orca),
        )

        seen_cmds = []

        def fake_run(cmd, *a, **kw):
            seen_cmds.append(list(cmd))
            if kw.get('text') or kw.get('encoding'):
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b'')

        with (
            patch.dict(os.environ, {'PATH': '/usr/bin:/bin', 'ORCA_CLI_COMMAND': ''}, clear=False),
            patch.object(Path, 'home', return_value=home),
            patch('subprocess.run', side_effect=fake_run),
        ):
            signals.run_command(['orca', 'automations', 'list'])
            worktrees.run_command(['orca', 'worktree', 'list'])
            queue_notify._default_orca_runner(['worktree', 'ps'])
            quota.probe_antigravity(0.0, 40.0, 15.0)

        self.assertEqual(seen_cmds[0], [str(orca_bin), 'automations', 'list'])
        self.assertEqual(seen_cmds[1], [str(orca_bin), 'worktree', 'list'])
        self.assertEqual(seen_cmds[2], [str(orca_bin), 'worktree', 'ps'])
        # 多账号探测先问 Orca；Orca 无有效输出时回落本地 agy usage。
        self.assertEqual(seen_cmds[3], [str(orca_bin), 'account', 'list', '--json'])
        self.assertEqual(seen_cmds[4], [str(agy_bin), 'usage'])

    def test_spec_drift_orca_rrule_time_and_weekday(self):
        from zoneinfo import ZoneInfo

        self.write(
            self.wp.spec_file,
            '## 11. 自动化\n'
            '- 每天 08:25：`agent-ops sync --exclude demo-chain` 与 `local-cron-helper`（`crontab`）\n'
            '- 每周日北京时间 21:05：模型 `claude-opus-4` 巡检 `demo-docs` 并触发 `weekly-deep-audit` 与 `apply-l1`\n',
        )
        self.cron = '0 1 * * * agent-ops sync >> /nonexistent/sync.log'
        self.autos = [{
            'name': 'weekly-deep-audit',
            'enabled': True,
            'rrule': 'RRULE:FREQ=WEEKLY;BYDAY=SU;BYHOUR=13;BYMINUTE=5',
            'timezone': 'UTC',
        }]
        self.assertNotIn('spec-cron-drift', self.kinds())

        dtstart_utc_ms = int(datetime(2026, 12, 6, 13, 5, tzinfo=timezone.utc).timestamp() * 1000)
        self.autos = [{
            'name': 'weekly-deep-audit',
            'enabled': True,
            'rrule': 'FREQ=WEEKLY',
            'dtstart': dtstart_utc_ms,
            'timezone': 'UTC',
        }]
        self.assertNotIn('spec-cron-drift', self.kinds())
        self.assertIsNone(signals.number(True))
        self.assertIsNone(signals.number(float('nan')))

        for bad_auto, expected_frag in [
            ({'name': 'weekly-deep-audit', 'enabled': True, 'rrule': 'FREQ=WEEKLY;BYDAY=SU;BYHOUR=21;BYMINUTE=5', 'timezone': 'UTC'}, 'BYDAY=MO 05:05'),
            ({'name': 'weekly-deep-audit', 'enabled': True, 'rrule': 'FREQ=WEEKLY;BYDAY=SU;BYHOUR=21;BYMINUTE=5', 'timezone': 'Mars/Phobos'}, 'timezone=Mars/Phobos'),
            ({'name': 'weekly-deep-audit', 'enabled': True, 'rrule': 'FREQ=WEEKLY;BYDAY=2SU;BYHOUR=21;BYMINUTE=5', 'timezone': 'Asia/Shanghai'}, 'BYDAY=2SU'),
            ({'name': 'weekly-deep-audit', 'enabled': True, 'rrule': 'FREQ=WEEKLY;BYDAY=MO,SU;BYHOUR=21;BYMINUTE=5', 'timezone': 'Asia/Shanghai'}, 'BYDAY=MO,SU'),
            ({'name': 'weekly-deep-audit', 'enabled': True, 'rrule': 'FREQ=DAILY;BYHOUR=21;BYMINUTE=5', 'timezone': 'Asia/Shanghai'}, 'FREQ=DAILY'),
        ]:
            with self.subTest(bad_auto=bad_auto):
                self.autos = [bad_auto]
                rep = self.report()
                self.assertIn('spec-cron-drift', {s['kind'] for s in rep['signals']})
                ev = next(s['evidence'] for s in rep['signals'] if s['kind'] == 'spec-cron-drift')
                self.assertIn(expected_frag, ev)

        # Daily spec line vs weekly rrule (< 7 days) must report drift
        self.write(self.wp.spec_file, '## 11. 自动化\n- 每天北京时间 09:00 运行 `daily-morning-audit`\n')
        self.autos = [{
            'name': 'daily-morning-audit',
            'enabled': True,
            'rrule': 'FREQ=WEEKLY;BYDAY=SU;BYHOUR=9;BYMINUTE=0',
            'timezone': 'Asia/Shanghai',
        }]
        rep_daily = self.report()
        self.assertIn('spec-cron-drift', {s['kind'] for s in rep_daily['signals']})

    def test_session_idle_gap_and_baseline_cutoff_preserves_queue_stalled(self):
        t0 = self.now - timedelta(days=5)
        t0_end = t0 + timedelta(minutes=15)
        t1 = t0_end + timedelta(hours=96)
        t1_end = t1 + timedelta(minutes=10)

        def tok(ts_dt, pct, inp, cached):
            return {
                'type': 'event_msg',
                'timestamp': ts_dt.isoformat(),
                'payload': {
                    'type': 'token_count',
                    'rate_limits': {'primary': {'used_percent': pct}},
                    'info': {'total_token_usage': {'input_tokens': inp, 'cached_input_tokens': cached}},
                },
            }

        lines = [
            {'type': 'session_meta', 'timestamp': t0.isoformat(), 'payload': {'cwd': '/work/repo'}},
            tok(t0, 10.0, 1000, 950),
            tok(t0_end, 12.0, 2000, 1900),
            tok(t1, 30.0, 2500, 2375),
            tok(t1_end, 31.0, 3000, 2850),
        ]
        sess = self.wp.codex_sessions_dir / 'desktop' / 'sleep.jsonl'
        self.write(sess, '\n'.join(map(json.dumps, lines)) + '\n', age=3600)
        stats = signals.session_stats(sess, sess.stat().st_size)
        self.assertAlmostEqual(stats['duration_min'], 25.0)
        self.assertAlmostEqual(stats['quota_pct'], 3.0)
        self.assertEqual(self.kinds(), set())

        old_ts = (self.now - timedelta(hours=2)).isoformat()
        noisy_metrics = [
            {'ts': old_ts, 'task': 'old-rework', 'kind': 'ops', 'ci_first_pass': False, 'duration_min': 50, 'codex_quota_delta_pct': 6},
        ]
        self.write(self.wp.metrics_file, '\n'.join(map(json.dumps, noisy_metrics)) + '\n', age=7200)
        self.assertTrue(self.report()['deep_audit_recommended'])

        self.cli('--save-baseline')
        after_baseline = signals.collect(self.wp, runner=self.runner)
        self.assertFalse(after_baseline['deep_audit_recommended'])
        self.assertEqual(after_baseline['signals'], [])

        self.write(
            self.wp.task_queue_file,
            json.dumps({
                'id': 'Q-20261204-001',
                'status': 'blocked',
                'updated_at': (self.now - timedelta(hours=26)).isoformat(),
            }) + '\n',
            age=7200,
        )
        self.cli('--save-baseline')
        with_stalled = signals.collect(self.wp, runner=self.runner)
        self.assertIn('queue-stalled', {s['kind'] for s in with_stalled['signals']})
        self.assertTrue(with_stalled['deep_audit_recommended'])

    def test_cross_baseline_anchors_days_window_halfline_trim_and_monotonic_ts(self):
        def tok(ts_dt, pct, inp, cached):
            return {
                'type': 'event_msg',
                'timestamp': ts_dt.isoformat(),
                'payload': {
                    'type': 'token_count',
                    'rate_limits': {'primary': {'used_percent': pct}},
                    'info': {'total_token_usage': {'input_tokens': inp, 'cached_input_tokens': cached}},
                },
            }

        # 1) Cross-baseline continuation: deducts pre-baseline cumulative tokens, keeps first-turn quota & post-since duration
        base_ts = self.now - timedelta(minutes=30)
        pre_ts = base_ts - timedelta(minutes=10)
        post_ts = base_ts + timedelta(minutes=5)
        cont_sess = self.wp.codex_sessions_dir / 'cont' / 'chat.jsonl'
        self.write(
            cont_sess,
            '\n'.join(map(json.dumps, [
                {'type': 'session_meta', 'timestamp': pre_ts.isoformat(), 'payload': {'cwd': '/work/app'}},
                tok(pre_ts, 20.0, 100000, 50000),   # 50% historical low cache before baseline
                tok(post_ts, 26.0, 120000, 69000),  # +20k inp, +19k cached (95%), +6% quota, 5 min post-baseline
            ])) + '\n',
        )
        st_cont = signals.session_stats(cont_sess, cont_sess.stat().st_size, since=base_ts)
        self.assertAlmostEqual(st_cont['duration_min'], 5.0)
        self.assertAlmostEqual(st_cont['quota_pct'], 6.0)
        self.assertAlmostEqual(st_cont['cache_pct'], 95.0)

        # 2) Without baseline, friction() still passes --days cutoff to session_stats
        cont_sess.unlink()
        old_turn = self.now - timedelta(days=8)
        recent_turn = self.now - timedelta(minutes=20)
        recent_end = recent_turn + timedelta(minutes=5)
        span_sess = self.wp.codex_sessions_dir / 'cont' / 'span.jsonl'
        self.write(
            span_sess,
            '\n'.join(map(json.dumps, [
                {'type': 'session_meta', 'timestamp': old_turn.isoformat(), 'payload': {'cwd': '/work/app'}},
                tok(old_turn, 10.0, 50000, 10000),
                tok(old_turn + timedelta(minutes=60), 18.0, 100000, 20000),
                tok(recent_turn, 30.0, 110000, 29500),
                tok(recent_end, 31.0, 120000, 39000),
            ])) + '\n',
        )
        rep = self.report()
        self.assertEqual({s['kind'] for s in rep['signals']}, set())
        self.assertAlmostEqual(rep['top'][0]['duration_min'], 5.0)
        self.assertAlmostEqual(rep['top'][0]['quota_pct'], 1.0)

        # 3) Truncated half-lines at head/tail boundaries + out-of-order backward timestamps
        t_start = self.now - timedelta(minutes=30)
        t_20 = t_start + timedelta(minutes=20)
        t_back = t_start + timedelta(minutes=5)   # out-of-order backward timestamp!
        t_25 = t_start + timedelta(minutes=25)
        head_valid = (
            json.dumps({'type': 'session_meta', 'timestamp': t_start.isoformat(), 'payload': {'cwd': '/work/big'}}) + '\n'
            + json.dumps(tok(t_start, 10.0, 1000, 950)) + '\n'
            + json.dumps(tok(t_20, 12.0, 2000, 1900)) + '\n'
        ).encode()
        fake_json = json.dumps(tok(t_start + timedelta(minutes=21), 99.0, 3000, 100)).encode()
        # Craft head so WINDOW cuts right after fake_json (whose real newline is past WINDOW),
        # and craft tail so start=(size-WINDOW) lands right before fake_json+'\n' (mid-line)!
        head_pad = b'y' * (signals.WINDOW - len(head_valid) - len(fake_json) - 1) + b'\n'
        head_chunk = head_valid + head_pad + fake_json  # len == WINDOW, last line has no '\n' in head!
        mid_chunk = b' trailing-bytes-of-line\n' + b'x' * signals.WINDOW  # no trailing '\n' before tail_chunk!
        tail_valid = (
            json.dumps(tok(t_back, 11.0, 1500, 1400)) + '\n'
            + json.dumps(tok(t_25, 12.5, 2500, 2375)) + '\n'
        ).encode()
        tail_pad = b'z' * (signals.WINDOW - len(fake_json) - 1 - len(tail_valid))
        tail_chunk = fake_json + b'\n' + tail_valid + tail_pad  # len == WINDOW, first line is mid-line tail!
        blob = head_chunk + mid_chunk + tail_chunk
        self.assertEqual(len(head_chunk), signals.WINDOW)
        self.assertEqual(len(tail_chunk), signals.WINDOW)
        self.assertGreater(len(blob), signals.WINDOW * 2)
        with patch.object(Path, 'open', return_value=io.BytesIO(blob)):
            big_stats = signals.session_stats(Path('big.jsonl'), len(blob))
        self.assertAlmostEqual(big_stats['duration_min'], 25.0)
        self.assertAlmostEqual(big_stats['quota_pct'], 2.5)
        self.assertAlmostEqual(big_stats['cache_pct'], 95.0)

    def test_doc_open_stats_across_three_engines_and_zero_open_skill_signal(self):
        root = self.wp.workspace_root
        self.write(root / 'AGENTS.md', '# Root Charter\n')
        self.write(root / 'CLAUDE.md', '# Claude Entry\n')
        self.write(root / 'Agent集群协作规范.md', '# Spec\n')
        self.write(root / '本地运维手册.md', '# Ops\n')
        self.write(root / 'config' / 'review-checklist.md', '# Checklist\n')
        for sk in ('demo-ui', 'demo-docs', 'demo-unused'):
            self.write(root / 'demo-skills' / 'skills' / sk / 'SKILL.md', f'# {sk}\n')

        secret = 'SUPER_SECRET_CONVERSATION_TOKEN_9981'

        # 4 Claude sessions (Read, Bash, Skill; api-request-blob & ls must NOT count)
        for idx in range(4):
            lines = [
                {
                    'type': 'user',
                    'message': {'content': f'{secret} please check demo-skills/skills/demo-unused/SKILL.md'},
                },
                {
                    'type': 'assistant',
                    'message': {
                        'content': [
                            {'type': 'tool_use', 'name': 'Read', 'input': {'file_path': str(root / 'agent-ops/config/review-checklist.md')}},
                            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'ls -la demo-skills/skills/demo-unused/SKILL.md'}},
                            *(
                                [
                                    {'type': 'tool_use', 'name': 'Skill', 'input': {'skill': 'demo-ui'}},
                                    {'type': 'tool_use', 'name': 'Bash', 'input': {'command': "sed -n '1,60p' Agent集群协作规范.md"}},
                                ]
                                if idx < 2
                                else []
                            ),
                        ]
                    },
                },
                {
                    'type': 'api-request-blob',
                    'message': {
                        'content': [
                            {'type': 'tool_use', 'name': 'Read', 'input': {'file_path': 'demo-skills/skills/demo-unused/SKILL.md'}},
                        ]
                    },
                },
            ]
            self.write(
                self.wp.claude_projects_dir / 'proj' / f'c-{idx}.jsonl',
                '\n'.join(json.dumps(x, ensure_ascii=False) for x in lines) + '\n',
                age=3600,
            )

        # 4 Codex sessions (custom_tool_call exec + function_call read_file; *_output must NOT count)
        for idx in range(4):
            lines = [
                {'type': 'session_meta', 'timestamp': self.now.isoformat(), 'payload': {'cwd': '/work/fe'}},
                {
                    'type': 'response_item',
                    'payload': {
                        'type': 'custom_tool_call',
                        'name': 'exec',
                        'input': 'cat ~/.codex/skills/demo-docs/SKILL.md && head -n 20 本地运维手册.md',
                    },
                },
                {
                    'type': 'response_item',
                    'payload': {
                        'type': 'custom_tool_call_output',
                        'output': f'{secret} demo-skills/skills/demo-unused/SKILL.md',
                    },
                },
                *(
                    [
                        {
                            'type': 'response_item',
                            'payload': {
                                'type': 'function_call',
                                'name': 'read_file',
                                'arguments': json.dumps({'path': 'config/review-checklist.md'}),
                            },
                        }
                    ]
                    if idx == 0
                    else []
                ),
            ]
            self.write(
                self.wp.codex_sessions_dir / '2026' / f'x-{idx}.jsonl',
                '\n'.join(json.dumps(x, ensure_ascii=False) for x in lines) + '\n',
                age=3600,
            )

        # 2 Antigravity transcripts + 1 expired (>14d) transcript reading demo-unused
        brain = self.wp.home_dir / '.gemini' / 'antigravity-cli' / 'brain'
        for idx in range(2):
            lines = [
                {
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [
                        {'name': 'read_file', 'args': {'Path': str(root / 'demo-skills/skills/demo-ui/SKILL.md')}},
                        {'name': 'read_file', 'args': {'Path': str(root / 'demo-skills/skills/demo-ui/SKILL.md'), 'StartLine': 50}},
                        {'name': 'run_command', 'args': {'CommandLine': 'cat config/review-checklist.md'}},
                    ],
                }
            ]
            self.write(
                brain / f'conv-{idx}' / '.system_generated' / 'logs' / 'transcript.jsonl',
                '\n'.join(json.dumps(x, ensure_ascii=False) for x in lines) + '\n',
                age=3600,
            )
        self.write(
            brain / 'conv-expired' / '.system_generated' / 'logs' / 'transcript.jsonl',
            json.dumps({
                'type': 'PLANNER_RESPONSE',
                'tool_calls': [{'name': 'read_file', 'args': {'Path': 'demo-skills/skills/demo-unused/SKILL.md'}}],
            }) + '\n',
            age=16 * signals.DAY,
        )

        rep = self.report()
        ds = rep['doc_open_stats']
        self.assertEqual(ds['window_days'], 14)
        self.assertEqual(ds['scanned_sessions'], 10)
        self.assertEqual(ds['engines'], {'claude': 4, 'codex': 4, 'antigravity': 2})
        self.assertEqual([r['path'] for r in ds['auto_injected_roots']], ['AGENTS.md', 'CLAUDE.md'])
        self.assertTrue(all(r['exists'] for r in ds['auto_injected_roots']))

        # Manual counts: checklist opened in 4 claude + 1 codex + 2 agy = 7 sessions, 7 reads
        self.assertEqual(ds['on_demand_docs']['config/review-checklist.md'], {
            'open_sessions': 7, 'total_reads': 7, 'open_rate_pct': 70.0,
        })
        self.assertEqual(ds['on_demand_docs']['Agent集群协作规范.md'], {
            'open_sessions': 2, 'total_reads': 2, 'open_rate_pct': 20.0,
        })
        self.assertEqual(ds['on_demand_docs']['本地运维手册.md'], {
            'open_sessions': 4, 'total_reads': 4, 'open_rate_pct': 40.0,
        })

        # Skill counts: demo-ui opened in 2 claude (1 read each) + 2 agy (2 reads each) = 4 sessions, 6 reads
        self.assertEqual(ds['skills']['demo-ui']['open_sessions'], 4)
        self.assertEqual(ds['skills']['demo-ui']['total_reads'], 6)
        self.assertEqual(ds['skills']['demo-docs']['open_sessions'], 4)
        self.assertEqual(ds['skills']['demo-docs']['total_reads'], 4)
        self.assertEqual(ds['skills']['demo-unused']['open_sessions'], 0)
        self.assertEqual(ds['skills']['demo-unused']['total_reads'], 0)
        self.assertEqual(ds['zero_open_skills'], ['demo-unused'])

        zero_sigs = [s for s in rep['signals'] if s['kind'] == 'zero-open-skill']
        self.assertEqual(len(zero_sigs), 1)
        self.assertEqual(zero_sigs[0]['key'], 'demo-unused')
        self.assertEqual(zero_sigs[0]['severity'], 'low')
        # Low context-hygiene signal alone does NOT trigger deep_audit_recommended
        self.assertFalse(rep['deep_audit_recommended'])

        md = signals.markdown(rep)
        self.assertIn('## 文档与 Skill 打开率（近 14 天，有效会话 10）', md)
        self.assertNotIn(secret, json.dumps(rep, ensure_ascii=False))
        self.assertNotIn(secret, md)

    def test_doc_open_stats_empty_sessions_below_threshold_and_symlink_safety(self):
        root = self.wp.workspace_root
        self.write(root / 'demo-skills' / 'skills' / 'demo-idle' / 'SKILL.md', '# Idle\n')

        # 1) Missing engine dirs -> 0 sessions, 0 signals
        rep_empty = self.report()
        self.assertEqual(rep_empty['doc_open_stats']['scanned_sessions'], 0)
        self.assertEqual([s for s in rep_empty['signals'] if s['kind'] == 'zero-open-skill'], [])

        # 2) 12 empty/corrupt session files + 5 valid sessions (< 10 threshold) -> empty ignored, no zero-open-skill signal
        for idx in range(6):
            self.write(self.wp.claude_projects_dir / 'p' / f'empty-{idx}.jsonl', '')
            self.write(self.wp.codex_sessions_dir / 'p' / f'corrupt-{idx}.jsonl', 'not-json\n   \n')
        for idx in range(5):
            self.write(
                self.wp.claude_projects_dir / 'p' / f'valid-{idx}.jsonl',
                json.dumps({'type': 'system', 'subtype': 'init'}) + '\n',
            )
        rep_sub10 = self.report()
        self.assertEqual(rep_sub10['doc_open_stats']['scanned_sessions'], 5)
        self.assertEqual(rep_sub10['doc_open_stats']['zero_open_skills'], ['demo-idle'])
        self.assertEqual([s for s in rep_sub10['signals'] if s['kind'] == 'zero-open-skill'], [])

        # 3) Symlinked skill dir, symlinked session file, and symlinked Antigravity brain dir are all skipped safely
        with tempfile.TemporaryDirectory() as ext_raw:
            ext = Path(ext_raw)
            ext_skill = ext / 'SKILL.md'
            ext_skill.write_text('# External\n')
            (root / 'demo-skills' / 'skills' / 'demo-linked').symlink_to(ext, target_is_directory=True)

            ext_sess = ext / 'hijack.jsonl'
            ext_sess.write_text(
                json.dumps({
                    'type': 'assistant',
                    'message': {'content': [{'type': 'tool_use', 'name': 'Skill', 'input': {'skill': 'demo-idle'}}]},
                }) + '\n'
            )
            (self.wp.claude_projects_dir / 'p' / 'sym.jsonl').symlink_to(ext_sess)

            gemini_cli = self.wp.home_dir / '.gemini' / 'antigravity-cli'
            gemini_cli.mkdir(parents=True)
            ext_brain = ext / 'fake-brain'
            (ext_brain / 'c1' / '.system_generated' / 'logs').mkdir(parents=True)
            (ext_brain / 'c1' / '.system_generated' / 'logs' / 'transcript.jsonl').write_text(
                json.dumps({
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [{'name': 'read_file', 'args': {'Path': 'demo-skills/skills/demo-idle/SKILL.md'}}],
                }) + '\n'
            )
            (gemini_cli / 'brain').symlink_to(ext_brain, target_is_directory=True)

            rep_sym = self.report()
            self.assertNotIn('demo-linked', rep_sym['doc_open_stats']['skills'])
            self.assertEqual(rep_sym['doc_open_stats']['scanned_sessions'], 5)
            self.assertEqual(rep_sym['doc_open_stats']['skills']['demo-idle']['total_reads'], 0)

    def test_doc_open_stats_streams_large_file_mid_offset_long_line_and_unreadable_guard(self):
        root = self.wp.workspace_root
        self.write(root / 'demo-skills' / 'skills' / 'demo-skill' / 'SKILL.md', '# demo-skill\n')
        self.write(root / 'demo-skills' / 'skills' / 'demo-zero' / 'SKILL.md', '# demo-zero\n')
        self.write(root / 'config' / 'review-checklist.md', '# Checklist\n')

        # 1) > 3.2 MiB session file with the ONLY read of demo-skill/SKILL.md right in the middle (~1.65 MiB)
        pad_line = json.dumps({'type': 'user', 'message': {'content': 'p' * 4000}}) + '\n'
        half_lines = (1650 * 1024) // len(pad_line.encode('utf-8'))
        mid_tool_line = json.dumps({
            'type': 'assistant',
            'message': {
                'content': [
                    {
                        'type': 'tool_use',
                        'name': 'Read',
                        'input': {'file_path': str(root / 'demo-skills/skills/demo-skill/SKILL.md')},
                    }
                ]
            },
        }) + '\n'
        big_sess = self.wp.claude_projects_dir / 'proj' / 'big-mid.jsonl'
        big_sess.parent.mkdir(parents=True, exist_ok=True)
        with big_sess.open('w', encoding='utf-8') as fh:
            for _ in range(half_lines):
                fh.write(pad_line)
            fh.write(mid_tool_line)
            for _ in range(half_lines):
                fh.write(pad_line)
        self.assertGreater(big_sess.stat().st_size, 3 * signals.MIB)

        # Add 9 more valid sessions so total_sessions == 10 (>= MIN_SESSIONS_FOR_ZERO_SKILL)
        for idx in range(9):
            self.write(
                self.wp.codex_sessions_dir / '2026' / f's-{idx}.jsonl',
                json.dumps({'type': 'session_meta', 'timestamp': self.now.isoformat(), 'payload': {'cwd': '/w'}}) + '\n',
                age=600,
            )

        rep = self.report()
        ds = rep['doc_open_stats']
        self.assertEqual(ds['scanned_sessions'], 10)
        self.assertEqual(ds['unreadable_or_truncated_files'], 0)
        self.assertEqual(ds['skills']['demo-skill']['total_reads'], 1)
        self.assertEqual(ds['skills']['demo-skill']['open_sessions'], 1)
        self.assertNotIn('demo-skill', ds['zero_open_skills'])
        self.assertEqual([s['key'] for s in rep['signals'] if s['kind'] == 'zero-open-skill'], ['demo-zero'])

        # 2) Ultra-long single line (no '\n') exceeding max_line_bytes -> sliding-window match without double counting
        giant_single_line = json.dumps({
            'type': 'PLANNER_RESPONSE',
            'thought': 'x' * 5000,
            'tool_calls': [
                {'name': 'read_file', 'args': {'Path': 'config/review-checklist.md'}},
            ],
            'tail_pad': 'y' * 5000,
        })
        agy_tx = self.wp.home_dir / '.gemini' / 'antigravity-cli' / 'brain' / 'c-long' / '.system_generated' / 'logs' / 'transcript.jsonl'
        self.write(agy_tx, giant_single_line, age=300)
        events_long: list = []
        ds_long = signals.scan_doc_open_stats(
            self.wp,
            self.now,
            events=events_long,
            chunk_size=1024,
            max_line_bytes=2048,
        )
        self.assertEqual(ds_long['scanned_sessions'], 11)
        self.assertEqual(ds_long['on_demand_docs']['config/review-checklist.md']['total_reads'], 1)
        self.assertEqual(ds_long['on_demand_docs']['config/review-checklist.md']['open_sessions'], 1)

        # 3) Unreadable session file increments unreadable_or_truncated_files and suppresses zero-open-skill
        broken_sess = self.write(
            self.wp.codex_sessions_dir / '2026' / 'unreadable.jsonl',
            json.dumps({'type': 'session_meta'}) + '\n',
            age=100,
        )
        real_os_open = os.open

        def fail_on_unreadable(path, flags, *a, **kw):
            if Path(path) == broken_sess:
                raise PermissionError('simulated EACCES')
            return real_os_open(path, flags, *a, **kw)

        with patch('os.open', side_effect=fail_on_unreadable):
            rep_err = self.report()
        self.assertEqual(rep_err['doc_open_stats']['unreadable_or_truncated_files'], 1)
        self.assertEqual([s for s in rep_err['signals'] if s['kind'] == 'zero-open-skill'], [])

    def test_doc_open_stats_shell_edge_cases_and_claude_subagent_denominator(self):
        root = self.wp.workspace_root
        self.write(root / 'demo-skills' / 'skills' / 'demo-skill' / 'SKILL.md', '# demo-skill\n')
        self.write(root / 'demo-skills' / 'skills' / 'demo-unused' / 'SKILL.md', '# demo-unused\n')
        self.write(root / 'config' / 'review-checklist.md', '# Checklist\n')
        self.write(root / 'Agent集群协作规范.md', '# Spec\n')
        self.write(root / '本地运维手册.md', '# Ops\n')

        # Main session 1: write redirects, sed -i, git commit, git log MUST all be excluded;
        # cd <dir> && cat <file> and redirect-adjacent paths MUST be counted!
        s1_lines = [
            {
                'type': 'assistant',
                'message': {
                    'content': [
                        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': "cat > config/review-checklist.md << 'EOF'\ncat demo-skills/skills/demo-unused/SKILL.md\nEOF"}},
                        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'cat >> demo-skills/skills/demo-unused/SKILL.md'}},
                        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': "sed -i 's/a/b/' demo-skills/skills/demo-unused/SKILL.md && sed --in-place 's/x/y/' demo-skills/skills/demo-unused/SKILL.md"}},
                        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'git commit -m "cat demo-skills/skills/demo-unused/SKILL.md and more"'}},
                        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'git log -p -n 2 demo-skills/skills/demo-unused/SKILL.md | head -n 20'}},
                        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': f'cd {root}/agent-ops/config && head -n 20 review-checklist.md'}},
                        {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'cat<本地运维手册.md && cat Agent集群协作规范.md>/dev/null'}},
                    ]
                },
            }
        ]
        self.write(
            self.wp.claude_projects_dir / 'proj' / 'main-1.jsonl',
            '\n'.join(json.dumps(x, ensure_ascii=False) for x in s1_lines) + '\n',
            age=300,
        )
        # Main session 2: no doc opens
        self.write(
            self.wp.claude_projects_dir / 'proj' / 'main-2.jsonl',
            json.dumps({'type': 'system', 'subtype': 'init'}) + '\n',
            age=300,
        )
        # 9 Claude subagent files under main-1 (must NOT inflate scanned_sessions to 11 or dilute open_rate_pct!)
        for idx in range(9):
            sub_path = (
                self.wp.claude_projects_dir / 'proj' / 'main-1' / 'subagents' / 'workflows' / 'wf1' / f'agent-{idx}.jsonl'
                if idx == 8
                else self.wp.claude_projects_dir / 'proj' / 'main-1' / 'subagents' / f'agent-{idx}.jsonl'
            )
            sub_lines = (
                [
                    {
                        'type': 'assistant',
                        'message': {
                            'content': [
                                {'type': 'tool_use', 'name': 'Bash', 'input': {'command': f'cd {root}/demo-skills/skills/demo-skill && cat SKILL.md'}},
                            ]
                        },
                    }
                ]
                if idx < 2
                else [{'type': 'system', 'subtype': 'subagent'}]
            )
            self.write(sub_path, '\n'.join(json.dumps(x, ensure_ascii=False) for x in sub_lines) + '\n', age=300)

        rep = self.report()
        ds = rep['doc_open_stats']
        self.assertEqual(ds['scanned_sessions'], 2)
        self.assertEqual(ds['engines']['claude'], 2)
        self.assertEqual(ds['subagent_files'], 9)
        self.assertEqual(ds['skills']['demo-unused']['total_reads'], 0)
        self.assertEqual(ds['skills']['demo-skill']['total_reads'], 2)
        self.assertEqual(ds['skills']['demo-skill']['open_sessions'], 1)
        self.assertEqual(ds['skills']['demo-skill']['open_rate_pct'], 50.0)
        self.assertEqual(ds['on_demand_docs']['config/review-checklist.md'], {
            'open_sessions': 1, 'total_reads': 1, 'open_rate_pct': 50.0,
        })
        self.assertEqual(ds['on_demand_docs']['本地运维手册.md'], {
            'open_sessions': 1, 'total_reads': 1, 'open_rate_pct': 50.0,
        })
        self.assertEqual(ds['on_demand_docs']['Agent集群协作规范.md'], {
            'open_sessions': 1, 'total_reads': 1, 'open_rate_pct': 50.0,
        })
        # Only 2 main sessions (< 10), even with 9 subagent files -> zero-open-skill must NOT fire
        self.assertEqual([s for s in rep['signals'] if s['kind'] == 'zero-open-skill'], [])
        self.assertIn('子代理日志 9', signals.markdown(rep))

        # Verify Codex js_repl tools.exec_command({cmd, workdir}) & tools.apply_patch exclusion + Antigravity JSON-wrapped CommandLine
        codex_js_sess = self.wp.codex_sessions_dir / '2026' / 'js-repl.jsonl'
        self.write(
            codex_js_sess,
            '\n'.join([
                json.dumps({
                    'type': 'response_item',
                    'payload': {
                        'type': 'custom_tool_call',
                        'name': 'exec',
                        'input': (
                            'const a=await Promise.allSettled(['
                            'tools.exec_command({cmd:"cat ~/.codex/skills/demo-skill/SKILL.md",max_output_tokens:2600}),'
                            'tools.exec_command({cmd:"rg -n foo skills/demo-skill/SKILL.md","workdir":"/tmp/demo-ws/demo-skills"})'
                            ']);'
                        ),
                    },
                }),
                json.dumps({
                    'type': 'response_item',
                    'payload': {
                        'type': 'custom_tool_call',
                        'name': 'exec',
                        'input': 'text(await tools.apply_patch("*** Begin Patch\\n*** Update File: /tmp/demo-ws/demo-skills/skills/demo-unused/SKILL.md\\n+more cat\\n*** End Patch"));',
                    },
                }),
            ]) + '\n',
            age=200,
        )
        agy_compact = self.wp.home_dir / '.gemini' / 'antigravity-cli' / 'brain' / 'c-wrap' / '.system_generated' / 'logs' / 'transcript.jsonl'
        self.write(
            agy_compact,
            json.dumps({
                'type': 'PLANNER_RESPONSE',
                'tool_calls': [
                    {'name': 'run_command', 'args': {'CommandLine': json.dumps('cat config/review-checklist.md')}},
                ],
            }) + '\n',
            age=200,
        )
        rep2 = self.report()
        ds2 = rep2['doc_open_stats']
        self.assertEqual(ds2['skills']['demo-skill']['total_reads'], 3)
        self.assertEqual(ds2['skills']['demo-unused']['total_reads'], 0)
        self.assertEqual(ds2['on_demand_docs']['config/review-checklist.md']['total_reads'], 2)
