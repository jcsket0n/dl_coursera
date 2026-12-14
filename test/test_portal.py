import json
import os
import tempfile
import unittest

from dl_coursera.CoursePortal import (
    build_course_manifest_from_dir,
    build_course_manifest_from_soc,
    generate_portals,
    srt_to_vtt,
    translate_manifest_titles,
    write_course_portal,
)
from dl_coursera.Translator import discover_local_translation_tasks
from dl_coursera.define import (
    Course,
    CourseMaterialLecture,
    CourseMaterialLesson,
    CourseMaterialModule,
    CourseMaterialSupplement,
    CourseMaterialSupplementItemCML,
    Spec,
    Video,
)


class _StubTitleTranslator:
    def __init__(self):
        self.calls = []

    def translate_batch(
        self, items, *, target_lang, src_lang=None, context=None, content_kind='title'
    ):
        self.calls.append(list(items))
        return [f'[中] {x}' for x in items]


class TestCoursePortal(unittest.TestCase):
    def test_srt_to_vtt(self):
        srt = (
            '\ufeff1\r\n'
            '00:00:01,250 --> 00:00:03,500\r\n'
            '你好世界\r\n'
            'Hola mundo\r\n'
        )
        vtt = srt_to_vtt(srt)
        self.assertTrue(vtt.startswith('WEBVTT\n\n'))
        self.assertIn('00:00:01.250 --> 00:00:03.500', vtt)
        self.assertIn('你好世界\nHola mundo', vtt)

    def test_portal_generation_from_soc_and_title_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            course_dir = os.path.join(tmpdir, 'electronics')
            cache_dir = os.path.join(course_dir, '.cache')
            lec_dir = os.path.join(
                course_dir, '01@mod-1', '01@les-1', '01@transistor-lecture'
            )
            sup_dir = os.path.join(course_dir, '01@mod-1', '01@les-1', '02@intro-read')
            os.makedirs(cache_dir)
            os.makedirs(lec_dir)
            os.makedirs(sup_dir)

            with open(os.path.join(lec_dir, '01@.mp4'), 'wb') as f:
                f.write(b'fake-mp4')
            with open(os.path.join(lec_dir, '01@.es.srt'), 'w', encoding='UTF-8') as f:
                f.write('1\n00:00:00,000 --> 00:00:02,000\nHola\n')
            with open(
                os.path.join(lec_dir, '01@.zh-CN.srt'), 'w', encoding='UTF-8'
            ) as f:
                f.write('1\n00:00:00,000 --> 00:00:02,000\n你好\nHola\n')
            with open(os.path.join(lec_dir, 'slides.pdf'), 'wb') as f:
                f.write(b'%PDF-1.4')

            with open(
                os.path.join(sup_dir, '01@intro-read.html'), 'w', encoding='UTF-8'
            ) as f:
                f.write(
                    '<html><head><title>Introduction</title></head><body><p>Hi</p></body></html>'
                )
            with open(
                os.path.join(sup_dir, '01@intro-read.zh-CN.html'), 'w', encoding='UTF-8'
            ) as f:
                f.write(
                    '<html><head><title>简介 | Introduction</title></head><body><p>你好</p></body></html>'
                )

            course = Course(id_='c1', name='Basic Electronics', slug='electronics')
            mod = CourseMaterialModule(id_='m1', name='Module 1', slug='mod-1')
            les = CourseMaterialLesson(id_='l1', name='Lesson 1', slug='les-1')
            lec = CourseMaterialLecture(
                id_='lec1', name='Transistor Lecture', slug='transistor-lecture'
            )
            lec['videos'].append(Video(url_video='https://example.com/v.mp4'))
            sup = CourseMaterialSupplement(
                id_='s1', name='Introduction', slug='intro-read'
            )
            sup['items'].append(
                CourseMaterialSupplementItemCML(html='<p>Hi</p>', assets=[])
            )
            les['items'].extend([lec, sup])
            mod['lessons'].append(les)
            course['modules'].append(mod)

            stub = _StubTitleTranslator()
            out_path, manifest = write_course_portal(
                course_dir, course=course, translator=stub, target_lang='zh-CN'
            )
            self.assertTrue(os.path.isfile(out_path))
            self.assertEqual(manifest['title_tr'], '[中] Basic Electronics')
            self.assertEqual(len(stub.calls), 1)
            # Reading item title was already extracted from bilingual HTML <title>
            items = manifest['modules'][0]['lessons'][0]['items']
            self.assertEqual(items[0]['kind'], 'video')
            self.assertEqual(items[0]['tracks'][0]['lang'], 'zh-CN')
            self.assertTrue(items[0]['tracks'][0]['default'])
            self.assertEqual(items[0]['attachments'][0]['name'], 'slides.pdf')
            self.assertEqual(items[1]['title_tr'], '简介')

            # Second run should reuse cached titles without calling translator again
            stub2 = _StubTitleTranslator()
            write_course_portal(
                course_dir, course=course, translator=stub2, target_lang='zh-CN'
            )
            self.assertEqual(len(stub2.calls), 0)

            # index.html must be ignored by discover_local_translation_tasks
            local_tasks = discover_local_translation_tasks(course_dir, 'zh-CN')
            self.assertFalse(
                any(os.path.basename(t['src']) == 'index.html' for t in local_tasks)
            )

    def test_portal_fallback_from_dir_without_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lec_dir = os.path.join(tmpdir, '01@week-1', '01@lesson-1', '01@my-video')
            os.makedirs(lec_dir)
            with open(os.path.join(lec_dir, '01@.mp4'), 'wb') as f:
                f.write(b'mp4')
            with open(
                os.path.join(lec_dir, '01@.zh-CN.srt'), 'w', encoding='UTF-8'
            ) as f:
                f.write('1\n00:00:00,000 --> 00:00:01,000\n测试\nTest\n')

            manifest = build_course_manifest_from_dir(tmpdir, target_lang='zh-CN')
            self.assertEqual(len(manifest['modules']), 1)
            item = manifest['modules'][0]['lessons'][0]['items'][0]
            self.assertEqual(item['kind'], 'video')
            self.assertEqual(len(item['tracks']), 1)

    def test_spec_portal_generation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            spec = Spec(id_='sp1', name='Electronics Spec', slug='elec-spec')
            c1 = Course(id_='c1', name='Course One', slug='course-one')
            spec['courses'].append(c1)
            os.makedirs(os.path.join(tmpdir, 'elec-spec', '01@course-one'))

            paths = generate_portals(tmpdir, soc=spec)
            self.assertEqual(len(paths), 2)
            self.assertTrue(
                os.path.isfile(os.path.join(tmpdir, 'elec-spec', 'index.html'))
            )
            self.assertTrue(
                os.path.isfile(
                    os.path.join(tmpdir, 'elec-spec', '01@course-one', 'index.html')
                )
            )
