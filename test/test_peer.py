import os
import tempfile
import unittest
from unittest.mock import MagicMock

from dl_coursera.CoursePortal import build_course_manifest_from_soc
from dl_coursera.Crawler import Crawler
from dl_coursera.DLTaskGatherer import DLTaskGatherer
from dl_coursera.define import (
    URL_ASSET,
    URL_MY_USER_ID,
    URL_PEER_ASSIGNMENT,
)
from dl_coursera.lib.TaskScheduler import TaskScheduler


class TestPeerAssignment(unittest.TestCase):
    def test_crawl_gather_and_portal_peer_assignment(self):
        uid = '228628807'
        course_id = 'COURSE123'
        item_id = 'nqERc'
        asset_id = 'fCt2da7ASGeBwxKXX8zhLw'

        peer_response = {
            'elements': [
                {
                    'id': f'{uid}~{course_id}~{item_id}~assign@2',
                    'instructions': {
                        'introduction': {
                            'typeName': 'cml',
                            'definition': {
                                'value': (
                                    '<co-content>'
                                    '<text>Plan the PCB layout using KiCad.</text>'
                                    f'<asset id="{asset_id}" name="HOL-2_V2" extension="pdf" />'
                                    '</co-content>'
                                )
                            },
                        },
                        'sections': [
                            {
                                'title': 'Review criteria',
                                'content': {
                                    'typeName': 'cml',
                                    'definition': {
                                        'value': '<co-content><text>Check decoupling caps.</text></co-content>'
                                    },
                                },
                            }
                        ],
                    },
                }
            ],
            'linked': {
                'onDemandPeerSubmissionSchemas.v1': [
                    {
                        'submissionSchema': {
                            'parts': [
                                {
                                    'prompt': {
                                        'typeName': 'cml',
                                        'definition': {
                                            'value': '<co-content><text>Upload your PDF report.</text></co-content>'
                                        },
                                    }
                                }
                            ]
                        }
                    }
                ],
                'onDemandPeerReviewSchemas.v1': [
                    {
                        'reviewSchema': {
                            'parts': [
                                {
                                    'prompt': {
                                        'typeName': 'cml',
                                        'definition': {
                                            'value': '<co-content><text>Rate the schematic.</text></co-content>'
                                        },
                                    },
                                    'details': {
                                        'definition': {
                                            'options': [
                                                {
                                                    'points': 2,
                                                    'display': {
                                                        'typeName': 'cml',
                                                        'definition': {
                                                            'value': '<co-content><text>Complete and accurate</text></co-content>'
                                                        },
                                                    },
                                                }
                                            ]
                                        }
                                    },
                                }
                            ]
                        }
                    }
                ],
            },
        }

        asset_response = {
            'elements': [
                {
                    'id': asset_id,
                    'name': 'HOL-2_V2.pdf',
                    'fileExtension': 'pdf',
                    'url': {'url': 'https://cdn.example.com/HOL-2_V2.pdf?Expires=999'},
                }
            ]
        }

        def _fake_get(url):
            resp = MagicMock()
            if url == URL_MY_USER_ID:
                resp.json.return_value = {'elements': [{'id': uid}]}
            elif url == URL_PEER_ASSIGNMENT(uid, course_id, item_id):
                resp.json.return_value = peer_response
            elif url == URL_ASSET([asset_id]):
                resp.json.return_value = asset_response
            else:
                raise AssertionError(f'Unexpected URL: {url}')
            return resp

        fake_sess = MagicMock()

        def _fake_course_get(url):
            resp = MagicMock()
            if 'onDemandCourses.v1' in url:
                resp.json.return_value = {
                    'elements': [
                        {'id': course_id, 'name': 'PCB Layout', 'slug': 'pcb-layout'}
                    ]
                }
            elif 'onDemandCourseMaterials.v2' in url:
                resp.json.return_value = {
                    'linked': {
                        'onDemandCourseMaterialItems.v2': [
                            {
                                'id': item_id,
                                'name': 'Hands-On-Learning: Placement',
                                'slug': 'hol-placement',
                                'isLocked': False,
                                'contentSummary': {'typeName': 'peer'},
                            }
                        ],
                        'onDemandCourseMaterialLessons.v1': [
                            {
                                'id': 'l1',
                                'name': 'Untitled Lesson',
                                'slug': 'untitled-lesson',
                                'itemIds': [item_id],
                            }
                        ],
                        'onDemandCourseMaterialModules.v1': [
                            {
                                'id': 'm1',
                                'name': 'Module 1',
                                'slug': 'mod-1',
                                'lessonIds': ['l1'],
                            }
                        ],
                    }
                }
            elif 'onDemandReferences.v1' in url:
                resp.json.return_value = {
                    'elements': [],
                    'linked': {'openCourseAssets.v1': []},
                }
            else:
                return _fake_get(url)
            return resp

        fake_sess.get.side_effect = _fake_course_get
        with TaskScheduler() as ts:
            ts.start(n_worker=1)
            crawler = Crawler(ts=ts, sess=fake_sess, include_quiz=False)
            crawler._loggedin = True
            crawled = crawler.crawl(slug='pcb-layout', is_spec=False)

        crawled_peer = crawled['modules'][0]['lessons'][0]['items'][0]
        self.assertEqual(crawled_peer['type'], 'Peer')
        self.assertEqual(len(crawled_peer['items']), 1)
        html_body = crawled_peer['items'][0]['html']
        self.assertIn('Plan the PCB layout using KiCad.', html_body)
        self.assertIn('Review criteria', html_body)
        self.assertIn('Upload your PDF report.', html_body)
        self.assertIn('2 pts:', html_body)
        self.assertEqual(len(crawled_peer['items'][0]['assets']), 1)
        self.assertEqual(crawled_peer['items'][0]['assets'][0]['name'], 'HOL-2_V2.pdf')

        with tempfile.TemporaryDirectory() as tmpdir:
            g = DLTaskGatherer(soc=crawled, outdir=tmpdir, translate_to='zh-CN')
            dl_tasks = g.gather()
            self.assertEqual(len(dl_tasks), 1)
            self.assertTrue(dl_tasks[0]['filename'].endswith('HOL-2_V2.pdf'))
            self.assertEqual(len(g.translate_tasks), 1)
            self.assertTrue(g.translate_tasks[0]['dst'].endswith('.zh-CN.html'))

            # Simulate downloaded PDF and verify CoursePortal picks up assignment + PDF
            pdf_path = dl_tasks[0]['filename']
            os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
            with open(pdf_path, 'wb') as f:
                f.write(b'%PDF-1.4')

            manifest = build_course_manifest_from_soc(
                crawled, os.path.join(tmpdir, 'pcb-layout'), target_lang='zh-CN'
            )
            portal_item = manifest['modules'][0]['lessons'][0]['items'][0]
            self.assertEqual(portal_item['kind'], 'assignment')
            self.assertEqual(portal_item['attachments'][0]['name'], 'HOL-2_V2.pdf')
            self.assertTrue(portal_item['attachments'][0]['is_pdf'])
