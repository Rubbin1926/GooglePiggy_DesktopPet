"""Linux regression tests: real bridge processes, Qt interactions and rollback."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PIL import Image
from codex_bridge import atomic_json
from codex_observer import CodexObserver
from family_store import FamilyStore
from linux.dock import DockSettings
from linux.geometry import Screen, fit_delta, tail_rects, tail_safe_screen, touched_edge, translate
from linux.hook import handle, heartbeat_fresh, permission_summary
from linux.integration import merge_hooks, install, uninstall
from linux.paths import utc_now
from linux.update import API, MANIFEST, WEB, Release, UpdateCheck, check_releases, digest, extract_package, parse_releases, validate_tree
from linux.update_helper import install_transaction
from linux.x11 import alpha_rectangles

ROOT = Path(__file__).resolve().parents[1]


def wait_for(predicate, timeout=3):
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.01)
    raise AssertionError('Timed out waiting for bridge state')


def package(root, number='0.5.9', contents=b'new app'):
    root.mkdir()
    executable = root/'googlepiggy'
    executable.write_bytes(contents)
    executable.chmod(0o755)
    atomic_json(root/MANIFEST, {'schema': 1, 'platform': 'linux-x86_64', 'version': number,
                              'files': {'googlepiggy': digest(executable)}})
    return root


def approval_context(root, reviewer='user', turn='t', policy='on-request'):
    path = root/'approval-context.jsonl'
    path.write_text(json.dumps({'type':'turn_context','payload':{
        'turn_id':turn,'approvals_reviewer':reviewer,'approval_policy':policy}})+'\n')
    return str(path)


class IntegrationTests(unittest.TestCase):
    def test_empty_xdg_variables_keep_standard_user_directories(self):
        from linux.paths import state_dir, config_dir, data_dir
        with patch.dict(os.environ, {'XDG_STATE_HOME': '', 'XDG_CONFIG_HOME': '', 'XDG_DATA_HOME': '', 'GOOGLEPIGGY_STATE_DIR': ''}):
            self.assertEqual(state_dir(), Path.home()/'.local/state/googlepiggy')
            self.assertEqual(config_dir(), Path.home()/'.config')
            self.assertEqual(data_dir(), Path.home()/'.local/share')

    def test_registration_preserves_other_handlers_and_unknown_events(self):
        existing = {'description': 'user config', 'hooks': {'Stop': [{'matcher': '*', 'hooks': [
                    {'type': 'command', 'command': 'other-tool'},
                    {'type': 'command', 'command': 'old --hook', 'statusMessage': 'GooglePiggy Linux'}]}],
                    'CustomEvent': [{'hooks': [{'type': 'command', 'command': 'custom'}]}]}}
        merged = merge_hooks(existing, 'new --hook')
        self.assertEqual(merged['hooks']['Stop'][0]['hooks'], [{'type': 'command', 'command': 'other-tool'}])
        self.assertEqual(merged['hooks']['CustomEvent'], existing['hooks']['CustomEvent'])
        self.assertEqual(merged, merge_hooks(merged, 'new --hook'))
        removed = merge_hooks(merged)
        self.assertEqual(removed['hooks']['Stop'][0]['hooks'], [{'type': 'command', 'command': 'other-tool'}])
        self.assertEqual(len(removed['hooks']), 2)

    def test_invalid_config_is_not_replaced(self):
        for value in [[], {'hooks': []}, {'hooks': {'Stop': {}}}]:
            with self.assertRaises(ValueError):
                merge_hooks(value, 'new --hook')

    def test_install_uninstall_with_existing_hooks_and_unicode_path(self):
        from linux.paths import resource_root
        with tempfile.TemporaryDirectory(prefix='pig-中文-') as tmp:
            root = Path(tmp)
            env = {'CODEX_HOME': str(root/'codex'), 'GOOGLEPIGGY_STATE_DIR': str(root/'state'),
                   'XDG_CONFIG_HOME': str(root/'config'), 'XDG_DATA_HOME': str(root/'data')}
            with patch.dict(os.environ, env):
                hookfile = root/'codex/hooks.json'
                original = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'keep me'}]}]}}
                atomic_json(hookfile, original)
                install()
                first = json.loads(hookfile.read_text())
                install()
                self.assertEqual(first, json.loads(hookfile.read_text()))
                self.assertTrue(list((root/'state/hook-backups').glob('*.json')))
                self.assertTrue((root/'config/autostart/googlepiggy-linux.desktop').is_file())
                launcher = root/'data/applications/googlepiggy-linux.desktop'
                subprocess.run(['desktop-file-validate', str(launcher)], check=True)
                icon = root/'data/googlepiggy/AppIcon-1024.png'
                self.assertIn(f'Icon={icon}\n', launcher.read_text())
                self.assertEqual(icon.read_bytes(), (resource_root()/'AppIcon-1024.png').read_bytes())
                uninstall()
                self.assertEqual(original, json.loads(hookfile.read_text()))
                self.assertFalse(launcher.exists())
                self.assertFalse(icon.exists())
                self.assertTrue((root/'state').is_dir())

    def test_repairs_legacy_desktop_icons(self):
        from linux.integration import repair_registered_icons
        from linux.paths import app_root, resource_root
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {'XDG_DATA_HOME': str(root/'data'), 'XDG_CONFIG_HOME': str(root/'config')}):
                launcher = root/'data/applications/googlepiggy-linux.desktop'
                autostart = root/'config/autostart/googlepiggy-linux.desktop'
                old = app_root()/'_internal/assets/macos-resources/AppIcon-1024.png'
                icon = root/'data/googlepiggy/AppIcon-1024.png'
                original = (f'[Desktop Entry]\r\nType=Application\r\nName=Custom pig\r\n'
                            f'Exec=/usr/bin/true\r\nIcon={old}\r\nX-GooglePiggy-Linux=true\r\n').encode()
                startup = original + b'X-GNOME-Autostart-enabled=false\r\n'
                for entry, contents in ((launcher, original), (autostart, startup)):
                    entry.parent.mkdir(parents=True)
                    entry.write_bytes(contents)
                repair_registered_icons()
                self.assertEqual(launcher.read_bytes(), original.replace(str(old).encode(), str(icon).encode()))
                self.assertEqual(autostart.read_bytes(), startup.replace(str(old).encode(), str(icon).encode()))
                self.assertEqual(icon.read_bytes(), (resource_root()/'AppIcon-1024.png').read_bytes())
                icon.unlink()
                repair_registered_icons()
                self.assertTrue(icon.is_file())


class HookTests(unittest.TestCase):
    def test_auto_review_delegates_without_pet_prompt_in_both_modes(self):
        from codex_bridge import actor_path
        for mode in ('pet','codex'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                atomic_json(root/'settings.json',{'approvalMode':mode})
                atomic_json(root/'pig-heartbeat.json',{'pid':os.getpid(),'updated_at':utc_now()})
                handle({'hook_event_name':'PreToolUse','session_id':'A','turn_id':'t'},root)
                before=actor_path(root,'A').read_bytes()
                payload={'hook_event_name':'PermissionRequest','session_id':'A','turn_id':'t',
                         'transcript_path':approval_context(root,'auto_review'),
                         'tool_name':'Bash','tool_input':{'command':'example'}}
                with patch('linux.hook.time.sleep',side_effect=AssertionError('Codex auto-review must not wait for the pet')):
                    self.assertEqual(handle(payload,root),{})
                self.assertEqual(actor_path(root,'A').read_bytes(),before)
                self.assertFalse(list((root/'permission-requests').glob('*.json')))

    def test_unconfirmed_or_noninteractive_reviewer_uses_codex(self):
        cases=[('missing',None,'t','on-request',None),('unknown','unknown','t','on-request',None),
               ('old-turn','user','old','on-request',None),('never','user','t','never',None),
               ('full-access','user','t','on-request','bypassPermissions'),
               ('no-ask','user','t','on-request','dontAsk')]
        for ui_mode,label,reviewer,turn,policy,mode in [(ui,*case) for ui in ('pet','codex') for case in cases]:
            with self.subTest(case=label,approval_mode=ui_mode), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                atomic_json(root/'settings.json',{'approvalMode':ui_mode})
                atomic_json(root/'pig-heartbeat.json',{'pid':os.getpid(),'updated_at':utc_now()})
                payload={'hook_event_name':'PermissionRequest','session_id':'A','turn_id':'t',
                         'tool_name':'Bash','tool_input':{'command':'example'}}
                if reviewer is not None:payload['transcript_path']=approval_context(root,reviewer,turn,policy)
                if mode:payload['permission_mode']=mode
                with patch('linux.hook.time.sleep',side_effect=AssertionError('Unconfirmed permissions must stay with Codex')):
                    self.assertEqual(handle(payload,root),{})
                self.assertFalse(list((root/'permission-requests').glob('*.json')))

    def test_latest_turn_context_wins_after_large_tool_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            atomic_json(root/'pig-heartbeat.json',{'pid':os.getpid(),'updated_at':utc_now()})
            path=Path(approval_context(root,'user'))
            with path.open('a') as stream:
                stream.write(json.dumps({'type':'turn_context','payload':{
                    'turn_id':'t','approvals_reviewer':'auto_review','approval_policy':'on-request'}})+'\n')
                stream.write(json.dumps({'type':'response_item','payload':{'output':'x'*300000}})+'\n')
            payload={'hook_event_name':'PermissionRequest','session_id':'A','turn_id':'t',
                     'transcript_path':str(path),'tool_name':'Bash','tool_input':{'command':'example'}}
            with patch('linux.hook.time.sleep',side_effect=AssertionError('Newest reviewer must take precedence')):
                self.assertEqual(handle(payload,root),{})
            self.assertFalse(list((root/'permission-requests').glob('*.json')))

    def test_completed_or_replaced_turn_does_not_publish_permission(self):
        from codex_bridge import actor_path
        for event,turn in [('Stop','t'),('SessionEnd','t'),('Interrupt','t'),('UserPromptSubmit','new')]:
            with self.subTest(event=event), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                atomic_json(root/'pig-heartbeat.json', {'pid':os.getpid(),'updated_at':utc_now()})
                handle({'hook_event_name':event,'session_id':'A','turn_id':turn},root)
                before=actor_path(root,'A').read_bytes()
                with patch('linux.hook.time.sleep',side_effect=AssertionError('stale permission must not wait')):
                    result=handle({'hook_event_name':'PermissionRequest','session_id':'A','turn_id':'t',
                                   'transcript_path':approval_context(root),
                                   'tool_name':'Bash','tool_input':{'command':'example'}},root)
                self.assertEqual(result,{})
                self.assertEqual(actor_path(root,'A').read_bytes(),before)
                self.assertFalse(list((root/'permission-requests').glob('*.request.json')))

    def test_native_approval_returns_without_waiting_and_keeps_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            atomic_json(root/'settings.json', {'approvalMode': 'codex'})
            atomic_json(root/'pig-heartbeat.json', {'pid': os.getpid(), 'updated_at': utc_now()})
            payload = {'hook_event_name': 'PermissionRequest', 'session_id': 'A', 'turn_id': 't',
                       'transcript_path': approval_context(root),
                       'tool_name': 'Bash', 'tool_input': {'command': 'example'}}
            with patch('linux.hook.time.sleep', side_effect=AssertionError('native approval must not wait')):
                self.assertEqual(handle(payload, root), {})
            requests = list((root/'permission-requests').glob('*.request.json'))
            self.assertEqual(len(requests), 1)
            self.assertEqual(json.loads(requests[0].read_text())['approval_mode'], 'codex')
            self.assertFalse(list((root/'permission-requests').glob('*.response.json')))

    def test_real_hook_process_does_not_import_qt(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = "import sys,linux_pet;sys.argv=['linux_pet','--hook','--state-dir',sys.argv[1]];linux_pet.main();assert not any(x.startswith('PySide6') for x in sys.modules)"
            result = subprocess.run([sys.executable, '-c', code, tmp], input=json.dumps(
                {'hook_event_name': 'UserPromptSubmit', 'session_id': 'root', 'turn_id': 'turn', 'prompt': '中文任务'}),
                text=True, capture_output=True, cwd=ROOT, timeout=5, check=True)
            self.assertEqual(json.loads(result.stdout), {})
            self.assertEqual(len(list((Path(tmp)/'family-events').glob('*.json'))), 1)

    def test_multitask_child_lifecycle_is_actor_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def event(name, session, agent=''):
                handle({'hook_event_name': name, 'session_id': session, 'agent_id': agent, 'turn_id': 'turn'}, root)
            event('UserPromptSubmit', 'A')
            event('UserPromptSubmit', 'B')
            event('SubagentStart', 'A', 'child')
            event('SubagentStop', 'A', 'child')
            observer = CodexObserver(FamilyStore(), root, home=root, enabled=False)
            observer.poll()
            self.assertTrue(observer.store.nodes['A'].active)
            self.assertTrue(observer.store.nodes['B'].active)
            self.assertFalse(observer.store.nodes['child'].active)
            self.assertEqual(observer.store.nodes['child'].parent, 'A')

    def test_unattached_background_hooks_do_not_appear_in_the_task_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = root/'chat.jsonl'
            transcript.touch()
            def event(name, session, path=None, **fields):
                handle({'hook_event_name': name, 'session_id': session, 'turn_id': 'turn',
                        'transcript_path': path, **fields}, root)
            event('SessionStart', 'chat', str(transcript))
            event('UserPromptSubmit', 'chat', str(transcript), prompt='整理项目文件')
            event('SessionStart', 'background')
            event('UserPromptSubmit', 'background', prompt='后台处理')
            event('PreToolUse', 'background')
            event('SubagentStart', 'background', agent_id='background-child')
            event('SubagentStart', 'chat', agent_id='chat-child')

            store = FamilyStore()
            observer = CodexObserver(store, root, home=root, enabled=False)
            observer.poll()
            self.assertEqual([node.id for node in store.roots(time.time())], ['chat'])
            self.assertEqual(store.nodes['chat'].status, 'thinking')
            self.assertEqual(store.nodes['chat'].title, '整理项目文件')
            self.assertEqual(store.nodes['chat-child'].parent, 'chat')

            event('PreToolUse', 'chat')
            other_transcript = root/'other.jsonl'
            other_transcript.touch()
            event('PreToolUse', 'background', str(other_transcript))
            observer.poll()
            self.assertEqual(store.nodes['chat'].status, 'working')
            self.assertEqual(store.nodes['background'].title, '未命名对话')

    def test_no_live_window_returns_native_permission_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = handle({'hook_event_name': 'PermissionRequest', 'session_id': 'A', 'tool_name': 'Bash', 'tool_input': {'command': 'example'}}, root, .1)
            self.assertEqual(result, {})
            self.assertFalse((root/'permission-requests').exists())

    def test_missing_details_do_not_offer_blanket_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            atomic_json(root/'pig-heartbeat.json', {'pid': os.getpid(), 'updated_at': utc_now()})
            self.assertTrue(heartbeat_fresh(root))
            self.assertEqual(handle({'hook_event_name': 'PermissionRequest', 'session_id': 'A'}, root, .1), {})

    def test_permission_decisions_and_mismatched_response(self):
        cases=[(decision,policy) for policy in ('on-request',{'granular':{'sandbox_approval':True,'rules':True}})
               for decision in ('allow','deny','wrong-id')]
        for decision,policy in cases:
            with self.subTest(decision=decision,policy=policy), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                atomic_json(root/'pig-heartbeat.json', {'pid': os.getpid(), 'updated_at': utc_now()})
                result = []
                thread = threading.Thread(target=lambda: result.append(handle({'hook_event_name': 'PermissionRequest',
                    'session_id': 'A', 'turn_id': 't', 'transcript_path': approval_context(root,policy=policy),
                    'tool_name': 'Bash', 'tool_input': {'command': 'example'}}, root, 2)))
                thread.start()
                request = wait_for(lambda: list((root/'permission-requests').glob('*.request.json')))[0]
                value = json.loads(request.read_text())
                atomic_json(request.with_name(value['request_id']+'.response.json'),
                            {'request_id': 'wrong' if decision == 'wrong-id' else value['request_id'],
                             'decision': 'allow' if decision == 'wrong-id' else decision})
                thread.join(3)
                self.assertFalse(thread.is_alive())
                if decision == 'wrong-id':
                    self.assertEqual(result, [{}])
                else:
                    self.assertEqual(result[0]['hookSpecificOutput']['decision']['behavior'], decision)
                self.assertFalse(list((root/'permission-requests').glob('*.request.json')))

    def test_permission_timeout_cleans_up_without_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            atomic_json(root/'pig-heartbeat.json', {'pid': os.getpid(), 'updated_at': utc_now()})
            result = handle({'hook_event_name': 'PermissionRequest', 'session_id': 'A',
                             'turn_id': 't', 'transcript_path': approval_context(root),
                             'tool_name': 'Bash', 'tool_input': {'command': 'example'}}, root, .01)
            self.assertEqual(result, {})
            self.assertFalse(list((root/'permission-requests').glob('*.request.json')))

    def test_old_permission_response_cannot_approve_or_overwrite_new_turn(self):
        from codex_bridge import actor_path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            atomic_json(root/'pig-heartbeat.json', {'pid': os.getpid(), 'updated_at': utc_now()})
            result = []
            thread = threading.Thread(target=lambda: result.append(handle({'hook_event_name': 'PermissionRequest',
                'session_id': 'A', 'turn_id': 'old-turn', 'transcript_path': approval_context(root,turn='old-turn'),
                'tool_name': 'Bash', 'tool_input': {'command': 'example'}}, root, 2)))
            thread.start()
            request = wait_for(lambda: list((root/'permission-requests').glob('*.request.json')))[0]
            value = json.loads(request.read_text())
            wait_for(lambda: (json.loads(actor_path(root, 'A').read_text()) if actor_path(root, 'A').is_file() else {}).get('event') == 'PermissionRequest')
            handle({'hook_event_name': 'UserPromptSubmit', 'session_id': 'A', 'turn_id': 'new-turn'}, root)
            atomic_json(request.with_name(value['request_id']+'.response.json'), {'request_id': value['request_id'], 'decision': 'allow'})
            thread.join(3)
            self.assertEqual(result, [{}])
            self.assertEqual(json.loads(actor_path(root, 'A').read_text())['turn_id'], 'new-turn')

    def test_permission_summary_redacts_secrets(self):
        summary = permission_summary({'tool_name': 'Bash', 'tool_input': {'command': 'token=secret123 password=xyz'}})
        self.assertNotIn('secret123', summary)
        self.assertNotIn('xyz', summary)
        summary = permission_summary({'tool_name': 'MCP', 'tool_input': {'token': 'json-secret'}})
        self.assertNotIn('json-secret', summary)


class DockSettingsTests(unittest.TestCase):
    def test_read_only_settings_and_packaged_environment(self):
        for edge in ('left','right','top','bottom'):
            output='\n'.join('org.gnome.shell.extensions.dash-to-dock '+key+' '+value for key,value in (
                ('dock-position',"'"+edge.upper()+"'"),('dash-max-icon-size','96'),
                ('multi-monitor','true'),('dock-fixed','false')))
            settings=DockSettings()
            with patch('linux.dock.subprocess.run',return_value=SimpleNamespace(stdout=output,returncode=0)) as run, \
                 patch.object(sys,'frozen',True,create=True), \
                 patch.dict(os.environ,{'LD_LIBRARY_PATH':'/bundled','LD_LIBRARY_PATH_ORIG':'/original'}):
                settings._read()
            self.assertEqual(settings.value,(edge,128,True,False))
            self.assertEqual(run.call_args.args[0][1],'list-recursively')
            self.assertEqual(run.call_args.kwargs['env']['LD_LIBRARY_PATH'],'/original')

    def test_missing_or_unresponsive_settings_fall_back_to_work_area(self):
        for error in (FileNotFoundError(),subprocess.TimeoutExpired('gsettings',1)):
            settings=DockSettings();settings.value=('left',80,False,False)
            with patch('linux.dock.subprocess.run',side_effect=error):settings._read()
            self.assertIsNone(settings.value)
            self.assertFalse(settings.reading)


class GeometryTests(unittest.TestCase):
    def test_screen_seam_is_not_a_hiding_edge(self):
        left = Screen((-1920, 0, 0, 1080), (-1850, 24, 0, 1080))
        right = Screen((0, 0, 1920, 1080), (70, 24, 1920, 1080))
        self.assertIsNone(touched_edge((-152, 400, 0, 570), left, [left, right]))
        self.assertEqual(touched_edge((-1920, 400, -1768, 570), left, [left, right]), 'left')

    def test_visible_content_fits_negative_origin_work_area(self):
        work = (-1850, 24, 0, 1080)
        rect = (-1980, -20, -1650, 300)
        fitted = translate(rect, *fit_delta(rect, work))
        self.assertGreaterEqual(fitted[0], work[0])
        self.assertGreaterEqual(fitted[1], work[1])

    def test_tail_group_stays_clear_of_panel_at_all_scales(self):
        screen = Screen((0, 0, 1920, 1080), (70, 24, 1920, 1080))
        for edge in ('left', 'right', 'top', 'bottom'):
            for scale in (.5, 1, 2):
                rects = tail_rects(edge, screen, (0, 0), 3, scale)
                self.assertEqual(len(rects), 4)
                if edge in ('left', 'right'):
                    self.assertGreaterEqual(min(r[1] for r in rects), screen.work[1])
                    self.assertLessEqual(max(r[3] for r in rects), screen.work[3])
                else:
                    self.assertGreaterEqual(min(r[0] for r in rects), screen.work[0])
                    self.assertLessEqual(max(r[2] for r in rects), screen.work[2])

    def test_tail_targets_fit_all_edges_dock_positions_and_scales(self):
        for width,height in ((1280,720),(1920,1080),(2560,1440)):
            for work in ((120,36,width,height),(0,36,width-120,height),
                         (0,120,width,height),(0,36,width,height-120)):
                screen=Screen((0,0,width,height),work)
                for edge in ('left','right','top','bottom'):
                    for scale in (.5,1,2):
                        with self.subTest(work=work,edge=edge,scale=scale):
                            rects=tail_rects(edge,screen,(width//2,height//2),3,scale)
                            self.assertEqual(len(rects),4)
                            for rect in rects:
                                self.assertGreaterEqual(rect[0],work[0]+8)
                                self.assertGreaterEqual(rect[1],work[1]+8)
                                self.assertLessEqual(rect[2],work[2]-8)
                                self.assertLessEqual(rect[3],work[3]-8)
                                self.assertGreaterEqual(rect[2]-rect[0],48)
                                self.assertGreaterEqual(rect[3]-rect[1],48)

    def test_small_work_area_keeps_a_reachable_parent_tail(self):
        screen=Screen((-320,0,0,240),(-320,40,0,200))
        for edge in ('left','right','top','bottom'):
            rects=tail_rects(edge,screen,(-1,1000),3,2)
            self.assertTrue(rects)
            for rect in rects:
                self.assertGreaterEqual(rect[0],screen.work[0])
                self.assertGreaterEqual(rect[1],screen.work[1])
                self.assertLessEqual(rect[2],screen.work[2])
                self.assertLessEqual(rect[3],screen.work[3])

    def test_overlay_dock_reservation_respects_position_and_monitor(self):
        screen=Screen((0,0,1920,1080),(0,36,1920,1080))
        for edge in ('left','right','top','bottom'):
            safe=tail_safe_screen(screen,(edge,128,False,False))
            expected=list(screen.work)
            index={'left':0,'top':1,'right':2,'bottom':3}[edge]
            expected[index] += 128 if index<2 else -128
            self.assertEqual(safe.work,tuple(expected))
            self.assertEqual(tail_safe_screen(screen,(edge,128,False,True)),screen)
            self.assertEqual(tail_safe_screen(screen,(edge,128,False,False),primary=False),screen)
            self.assertEqual(tail_safe_screen(screen,(edge,128,True,False),primary=False),safe)

    def test_input_rectangles_cover_visible_pixels_without_empty_canvas(self):
        image = Image.new('RGBA', (8, 8))
        image.putpixel((2, 3), (255, 0, 0, 255))
        image.putpixel((3, 3), (255, 0, 0, 128))
        self.assertEqual(alpha_rectangles(image), [[2, 3, 2, 1]])
        self.assertEqual(image.getpixel((3, 3))[3], 128)


class NativeWindowGeometryTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('GOOGLEPIGGY_NATIVE_GEOMETRY') == '1', 'Requires an actual X11 window manager')
    def test_transparent_padding_can_extend_above_work_area(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QWidget
        from linux.desktop import FLAGS
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        self.assertEqual(app.platformName(), 'xcb')
        window = QWidget(None, FLAGS | Qt.WindowType.WindowTransparentForInput)
        window.setWindowTitle('GooglePiggy geometry regression')
        window.setWindowOpacity(0)
        window.resize(448, 448)
        try:
            window.show()
            QTest.qWait(250)
            work = app.primaryScreen().availableGeometry()
            target_x, target_y = work.left()+300, work.top()+8-234
            window.move(target_x, target_y)
            QTest.qWait(350)
            self.assertEqual(window.x(), target_x)
            self.assertEqual(window.y(), target_y)
        finally:
            window.close()
            window.deleteLater()
            app.processEvents()


class UpdateTests(unittest.TestCase):
    def test_only_verified_linux_channel_is_selected(self):
        number, tag = '0.5.10', 'v0.5.10-linux'
        name = f'GooglePiggy-{number}-linux-x86_64.tar.gz'
        row = {'draft': False, 'prerelease': False, 'tag_name': tag, 'html_url': WEB+'tag/'+tag,
               'assets': [{'name': name, 'browser_download_url': WEB+'download/'+tag+'/'+name,
                           'size': 123, 'digest': 'sha256:'+'a'*64}]}
        self.assertEqual(parse_releases([row])[0].version, number)
        row['assets'][0]['digest'] = ''
        self.assertEqual(parse_releases([row]), [])
        row['tag_name'] = 'v0.5.10-windows'
        self.assertEqual(parse_releases([row]), [])

    def test_manual_check_distinguishes_previews_and_same_version_builds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = package(Path(tmp)/'installed')
            tag, name = 'v0.5.9-linux', 'GooglePiggy-0.5.9-linux-x86_64.tar.gz'
            base = WEB+'download/'+tag+'/'
            checksum = Path(tmp)/'SHA256SUMS.txt'
            archive_line = 'a'*64+'  '+name+'\n'
            checksum.write_text(archive_line+f'# {MANIFEST} SHA-256 {digest(root/MANIFEST)}\n', encoding='ascii')
            checksum_asset = {'name': checksum.name, 'browser_download_url': base+checksum.name}
            row = {'draft': False, 'prerelease': True, 'tag_name': tag, 'html_url': WEB+'tag/'+tag,
                   'assets': [{'name': name, 'browser_download_url': base+name,
                               'size': 123, 'digest': 'sha256:'+'a'*64}, checksum_asset]}

            def response(request, **kwargs):
                if request.full_url.startswith(API+'?'):
                    checksum_asset.update(size=checksum.stat().st_size, digest='sha256:'+digest(checksum))
                    return io.BytesIO(json.dumps([row]).encode())
                self.assertEqual(request.full_url, base+checksum.name)
                return io.BytesIO(checksum.read_bytes())

            with patch('linux.update.urlopen', side_effect=response):
                self.assertIsNone(check_releases('0.5.8').release)
                self.assertEqual(check_releases('0.5.8', manual=True, root=root).release.version, '0.5.9')
                (root/'.venv').mkdir()
                (root/'.venv/pyvenv.cfg').touch()
                self.assertEqual(check_releases('0.5.9', manual=True, root=root).message, '当前安装包已是最新')

                (root/'googlepiggy').write_bytes(b'modified after installation')
                self.assertEqual(check_releases('0.5.9', manual=True, root=root).message, '无法核对当前安装包')
                (root/MANIFEST).write_text('{}', encoding='ascii')
                self.assertEqual(check_releases('0.5.9', manual=True, root=root).release.version, '0.5.9')

                checksum.write_text(archive_line, encoding='ascii')
                self.assertEqual(check_releases('0.5.9', manual=True, root=root).message, '版本相同，安装包待核对')
                checksum.write_text('b'*64+'  '+name+'\n', encoding='ascii')
                with self.assertRaisesRegex(ValueError, '与安装包不匹配'):
                    check_releases('0.5.9', manual=True, root=root)

    def test_manual_check_does_not_report_latest_without_a_verifiable_release(self):
        tag = 'v0.5.10-linux'
        row = {'draft': False, 'prerelease': True, 'tag_name': tag, 'html_url': WEB+'tag/'+tag, 'assets': []}
        for releases, message in (([], '未找到公开的 Linux 发布'), ([row], 'Linux 发布包暂不可验证')):
            with self.subTest(message=message), patch('linux.update.urlopen', return_value=io.BytesIO(json.dumps(releases).encode())):
                result = check_releases('0.5.9', manual=True)
                self.assertIsNone(result.release)
                self.assertEqual(result.message, message)

    def test_package_validation_detects_tampering_and_extra_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = package(Path(tmp)/'package')
            validate_tree(root, '0.5.9')
            (root/'googlepiggy').write_bytes(b'tampered')
            with self.assertRaises(ValueError):
                validate_tree(root, '0.5.9')
            (root/'googlepiggy').write_bytes(b'new app')
            (root/'nested').mkdir()
            (root/'nested'/MANIFEST).write_text('{}')
            with self.assertRaises(ValueError):
                validate_tree(root, '0.5.9')

    def test_archive_traversal_and_symlinks_are_rejected(self):
        for name, link in [('../escape', False), ('symlink', True)]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp)/'bad.tar.gz'
                with tarfile.open(archive, 'w:gz') as output:
                    member = tarfile.TarInfo(name)
                    if link:
                        member.type, member.linkname = tarfile.SYMTYPE, '/tmp/escape'
                        output.addfile(member)
                    else:
                        member.size = 1
                        output.addfile(member, io.BytesIO(b'x'))
                with self.assertRaises(ValueError):
                    extract_package(archive, Path(tmp)/'out', '0.5.9')
                self.assertFalse((Path(tmp)/'escape').exists())

    def test_valid_archive_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate = package(root/'package')
            archive = root/'good.tar.gz'
            with tarfile.open(archive, 'w:gz') as output:
                for file in candidate.iterdir():
                    output.add(file, arcname=file.name)
            extract_package(archive, root/'out', '0.5.9')
            self.assertEqual((root/'out/googlepiggy').read_bytes(), b'new app')

    def test_failed_update_restores_and_relaunches_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = package(root/'installed', contents=b'old app')
            candidate = package(root/'candidate')
            launches, stopped = [], []
            def launch(folder):
                launches.append((folder/'googlepiggy').read_bytes())
                return len(launches)
            with self.assertRaises(RuntimeError):
                install_transaction(target, candidate, '0.5.9', launch, lambda child, number: False, stopped.append)
            self.assertEqual((target/'googlepiggy').read_bytes(), b'old app')
            self.assertEqual(launches, [b'new app', b'old app'])
            self.assertEqual(stopped, [1])

    def test_successful_update_keeps_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = package(root/'installed', contents=b'old app')
            candidate = package(root/'candidate')
            backup = install_transaction(target, candidate, '0.5.9', lambda folder: 1,
                                         lambda child, number: True, lambda child: None)
            self.assertEqual((backup/'googlepiggy').read_bytes(), b'old app')
            self.assertEqual((target/'googlepiggy').read_bytes(), b'new app')

    def test_staging_failure_keeps_original_and_removes_partial_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = package(root/'installed', contents=b'old app')
            candidate = package(root/'candidate')
            def fail_copy(source, destination, **kwargs):
                destination.mkdir()
                (destination/'partial').write_bytes(b'x')
                raise OSError('simulated disk full')
            with patch('linux.update_helper.shutil.copytree', side_effect=fail_copy), self.assertRaises(OSError):
                install_transaction(target, candidate, '0.5.9', lambda folder: None, lambda child, version: True, lambda child: None)
            self.assertEqual((target/'googlepiggy').read_bytes(), b'old app')
            self.assertEqual(list(root.glob('.googlepiggy-stage-*')), [])


class QtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from linux.desktop import PetWindow
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.args = SimpleNamespace(no_observe=True, no_update_check=True, capture=None, quit_after=None)
        self.window = PetWindow(self.args, self.root)
        self.window.timer.stop()
        self.app.processEvents()

    def tearDown(self):
        self.window.quit()
        self.window.deleteLater()
        self.app.processEvents()
        self.tmp.cleanup()

    def dispatch(self, event, session='A', agent=''):
        handle({'hook_event_name': event, 'session_id': session, 'agent_id': agent, 'turn_id': 't'}, self.root)
        self.window.now, self.window.wall = time.monotonic(), time.time()
        self.window.poll()
        self.window.resolve_visual()
        self.window.dirty = True
        self.window.tick()

    def test_physics_motion_keeps_snack_sleep_and_waking_animations(self):
        from linux.physics import PhysicsSettings
        w = self.window
        w.set_physics(PhysicsSettings(enabled=True))
        w.advance_physics()
        w.physics_body.velocity = 70+30j
        w.leisure.snack_chance = 100
        w.leisure.reset(w.now, interval=0)
        w.resolve_visual()
        self.assertEqual((w.leisure.phase, w.position[0]), ('snacking', 'snack'))
        w.now += w.animations['snack'].total_duration/1000+.1
        w.resolve_visual()
        self.assertEqual((w.leisure.phase, w.position[0]), ('entering', 'sleep_entry'))
        w.now += w.animations['sleep_entry'].total_duration/1000+.1
        w.resolve_visual()
        self.assertEqual((w.leisure.phase, w.position[0]), ('sleeping', 'sleep_body'))
        w.leisure.click(w.now, wake=True)
        w.resolve_visual()
        self.assertEqual((w.leisure.phase, w.position[0]), ('waking', 'left'))
        w.now += 2*w.animations['left'].total_duration/1000+.1
        w.resolve_visual()
        self.assertEqual((w.leisure.phase, w.position[0]), ('awake', 'idle'))

    def test_physics_uses_standing_outline_until_sprite_lowers(self):
        from linux.physics import PhysicsSettings
        w = self.window
        w.set_physics(PhysicsSettings(enabled=True))
        for key, pose, threshold in (('flat', 'flat', 126), ('sleep_entry', 'lyingDown', 122)):
            with self.subTest(key=key):
                w.position = key, 0
                w.advance_physics()
                self.assertIs(w.physics_body.shape, w.physics_shapes['upright'])
                frames = w.animations[key].frames
                index = next(i for i in range(len(frames)) if frames[i].getbbox()[3]-frames[i].getbbox()[1] < threshold)
                w.position = key, index
                w.advance_physics()
                self.assertIs(w.physics_body.shape, w.physics_shapes[pose])

    def test_manual_update_waits_for_preview_check_and_opens_release_page(self):
        w = self.window
        w.updater.manual = True
        w.updater.results.put(('check', UpdateCheck(message='未找到公开的 Linux 发布'), None))
        with patch.object(w.updater, 'check') as check:
            w.poll_updates()
            check.assert_called_once_with(manual=True)
        self.assertIsNone(w.notice)
        release = Release('0.5.9', '流畅度改进', WEB+'tag/v0.5.9-linux', '', 0, '')
        w.updater.manual = True
        w.updater.results.put(('manual-check', UpdateCheck(release, '同版本的发布包与本机不同'), None))
        w.poll_updates()
        self.assertEqual(w.notice.message, '同版本的发布包与本机不同')
        self.assertTrue(w.notice.manual_install)
        with patch.object(w, 'open_url', return_value=True) as open_url:
            w.update_action('update')
            open_url.assert_called_once_with(release.url)
        self.assertIsNone(w.notice.error)

    def menu_state(self, choose=''):
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QMenu
        state = {}
        class Menu(QMenu):
            def exec(menu, position):
                for action in menu.actions():
                    state[action.text()] = (action.isEnabled(), action.isChecked())
                return next((action for action in menu.actions() if choose and action.text().startswith(choose)), None)
        with patch('linux.desktop.QMenu', Menu):
            self.window.menu(QPoint())
        return state

    def test_mode_menu_identifies_current_mode_and_all_rest_blockers(self):
        self.assertEqual(self.menu_state()['状态互动（Codex）'], (False, True))
        self.dispatch('UserPromptSubmit')
        state = self.menu_state()
        rest = next(label for label in state if label.startswith('休息模式'))
        self.assertIn('任务进行中', rest)
        self.assertFalse(state[rest][0])
        self.dispatch('Interrupt')
        self.assertFalse(next(value[0] for label, value in self.menu_state().items() if label.startswith('休息模式')))
        self.dispatch('UserPromptSubmit')
        self.dispatch('Stop')
        self.assertFalse(next(value[0] for label, value in self.menu_state().items() if label.startswith('休息模式')))
        self.window.now += 3
        self.window.resolve_visual()
        self.assertTrue(next(value[0] for label, value in self.menu_state().items() if label.startswith('休息模式')))

    def test_habits_dialog_saves_delays_and_preserves_other_settings(self):
        from linux.desktop import PetWindow
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        atomic_json(self.root/'settings.json',{'approvalMode':'codex','keep':'user value'})
        w=self.window
        labels=self.menu_state()
        for label in ('外观…','小猪习性…','检查更新…'):
            self.assertIn(label,labels)
        w.show_habits()
        dialog=w.habits_dialog
        self.assertEqual(dialog.spins['idleSleepSeconds'].value(),5)
        self.assertEqual(dialog.spins['wakeAwakeSeconds'].value(),15)
        self.assertEqual(dialog.snack_slider.value(),50)
        dialog.spins['idleSleepSeconds'].setValue(9)
        dialog.spins['wakeAwakeSeconds'].setValue(28)
        dialog.snack_slider.setValue(72)
        self.assertEqual(w.leisure.delays,(5,15))
        self.assertEqual(w.leisure.snack_chance,50)
        self.assertNotIn('idleSleepSeconds',json.loads((self.root/'settings.json').read_text()))
        self.assertNotIn('snackChancePercent',json.loads((self.root/'settings.json').read_text()))
        self.assertIn('尚未保存',dialog.status.text())
        QTest.mouseClick(dialog.save_button,Qt.MouseButton.LeftButton)
        settings=json.loads((self.root/'settings.json').read_text())
        self.assertEqual(settings['approvalMode'],'codex')
        self.assertEqual(settings['keep'],'user value')
        self.assertEqual(w.leisure.delays,(9,28))
        self.assertEqual(settings['snackChancePercent'],72)
        self.assertEqual(w.leisure.snack_chance,72)
        self.assertIn('已保存并生效',dialog.status.text())
        dialog.spins['wakeAwakeSeconds'].setValue(99)
        dialog.snack_slider.setValue(12)
        QTest.keyClick(dialog,Qt.Key.Key_Escape)
        self.assertIsNone(w.habits_dialog)
        self.assertEqual(w.leisure.delays,(9,28))
        reopened=PetWindow(self.args,self.root)
        reopened.timer.stop()
        try:
            self.assertEqual(reopened.leisure.delays,(9,28))
            reopened.show_habits()
            self.assertEqual(reopened.habits_dialog.snack_slider.value(),72)
            QTest.mouseClick(reopened.habits_dialog.snack_reset,Qt.MouseButton.LeftButton)
            self.assertEqual(reopened.habits_dialog.snack_slider.value(),50)
            self.assertEqual(reopened.habits_dialog.spins['idleSleepSeconds'].value(),9)
            self.assertEqual(reopened.leisure.snack_chance,72)
            QTest.mouseClick(reopened.habits_dialog.save_button,Qt.MouseButton.LeftButton)
            self.assertEqual(reopened.leisure.delays,(9,28))
            self.assertEqual(reopened.leisure.snack_chance,50)
            reopened.habits_dialog.reset()
            self.assertEqual(reopened.leisure.delays,(9,28))
            QTest.mouseClick(reopened.habits_dialog.save_button,Qt.MouseButton.LeftButton)
            self.assertEqual(reopened.leisure.delays,(5,15))
        finally:
            reopened.quit();reopened.deleteLater()

    def test_habits_save_error_does_not_claim_success(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        w=self.window
        w.show_habits()
        w.habits_dialog.spins['idleSleepSeconds'].setValue(30)
        with patch('linux.desktop.atomic_json',side_effect=OSError('disk full')), \
             patch('linux.desktop.QMessageBox.warning'):
            QTest.mouseClick(w.habits_dialog.save_button,Qt.MouseButton.LeftButton)
        self.assertEqual(w.leisure.delays,(5,15))
        self.assertIn('保存失败',w.habits_dialog.status.text())

    def test_global_sleep_waits_for_both_tasks_and_compaction(self):
        w=self.window
        w.leisure.snack_chance=0
        self.dispatch('UserPromptSubmit','A')
        self.dispatch('UserPromptSubmit','B')
        self.dispatch('Stop','A')
        self.dispatch('PreCompact','B')
        self.assertTrue(w.position[0].startswith('packing_'))
        self.dispatch('PostCompact','B')
        w.now += 10000
        w.resolve_visual()
        self.assertEqual(w.leisure.phase,'awake')
        self.assertEqual(w.position[0],'reading')
        self.dispatch('Stop','B')
        deadline=w.leisure.deadline
        w.now=deadline-.01;w.resolve_visual()
        self.assertEqual(w.leisure.phase,'awake')
        w.now=deadline;w.resolve_visual()
        self.assertEqual(w.position[0],'sleep_entry')

    def test_snack_waits_for_celebration_and_yields_to_new_work(self):
        w = self.window
        w.leisure.set_delays((1,15), w.now)
        w.leisure.snack_chance = 100
        self.dispatch('UserPromptSubmit')
        self.dispatch('Stop')
        w.now = w.leisure.deadline
        w.resolve_visual()
        self.assertEqual(w.position[0], 'jump')
        self.assertEqual(w.leisure.phase, 'awake')
        w.now += w.animations['jump'].total_duration/1000
        w.resolve_visual()
        self.assertEqual(w.position[0], 'snack')
        self.dispatch('UserPromptSubmit', 'B')
        self.assertEqual(w.position[0], 'reading')
        self.assertEqual(w.leisure.phase, 'awake')

    def test_sleep_waits_for_initial_observation_and_open_menus(self):
        w=self.window
        w.leisure.snack_chance=0
        w.observer.ready=False
        w.now += 10000
        w.resolve_visual()
        self.assertEqual(w.leisure.phase,'awake')
        self.assertIsNone(w.leisure.deadline)
        w.observer.ready=True
        w.resolve_visual()
        deadline=w.leisure.deadline
        w.menu_open=True
        w.now=deadline+1;w.resolve_visual()
        self.assertEqual(w.leisure.phase,'awake')
        w.menu_open=False
        w.resolve_visual()
        self.assertEqual(w.position[0],'sleep_entry')

    def test_escape_from_appearance_does_not_keep_sleep_blocked(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        w=self.window
        w.show_appearance()
        QTest.keyClick(w.appearance_dialog,Qt.Key.Key_Escape)
        self.assertIsNone(w.appearance_dialog)
        self.assertFalse(w.preview_dialog or w.preview_task)

    def test_rest_menu_enters_sleep_and_codex_work_wakes_it(self):
        w = self.window
        w.leisure.snack_chance = 100
        self.menu_state('休息模式')
        w.resolve_visual()
        self.assertEqual(w.position[0], 'sleep_entry')
        self.assertTrue(next(value[1] for label, value in self.menu_state().items() if label.startswith('休息模式')))
        w.now += w.animations['sleep_entry'].total_duration/1000+.01
        w.resolve_visual()
        self.assertEqual(w.position[0], 'sleep_body')
        first = w.position
        w.now += .2
        w.resolve_visual()
        self.assertNotEqual(w.position, first)
        self.menu_state('状态互动')
        w.resolve_visual()
        self.assertEqual(w.position[0], 'idle')
        self.menu_state('休息模式')
        self.dispatch('UserPromptSubmit')
        self.assertEqual(w.position[0], 'reading')
        self.assertEqual(w.leisure.phase, 'awake')

    def test_rest_menu_does_not_offer_rest_that_animation_would_cancel(self):
        self.dispatch('UserPromptSubmit')
        self.dispatch('Interrupt')
        self.assertFalse(next(value[0] for label, value in self.menu_state().items() if label.startswith('休息模式')))
        self.dispatch('UserPromptSubmit')
        self.dispatch('Stop')
        self.assertFalse(next(value[0] for label, value in self.menu_state().items() if label.startswith('休息模式')))

    def test_task_list_keeps_chat_title_and_updates_status(self):
        from PIL import ImageDraw
        w = self.window
        self.dispatch('UserPromptSubmit')
        w.store.nodes['A'].title = '同一个聊天'
        w.selector_visible = True
        draw_text = ImageDraw.ImageDraw.text
        for event, label in [('PreToolUse', '执行中'), ('Stop', '已完成')]:
            self.dispatch(event)
            w.selector_visible = True
            texts = []
            def capture(draw, xy, text, *args, **kwargs):
                texts.append(text)
                return draw_text(draw, xy, text, *args, **kwargs)
            with patch('PIL.ImageDraw.ImageDraw.text', new=capture):
                w.renderer.compose(w)
            self.assertIn(label+' · 同一个聊天', texts)
            self.assertEqual(w.store.nodes['A'].title, '同一个聊天')

    def test_task_list_right_click_dismisses_one_result(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtGui import QContextMenuEvent
        from PySide6.QtTest import QTest
        w = self.window
        for actor in ('A', 'B'):
            self.dispatch('UserPromptSubmit', actor)
            self.dispatch('Stop', actor)
        w.store.select('B')
        w.appearance.values['taskScale'] = 1.25
        w.selector_visible = True
        w.renderer.compose(w)

        def point(rect):
            x, y = w.renderer.offset
            return QPoint(round((rect[0]+rect[2])/2+x), round((rect[1]+rect[3])/2+y))

        dot_a, text_a = [point(rect) for rect, actor, _ in w.renderer.dismiss_rows if actor == 'A']
        text_b = [point(rect) for rect, actor, _ in w.renderer.dismiss_rows if actor == 'B'][1]
        rect_a = next(rect for rect, actor in w.renderer.rows if actor == 'A')
        blank = point((rect_a[2]-6, rect_a[1], rect_a[2], rect_a[3]))
        QTest.mouseClick(w, Qt.MouseButton.RightButton, pos=blank)
        with patch.object(w, 'menu') as menu:
            w.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, blank, w.mapToGlobal(blank)))
        menu.assert_not_called()
        QTest.mousePress(w, Qt.MouseButton.RightButton, pos=dot_a)
        QTest.mouseRelease(w, Qt.MouseButton.RightButton, pos=text_b)
        self.assertTrue(w.store.nodes['A'].unread)
        self.assertTrue(w.store.nodes['B'].unread)

        QTest.mousePress(w, Qt.MouseButton.RightButton, pos=dot_a)
        self.assertTrue(w.store.nodes['A'].unread)
        QTest.mouseRelease(w, Qt.MouseButton.RightButton, pos=text_a)
        self.assertFalse(w.store.nodes['A'].unread)
        self.assertTrue(w.store.nodes['B'].unread)
        self.assertEqual(w.store.selected, 'B')
        self.assertEqual([node.id for node in w.store.roots(w.wall)], ['B'])

        reopened = FamilyStore(self.root/'dismissed-results.json')
        finished = w.store.nodes['A']
        reopened.ingest(finished.payload, finished.result_completed_at)
        self.assertFalse(reopened.nodes['A'].unread)
        for event, when in (('UserPromptSubmit', w.wall+1), ('Stop', w.wall+2)):
            reopened.ingest(dict(session_id='A', turn_id='next', event=event), when)
        self.assertTrue(reopened.nodes['A'].unread)

    def test_click_plays_flat_and_drag_moves_the_family(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        w = self.window
        offset = w.renderer.offset
        body = QPoint(round(410+offset[0]), round(500+offset[1]))
        QTest.mouseClick(w, Qt.MouseButton.LeftButton, pos=body)
        self.assertEqual(w.transient, ('flat', True))
        before = QPoint(w.anchor)
        QTest.mousePress(w, Qt.MouseButton.LeftButton, pos=body)
        QTest.mouseMove(w, body+QPoint(30, 20))
        self.assertTrue(w.dragging)
        QTest.mouseRelease(w, Qt.MouseButton.LeftButton, pos=body+QPoint(30, 20))
        self.assertFalse(w.dragging)
        self.assertNotEqual(w.anchor, before)

    def test_drag_translation_reuses_frame_and_restores_input_shape(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        w = self.window
        w.anchor = self.app.primaryScreen().availableGeometry().center()
        w.place()
        start = QPoint(w.anchor)
        offset = w.renderer.offset
        body = QPoint(round(410+offset[0]), round(500+offset[1]))
        cursor = w.mapToGlobal(body)
        epoch = w.last_poll = w.now
        with patch('linux.desktop.time.monotonic', return_value=epoch) as clock, \
             patch.object(w.input_shape, 'apply') as apply_shape:
            QTest.mousePress(w, Qt.MouseButton.LeftButton, pos=body)
            QTest.mouseMove(w, w.mapFromGlobal(cursor+QPoint(25, 0)))
            w.tick()
            self.assertEqual(w.position[0], 'left')
            frames = w.frames_rendered

            QTest.mouseMove(w, w.mapFromGlobal(cursor+QPoint(50, 0)))
            self.assertEqual(w.anchor, start+QPoint(50, 0))
            self.assertEqual(w.pos(), w.origin())
            w.tick()
            self.assertEqual(w.frames_rendered, frames)

            clock.return_value = epoch+.04
            w.tick()
            self.assertGreater(w.frames_rendered, frames)
            apply_shape.assert_not_called()
            QTest.mouseRelease(w, Qt.MouseButton.LeftButton, pos=w.mapFromGlobal(cursor+QPoint(50, 0)))
            w.tick()
            self.assertFalse(w.dragging)
            apply_shape.assert_called_once()

    def test_qt_void_bindings_do_not_consume_none_references(self):
        # Non-immortal CPython singletons require an owned return reference.
        # Short visual smoke tests miss the eventual none_dealloc process abort.
        import gc
        from PySide6.QtGui import QImage, QPainter
        image = QImage(8, 8, QImage.Format.Format_RGBA8888)
        source = QImage(8, 8, QImage.Format.Format_RGBA8888)
        painter = QPainter(image)
        try:
            for _ in range(5):
                painter.drawImage(0, 0, source)
            gc.collect()
            before = sys.getrefcount(None)
            for _ in range(200):
                painter.drawImage(0, 0, source)
            gc.collect()
            after = sys.getrefcount(None)
            self.assertGreaterEqual(after-before, -2)
        finally:
            painter.end()

    def test_three_visible_children_and_independent_chat_clocks(self):
        self.dispatch('UserPromptSubmit')
        for i in range(5):
            self.dispatch('SubagentStart', agent=f'child-{i}')
        self.assertEqual(len(self.window.store.children('A', time.time())), 5)
        self.assertEqual(len(self.window.renderer.child_rects), 3)
        first_epoch = self.window.clock.tracks['A'].epoch
        self.dispatch('UserPromptSubmit', 'B')
        self.window.store.select('A')
        self.assertEqual(self.window.clock.tracks['A'].epoch, first_epoch)
        self.assertEqual(self.window.store.selected, 'A')

    def test_hidden_family_waits_for_children_and_ignores_other_chat(self):
        from PySide6.QtCore import QPoint
        self.dispatch('UserPromptSubmit')
        self.dispatch('SubagentStart', agent='child')
        w = self.window
        screen = w.screens()[0]
        w.anchor = QPoint(screen.frame[0]+410-w.renderer.pet_bounds[0], w.anchor.y())
        self.assertTrue(w.hide_at_edge())
        w.now += .6
        w.advance_transition()
        self.assertTrue(w.hidden)
        self.assertTrue(w.tail.isVisible())
        self.dispatch('UserPromptSubmit', 'B')
        self.assertTrue(w.hidden)
        self.assertEqual(w.store.selected, 'A')
        self.dispatch('Stop')
        self.assertTrue(w.hidden)
        self.dispatch('SubagentStop', agent='child')
        self.assertFalse(w.hidden)
        self.assertEqual(w.reveal_completion, 'A')
        w.now += .6
        w.advance_transition()
        w.resolve_visual()
        self.assertEqual(w.celebration_family, 'A')
        self.assertEqual(w.position[0], 'jump')

    def test_tail_click_reveals_early(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        w = self.window
        screen = w.screens()[0]
        w.anchor = QPoint(screen.frame[0]+410-w.renderer.pet_bounds[0], w.anchor.y())
        self.assertTrue(w.hide_at_edge())
        w.now += .6
        w.advance_transition()
        QTest.mouseClick(w.tail, Qt.MouseButton.LeftButton, pos=QPoint(20, 20))
        self.assertFalse(w.hidden)
        self.assertEqual(w.transition[0], 'reveal')

    def test_tail_transparent_padding_is_clickable_on_all_four_edges(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        w=self.window
        screen=w.screens()[0]
        w.tail.dock_settings=SimpleNamespace(poll=lambda now:('left',128,True,False))
        for edge in ('left','right','top','bottom'):
            w.hidden_edge,w.hidden_screen=edge,screen
            w.home_anchor=QPoint((screen.work[0]+screen.work[2])//2,(screen.work[1]+screen.work[3])//2)
            with patch.object(w.input_shape,'apply') as shape:
                w.tail.refresh()
            hit=shape.call_args.args[1]
            self.assertGreaterEqual(w.tail.x(),screen.work[0]+128+8)
            self.assertEqual(w.tail.image.pixelColor(1,1).alpha(),0)
            self.assertEqual(hit.getpixel((1,1))[3],255)
            with patch.object(w,'reveal') as reveal:
                QTest.mouseClick(w.tail,Qt.MouseButton.LeftButton,pos=QPoint(1,1))
                reveal.assert_called_once_with()

    def test_appearance_preview_saves_without_creating_tasks(self):
        from PySide6.QtWidgets import QCheckBox
        w = self.window
        w.show_appearance()
        for checkbox in w.appearance_dialog.findChildren(QCheckBox):
            checkbox.setChecked(True)
        w.appearance_dialog.sliders['petScale'].setValue(80)
        w.tick()
        w.save_settings()
        self.assertTrue(w.preview_dialog and w.preview_task)
        self.assertIsNotNone(w.renderer.permission_rect)
        self.assertIsNotNone(w.renderer.selector_rect)
        self.assertFalse(w.renderer.buttons)
        self.assertEqual(w.store.nodes, {})
        self.assertAlmostEqual(json.loads((self.root/'appearance.json').read_text())['petScale'], .8)
        w.appearance_dialog.close()
        self.assertFalse(w.preview_dialog or w.preview_task)

    def test_pig_color_buttons_reset_only_their_own_group(self):
        from appearance import Appearance
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        w=self.window
        custom={'petScale':.8,'dialogScale':1.2,'taskScale':1.4,'dialogGap':17,'taskGap':23,
                'dialogOpacity':.3,'buttonOpacity':.4,'taskOpacity':.5,
                'dialogColor':'#123456','taskColor':'#654321','dialogTextColor':'#223344',
                'buttonTextColor':'#334455','taskTextColor':'#445566'}
        defaults=Appearance().values
        groups={'dialog':{'dialogColor','dialogTextColor','buttonTextColor','dialogOpacity','buttonOpacity'},
                'task':{'taskColor','taskTextColor','taskOpacity'}}
        for group,keys in groups.items():
            with self.subTest(group=group):
                w.appearance.update(custom)
                w.show_appearance()
                QTest.mouseClick(w.appearance_dialog.pig_color_buttons[group],Qt.MouseButton.LeftButton)
                for key,value in custom.items():
                    self.assertEqual(w.appearance.values[key],defaults[key] if key in keys else value)
                w.save_settings()
                restored=Appearance(self.root/'appearance.json')
                self.assertEqual(restored.values,w.appearance.values)
                w.appearance_dialog.close()
        w.show_appearance()
        w.appearance_dialog.reset()
        self.assertEqual(w.appearance.values,defaults)

    def test_long_permission_real_hook_requires_scroll_before_allow(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        w = self.window
        w.heartbeat(force=True)
        payload = {'hook_event_name': 'PermissionRequest', 'session_id': 'permission-test', 'turn_id': 't',
                   'transcript_path': approval_context(self.root),
                   'tool_name': 'Bash', 'tool_input': {'command': '显示完整操作详情 '+('这是很长的中文路径与操作说明。'*80)}}
        proc = subprocess.Popen([sys.executable, str(ROOT/'linux_pet.py'), '--hook', '--state-dir', str(self.root)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode())
            proc.stdin.close()
            wait_for(lambda: list((self.root/'permission-requests').glob('*.request.json')))
            w.poll()
            w.dirty = True
            w.tick()
            self.assertIsNotNone(w.permission)
            request_id = w.permission['request_id']
            w.permission_decision('allow')
            self.assertFalse((self.root/'permission-requests'/(request_id+'.response.json')).exists())
            w.permission_page = 10000
            w.dirty = True
            w.tick()
            self.assertIn(request_id, w.permission_viewed)
            rect = w.renderer.buttons['allow']
            point = QPoint(round((rect[0]+rect[2])/2+w.renderer.offset[0]), round((rect[1]+rect[3])/2+w.renderer.offset[1]))
            QTest.mouseClick(w, Qt.MouseButton.LeftButton, pos=point)
            proc.wait(timeout=3)
            output = json.loads(proc.stdout.read())
            self.assertEqual(output['hookSpecificOutput']['decision']['behavior'], 'allow')
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()

    def test_failed_chat_open_keeps_unread_indicator(self):
        self.dispatch('UserPromptSubmit')
        self.dispatch('Stop')
        with patch('linux.desktop.QDesktopServices.openUrl', return_value=False), patch('linux.desktop.QMessageBox.information'):
            self.window.open_thread('A')
        self.assertTrue(self.window.store.nodes['A'].unread)

    def test_native_notice_has_only_navigation_and_mode_persists(self):
        from linux.paths import approval_mode
        w = self.window
        w.set_approval_mode('codex')
        self.assertEqual(approval_mode(self.root), 'codex')
        self.dispatch('UserPromptSubmit')
        w.heartbeat(force=True)
        handle({'hook_event_name': 'PermissionRequest', 'session_id': 'A', 'turn_id': 't',
                'transcript_path': approval_context(self.root),
                'tool_name': 'Bash', 'tool_input': {'command': 'example'}}, self.root)
        request = next((self.root/'permission-requests').glob('*.request.json'))
        value = json.loads(request.read_text());value['hook_pid'] = 99999999
        atomic_json(request, value)
        w.poll();w.dirty = True;w.tick()
        self.assertEqual(set(w.renderer.buttons), {'open', 'dismiss'})
        w.permission_decision('allow')
        self.assertFalse(list((self.root/'permission-requests').glob('*.response.json')))
        with patch.object(w, 'open_thread') as opener:
            w.permission_decision('open')
            opener.assert_called_once_with('A')
        self.assertFalse(request.exists())
        w.set_approval_mode('pet')
        self.assertEqual(approval_mode(self.root), 'pet')

    def test_pending_permission_is_stable_and_child_click_changes_focus(self):
        from datetime import datetime, timezone
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        self.dispatch('UserPromptSubmit')
        self.dispatch('SubagentStart', agent='child')
        def request(request_id, agent):
            atomic_json(self.root/'permission-requests'/(request_id+'.request.json'),
                        {'request_id': request_id, 'session_id': 'A', 'agent_id': agent, 'turn_id': 't',
                         'expires_at': datetime.fromtimestamp(time.time()+500, timezone.utc).isoformat(),
                         'created_at': utc_now(), 'hook_pid': os.getpid(), 'summary': '演示权限详情'})
        w = self.window
        request('b'*32, 'child')
        w.poll()
        self.assertEqual(w.permission['request_id'], 'b'*32)
        request('a'*32, '')
        w.poll()
        self.assertEqual(w.permission['request_id'], 'b'*32)
        w.permission = None
        w.poll()
        self.assertEqual(w.permission['request_id'], 'a'*32)
        w.dirty = True
        w.tick()
        rect = w.renderer.child_rects['child']
        point = QPoint(round((rect[0]+rect[2])/2+w.renderer.offset[0]), round((rect[1]+rect[3])/2+w.renderer.offset[1]))
        QTest.mouseClick(w, Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(w.permission['request_id'], 'b'*32)

    def test_packaged_chat_opener_does_not_export_bundled_runtime(self):
        from linux.desktop import PetWindow
        env = {'LD_LIBRARY_PATH': '/bundled/qt', 'LD_LIBRARY_PATH_ORIG': '/original/lib',
               'QT_PLUGIN_PATH': '/bundled/plugins', 'PYTHONHOME': '/bundled/python'}
        with patch.object(sys, 'frozen', True, create=True), patch.dict(os.environ, env), \
             patch('linux.desktop.subprocess.run', return_value=SimpleNamespace(returncode=0)) as runner:
            self.assertTrue(PetWindow.open_url('codex://threads/test'))
            passed = runner.call_args.kwargs['env']
            self.assertEqual(passed['LD_LIBRARY_PATH'], '/original/lib')
            self.assertNotIn('QT_PLUGIN_PATH', passed)
            self.assertNotIn('PYTHONHOME', passed)

    def test_saved_scale_cold_start_keeps_artwork_inside_work_area(self):
        from linux.desktop import PetWindow
        for scale in (.5, .8, 1, 2):
            with self.subTest(scale=scale):
                folder = self.root/str(scale)
                folder.mkdir()
                atomic_json(folder/'appearance.json', {'petScale': scale})
                atomic_json(folder/'position.json', {'anchor': [100000, 100000]})
                window = PetWindow(self.args, folder)
                window.timer.stop()
                try:
                    bounds = window.visible_global()
                    work = window.screens()[0].work
                    self.assertGreaterEqual(bounds[0], work[0])
                    self.assertGreaterEqual(bounds[1], work[1])
                    self.assertLessEqual(bounds[2], work[2])
                    self.assertLessEqual(bounds[3], work[3])
                finally:
                    window.quit()
                    window.deleteLater()

    def test_visible_pet_reaches_work_area_corners_at_different_sizes(self):
        from PySide6.QtCore import QPoint
        w = self.window
        layouts = [Screen((0,0,width,height),(0,27,width,height-70))
                   for width,height in ((1280,720),(1920,1080),(2560,1440))]
        layouts.append(Screen((-1920,0,0,1080),(-1850,27,0,1080)))
        for screen in layouts:
            for scale in (.5,1,2):
                with self.subTest(work=screen.work,scale=scale), patch.object(w,'screens',return_value=[screen]):
                    w.appearance.update({'petScale':scale})
                    w.position = ('idle',0)
                    w.last_pil = w.renderer.compose(w)
                    for right,bottom in ((False,False),(True,False),(False,True),(True,True)):
                        w.anchor = QPoint(screen.work[2]+10000 if right else screen.work[0]-10000,
                                          screen.work[3]+10000 if bottom else screen.work[1]-10000)
                        w.fit_visible()
                        bounds = w.visible_global()
                        self.assertAlmostEqual(bounds[2] if right else bounds[0],screen.work[2]-8 if right else screen.work[0]+8,delta=1)
                        self.assertAlmostEqual(bounds[3] if bottom else bounds[1],screen.work[3]-8 if bottom else screen.work[1]+8,delta=1)

    def test_work_area_change_refits_visible_pet_and_hidden_tail(self):
        from PySide6.QtCore import QPoint
        w = self.window
        large = Screen((0,0,2560,1440),(0,27,2560,1370))
        small = Screen((0,0,1280,720),(70,27,1280,720))
        with patch.object(w,'screens',return_value=[large]):
            w.poll()
            w.anchor = QPoint(2400,1300)
            w.fit_next_frame = False
        with patch.object(w,'screens',return_value=[small]):
            w.poll()
            self.assertTrue(w.fit_next_frame)
            w.tick()
            bounds = w.visible_global()
            self.assertGreaterEqual(bounds[0],small.work[0]+7)
            self.assertGreaterEqual(bounds[1],small.work[1]+7)
            self.assertLessEqual(bounds[2],small.work[2]-7)
            self.assertLessEqual(bounds[3],small.work[3]-7)
        with patch.object(w,'screens',return_value=[large]):
            w.poll()
            w.anchor = QPoint(410-w.renderer.pet_bounds[0],1200)
            self.assertTrue(w.hide_at_edge())
            w.now += .6
            w.advance_transition()
            self.assertTrue(w.hidden)
        with patch.object(w,'screens',return_value=[small]):
            w.poll()
            self.assertTrue(w.hidden)
            self.assertEqual(w.hidden_screen,small)
            home = translate(w.renderer.pet_bounds,w.home_anchor.x()-410,w.home_anchor.y()-570)
            self.assertGreaterEqual(home[0],small.work[0]+7)
            self.assertLessEqual(home[3],small.work[3]-7)


if __name__ == '__main__':
    unittest.main()
