"""Regression coverage for grouped, URL-encoded legacy Discord HTML exports."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from discord_ai_trainer.pipeline.archive import read_messages


def message(body, top="", avatar="", image="", reply=""):
    encoded = quote(body, safe="")
    return ('<div class="chatlog__message-container" data-content="' + encoded + '">'
            + avatar + '<div>' + reply + top + body.replace('\n', '<br>') + image + '</div></div>')


class HTMLTest(unittest.TestCase):
    def test_html_grouped_replies_and_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "channel.html"
            p.write_text('<!doctype html><html><body><div class="chatlog">'
                         + message('Anyone playing?',
                             top='<span class="chatlog__author">Alice</span><span class="chatlog__timestamp">5/17/2026, 2:14:30 PM</span>',
                             avatar='<img class="chatlog__avatar" src="https://cdn.discordapp.com/avatars/111111111111111111/hash.png">')
                         + message('Also joining later',
                             top='<div style="font-size:.6rem;">02:15 PM</div>',
                             image='<img class="chatlog__attachment-img" src="images/pic.png" alt="pic.png">')
                         + message('Yep! Let us play',
                             top='<span class="chatlog__author">Bob</span><span class="chatlog__timestamp">5/17/2026, 2:16:00 PM</span>',
                             avatar='<img class="chatlog__avatar" src="https://cdn.discordapp.com/avatars/222222222222222222/b.png">',
                             reply='<div class="reply-context"><span class="reply-author">\u21aa Alice</span>Anyone playing?</div>')
                         + '</div></body></html>', encoding='utf-8')
            msgs = list(read_messages(p))
            self.assertEqual(len(msgs), 3)
            self.assertEqual(msgs[0]['author_id'], msgs[1]['author_id'])
            self.assertEqual(msgs[0]['text'], 'Anyone playing?')
            self.assertEqual(msgs[1]['timestamp'], '2026-05-17T14:15:00+00:00')
            self.assertEqual(msgs[1]['attachments'][0]['location'], 'images/pic.png')
            self.assertEqual(msgs[2]['reply_author'], 'Alice')
            self.assertEqual(msgs[2]['reply_excerpt'], 'Anyone playing?')

            out = Path(tmp) / 'training'
            result = subprocess.run(
                [sys.executable, '-m', 'discord_ai_trainer.pipeline.prepare_dataset',
                 '--input', str(p), '--output', str(out), '--mode', 'reply',
                 '--validation-percent', '0'],
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = [json.loads(s) for s in (out / 'train.jsonl').read_text(encoding='utf-8').splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertIn('Anyone playing?', rows[0]['prompt'][1]['content'])
            self.assertEqual(rows[0]['completion'][0]['content'], 'Yep! Let us play')
            self.assertNotIn('111111111111111111', json.dumps(rows))

    def test_html_midnight_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "midnight.html"
            p.write_text('<!doctype html><html><body><div class="chatlog">'
                         + message('Late message',
                             top='<span class="chatlog__author">Alice</span><span class="chatlog__timestamp">5/17/2026, 11:58:00 PM</span>')
                         + message('After midnight',
                             top='<div style="font-size:.6rem;">12:02 AM</div>')
                         + '</div></body></html>', encoding='utf-8')
            msgs = list(read_messages(p))
            self.assertEqual(msgs[0]['timestamp'], '2026-05-17T23:58:00+00:00')
            self.assertEqual(msgs[1]['timestamp'], '2026-05-18T00:02:00+00:00')

    def test_html_no_false_guess_for_short_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'export.html'
            p.write_text('<div class="chatlog">'
                + message('ok', top='<span class="chatlog__author">A</span><span class="chatlog__timestamp">5/17/2026, 2:14:30 PM</span>')
                + message('yes', top='<span class="chatlog__author">B</span><span class="chatlog__timestamp">5/17/2026, 2:15:30 PM</span>',
                          reply='<div class="reply-context"><span class="reply-author">\u21aa A</span>ok</div>')
                + '</div>', encoding='utf-8')
            out = Path(tmp) / 'train'
            proc = subprocess.run(
                [sys.executable, '-m', 'discord_ai_trainer.pipeline.prepare_dataset',
                 '--input', str(p), '--output', str(out), '--mode', 'hybrid',
                 '--validation-percent', '0'],
                capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((out / 'train.jsonl').read_text(encoding='utf-8').strip())


if __name__ == '__main__':
    unittest.main()
