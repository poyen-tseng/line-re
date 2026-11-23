"""OpenBot hand-off: parsing, signed POST to a mock receiver, results, safety."""
import argparse
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import line_cli  # noqa: E402
import openbot_dispatch as od  # noqa: E402

ROOM = 'c' + '3' * 32
OTHER_ROOM = 'c' + '4' * 32
OWNER = 'u' + '1' * 32
SELF = 'u' + '2' * 32
SECRET = 'test-secret-not-real'


class Receiver(BaseHTTPRequestHandler):
    calls = []
    status = 202

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        ts, rid = self.headers['x-openbot-timestamp'], self.headers['x-openbot-delivery-id']
        want = 'sha256=' + hmac.new(SECRET.encode(), f'{ts}.{rid}.'.encode() + body,
                                    hashlib.sha256).hexdigest()
        Receiver.calls.append(dict(ok=hmac.compare_digest(want, self.headers['x-openbot-signature']),
                                   rid=rid, body=json.loads(body)))
        self.send_response(Receiver.status)
        self.end_headers()

    def log_message(self, *a):
        pass


class DispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(('127.0.0.1', 0), Receiver)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        Receiver.calls, Receiver.status = [], 202
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        secret = self.root / 'secret'
        secret.write_text(SECRET + '\n', encoding='utf-8')
        self.cfg = {'rooms': [ROOM], 'webhook_url': f'http://127.0.0.1:{self.server.server_port}/hook',
                    'dir': str(self.root / 'exchange'), 'state_file': str(self.root / 'state.json'),
                    'secret_env': 'LINE_TEST_NO_SUCH_SECRET', 'secret_files': [str(secret)],
                    'timeout_s': 60}
        self.d = od.Dispatcher(self.cfg, base_dir=self.root)

    def test_parse(self):
        self.assertIsNone(od.parse('你好'))
        p = od.parse('交給 OpenBot 系統維護：Whisper 有在跑嗎？')
        self.assertEqual((p.target, p.question, p.error), ('系統維護', 'Whisper 有在跑嗎？', ''))
        self.assertEqual(od.parse('交給openbot  LINE傳送 : 傳筆記').target, 'LINE傳送')
        self.assertIn('未知', od.parse('交給 OpenBot agent-9aef14a9：x').error)
        self.assertIn('空', od.parse('交給 OpenBot 系統維護：  ').error)
        self.assertIn('1000', od.parse('交給 OpenBot 系統維護：' + 'x' * 1001).error)
        self.assertTrue(od.parse('交給 OpenBot 系統維護 沒冒號').error)

    def test_submit_signs_writes_request_and_never_repeats(self):
        parsed = od.parse('交給 OpenBot 會議小助手：今天幾點開會？')
        reply, rid = self.d.submit(ROOM, '群', '100000000000000001', parsed)
        self.assertIn('已交給', reply)
        self.assertRegex(rid, r'^[0-9a-f]{32}$')
        self.assertEqual(len(Receiver.calls), 1)
        call = Receiver.calls[0]
        self.assertTrue(call['ok'])
        self.assertEqual(call['body'], {'type': 'line.agent.request', 'data': {
            'request_id': rid, 'target': '會議小助手', 'question': '今天幾點開會？'}})
        request = json.loads((self.root / 'exchange' / f'{rid}.request.json').read_text(encoding='utf-8'))
        self.assertEqual(set(request), {'request_id', 'target', 'question'})  # no room/chat leaks
        self.assertEqual(self.d.submit(ROOM, '群', '100000000000000001', parsed), (None, rid))
        self.assertEqual(len(Receiver.calls), 1)

    def test_result_is_delivered_once_and_crash_never_resends(self):
        _, rid = self.d.submit(ROOM, '群', '1000001', od.parse('交給 OpenBot 系統維護：狀態？'))
        self.assertEqual(self.d.poll(), [])
        (self.root / 'exchange' / f'{rid}.result.json').write_text('{"text":"一切正常"}', encoding='utf-8')
        self.assertEqual(self.d.poll(), [(rid, ROOM, '群', '一切正常')])
        self.assertEqual(self.d.poll(), [])          # claimed: not returned again
        with patch.object(od.os, 'getpid', return_value=-1):  # a restarted daemon
            self.assertEqual(self.d.poll(), [])
        self.assertEqual(json.loads((self.root / 'state.json').read_text(encoding='utf-8'))[rid]['status'],
                         'unconfirmed')

    def test_retryable_send_failure_retries_then_delivers(self):
        _, rid = self.d.submit(ROOM, '', '1000002', od.parse('交給 OpenBot 系統維護：x'))
        (self.root / 'exchange' / f'{rid}.result.json').write_text('{"text":"ok"}', encoding='utf-8')
        self.assertEqual(len(self.d.poll()), 1)
        self.d.finished(rid, False, retryable=True)
        self.assertEqual(self.d.poll()[0][3], 'ok')
        self.d.finished(rid, True)
        self.assertEqual(self.d.poll(), [])

    def test_timeout_notice_once(self):
        _, rid = self.d.submit(ROOM, '', '1000003', od.parse('交給 OpenBot 系統維護：x'))
        later = self.d.poll(now=10 ** 11)
        self.assertEqual(len(later), 1)
        self.assertIn('沒有回覆', later[0][3])
        self.d.finished(rid, True)
        self.assertEqual(self.d.poll(now=10 ** 11), [])

    def test_failures_are_explained(self):
        Receiver.status = 500
        reply, _ = self.d.submit(ROOM, '', '1000004', od.parse('交給 OpenBot 系統維護：x'))
        self.assertIn('HTTP 500', reply)
        nosecret = dict(self.cfg, secret_files=[])
        reply, _ = od.Dispatcher(nosecret, base_dir=self.root).submit(
            ROOM, '', '1000005', od.parse('交給 OpenBot 系統維護：x'))
        self.assertIn('secret is not configured', reply)
        self.assertNotIn(SECRET, reply)

    def test_dry_run_writes_and_posts_nothing(self):
        reply, rid = self.d.submit(ROOM, '', '1000006', od.parse('交給 OpenBot 系統維護：x'), dry_run=True)
        self.assertIn('dry-run', reply)
        self.assertEqual(Receiver.calls, [])
        self.assertFalse((self.root / 'exchange').exists())
        self.assertFalse((self.root / 'state.json').exists())


class BotWiringTests(unittest.TestCase):
    def args(self, **kw):
        ns = argparse.Namespace(bot_config='x', admin=None, dry_run=False)
        for k, v in kw.items():
            setattr(ns, k, v)
        return ns

    def run_actions(self, cfg_rooms, sender, path, room=ROOM, text='交給 OpenBot 系統維護：x'):
        disp = od.Dispatcher({'rooms': cfg_rooms, 'webhook_url': 'http://127.0.0.1:9/x', 'dir': 'x'})
        submit = patch.object(disp, 'submit', return_value=('已交給', 'f' * 32))
        with patch.object(line_cli, '_dispatcher', return_value=disp), submit as sub, \
                patch.object(line_cli.bot_config.BotConfig, 'is_admin', side_effect=lambda m, o=None: m == OWNER):
            out = line_cli._openbot_dispatch_actions(text, {'id': '1', 'from': sender}, path, room, '', self.args())
        return out, sub.called

    def test_only_owner_with_real_mention_in_enabled_rooms(self):
        self.assertEqual(self.run_actions([ROOM], OWNER, 'metadata'),
                         ([{'type': 'send_text', 'text': '已交給'}], True))
        self.assertEqual(self.run_actions([ROOM], SELF, 'metadata'), ([], False))
        self.assertEqual(self.run_actions([ROOM], OWNER, 'text'), ([], False))
        self.assertEqual(self.run_actions([ROOM], OWNER, 'metadata', room=OTHER_ROOM), (None, False))
        self.assertEqual(self.run_actions([ROOM], OWNER, 'metadata', text='你好'), (None, False))

    def test_capability_question_returns_usage_without_submitting(self):
        question = '請說明你是否能夠與其他的 Open Bot Agent 相互溝通。'
        actions, submitted = self.run_actions([ROOM], OWNER, 'metadata', text=question)
        self.assertFalse(submitted)
        self.assertEqual(len(actions), 1)
        self.assertIn('幫我問系統維護：', actions[0]['text'])
        self.assertEqual(self.run_actions([ROOM], OWNER, 'text', text=question), ([], False))
        self.assertEqual(self.run_actions([ROOM], OWNER, 'metadata', room=OTHER_ROOM, text=question),
                         (None, False))

    def test_direct_meet_monitor_query_routes_to_maintenance(self):
        query = '說明你的 Google Meet 助理系統所監控的 Google Meet 會議網址。'
        parsed = od.parse(query)
        self.assertEqual(parsed.target, '系統維護')
        self.assertIn(query, parsed.question)
        self.assertIn('唯讀', parsed.question)
        self.assertEqual(od.parse('Google Meet 的監聽網址是什麼？').target, '系統維護')
        self.assertTrue(self.run_actions([ROOM], OWNER, 'metadata', text=query)[1])
        self.assertEqual(self.run_actions([ROOM], OWNER, 'text', text=query), ([], False))
        self.assertEqual(self.run_actions([ROOM], SELF, 'metadata', text=query), ([], False))
        self.assertEqual(self.run_actions([ROOM], OWNER, 'metadata', room=OTHER_ROOM, text=query),
                         (None, False))
        self.assertIsNone(od.parse(query, targets=('會議小助手',)))
        self.assertIsNone(od.parse('修改 Google Meet 所監控的會議網址'))
        self.assertIsNone(od.parse('查 Google Meet 監控網址，然後修改設定'))

    def test_natural_language_can_name_a_configured_agent(self):
        parsed = od.parse('幫我問系統維護：Whisper 有沒有在跑？')
        self.assertEqual((parsed.target, parsed.question), ('系統維護', 'Whisper 有沒有在跑？'))
        self.assertIsNone(od.parse('請幫我問小王：今天有空嗎？'))


if __name__ == '__main__':
    unittest.main()
