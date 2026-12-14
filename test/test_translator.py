import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import bs4

from dl_coursera.DLTaskGatherer import DLTaskGatherer
from dl_coursera.Translator import (
    OpenAICompatibleTranslator,
    discover_local_translation_tasks,
    format_bilingual_srt,
    load_translate_config,
    normalize_chat_completions_url,
    parse_srt,
    translate_html_content,
    translate_srt_file,
)
from dl_coursera.define import (
    Course,
    CourseMaterialLecture,
    CourseMaterialLesson,
    CourseMaterialModule,
    CourseMaterialSupplement,
    CourseMaterialSupplementItemCML,
    Video,
)


class _StubTranslator:
    def __init__(self, prefix='[ZH] '):
        self.prefix = prefix
        self.calls = []

    def translate_batch(
        self,
        items,
        *,
        target_lang,
        src_lang=None,
        context=None,
        content_kind='subtitle',
    ):
        self.calls.append((list(items), target_lang, src_lang, context, content_kind))
        return [f'{self.prefix}{text}' for text in items]


class TestTranslatorUtils(unittest.TestCase):
    def test_normalize_url(self):
        self.assertEqual(
            normalize_chat_completions_url('https://api.openai.com/v1'),
            'https://api.openai.com/v1/chat/completions',
        )
        self.assertEqual(
            normalize_chat_completions_url('https://api.deepseek.com/v1/'),
            'https://api.deepseek.com/v1/chat/completions',
        )
        self.assertEqual(
            normalize_chat_completions_url(
                'https://proxy.example.com/v1/chat/completions'
            ),
            'https://proxy.example.com/v1/chat/completions',
        )

    def test_local_url_allows_empty_api_key(self):
        tr = OpenAICompatibleTranslator(
            base_url='http://127.0.0.1:11434/v1', api_key='', model='qwen2.5'
        )
        self.assertEqual(tr.base_url, 'http://127.0.0.1:11434/v1/chat/completions')

    def test_remote_url_requires_api_key(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                OpenAICompatibleTranslator(
                    base_url='https://api.openai.com/v1',
                    api_key='',
                    model='gpt-4o-mini',
                )

    def test_load_translate_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, 'translate_config.json')
            with open(cfg_path, 'w', encoding='UTF-8') as f:
                json.dump(
                    {
                        'base_url': 'https://api.deepseek.com/v1',
                        'api_key': 'sk-local-test',
                        'model': 'deepseek-chat',
                        'workers': 4,
                    },
                    f,
                )
            cfg = load_translate_config(cfg_path)
            self.assertEqual(cfg['base_url'], 'https://api.deepseek.com/v1')
            self.assertEqual(cfg['api_key'], 'sk-local-test')
            self.assertEqual(cfg['model'], 'deepseek-chat')
            self.assertEqual(cfg['workers'], 4)

            with self.assertRaises(FileNotFoundError):
                load_translate_config(os.path.join(tmpdir, 'missing.json'))

    def test_parse_and_format_bilingual_srt(self):
        raw = (
            '\ufeff1\r\n'
            '00:00:01,000 --> 00:00:03,500\r\n'
            'Hola mundo\r\n\r\n'
            '2\r\n'
            '00:00:04,000 --> 00:00:06,000\r\n'
            'Línea uno\r\n'
            'Línea dos\r\n'
        )
        cues = parse_srt(raw)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0]['text'], 'Hola mundo')
        self.assertEqual(cues[1]['text'], 'Línea uno\nLínea dos')

        out = format_bilingual_srt(cues, ['你好世界', '第一行\n第二行'])
        self.assertIn('你好世界\nHola mundo', out)
        self.assertIn('00:00:01,000 --> 00:00:03,500', out)
        self.assertIn('第一行\n第二行\nLínea uno\nLínea dos', out)

    def test_openai_batch_and_split_fallback(self):
        tr = OpenAICompatibleTranslator(
            base_url='https://api.example.com/v1', api_key='sk-test', model='test-model'
        )

        # First call returns malformed JSON for batch of 2 -> splits into 1 + 1.
        responses = [
            MagicMock(
                status_code=200,
                json=lambda: {'choices': [{'message': {'content': 'not json'}}]},
            ),
            MagicMock(
                status_code=200,
                json=lambda: {
                    'choices': [
                        {
                            'message': {
                                'content': '```json\n{"items":[{"id":0,"text":"你好"}]}\n```'
                            }
                        }
                    ]
                },
            ),
            MagicMock(
                status_code=200,
                json=lambda: {
                    'choices': [
                        {
                            'message': {
                                'content': json.dumps(
                                    {'items': [{'id': 0, 'text': '世界'}]}
                                )
                            }
                        }
                    ]
                },
            ),
        ]
        for r in responses:
            r.raise_for_status = MagicMock()

        with patch('dl_coursera.Translator.requests.post', side_effect=responses):
            res = tr.translate_batch(['Hello', 'World'], target_lang='zh-CN')
        self.assertEqual(res, ['你好', '世界'])

    def test_translate_srt_file_and_skip_existing(self):
        stub = _StubTranslator()
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, '01@.es.srt')
            dst = os.path.join(tmpdir, '01@.zh-CN.srt')
            with open(src, 'w', encoding='UTF-8') as f:
                f.write('1\n00:00:00,000 --> 00:00:02,000\nBienvenido al curso.\n')

            created = translate_srt_file(
                stub, src=src, dst=dst, target_lang='zh-CN', src_lang='es'
            )
            self.assertTrue(created)
            self.assertEqual(len(stub.calls), 1)
            with open(dst, 'r', encoding='UTF-8') as f:
                content = f.read()
            self.assertIn('[ZH] Bienvenido al curso.\nBienvenido al curso.', content)

            # Second run without force should skip
            created2 = translate_srt_file(
                stub, src=src, dst=dst, target_lang='zh-CN', src_lang='es', force=False
            )
            self.assertFalse(created2)
            self.assertEqual(len(stub.calls), 1)

    def test_translate_html_preserves_math_code_and_assets(self):
        html_doc = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Basic Circuits</title></head>
<body><div class="content-container">
<h1>Introduction</h1>
<p>Voltage obeys <span hasMath="true">V = I \\cdot R</span> and uses <code>ohm()</code>.</p>
<p class="asset">slides.pdf</p>
<pre><code>int x = 1;</code></pre>
<ul><li><p>First bullet item</p></li></ul>
</div></body></html>"""

        stub = _StubTranslator()
        out = translate_html_content(stub, html_doc, target_lang='zh-CN')
        soup = bs4.BeautifulSoup(out, 'html.parser')

        self.assertEqual(soup.title.string, '[ZH] Basic Circuits | Basic Circuits')
        # Mode switcher injected
        self.assertIsNotNone(soup.find('div', class_='dl-lang-bar'))
        # Translation blocks created for h1, p, and li>p (not p.asset or pre>code)
        trans_divs = soup.find_all('div', class_='dl-trans')
        self.assertEqual(len(trans_divs), 3)
        # Math span and inline code restored inside translated paragraph
        p_trans = trans_divs[1]
        self.assertIsNotNone(p_trans.find('span', attrs={'hasmath': 'true'}))
        self.assertIsNotNone(p_trans.find('code'))
        # Asset paragraph untouched
        asset_p = soup.find('p', class_='asset')
        self.assertEqual(asset_p.get_text(), 'slides.pdf')
        self.assertNotIn('dl-orig-block', asset_p.get('class') or [])


class TestGathererAndDiscovery(unittest.TestCase):
    def _build_course(self, subtitles_map):
        course = Course(id_='c1', name='Electronics', slug='electronics')
        mod = CourseMaterialModule(id_='m1', name='Mod 1', slug='mod-1')
        les = CourseMaterialLesson(id_='l1', name='Les 1', slug='les-1')

        lec = CourseMaterialLecture(id_='lec1', name='Transistor', slug='transistor')
        lec['videos'].append(
            Video(
                url_video='https://example.com/v.mp4',
                subtitles=subtitles_map,
            )
        )

        sup = CourseMaterialSupplement(id_='s1', name='Intro', slug='intro')
        sup['items'].append(
            CourseMaterialSupplementItemCML(
                html='<p>Welcome to electronics.</p>', assets=[]
            )
        )

        les['items'].extend([lec, sup])
        mod['lessons'].append(les)
        course['modules'].append(mod)
        return course

    def test_official_zh_cn_skips_srt_translation(self):
        course = self._build_course(
            {'en': 'https://example.com/en.srt', 'zh-CN': 'https://example.com/zh.srt'}
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            g = DLTaskGatherer(
                soc=course,
                outdir=tmpdir,
                subtitle_langs=['en', 'zh-CN'],
                translate_to='zh-CN',
            )
            dl_tasks = g.gather()
            dl_names = [os.path.basename(t['filename']) for t in dl_tasks]
            self.assertIn('01@.en.srt', dl_names)
            self.assertIn('01@.zh-CN.srt', dl_names)

            srt_tasks = [t for t in g.translate_tasks if t['type'] == 'srt']
            html_tasks = [t for t in g.translate_tasks if t['type'] == 'html']
            self.assertEqual(len(srt_tasks), 0)
            self.assertEqual(len(html_tasks), 1)
            self.assertTrue(html_tasks[0]['dst'].endswith('01@intro.zh-CN.html'))

    def test_missing_zh_cn_falls_back_to_es_and_queues_translation(self):
        course = self._build_course({'es': 'https://example.com/es.srt'})
        with tempfile.TemporaryDirectory() as tmpdir:
            g = DLTaskGatherer(
                soc=course,
                outdir=tmpdir,
                subtitle_langs=['en', 'zh-CN'],
                translate_to='zh-CN',
            )
            dl_tasks = g.gather()
            dl_names = [os.path.basename(t['filename']) for t in dl_tasks]
            self.assertIn('01@.es.srt', dl_names)

            srt_tasks = [t for t in g.translate_tasks if t['type'] == 'srt']
            self.assertEqual(len(srt_tasks), 1)
            self.assertEqual(srt_tasks[0]['src_lang'], 'es')
            self.assertTrue(srt_tasks[0]['src'].endswith('01@.es.srt'))
            self.assertTrue(srt_tasks[0]['dst'].endswith('01@.zh-CN.srt'))

    def test_discover_local_translation_tasks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lec_dir = os.path.join(tmpdir, '01@mod', '01@les', '01@lec')
            sup_dir = os.path.join(tmpdir, '01@mod', '01@les', '02@sup')
            cache_dir = os.path.join(tmpdir, '.cache')
            os.makedirs(lec_dir)
            os.makedirs(sup_dir)
            os.makedirs(cache_dir)

            with open(os.path.join(lec_dir, '01@.es.srt'), 'w') as f:
                f.write('1\n00:00:00,000 --> 00:00:01,000\nHola\n')
            with open(os.path.join(sup_dir, '01@sup.html'), 'w') as f:
                f.write('<html><body><p>Hola</p></body></html>')
            with open(os.path.join(sup_dir, '01@sup.zh-CN.html'), 'w') as f:
                f.write('<html><body>already translated</body></html>')
            with open(os.path.join(cache_dir, 'ignored.html'), 'w') as f:
                f.write('<html><body>cache</body></html>')

            tasks = discover_local_translation_tasks(tmpdir, 'zh-CN')
            types = sorted(t['type'] for t in tasks)
            self.assertEqual(types, ['html', 'srt'])
            html_task = [t for t in tasks if t['type'] == 'html'][0]
            self.assertTrue(html_task['src'].endswith('01@sup.html'))
            self.assertTrue(html_task['dst'].endswith('01@sup.zh-CN.html'))
