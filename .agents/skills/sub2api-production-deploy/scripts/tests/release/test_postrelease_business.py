from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import unittest
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
import postrelease_business as audit


IDENTITY = ('1' * 40, 'sha256:' + '2' * 64, '2026-01-01T00:00:00Z')
ARGS = ['--commit', IDENTITY[0], '--image-id', IDENTITY[1], '--live-at', IDENTITY[2], '--execute-read-only']


def sample_rows():
    migrations = dict(exact_migrations=2, matching_names=2, altered=0, missing=0, relations=4,
                      read_only=True, time_valid=True, late_trigger=True, credit_key=True)
    published = dict(publication='published', covered=True, sampled=2, inconsistent=0, qualified=1,
                     capped=False, now_differs_from_frozen_32=1)
    billing = dict(kind='balance', rate_basis='frozen', sampled=1, positive_paid=1, explicit_zero=0,
                   rate_deltas=0, cost_deltas=0, type_conflicts=0, capped=False)
    counts = dict.fromkeys(audit.evidence.SYNC_COUNTS, 0)
    batches = [dict(counts, batch=index, capped=False, usable=True) for index in range(8)]
    batches[0].update(sampled_users=1, natural_grants_users=1, computed_gap_users=1,
                      multi_step_matched=1, today_raw_multi_matched=1)
    return [1767301999123456, migrations, published, billing, dict(billing, kind='subscription', rate_basis='base'),
            *batches, 1]


def reduce_sample(rows):
    return audit.evidence.reduce_rows('\n'.join(map(json.dumps, rows)))


class BusinessCheckTests(unittest.TestCase):
    def test_registered_route_deadlines_and_redaction(self):
        with mock.patch.object(audit, 'SSHRunner', autospec=True) as factory:
            runner = factory.return_value
            runner.run_with_input.return_value.values = {'report': json.dumps(reduce_sample(sample_rows()))}
            result = audit.run(*IDENTITY)
            factory.assert_called_once_with(require_environment=True)
            runner.assert_configuration_current.assert_called_once_with()
            self.assertEqual([runner.event_log_path, runner.release_id, runner.deployment_mode], [None] * 3)
            node, script, allowed, query = runner.run_with_input.call_args.args
            self.assertEqual((node, allowed, query), ('racknerd', {'report'}, audit.SQL.read_bytes()))
            self.assertEqual(runner.run_with_input.call_args.kwargs, {'timeout': 25})
            for marker in ('timeout 19 psql -X -q -w', 'PGCONNECT_TIMEOUT=3', 'default_transaction_read_only=on',
                           'resolve_production_commit', 'lslocks', '[[ $before == "$current" ]]'):
                self.assertIn(marker, script)
            self.assertEqual(script.count('check_live </dev/null'), 2)
            self.assertEqual(result['status'], 'sample_consistent')
            self.assertEqual(result['positive_paid'], {'balance': 1, 'subscription': 1, 'frozen': 1})
            self.assertNotIn('batch', json.dumps(result))
            self.assertEqual(result['sql_sha256'], hashlib.sha256(query).hexdigest())

    def test_fails_closed_without_leaking_partial_output(self):
        with mock.patch.object(audit, 'SSHRunner', autospec=True) as factory:
            remote = factory.return_value.run_with_input
            for invalid in (['bad', *IDENTITY[1:]], [IDENTITY[0], 'bad', IDENTITY[2]],
                            [*IDENTITY[:2], '2026-01-01T00:00:00'], [*IDENTITY[:2], IDENTITY[2] + '\n']):
                with self.assertRaises(ValueError):
                    audit.run(*invalid)
            factory.assert_not_called()
            for failure, stage, category in (
                (TimeoutError('sensitive data'), 'ssh', 'timeout'),
                (KeyboardInterrupt(), 'local', 'interrupted'),
                (None, 'local_report', 'invalid_report'),
            ):
                remote.side_effect = failure
                remote.return_value.values = {'report': json.dumps(dict(reduce_sample(sample_rows()), secret='raw'))}
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(audit.main(ARGS), 1)
                self.assertEqual(json.loads(output.getvalue()), {
                    'status': 'insufficient', 'reason': 'probe_failed', 'stage': stage, 'failure': category,
                })
            self.assertEqual(remote.call_count, 3)

    def test_batch_contract_and_allowlist(self):
        for index, change in [(1, {'read_only': False}), (2, {'user_id': 7}), (3, {'kind': 'raw'}),
                              (4, {'rate_basis': 'raw'}), (5, {'batch': 3}), (6, {'capped': True}),
                              (7, {'sampled_users': True}), (8, {'gap_credits': -1})]:
            rows = sample_rows()
            rows[index].update(change)
            with self.assertRaises(ValueError):
                reduce_sample(rows)
        for index in range(len(sample_rows())):
            rows = sample_rows()
            del rows[index]
            with self.assertRaises(ValueError):
                reduce_sample(rows)

    def test_evidence_boundaries(self):
        for index, change, expected in [
            (1, {'late_trigger': False}, 'review'), (2, {'inconsistent': 1}, 'review'),
            (3, {'rate_basis': 'base'}, 'insufficient'), (3, {'positive_paid': 0}, 'insufficient'),
            (4, {'positive_paid': 0, 'explicit_zero': 1}, 'insufficient'),
            (4, {'sampled': 0, 'positive_paid': 0, 'rate_basis': 'no_sample'}, 'insufficient'),
            (4, {'type_conflicts': 1}, 'review'), (5, {'today_raw_multi_matched': 0}, 'insufficient'),
            (5, {'pending_floor': 1}, 'insufficient'), (5, {'duplicate_indices': 1}, 'review'),
        ]:
            rows = sample_rows()
            rows[index].update(change)
            self.assertEqual(audit.classify(reduce_sample(rows)), expected, change)

    def test_sql_is_a_single_bounded_read(self):
        sql = audit.SQL.read_text(encoding='utf-8')
        self.assertTrue(sql.startswith('BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;'))
        self.assertTrue(sql.rstrip().endswith('ROLLBACK;'))
        self.assertNotRegex(sql.upper(), r'\b(INSERT|UPDATE|DELETE|MERGE|COPY|DROP|CREATE|TRUNCATE|ALTER|COMMIT|CALL|DO)\b')
        for text in ('SET LOCAL ROLE pg_read_all_data', "statement_timeout = '5s'", "lock_timeout = '300ms'",
                     "idle_in_transaction_session_timeout = '8s'", 'DECLARE sample NO SCROLL CURSOR',
                     'LIMIT 1 OFFSET offs.ix', 'CLOSE sample;'):
            self.assertIn(text, sql)
        self.assertEqual(sql.count('FETCH NEXT FROM sample;'), 8)


class BusinessPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configured = os.getenv('SUB2API_TEST_POSTGRES_BIN')
        if not configured:
            raise unittest.SkipTest('set SUB2API_TEST_POSTGRES_BIN for an isolated PostgreSQL 16+ test')
        binaries = Path(configured).resolve()
        scratch = SCRIPTS.parents[3] / '.tmp'
        scratch.mkdir(exist_ok=True)
        root = scratch / ('business-postgres-' + secrets.token_hex(12))
        root.mkdir()
        if root.resolve() != root or root.parent != scratch:
            raise AssertionError('unexpected cluster location')
        data = root / 'data'
        password = secrets.token_hex(24)
        password_file = root / 'init'
        password_file.write_text(password + '\n', encoding='ascii')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]

        def pg(tool, *args):
            executable = binaries / (tool + ('.exe' if os.name == 'nt' else ''))
            subprocess.run([str(executable), '-D', str(data), *args], cwd=root, check=True, timeout=180,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

        def stop():
            pid_file = data / 'postmaster.pid'
            if pid_file.exists() and not pid_file.read_text(encoding='utf-8').startswith('-'):
                pg('pg_ctl', 'stop', '-w', '-t', '120', '-m', 'fast')
            if root.resolve() == root and root.parent == scratch and not pid_file.exists():
                shutil.rmtree(root)

        cls.addClassCleanup(stop)
        env = {name: value for name, value in os.environ.items() if not name.startswith('PG')}
        with mock.patch.dict(os.environ, env, clear=True):
            pg('initdb', '--no-sync', '--no-locale', '--encoding=UTF8', '-U', 'fixture', '--auth=scram-sha-256',
               '--pwfile=' + str(password_file))
            password_file.unlink()
            pg('pg_ctl', 'start', '-w', '-l', str(root / 'server.log'), '-o',
               f'-h 127.0.0.1 -p {port} -c shared_buffers=16MB -c max_connections=8 -c fsync=off')
        cls.data = data
        cls.connection = dict(host='127.0.0.1', port=port, user='fixture', password=password,
                              connect_timeout=5, autocommit=True)

    def setUp(self):
        import psycopg
        from psycopg import sql

        dbname = 'fixture_' + secrets.token_hex(12)
        with psycopg.connect(dbname='postgres', **self.connection) as admin:
            if Path(admin.execute('SHOW data_directory').fetchone()[0]).resolve() != self.data:
                raise AssertionError('unexpected database directory')
            admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(dbname)))
        self.db = psycopg.connect(dbname=dbname, **self.connection)
        self.addCleanup(self.db.close)
        self.db.execute("""SET TIME ZONE 'Asia/Shanghai';
            CREATE TABLE schema_migrations(filename text primary key,checksum text);
            CREATE TABLE users(id bigint primary key,deleted_at timestamptz,default_group_rate_percent numeric);
            CREATE TABLE groups(id bigint primary key,deleted_at timestamptz,rate_multiplier numeric);
            CREATE TABLE user_group_rate_multipliers(user_id bigint,group_id bigint,rate_percent numeric,rate_multiplier numeric);
            CREATE TABLE usage_logs(id bigserial primary key,user_id bigint,created_at timestamptz,group_id bigint,
                billing_type smallint, subscription_id bigint, total_cost numeric, actual_cost numeric, rate_multiplier numeric);
            CREATE INDEX idx_usage_logs_created_at ON usage_logs(created_at);
            CREATE INDEX idx_usage_logs_user_id ON usage_logs(user_id);
            CREATE INDEX idx_usage_logs_user_created ON usage_logs(user_id,created_at);
            CREATE TABLE settings(key text primary key,value text,updated_at timestamptz);
        """)
        for filename in ('209_user_usage_aggregation.sql', '260_daily_activity_rewards.sql',
                         '317_user_rate_discount_activity.sql', '318_activity_spend_floors.sql'):
            migration = SCRIPTS.parents[3] / 'backend' / 'migrations' / filename
            self.db.execute(migration.read_text(encoding='utf-8'))
            self.db.execute('INSERT INTO schema_migrations VALUES (%s,%s)',
                            (filename, hashlib.sha256(migration.read_bytes().strip()).hexdigest()))

    def snapshot(self):
        query = audit.SQL.read_text(encoding='utf-8').replace(":'live_at'", "(now()-interval '20 minutes')")
        query = query.replace(":'app_time'", '(extract(epoch FROM now()))')
        lines = []
        with self.db.cursor() as cursor:
            cursor.execute(query, prepare=False)
            while True:
                if cursor.description:
                    lines.extend(str(row[0]) if isinstance(row[0], int) else json.dumps(row[0]) for row in cursor.fetchall())
                if not cursor.nextset():
                    break
        self.assertEqual(self.db.info.transaction_status.name, 'IDLE')
        report = audit.evidence.reduce_rows('\n'.join(lines))
        report['status'] = audit.classify(report)
        return report

    def test_sync_with_indexed_history_and_day_boundaries(self):
        self.db.execute("""
            INSERT INTO users SELECT id,null,null FROM generate_series(1,10) id;
            UPDATE settings SET value=extract(epoch FROM current_date::timestamptz-interval '5 days'
                +interval '15 minutes')::text WHERE key='daily_activity_started_at';
            INSERT INTO settings VALUES ('daily_activity_config',
                '{"enabled":true,"consumption_draw_threshold":50}',now()-interval '6 days');
            UPDATE user_rate_discount_settings SET published_on=current_date;

            INSERT INTO usage_logs(user_id,created_at,actual_cost)
            SELECT 1,current_date-interval '2 days'+(i%86400)*interval '1 second',0.0001
            FROM generate_series(1,280000) i;
            INSERT INTO usage_logs(user_id,created_at,actual_cost)
            SELECT 100+i%512,current_date-interval '3 days'+(i%86400)*interval '1 second',1
            FROM generate_series(1,320000) i;
            INSERT INTO usage_logs(user_id,created_at,actual_cost)
            SELECT 1,current_date::timestamptz,0 FROM generate_series(1,180000);
            INSERT INTO usage_logs(user_id,created_at,actual_cost) VALUES
                (1,current_date-interval '5 days'+interval '15 minutes'-interval '1 microsecond',900),
                (1,current_date-interval '5 days'+interval '15 minutes',49),
                (1,current_date-interval '1 hour',51),
                (1,now(),-1000),(1,now(),'Infinity'),(1,now(),'NaN'),
                (1,(current_date+1)::timestamptz,500),
                (2,(current_date+1)::timestamptz-interval '1 microsecond',100);
            INSERT INTO usage_logs(user_id,created_at,actual_cost)
            SELECT id,now(),CASE WHEN id=1 THEN 100 ELSE 1 END FROM users;

            UPDATE usage_dashboard_user_backfill_state
            SET status='available',coverage_start=current_date-30,coverage_end=current_date WHERE id=1;
            INSERT INTO usage_dashboard_user_daily(user_id,bucket_date,user_spend) VALUES
                (3,current_date-5,900), (4,current_date-1,35);
            INSERT INTO usage_dashboard_user_hourly(user_id,bucket_start,user_spend) VALUES
                (3,current_date-interval '5 days',900),
                (3,current_date-interval '5 days'+interval '1 hour',49);
            INSERT INTO user_rate_discount_late_usage VALUES (current_date-1,4,20);
            INSERT INTO activity_spend_floors VALUES (1,current_date-1,current_date-1,100),
                (1,current_date,current_date,100);
            INSERT INTO activity_draw_credits(user_id,activity_type,credit_index,source,created_at) VALUES
                (1,'spend_draw',0,'threshold',current_date-interval '1 hour'),
                (1,'spend_draw',1,'threshold',current_date-interval '1 hour'),
                (1,'spend_draw',2,'threshold',now()),(1,'spend_draw',3,'threshold',now()),
                (3,'spend_draw',0,'threshold',current_date-interval '5 days'+interval '15 minutes');
            ANALYZE;
        """)
        sync = self.snapshot()['sync']
        expected = dict.fromkeys(audit.evidence.SYNC_COUNTS, 0)
        expected.update(sampled_users=8, computed_gap_users=3, natural_grants_users=1,
                        multi_step_matched=1, today_raw_multi_matched=1, unmatched_short=2,
                        pending_floor=3, ambiguous_users=1, gap_credits=3,
                        closed_day_gap_credits=1, gap_with_today_crossing=1)
        self.assertEqual({key: sync[key] for key in expected}, expected)
        self.assertTrue(sync['usable'])
        self.assertTrue(sync['capped'])

    def test_cursor_and_eligibility(self):
        report = self.snapshot()
        self.assertEqual(report['migrations']['exact_migrations'], 2)
        self.assertEqual(report['sync']['sync_status'], 'insufficient')
        self.db.execute("""
            UPDATE settings SET value=extract(epoch from current_date::timestamptz-interval '5 days'+interval '15 minutes')::text;
            INSERT INTO settings VALUES ('daily_activity_config','{"enabled":true,"consumption_draw_threshold":50}',now()-interval '6 days');
            UPDATE user_rate_discount_settings SET published_on=current_date;
            UPDATE usage_dashboard_user_backfill_state
            SET status='available',coverage_start=current_date-30,coverage_end=current_date WHERE id=1;
        """)
        self.assertEqual(self.snapshot()['sync']['sync_status'], 'no_sample')
        self.db.execute("""
            INSERT INTO users VALUES (1,null,null),(2,null,80),(3,null,80),(4,null,80);
            INSERT INTO groups VALUES (1,null,1);
            INSERT INTO user_group_rate_multipliers VALUES (3,1,0,0.5),(4,1,null,0.5);
            INSERT INTO user_rate_discount_daily_snapshots SELECT id,current_date,205,200,500,99,1,current_date-30,
                current_date,current_date+1,now()-interval '1 hour' FROM users;
            INSERT INTO usage_logs(user_id,created_at,group_id,billing_type,subscription_id,total_cost,actual_cost,rate_multiplier) VALUES
                (1,now(),1,0,null,1,0.99,0.99),(2,now(),1,1,1,1,0.8,0.8),
                (3,now(),1,0,null,1,0,0),(4,now(),1,0,null,1,0.5,0.5);
            INSERT INTO usage_dashboard_user_daily(user_id,bucket_date,user_spend)
            VALUES (1,current_date-1,49),(1,current_date-5,250);
            INSERT INTO usage_logs(user_id,created_at,actual_cost) VALUES (1,current_date-interval '1 hour',51);
            INSERT INTO activity_spend_floors VALUES (1,current_date-1,current_date-1,100);
        """)
        report = self.snapshot()
        self.assertEqual(report['positive_paid'], {'balance': 2, 'subscription': 1, 'frozen': 1})
        self.assertEqual({row['rate_basis'] for row in report['billing']}, {'group_pct', 'group_fixed', 'user_pct', 'frozen'})
        self.assertEqual(report['sync']['sync_status'], 'no_natural_grant')
        self.assertEqual(report['sync']['gap_credits'], 2)
        self.assertEqual(report['sync']['closed_day_gap_credits'], 2)
        self.db.execute("INSERT INTO activity_draw_requests(user_id,activity_type,idempotency_key_hash,count) VALUES (1,'invite_draw','test',1)")
        report = self.snapshot()
        self.assertEqual(report['sync']['gap_with_draw'], 1)
        self.assertEqual(report['sync']['sync_status'], 'no_natural_grant')
        self.db.execute("""
            INSERT INTO activity_draw_credits(user_id,activity_type,credit_index,source,consumed_at)
            SELECT 1,'spend_draw',idx,'threshold',CASE WHEN idx=0 THEN now() END FROM generate_series(0,1) idx;
        """)
        report = self.snapshot()
        self.assertEqual(report['sync']['sync_status'], 'sample_consistent')
        self.assertEqual(report['sync']['multi_step_matched'], 1)
        self.assertEqual(report['sync']['today_raw_multi_matched'], 0)
        self.assertEqual(report['status'], 'insufficient')
        self.db.execute("""
            INSERT INTO usage_logs(user_id,created_at,group_id,billing_type,total_cost,actual_cost,rate_multiplier)
            VALUES (2,now(),1,0,125,100,0.8);
        """)
        sync = self.snapshot()['sync']
        self.assertEqual((sync['pending_floor'], sync['gap_with_today_crossing'], sync['gap_credits']), (1, 1, 2))
        self.assertEqual(sync['sync_status'], 'insufficient')
        self.db.execute("""
            INSERT INTO activity_spend_floors VALUES (2,current_date,current_date,100);
            INSERT INTO activity_draw_credits(user_id,activity_type,credit_index,source)
            SELECT 2,'spend_draw',idx,'threshold' FROM generate_series(0,1) idx;
        """)
        report = self.snapshot()
        self.assertEqual(report['sync']['today_raw_multi_matched'], 1)
        self.assertEqual(report['status'], 'sample_consistent')
        self.db.execute("""
            UPDATE settings SET value=extract(epoch FROM current_date::timestamptz+interval '1 microsecond')::text
            WHERE key='daily_activity_started_at';
        """)
        self.assertGreater(self.snapshot()['sync']['unmatched_over'], 0)
        self.db.execute("""
            UPDATE settings SET value=extract(epoch FROM current_date::timestamptz-interval '5 days'+interval '15 minutes')::text
            WHERE key='daily_activity_started_at';
            UPDATE usage_logs SET subscription_id=null, actual_cost=5 WHERE billing_type=1;
            UPDATE user_rate_discount_daily_snapshots SET rate_percent=97 WHERE user_id=1;
            UPDATE schema_migrations SET checksum='bad' WHERE filename LIKE '317%';
        """)
        report = self.snapshot()
        self.assertEqual(report['status'], 'review')
        self.assertEqual(report['publication']['inconsistent'], 1)
        self.assertEqual(report['migrations']['altered'], 1)
        for key in ('cost_deltas', 'type_conflicts', 'rate_deltas'):
            self.assertEqual(sum(row[key] for row in report['billing']), 1)
        self.db.execute("""
            ALTER TABLE activity_draw_credits DROP CONSTRAINT activity_draw_credits_user_id_activity_type_credit_index_key;
            INSERT INTO activity_draw_credits(user_id,activity_type,credit_index,source) VALUES(2,'spend_draw',0,'threshold');
        """)
        report = self.snapshot()
        self.assertFalse(report['migrations']['credit_key'])
        self.assertEqual(report['sync']['sync_status'], 'duplicate_index')
        self.assertEqual(report['sync']['unmatched_over'], 1)
        self.db.execute("UPDATE usage_dashboard_user_backfill_state SET coverage_start=coverage_start+interval '1 microsecond'")
        report = self.snapshot()
        self.assertFalse(report['publication']['covered'])
        self.assertFalse(report['sync']['usable'])
        self.db.execute("""UPDATE usage_dashboard_user_backfill_state SET coverage_start=current_date-30;
                         INSERT INTO usage_logs(user_id,created_at,actual_cost) SELECT idx,now(),1 FROM generate_series(10,21) idx;""")
        sync = self.snapshot()['sync']
        self.assertEqual(sync['sampled_users'], 8)
        self.assertTrue(sync['capped'])
        self.db.execute("""UPDATE usage_dashboard_user_backfill_state SET coverage_start=current_date-30;
                         UPDATE settings SET value='bad' WHERE key='daily_activity_config'""")
        self.assertEqual(self.snapshot()['sync']['sync_status'], 'insufficient')
