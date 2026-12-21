"""Real command routing with synthetic nodes; never contacts serving hardware."""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import pty
import re
from pathlib import Path
import select
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'tests'), str(ROOT/'scripts')]
from support.contract_output import assert_document_kind
from support.topology_fixture import Fixture, node_probe, prerequisites_answer
import topology_actions


class TopologyCommands(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.fixture = Fixture(Path(self.temporary.name))

    def test_serve_and_its_command_resolve_a_remote_machine_named_head(self):
        from model_library.node_names import NodeNames
        from scripts.serve_plan import placement_args

        with tempfile.TemporaryDirectory() as folder:
            f = Fixture(Path(folder), probes=[node_probe(0), dict(node_probe(1), hostname='head')])
            names = NodeNames({n['node_id']: n['hostname'] for n in f.topology['nodes']})
            target = f.topology['nodes'][1]['node_id']
            args = placement_args({'geometry': {'nodes': 1}}, names, [target], target)
            self.assertEqual(args[0], '--node')
            script = '. scripts/lib.sh && resolve_single_node_placement "$1" && printf "%s" "$SINGLE_NODE_ID"'
            result = subprocess.run(['bash', '-c', script, '_', args[1]], cwd=ROOT, env=f.env,
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, target)
            self.assertFalse(any(tool in ('docker', 'ssh') for tool, _ in f.calls()))

    def test_machine_names_that_match_other_connection_addresses_use_ids(self):
        from model_library.node_names import NodeNames
        from scripts.download_page import nodes
        from scripts.menu_outcome import operator_command
        from scripts.serve_plan import placement_args

        for host in ('alias-1', '192.0.2.11'):
            with self.subTest(hostname=host), tempfile.TemporaryDirectory() as folder:
                f = Fixture(Path(folder), probes=[dict(node_probe(0), hostname=host), node_probe(1)])
                names = NodeNames.from_path(f.path)
                target = f.topology['nodes'][0]['node_id']
                args = placement_args({'geometry': {'nodes': 1}}, names, [target], target)
                self.assertEqual(args, ['--node', target])
                shown = operator_command(['./pulsar', 'start', 'a' * 64, *args], names)
                self.assertTrue(shown.endswith(' --node ' + target), shown)
                scan = {'nodes': [dict(item, status='observed', error=None) for item in f.topology['nodes']]}
                self.assertEqual(nodes(scan, names)[0], (target, target, f'{host} [{target}]'))
                script = '. scripts/lib.sh && resolve_single_node_placement "$1" && printf "%s" "$SINGLE_NODE_ID"'
                result = subprocess.run(['bash', '-c', script, '_', args[1]], cwd=ROOT, env=f.env,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, target)
                self.assertEqual(f.calls(), [])

    def test_show_is_saved_only_and_root_gum_alias_is_available(self):
        f = self.fixture
        before = f.path.read_bytes()
        result = f.run('topology', 'show', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'saved')
        assert_document_kind(self, 'topology.show', json.loads(result.stdout))
        self.assertEqual(f.calls(), [])
        self.assertEqual(f.path.read_bytes(), before)
        # TUI-12: nodes by hostname; the saved order is a position, never a rank.
        human = f.run('topology', 'show')
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn('fixture-rank-0 (position 0)', human.stdout)
        self.assertIn('fixture-rank-1 (position 1)', human.stdout)
        self.assertNotIn('Node 0', human.stdout)
        help_result = f.run('gum')  # non-TTY root menu prints help only
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn('pulsar topology', help_result.stdout)
        self.assertEqual(f.calls(), [])

    def test_missing_and_malformed_state_have_json_and_no_probes(self):
        f = self.fixture
        for contents, expected in [(None, 'missing'), ('{broken', 'invalid'), ('{"nodes":[42]}', 'invalid')]:
            if contents is None: f.path.unlink()
            else: f.path.write_text(contents)
            result = f.run('topology', 'check', '--json')
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)['status'], expected)
            self.assertEqual(f.calls(), [])
            # A failed show or check still prints its document, and exits 1.
            for operation, shown in (('topology.check', result), ('topology.show', f.run('topology', 'show', '--json'))):
                self.assertEqual(shown.returncode, 1, shown.stderr)
                self.assertEqual(json.loads(shown.stdout)['status'], expected)
                assert_document_kind(self, operation, json.loads(shown.stdout))
            self.assertEqual(f.calls(), [])

    def test_check_all_saved_nodes_uses_control_endpoints_and_does_not_save(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        result = f.run('topology', 'check', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row['status'] for row in json.loads(result.stdout)['nodes']], ['ready', 'ready'])
        assert_document_kind(self, 'topology.check', json.loads(result.stdout))
        ssh = [args for tool, args in f.calls() if tool == 'ssh']
        self.assertTrue(ssh)
        self.assertTrue(all('HostName=192.0.2.11' in args and 'StrictHostKeyChecking=yes' in args for args in ssh))
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_check_reports_unreachable_changed_identity_and_fabric_failure(self):
        f = self.fixture
        for mode in ('unreachable', 'identity', 'fabric'):
            with self.subTest(mode=mode):
                f.env.pop('TOPOLOGY_UNREACHABLE', None); f.env.pop('TOPOLOGY_PING_RC', None)
                probe = dict(f.probes[1])
                if mode == 'unreachable': f.env['TOPOLOGY_UNREACHABLE'] = '1'
                if mode == 'identity': probe['node_id'] = 'different-node'
                if mode == 'fabric': f.env['TOPOLOGY_PING_RC'] = '1'
                Path(f.files[1]).write_text(json.dumps(probe))
                result = f.run('topology', 'check', '--json')
                self.assertNotEqual(result.returncode, 0, result.stdout)
                document = json.loads(result.stdout)
                self.assertEqual(document['status'], 'blocked')
                self.assertEqual(len(document['nodes']), 2)
                # A node that did not answer is reported as blocked, with exit 1 as for the others.
                self.assertEqual(result.returncode, 1, result.stderr)
                assert_document_kind(self, 'topology.check', document)

    def test_single_node_and_missing_trust_are_distinct(self):
        with tempfile.TemporaryDirectory() as temporary:
            single = Fixture(Path(temporary), nodes=1, enrolled=True)
            result = single.run('topology', 'check', '--json')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['status'], 'ready')
        with tempfile.TemporaryDirectory() as temporary:
            multiple = Fixture(Path(temporary), nodes=2, enrolled=False)
            result = multiple.run('topology', 'check', '--json')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('SSH identity is not enrolled', result.stdout)
            # Without recorded identities the trust check cannot run: an error line, no document, exit 1.
            result = multiple.run('ssh-trust', 'check', '--json')
            self.assertEqual((result.returncode, result.stdout), (1, ''), result.stderr)
            self.assertIn('error:', result.stderr)

    def test_a_failed_trust_check_prints_its_document_and_a_refused_one_an_error_line(self):
        f = self.fixture
        f.env['TOPOLOGY_UNREACHABLE'] = '1'
        result = f.run('ssh-trust', 'check', '--json')
        self.assertEqual(result.returncode, 1, result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual((document['ok'], document['state']), (False, 'failed'))
        assert_document_kind(self, 'ssh-trust.check', document)
        # An unknown option is refused with exit 1, not 2, and prints no document.
        result = f.run('ssh-trust', 'check', '--json', '--unknown')
        self.assertEqual((result.returncode, result.stdout), (1, ''), result.stderr)
        self.assertIn('error:', result.stderr)

    def test_fabric_address_drift_and_failed_discovery_ping_are_explicit(self):
        f = self.fixture
        probe = dict(f.probes[1]); probe['rdma'] = []
        Path(f.files[1]).write_text(json.dumps(probe))
        result = f.run('topology', 'check', '--json')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('saved RDMA', result.stdout)
        Path(f.files[1]).write_text(json.dumps(f.probes[1]))
        f.env['TOPOLOGY_PING_RC'] = '1'
        result = f.run('topology', 'detect', '--json')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)['result'], 'incomplete')
        self.assertTrue(json.loads(result.stdout)['discovery_issues'])
        # An incomplete discovery still prints its document, and exits 1.
        self.assertEqual(result.returncode, 1, result.stderr)
        assert_document_kind(self, 'topology.detect', json.loads(result.stdout))

    def test_discovery_manual_candidates_is_non_saving_and_never_accepts_keys_from_environment(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        f.env['DETECT_FABRIC_ACCEPT_NEW'] = '1'
        result = f.run('topology', 'detect', '--candidate', 'alias-1', '--candidate', 'unrelated', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(json.loads(result.stdout)['topology']['nodes']), 2)
        assert_document_kind(self, 'topology.detect', json.loads(result.stdout))
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
        self.assertTrue(all('StrictHostKeyChecking=accept-new' not in args for _, args in f.calls()))

    def test_missing_saved_node_blocks_discovery_and_configuration(self):
        f = self.fixture
        before = f.path.read_bytes()
        f.env['TOPOLOGY_UNREACHABLE'] = '1'
        result = f.run('topology', 'detect', '--json')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        document = json.loads(result.stdout)
        self.assertEqual(document['result'], 'incomplete')
        self.assertEqual(document['saved_membership']['missing'][0]['node_id'], 'fixture-node-1')
        # A member that did not answer is reported in the document, with exit 1.
        self.assertEqual(result.returncode, 1, result.stderr)
        assert_document_kind(self, 'topology.detect', document)
        result = f.run('topology', 'configure', '--yes')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('Missing confirmed node: fixture-rank-1 (position 1)', ' '.join(result.stdout.split()))
        self.assertEqual(f.path.read_bytes(), before)

    def test_invalid_saved_state_allows_diagnostic_discovery_but_not_overwrite(self):
        f = self.fixture; f.path.write_text('{broken')
        result = f.run('topology', 'detect', '--json')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(json.loads(result.stdout)['saved_membership']['issues'])
        self.assertEqual(f.path.read_text(), '{broken')

    def test_unusable_enrolled_ssh_config_never_falls_back_to_other_trust(self):
        f = self.fixture; f.config.unlink()
        result = f.run('topology', 'detect', '--json')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)['result'], 'incomplete')
        self.assertIn('Saved SSH configuration is unusable', result.stdout)
        self.assertFalse(any(tool == 'ssh' for tool, _ in f.calls()))

    def test_configure_requires_confirmation_and_preserves_active_service_guard(self):
        f = self.fixture; before = f.path.read_bytes()
        result = f.run('topology', 'configure')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(f.calls(), [])
        f.env['TOPOLOGY_ACTIVE'] = '1'
        result = f.run('topology', 'configure', '--yes')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(f.path.read_bytes(), before)

    def test_idle_guard_visits_every_node_when_ssh_reads_standard_input(self):
        for count in (2, 3, 4):
            root = self.fixture.root / f'mesh-{count}'
            root.mkdir()
            f = Fixture(root, nodes=count)
            # OpenSSH forwards stdin to its remote command by default.
            ssh = root / 'ssh-with-stdin'
            ssh.write_text('#!/bin/sh\ncat >/dev/null\nexec "$TOPOLOGY_FIXTURE/bin/ssh" "$@"\n')
            ssh.chmod(0o755)
            docker = root / 'docker-with-stdin'
            docker.write_text('#!/bin/sh\ncat >/dev/null\nexec "$TOPOLOGY_FIXTURE/bin/docker" "$@"\n')
            docker.chmod(0o755)
            for failure in (None, 'TOPOLOGY_ACTIVE', 'TOPOLOGY_UNREACHABLE'):
                with self.subTest(nodes=count, failure=failure):
                    f.log.unlink(missing_ok=True)
                    env = dict(f.env, PULSAR_SSH=str(ssh), PULSAR_DOCKER=str(docker))
                    if failure:
                        env[failure] = str(count - 1)
                    result = subprocess.run(
                        ['bash', '-c', '. scripts/lib.sh; require_topology_rewrite_idle "$CLUSTER_TOPOLOGY_FILE"'],
                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=10)
                    hosts = [args[args.index('--') + 1] for tool, args in f.calls() if tool == 'ssh']
                    self.assertEqual(hosts, [f'alias-{rank}' for rank in range(1, count)])
                    if failure:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(f'rank {count - 1}', result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)

    def test_explicit_configuration_saves_but_does_not_enroll_trust(self):
        f = self.fixture
        result = f.run('topology', 'configure', '--yes')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(f.path.read_text())['schema_version'], 1)
        self.assertEqual(len(json.loads(f.path.read_text())['nodes']), 2)
        self.assertFalse(any(tool == 'docker' and args[:1] != ['ps'] for tool, args in f.calls()))

    def test_read_commands_reject_mutating_flags_and_legacy_utilities_still_work(self):
        f = self.fixture
        for action in ('show', 'check', 'detect'):
            result = f.run('topology', action, '--yes')
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(f.calls(), [])
        self.assertEqual(f.run('topology', 'validate', str(f.path)).returncode, 0)

    def interactive(self, args, responses, expected_prompt, *, rows=24):
        f = self.fixture
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, int(f.env['COLUMNS']), 0, 0))
        process = subprocess.Popen([str(ROOT/'pulsar'), *args], env=f.env, stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        # A loaded CI runner takes several times longer than a workstation.
        output = b''; deadline = time.monotonic()+60
        try:
            while time.monotonic() < deadline:
                if select.select([master], [], [], .1)[0]:
                    try: chunk = os.read(master, 65536)
                    except OSError: break
                    if not chunk: break
                    output += chunk
                    if responses and expected_prompt.encode() in output:
                        os.write(master, responses.encode()); responses = ''
                if process.poll() is not None: break
            process.wait(timeout=max(2, deadline-time.monotonic()))
        finally:
            if process.poll() is None: process.kill(); process.wait()
        return process.returncode, output.decode(errors='replace')

    def use_gum(self, **answers):
        """Draw menus and confirmations with the fake Gum on the test terminal."""
        self.fixture.env.update(TERM='xterm-256color', GUM_BIN=str(self.fixture.root/'bin/gum'), **answers)

    def gum_prompts(self, kind):
        """Headers of Gum menus or questions of Gum confirmations, in order, each as one line.

        The fixture's terminal is 48 columns wide by default, and
        scripts/ui.sh wraps a title or question wider than that between words, so
        the rows are joined again; a menu header's last row is the key hint."""
        return [' '.join((args[args.index('--header')+1].rsplit('\n', 1)[0] if kind == 'choose' else args[-1]).split())
                for tool, args in self.fixture.calls() if tool == 'gum' and args[:1] == [kind]]

    def probes(self):
        return [tool for tool, _ in self.fixture.calls() if tool != 'gum']

    def test_menu_back_does_not_probe_and_cancel_does_not_save(self):
        f = self.fixture
        self.use_gum(TOPOLOGY_GUM_CHOICE='5', TOPOLOGY_CONFIRM_RC='1')
        result, output = self.interactive(['topology', 'menu'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(self.gum_prompts('choose'), ['Cluster topology'])
        self.assertEqual(self.probes(), [])
        before = f.path.read_bytes()
        result, output = self.interactive(['topology', 'configure'], '', '')
        self.assertEqual(result, 0, output); self.assertEqual(f.path.read_bytes(), before)
        self.assertEqual(self.gum_prompts('confirm'), ['Save cluster membership with 2 machines?'])

    def test_saved_membership_opens_in_the_pager_without_probing(self):
        f = self.fixture
        self.use_gum(TOPOLOGY_GUM_CHOICE='0,5')
        result, output = self.interactive(['topology', 'menu'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(self.probes(), [])
        self.assertEqual(self.gum_prompts('choose'), ['Cluster topology', 'Cluster topology'])
        self.assertIn('fixture-rank-1', (f.root/'pager.txt').read_text())
        # The frame is drawn on entry and not again while membership is unchanged.
        self.assertEqual(output.count('Saved membership (no probes)'), 1)

    def test_home_shows_saved_membership_before_ssh_setup_without_probing(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fixture = f = Fixture(root, enrolled=False)
        before = f.path.read_bytes()
        self.use_gum(TOPOLOGY_GUM_HOME='2,esc', TOPOLOGY_GUM_HELP='esc')
        result, output = self.interactive([], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(self.gum_prompts('choose'), ['Pulsar Inference Stack'] * 2)
        self.assertEqual(self.gum_prompts('confirm'), [])
        self.assertEqual(self.probes(), [])
        page = (root/'pager.txt').read_text()
        self.assertIn('Cluster topology: saved', page)
        self.assertIn('fixture-rank-1 (position 1)', page)
        self.assertEqual(f.path.read_bytes(), before)
        self.assertFalse(f.config.exists())

    def test_menus_without_gum_name_commands_and_do_not_probe(self):
        f = self.fixture  # TERM=dumb: Gum cannot draw
        for args, expected in ((['topology', 'menu'], 'the topology menu'), (['topology', 'setup'], 'guided setup')):
            result, output = self.interactive(args, '', '')
            self.assertEqual(result, 2, output)
            self.assertIn(f'error: {expected} needs an interactive terminal with Gum. Run the same steps as '
                          'commands:', ' '.join(output.split()))
            self.assertIn('./pulsar topology ', output)
        before = f.path.read_bytes()
        result, output = self.interactive(['topology', 'configure'], '', '')
        self.assertNotEqual(result, 0, output)
        self.assertIn('pulsar topology configure --yes', ' '.join(output.split()))
        self.assertEqual(f.calls(), [])
        self.assertEqual(f.path.read_bytes(), before)

    def test_manage_machines_shows_saved_membership_without_opening_a_probe(self):
        from tests.test_cluster_menu import FORBIDDEN
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_GUM_HOME="4,6", TOPOLOGY_GUM_CLUSTER="2,5", TOPOLOGY_GUM_CHOICE="0,8",
                     PULSAR_COLD_ROOT=str(f.root), COLUMNS="96")
        result, output = self.interactive(["gum"], "", "")
        self.assertEqual(result, 0, output)
        path = "Home › Cluster › Manage machines"
        self.assertEqual(self.gum_prompts("choose"), ["Pulsar Inference Stack", "Home › Cluster", path, path,
                                                      "Home › Cluster", "Pulsar Inference Stack"])
        labels = self.menu_choices()[path]
        self.assertEqual(labels, ["Show saved machines", "Check machines and network", "Discover machines…",
                                  "Look for a machine by address…", "Review membership changes…", "Check SSH identities",
                                  "Record SSH identities…", "Run guided setup…", "Back"])
        for label in labels:
            self.assertIsNone(FORBIDDEN.search(label))
        self.assertIn("fixture-rank-0", output)
        self.assertEqual(self.probes(), [])
        self.assertEqual(self.gum_prompts("confirm"), [])
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_a_machine_address_only_enters_the_discovery_review(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_GUM_HOME="4,6", TOPOLOGY_GUM_CLUSTER="2,esc", TOPOLOGY_GUM_CHOICE="3,esc",
                     TOPOLOGY_GUM_INPUT="alias-1", TOPOLOGY_GUM_REVIEW="esc",
                     PULSAR_COLD_ROOT=str(f.root), COLUMNS="110")
        result, output = self.interactive(["gum"], "", "")
        self.assertEqual(result, 0, output)
        path = "Home › Cluster › Manage machines › Review discovered machines"
        labels = self.menu_choices()[path]
        self.assertEqual(labels, ["Review membership", "Look for a machine by address…", "Remove an added address…",
                                  "Retry discovery", "SSH help", "Back", "Home"])
        self.assertIn("Added: alias-1", output)
        self.assertEqual(self.gum_prompts("confirm"), [])
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_declined_membership_review_returns_to_its_caller_without_enrolling(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_GUM_HOME="4,6", TOPOLOGY_GUM_CLUSTER="2,esc", TOPOLOGY_GUM_CHOICE="3,4,esc",
                     TOPOLOGY_GUM_INPUT="alias-1", TOPOLOGY_GUM_REVIEW="0,esc", TOPOLOGY_CONFIRM_RC="1",
                     PULSAR_COLD_ROOT=str(f.root), COLUMNS="110")
        result, output = self.interactive(["gum"], "", "")
        self.assertEqual(result, 0, output)
        path = "Home › Cluster › Manage machines"
        review = path + " › Review discovered machines"
        self.assertEqual(self.gum_prompts("choose"), ["Pulsar Inference Stack", "Home › Cluster", path, review,
                                                      review, path, path, "Home › Cluster", "Pulsar Inference Stack"])
        membership = ("Save cluster membership with 2 machines? Include fixture-rank-0, fixture-rank-1. "
                      "Keep model files. Record SSH identities separately before serving.")
        self.assertEqual(self.gum_prompts("confirm"), [membership] * 2)
        self.assertEqual(output.count("Added: alias-1"), 2)
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_interrupt_while_entering_an_address_does_not_discover_or_save(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_GUM_HOME="4,6", TOPOLOGY_GUM_CLUSTER="2,esc", TOPOLOGY_GUM_CHOICE="3,esc",
                     TOPOLOGY_GUM_INPUT="ctrl-c", PULSAR_COLD_ROOT=str(f.root))
        result, output = self.interactive(["gum"], "", "")
        self.assertEqual(result, 130, output)
        self.assertEqual(self.probes(), [])
        self.assertEqual(self.gum_prompts("confirm"), [])
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_bare_entry_and_read_only_catalog_use_local_records_only(self):
        for state, rows in (("configured", 24), ("missing", 24), ("invalid", 24), ("missing", 10), ("invalid", 10)):
            with self.subTest(state=state, rows=rows):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                if state == "missing":
                    f.path.rename(f.root / "unused.json")
                elif state == "invalid":
                    f.path.write_text("{broken")
                # Run the real launcher, release catalog and selected recipe.
                # Only Gum and machine commands are test doubles.
                self.use_gum(TOPOLOGY_GUM_HOME="esc" if state == "configured" else "1,esc",
                             TOPOLOGY_GUM_CHOICE="3,esc", PULSAR_COLD_ROOT=str(f.root), COLUMNS="120")
                code, output = self.interactive([], "", "", rows=rows)
                self.assertEqual(code, 0, output)
                self.assertEqual(self.probes(), [])
                self.assertFalse(self.gum_prompts("confirm"))
                for name in ("PULSAR_SERVICE_INVENTORY_FILE", "PULSAR_STORAGE_BUDGET_FILE"):
                    self.assertFalse(Path(f.env[name]).exists())
                home = "Pulsar Inference Stack"
                headers = self.gum_prompts("choose")
                if state == "configured":
                    self.assertEqual(headers, [home])
                    continue
                listing = "Home › Browse catalog (read-only)"
                if rows == 10:
                    listing += " · ↑ to filters"
                self.assertEqual(headers[:2], [home, listing])
                self.assertEqual(headers[3:], [listing, home])
                self.assertTrue(headers[2].startswith("Home › Browse catalog › "), headers)
                self.assertTrue(headers[2].endswith(" (read-only)"), headers)
                menus = self.menu_choices()
                self.assertIn("Status labels", menus[listing])
                if rows == 24:
                    # Separate Back when there is room, without adding another choice.
                    self.assertEqual(menus[headers[2]], ["View recipe", "Published results", "Compare recipes…\n", "Back"])
                else:
                    self.assertEqual(menus[headers[2]], ["View recipe", "Published results", "Compare recipes…", "Back"])

    def test_gum_root_entry_and_back_does_not_probe(self):
        f = self.fixture
        f.env.pop('NO_COLOR', None)
        # Inspect the machine menu, return through Cluster and visit Help.
        for width in ("48", "96"):
            with self.subTest(width=width):
                (f.root/'calls.jsonl').unlink(missing_ok=True)
                self.use_gum(TOPOLOGY_GUM_HOME='4,5,6', TOPOLOGY_GUM_CLUSTER='2,5', TOPOLOGY_GUM_HELP='6',
                             TOPOLOGY_GUM_CHOICE='8,esc', PULSAR_COLD_ROOT=str(f.root), COLUMNS=width)
                result, output = self.interactive(['gum'], '', '')
                self.assertEqual(result, 0, output)
                self.assertEqual(self.gum_prompts('choose'),
                                 ['Pulsar Inference Stack', 'Home › Cluster', 'Home › Cluster › Manage machines',
                                  'Home › Cluster', 'Pulsar Inference Stack', 'Home › Help and troubleshooting',
                                  'Pulsar Inference Stack'])
                # Opening Cluster reads saved membership without contacting machines.
                if width == "48":
                    self.assertIn('fixture-rank-0,\r\n           fixture-rank-1', output)
                else:
                    self.assertIn('fixture-rank-0, fixture-rank-1', output)
                self.assertEqual(self.probes(), [])

    def test_home_from_change_membership_skips_the_parents_and_probes_nothing(self):
        f = self.fixture
        before = f.path.read_bytes()
        # A caller can still embed the topology command. Check its Home return separately.
        self.use_gum(PULSAR_MENU_PARENT='Home › Cluster', TOPOLOGY_GUM_CHOICE='4,5',
                     TOPOLOGY_GUM_CHANGE='4', COLUMNS='128')
        result, output = self.interactive(['topology', 'menu'], '', '')
        self.assertEqual(result, 90, output)
        topology = 'Home › Cluster › Cluster topology'
        self.assertEqual(self.gum_prompts('choose'), [topology, f'{topology} › Change membership'])
        self.assertEqual(self.probes(), [])
        self.assertEqual(self.gum_prompts('confirm'), [])
        self.assertEqual(f.path.read_bytes(), before)

    def summary(self, fixture):
        """The topology menu's frame for FIXTURE's saved membership."""
        shown = fixture.run('topology', 'show', '--json')
        result = subprocess.run([sys.executable, str(ROOT/'scripts/topology_actions.py'), 'summary', '-'],
                                input=shown.stdout, env=fixture.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], 'Saved membership (no probes)')
        self.assertLessEqual(max(map(len, result.stdout.splitlines())), 48)
        return ' '.join(result.stdout.split())

    def test_menu_frame_summarizes_saved_membership_without_probes(self):
        f = self.fixture
        text = self.summary(f)
        self.assertIn('Nodes fixture-rank-0, fixture-rank-1', text)
        self.assertIn('Membership saved from a discovery less than a minute ago', text)
        self.assertIn('SSH trust enrolled from host keys read less than a minute ago', text)
        for nodes in (1, 2):
            with self.subTest(unenrolled=nodes), tempfile.TemporaryDirectory() as temporary:
                # One node still needs enrollment: topology check blocks without it.
                text = self.summary(Fixture(Path(temporary), nodes=nodes, enrolled=False))
                self.assertIn('SSH trust not enrolled; choose Change membership… → Enroll SSH trust', text)
        f.path.write_text('{broken')
        # Configure cannot replace invalid saved state, so it is not offered as the fix;
        # forget is the way out.
        text = self.summary(f)
        self.assertIn('Membership saved but invalid, and setup cannot replace it; inspect it with '
                      'Show saved membership, or start over with ./pulsar topology forget', text)
        self.assertNotIn('Configure', text)
        self.assertNotIn('by hand', text)
        f.path.unlink()
        self.assertIn('Membership not saved; choose Change membership… → First-use setup', self.summary(f))
        self.assertEqual(f.calls(), [])

    def test_saved_age_counts_whole_units_and_admits_unknown_times(self):
        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        for written, expected in (('2026-10-20T11:59:30+00:00', 'less than a minute ago'),
                                  ('2026-10-20T11:59:00Z', '1 minute ago'),
                                  ('2026-10-20T09:00:00+00:00', '3 hours ago'),
                                  ('2026-10-18T12:00:00+00:00', '2 days ago'),
                                  ('2026-10-20T11:00:00', 'at an unknown time'),
                                  ('yesterday', 'at an unknown time'), (None, 'at an unknown time')):
            self.assertEqual(topology_actions.saved_age(written, now), expected)

    def menu_choices(self):
        """Each Gum menu's choices by header, as last drawn."""
        menus = (json.loads(line) for line in (self.fixture.root/'menus.jsonl').read_text().splitlines())
        return {header: [line.split('\t')[0] for line in lines] for header, lines in menus}

    def test_topology_choices_say_what_they_do_and_change_membership_returns(self):
        for answer in ('3', 'esc'):
            with self.subTest(change=answer):
                (self.fixture.root/'calls.jsonl').unlink(missing_ok=True)
                self.use_gum(TOPOLOGY_GUM_CHOICE='4,5', TOPOLOGY_GUM_CHANGE=answer, COLUMNS='80')
                result, output = self.interactive(['topology', 'menu'], '', '')
                self.assertEqual(result, 0, output)
                self.assertEqual(self.gum_prompts('choose'),
                                 ['Cluster topology', 'Change membership', 'Cluster topology'])
                self.assertEqual(self.probes(), [])
        choices = self.menu_choices()
        suffixes = ('(saved, no probes)', '(checks nodes now)', '(asks before saving)')
        self.assertEqual([choice for choice in choices['Cluster topology'] if not choice.endswith(suffixes)],
                         ['Change membership…', 'Back'])
        self.assertEqual(choices['Change membership'], ['First-use setup (asks before saving)',
                         'Configure membership or add a machine (asks before saving)',
                         'Enroll SSH trust (asks before saving)', 'Back'])

    def test_narrow_topology_choices_keep_only_effects_that_fit(self):
        # Gum cuts a long choice at the edge; an effect is shown whole or not at all.
        self.use_gum(TOPOLOGY_GUM_CHOICE='4,5', TOPOLOGY_GUM_CHANGE='3', COLUMNS='44')
        result, output = self.interactive(['topology', 'menu'], '', '')
        self.assertEqual(result, 0, output)
        choices = self.menu_choices()
        self.assertEqual(choices['Cluster topology'], ['Show saved membership (saved, no probes)',
                         'Check saved nodes and fabric', 'Check SSH trust (checks nodes now)',
                         'Detect cluster candidates', 'Change membership…', 'Back'])
        self.assertEqual(choices['Change membership'], ['First-use setup (asks before saving)',
                         'Configure membership or add a machine', 'Enroll SSH trust (asks before saving)', 'Back'])
        self.assertLessEqual(max(map(len, output.replace('\r', '').splitlines())), 44)

    def test_change_membership_routes_setup_and_enrollment(self):
        f = self.fixture
        self.use_gum(TOPOLOGY_GUM_CHOICE='4,5', TOPOLOGY_GUM_CHANGE='0')
        result, output = self.interactive(['topology', 'menu'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(self.gum_prompts('confirm'), [])  # healthy membership: nothing to save
        self.assertFalse(any(tool == 'avahi-browse' for tool, _ in f.calls()))
        self.assertEqual(f.run('topology', 'configure', '--yes').returncode, 0)
        before = f.path.read_bytes()
        f.log.unlink()
        self.use_gum(TOPOLOGY_GUM_CHOICE='4,5', TOPOLOGY_GUM_CHANGE='2', TOPOLOGY_CONFIRM_RC='1')
        result, output = self.interactive(['topology', 'menu'], '', '')
        self.assertEqual(result, 0, output)
        self.assertIn('not enrolled; choose Change membership… → Enroll SSH trust', ' '.join(output.split()))
        self.assertEqual(self.gum_prompts('confirm'), ['Record these SSH identities?'])
        self.assertEqual(f.path.read_bytes(), before)

    def test_machine_identity_review_shows_each_full_fingerprint_and_declines_by_default(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_GUM_HOME="4,6", TOPOLOGY_GUM_CLUSTER="2,esc", TOPOLOGY_GUM_CHOICE="6,esc",
                     TOPOLOGY_CONFIRM_RC="1", COLUMNS="110", PULSAR_COLD_ROOT=str(f.root))
        rc, output = self.interactive(["gum"], "", "")
        self.assertEqual(rc, 0, output)
        page = (f.root / "pager.txt").read_text()
        [question] = self.gum_prompts("confirm")
        [confirm] = [args for tool, args in f.calls() if tool == "gum" and args[:1] == ["confirm"]]
        self.assertIn("--default=false", confirm)
        for node in f.topology["nodes"]:
            self.assertIn(node["hostname"], page)
            self.assertIn(node["hostname"] + " · unchanged", question)
            for key in node["ssh_host_keys"]:
                self.assertIn(key["fingerprint"], page)
                self.assertNotIn(key["public_key"], page + question)
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_incomplete_or_interrupted_identity_review_cannot_save_ssh_trust(self):
        cases = (("empty state", 1), ("no fingerprints", 1), ("question", 130),
                 ("recheck", 130), ("before write", 130))
        for failed, expected in cases:
            with self.subTest(failed=failed):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                before = f.path.read_bytes(), f.config.read_bytes()
                self.use_gum(TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_REVIEW_FAILURE=failed,
                             PULSAR_MENU_PARENT="Home › Cluster › Manage machines")
                code, output = self.interactive(["ssh-trust", "enroll"], "", "")
                self.assertEqual(code, expected, output)
                self.assertEqual(len(self.gum_prompts("confirm")), int(failed in ("recheck", "before write")))
                self.assertEqual((f.path.read_bytes(), f.config.read_bytes()), before)

    def test_enrollment_needs_the_complete_proposal_and_cannot_save_a_changed_one(self):
        other = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())), nodes=1)
        for failed in ("incomplete proposal", "changed proposal"):
            with self.subTest(failed=failed):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                before = f.path.read_bytes(), f.config.read_bytes()
                # Even a valid membership is wrong if it omits a machine.
                (f.root / "incomplete.json").write_bytes(other.path.read_bytes())
                self.use_gum(TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_REVIEW_FAILURE=failed,
                             PULSAR_MENU_PARENT="Home › Cluster › Manage machines")
                code, output = self.interactive(["ssh-trust", "enroll"], "", "")
                self.assertEqual(code, 1, output)
                self.assertEqual(len(self.gum_prompts("confirm")), int(failed == "changed proposal"))
                self.assertEqual((f.path.read_bytes(), f.config.read_bytes()), before)
                self.assertNotIn("Traceback", output)

    def test_setup_cannot_rewrite_membership_or_ssh_during_a_launch(self):
        for args in (["topology", "configure", "--remove-missing"], ["ssh-trust", "enroll"]):
            with self.subTest(args=args):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())),
                                           nodes=3 if args[0] == "topology" else 2)
                before = f.path.read_bytes(), f.config.read_bytes()
                self.use_gum(TOPOLOGY_UNREACHABLE="1" if args[0] == "topology" else "",
                             TOPOLOGY_CONFIRM_RC="0", PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS="0",
                             PULSAR_MENU_PARENT="Home › Cluster › Manage machines")
                lock = f.root / "model-library/lifecycle.lock"
                lock.parent.mkdir(exist_ok=True)
                with lock.open("a") as handle:
                    fcntl.flock(handle, fcntl.LOCK_SH)
                    code, output = self.interactive(args, "", "")
                self.assertEqual(code, 1, output)
                self.assertIn("busy", output)
                self.assertEqual(len(self.gum_prompts("confirm")), 1)
                self.assertEqual((f.path.read_bytes(), f.config.read_bytes()), before)

    def test_enrollment_preserves_a_concurrent_change_during_menu_review(self):
        other = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())), nodes=1, enrolled=False)
        for change in ("membership", "config"):
            with self.subTest(change=change):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                before = f.path.read_bytes(), f.config.read_bytes()
                (f.root / "concurrent-topology.json").write_bytes(other.path.read_bytes())
                self.use_gum(TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_CHANGE_AT_TRUST=change, COLUMNS="110",
                             PULSAR_MENU_PARENT="Home" if change == "config" else "Home › Cluster › Manage machines")
                code, output = self.interactive(["ssh-trust", "enroll"], "", "")
                self.assertEqual(code, 1, output)
                self.assertIn("membership or SSH configuration changed", " ".join(output.split()))
                expected = ((other.path.read_bytes(), before[1]) if change == "membership"
                            else (before[0], b"updated while reviewing"))
                self.assertEqual((f.path.read_bytes(), f.config.read_bytes()), expected)

    def test_service_started_during_confirmation_blocks_save(self):
        f = self.fixture
        before = f.path.read_bytes()
        f.env['TOPOLOGY_ACTIVE_AFTER'] = '4'  # old + proposed two-node idle checks
        self.use_gum(TOPOLOGY_CONFIRM_RC='0')
        result, output = self.interactive(['topology', 'configure'], '', '')
        self.assertNotEqual(result, 0, output)
        self.assertEqual(self.gum_prompts('confirm'), ['Save cluster membership with 2 machines?'])
        self.assertEqual(f.path.read_bytes(), before)

    def test_first_use_requires_enrollment_even_for_one_node(self):
        with tempfile.TemporaryDirectory() as temporary:
            single = Fixture(Path(temporary), nodes=1, enrolled=False)
            result = single.run('topology', 'check', '--json')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('first-use setup', result.stdout)
            result = single.run('ssh-trust', 'enroll', '--yes')
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(single.run('topology', 'check', '--json').returncode, 0)

    def test_setup_refuses_noninteractive_use_and_skips_healthy_enrollment(self):
        f = self.fixture
        result = f.run('topology', 'setup')
        self.assertEqual(result.returncode, 2)
        self.assertIn('error: guided setup needs an interactive terminal with Gum', result.stderr)
        self.assertEqual(f.calls(), [])
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum()
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
        self.assertEqual(self.gum_prompts('confirm'), [])
        self.assertFalse(any(tool == 'avahi-browse' for tool, _ in f.calls()))

    def test_setup_enrolls_missing_trust_only_after_confirmation(self):
        f = self.fixture
        self.assertEqual(f.run('topology', 'configure', '--yes').returncode, 0)
        before = f.path.read_bytes()
        self.use_gum(TOPOLOGY_CONFIRM_RC='1')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertNotEqual(result, 0, output)
        self.assertEqual(self.gum_prompts('confirm'), ['Record these SSH identities?'])
        self.assertEqual(f.path.read_bytes(), before)
        self.use_gum(TOPOLOGY_CONFIRM_RC='0')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(json.loads(f.path.read_text())['schema_version'], 2)
        self.assertEqual(f.run('topology', 'check', '--json').returncode, 0)

    def test_fresh_setup_configures_and_enrolls_in_order_with_separate_confirmations(self):
        f = self.fixture
        f.path.unlink(); f.config.unlink()
        self.use_gum(TOPOLOGY_CONFIRM_RC='0')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(self.gum_prompts('confirm'), ['Save cluster membership with 2 machines?', 'Record these SSH identities?'])
        self.assertEqual(json.loads(f.path.read_text())['schema_version'], 2)
        self.assertEqual(len(json.loads(f.path.read_text())['nodes']), 2)
        self.assertTrue(f.config.is_file())

    def test_setup_shows_its_steps_and_each_machines_prerequisites_without_blocking(self):
        f = self.fixture
        f.path.unlink(); f.config.unlink()
        (f.root/'prerequisites-0.json').write_text(json.dumps(prerequisites_answer(0, login='missing')))
        (f.root/'prerequisites-1.json').write_text(json.dumps(prerequisites_answer(1, hf='missing', login=None,
                                                                                   rsync=False)))
        self.use_gum(TOPOLOGY_CONFIRM_RC='0', COLUMNS='100')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertEqual(result, 0, output)
        text = ' '.join(re.sub(r'\x1b\[[0-9;]*m', '', output).split())
        steps = ['Step 1 of 5 · This machine', 'Step 2 of 5 · Find the machines', 'Step 3 of 5 · Check each machine',
                 'Step 4 of 5 · Save', 'Step 5 of 5 · Identities', 'Still to fix']
        self.assertEqual([text.index(step) for step in steps], sorted(text.index(step) for step in steps))
        step1 = text.split(steps[0], 1)[1].split(steps[1], 1)[0]
        self.assertIn('fixture-rank-0 (this machine) Docker and GPU access ✓ · RoCE links ✓ Python 3.12.3 ✓ · flock ✓ · rsync ✓ · '
                      'hf CLI ✓', step1)
        self.assertIn('WARN hf is not logged in to the Hub on this machine; public models download without a login.', step1)
        step3 = text.split(steps[2], 1)[1].split(steps[3], 1)[0]
        self.assertIn('fixture-rank-1 Docker and GPU ✓ · links to every machine it is cabled to ✓', step3)
        self.assertIn('FAIL rsync not found; install rsync on this machine', step3)
        self.assertIn('WARN hf CLI not found, so models cannot be downloaded to this machine; it can still serve.', step3)
        # Before they are members they are machines; discovery's own output is unchanged.
        self.assertNotIn('this node', step1 + step3)
        # A missing prerequisite never blocks saving; the closing summary lists what is left.
        self.assertEqual(self.gum_prompts('confirm'), ['Save cluster membership with 2 machines?',
                                                       'Record these SSH identities?'])
        self.assertEqual(len(json.loads(f.path.read_text())['nodes']), 2)
        summary = text.split('Still to fix', 1)[1]
        self.assertIn('FAIL fixture-rank-1: rsync not found', summary)
        self.assertIn('Warnings do not stop serving', summary)
        # Design rule 1: the setup review's choices use no low-level term.
        from tests.test_cluster_menu import FORBIDDEN
        review = self.menu_choices()['Review discovered machines']
        self.assertIn('Continue to membership review', review)
        self.assertEqual([label for label in review if FORBIDDEN.search(label)], [])
        # Step 3 asks with discovery's strict SSH policy, never accepting a host key.
        asked = [args for tool, args in f.calls() if tool == 'ssh' and '--prerequisites-only' in args[-1]]
        self.assertEqual(len(asked), 1)
        self.assertIn('StrictHostKeyChecking=yes', asked[0])
        self.assertNotIn('StrictHostKeyChecking=accept-new', asked[0])

    def test_setup_distinguishes_remote_machines_with_the_same_hostname_in_checks_and_summary(self):
        probes = [node_probe(0), dict(node_probe(1), hostname="shared"), dict(node_probe(2), hostname="shared")]
        f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())), probes=probes, enrolled=False)
        f.path.unlink()
        for rank in (1, 2):
            answer = dict(prerequisites_answer(rank, rsync=rank == 2), hostname="shared")
            (f.root / f"prerequisites-{rank}.json").write_text(json.dumps(answer))
        self.use_gum(TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_GUM_COMPLETE="esc", COLUMNS="80",
                     PULSAR_MENU_PARENT="Home › Set up this cluster")
        result, output = self.interactive(["topology", "setup", "--candidate", "alias-1", "--candidate", "alias-2"],
                                          "", "", rows=12)
        self.assertEqual(result, 0, output)
        text = " ".join(re.sub(r'\x1b\[[0-9;]*m', '', output).split())
        step3 = text.split("Step 3 of 5", 1)[1].split("Step 4 of 5", 1)[0]
        first, second = "shared (fixture-node-1)", "shared (fixture-node-2)"
        self.assertLess(step3.index(first), step3.index(second))
        self.assertIn("FAIL rsync not found", step3.split(first, 1)[1].split(second, 1)[0])
        self.assertIn("rsync ✓", step3.split(second, 1)[1])
        self.assertIn(f"FAIL {first}: rsync not found", text.split("Still to fix", 1)[1])
        membership, identities = self.gum_prompts("confirm")
        for question in (membership, identities):
            self.assertIn(first, question)
            self.assertIn(second, question)

    def test_a_machine_that_cannot_be_a_member_or_did_not_answer_says_so_with_its_fix(self):
        import io
        sys.path.insert(0, str(ROOT))
        from scripts import setup_steps
        from scripts.terminal_format import TerminalWriter
        findings = Path(self.fixture.root)/'findings'
        out = io.StringIO()
        probe = {**node_probe(0), 'qualified': False, 'reject_reasons': ['Docker NVIDIA runtime missing']}
        setup_steps.machine('fallback-name', probe, None, discovered=False, findings=findings,
                            out=TerminalWriter(width=60, stream=out), this_machine=True)
        text = ' '.join(out.getvalue().split())
        self.assertTrue(text.startswith('fixture-rank-0 (this machine) FAIL Docker NVIDIA runtime missing; this '
                                        'machine cannot be a member until it is fixed'), text)
        self.assertIn('WARN prerequisites not checked: the machine did not answer the check', text)
        self.assertTrue(all(len(line) <= 60 for line in out.getvalue().splitlines()))
        out = io.StringIO()
        setup_steps.summary(findings, TerminalWriter(width=60, stream=out))
        self.assertEqual(out.getvalue().count('fixture-rank-0:'), 2)

    def test_setup_reuses_saved_membership_and_says_which_steps_it_skips(self):
        f = self.fixture
        self.assertEqual(f.run('topology', 'configure', '--yes').returncode, 0)
        self.use_gum(TOPOLOGY_CONFIRM_RC='0', COLUMNS='100')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 0, output)
        text = ' '.join(re.sub(r'\x1b\[[0-9;]*m', '', output).split())
        self.assertIn('Step 1 of 5 · This machine', text)
        self.assertIn('Steps 2 to 4: membership is already saved, so setup uses it and adds no machine.', text)
        self.assertNotIn('Step 3 of 5', text)
        self.assertIn('Step 5 of 5 · Identities', text)
        self.assertIn('Still to fix Nothing: every machine has its prerequisites.', text)
        self.assertEqual(self.gum_prompts('confirm'), ['Record these SSH identities?'])

    def test_home_after_cancellation_before_and_after_saving_membership(self):
        f = self.fixture
        f.path.unlink(); f.config.unlink()
        f.env.pop('NO_COLOR', None)
        # Save two machines but decline SSH enrollment. The next visit
        # records only the identities and reaches configured Home.
        self.use_gum(TOPOLOGY_GUM_HOME='0,0,0,esc', TOPOLOGY_GUM_REVIEW='esc,1,0', TOPOLOGY_GUM_INPUT='alias-1',
                     TOPOLOGY_CONFIRM_RC='0,1,0', TOPOLOGY_GUM_COMPLETE='esc', PULSAR_SETUP_ROOT=str(f.root))
        result, output = self.interactive(['gum'], '', '')
        self.assertEqual(result, 0, output)
        menus = (json.loads(line) for line in (f.root/'menus.jsonl').read_text().splitlines())
        homes = [[line.split('\t')[0].rstrip('\n') for line in lines] for header, lines in menus if header == 'Pulsar Inference Stack']
        self.assertEqual([rows[0] for rows in homes], ['Set up this cluster…', 'Set up this cluster…',
                                                       'Complete SSH setup…', 'Serve a model…'])
        self.assertEqual(['View saved cluster information' in rows for rows in homes], [False, False, True, False])
        identity = ("Record these SSH identities? fixture-rank-0 · new fixture-rank-1 · new "
                    "Save the verified identities and SSH endpoints. Membership stays the same.")
        membership = ("Save cluster membership with 2 machines? Include fixture-rank-0, fixture-rank-1. "
                      "Keep model files. Record SSH identities separately before serving.")
        self.assertEqual(self.gum_prompts('confirm'), [membership, identity, identity])
        self.assertTrue(json.loads(f.path.read_text())['validation']['ssh_identity_enrolled'])
        self.assertTrue(f.config.is_file())
        [result_path] = [p for p in self.gum_prompts("choose") if p.endswith(" › Setup complete")]
        self.assertEqual(result_path, "Home › Complete SSH setup › Setup complete")
        self.assertEqual(self.menu_choices()[result_path], ["Archive location… (optional)", "Back"])
        menus = (json.loads(line) for line in (f.root / "menus.jsonl").read_text().splitlines())
        discovery = [[line.split("\t")[0] for line in lines] for header, lines in menus
                     if header.endswith(" › Review discovered machines")]
        choices = ["Review membership", "Look for a machine by address…", "Retry discovery", "SSH help", "Back"]
        with_address = [*choices[:2], "Remove an added address…", *choices[2:]]
        self.assertEqual(discovery, [choices, choices, with_address])
        self.assertFalse((f.root / ".env").exists())
        text = " ".join(re.sub(r'\x1b\[[0-9;]*m', '', output).split())
        for number, title in enumerate(("Identify this machine", "Discover and review machines",
                                        "Check machine requirements", "Review and save membership",
                                        "Review and record SSH identities"), 1):
            self.assertIn(f"Step {number} of 5 · {title}", text)

    def test_declining_the_local_identity_keeps_home_available_without_claiming_setup_success(self):
        f = self.fixture
        f.path.unlink()
        f.config.unlink()
        self.use_gum(TOPOLOGY_GUM_HOME="0,esc", TOPOLOGY_GUM_REVIEW="0",
                     TOPOLOGY_CONFIRM_RC="0,1", PULSAR_SETUP_ROOT=str(f.root))
        rc, output = self.interactive(["gum"], "", "")
        self.assertEqual(rc, 0, output)
        self.assertEqual(self.gum_prompts("confirm"), [
            "Save cluster membership with 1 machine? Include fixture-rank-0. "
            "Keep model files. Local serving needs no SSH. Guided setup checks SSH identities separately.",
            "Record these SSH identities? fixture-rank-0 · new "
            "Save the verified identities and SSH endpoints. Membership stays the same.",
        ])
        self.assertEqual(self.menu_choices()["Pulsar Inference Stack"][0], "Serve a model…")
        self.assertIn("Setup step did not complete", output)
        self.assertNotIn("Setup complete", output)
        saved = json.loads(f.path.read_text())
        self.assertEqual(saved["schema_version"], 1)
        self.assertEqual([node["ssh_host"] for node in saved["nodes"]], ["local"])
        self.assertFalse(f.config.exists())

    def test_guided_setup_can_open_the_archive_editor_or_return_without_writing(self):
        from tests.test_cluster_menu import FORBIDDEN
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_GUM_HOME="4,esc", TOPOLOGY_GUM_CLUSTER="2,esc",
                     TOPOLOGY_GUM_CHOICE="7,esc", TOPOLOGY_GUM_COMPLETE="0,esc", TOPOLOGY_GUM_ARCHIVES="esc",
                     COLUMNS="128", PULSAR_SETUP_ROOT=str(f.root))
        result, output = self.interactive(["gum"], "", "")
        self.assertEqual(result, 0, output)
        path = "Home › Cluster › Manage machines › Run guided setup › Setup complete"
        self.assertEqual(self.gum_prompts("choose")[-4:], [path, path + " › Archive storage", path,
                                                           "Pulsar Inference Stack"])
        labels = self.menu_choices()[path]
        self.assertEqual(labels, ["Archive location… (optional)", "Back", "Home"])
        # Home is the navigation action added by the shared menu.
        for label in labels[:-1]:
            self.assertIsNone(FORBIDDEN.search(label))
        self.assertEqual(self.gum_prompts("confirm"), [])
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
        self.assertFalse((f.root / ".env").exists())

    def test_fresh_setup_cancel_never_reaches_enrollment(self):
        f = self.fixture
        f.path.unlink(); f.config.unlink()
        self.use_gum(TOPOLOGY_CONFIRM_RC='1', TOPOLOGY_GUM_REVIEW='0,4')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 1, output)
        self.assertIn('Setup stopped before saving cluster membership.', output)
        self.assertEqual(self.gum_prompts('confirm'), ['Save cluster membership with 1 machine?'])
        self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())

    def test_ctrl_c_at_membership_confirmation_preserves_interrupt_and_saved_files(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_CONFIRM_RC='130')
        result, output = self.interactive(['topology', 'configure'], '', '')
        self.assertEqual(result, 130, output)
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
        self.assertEqual(self.gum_prompts('confirm'), ['Save cluster membership with 2 machines?'])

    def test_ctrl_c_at_enrollment_confirmation_preserves_interrupt_and_saved_files(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_CONFIRM_RC='130')
        result, output = self.interactive(['ssh-trust', 'enroll'], '', '')
        self.assertEqual(result, 130, output)
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
        self.assertEqual(self.gum_prompts('confirm'), ['Record these SSH identities?'])

    def test_interrupted_prerequisite_check_cannot_offer_a_membership_save(self):
        f = self.fixture
        f.path.unlink(); f.config.unlink()
        self.use_gum(TOPOLOGY_CONFIRM_RC="0", PULSAR_MENU_PARENT="Home › Set up this cluster",
                     TOPOLOGY_GUM_COMPLETE="esc")
        wrapper = f.root / "ssh-check"
        wrapper.write_text("""#!/usr/bin/env bash
if [[ $* = *--prerequisites-only* ]]; then exit 130; fi
exec "$TEST_SSH" "$@"
""")
        wrapper.chmod(0o700)
        f.env.update(TEST_SSH=f.env["PULSAR_SSH"], PULSAR_SSH=str(wrapper))
        result, output = self.interactive(["topology", "setup", "--candidate", "alias-1"], "", "")
        self.assertEqual(result, 130, output)
        self.assertEqual(self.gum_prompts("confirm"), [])
        self.assertFalse(f.path.exists())
        self.assertFalse(f.config.exists())

    def test_missing_or_invalid_discovery_never_reports_all_prerequisites_met(self):
        path = self.fixture.root / "incomplete-discovery.json"
        for data in (None, "{}", '{"nodes": []}'):
            with self.subTest(data=data):
                if data is not None:
                    path.write_text(data)
                result = subprocess.run([sys.executable, str(ROOT / "scripts/setup_steps.py"), "machines", str(path)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("Run discovery again before saving", result.stderr)

    def test_fresh_setup_ctrl_c_never_reaches_enrollment(self):
        f = self.fixture
        f.path.unlink(); f.config.unlink()
        self.use_gum(TOPOLOGY_CONFIRM_RC='130')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 130, output)
        self.assertEqual(self.gum_prompts('confirm'), ['Save cluster membership with 1 machine?'])
        self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())

    def test_setup_detects_invalid_or_unready_saved_state_without_replacing_it(self):
        f = self.fixture
        f.path.write_text('{broken')
        before = f.path.read_bytes()
        self.use_gum()
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertNotEqual(result, 0, output)
        self.assertEqual(f.path.read_bytes(), before)
        self.assertIn('diagnostic discovery', output)
        self.assertTrue(any(tool == 'avahi-browse' for tool, _ in f.calls()))

        f.path.write_text(json.dumps(f.topology))
        f.env['TOPOLOGY_PING_RC'] = '1'
        before = f.path.read_bytes()
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertNotEqual(result, 0, output)
        self.assertEqual(f.path.read_bytes(), before)
        self.assertIn('without saving', output)


    def test_setup_refuses_candidates_only_with_valid_membership_and_before_any_probe(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        for args, hosts in ((['--candidate', 'alias-9'], 'alias-9 was'),
                            (['--candidate', 'alias-8', '--candidate', 'alias-9'], 'alias-8, alias-9 were')):
            with self.subTest(args=args):
                # No terminal: the refusal does not depend on Gum.
                result = f.run('topology', 'setup', *args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, '')
                text = ' '.join(result.stderr.split())
                candidates = ' '.join(args)
                self.assertIn(f"error: setup doesn't add machines to saved membership; {hosts} not added.", text)
                self.assertIn(f'To add a machine, run ./pulsar topology configure {candidates}', text)
                self.assertIn('Cluster… → Manage machines… → Look for a machine by address…', text)
                self.assertIn(f'To discover without saving, run ./pulsar topology detect {candidates}', text)
                self.assertNotIn('interactive terminal', text)
        self.assertEqual(f.calls(), [])
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
        # The same refusal on a terminal with Gum: nothing is asked or probed.
        self.use_gum(TOPOLOGY_CONFIRM_RC='0')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-9'], '', '')
        self.assertEqual(result, 2, output)
        self.assertIn('alias-9 was not added', output)
        self.assertEqual(f.calls(), [])
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
        # Invalid saved membership is not refused: its candidates join
        # diagnostic discovery, which never replaces the file.
        f.path.write_text('{broken')
        self.use_gum()
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertNotEqual(result, 0, output)
        self.assertNotEqual(result, 2, output)
        self.assertNotIn('not added', output)
        self.assertIn('diagnostic discovery', output)
        self.assertTrue(any(tool == 'avahi-browse' for tool, _ in f.calls()))
        # The explicit address is part of that discovery.
        self.assertTrue(any(tool == 'ssh' and 'alias-1' in args for tool, args in f.calls()))
        self.assertEqual(f.path.read_text(), '{broken')

    def fresh_fixture(self, nodes=2, enrolled=True):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = Fixture(Path(temporary.name), nodes=nodes, enrolled=enrolled)
        self.fixture.path.unlink()
        self.fixture.config.unlink(missing_ok=True)
        return self.fixture

    def test_setup_adds_repeated_candidates_and_retry_retains_them(self):
        f = self.fresh_fixture(nodes=3)
        mapping = json.loads((f.root/'map.json').read_text())
        mapping['192.0.2.12'] = 2
        (f.root/'map.json').write_text(json.dumps(mapping))
        # With an address added, Remove an added address follows Add.
        self.use_gum(TOPOLOGY_GUM_REVIEW='1,1,3,0',
                     TOPOLOGY_GUM_INPUT='alias-1,192.0.2.12', TOPOLOGY_CONFIRM_RC='0')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 0, output)
        saved = json.loads(f.path.read_text())
        self.assertEqual(len(saved['nodes']), 3)
        self.assertEqual(saved['schema_version'], 2)
        self.assertEqual(self.gum_prompts('confirm'), [
            'Save cluster membership with 3 machines?', 'Record these SSH identities?'])
        calls = f.calls()
        self.assertEqual(sum(tool == 'avahi-browse' for tool, _ in calls), 5)
        addresses = [args[args.index('--')+1] for tool, args in calls if tool == 'ssh']
        self.assertGreaterEqual(addresses.count('192.0.2.12'), 3)
        confirms = [args for tool, args in calls if tool == 'gum' and args[:1] == ['confirm']]
        self.assertTrue(all('--default=false' in args for args in confirms))
        self.assertFalse(any('StrictHostKeyChecking=accept-new' in args for _, args in calls))

    def test_setup_can_explicitly_save_the_smaller_discovered_membership(self):
        f = self.fresh_fixture()
        self.use_gum(TOPOLOGY_CONFIRM_RC='0')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(len(json.loads(f.path.read_text())['nodes']), 1)
        self.assertEqual(self.gum_prompts('confirm'), [
            'Save cluster membership with 1 machine?', 'Record these SSH identities?'])

    def test_review_and_address_cancellation_do_not_save_or_enroll(self):
        cases = [('4', '', 1), ('esc', '', 1), ('ctrl-c', '', 130),
                 ('1,4', 'esc', 1), ('1,4', '', 1), ('1', 'ctrl-c', 130)]
        for review, address, expected in cases:
            with self.subTest(review=review, address=address):
                f = self.fresh_fixture()
                self.use_gum(TOPOLOGY_GUM_REVIEW=review, TOPOLOGY_GUM_INPUT=address)
                result, output = self.interactive(['topology', 'setup'], '', '')
                self.assertEqual(result, expected, output)
                self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())
                self.assertEqual(self.gum_prompts('confirm'), [])
                self.assertEqual(sum(tool == 'avahi-browse' for tool, _ in f.calls()), 1)

    def test_declined_save_keeps_candidates_for_review_and_retry(self):
        f = self.fresh_fixture()
        self.use_gum(TOPOLOGY_CONFIRM_RC='1', TOPOLOGY_GUM_REVIEW='1,0,3,5',
                     TOPOLOGY_GUM_INPUT='alias-1')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 1, output)
        self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())
        self.assertEqual(self.gum_prompts('confirm'),
                         ['Save cluster membership with 2 machines?'])
        self.assertEqual(sum(tool == 'avahi-browse' for tool, _ in f.calls()), 5)
        peers = [args for tool, args in f.calls()
                 if tool == 'ssh' and args[args.index('--')+1] == 'alias-1']
        self.assertGreaterEqual(len(peers), 4)
        self.assertFalse(any('--include-ssh-host-keys' in ' '.join(args) for _, args in f.calls()))

    def test_declined_save_does_not_enroll_concurrently_created_membership(self):
        f = self.fresh_fixture(enrolled=False)
        concurrent = json.dumps(f.topology)
        (f.root/'concurrent-topology.json').write_text(concurrent)
        # The --candidate address is listed as added, so Back follows Remove.
        self.use_gum(TOPOLOGY_CONCURRENT_SAVE='1', TOPOLOGY_CONFIRM_RC='1',
                     TOPOLOGY_GUM_REVIEW='0,5')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertEqual(result, 1, output)
        self.assertEqual(f.path.read_text(), concurrent)
        self.assertFalse(f.config.exists())
        self.assertEqual(self.gum_prompts('confirm'),
                         ['Save cluster membership with 2 machines?'])
        contexts = [json.loads(line)['setup_configure']
                    for line in (f.root/'discovery-context.jsonl').read_text().splitlines()]
        self.assertEqual(contexts, [None, '1', None])
        self.assertFalse(any('--include-ssh-host-keys' in ' '.join(args) for _, args in f.calls()))

    def test_failed_discovery_offers_retry_but_no_continue_to_save(self):
        f = self.fresh_fixture()
        probe = dict(f.probes[0], qualified=False, reject_reasons=['synthetic unavailable platform'])
        Path(f.files[0]).write_text(json.dumps(probe))
        self.use_gum(TOPOLOGY_GUM_REVIEW='1,3')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 1, output)
        self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())
        self.assertEqual(self.gum_prompts('confirm'), [])
        menus = [json.loads(line) for line in (f.root/'menus.jsonl').read_text().splitlines()]
        self.assertEqual(len(menus), 2)
        self.assertTrue(all(not any('Continue' in option for option in options) for _, options in menus))
        self.assertEqual(sum(tool == 'avahi-browse' for tool, _ in f.calls()), 2)

    def test_failed_discovery_from_home_defaults_to_back_even_after_retry(self):
        f = self.fixture
        before = f.path.read_bytes(), f.config.read_bytes()
        probe = dict(f.probes[0], qualified=False, reject_reasons=['synthetic unavailable platform'])
        Path(f.files[0]).write_text(json.dumps(probe))
        self.use_gum(PULSAR_MENU_PARENT='Home › Cluster', _PULSAR_MANAGE_MACHINES='1', COLUMNS='96',
                     TOPOLOGY_GUM_CHOICE='2,esc', TOPOLOGY_GUM_REVIEW='1,3')
        result, output = self.interactive(['topology', 'menu'], '', '')
        self.assertEqual(result, 0, output)
        parent = 'Home › Cluster › Manage machines'
        review = parent + ' › Review discovered machines'
        self.assertEqual(self.gum_prompts('choose'), [parent, review, review, parent])
        self.assertEqual(self.menu_choices()[review][-2:], ['Back', 'Home'])
        menus = [args for tool, args in f.calls() if tool == 'gum' and args[:1] == ['choose']]
        for args in menus[1:3]:
            self.assertIn('--selected=Back', args)
        self.assertEqual(self.gum_prompts('confirm'), [])
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_failed_configuration_returns_to_review_with_candidates(self):
        f = self.fresh_fixture()
        self.use_gum(TOPOLOGY_ACTIVE='1', TOPOLOGY_GUM_REVIEW='0,5')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertEqual(result, 1, output)
        self.assertIn('Configuration did not complete', output)
        self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())
        self.assertEqual(self.gum_prompts('confirm'), [])
        contexts = [json.loads(line)['setup_configure']
                    for line in (f.root/'discovery-context.jsonl').read_text().splitlines()]
        self.assertEqual(contexts, [None, '1', None])
        peers = [args for tool, args in f.calls()
                 if tool == 'ssh' and args[args.index('--')+1] == 'alias-1']
        self.assertGreaterEqual(len(peers), 3)

    # TUI-82: inside the review, detect names the review's own choices; standalone
    # detect keeps its CLI next steps.
    def test_detect_inside_the_review_names_the_review_choices(self):
        f = self.fresh_fixture()
        self.use_gum(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_GUM_REVIEW='5')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertEqual(result, 1, output)
        flattened = ' '.join(output.split())
        self.assertIn('If a GB10 is missing, choose Add a machine by hostname or IP below.', flattened)
        self.assertNotIn('pulsar topology configure', flattened)
        self.assertNotIn('--candidate HOST', flattened)
        standalone = f.run('topology', 'detect', '--candidate', 'alias-1')
        text = ' '.join(standalone.stdout.split())
        self.assertIn('rerun with --candidate HOST', text)
        self.assertIn('Save this membership later with pulsar topology configure.', text)

    def test_discovery_hint_names_the_address_choice_from_home(self):
        f = self.fresh_fixture()
        path = 'Home › Set up this cluster'
        self.use_gum(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_GUM_REVIEW='esc', PULSAR_MENU_PARENT=path, COLUMNS='96')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertEqual(result, 1, output)
        label = 'Look for a machine by address…'
        self.assertIn(label, self.menu_choices()[path + ' › Review discovered machines'])
        self.assertIn(f'If a GB10 is missing, choose {label} below.', ' '.join(output.split()))
        self.assertEqual(self.gum_prompts('confirm'), [])
        self.assertFalse(f.path.exists())

    # TUI-83: the review lists added addresses, removes one on request, and
    # never adds one twice.
    def test_review_lists_removes_and_deduplicates_added_addresses(self):
        f = self.fresh_fixture(nodes=3)
        mapping = json.loads((f.root/'map.json').read_text())
        mapping['192.0.2.12'] = 2
        (f.root/'map.json').write_text(json.dumps(mapping))
        self.use_gum(TOPOLOGY_GUM_REVIEW='1,1,1,2,5', TOPOLOGY_GUM_CHOICE='0',
                     TOPOLOGY_GUM_INPUT='alias-1,alias-1,192.0.2.12')
        result, output = self.interactive(['topology', 'setup'], '', '')
        self.assertEqual(result, 1, output)
        flattened = ' '.join(output.split())
        self.assertIn('alias-1 is already added.', flattened)
        self.assertIn('Added: alias-1, 192.0.2.12', flattened)
        # After the removal only the other address is listed.
        self.assertIn('Added: 192.0.2.12 ', flattened.rsplit('Added: alias-1, 192.0.2.12', 1)[1] + ' ')
        # Gum receives LABEL<tab>VALUE; compare the labels.
        menus = [(header, [option.split('\t')[0] for option in options]) for header, options in
                 (json.loads(line) for line in (f.root/'menus.jsonl').read_text().splitlines())]
        self.assertIn(('Remove which added address?', ['alias-1', '192.0.2.12', 'Back']), menus)
        review = [options for header, options in menus if header == 'Review discovered machines']
        self.assertNotIn('Remove an added address', review[0])
        self.assertIn('Remove an added address', review[1])
        # The duplicate reran nothing: setup, two adds and one removal discover.
        self.assertEqual(sum(tool == 'avahi-browse' for tool, _ in f.calls()), 4)
        self.assertFalse(f.path.exists())

    def test_missing_peer_help_preserves_strict_ssh_and_does_not_guess_cause(self):
        f = self.fresh_fixture()
        self.use_gum(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_GUM_REVIEW='4,3,5')
        result, output = self.interactive(['topology', 'setup', '--candidate', 'alias-1'], '', '')
        self.assertEqual(result, 1, output)
        flattened = ' '.join(output.split())
        self.assertIn('cannot reliably tell these apart', flattened)
        self.assertIn('ssh -o StrictHostKeyChecking=ask HOST', flattened)
        self.assertIn('independently trusted source', flattened)
        self.assertIn('does not establish initial OpenSSH trust', flattened)
        self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())
        ssh = [args for tool, args in f.calls() if tool == 'ssh']
        self.assertTrue(ssh)
        self.assertTrue(all('StrictHostKeyChecking=yes' in args for args in ssh))
        self.assertFalse(any('StrictHostKeyChecking=accept-new' in args for _, args in f.calls()))
        self.assertEqual(self.gum_prompts('confirm'), [])

    def test_existing_membership_add_uses_configure_and_never_auto_enrolls(self):
        for answer in ('0', '1'):
            with self.subTest(save=answer):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                self.fixture = f = Fixture(Path(temporary.name))
                before = f.path.read_bytes(), f.config.read_bytes()
                probe = node_probe(2)
                (f.root/'probe-2.json').write_text(json.dumps(probe))
                mapping = json.loads((f.root/'map.json').read_text())
                mapping['alias-2'] = 2
                (f.root/'map.json').write_text(json.dumps(mapping))
                self.use_gum(TOPOLOGY_GUM_CHOICE='4,5', TOPOLOGY_GUM_CHANGE='1', TOPOLOGY_GUM_REVIEW='1,0',
                             TOPOLOGY_GUM_INPUT='alias-2', TOPOLOGY_CONFIRM_RC=answer)
                result, output = self.interactive(['topology', 'menu'], '', '')
                self.assertEqual(result, 0, output)
                self.assertEqual(self.gum_prompts('confirm'),
                                 ['Save cluster membership with 3 machines?'])
                frames = output.replace('\r', '').count('Saved membership (no probes)')
                if answer == '0':
                    saved = json.loads(f.path.read_text())
                    self.assertEqual(len(saved['nodes']), 3)
                    self.assertEqual(saved['schema_version'], 1)
                    # The frame is drawn again because membership changed.
                    self.assertEqual(frames, 2)
                    self.assertIn('fixture-rank-2', output.rsplit('Saved membership (no probes)', 1)[1])
                else:
                    self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))
                    self.assertEqual(frames, 1)
                self.assertNotIn('topology-bound SSH identity enrolled', output)
                self.assertFalse(any('--include-ssh-host-keys' in ' '.join(args) for _, args in f.calls()))

    def test_only_doctor_asks_nodes_for_their_prerequisites(self):
        # Discovery, the membership check and configure never ask for the
        # prerequisites, so their Hub request never runs there.
        f = self.fixture
        for args in (('topology', 'check', '--json'), ('topology', 'detect', '--json'),
                     ('topology', 'configure', '--yes')):
            f.run(*args)
        self.assertTrue(f.calls())
        self.assertFalse(any('--prerequisites-only' in ' '.join(args) for _, args in f.calls()))
        # The shared probe helper passes the flag to a confirmed node only when asked.
        f.log.unlink()
        script = (f'. {ROOT}/scripts/lib.sh; load_cluster_topology; '
                  'probe_node_json_for_rank 1 --prerequisites-only >/dev/null; probe_node_json_for_rank 1 >/dev/null')
        result = subprocess.run(['bash', '-c', script], env=f.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = [args[-1] for tool, args in f.calls() if tool == 'ssh']
        self.assertEqual(len(commands), 2)
        self.assertTrue(commands[0].startswith('python3 - --ssh-host alias-1 --expected-gpu'), commands[0])
        self.assertTrue(commands[0].endswith(' --prerequisites-only'), commands[0])
        self.assertEqual(commands[1], commands[0][:-len(' --prerequisites-only')])

    def test_node_prerequisites_asks_only_the_named_node_with_the_shared_probe(self):
        # Serve a model… runs it for the node a plan downloads to (D14).
        f = self.fixture
        home = f.root / 'home'
        home.mkdir()
        hf = Path(f.env['PATH'].split(os.pathsep)[0]) / 'hf'
        hf.write_text('#!/usr/bin/env bash\necho "hf $*" >> "$TOPOLOGY_FIXTURE/hf.log"\nexit 1\n')
        hf.chmod(0o755)
        env = dict(f.env, HOME=str(home))
        answer = prerequisites_answer(1, hf='missing', login='unknown')
        (f.root / 'prerequisites-1.json').write_text(json.dumps(answer))
        script = str(ROOT / 'scripts/node-prerequisites.sh')
        nodes = {node['hostname']: node['node_id'] for node in f.topology['nodes']}
        for selector in (nodes['fixture-rank-1'], 'fixture-rank-1'):
            with self.subTest(selector=selector):
                f.log.unlink(missing_ok=True)
                result = subprocess.run(['bash', script, selector], env=env, text=True, capture_output=True,
                                        timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), answer)
                asked = [args for tool, args in f.calls() if tool == 'ssh']
                self.assertEqual(len(asked), 1)
                self.assertIn('alias-1', asked[0])
                self.assertTrue(asked[0][-1].endswith(' --prerequisites-only'), asked[0][-1])
        # This machine is asked locally, without SSH.
        f.log.unlink(missing_ok=True)
        result = subprocess.run(['bash', script, 'fixture-rank-0'], env=env, text=True, capture_output=True,
                                timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), prerequisites_answer(0))
        self.assertEqual([tool for tool, _ in f.calls()], ['python3'])
        self.assertIn('--prerequisites-only', f.calls()[0][1])
        # A machine that is not a member is refused before anything is asked.
        f.log.unlink(missing_ok=True)
        result = subprocess.run(['bash', script, 'fixture-new'], env=env, text=True, capture_output=True,
                                timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('fixture-new is not a node of saved membership', result.stderr)
        self.assertEqual(f.calls(), [])
        # The answers came from the probe doubles: hf itself never ran here.
        self.assertFalse((f.root / 'hf.log').exists())

    # Phase 1.2: every discovery against valid saved membership saves what it saw.
    def changes(self):
        path = self.fixture.root/'state/cluster-changes.json'
        record = json.loads(path.read_text())
        self.assertEqual((record['schema_version'], record['kind']), (1, 'pulsar-cluster-changes'))
        self.assertIsNotNone(datetime.fromisoformat(record['observed_at'].replace('Z', '+00:00')).tzinfo)
        return record

    def add_machine(self, rank, alias=None, probe=None):
        """A qualified machine discovery can reach at ALIAS that is not a member."""
        f = self.fixture
        probe = probe or node_probe(rank)
        (f.root/f'probe-{rank}.json').write_text(json.dumps(probe))
        mapping = json.loads((f.root/'map.json').read_text())
        mapping[alias or f'alias-{rank}'] = rank
        (f.root/'map.json').write_text(json.dumps(mapping))

    def test_unchanged_discovery_saves_an_unchanged_record_without_changing_its_output(self):
        f = self.fixture
        before = f.path.read_bytes()
        result = f.run('topology', 'detect', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.changes()
        self.assertEqual(record['result'], 'unchanged')
        self.assertEqual(record['topology_id'], f.topology['topology_id'])
        self.assertEqual([record[key] for key in ('issues', 'found', 'missing', 'changed', 'untrusted')], [[]] * 5)
        # detect --json carries the same body; nothing else changed.
        document = json.loads(result.stdout)
        self.assertEqual(document['changes_noticed'], {key: value for key, value in record.items()
                                                       if key not in ('schema_version', 'kind', 'observed_at')})
        self.assertEqual(document['membership_changes'], {'added': [], 'removed': [], 'changed': []})
        self.assertEqual(f.path.read_bytes(), before)
        self.assertFalse((ROOT/'.pulsar/cluster-changes.json').exists())

    def test_added_missing_changed_and_untrusted_machines_are_recorded(self):
        f = self.fixture
        self.add_machine(2)
        result = f.run('topology', 'detect', '--json', '--candidate', 'alias-2')
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.changes()
        self.assertEqual(record['result'], 'changed')
        self.assertEqual(record['found'], [{'hostname': 'fixture-rank-2', 'node_id': 'fixture-node-2',
                                            'ssh_host': 'alias-2', 'possible_reinstall': False}])
        # A member's control address and links changed: old against new.
        probe = dict(f.probes[1], control=dict(interface='mgmt1', ip='192.0.2.99'),
                     rdma=[dict(hca='roce1', netdev='fabric1', cidrs=['198.51.100.11/24'])])
        Path(f.files[1]).write_text(json.dumps(probe))
        f.run('topology', 'detect', '--json')
        changed = self.changes()['changed']
        self.assertEqual([row['hostname'] for row in changed], ['fixture-rank-1'])
        self.assertEqual(changed[0]['changes']['control'], {'old': {'interface': 'mgmt0', 'ip': '192.0.2.11'},
                                                            'new': {'interface': 'mgmt1', 'ip': '192.0.2.99'}})
        self.assertEqual(changed[0]['changes']['links']['new'],
                         [{'hca': 'roce1', 'netdev': 'fabric1', 'cidrs': ['198.51.100.11/24']}])
        self.assertNotIn('position', changed[0]['changes'])
        # A member that did not answer, and a candidate SSH does not trust.
        Path(f.files[1]).write_text(json.dumps(f.probes[1]))
        f.env.update(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_UNTRUSTED='host-9.local')
        result = f.run('topology', 'detect', '--json', '--candidate', 'host-9.local')
        self.assertNotEqual(result.returncode, 0)
        record = self.changes()
        self.assertEqual(record['result'], 'changed')
        self.assertEqual(record['missing'], [{'hostname': 'fixture-rank-1', 'node_id': 'fixture-node-1',
                                              'position': 1, 'answered': False}])
        self.assertEqual(record['untrusted'], [{'address': 'host-9.local', 'possible_reinstall': False}])
        self.assertEqual(json.loads(result.stdout)['saved_membership']['missing'][0]['answered'], False)

    def test_untrusted_candidates_alone_do_not_make_a_change(self):
        f = self.fixture
        # A member that answered is never untrusted under its other mDNS names.
        f.env['TOPOLOGY_UNTRUSTED'] = 'printer.local,fixture-rank-1.local,192.0.2.11'
        result = f.run('topology', 'detect', '--candidate', 'printer.local', '--candidate', 'gone.local',
                       '--candidate', 'fixture-rank-1.local', '--candidate', '192.0.2.11')
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.changes()
        self.assertEqual(record['result'], 'unchanged')
        # An address that did not answer at all is not listed: it was never seen.
        self.assertEqual(record['untrusted'], [{'address': 'printer.local', 'possible_reinstall': False}])
        text = ' '.join(result.stdout.split())
        self.assertIn('SSH 4 advertised addresses could not be checked with saved keys', text)
        # The machine SSH here does not trust is listed with the check to run;
        # a member's other names are not.
        self.assertIn('Untrusted printer.local answers, but SSH on this machine does not trust it yet; verify its '
                      'host key with ssh -o StrictHostKeyChecking=ask printer.local, then retry discovery.', text)
        self.assertEqual(text.count('Untrusted '), 1)

    def test_a_reinstalled_machine_is_one_node_gone_and_one_new(self):
        f = self.fixture
        # The member's machine ID changed: the old node did not answer, and a
        # new node answers at its address with its hostname.
        Path(f.files[1]).write_text(json.dumps(dict(f.probes[1], node_id='fixture-node-1-reinstalled')))
        f.run('topology', 'detect', '--json')
        record = self.changes()
        self.assertEqual(record['result'], 'changed')
        self.assertEqual([row['node_id'] for row in record['missing']], ['fixture-node-1'])
        self.assertEqual(record['missing'][0]['answered'], False)
        self.assertEqual(record['found'], [{'hostname': 'fixture-rank-1', 'node_id': 'fixture-node-1-reinstalled',
                                            'ssh_host': 'alias-1', 'possible_reinstall': True}])
        # Reinstalled with new host keys: SSH here refuses it under its mDNS name.
        Path(f.files[1]).write_text(json.dumps(f.probes[1]))
        f.env.update(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_UNTRUSTED='fixture-rank-1.local,192.0.2.11')
        f.run('topology', 'detect', '--candidate', 'fixture-rank-1.local', '--candidate', '192.0.2.11')
        self.assertEqual(self.changes()['untrusted'], [
            {'address': '192.0.2.11', 'possible_reinstall': True},
            {'address': 'fixture-rank-1.local', 'possible_reinstall': True}])

    def test_failed_discovery_is_recorded_as_not_checked(self):
        f = self.fixture
        for mode in ('fabric', 'local', 'access'):
            with self.subTest(mode=mode):
                f.env.pop('TOPOLOGY_PING_RC', None)
                Path(f.files[0]).write_text(json.dumps(f.probes[0]))
                if mode == 'fabric':
                    f.env['TOPOLOGY_PING_RC'] = '1'
                    issue = 'Pairwise RoCE connectivity failed.'
                elif mode == 'local':
                    Path(f.files[0]).write_text(json.dumps(dict(f.probes[0], qualified=False,
                                                                reject_reasons=['synthetic reason'])))
                    issue = 'fixture-rank-0: synthetic reason'
                else:
                    f.config.write_text('# stale\n')
                    issue = 'Saved SSH configuration is unusable.'
                result = f.run('topology', 'detect', '--json')
                self.assertNotEqual(result.returncode, 0)
                record = self.changes()
                self.assertEqual(record['result'], 'not-checked')
                self.assertTrue(record['issues'][0].startswith(issue), record['issues'])
                self.assertEqual(json.loads(result.stdout)['changes_noticed']['result'], 'not-checked')
                if mode != 'fabric':
                    # Nothing was compared, so no member is listed as missing.
                    self.assertEqual(record['missing'], [])

    def test_no_record_without_valid_saved_membership_and_a_save_rewrites_it_unchanged(self):
        f = self.fixture
        path = f.root/'state/cluster-changes.json'
        for contents in (None, '{broken'):
            if contents is None: f.path.unlink()
            else: f.path.write_text(contents)
            f.run('topology', 'detect', '--json')
            self.assertFalse(path.exists())
        f.path.write_text(json.dumps(f.topology))
        self.add_machine(2)
        f.run('topology', 'detect', '--json', '--candidate', 'alias-2')
        self.assertEqual(self.changes()['result'], 'changed')
        result = f.run('topology', 'configure', '--yes', '--candidate', 'alias-2')
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.changes()
        saved = json.loads(f.path.read_text())
        self.assertEqual((record['result'], record['topology_id']), ('unchanged', saved['topology_id']))
        self.assertEqual(record['found'], [])
        # A record that cannot be saved warns and changes nothing else.
        path.unlink(); (f.root/'state/cluster-changes.json').mkdir()
        result = f.run('topology', 'detect', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('the cluster changes noticed was not saved', result.stderr)
        self.assertEqual(json.loads(result.stdout)['changes_noticed']['result'], 'unchanged')

    # Phase 1.3: saving membership without a confirmed node that did not answer.
    def three_nodes(self, enrolled=True):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = Fixture(Path(temporary.name), nodes=3, enrolled=enrolled)
        return self.fixture

    def saved_nodes(self):
        return [(node['rank'], node['node_id']) for node in json.loads(self.fixture.path.read_text())['nodes']]

    def test_without_the_flag_a_missing_node_still_blocks_and_the_refusal_names_it(self):
        f = self.three_nodes()
        before = f.path.read_bytes()
        f.env['TOPOLOGY_UNREACHABLE'] = '1'
        result = f.run('topology', 'configure', '--yes')
        self.assertEqual(result.returncode, 1, result.stdout)
        text = ' '.join(result.stdout.split())
        self.assertIn('Missing confirmed node: fixture-rank-1 (position 1)', text)
        self.assertIn('To save membership without the nodes that did not answer, run '
                      './pulsar topology configure --remove-missing.', text)
        self.assertEqual(f.path.read_bytes(), before)
        # Only configure takes the flag.
        for action in ('detect', 'check', 'show', 'setup'):
            self.assertEqual(f.run('topology', action, '--remove-missing').returncode, 2)
        self.assertEqual(f.path.read_bytes(), before)

    def test_retirement_preview_shows_missing_identity_and_preserves_saved_state(self):
        f = self.three_nodes()
        f.env.update(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_PROBE_UNREACHABLE='1')
        changes = Path(f.env['PULSAR_CLUSTER_CHANGES_FILE'])
        changes.parent.mkdir(parents=True, exist_ok=True)
        changes.write_bytes(b'existing observation')
        before = {path: path.read_bytes() for path in (f.path, f.config, changes)}
        result = f.run('topology', 'configure', '--remove-missing', '--plan')
        self.assertEqual(result.returncode, 0, result.stderr)
        output = ' '.join(result.stdout.split())
        for words in ('PREVIEW ONLY', 'fixture-rank-1 (fixture-node-1)', 'Managed storage impact',
                      'cannot ask fixture-rank-1', 'responding nodes passed'):
            self.assertIn(words, output)
        for phrase in ('SAVE CLUSTER MEMBERSHIP', 'It saves without', 'Left out fixture-rank-1'):
            self.assertNotIn(phrase, output)
        f.env['TOPOLOGY_ACTIVE'] = '2'
        blocked = f.run('topology', 'configure', '--remove-missing', '--plan')
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn('running stack-managed containers', blocked.stderr)
        for flag in ('--yes', '--accept-new-host-keys'):
            invalid = f.run('topology', 'configure', '--remove-missing', '--plan', flag)
            self.assertEqual(invalid.returncode, 2)
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_remove_missing_drops_only_the_node_that_did_not_answer_and_keeps_the_order(self):
        f = self.three_nodes()
        f.env['TOPOLOGY_UNREACHABLE'] = '1'
        result = f.run('topology', 'configure', '--yes', '--remove-missing')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        # The remaining nodes keep their relative order; positions close up.
        self.assertEqual(self.saved_nodes(), [(0, 'fixture-node-0'), (1, 'fixture-node-2')])
        text = ' '.join(result.stdout.split())
        self.assertIn('Left out fixture-rank-1, which did not answer.', text)
        self.assertIn('Pulsar cannot ask fixture-rank-1 whether a Pulsar service runs there. It saves without '
                      'it only because --remove-missing was given.', text)
        # The storage impact names the node that is left out, before the save.
        self.assertIn('Removed nodes fixture-rank-1', text)
        self.assertLess(text.index('Managed storage impact'), text.index('Left out'))
        # The answering nodes were asked for running services, before and after
        # the question; the node left out was asked who it is, and did not answer.
        docker = [args[args.index('--')+1] for tool, args in f.calls()
                  if tool == 'ssh' and args[-1].startswith('docker ps ')]
        self.assertEqual(docker.count('alias-2'), 4)
        self.assertEqual(docker.count('alias-1'), 0)
        identity = [args[args.index('--')+1] for tool, args in f.calls()
                    if tool == 'ssh' and '--identity-only' in args[-1]]
        self.assertEqual(identity, ['alias-1', 'alias-1'])
        self.assertEqual(self.changes()['result'], 'unchanged')

    def test_membership_save_cannot_skip_a_machine_after_confirmation(self):
        for failed, expected in (("partial", 1), ("identity", 130)):
            with self.subTest(failed=failed):
                f = self.three_nodes()
                before = f.path.read_bytes(), f.config.read_bytes()
                self.use_gum(TOPOLOGY_UNREACHABLE="1", TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_REVIEW_FAILURE=failed,
                             PULSAR_MENU_PARENT="Home › Cluster › Manage machines")
                code, output = self.interactive(["topology", "configure", "--remove-missing"], "", "")
                self.assertEqual(code, expected, output)
                self.assertEqual(len(self.gum_prompts("confirm")), 1)
                self.assertEqual((f.path.read_bytes(), f.config.read_bytes()), before)

    def test_remove_missing_asks_a_question_that_names_the_node_and_starts_on_no(self):
        f = self.three_nodes()
        before = f.path.read_bytes()
        self.use_gum(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_CONFIRM_RC='1')
        result, output = self.interactive(['topology', 'configure', '--remove-missing'], '', '')
        self.assertEqual(result, 0, output)
        self.assertEqual(self.gum_prompts('confirm'),
                         ['Save cluster membership with 2 machines, without fixture-rank-1, which did not answer?'])
        confirms = [args for tool, args in f.calls() if tool == 'gum' and args[:1] == ['confirm']]
        self.assertIn('--default=false', confirms[0])
        self.assertEqual(f.path.read_bytes(), before)

    def test_menu_membership_review_names_the_retained_and_unreachable_machines(self):
        f = self.three_nodes()
        before = f.path.read_bytes(), f.config.read_bytes()
        self.use_gum(TOPOLOGY_UNREACHABLE="1", TOPOLOGY_CONFIRM_RC="1", PULSAR_MENU_PARENT="Home")
        rc, output = self.interactive(["topology", "configure", "--remove-missing"], "", "")
        self.assertEqual(rc, 0, output)
        [confirm] = [args for tool, args in f.calls() if tool == "gum" and args[:1] == ["confirm"]]
        self.assertIn("--default=false", confirm)
        [question] = self.gum_prompts("confirm")
        self.assertIn("Include fixture-rank-0, fixture-rank-2.", question)
        self.assertIn("Leave out fixture-rank-1. No response. Services on those machines are unknown.", question)
        self.assertIn("Keep model files. Record SSH identities separately before serving.", question)
        self.assertEqual(before, (f.path.read_bytes(), f.config.read_bytes()))

    def test_duplicate_machine_names_identify_the_exact_membership_change(self):
        from scripts.setup_steps import machine_label
        nodes = [{"hostname": "shared", "node_id": identifier} for identifier in ("remaining", "missing")]
        labels = [machine_label(node, nodes) for node in nodes]
        self.assertEqual(labels, ["shared (remaining)", "shared (missing)"])

    def test_remove_missing_never_drops_a_node_that_answered(self):
        f = self.three_nodes()
        before = f.path.read_bytes()
        # The member answered, but no longer qualifies: it is missing from the
        # proposed membership, yet the flag cannot leave it out.
        Path(f.files[1]).write_text(json.dumps(dict(f.probes[1], qualified=False, reject_reasons=['GPU is missing'])))
        result = f.run('topology', 'configure', '--yes', '--remove-missing')
        self.assertEqual(result.returncode, 1, result.stdout)
        text = ' '.join(result.stdout.split())
        self.assertIn('fixture-rank-1 answered but cannot be a member: GPU is missing. --remove-missing leaves out '
                      'only nodes that did not answer; fix it first.', text)
        self.assertNotIn('run ./pulsar topology configure --remove-missing', text)
        self.assertEqual(f.path.read_bytes(), before)
        # A node that did not answer discovery but answers the service query is
        # not left out either: discovery must see it again first.
        Path(f.files[1]).write_text(json.dumps(f.probes[1]))
        f.env['TOPOLOGY_PROBE_UNREACHABLE'] = '1'
        result = f.run('topology', 'configure', '--yes', '--remove-missing')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('fixture-rank-1 answers now; run discovery again', result.stderr)
        self.assertEqual(f.path.read_bytes(), before)

    def test_remove_missing_saves_a_reinstalled_machine_as_one_node_gone_and_one_new(self):
        # The machine at fixture-rank-1's address answers with a new machine ID.
        # The old node did not answer; the machine that answers is checked for
        # running services like any node, then joins as a new node.
        f = self.three_nodes()
        Path(f.files[1]).write_text(json.dumps(dict(f.probes[1], node_id='fixture-node-1-reinstalled')))
        result = f.run('topology', 'configure', '--yes', '--remove-missing')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        # A new node joins after the saved ones, as any added machine does.
        self.assertEqual(self.saved_nodes(), [(0, 'fixture-node-0'), (1, 'fixture-node-2'),
                                              (2, 'fixture-node-1-reinstalled')])
        self.assertIn('Left out fixture-rank-1, which did not answer.', ' '.join(result.stdout.split()))
        # A service running on the machine that answers there still blocks.
        f = self.three_nodes()
        before = f.path.read_bytes()
        Path(f.files[1]).write_text(json.dumps(dict(f.probes[1], node_id='fixture-node-1-reinstalled')))
        f.env['TOPOLOGY_ACTIVE'] = '1'
        result = f.run('topology', 'configure', '--yes', '--remove-missing')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(f.path.read_bytes(), before)

    def test_remove_missing_refuses_a_machine_that_answers_but_cannot_be_identified(self):
        # fixture-rank-1 did not answer discovery, but something answers at its address.
        # Pulsar cannot ask that machine whether a service runs there, so it does not
        # leave it out: it names the machine and saves nothing.
        cases = (({'TOPOLOGY_UNTRUSTED': 'alias-1'}, 'SSH on this machine does not trust its host key'),
                 ({'TOPOLOGY_SSH_DENIED': 'alias-1'}, 'it refused SSH access from this machine'),
                 ({'TOPOLOGY_SSH_DENIED': 'alias-1', 'TOPOLOGY_SSH_DENIED_METHODS': ''},
                  'it refused SSH access from this machine'),
                 ({'TOPOLOGY_PROBE_UNREACHABLE': '1', 'TOPOLOGY_IDENTITY_FAIL': '1'},
                  'its identity check failed'))
        for env, reason in cases:
            with self.subTest(env=env):
                f = self.three_nodes()
                before = f.path.read_bytes(), f.config.read_bytes()
                f.env.update(env)
                result = f.run('topology', 'configure', '--yes', '--remove-missing')
                self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
                text = ' '.join(result.stderr.split())
                self.assertIn('fixture-rank-1 answers, but', text)
                self.assertIn(reason, text)
                self.assertEqual((f.path.read_bytes(), f.config.read_bytes()), before)
                # Its Docker was never asked, and no other machine was left out.
                docker = [args[args.index('--')+1] for tool, args in f.calls()
                          if tool == 'ssh' and args[-1].startswith('docker ps ')]
                self.assertNotIn('alias-1', docker)

    def test_remove_missing_leaves_out_a_machine_ssh_could_not_reach_from_here(self):
        # "Permission denied" from this machine's own connect is no answer from fixture-rank-1.
        f = self.three_nodes()
        f.env['TOPOLOGY_SSH_LOCAL_DENIED'] = 'alias-1'
        result = f.run('topology', 'configure', '--yes', '--remove-missing')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.saved_nodes(), [(0, 'fixture-node-0'), (1, 'fixture-node-2')])
        self.assertIn('Left out fixture-rank-1, which did not answer.', ' '.join(result.stdout.split()))

    def test_remove_missing_keeps_the_running_service_guard_on_nodes_that_answer(self):
        f = self.three_nodes()
        before = f.path.read_bytes()
        f.env.update(TOPOLOGY_UNREACHABLE='1', TOPOLOGY_ACTIVE='2')
        result = f.run('topology', 'configure', '--yes', '--remove-missing')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('has running stack-managed containers', result.stderr)
        self.assertEqual(f.path.read_bytes(), before)
        # A service started during the question still blocks the save.
        f.env.pop('TOPOLOGY_ACTIVE')
        (f.root/'docker-count').unlink(missing_ok=True)
        self.use_gum(TOPOLOGY_ACTIVE_AFTER='4', TOPOLOGY_CONFIRM_RC='0')
        result, output = self.interactive(['topology', 'configure', '--remove-missing'], '', '')
        self.assertNotEqual(result, 0, output)
        self.assertEqual(f.path.read_bytes(), before)

    def test_adding_a_machine_and_a_changed_address_save_when_every_member_answers(self):
        f = self.fixture
        self.add_machine(2)
        result = f.run('topology', 'configure', '--yes', '--candidate', 'alias-2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved_nodes(), [(0, 'fixture-node-0'), (1, 'fixture-node-1'), (2, 'fixture-node-2')])
        probe = dict(f.probes[1], control=dict(interface='mgmt0', ip='192.0.2.99'))
        Path(f.files[1]).write_text(json.dumps(probe))
        result = f.run('topology', 'configure', '--yes', '--candidate', 'alias-2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(f.path.read_text())['nodes'][1]['control']['ip'], '192.0.2.99')

    def test_a_membership_save_drops_every_recorded_ssh_identity(self):
        # Find-out (1.3): a save writes membership without SSH identities, so
        # every node, not only a new one, is enrolled again afterwards.
        f = self.fixture
        enrolled = json.loads(f.path.read_text())
        self.assertTrue(all(node.get('ssh_host_keys') for node in enrolled['nodes']))
        self.add_machine(2)
        self.assertEqual(f.run('topology', 'configure', '--yes', '--candidate', 'alias-2').returncode, 0)
        saved = json.loads(f.path.read_text())
        self.assertEqual(saved['schema_version'], 1)
        self.assertFalse(any(node.get('ssh_host_keys') for node in saved['nodes']))
        result = f.run('ssh-trust', 'enroll', '--yes')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        states = [line.split()[-1] for line in result.stdout.splitlines() if line.strip().startswith('State')]
        self.assertEqual(states, ['new', 'new', 'new'])
        # Enrollment changes the topology ID again (1.6.3: an unchanged changes
        # record is carried forward to it; see the test below).
        self.assertNotEqual(json.loads(f.path.read_text())['topology_id'], saved['topology_id'])

    def test_recording_ssh_identities_keeps_an_unchanged_record_current(self):
        f = self.fixture
        self.assertEqual(f.run('topology', 'configure', '--yes').returncode, 0)
        record = self.changes()
        saved = json.loads(f.path.read_text())
        self.assertEqual((record['result'], record['topology_id']), ('unchanged', saved['topology_id']))
        result = f.run('ssh-trust', 'enroll', '--yes')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        enrolled = json.loads(f.path.read_text())['topology_id']
        self.assertNotEqual(enrolled, saved['topology_id'])
        # Carried forward: the new ID, the same observation and time.
        self.assertEqual(self.changes(), {**record, 'topology_id': enrolled})
        self.assertFalse((ROOT/'.pulsar').exists())

    def test_recording_ssh_identities_leaves_any_other_record_as_it_is(self):
        f = self.fixture
        self.assertEqual(f.run('topology', 'configure', '--yes').returncode, 0)
        path = f.root/'state/cluster-changes.json'
        # A change noticed after the save: a machine that is not a member.
        self.add_machine(2)
        f.run('topology', 'detect', '--json', '--candidate', 'alias-2')
        self.assertEqual(self.changes()['result'], 'changed')
        before = path.read_bytes()
        self.assertEqual(f.run('ssh-trust', 'enroll', '--yes').returncode, 0)
        self.assertEqual(path.read_bytes(), before)
        # An unchanged record that names another membership is left too.
        record = json.loads(before)
        path.write_text(json.dumps({**record, 'result': 'unchanged', 'found': [], 'topology_id': 'a' * 64}))
        before = path.read_bytes()
        self.assertEqual(f.run('ssh-trust', 'enroll', '--yes').returncode, 0)
        self.assertEqual(path.read_bytes(), before)
        # Without the test override nothing is written into the checkout.
        env = dict(f.env); env.pop('PULSAR_CLUSTER_CHANGES_FILE')
        result = subprocess.run([str(ROOT/'pulsar'), 'ssh-trust', 'enroll', '--yes'], env=env, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((ROOT/'.pulsar').exists())

    # Phase 1.4: forget this cluster.
    def cluster_state(self):
        """Saved observations beside the fixture's membership and SSH config."""
        f = self.fixture
        state = f.root/'state'; state.mkdir(exist_ok=True)
        for name in ('service-inventory', 'storage-budget', 'cluster-changes'):
            (state/f'{name}.json').write_text(json.dumps({'fixture': name}))
        (f.root/'model-library').mkdir(exist_ok=True)
        (f.root/'model-library/record.json').write_text('{"kept": true}')
        (f.root/'overlay.json').write_text(json.dumps({'schema_version': 1, 'kind': 'pulsar-deployment-overlay',
            'defaults': {'port': 8000, 'placement': {'node_id': 'fixture-node-1'}}, 'specs': {}}))
        return {path: path.read_bytes() for path in (f.path, f.config, *sorted(state.glob('*.json')))}

    def assert_kept(self, files):
        for path, contents in files.items():
            self.assertEqual(path.read_bytes(), contents, path)
        self.assertFalse((self.fixture.root/'state/cluster-backups').exists())

    def test_forget_plan_lists_what_is_removed_and_kept_and_changes_nothing(self):
        f = self.fixture
        files = self.cluster_state()
        result = f.run('topology', 'forget', '--plan', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual((plan['kind'], plan['result'], plan['membership']), ('pulsar-topology-forget', 'planned', 'saved'))
        self.assertEqual([item['name'] for item in plan['remove']],
                         ['membership', 'ssh-config', 'service-inventory', 'storage-budget', 'cluster-changes'])
        self.assertTrue(all(item['present'] for item in plan['remove']))
        self.assertEqual([item['path'] for item in plan['remove']][:2], [str(f.path), str(f.config)])
        self.assertEqual(plan['services'], [{'hostname': 'fixture-rank-0', 'state': 'none'},
                                            {'hostname': 'fixture-rank-1', 'state': 'none'}])
        # The site overlay can name a node for placement; the plan says which.
        self.assertEqual(plan['overlay']['names'], [{'node_id': 'fixture-node-1', 'hostname': 'fixture-rank-1'}])
        human = f.run('topology', 'forget', '--plan')
        self.assertEqual(human.returncode, 0, human.stderr)
        text = ' '.join(human.stdout.split())
        for words in ('Membership saved: fixture-rank-0, fixture-rank-1',
                      'Services none running on fixture-rank-0 and fixture-rank-1',
                      'Removes Saved membership', 'Generated SSH configuration', 'Cluster changes noticed',
                      "Keeps .env settings", "OpenSSH's own known_hosts",
                      'The site overlay names fixture-rank-1 for placement; it still does after forgetting.',
                      'Result Plan only. No files changed.'):
            self.assertIn(words, text)
        self.assertLessEqual(max(map(len, human.stdout.splitlines())), 48)
        self.assert_kept(files)
        self.assertEqual(set(tool for tool, _ in f.calls()), {'ssh', 'docker'})

    def test_forget_refuses_while_a_service_runs_on_a_node_that_answers(self):
        f = self.fixture
        files = self.cluster_state()
        f.env['TOPOLOGY_ACTIVE'] = '1'
        result = f.run('topology', 'forget', '--yes')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('a Pulsar service runs on fixture-rank-1; stop it first', ' '.join(result.stdout.split()))
        self.assertIn('No files changed.', result.stderr)
        self.assert_kept(files)
        plan = f.run('topology', 'forget', '--plan')
        self.assertEqual(plan.returncode, 0)
        self.assertIn('Forget would refuse while a Pulsar service runs.', ' '.join(plan.stdout.split()))

    def test_forget_backs_up_then_removes_and_setup_starts_again(self):
        f = self.fixture
        files = self.cluster_state()
        # A member that cannot be asked is named and does not block.
        f.env['TOPOLOGY_UNREACHABLE'] = '1'
        result = f.run('topology', 'forget', '--yes')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        text = ' '.join(result.stdout.split())
        self.assertIn('fixture-rank-1 not observed: it could not be asked; it does not block forgetting', text)
        for path in files:
            self.assertFalse(path.exists(), path)
        backups = list((f.root/'state/cluster-backups').iterdir())
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        self.assertRegex(backup.name, r'^forgotten-cluster-\d{8}T\d{6}Z$')
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        self.assertIn(f'Backup{backup}', ''.join(result.stdout.split()))
        listed = json.loads((backup/'forgotten.json').read_text())
        self.assertEqual({item['path'] for item in listed['files']}, {str(path) for path in files})
        # Each copy is named by what the file is, and the list says which copy is which.
        self.assertEqual([item['file'] for item in listed['files']],
                         ['membership', 'ssh-config', 'service-inventory', 'storage-budget', 'cluster-changes'])
        copies = {item['path']: backup/item['file'] for item in listed['files']}
        for path, contents in files.items():
            copy = copies[str(path)]
            self.assertEqual(copy.read_bytes(), contents)
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        # Kept: model-library records and the overlay.
        self.assertEqual((f.root/'model-library/record.json').read_text(), '{"kept": true}')
        self.assertTrue((f.root/'overlay.json').exists())
        self.assertIn('Next ./pulsar topology setup', text)
        # The setup status reads as before first use.
        status = subprocess.run([sys.executable, str(ROOT/'scripts/setup_status.py'), '--format', 'json'],
                                env=f.env, text=True, capture_output=True, timeout=30)
        document = json.loads(status.stdout)
        self.assertEqual((document['topology']['status'], document['next_action'], document['complete']),
                         ('missing', 'set-up-topology', False))
        # A second forget has nothing to do.
        again = f.run('topology', 'forget', '--yes')
        self.assertEqual(again.returncode, 0)
        self.assertIn('Nothing to forget', again.stdout)
        self.assertEqual(len(list((f.root/'state/cluster-backups').iterdir())), 1)

    def test_forget_asks_on_a_terminal_and_needs_yes_off_one(self):
        f = self.fixture
        files = self.cluster_state()
        result = f.run('topology', 'forget')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('./pulsar topology forget --yes', ' '.join(result.stderr.split()))
        self.assertEqual(f.calls(), [])
        self.assert_kept(files)
        self.use_gum(TOPOLOGY_CONFIRM_RC='1')
        code, output = self.interactive(['topology', 'forget'], '', '')
        self.assertEqual(code, 0, output)
        self.assertEqual(self.gum_prompts('confirm'), ["Forget this cluster's saved membership and observations?"])
        confirms = [args for tool, args in f.calls() if tool == 'gum' and args[:1] == ['confirm']]
        self.assertIn('--default=false', confirms[0])
        self.assert_kept(files)
        self.use_gum(TOPOLOGY_CONFIRM_RC='1,0')
        code, output = self.interactive(['topology', 'forget'], '', '')
        self.assertEqual(code, 0, output)
        self.assertFalse(f.path.exists())

    def test_home_forget_reviews_valid_and_invalid_membership_and_defaults_to_cancel(self):
        for invalid in (False, True):
            with self.subTest(invalid=invalid):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                before = self.cluster_state()
                if invalid:
                    f.path.write_text("{broken")
                    before[f.path] = f.path.read_bytes()
                self.use_gum(TOPOLOGY_GUM_HOME="0,esc" if invalid else "4,6", TOPOLOGY_GUM_CLUSTER="4,esc",
                             TOPOLOGY_CONFIRM_RC="1", TOPOLOGY_UNREACHABLE="1", PULSAR_COLD_ROOT=str(f.root),
                             COLUMNS="80")
                rc, output = self.interactive(["gum"], "", "")
                self.assertEqual(rc, 0, output)
                full = (f.root / "pager.txt").read_text()
                for path in before:
                    self.assertIn(str(path), "".join(full.split()))
                [prompt] = self.gum_prompts("confirm")
                expected = "the invalid cluster configuration" if invalid else "fixture-rank-0 and fixture-rank-1"
                self.assertIn(f"Forget {expected} in this checkout?", prompt)
                self.assertIn("Only this machine was checked." if invalid else "Services unknown on fixture-rank-1", prompt)
                for word in ("private backup", "membership", "generated SSH configuration", "service inventory",
                             "storage budget", "observed changes", "Keep model files, archives", "No service stops"):
                    self.assertIn(word, prompt)
                [args] = [args for tool, args in f.calls() if tool == "gum" and args[:1] == ["confirm"]]
                self.assertIn("--default=false", args)
                self.assert_kept(before)

    def test_home_forget_offers_only_reachable_service_checks(self):
        for state in ("saved", "invalid", "started"):
            with self.subTest(state=state):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                files = self.cluster_state()
                if state == "invalid":
                    f.path.write_text("{broken")
                    files[f.path] = f.path.read_bytes()
                active = {"TOPOLOGY_ACTIVE_AFTER": "2"} if state == "started" else {
                    "TOPOLOGY_ACTIVE": "0" if state == "invalid" else "1"}
                self.use_gum(TOPOLOGY_GUM_HOME="0,esc" if state == "invalid" else "4,6", TOPOLOGY_GUM_CLUSTER="4,esc",
                             TOPOLOGY_CONFIRM_RC="0", PULSAR_COLD_ROOT=str(f.root), COLUMNS="80", **active)
                code, output = self.interactive(["gum"], "", "")
                self.assertEqual(code, 0, output)
                combined = (f.root / "pager.txt").read_text() + output
                text = " ".join(re.sub(r'\x1b\[[0-9;]*m', '', combined).split())
                self.assertEqual(len(self.gum_prompts("confirm")), int(state == "started"))
                self.assertNotIn("stop --all", text)
                if state == "saved":
                    self.assertIn("Home → Running services…", text)
                elif state == "invalid":
                    self.assertNotIn("Running services", text)
                    self.assertIn("on this machine with docker ps", text)
                else:
                    self.assertIn("a Pulsar service started during review", text)
                self.assert_kept(files)

    def test_interrupt_during_either_forget_check_preserves_all_records(self):
        for at in (1, 2, 3, 4):
            with self.subTest(at=at):
                self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                before = self.cluster_state()
                self.use_gum(_PULSAR_MENU_FORGET="1", TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_DOCKER_INTERRUPT_AT=str(at))
                rc, output = self.interactive(["topology", "forget"], "", "")
                self.assertEqual(rc, 130, output)
                self.assertEqual(len(self.gum_prompts("confirm")), int(at > 2))
                self.assert_kept(before)

    def test_interrupt_reading_membership_cannot_offer_local_only_forget(self):
        for read in ("rows", "validate-ssh-config"):
            with self.subTest(read=read):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                before = self.cluster_state()
                self.use_gum(TOPOLOGY_GUM_HOME="4,esc", TOPOLOGY_GUM_CLUSTER="4,esc", TOPOLOGY_CONFIRM_RC="0",
                             TOPOLOGY_INTERRUPT_FORGET_READ=read, PULSAR_COLD_ROOT=str(f.root))
                rc, output = self.interactive(["gum"], "", "")
                self.assertEqual(rc, 130, output)
                self.assertFalse(self.gum_prompts("confirm"))
                self.assert_kept(before)

    def test_forget_blocks_incomplete_machine_lists_and_partial_service_replies(self):
        for at in range(5):
            with self.subTest(at=at):
                f = self.fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
                files = self.cluster_state()
                flags = {"TOPOLOGY_PARTIAL_DOCKER_AT": str(at)} if at else {
                    "TOPOLOGY_EMPTY_FORGET_MACHINES": "1", "TOPOLOGY_ACTIVE": "1"}
                self.use_gum(_PULSAR_MENU_FORGET="1", TOPOLOGY_CONFIRM_RC="0", **flags)
                code, output = self.interactive(["topology", "forget"], "", "")
                self.assertEqual(code, 1, output)
                if at:
                    self.assertIn("returned output and failed", " ".join(output.split()))
                else:
                    self.assertIn("the review is unavailable", output)
                    self.assertIn("does not cover", " ".join((f.root / "pager.txt").read_text().split()))
                self.assertEqual(len(self.gum_prompts("confirm")), int(at > 2))
                self.assert_kept(files)

    def test_forget_requires_a_matching_removal_reply_before_reporting_success(self):
        files = self.cluster_state()
        self.use_gum(_PULSAR_MENU_FORGET="1", TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_WRONG_FORGET_REPLY="1")
        code, output = self.interactive(["topology", "forget"], "", "")
        self.assertEqual(code, 1, output)
        self.assertIn("Check the saved membership and private backup", " ".join(output.split()))
        self.assertNotIn("FORGOTTEN", output)
        self.assert_kept(files)

    def test_empty_forget_review_cannot_reach_confirmation(self):
        before = self.cluster_state()
        self.use_gum(_PULSAR_MENU_FORGET="1", TOPOLOGY_CONFIRM_RC="0", TOPOLOGY_EMPTY_FORGET_REVIEW="1")
        rc, output = self.interactive(["topology", "forget"], "", "")
        self.assertEqual(rc, 1, output)
        self.assertIn("review is unavailable", output)
        self.assertFalse(self.gum_prompts("confirm"))
        self.assert_kept(before)

    def test_home_forget_requires_another_review_if_the_service_check_changes(self):
        f = self.fixture
        files = self.cluster_state()
        self.use_gum(TOPOLOGY_GUM_HOME="4,6", TOPOLOGY_GUM_CLUSTER="4,esc", TOPOLOGY_CONFIRM_RC="0",
                     TOPOLOGY_DOCKER_UNAVAILABLE_AFTER="2", PULSAR_COLD_ROOT=str(f.root))
        rc, output = self.interactive(["gum"], "", "")
        self.assertEqual(rc, 0, output)
        self.assertEqual(len(self.gum_prompts("confirm")), 1)
        self.assertIn("the service check changed", " ".join(output.split()))
        self.assert_kept(files)

    def test_home_after_confirmed_forget_returns_to_setup_with_a_private_backup(self):
        f = self.fixture
        before = self.cluster_state()
        self.use_gum(TOPOLOGY_GUM_HOME="4,esc", TOPOLOGY_GUM_CLUSTER="4,esc", TOPOLOGY_CONFIRM_RC="0",
                     PULSAR_COLD_ROOT=str(f.root))
        rc, output = self.interactive(["gum"], "", "")
        self.assertEqual(rc, 0, output)
        self.assertEqual(self.menu_choices()["Pulsar Inference Stack"][0], "Set up this cluster…\n")
        [backup] = (f.root / "state/cluster-backups").iterdir()
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        listed = json.loads((backup / "forgotten.json").read_text())
        self.assertEqual({Path(item["path"]): (backup / item["file"]).read_bytes()
                          for item in listed["files"]}, before)
        self.assertFalse(any(path.exists() for path in before))
        self.assertTrue((f.root / "model-library/record.json").exists())
        self.assertTrue((f.root / "overlay.json").exists())

    def test_forget_asks_the_nodes_again_after_its_question(self):
        f = self.fixture
        files = self.cluster_state()
        # Two nodes are asked before the question; a service starts on the next ask.
        self.use_gum(TOPOLOGY_CONFIRM_RC='0', TOPOLOGY_ACTIVE_AFTER='2')
        code, output = self.interactive(['topology', 'forget'], '', '')
        self.assertEqual(code, 1, output)
        self.assertEqual(self.gum_prompts('confirm'), ["Forget this cluster's saved membership and observations?"])
        self.assertIn('a Pulsar service started on a node that answered', ' '.join(output.split()))
        self.assert_kept(files)
        docker = [tool for tool, args in f.calls() if tool == 'docker' or (tool == 'ssh' and args[-1].startswith('docker ps '))]
        self.assertGreaterEqual(len(docker), 3)

    def test_forget_with_unusable_saved_state_checks_only_this_machine(self):
        for broken in ('membership', 'ssh-config'):
            with self.subTest(broken=broken):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                self.fixture = f = Fixture(Path(temporary.name))
                self.cluster_state()
                (f.path if broken == 'membership' else f.config).write_text('{broken')
                result = f.run('topology', 'forget', '--plan', '--json')
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual(plan['membership'], 'invalid' if broken == 'membership' else 'saved')
                self.assertTrue(plan['checked_only_here'])
                self.assertEqual(len(plan['services']), 1)
                # Never another SSH trust: no node but this one is asked.
                self.assertFalse(any(tool == 'ssh' for tool, _ in f.calls()))
                human = f.run('topology', 'forget', '--yes')
                self.assertEqual(human.returncode, 0, human.stderr + human.stdout)
                self.assertIn('Only this machine was checked', ' '.join(human.stdout.split()))
                self.assertFalse(f.path.exists()); self.assertFalse(f.config.exists())
                self.assertEqual(f.run('topology', 'show', '--json').returncode, 1)

    def test_invalid_membership_names_forget_instead_of_a_hand_repair(self):
        f = self.fixture
        f.path.write_text('{broken')
        result = f.run('topology', 'show')
        text = ' '.join(result.stdout.split())
        self.assertIn('To start over, run ./pulsar topology forget; it keeps a private backup copy.', text)
        self.assertNotIn('by hand', text)

    def test_forget_in_a_test_needs_every_path_named_and_never_removes_a_changed_file(self):
        f = self.fixture
        files = self.cluster_state()
        env = dict(f.env); env.pop('PULSAR_CLUSTER_BACKUP_DIR')
        result = subprocess.run([str(ROOT/'pulsar'), 'topology', 'forget', '--yes'], env=env, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assert_kept(files)
        sys.path.insert(0, str(ROOT))
        from scripts import topology_forget
        with unittest.mock.patch.dict(os.environ, f.env):
            plan = topology_forget.plan(ROOT, f.path, f.config, f.root/'overlay.json')
            f.path.write_text(json.dumps(f.topology) + '\n')
            with self.assertRaisesRegex(ValueError, 'changed since the plan'):
                topology_forget.apply(plan, f.root/'state/cluster-backups')
        self.assertTrue(f.config.exists())
        self.assertFalse((f.root/'state/cluster-backups').exists())

    def test_home_forget_does_not_race_a_launch_after_approval(self):
        f = self.fixture
        files = self.cluster_state()
        self.use_gum(TOPOLOGY_CONFIRM_RC="0", PULSAR_COLD_ROOT=str(f.root), _PULSAR_MENU_FORGET="1",
                     PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS="0")
        with (f.root / "model-library/lifecycle.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            code, output = self.interactive(["topology", "forget"], "", "")
        self.assertEqual(code, 1, output)
        self.assertIn("busy", output)
        self.assertEqual(len(self.gum_prompts("confirm")), 1)
        self.assert_kept(files)

    def test_forget_cannot_claim_unchanged_files_if_the_removal_reply_is_lost(self):
        f = self.fixture
        files = self.cluster_state()
        self.use_gum(TOPOLOGY_CONFIRM_RC="0", PULSAR_COLD_ROOT=str(f.root), _PULSAR_MENU_FORGET="1")
        python = f.root / "mockbin/python3"
        python.parent.mkdir()
        python.write_text('''#!/usr/bin/env bash
if [[ $1 = */topology_forget.py && $2 = apply ]]; then
    "$PY" "$@" || exit $?
    exit 130
fi
exec "$PY" "$@"
''')
        python.chmod(0o755)
        f.env.update(PY=str(f.root / "bin/python3"), PATH=str(python.parent) + os.pathsep + f.env["PATH"])
        code, output = self.interactive(["topology", "forget"], "", "")
        self.assertEqual(code, 130, output)
        self.assertFalse(any(path.exists() for path in files))
        self.assertNotIn("the files are unchanged", output)
        self.assertNotIn("FORGOTTEN", output)
        self.assertIn("Check the saved membership and private backup", " ".join(output.split()))

    def test_forget_cannot_review_names_from_a_different_membership(self):
        from scripts import topology_forget
        f = self.fixture
        files = self.cluster_state()
        membership = topology_forget._membership

        def replaced_after_reading(path):
            status = membership(path)
            files[path] = b'{"replacement": true}'
            path.write_bytes(files[path])
            return status

        with unittest.mock.patch.dict(os.environ, f.env), \
                unittest.mock.patch.object(topology_forget, "_membership", replaced_after_reading):
            with self.assertRaisesRegex(ValueError, "changed since the plan"):
                topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
        self.assert_kept(files)

    def test_forget_validates_all_records_after_acquiring_their_locks(self):
        from scripts import saved_observations, topology_forget
        f = self.fixture
        files = self.cluster_state()
        target = f.root / "state/storage-budget.json"
        with unittest.mock.patch.dict(os.environ, f.env):
            plan = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
        lock = saved_observations.record_lock

        def concurrent_save(path):
            # The previous writer finishes just before Forget acquires the lock.
            if path == target:
                target.write_bytes(b'{"fixture": "new budget"}')
                files[target] = target.read_bytes()
            return lock(path)

        with unittest.mock.patch.object(saved_observations, "record_lock", concurrent_save):
            with self.assertRaisesRegex(ValueError, "changed since the plan"):
                topology_forget.apply(plan, Path(plan["backup_root"]))
        self.assert_kept(files)

    def test_forget_refuses_a_new_record_or_an_inconsistent_backup(self):
        from scripts import topology_forget
        f = self.fixture
        files = self.cluster_state()
        with unittest.mock.patch.dict(os.environ, f.env):
            saved = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
            os.environ["PULSAR_STORAGE_BUDGET_FILE"] = str(f.root / "new.json")
            missing = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
        new = f.root / "new.json"
        new.write_bytes(b'{"fixture": "new budget"}')
        files[new] = new.read_bytes()
        with self.assertRaisesRegex(ValueError, "changed since the plan"):
            topology_forget.apply(missing, Path(missing["backup_root"]))
        self.assert_kept(files)
        with unittest.mock.patch.object(topology_forget.shutil, "copyfile",
                                        side_effect=lambda src, dst, **kw: dst.write_bytes(b"partial")):
            with self.assertRaisesRegex(ValueError, "backup does not match"):
                topology_forget.apply(saved, Path(saved["backup_root"]))
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_forget_discards_an_aborted_backup_but_keeps_one_after_partial_removal(self):
        from scripts import topology_forget
        f = self.fixture
        files = self.cluster_state()
        copyfile = topology_forget.shutil.copyfile

        def change_after_copy(source, target, **kwargs):
            copyfile(source, target, **kwargs)
            if target.name == "cluster-changes":
                f.config.write_bytes(b"newer configuration")
                files[f.config] = f.config.read_bytes()

        with unittest.mock.patch.dict(os.environ, f.env):
            saved = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
            root = Path(saved["backup_root"])
            earlier = root / "earlier"
            earlier.mkdir(parents=True)
            with unittest.mock.patch.object(topology_forget.shutil, "copyfile", change_after_copy):
                with self.assertRaisesRegex(topology_forget.BackupRefused, "changed since the plan"):
                    topology_forget.apply(saved, root)
            self.assertEqual(list(root.iterdir()), [earlier])
            self.assertEqual({path: path.read_bytes() for path in files}, files)
            saved = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")

        unlink = Path.unlink

        def fail_second(path, **kwargs):
            if path == f.config:
                raise OSError("cannot remove configuration")
            unlink(path, **kwargs)

        with unittest.mock.patch.object(Path, "unlink", fail_second):
            with self.assertRaisesRegex(ValueError, "could not remove ssh-config") as failed:
                topology_forget.apply(saved, root)
        self.assertIsInstance(failed.exception.__cause__, OSError)
        self.assertEqual(str(failed.exception.__cause__), "cannot remove configuration")
        self.assertFalse(f.path.exists())
        self.assertEqual(f.config.read_bytes(), files[f.config])
        [backup] = root.glob("forgotten-cluster-*")
        self.assertIn(str(backup), str(failed.exception))
        listed = json.loads((backup / "forgotten.json").read_text())
        self.assertEqual({Path(item["path"]): (backup / item["file"]).read_bytes()
                          for item in listed["files"]}, files)

    def test_forget_rechecks_the_files_after_writing_the_backup_list(self):
        from scripts import topology_forget
        f = self.fixture
        files = self.cluster_state()
        with unittest.mock.patch.dict(os.environ, f.env):
            saved = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
        root = Path(saved["backup_root"])
        rename = Path.rename

        def update_at_publication(path, target):
            rename(path, target)
            f.config.write_bytes(b"newer configuration")
            files[f.config] = f.config.read_bytes()

        with unittest.mock.patch.object(Path, "rename", update_at_publication):
            with self.assertRaisesRegex(topology_forget.BackupRefused, "changed since the plan"):
                topology_forget.apply(saved, root)
        self.assertEqual(list(root.iterdir()), [])
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_forget_can_back_up_two_record_names_at_the_same_path(self):
        from scripts import topology_forget
        f = self.fixture
        files = self.cluster_state()
        source = f.root / "state/service-inventory.json"
        with unittest.mock.patch.dict(os.environ, f.env):
            os.environ["PULSAR_STORAGE_BUDGET_FILE"] = str(source)
            saved = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
        result = topology_forget.apply(saved, Path(saved["backup_root"]))
        self.assertFalse(source.exists())
        for name in ("service-inventory", "storage-budget"):
            self.assertEqual((Path(result["backup"]) / name).read_bytes(), files[source])
        self.assertTrue((f.root / "state/storage-budget.json").exists())

    def test_forget_preserves_a_newer_configuration_during_removal(self):
        from scripts import topology_forget
        f = self.fixture
        files = self.cluster_state()
        with unittest.mock.patch.dict(os.environ, f.env):
            saved = topology_forget.plan(ROOT, f.path, f.config, f.root / "overlay.json")
        root = Path(saved["backup_root"])
        unlink = Path.unlink

        def update_configuration(path, **kwargs):
            unlink(path, **kwargs)
            if path == f.path:
                f.config.write_bytes(b"newer configuration")

        with unittest.mock.patch.object(Path, "unlink", update_configuration):
            with self.assertRaisesRegex(ValueError, "changed since the plan"):
                topology_forget.apply(saved, root)
        self.assertFalse(f.path.exists())
        self.assertEqual(f.config.read_bytes(), b"newer configuration")
        [backup] = root.glob("forgotten-cluster-*")
        self.assertEqual((backup / "ssh-config").read_bytes(), files[f.config])

    def test_forget_gives_each_file_its_own_backup_copy(self):
        # Configured state files can share a file name in different
        # directories, and one can be named like the backup's own list.
        sys.path.insert(0, str(ROOT))
        from scripts import topology_forget
        for membership, config in (('one/state', 'two/state'), ('one/forgotten.json', 'two/ssh-config')):
            with self.subTest(membership=membership, config=config):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                self.fixture = f = Fixture(Path(temporary.name))
                self.cluster_state()
                moved = {f.path: f.root/membership, f.config: f.root/config}
                for source, target in moved.items():
                    target.parent.mkdir()
                    source.rename(target)
                files = {path: path.read_bytes()
                         for path in (*moved.values(), *sorted((f.root/'state').glob('*.json')))}
                self.assertEqual(len(set(files.values())), len(files))
                with unittest.mock.patch.dict(os.environ, f.env):
                    plan = topology_forget.plan(f.root, *moved.values(), f.root/'overlay.json')
                    result = topology_forget.apply(plan, Path(plan['backup_root']))
                backup = Path(result['backup'])
                self.assertEqual(backup.parent, f.root/'state/cluster-backups')
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
                listed = {item['path']: item for item in json.loads((backup/'forgotten.json').read_text())['files']}
                self.assertEqual(set(listed), {str(path) for path in files})
                for path, contents in files.items():
                    item = listed[str(path)]
                    copy = backup/item['file']
                    self.assertEqual(copy.read_bytes(), contents, f'{item["name"]} copy at {copy.name}')
                    self.assertEqual(item['sha256'], hashlib.sha256(contents).hexdigest())
                    self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
                    self.assertFalse(path.exists(), path)
                # One copy for each file, and the list beside them.
                self.assertEqual(sorted(entry.name for entry in backup.iterdir()),
                                 sorted(['forgotten.json', *(item['file'] for item in listed.values())]))
                self.assertEqual(len({item['file'] for item in listed.values()}), len(files))

    def test_narrow_human_observation(self):
        f = self.fixture
        result = f.run('topology', 'show')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLessEqual(max(map(len, result.stdout.splitlines())), 48)


if __name__ == '__main__': unittest.main()
