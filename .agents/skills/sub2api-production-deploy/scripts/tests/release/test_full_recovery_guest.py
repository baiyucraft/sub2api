"""Fail-closed Guest preparation inputs and actual image import contracts."""
from copy import deepcopy
import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from release import full_recovery_guest as guest


class FullRecoveryGuestTests(unittest.TestCase):
    def setUp(self):
        self.manifest={'schema':1,'drill_id':'full-dr-12345678-1234-4234-8234-123456789abc','release_id':'270-aaaaaaaaaaaa-1-deadbeef','pre_image_id':'sha256:'+'a'*64,'images':[{'role':role,'image_id':'sha256:'+char*64,'path':'/opt/sub2api-full-recovery-input/images/images.tar','sha256':'d'*64,'bytes':123} for role,char in [('app','a'),('postgres','b'),('redis','c')]],'backup_units':[{'name':'sub2api-backup.'+suffix,'path':'/opt/sub2api-full-recovery-input/units/sub2api-backup.'+suffix,'sha256':'e'*64,'bytes':100} for suffix in ('service','timer')],'active_app':{'container':'sub2api','port':18080,'instance_id':'old-active','release_id':'old'},'source_snapshot_path':'/opt/sub2api-full-recovery-input/source-snapshot.json','compose_plugin_sha256':'f'*64}
        self.manifest['docker_daemon_config_sha256']=hashlib.sha256(guest.DAEMON_BYTES).hexdigest()
        self.manifest['docker_version']='29.1.3'

    def test_manifest_requires_exact_images_units_and_guest_paths(self):
        self.assertEqual(guest.validate_manifest(self.manifest),self.manifest)
        for change in ('duplicate_role','missing_unit','host_path','synthetic_image','bad_port','unknown_field'):
            value=deepcopy(self.manifest)
            if change=='duplicate_role': value['images'][1]['role']='app'
            if change=='missing_unit': value['backup_units'].pop()
            if change=='host_path': value['images'][0]['path']='/var/lib/docker/images.tar'
            if change=='synthetic_image': value['images'][0]['image_id']='latest'
            if change=='bad_port': value['active_app']['port']=8080
            if change=='unknown_field': value['verified']=True
            with self.subTest(change=change),self.assertRaises(RuntimeError): guest.validate_manifest(value)

    def test_manifest_hash_is_checked_before_parsing_or_commands(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'manifest'; path.write_text('{}')
            with mock.patch.object(guest,'regular'),mock.patch.object(guest,'strict_json') as parse,mock.patch.object(guest,'command') as command,self.assertRaises(RuntimeError):
                guest.approved_manifest(path,{'guest_manifest_sha256':'0'*64})
            parse.assert_not_called(); command.assert_not_called()

    def test_source_snapshot_actual_commit_and_image_are_bound(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'manifest'; path.write_text('{}')
            snapshot=Path(temp)/'snapshot'; snapshot.write_text('{}')
            manifest=deepcopy(self.manifest); manifest['source_snapshot_path']=str(snapshot)
            context={'source_snapshot_sha256':guest.digest(snapshot),'commit_sha':'1'*40,'candidate_image_id':manifest['pre_image_id']}
            approval={k:manifest[k] for k in ('drill_id','release_id','pre_image_id')}; approval.update(guest_manifest_sha256=guest.digest(path),drill_context=context)
            for actual in ({'production_current_commit_sha':'2'*40,'current_image_id':manifest['pre_image_id']},{'production_current_commit_sha':'1'*40,'current_image_id':'sha256:'+'9'*64}):
                with mock.patch.object(guest,'regular'),mock.patch.object(guest,'validate_manifest',return_value=manifest),mock.patch.object(guest,'strict_json',side_effect=[manifest,actual]),self.assertRaises(RuntimeError): guest.approved_manifest(path,approval)

    def test_combined_archive_loaded_once_and_each_exact_image_observed(self):
        def fake_digest(p):
            return {'docker-compose':'f'*64,'daemon.json':self.manifest['docker_daemon_config_sha256']}.get(p.name,'d'*64)
        def output(argv,*args):
            if argv[:2]==['docker','version']: return b'29.1.3'
            if argv[:2]==['docker','info']: return b'[["driver-type","io.containerd.snapshotter.v1"]]'
            if argv[:3]==['docker','compose','version']: return b'v2'
            if argv[:2]==['docker','load']: return b'loaded'
            if argv[:3]==['docker','image','inspect']: return argv[-1].encode()
            raise AssertionError('unexpected mutation')
        with mock.patch.object(guest,'verify_inputs'),mock.patch.object(guest,'verify_nginx_runtime'),mock.patch.object(guest,'regular'),mock.patch.object(guest,'digest',side_effect=fake_digest),mock.patch.object(Path,'stat') as info,mock.patch.object(guest,'command',side_effect=output) as command:
            info.return_value.st_size=123
            # Missing unit input then stops before live systemd mutation.
            with self.assertRaises(RuntimeError): guest.prepare_system(self.manifest,{},Path('/helpers'),{},Path('/raw'))
            loads=[c for c in command.call_args_list if c.args[0][:2]==['docker','load']]
            checks=[c for c in command.call_args_list if c.args[0][:3]==['docker','image','inspect']]
            self.assertEqual(len(loads),1); self.assertEqual(len(checks),3)

    def test_private_outputs_never_overwrite_failure_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'receipt'; guest.write_private(p,b'first')
            with self.assertRaises(RuntimeError): guest.write_private(p,b'replaced')
            self.assertEqual(p.read_bytes(),b'first')

    def test_prepare_source_rejects_missing_recovery_state_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "release-state" / self.manifest["release_id"]
            with self.assertRaises(RuntimeError):
                guest.private_directory(missing)

    def test_source_starts_only_data_services_before_downtime_ingress(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            inventory=root/'inventory'; helpers=root/'helpers'; helpers.mkdir()
            release=self.manifest['release_id']
            state=root/'opt/sub2api/backups/release-state'/release
            for name in ('config/app','config/certbot','metadata','config/nginx/sites-enabled',
                         'config/nginx/conf.d','config/nginx/snippets','config/nginx/release-backups','config/nginx/logrotate'):
                (inventory/name).mkdir(parents=True,exist_ok=True)
            for name in ('metadata/migrations.txt','metadata/images.txt','config/nginx/nginx.conf'):
                (inventory/name).write_bytes(b'fixture\n')
            for path in (state,root/'etc/nginx',root/'opt/sub2api/releases'/release): path.mkdir(parents=True)
            def inside(name):
                self.assertTrue(name.startswith('/'))
                return root/name.lstrip('/')
            def ingress(*args):
                self.assertEqual((state/'backup-result.sha256').read_text(),guest.digest(state/'backup-result')+'  backup-result\n')
                self.assertEqual(json.loads((state/'backup-result').read_bytes()),{'fixture':True})
            with mock.patch.object(guest,'Path',side_effect=inside),mock.patch.object(guest,'private_directory'), \
                 mock.patch.object(guest,'restore_nginx_include_closure'),mock.patch.object(guest,'verify_containerd_runtime'), \
                 mock.patch.object(guest,'restore_image_references'),mock.patch.object(guest,'command') as command, \
                 mock.patch.object(guest,'prepare_downtime_ingress',side_effect=ingress) as apply:
                result=guest.prepare_source(self.manifest,{'drill_context':{'deployment_mode':'downtime'}},
                                            inventory,{'fixture':True},helpers,{},root/'raw',stage=mock.Mock())
            self.assertEqual(result['status'],'prepared')
            apply.assert_called_once()
            self.assertEqual(command.call_count,1)
            self.assertIn('up -d --no-deps --pull never postgres redis;',command.call_args.args[0][2])

    def test_downtime_ingress_requires_fresh_complete_receipt(self):
        for receipt in (b'',b'nginx_ingress_applied=true\n',b'nginx_ingress_applied=already_applied\n'):
            stages=[]
            with self.subTest(receipt=receipt),mock.patch.object(guest,'command',return_value=receipt),self.assertRaisesRegex(RuntimeError,'receipt'):
                guest.prepare_downtime_ingress(Path('/helpers'),{},Path('/raw'),stages.append)
            self.assertEqual(stages[-1],'guest_ingress_verify')

    def test_guest_command_storage_failure_preserves_category(self):
        with tempfile.TemporaryDirectory() as temp,mock.patch.object(guest.subprocess,'run',return_value=
                subprocess.CompletedProcess([],1,b'',b'private: No space left on device')):
            with self.assertRaisesRegex(guest.GuestPreparationBlocked,'^storage_exhausted$'):
                guest.command(['fixture'],Path(temp)/'private')

    def test_backup_mask_requires_observed_timer_and_service_exit_codes(self):
        from test_freeze_recovery import shell
        helpers=Path(__file__).resolve().parents[2]/'maintenance/release'
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            shutil.copyfile(helpers/'compose-contract.sh',root/'compose-contract.sh')
            def inside(name):
                return root/name.lstrip('/')
            for item in self.manifest['images']+self.manifest['backup_units']:
                path=inside(item['path']); path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes(b'x'*item['bytes']); item['sha256']=guest.digest(path)
            (root/'etc/systemd/system').mkdir(parents=True)
            def fake_digest(path):
                if path.name=='docker-compose': return self.manifest['compose_plugin_sha256']
                if path.name=='daemon.json': return self.manifest['docker_daemon_config_sha256']
                return hashlib.sha256(path.read_bytes()).hexdigest()
            def command(argv,raw,env):
                if argv[:2]==['docker','version']: return self.manifest['docker_version'].encode()
                if argv[:2]==['docker','info']: return b'[["driver-type","io.containerd.snapshotter.v1"]]'
                if argv[:3]==['docker','image','inspect']: return argv[-1].encode()
                if argv[0]=='systemctl': calls.append(argv[1:]); return b''
                if argv[:2]==['bash','-c']:
                    self.assertEqual(argv[3:],['backup-state',str(root)])
                    calls.append(['backup-state'])
                    for fault in ('timer','service','disabled',''):
                        result=shell(root,r'''
set -- "$PWD"
systemctl() {
  case "$*" in
    'is-enabled sub2api-backup.timer') [[ $FAULT != disabled ]] || { echo disabled; return 1; }; echo enabled ;;
    'is-active sub2api-backup.timer') echo active; [[ $FAULT != timer ]] ;;
    'is-active sub2api-backup.service') echo inactive; [[ $FAULT != service ]] || return 71; return 3 ;;
    *) return 99 ;;
  esac
}
'''+argv[2],require_jq=False,FAULT=fault)
                        self.assertEqual(result.returncode==0,not fault,(fault,result.stderr))
                    return b''
                if argv[0]=='bash':
                    self.assertEqual(argv[1],str(root/'mask-backup-units.sh'))
                    Path(env['STATE_DIR']).mkdir()
                    calls.append(['mask'])
                return b''
            stages=[]; calls=[]
            with mock.patch.object(guest,'Path',side_effect=inside),mock.patch.object(guest,'verify_inputs'), \
                 mock.patch.object(guest,'verify_nginx_runtime'),mock.patch.object(guest,'regular'), \
                 mock.patch.object(guest,'digest',side_effect=fake_digest),mock.patch.object(guest,'private_directory'), \
                 mock.patch.object(guest,'command',side_effect=command):
                guest.prepare_system(self.manifest,{},root,{},root/'raw',stage=stages.append)
            self.assertEqual(stages,['guest_backup_mask'])
            self.assertEqual(calls,[['daemon-reload'],['enable','sub2api-backup.timer'],['start','sub2api-backup.timer'],
                                    ['stop','sub2api-backup.service'],['reset-failed','sub2api-backup.service'],
                                    ['backup-state'],['mask']])

    def test_downtime_context_ingress_and_coordinated_cleanup(self):
        # Run the real shell protocol in a temporary tree. Only Guest OS
        # observers and the external authorization checks are stand-ins.
        from test_freeze_recovery import shell
        scripts=Path(__file__).resolve().parents[2]/'maintenance/release'
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve(); rid=self.manifest['release_id']
            claim=root/'opt/sub2api/releases/.active-release'
            state=root/'opt/sub2api/backups/release-state'/rid
            release=claim.parent/rid
            assets=release/'recovery-helpers'/('a'*64)
            for path in (assets,state,claim,root/'run/lock',root/'etc/nginx/conf.d',root/'etc/nginx/snippets',
                         root/'etc/nginx/sites-enabled',root/'etc/nginx/sub2api-release-backups',root/'etc/logrotate.d'):
                path.mkdir(parents=True)
            for name in ('apply-nginx-ingress.sh','context.sh','nginx-ingress-contract.sh','compose-contract.sh',
                         'downtime.sh','cleanup-state.sh'):
                text=(scripts/name).read_text(encoding='utf-8')
                for path in ('/opt/sub2api','/etc/nginx','/run/lock','/etc/logrotate.d'):
                    text=text.replace(path,'$work'+path)
                if os.name=='nt':  # Git Bash defaults to the binary '*' filename marker.
                    text=text.replace('xargs -0 sha256sum','xargs -0 sha256sum --text')
                (assets/name).write_bytes(text.replace('/usr/bin/python3','verify_offline').encode())
            (assets/'recovery-isolation.sh').write_bytes(b'recovery_drill_assert_isolated() { [[ $RECOVERY_DRILL_MODE == 1 ]]; }\n')
            shutil.copytree(assets,claim/'assets')
            (root/'opt/sub2api/active-app').write_bytes(b'container=sub2api\nport=18080\ninstance_id=old-active\n')
            (root/'etc/nginx/sites-enabled/site').write_bytes(b'location / {\n    proxy_pass http://sub2api_release_backend;\n}\n')
            (root/'opt/sub2api-release-trust').mkdir()
            (root/'opt/sub2api-release-trust/vm-gate-ed25519.pub').touch()
            (root/'authorization').touch()
            (claim/'release_id').write_bytes(f'release_id={rid}\n'.encode())
            context=dict(candidate_image_id=self.manifest['pre_image_id'],archive_sha256='c'*64,
                         commit_sha='d'*40,profile=269,version='old',deployment_mode='downtime')
            (claim/'drill-metadata.json').write_bytes(json.dumps(context).encode())
            (release/'.prepared').write_bytes(f"release_id={rid}\ncandidate_image_id={self.manifest['pre_image_id']}\n".encode())
            (state/'masked.committed').touch()
            for name,data in [('sub2api-backup.timer.enabled','enabled'),('sub2api-backup.timer.active','active'),
                              ('sub2api-backup.service.active','inactive'),('backup-result','fixture'),
                              ('recovery-point.age','encrypted fixture'),('recovery-point.tar','plaintext fixture')]:
                (state/name).write_bytes((data+'\n').encode())
            setup=r'''
work=$PWD
RELEASE_DIR=$work/opt/sub2api/releases/$RID
claim=$work/opt/sub2api/releases/.active-release
RECOVERY_HELPER_BUNDLE_SHA256=$(printf a%.0s {1..64})
RECOVERY_ASSETS_DIR=$RELEASE_DIR/recovery-helpers/$RECOVERY_HELPER_BUNDLE_SHA256
RECOVERY_DRILL_AUTHORIZATION=$work/authorization
RECOVERY_DRILL_MODE=1
state_dir=$work/opt/sub2api/backups/release-state/$RID
set -- "$RECOVERY_ASSETS_DIR"
verify_offline() {
  if [[ $3 == - ]]; then cat >/dev/null; else [[ $* == *'--context '* && $FAULT != context ]]; fi
}
flock() { :; }
if [[ ${OS:-} == Windows_NT ]]; then
  install() { [[ $1 == -d && $2 == -m && $3 == 700 ]] && mkdir -p -- "${@:4}"; }
fi
stat() {
  case "$2" in
    '%u:%g:%a:%h') echo 0:0:400:1 ;;
    '%u:%g:%a') echo 0:0:700 ;;
    '%U:%G:%a') echo root:root:700 ;;
    '%U:%G:%a:%h') if [[ $3 == */logrotate.d/* ]]; then echo root:root:644:1; else echo root:root:600:1; fi ;;
    *) return 95 ;;
  esac
}
docker() {
  case "$*" in
    'image inspect -f {{.Id}} '*) echo "$5" ;;
    'ps -q --no-trunc') echo ctr ;;
    'inspect ctr') printf '[{"Config":{"Labels":{"com.docker.compose.service":"%s"}}}]\n' "${WRITER:-redis}" ;;
    *) return 96 ;;
  esac
}
systemctl() {
  case "$*" in
    'is-active nginx')
      if [[ $FAULT == online || ( $FAULT == restarted && -f $state_dir/nginx-ingress-transaction/applied ) ]]; then echo active; return 0; fi
      echo inactive; [[ $FAULT != query ]] || return 71; return 3 ;;
    'is-active sub2api-backup.'*) echo inactive; return 3 ;;
    'is-enabled sub2api-backup.timer') if [[ $FAULT == timer ]]; then echo enabled; return 0; fi; echo masked; return 1 ;;
    'is-enabled sub2api-backup.service') echo masked; return 1 ;;
    *) return 97 ;;
  esac
}
nginx() {
  if [[ $1 == -t ]]; then [[ $FAULT != config ]]; return; fi
  [[ $1 == -T ]]
  for file in "$work"/etc/nginx/{sites-enabled/site,snippets/sub2api-release-ingress.conf,conf.d/sub2api-release-observability.conf}; do
    printf '# configuration file %s:\n' "$file"
    cat "$file"
  done
}
'''
            def run(script):
                return shell(root,setup+script,RID=rid,RECOVERY_FULL_DRILL_ID=self.manifest['drill_id'],
                             FAULT=fault,WRITER='sub2api' if fault=='writer' else 'redis')
            scripts_run={}
            def command(argv,raw,env):
                if argv==['nginx','-t']: script='nginx -t'
                elif argv[:2]==['bash','-c']:
                    self.assertEqual(argv[4],str(assets))
                    script=argv[2]
                    scripts_run[argv[3]]=script
                else:
                    self.assertEqual(argv,['bash',str(assets/'apply-nginx-ingress.sh')])
                    script='source "$1/apply-nginx-ingress.sh"'
                result=run(script)
                if result.returncode:
                    raise guest.GuestPreparationBlocked(f'{stages[-1]}: {result.stderr}')
                return result.stdout.encode()
            fault=''
            created=run('''
(cd "$claim" && sha256sum release_id drill-metadata.json assets/* > CLAIM_SHA256SUMS)
cd "$state_dir"
sha256sum sub2api-backup.* > backup-units.sha256
sha256sum masked.committed backup-units.sha256 > SHA256SUMS
sha256sum backup-result > backup-result.sha256
sha256sum recovery-point.age > recovery-point.age.sha256
''')
            self.assertEqual(created.returncode,0,created.stderr)
            txn=state/'nginx-ingress-transaction'
            with mock.patch.object(guest,'command',side_effect=command):
                for fault,expected in [('config','guest_nginx_config'),('context','guest_downtime_context'),
                                       ('online','guest_downtime_preflight'),('query','guest_downtime_preflight'),
                                       ('timer','guest_downtime_preflight'),('writer','guest_downtime_preflight')]:
                    stages=[]
                    with self.subTest(fault=fault),self.assertRaises(guest.GuestPreparationBlocked):
                        guest.prepare_downtime_ingress(assets,{},root/'raw',stages.append)
                    self.assertEqual(stages[-1],expected)
                    self.assertFalse(txn.exists())
                fault=''; stages=[]
                guest.prepare_downtime_ingress(assets,{},root/'raw',stages.append)
                self.assertTrue((txn/'applied').is_file())
                self.assertEqual(stages[-1],'guest_ingress_verify')
                fault='restarted'
                self.assertNotEqual(run(scripts_run['verify-ingress']).returncode,0)
                fault=''
                snapshot=txn/'files/site'
                original=snapshot.read_bytes()
                snapshot.write_bytes(b'drift')
                self.assertNotEqual(run(scripts_run['verify-ingress']).returncode,0)
                snapshot.write_bytes(original)
                with self.assertRaises(guest.GuestPreparationBlocked):
                    guest.prepare_downtime_ingress(assets,{},root/'raw',stages.append)
                self.assertEqual(stages[-1],'guest_downtime_context')
            self.assertNotEqual(run('source "$1/cleanup-state.sh"').returncode,0)
            self.assertTrue((state/'recovery-point.tar').is_file())
            (state/'nginx-recovery-restored').touch()
            finished=run('source "$1/cleanup-state.sh"')
            self.assertEqual(finished.returncode,0,finished.stderr)
            self.assertFalse(txn.exists())
            self.assertFalse((state/'recovery-point.tar').exists())
            self.assertTrue((state/'recovery-point.age').is_file())
            self.assertTrue((claim/'plaintext-cleaned').is_file())

    def test_digest_references_use_system_containerd_and_verify_docker_identity(self):
        image = 'sha256:' + 'b'*64
        source = 'postgres@' + image
        reference = 'docker.io/library/' + source
        ctr = ['ctr','--address','/run/containerd/containerd.sock','--namespace','moby','images']
        def output(argv,*args):
            if argv == [*ctr,'list','--quiet']: return ('moby-dangling@'+image+'\n').encode()
            if argv == [*ctr,'tag','moby-dangling@'+image,reference]: return b''
            if argv == ['docker','image','inspect','--format','{{.Id}}',source]: return image.encode()
            raise AssertionError('unexpected command or containerd socket')
        with mock.patch.object(guest,'verify_oci_content') as content,mock.patch.object(guest,'command',side_effect=output) as command:
            guest.restore_image_references(['postgres '+source+' '+image],{image},Path('/raw'),{})
        content.assert_called_once_with(image,Path('/raw'),{})
        self.assertEqual(command.call_count,3)

    def test_existing_digest_reference_is_observed_without_retagging(self):
        image = 'sha256:' + 'c'*64
        source = 'docker.io/library/redis@' + image
        def output(argv,*args):
            if argv[-2:] == ['list','--quiet']: return (source+'\n').encode()
            if argv[:3] == ['docker','image','inspect']: return image.encode()
            raise AssertionError('existing reference must not be mutated')
        with mock.patch.object(guest,'verify_oci_content'),mock.patch.object(guest,'command',side_effect=output) as command:
            guest.restore_image_references(['redis '+source+' '+image],{image},Path('/raw'),{})
        self.assertEqual(command.call_count,2)

    def test_descriptor_mismatch_blocks_before_tag_or_docker_commands(self):
        image = 'sha256:' + 'b'*64
        def output(argv,*args):
            if argv[-2:] == ['list','--quiet']: return b'wrong-image\n'
            raise AssertionError('mismatched descriptor must not be used')
        with mock.patch.object(guest,'verify_oci_content'),mock.patch.object(guest,'command',side_effect=output) as command,self.assertRaisesRegex(RuntimeError,'reference missing'):
            guest.restore_image_references(['postgres postgres@'+image+' '+image],{image},Path('/raw'),{})
        self.assertEqual(command.call_count,1)

    def test_retagged_reference_still_requires_exact_docker_identity(self):
        image = 'sha256:' + 'b'*64
        def output(argv,*args):
            if argv[-2:] == ['list','--quiet']: return ('moby-dangling@'+image+'\n').encode()
            if 'tag' in argv: return b''
            return ('sha256:'+'c'*64).encode()
        with mock.patch.object(guest,'verify_oci_content'),mock.patch.object(guest,'command',side_effect=output),self.assertRaisesRegex(RuntimeError,'unavailable offline'):
            guest.restore_image_references(['postgres postgres@'+image+' '+image],{image},Path('/raw'),{})

    def test_missing_nginx_mime_data_blocks_before_system_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(OSError): guest.verify_nginx_runtime(Path(temp))
        with mock.patch.object(guest,'verify_inputs'),mock.patch.object(guest,'verify_nginx_runtime',side_effect=RuntimeError('missing MIME data')),mock.patch.object(guest,'command') as command,self.assertRaises(RuntimeError):
            guest.prepare_system(self.manifest,{},Path('/helpers'),{},Path('/raw'))
        command.assert_not_called()

    def test_nginx_mime_data_must_be_nonempty_bounded_and_private_package_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); mime = root/'etc/nginx/mime.types'
            mime.parent.mkdir(parents=True); mime.write_bytes(b'x'*guest.NGINX_MIME_BYTES)
            with mock.patch.object(guest,'regular') as regular,mock.patch.object(guest,'digest',return_value=guest.NGINX_MIME_SHA256):
                guest.verify_nginx_runtime(root)
                regular.assert_called_once_with(mime,mode=0o644)
                for data in (b'',b'x'*(128*1024+1)):
                    mime.write_bytes(data)
                    with self.assertRaises(RuntimeError): guest.verify_nginx_runtime(root)

    def nginx_source_fixture(self, base):
        snapshot = base/'snapshot'; snapshot.mkdir()
        for name in ('conf.d', 'sites-enabled', 'snippets'):
            (snapshot/name).mkdir()
        files = {'/etc/nginx/nginx.conf': b'http {\n include /etc/nginx/conf.d/*;\n}\n\n',
                 '/etc/nginx/mime.types': b'types { text/plain txt; }',
                 '/etc/nginx/conf.d/websocket.conf': b'map $http_upgrade $connection_upgrade { default upgrade; }\n'}
        (snapshot/'nginx.conf').write_bytes(files['/etc/nginx/nginx.conf'])
        dump = b''.join(b'# configuration file '+name.encode()+b':\n'+content+b'\n' for name,content in files.items())
        (snapshot/'nginx-T.txt').write_bytes(dump)
        return snapshot, files

    def test_nginx_source_includes_restore_exact_bytes_and_are_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp).resolve(); snapshot,files=self.nginx_source_fixture(base); root=base/'guest'; root.mkdir()
            guest.restore_nginx_include_closure(snapshot,root)
            for name,content in files.items():
                self.assertEqual((root/name.lstrip('/')).read_bytes(),content)
            guest.restore_nginx_include_closure(snapshot,root)
            self.assertEqual((snapshot/'nginx.conf').read_bytes(),files['/etc/nginx/nginx.conf'])

    def test_nginx_dump_drift_is_rejected_before_writing_any_file(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp).resolve(); snapshot,_=self.nginx_source_fixture(base); root=base/'guest'; root.mkdir()
            (snapshot/'nginx.conf').write_bytes(b'drift')
            with self.assertRaisesRegex(RuntimeError,'differs from captured'):
                guest.restore_nginx_include_closure(snapshot,root)
            self.assertEqual(list(root.iterdir()),[])

    def test_nginx_dump_rejects_duplicate_traversal_and_external_paths(self):
        for name in ('/etc/nginx/nginx.conf','/etc/nginx/../passwd','/etc/passwd'):
            with self.subTest(name=name),tempfile.TemporaryDirectory() as temp:
                base=Path(temp).resolve(); snapshot,_=self.nginx_source_fixture(base); root=base/'guest'; root.mkdir()
                with (snapshot/'nginx-T.txt').open('ab') as out:
                    out.write(b'# configuration file '+name.encode()+b':\nx\n\n')
                with self.assertRaises(RuntimeError): guest.restore_nginx_include_closure(snapshot,root)
                self.assertEqual(list(root.iterdir()),[])

    def test_nginx_include_symlink_is_rejected_before_any_other_write(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp).resolve(); snapshot,_=self.nginx_source_fixture(base); root=base/'guest'
            target=root/'etc/nginx'; target.mkdir(parents=True); outside=base/'outside'; outside.write_bytes(b'keep')
            try: (target/'mime.types').symlink_to(outside)
            except OSError: self.skipTest('symlinks unavailable')
            with self.assertRaises(RuntimeError): guest.restore_nginx_include_closure(snapshot,root)
            self.assertFalse((target/'nginx.conf').exists())
            self.assertEqual(outside.read_bytes(),b'keep')

    def test_nginx_extra_regular_module_is_rejected_before_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp).resolve(); snapshot,_=self.nginx_source_fixture(base); root=base/'guest'
            modules=root/'etc/nginx/modules-enabled'; modules.mkdir(parents=True)
            extra=modules/'50-mod-extra.conf'; extra.write_bytes(b'keep')
            with self.assertRaisesRegex(RuntimeError,'Unexpected Guest Nginx module'):
                guest.restore_nginx_include_closure(snapshot,root)
            self.assertFalse((root/'etc/nginx/nginx.conf').exists())
            self.assertEqual(extra.read_bytes(),b'keep')

    def test_nginx_only_extra_package_module_links_are_removed(self):
        for kind in ('package','outside','dangling','unexpected_name'):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory() as temp:
                base=Path(temp).resolve(); snapshot,files=self.nginx_source_fixture(base); root=base/'guest'
                modules=root/'etc/nginx/modules-enabled'; modules.mkdir(parents=True)
                package=root/'usr/share/nginx/modules-available'; package.mkdir(parents=True)
                source=(base if kind=='outside' else package)/'mod-extra.conf'
                if kind!='dangling': source.write_bytes(b'load_module modules/extra.so;\n')
                link=modules/('custom.conf' if kind=='unexpected_name' else '50-mod-extra.conf')
                try: link.symlink_to(os.path.relpath(source,modules))
                except OSError: self.skipTest('symlinks unavailable')
                if kind=='package':
                    guest.restore_nginx_include_closure(snapshot,root)
                    self.assertFalse(link.is_symlink())
                    self.assertTrue(source.is_file())
                    for name,content in files.items():
                        self.assertEqual((root/name.lstrip('/')).read_bytes(),content)
                    guest.restore_nginx_include_closure(snapshot,root)
                else:
                    with self.assertRaises(RuntimeError): guest.restore_nginx_include_closure(snapshot,root)
                    self.assertTrue(link.is_symlink())
                    self.assertFalse((root/'etc/nginx/nginx.conf').exists())

    def test_oci_content_chain_is_parsed_as_digest_verified_json(self):
        config = b'{"architecture":"amd64","os":"linux"}'
        config_id = 'sha256:'+hashlib.sha256(config).hexdigest()
        manifest = json.dumps({'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json','config':{'digest':config_id}}).encode()
        manifest_id = 'sha256:'+hashlib.sha256(manifest).hexdigest()
        index = json.dumps({'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':[{'digest':manifest_id,'platform':{'os':'linux','architecture':'amd64'}}]}).encode()
        image = 'sha256:'+hashlib.sha256(index).hexdigest()
        content = {image:index,manifest_id:manifest,config_id:config}
        def output(argv,*args):
            self.assertEqual(argv[:7],['ctr','--address','/run/containerd/containerd.sock','--namespace','moby','content','get'])
            return content[argv[-1]]
        with mock.patch.object(guest,'command',side_effect=output) as command:
            guest.verify_oci_content(image,Path('/raw'),{})
        self.assertEqual(command.call_count,3)
        for corrupt in (image,manifest_id,config_id):
            with self.subTest(corrupt=corrupt),mock.patch.object(guest,'command',side_effect=lambda argv,*args: b'wrong content' if argv[-1]==corrupt else content[argv[-1]]),self.assertRaisesRegex(RuntimeError,'digest differs'):
                guest.verify_oci_content(image,Path('/raw'),{})

    def test_containerd_socket_and_docker_unit_are_bound(self):
        info = SimpleNamespace(st_mode=stat.S_IFSOCK|0o660,st_uid=0)
        with mock.patch.object(Path,'lstat',return_value=info),mock.patch.object(Path,'is_symlink',return_value=False),mock.patch.object(guest,'command',return_value=b'ExecStart=/usr/bin/dockerd --containerd=/run/containerd/containerd.sock'):
            guest.verify_containerd_runtime(Path('/raw'),{})
        for mode,uid,link,unit in ((stat.S_IFREG|0o660,0,False,b'--containerd=/run/containerd/containerd.sock'),(stat.S_IFSOCK|0o660,1,False,b''),(stat.S_IFSOCK|0o660,0,True,b''),(stat.S_IFSOCK|0o666,0,False,b''),(stat.S_IFSOCK|0o660,0,False,b'--containerd=/run/docker/containerd/containerd.sock')):
            with self.subTest(mode=mode,uid=uid,link=link),mock.patch.object(Path,'lstat',return_value=SimpleNamespace(st_mode=mode,st_uid=uid)),mock.patch.object(Path,'is_symlink',return_value=link),mock.patch.object(guest,'command',return_value=unit),self.assertRaises(RuntimeError):
                guest.verify_containerd_runtime(Path('/raw'),{})


    def test_guest_docker_runtime_disables_nested_runc_keyring_creation(self):
        self.assertEqual(
            guest.DAEMON_CONFIG['runtimes'][guest.OFFLINE_RUNTIME_NAME],
            {'runtimeType': 'io.containerd.runc.v2', 'options': {'NoNewKeyring': True}},
        )
        self.assertEqual(guest.DAEMON_CONFIG['default-runtime'], guest.OFFLINE_RUNTIME_NAME)
        guest.validate_daemon_runtime_config()

    def test_reserved_builtin_runc_runtime_is_rejected(self):
        original = guest.OFFLINE_RUNTIME_NAME
        try:
            guest.OFFLINE_RUNTIME_NAME = 'runc'
            with self.assertRaisesRegex(RuntimeError, 'reserved'):
                guest.validate_daemon_runtime_config()
        finally:
            guest.OFFLINE_RUNTIME_NAME = original


if __name__=='__main__': unittest.main()
