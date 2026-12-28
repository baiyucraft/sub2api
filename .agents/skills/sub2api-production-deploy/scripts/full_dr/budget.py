"""Construct the paired Full DR capacity preview from pinned measurements."""

import json
import os
import runpy
import time

from binding import canonical, digest, document, hex_digest, original, require, run_paths, save, verify_frozen, verify_run


def budget(run, args):
    obs, work = run_paths(run)
    manifest = verify_run(run, args.source_manifest_sha256)
    intent = verify_frozen(run, manifest, args.source_manifest_sha256, args.intent_sha256)
    target, profile = manifest['target_commit'], manifest['profile']
    workload = document(original(obs / 'production-workload-observation.json', args.workload_sha256))
    vm = document(original(obs / 'vm-capacity-observation.json', args.vm_sha256))
    reader = runpy.run_path(str(run / 'run.py'))
    locks = runpy.run_path(str(run / 'hold-locks.py'))
    policy = locks['CAPACITY']
    frozen = document(original(run / 'phase-sources.json', args.phase_sha256))
    review = document(original(work / 'review-material.json', args.review_material_sha256))
    require(review == reader['review_material'](intent)
            and frozen['source_manifest_sha256'] == args.source_manifest_sha256, 'frozen_material_changed')
    layout=reader['read'](reader['ARCHIVE_LAYOUT'])
    export=reader['read'](reader['EXPORT_LENGTHS'])
    native_payload=runpy.run_path(str(run/'capture-current-source.py'))['readonly_workload_payload']()
    require(workload['probe_sha256']==digest(native_payload) and workload['intent_sha256']==args.intent_sha256
            and workload['phase_source_pins_sha256']==args.phase_sha256
            and workload['source_manifest_sha256']==args.source_manifest_sha256
            and workload['archive_layout_sha256']==reader['sha'](reader['ARCHIVE_LAYOUT'])
            and workload['export_lengths_sha256']==reader['sha'](reader['EXPORT_LENGTHS'])
            and workload['target_commit']==vm['target_commit']==target
            and workload['source_release_id']==vm['source_release_id']==layout['source_release_id']
            and workload['production_identity']==layout['identity']==export['identity']
            and workload['capacity_boot_sha256']==layout['boot_sha256']
            and int(workload['storage_filesystems'])==1
            and vm['probe_sha256']==digest(locks['vm_sample_script']().encode()),'workload_or_vm_pin_changed')
    times=(int(workload['capacity_observed_at']),vm['observed_at'],layout['observed_at'],export['observed_at'])
    require(all(0<=int(time.time())-stamp<=7200 for stamp in times)
            and times[0]>=times[2],'fresh_budget_observations_required')
    require((vm['boot_id'],vm['vm_device'],vm['vm_block_bytes'])==(args.vm_boot,args.vm_device,args.vm_block),
            'expected_vm_boot_device_block_required')
    require(hex_digest(vm['vm_seed_sha256']), 'invalid_vm_seed_digest')
    require(all(type(vm[key]) is int and vm[key]>0 for key in ('vm_free_bytes','vm_free_inodes','vm_seed_bytes',
            'vm_seed_inodes','vm_pg_bytes','vm_image_bytes')),'invalid_vm_sizing')
    require(policy['production_peaks_match'](workload,export,layout,reader['sha'](reader['ARCHIVE_LAYOUT'])),
            'production_workload_derived_fields_changed')
    admission=policy['growth_admission'](workload,export,layout,reader['sha'](reader['ARCHIVE_LAYOUT']))
    conservative=locks['capacity_components'](workload,'before_capture',0,dict(vm,guest_storage_policy=None),preview_admission=admission)
    compact=locks['capacity_components'](workload,'before_capture',0,dict(vm,guest_storage_policy=reader['GUEST_STORAGE_POLICY']),
                                         preview_admission=admission)
    required=conservative['vm_required_bytes']
    fixture=os.path.lexists(work/'offline-only.json')
    block=int(workload['production_block_bytes'])
    production_plan=policy['production_export_plan'](export,block)
    local=policy['local_storage'](run)
    local_need=policy['controller_capture_need'](export,admission,block,local['allocation_unit'])
    source={'schema':1,'source_mode':'fresh_production_capture','phase':'before_capture',
            'status':'offline_fixture_only' if fixture else 'pending_independent_preview_review',
            'offline_fixture':fixture,'target_commit':target,'profile':profile,
            'deployment_mode':'downtime','recovery_gate_mode':'auto','classified_mode':'full',
            'drill_id':intent['drill_id'],'capture_release_id':intent['source_release_id'],
            'source_release_id':workload['source_release_id'],'intent_sha256':args.intent_sha256,
            'phase_source_pins_sha256':args.phase_sha256,'source_manifest_sha256':args.source_manifest_sha256,
            'review_material_sha256':args.review_material_sha256,'workload_sha256':args.workload_sha256,
            'vm_observation_sha256':args.vm_sha256,'vm_boot':vm['boot_id'],'device':vm['vm_device'],
            'vm_block':vm['vm_block_bytes'],'required_bytes':required,'vm_available_bytes':vm['vm_free_bytes'],
            'vm_required_inodes':conservative['vm_required_inodes'],'vm_available_inodes':vm['vm_free_inodes'],
            'vm_conservative':conservative,'vm_compact_requires_independent_approval':compact,
            'production_streams':production_plan,'production_reserve_bytes':policy['PRODUCTION_FIXED_BYTES'],
            'production_peaks_fit':workload['capacity_ready']=='true',
            'config_accounting':json.loads(workload['config_sizing'])['bound'],
            'growth_admission':admission,'local_filesystem':local,
            'sftp_contract':policy['SFTP_CONTRACT'],
            'production_observed_capture_peak_bytes':int(workload['capture_peak_bytes']),
            'production_observed_export_peak_bytes':int(workload['export_peak_bytes']),
            'production_capture_peak_bytes':admission['capture_peak_bytes'],
            'production_export_peak_bytes':admission['export_peak_bytes'],
            'production_required_bytes':policy['PRODUCTION_FIXED_BYTES']+
                max(admission['capture_peak_bytes'],admission['export_peak_bytes']),
            'production_free_bytes':int(workload['capacity_available_min_bytes']),
            'production_required_inodes':admission['required_inodes'],
            'production_available_inodes':int(workload['capacity_available_min_inodes']),
            'offsite_reserve_bytes':policy['OFFSITE_FIXED_BYTES'],'offsite_actual_recheck_required':True,
            'local_required_bytes':local_need,'local_available_bytes':local['available_bytes'],
            'local_allocation_unit':local['allocation_unit'],'observations_expire_at':min(times)+7200,
            'credited_reclaim_bytes':0,'actual_capture_started':False}
    raw=canonical(source)
    pair={key:source[key] for key in ('schema','source_mode','phase','target_commit','source_release_id','offline_fixture',
                                     'device','vm_boot','required_bytes','source_manifest_sha256')}
    pair['capacity_source_sha256']=digest(raw)
    require(not any(os.path.lexists(work/name) for name in ('capacity-source.json','budget.json')),'budget_already_attempted')
    save(work/'capacity-source.json',raw)
    save(work/'budget.json',canonical(pair))
    print(canonical(pair).decode())
