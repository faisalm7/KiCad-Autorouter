"""Offline routing CLI; outputs separate review candidates only."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from . import config as c
from .pipeline import Rejected, route, sha, check_result


def preference_arguments(parser):
    parser.add_argument('--settings',help='Explicit persistent JSON preset; never loaded globally')
    parser.add_argument('--seconds',type=float,default=None)
    scope=parser.add_mutually_exclusive_group()
    scope.add_argument('--keep-existing',action='store_true',default=None,help='Protect every existing route')
    scope.add_argument('--scope',choices=['whole','partial','selected'],default=None)
    parser.add_argument('--nets',nargs='+',default=None,help='Exact native net names; requires selected scope and completion-only profile')
    parser.add_argument('--adapter',choices=['none','graphics','planes','both'],default=None)
    parser.add_argument('--profile',choices=['standard','tuned','completion-only'],default=None)
    parser.add_argument('--guidance',choices=['native','board-floors-v1','placement-clearance-v1'],default=None)
    parser.add_argument('--scoring-preference',choices=['via_default','via_low','via_high'],default=None)
    parser.add_argument('--layers',nargs='+',choices=['source_all','F.Cu','B.Cu'],default=None,
                        help='Allowed NEW routing copper; explicit lists require native completion-only on qualified two-layer boards')


def explicit_preferences(args):
    result={key:getattr(args,key) for key in ('seconds','adapter','profile','guidance','scoring_preference') if getattr(args,key) is not None}
    if args.keep_existing or args.scope=='partial':result['scope']='partial_completion'
    elif args.scope=='whole':result['scope']='whole_board_unlocked_routing'
    elif args.scope=='selected':result['scope']='selected_nets'
    if args.nets is not None:result['nets']=args.nets
    if args.layers is not None:result['layers']='source_all' if args.layers==['source_all'] else args.layers
    return result


def preview(board,settings=None,overrides=None,*,purpose='route',placement_origin=None,gap_inspection_output=None):
    """Check static support, with an optional verified Finish gaps proposal."""
    from . import preferences as pref, pipeline as p, sexpr as sx, placement_clearance as pc, finish_gaps
    from .handoff import real_path
    captured=pref.load(settings) if settings is not None else None
    effective=pref.resolve(captured,overrides)
    p.require_native_scope(purpose=purpose,scope=effective['scope'],guidance=effective['guidance'],
        layers=effective['layers'],profile=effective['profile'],adapter=effective['adapter'],scoring=effective['scoring_preference'])
    finish = purpose == 'route' and finish_gaps.enabled(effective['scope'], effective['guidance'])
    if finish and effective['profile'] != 'standard':
        raise p.Rejected('Finish gaps uses protected completion. Choose the Standard setting for this workflow.')
    if gap_inspection_output is not None and not finish:
        raise p.Rejected('A verified missing-connection inspection is for Finish gaps on KiCad 10.0.7.')
    source=real_path(board);before=pc.inventory(source.parent)
    origin=None
    if placement_origin is not None:
        from . import placement
        origin=placement.bind_routing(placement_origin,source,effective,method=purpose)
    if purpose not in {'route','improve'}:raise p.Rejected('unknown preview purpose')
    tuned_low=purpose=='route' and p.native7_tuned_low_request(effective['profile'],effective['scoring_preference'])
    if tuned_low:p.native7_tuned_low_source_record(source,effective['scope'])
    class_context=('native-route-flat-classes-v1' if not tuned_low and purpose=='route' and effective['guidance']=='native'
        and effective['scope'] in {'whole_board_unlocked_routing','partial_completion'} and effective['layers']=='source_all' else None)
    tie_selection = p.fixed_tie_selection(effective) if purpose == 'route' else None
    original=p.preflight(source,task_scope=(effective['scope'],effective['guidance'],effective['layers']),
                         class_context=class_context,fixed_tie_nets=tie_selection)
    from . import fixed_net_tie
    tie = fixed_net_tie.describe(original) if tie_selection is not None else None
    pending_classes=p.check_schematic_class_support(source,class_context=class_context)
    if purpose=='route' and c.NATIVE_VERSION=='10.0.7' and effective['scope']=='selected_nets':
        p.check_native7_selected_source(source,effective['nets'])
    if purpose=='improve' and c.NATIVE_VERSION=='10.0.7':
        from .strategy import native7_single_scope
        native7_single_scope(source,effective)
    if effective['guidance']!='native':
        from . import board_floor as g
        if p.netclass_policy(source) is not None:raise p.Rejected('unsupported: floor policy requires one Default class')
        g.qualify_scope(json.loads(source.with_suffix('.kicad_pro').read_text()),g.task_from_source(original))
        if effective['guidance']=='placement-clearance-v1':pc.narrow_source(original)
    protected=[item for item in p.routes(original) if effective['scope']=='partial_completion' or p.locked(item)]
    if effective['scope']=='selected_nets':
        from . import routing_scope as rs
        protected=rs.protected_routes(original,effective['nets'])
    copper=[sx.unquote(row[1]) for row in sx.one(original,'layers',[])[1:] if isinstance(row,list) and len(row)>2 and sx.unquote(row[1]).endswith('.Cu')]
    layer_preview=None
    if effective['layers']!='source_all':
        from . import layer_policy as lp
        lp._source_layers(original)
        lp._route_map(original)
        layer_preview={'allowed_new_route_layers':effective['layers'],
            'protected_items_outside_allowed_layers':sum(not set(lp._route_layers(item))<=set(effective['layers']) for item in protected),
            'description':'Exact original protected copper is preserved, including layers outside the requested new-route list. New through vias require both copper layers.'}
    gaps = {}
    if finish:
        gaps['finish_gaps_needs_inspection'] = gap_inspection_output is None
        if gap_inspection_output is not None:
            from . import project_inspection
            inspected = project_inspection.inspect(source, gap_inspection_output)
            if inspected['status'] != 'inspection_ready' or inspected['source_hashes'] != before:
                raise p.Rejected(inspected.get('reason', 'Finish gaps saved source inspection changed.'))
            gaps.update(gap_plan=finish_gaps.plan(original, before, inspected['native'], layers=effective['layers']),
                        native=inspected['native'])
    pref.check_fresh(captured)
    if origin is not None and placement.bind_routing(placement_origin,source,effective,method=purpose)!=origin:
        raise p.Rejected('placement origin changed during preview')
    if pc.inventory(source.parent)!=before:raise p.Rejected('source changed during preview')
    return {'status':'preview','static_preflight_passed':True,'native_validation_performed':False,
            'source':str(source),'source_sha256':before[source.name],'effective_preferences':effective,
            'copper_layers':copper,'existing_route_items':len(p.routes(original)),
            'protected_route_items':len(protected),'rerouted_route_items':len(p.routes(original))-len(protected),
            'layer_restriction':layer_preview,
            'schematic_class_check':pending_classes,
            **gaps,
            **({'fixed_net_tie':tie} if tie is not None else {}),
            'scope_description':{'partial_completion':'Complete remaining connections while preserving every existing route',
                'selected_nets':'Reroute only selected unlocked nets; preserve all other original copper. Full native DRC remains mandatory.',
                'whole_board_unlocked_routing':'Reroute unlocked copper while preserving locked routes'}[effective['scope']],
            'next_step':('Review the verified missing connections before routing.' if finish else
                         'Run route with these settings to create a separate candidate. Acceptance still requires original-design checks and native KiCad refill/DRC.')}

def doctor():
    checks={}
    from .pipeline import tool_manifest
    try:checks['runtime_provenance']={'verified':True,'identity':tool_manifest()['source_provenance']}
    except Exception as exc:checks['runtime_provenance']={'verified':False,'error':str(exc)}
    for name,path in [('kicad_cli',c.CLI),('kicad_python',c.PYTHON),('java',c.JAVA),('engine',c.JAR)]:
        checks[name]={'path':str(path),'present':path.is_file()}
        if path.is_file(): checks[name]['sha256']=sha(path)
    version_checks=[('kicad_version',[str(c.CLI),'version']),('pcbnew_version',[str(c.PYTHON),'-c','import pcbnew; print(pcbnew.GetBuildVersion())']),('java_version',[str(c.JAVA),'-version'])]
    for name,argv in version_checks if checks['runtime_provenance']['verified'] is True else []:
        try:
            r=subprocess.run(argv,capture_output=True,text=True,timeout=15)
            checks[name]={'exit':r.returncode,'output':(r.stdout+r.stderr).strip()}
        except Exception as e: checks[name]={'error':str(e)}
    probes_ready=all(checks.get(name,{}).get('exit')==0 and 'error' not in checks[name]
                     for name in ('kicad_version','pcbnew_version','java_version'))
    java_ready=re.search(r'(?m)^(?:openjdk|java) version "[0-9][^"\n]*"',
                         checks.get('java_version',{}).get('output','')) is not None
    ok=checks['runtime_provenance']['verified'] is True and all(checks[k]['present'] for k in ['kicad_cli','kicad_python','java','engine']) and probes_ready and java_ready and checks.get('kicad_version',{}).get('output')==c.NATIVE_VERSION and checks.get('pcbnew_version',{}).get('output')==c.NATIVE_VERSION and checks['engine'].get('sha256')==c.JAR_SHA256 and platform.system()=='Darwin' and shutil.which('sandbox-exec') is not None
    return {'ready':ok,'platform':platform.platform(),'workspace':str(c.ROOT),'checks':checks,'qualified_scope':'experimental CLI; no GUI or comparative improvement claim','setup_network_required':True,'route_network_required':False}

def main():
    p=argparse.ArgumentParser(prog='python -m autorouter')
    sub=p.add_subparsers(dest='command',required=True)
    sub.add_parser('doctor')
    inspect_cmd=sub.add_parser('inspect-project',help='Inspect a saved project with actual Native refill/DRC on a copy; never routing acceptance')
    inspect_cmd.add_argument('board');inspect_cmd.add_argument('--output',required=True)
    inspect_cmd.add_argument('--seconds',type=float,default=60)
    inspect_cmd.add_argument('--placement-context',action='store_true',help='Capture source-bound Native silk/mask geometry for selected placement')
    inspect_cmd.add_argument('--three-pad-placement',action='store_true',help='Use the explicit single three-pad scope with --placement-context')
    inspect_check=sub.add_parser('inspect-project-check',help='Recheck retained inspection/source evidence')
    inspect_check.add_argument('receipt')
    schematic=sub.add_parser('inspect-schematic',help='Show saved schematic links and PCB pad assignments')
    schematic.add_argument('project')
    proposal=sub.add_parser('propose-route',help='Validate visible routing intent; never execute or approve it')
    proposal.add_argument('board');proposal.add_argument('--inspection',help='Optional current Native inspection receipt')
    intent=proposal.add_mutually_exclusive_group(required=True)
    intent.add_argument('--intent',help='Explicit bounded JSON routing request')
    intent.add_argument('--request-file',help='Plain text request for an explicitly configured local model')
    proposal.add_argument('--model-config',help='Explicit local-compatible model configuration; no implicit credentials or remote service')
    sub.add_parser('design-tool-schema',help='Print the narrow proposal schema; no execution or approval tool')
    graphical=sub.add_parser('gui',help='Open the separate-project graphical workflow with KiCad bundled Python')
    graphical.add_argument('--board',default='',help='Exact saved source hint; editors must be closed before routing')
    settings=sub.add_parser('settings-init',help='Create an explicit editable JSON preset without overwriting a file')
    settings.add_argument('--output',required=True)
    settings.add_argument('--purpose',choices=['route','improve'],default='route',help='Starter settings for route or native improve')
    view=sub.add_parser('preview',help='Preview settings, protected routing and static support without changing the board')
    view.add_argument('board');preference_arguments(view)
    view.add_argument('--purpose',choices=['route','improve'],default='route',help='Preview Route or the narrower Improve capability scope')
    view.add_argument('--placement-origin',help='Exact reviewed placement qualification; inherits its protected-copper requirements')
    view.add_argument('--gap-inspection-output',help='New folder for a verified Finish gaps source inspection and proposal')
    review=sub.add_parser('review-copy',help='Create a fresh disposable review within fixed 60-second wall/full-CPU caps');review.add_argument('receipt');review.add_argument('--output',required=True)
    review.add_argument('--render',action='store_true',help='Add native before/after copper plots and a local HTML review')
    choice=sub.add_parser('review-choice',help='Record accept/reject intent within fixed 60-second wall/full-CPU caps; no PCB approval or application')
    choice.add_argument('review');choice.add_argument('--choice',required=True,choices=['accept','reject']);choice.add_argument('--output',required=True)
    choice.add_argument('--expected-review-sha256',help='Require the exact review bytes shown to the user')
    export_cmd=sub.add_parser('review-export',help='Fresh native validation into a new separate project after accept intent; no live apply')
    export_cmd.add_argument('choice');export_cmd.add_argument('--output',required=True);export_cmd.add_argument('--seconds',type=float,default=120)
    export_cmd.add_argument('--expected-choice-sha256',help='Require the exact recorded acceptance bytes captured by the caller')
    export_cmd.add_argument('--warning-review-stdio',action='store_true',help='Allow one explicit JSON acknowledgement of narrowly changed warning details in this live job; original export deadline includes review; default remains strict')
    export_check=sub.add_parser('review-export-check',help='Check stored export/source/report consistency; does not run fresh DRC')
    export_check.add_argument('receipt')
    improve=sub.add_parser('improve');improve.add_argument('board');improve.add_argument('--output',required=True);improve.add_argument('--seconds',type=float,default=None);improve.add_argument('--proposal-policy',choices=['single','feedback'],default=None)
    improve.add_argument('--settings',help='Explicit persistent JSON preset for native improvement')
    improve.add_argument('--scoring-preference',choices=['via_default','via_low','via_high'],default=None,help='Fixed incumbent scoring for native improvement')
    improve.add_argument('--guidance',choices=['native','placement-search-v1'],default='native',help='Explicit experimental planning policy; original rules are still enforced')
    improve.add_argument('--allocation',choices=['standard-85-v1','legacy-tuned'],default=None,help='Placement pruning budget/proposal allocation; defaults to the measured standard85 variant')
    recover=sub.add_parser('recover',help='Experimental whole-board routing with bounded thermal repair');recover.add_argument('board');recover.add_argument('--output',required=True);recover.add_argument('--seconds',type=float,default=120)
    verify=sub.add_parser('check-result');verify.add_argument('receipt')
    r=sub.add_parser('route');r.add_argument('board');r.add_argument('--output',required=True);preference_arguments(r)
    r.add_argument('--placement-origin',help='Exact reviewed placement qualification; retained through review and delivery')
    r.add_argument('--expected-gap-plan',help='Verified Finish gaps proposal identifier to recheck before routing')
    a=p.parse_args()
    if a.command == 'inspect-schematic':
        from . import gui, schematic_context
        try:
            board = gui.saved_project_board(a.project)
            result = schematic_context.capture(board, gui.source_inventory(board))
        except (OSError, ValueError, Rejected) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2))
        return 0
    if a.command in {'inspect-project','inspect-project-check','propose-route','design-tool-schema'}:
        try:
            from . import design_intent as design, project_inspection as inspection
            from . import preferences as pref, placement_clearance as io
            from .handoff import real_path
            if a.command=='design-tool-schema':result=design.tool_schema()
            elif a.command=='inspect-project':
                result=(inspection.inspect(a.board,a.output,a.seconds,placement_context=a.placement_context,three_pad=True)
                        if a.three_pad_placement else inspection.inspect(a.board,a.output,a.seconds,placement_context=True)
                        if a.placement_context else inspection.inspect(a.board,a.output,a.seconds))
                print(json.dumps(result,indent=2));return 0 if result['status']=='inspection_ready' else 2
            elif a.command=='inspect-project-check':result=inspection.check(a.receipt)
            else:
                context=inspection.check(a.inspection) if a.inspection else design.inspect_project(a.board)
                if context['source']!=str(real_path(a.board)):raise ValueError('Inspection belongs to another saved project.')
                if a.intent:
                    if a.model_config:raise ValueError('Explicit structured intent does not use a model.')
                    request=pref._parse(io.read_bytes(real_path(a.intent),16384),16384)
                    result={'proposal':design.validate_route_proposal(context.get('static',context),request),
                            'metrics':{'model_requests':0,'model_cost_usd':0,'origin':'explicit structured controls'}}
                else:
                    if not a.model_config:raise ValueError('No application model endpoint is configured. Ordinary controls remain available.')
                    from .model_intent import propose
                    config=pref._parse(io.read_bytes(real_path(a.model_config),16384),16384)
                    text=io.read_bytes(real_path(a.request_file),8192).decode('utf-8')
                    result=propose(context,text,config)
            print(json.dumps(result,indent=2));return 0
        except (Exception,KeyboardInterrupt) as exc:
            print(json.dumps({'status':'rejected','reason':str(exc),'accepted':False}));return 2
    if a.command=='gui':
        from .gui import launch_gui
        child=launch_gui(a.board)
        print(json.dumps({'gui_pid':child.pid,'workflow':'separate-project','live_application':False}))
        return 0
    if a.command=='doctor':
        result=doctor();print(json.dumps(result,indent=2));return 0 if result['ready'] else 2
    if a.command in {'settings-init','preview'}:
        try:
            if a.command=='preview':result=preview(a.board,a.settings,explicit_preferences(a),purpose=a.purpose,placement_origin=a.placement_origin,
                **({'gap_inspection_output':a.gap_inspection_output} if a.gap_inspection_output is not None else {}))
            else:
                from . import preferences as pref
                from .handoff import real_path
                target=real_path(a.output,existing=False)
                starter=dict(pref.DEFAULTS)
                if a.purpose=='improve':starter.update(adapter='both',profile='tuned')
                with os.fdopen(os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as stream:
                    json.dump(pref.validate(starter),stream,indent=2);stream.write('\n')
                result={'created':str(target),'usage':'Pass this file explicitly with --settings; command-line options override only their named settings.'}
            print(json.dumps(result,indent=2));return 0
        except Exception as exc:print(json.dumps({'status':'rejected','reason':str(exc)}));return 2
    if a.command=='review-copy':
        from .handoff import review_copy
        try: print(json.dumps(review_copy(a.receipt,a.output,render=a.render),indent=2));return 0
        except Exception as exc: print(json.dumps({'status':'rejected','reason':str(exc)}));return 2
    if a.command=='review-choice':
        from .handoff import review_choice
        try: print(json.dumps(review_choice(a.review,a.output,a.choice,expected_review_sha256=a.expected_review_sha256),indent=2));return 0
        except Exception as exc: print(json.dumps({'status':'rejected','reason':str(exc)}));return 2
    if a.command=='check-result':
        try: print(json.dumps(check_result(a.receipt),indent=2));return 0
        except Exception as exc: print(json.dumps({'current':False,'reason':str(exc)}));return 2
    if a.command=='review-export':
        from .review_export import export,stdio_warning_review
        try:
            options={'warning_review':stdio_warning_review} if a.warning_review_stdio else {}
            if a.expected_choice_sha256 is not None:options['expected_choice_sha256']=a.expected_choice_sha256
            result=export(a.choice,a.output,a.seconds,**options)
            print(json.dumps({key:result.get(key) for key in ('status','export_accepted','project_file','candidate_sha256','native_report_sha256','wall_seconds','total_cpu_seconds')},indent=2))
            return 0 if result['export_accepted'] else 2
        except Exception as exc:print(json.dumps({'status':'rejected','reason':str(exc)}));return 2
    if a.command=='review-export-check':
        from .review_export import check_export
        try:print(json.dumps(check_export(a.receipt),indent=2));return 0
        except Exception as exc:print(json.dumps({'current':False,'reason':str(exc)}));return 2
    try:
        if a.command=='improve':
            if a.guidance=='placement-search-v1':
                if a.settings is not None or a.scoring_preference is not None:raise ValueError('--settings and --scoring-preference require native improvement guidance')
                if a.proposal_policy not in (None,'feedback'):raise ValueError('placement pruning requires its declared feedback proposal policy')
                from .placement_strategy import prune,STANDARD_ALLOCATION
                result=prune(a.board,a.output,120 if a.seconds is None else a.seconds,allocation=a.allocation or STANDARD_ALLOCATION)
            else:
                if a.allocation is not None:raise ValueError('--allocation requires placement-search-v1 guidance')
                from .strategy import prune
                if a.settings is not None or a.scoring_preference is not None:
                    overrides={key:getattr(a,key) for key in ('seconds','scoring_preference') if getattr(a,key) is not None}
                    result=prune(a.board,a.output,proposal_policy=a.proposal_policy or 'single',settings_path=a.settings,preference_overrides=overrides)
                else:result=prune(a.board,a.output,120 if a.seconds is None else a.seconds,proposal_policy=a.proposal_policy or 'single')
        elif a.command=='recover':
            from .recovery import recover
            result=recover(a.board,a.output,a.seconds)
        else: result=route(a.board,a.output,settings_path=a.settings,preference_overrides=explicit_preferences(a),placement_origin=a.placement_origin,
            **({'expected_gap_plan':a.expected_gap_plan} if a.expected_gap_plan is not None else {}))
    except Exception as exc:
        print(json.dumps({'accepted':False,'error':str(exc)}));return 2
    print(json.dumps({k:v for k,v in result.items() if k in ('status','accepted','reason','candidate','wall_seconds','total_cpu_seconds','metrics')},indent=2))
    return 0 if result['accepted'] else 2
if __name__=='__main__': sys.exit(main())
