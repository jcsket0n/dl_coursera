import json
import logging
import os
import re
from urllib.parse import quote

import bs4

from .Translator import normalize_lang, parse_srt

_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico'}
_SRT_FILE_RE = re.compile(r'^(\d+@)(?:\.([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]+)?))?\.srt$')
_HTML_LANG_RE = re.compile(r'^(.+?)\.([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]+)?)\.html$')
_PREFIX_RE = re.compile(r'^(\d+)@(.*)$')
_UNTITLED_LESSON_RE = re.compile(r'^untitled(?:\s+lesson)?$', re.IGNORECASE)


def _is_placeholder_lesson_title(title, module_title=None, total_lessons=1):
    cleaned = (title or '').strip()
    if not cleaned:
        return True
    if _UNTITLED_LESSON_RE.match(cleaned):
        return True
    if (
        total_lessons == 1
        and module_title
        and cleaned.lower() == module_title.strip().lower()
    ):
        return True
    return False


def srt_to_vtt(srt_text):
    """Convert SRT subtitle text to WebVTT format for HTML5 <track>."""
    cues = parse_srt(srt_text)
    if not cues:
        return ''
    out = ['WEBVTT', '']
    for cue in cues:
        timing = re.sub(r'(\d{1,2}:\d{2}:\d{2}),(\d{3})', r'\1.\2', cue['timing'])
        out.append(timing)
        if cue['text']:
            out.append(cue['text'])
        out.append('')
    return '\n'.join(out)


def _url_relpath(path, start):
    rel = os.path.relpath(path, start).replace(os.sep, '/')
    return quote(rel, safe='/')


def _shorten_slug_value(slug):
    if len(slug) > 40:
        return slug[:40]
    return slug


def _read_html_title_pair(html_path):
    """Extract (translated_title, orig_title) from a bilingual or original HTML file."""
    try:
        with open(html_path, 'r', encoding='UTF-8', errors='replace') as ifs:
            head = ifs.read(4096)
    except OSError:
        return None, None
    soup = bs4.BeautifulSoup(head, 'html.parser')
    title_tag = soup.find('title')
    if not title_tag:
        return None, None
    raw = title_tag.get_text(strip=True)
    if not raw:
        return None, None
    if ' | ' in raw:
        left, right = raw.split(' | ', 1)
        return left.strip(), right.strip()
    return None, raw


def _collect_video_subtitles(item_dir, video_prefix, target_lang=None):
    """Collect subtitles matching *video_prefix* (e.g. '01@') as inline VTT tracks."""
    tracks = []
    if not os.path.isdir(item_dir):
        return tracks

    target_norm = normalize_lang(target_lang) if target_lang else None
    found = []
    for fname in sorted(os.listdir(item_dir)):
        m = _SRT_FILE_RE.match(fname)
        if not m or m.group(1) != video_prefix:
            continue
        lang = m.group(2) or 'default'
        fpath = os.path.join(item_dir, fname)
        try:
            with open(fpath, 'r', encoding='UTF-8', errors='replace') as ifs:
                vtt = srt_to_vtt(ifs.read())
        except OSError:
            continue
        if not vtt:
            continue
        found.append((lang, fname, vtt))

    # Prioritize target_lang, then zh-*, then en, then alphabetical.
    def _sort_key(entry):
        lang = entry[0]
        norm = normalize_lang(lang)
        if target_norm and norm == target_norm:
            return (0, norm)
        if norm.startswith('zh'):
            return (1, norm)
        if norm == 'en':
            return (2, norm)
        return (3, norm)

    found.sort(key=_sort_key)
    for idx, (lang, fname, vtt) in enumerate(found):
        norm = normalize_lang(lang)
        is_default = idx == 0
        if target_norm and norm == target_norm:
            label = f'{lang} (双语/中文)'
        elif norm.startswith('zh'):
            label = f'{lang} (中文)'
        elif lang == 'default':
            label = '默认字幕'
        else:
            label = lang
        tracks.append(
            {
                'lang': lang,
                'label': label,
                'vtt': vtt,
                'default': is_default,
            }
        )
    return tracks


def _collect_attachments(item_dir, course_dir):
    """Collect downloadable/previewable non-media, non-image files in *item_dir*."""
    attachments = []
    if not os.path.isdir(item_dir):
        return attachments
    for fname in sorted(os.listdir(item_dir)):
        fpath = os.path.join(item_dir, fname)
        if not os.path.isfile(fpath):
            continue
        ext = os.path.splitext(fname)[1].lower()
        if ext in _IMAGE_EXTS or ext in ('.mp4', '.srt', '.vtt', '.html', '.part'):
            continue
        attachments.append(
            {
                'name': fname,
                'url': _url_relpath(fpath, course_dir),
                'is_pdf': ext == '.pdf',
            }
        )
    return attachments


def _find_html_pair(item_dir, base_stem, target_lang=None):
    """Find (primary_html_path, orig_html_path, tr_title) for a supplement/quiz/ref."""
    orig_path = os.path.join(item_dir, f'{base_stem}.html')
    if not os.path.isfile(orig_path):
        orig_path = None

    bilingual_path = None
    if target_lang:
        cand = os.path.join(item_dir, f'{base_stem}.{target_lang}.html')
        if os.path.isfile(cand):
            bilingual_path = cand

    if bilingual_path is None and os.path.isdir(item_dir):
        # Fallback: look for any zh-* translated html matching base_stem
        for fname in sorted(os.listdir(item_dir)):
            m = _HTML_LANG_RE.match(fname)
            if m and m.group(1) == base_stem:
                lang_norm = normalize_lang(m.group(2))
                if lang_norm.startswith('zh') or bilingual_path is None:
                    bilingual_path = os.path.join(item_dir, fname)
                    if lang_norm.startswith('zh'):
                        break

    primary = bilingual_path or orig_path
    tr_title = None
    if bilingual_path:
        tr_title, _ = _read_html_title_pair(bilingual_path)
    return primary, orig_path, tr_title


def build_course_manifest_from_soc(course, course_dir, target_lang=None):
    """Build a structured manifest for a Course using crawled metadata + local files."""
    course_dir = os.path.abspath(course_dir)
    item_seq = [0]

    def _next_id():
        item_seq[0] += 1
        return f'item-{item_seq[0]}'

    modules_out = []

    # Optional course references section
    refs = course.get('references') or []
    ref_items = []
    ref_dir = os.path.join(course_dir, 'references')
    if refs and os.path.isdir(ref_dir):
        for i, ref in enumerate(refs):
            if (ref.get('item') or {}).get('type') != 'CML':
                continue
            stem = '%02d@%s' % (i + 1, ref['slug'])
            primary, orig, tr_title = _find_html_pair(ref_dir, stem, target_lang)
            if not primary:
                continue
            ref_items.append(
                {
                    'id': _next_id(),
                    'kind': 'reading',
                    'title': ref.get('name') or ref['slug'],
                    'title_tr': tr_title or '',
                    'html_url': _url_relpath(primary, course_dir),
                    'orig_html_url': (
                        _url_relpath(orig, course_dir)
                        if orig and orig != primary
                        else ''
                    ),
                    'attachments': [],
                }
            )
    if ref_items:
        modules_out.append(
            {
                'title': 'Course References',
                'title_tr': '课程参考资料',
                'lessons': [
                    {
                        'title': 'References',
                        'title_tr': '参考资料',
                        'items': ref_items,
                    }
                ],
            }
        )

    for m_idx, module in enumerate(course.get('modules') or []):
        m_slug = _shorten_slug_value(module['slug'])
        m_dir = os.path.join(course_dir, '%02d@%s' % (m_idx + 1, m_slug))
        lessons_out = []

        module_title = module.get('name') or module['slug']
        raw_lessons = module.get('lessons') or []
        for l_idx, lesson in enumerate(raw_lessons):
            l_slug = _shorten_slug_value(lesson['slug'])
            l_dir = os.path.join(m_dir, '%02d@%s' % (l_idx + 1, l_slug))
            items_out = []

            for it_idx, item in enumerate(lesson.get('items') or []):
                it_slug = _shorten_slug_value(item['slug'])
                it_dir = os.path.join(l_dir, '%02d@%s' % (it_idx + 1, it_slug))
                it_type = item.get('type')
                it_name = item.get('name') or item['slug']

                if it_type == 'Lecture':
                    videos = item.get('videos') or []
                    attachments = _collect_attachments(it_dir, course_dir)
                    for v_idx in range(len(videos)):
                        prefix = '%02d@' % (v_idx + 1)
                        mp4_path = os.path.join(it_dir, f'{prefix}.mp4')
                        if not os.path.isfile(mp4_path):
                            continue
                        tracks = _collect_video_subtitles(
                            it_dir, prefix, target_lang=target_lang
                        )
                        v_title = (
                            it_name
                            if len(videos) == 1
                            else f'{it_name} ({v_idx + 1}/{len(videos)})'
                        )
                        items_out.append(
                            {
                                'id': _next_id(),
                                'kind': 'video',
                                'title': v_title,
                                'title_tr': '',
                                'video_url': _url_relpath(mp4_path, course_dir),
                                'tracks': tracks,
                                'attachments': attachments if v_idx == 0 else [],
                            }
                        )
                elif it_type in ('Supplement', 'Quiz', 'Peer'):
                    if it_type == 'Quiz':
                        kind = 'quiz'
                    elif it_type == 'Peer':
                        kind = 'assignment'
                    else:
                        kind = 'reading'
                    cml_items = [
                        sub
                        for sub in (item.get('items') or [])
                        if sub.get('type') == 'CML'
                    ]
                    attachments = _collect_attachments(it_dir, course_dir)
                    for c_idx in range(len(cml_items)):
                        stem = '%02d@%s' % (c_idx + 1, it_slug)
                        primary, orig, tr_title = _find_html_pair(
                            it_dir, stem, target_lang
                        )
                        if not primary:
                            continue
                        c_title = (
                            it_name
                            if len(cml_items) == 1
                            else f'{it_name} ({c_idx + 1}/{len(cml_items)})'
                        )
                        items_out.append(
                            {
                                'id': _next_id(),
                                'kind': kind,
                                'title': c_title,
                                'title_tr': tr_title or '',
                                'html_url': _url_relpath(primary, course_dir),
                                'orig_html_url': (
                                    _url_relpath(orig, course_dir)
                                    if orig and orig != primary
                                    else ''
                                ),
                                'attachments': attachments if c_idx == 0 else [],
                            }
                        )

            if items_out:
                raw_lesson_title = lesson.get('name') or lesson['slug']
                if _is_placeholder_lesson_title(
                    raw_lesson_title,
                    module_title=module_title,
                    total_lessons=len(raw_lessons),
                ):
                    raw_lesson_title = ''
                lessons_out.append(
                    {
                        'title': raw_lesson_title,
                        'title_tr': '',
                        'items': items_out,
                    }
                )

        if lessons_out:
            modules_out.append(
                {
                    'title': module_title,
                    'title_tr': '',
                    'lessons': lessons_out,
                }
            )

    return {
        'slug': course.get('slug') or os.path.basename(course_dir),
        'title': course.get('name')
        or course.get('slug')
        or os.path.basename(course_dir),
        'title_tr': '',
        'target_lang': target_lang or '',
        'modules': modules_out,
    }


def _pretty_dirname(dirname):
    m = _PREFIX_RE.match(dirname)
    raw = m.group(2) if m else dirname
    return raw.replace('-', ' ').strip() or dirname


def build_course_manifest_from_dir(course_dir, target_lang=None):
    """Fallback manifest builder when .cache/crawl.pkl is not available."""
    course_dir = os.path.abspath(course_dir)
    item_seq = [0]

    def _next_id():
        item_seq[0] += 1
        return f'item-{item_seq[0]}'

    def _scan_item_dir(it_dir, fallback_name):
        items = []
        if not os.path.isdir(it_dir):
            return items
        entries = sorted(os.listdir(it_dir))
        attachments = _collect_attachments(it_dir, course_dir)

        mp4s = [f for f in entries if f.endswith('.mp4')]
        for idx, mp4 in enumerate(mp4s):
            prefix = mp4[:-4]
            mp4_path = os.path.join(it_dir, mp4)
            tracks = _collect_video_subtitles(it_dir, prefix, target_lang=target_lang)
            items.append(
                {
                    'id': _next_id(),
                    'kind': 'video',
                    'title': (
                        fallback_name
                        if len(mp4s) == 1
                        else f'{fallback_name} ({idx + 1}/{len(mp4s)})'
                    ),
                    'title_tr': '',
                    'video_url': _url_relpath(mp4_path, course_dir),
                    'tracks': tracks,
                    'attachments': attachments if idx == 0 else [],
                }
            )

        # Find unique HTML stems
        stems = []
        seen = set()
        for f in entries:
            if not f.endswith('.html'):
                continue
            m = _HTML_LANG_RE.match(f)
            stem = m.group(1) if m else f[:-5]
            if stem not in seen:
                seen.add(stem)
                stems.append(stem)

        for idx, stem in enumerate(stems):
            primary, orig, tr_title = _find_html_pair(it_dir, stem, target_lang)
            if not primary:
                continue
            _, orig_title = _read_html_title_pair(orig or primary)
            title = orig_title or fallback_name
            # Detect quiz or peer assignment heuristically from HTML class
            kind = 'reading'
            try:
                with open(
                    orig or primary, 'r', encoding='UTF-8', errors='replace'
                ) as f:
                    snippet = f.read(8192)
                    if 'quiz-options' in snippet:
                        kind = 'quiz'
                    elif 'peer-assignment' in snippet:
                        kind = 'assignment'
            except OSError:
                pass
            items.append(
                {
                    'id': _next_id(),
                    'kind': kind,
                    'title': title,
                    'title_tr': tr_title or '',
                    'html_url': _url_relpath(primary, course_dir),
                    'orig_html_url': (
                        _url_relpath(orig, course_dir)
                        if orig and orig != primary
                        else ''
                    ),
                    'attachments': attachments if (idx == 0 and not mp4s) else [],
                }
            )
        return items

    modules_out = []
    skip_dirs = {'.cache', 'resource', '__pycache__'}

    # References folder
    ref_dir = os.path.join(course_dir, 'references')
    if os.path.isdir(ref_dir):
        ref_items = _scan_item_dir(ref_dir, 'Reference')
        if ref_items:
            modules_out.append(
                {
                    'title': 'Course References',
                    'title_tr': '课程参考资料',
                    'lessons': [
                        {
                            'title': 'References',
                            'title_tr': '参考资料',
                            'items': ref_items,
                        }
                    ],
                }
            )

    for m_name in sorted(os.listdir(course_dir)):
        if m_name in skip_dirs or m_name == 'references':
            continue
        m_dir = os.path.join(course_dir, m_name)
        if not os.path.isdir(m_dir):
            continue
        lessons_out = []
        module_title = _pretty_dirname(m_name)
        lesson_dirs = [
            l_name
            for l_name in sorted(os.listdir(m_dir))
            if os.path.isdir(os.path.join(m_dir, l_name))
        ]
        for l_name in lesson_dirs:
            l_dir = os.path.join(m_dir, l_name)
            items_out = []
            for it_name in sorted(os.listdir(l_dir)):
                it_dir = os.path.join(l_dir, it_name)
                if not os.path.isdir(it_dir):
                    continue
                items_out.extend(_scan_item_dir(it_dir, _pretty_dirname(it_name)))
            if items_out:
                raw_lesson_title = _pretty_dirname(l_name)
                if _is_placeholder_lesson_title(
                    raw_lesson_title,
                    module_title=module_title,
                    total_lessons=len(lesson_dirs),
                ):
                    raw_lesson_title = ''
                lessons_out.append(
                    {
                        'title': raw_lesson_title,
                        'title_tr': '',
                        'items': items_out,
                    }
                )
        if lessons_out:
            modules_out.append(
                {
                    'title': module_title,
                    'title_tr': '',
                    'lessons': lessons_out,
                }
            )

    slug = os.path.basename(course_dir)
    return {
        'slug': slug,
        'title': _pretty_dirname(slug),
        'title_tr': '',
        'target_lang': target_lang or '',
        'modules': modules_out,
    }


def translate_manifest_titles(manifest, translator, target_lang, cache_path=None):
    """Translate untranslated course/module/lesson/item titles in one cached batch."""
    if translator is None or not target_lang:
        return manifest

    cached = {}
    if cache_path and os.path.isfile(cache_path):
        try:
            with open(cache_path, 'r', encoding='UTF-8') as ifs:
                data = json.load(ifs)
            if isinstance(data, dict):
                cached = data
        except (OSError, ValueError):
            cached = {}

    # Collect unique strings needing translation
    needed = []
    seen = set()

    def _collect(title, existing_tr):
        if not title or existing_tr:
            return
        if title in cached or title in seen:
            return
        seen.add(title)
        needed.append(title)

    _collect(manifest.get('title'), manifest.get('title_tr'))
    for mod in manifest.get('modules') or []:
        _collect(mod.get('title'), mod.get('title_tr'))
        for les in mod.get('lessons') or []:
            _collect(les.get('title'), les.get('title_tr'))
            for item in les.get('items') or []:
                _collect(item.get('title'), item.get('title_tr'))

    if needed:
        try:
            translated = translator.translate_batch(
                needed,
                target_lang=target_lang,
                context=manifest.get('title'),
                content_kind='course syllabus title',
            )
            for src, tr in zip(needed, translated):
                if tr and tr.strip():
                    cached[src] = tr.strip()
            if cache_path and os.path.isdir(os.path.dirname(cache_path)):
                tmp = cache_path + '.part'
                with open(tmp, 'w', encoding='UTF-8') as ofs:
                    json.dump(cached, ofs, ensure_ascii=False, indent=2)
                os.replace(tmp, cache_path)
        except Exception as e:
            logging.warning('failed to translate portal titles: %r', e)

    def _apply(obj):
        if not obj.get('title_tr') and obj.get('title') in cached:
            tr = cached[obj['title']]
            if tr != obj['title']:
                obj['title_tr'] = tr

    _apply(manifest)
    for mod in manifest.get('modules') or []:
        _apply(mod)
        for les in mod.get('lessons') or []:
            _apply(les)
            for item in les.get('items') or []:
                _apply(item)

    return manifest


_PORTAL_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>__PAGE_TITLE__</title>
  <style>
    :root {
      --bg: #f8fafc;
      --panel: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --primary: #2563eb;
      --primary-bg: #eff6ff;
      --done: #16a34a;
      --sidebar-w: 340px;
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      height: 100%;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", "Segoe UI", sans-serif;
      color: var(--text);
      background: var(--bg);
      overflow: hidden;
    }
    .app {
      display: flex;
      height: 100vh;
      width: 100vw;
    }
    .sidebar {
      width: var(--sidebar-w);
      min-width: 260px;
      max-width: 48vw;
      background: var(--panel);
      border-right: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      height: 100%;
      transition: margin-left 0.2s ease;
    }
    .sidebar.collapsed {
      margin-left: calc(-1 * var(--sidebar-w));
    }
    .sidebar-header {
      padding: 14px 16px 10px;
      border-bottom: 1px solid var(--border);
    }
    .course-title-tr {
      font-size: 16px;
      font-weight: 700;
      line-height: 1.35;
      margin: 0;
    }
    .course-title-orig {
      font-size: 12px;
      color: var(--muted);
      margin-top: 3px;
      line-height: 1.3;
    }
    .progress-wrap {
      margin-top: 10px;
    }
    .progress-text {
      display: flex;
      justify-content: space-between;
      font-size: 12px;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .progress-bar {
      height: 6px;
      background: #e2e8f0;
      border-radius: 999px;
      overflow: hidden;
    }
    .progress-fill {
      height: 100%;
      background: var(--done);
      width: 0%;
      transition: width 0.2s ease;
    }
    .controls {
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .search-input {
      width: 100%;
      padding: 7px 10px;
      border: 1px solid var(--border);
      border-radius: 6px;
      font-size: 13px;
      outline: none;
    }
    .search-input:focus {
      border-color: var(--primary);
    }
    .filters {
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
    }
    .filter-btn {
      border: 1px solid var(--border);
      background: var(--panel);
      color: var(--muted);
      border-radius: 999px;
      padding: 3px 9px;
      font-size: 12px;
      cursor: pointer;
    }
    .filter-btn.active {
      background: var(--primary);
      color: #fff;
      border-color: var(--primary);
    }
    .tree {
      flex: 1;
      overflow-y: auto;
      padding: 8px 8px 24px;
    }
    details.mod {
      margin-bottom: 6px;
    }
    details.mod > summary {
      cursor: pointer;
      list-style: none;
      padding: 8px 10px;
      border-radius: 6px;
      background: #f1f5f9;
      font-weight: 600;
      font-size: 13px;
      user-select: none;
    }
    details.mod > summary::-webkit-details-marker { display: none; }
    .mod-orig {
      display: block;
      font-weight: 400;
      font-size: 11px;
      color: var(--muted);
      margin-top: 2px;
    }
    .lesson {
      margin: 6px 0 6px 8px;
    }
    .lesson.lesson-flat {
      margin: 4px 0 4px 2px;
    }
    .lesson-title {
      font-size: 12px;
      font-weight: 600;
      color: #334155;
      padding: 4px 8px;
    }
    .lesson-orig {
      display: block;
      font-weight: 400;
      font-size: 11px;
      color: var(--muted);
    }
    .item-row {
      display: flex;
      align-items: flex-start;
      gap: 6px;
      padding: 7px 8px;
      margin: 2px 0;
      border-radius: 6px;
      cursor: pointer;
      border: 1px solid transparent;
    }
    .item-row:hover {
      background: #f8fafc;
    }
    .item-row.active {
      background: var(--primary-bg);
      border-color: #bfdbfe;
    }
    .item-check {
      margin-top: 3px;
      cursor: pointer;
      accent-color: var(--done);
      flex: 0 0 auto;
    }
    .item-icon {
      flex: 0 0 auto;
      font-size: 13px;
      line-height: 1.4;
    }
    .item-labels {
      flex: 1;
      min-width: 0;
    }
    .item-title-main {
      font-size: 13px;
      line-height: 1.35;
      word-break: break-word;
    }
    .item-row.done .item-title-main {
      color: var(--muted);
    }
    .item-title-sub {
      font-size: 11px;
      color: var(--muted);
      line-height: 1.3;
      margin-top: 1px;
      word-break: break-word;
    }

    .main {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      height: 100%;
      background: var(--panel);
    }
    .topbar {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 10px 14px;
      border-bottom: 1px solid var(--border);
      background: var(--panel);
      flex-wrap: wrap;
    }
    .btn {
      border: 1px solid var(--border);
      background: var(--panel);
      color: var(--text);
      border-radius: 6px;
      padding: 5px 10px;
      font-size: 13px;
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }
    .btn:hover { background: #f1f5f9; }
    .btn:disabled { opacity: 0.45; cursor: not-allowed; }
    .btn.done-active {
      background: #dcfce7;
      border-color: #86efac;
      color: #166534;
    }
    .topbar-title {
      flex: 1;
      min-width: 180px;
    }
    .topbar-title-main {
      font-size: 15px;
      font-weight: 600;
      line-height: 1.3;
    }
    .topbar-title-sub {
      font-size: 12px;
      color: var(--muted);
    }
    .attachments-bar {
      display: none;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      padding: 8px 14px;
      background: #f8fafc;
      border-bottom: 1px solid var(--border);
      font-size: 13px;
    }
    .attachments-bar.show { display: flex; }
    .viewer {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .reading-frame {
      flex: 1;
      width: 100%;
      height: 100%;
      border: none;
      background: #fff;
    }
    .video-pane {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      overflow-y: auto;
      padding: 16px 20px 28px;
      background: #f8fafc;
    }
    .video-box {
      max-width: 1000px;
      width: 100%;
      margin: 0 auto;
    }
    video#player {
      width: 100%;
      max-height: 62vh;
      background: #000;
      border-radius: 8px;
      outline: none;
    }
    video#player::cue {
      font-size: 0.95em;
      line-height: 1.4;
      background-color: rgba(0, 0, 0, 0.72);
      color: #fff;
    }
    .video-toolbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 10px;
      padding: 8px 12px;
      background: #fff;
      border: 1px solid var(--border);
      border-radius: 8px;
      font-size: 13px;
    }
    .speed-group, .sub-group {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .speed-btn.active {
      background: var(--primary);
      color: #fff;
      border-color: var(--primary);
    }
    .transcript-box {
      margin-top: 12px;
      background: #fff;
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
    }
    .transcript-header {
      padding: 8px 12px;
      background: #f1f5f9;
      font-size: 13px;
      font-weight: 600;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .transcript-actions {
      display: flex;
      align-items: center;
      gap: 6px;
      font-weight: 400;
    }
    .transcript-list {
      position: relative;
      max-height: 36vh;
      overflow-y: auto;
      padding: 6px;
    }
    .transcript-list.hidden {
      display: none;
    }
    .cue-row {
      display: flex;
      gap: 10px;
      padding: 6px 8px;
      border-radius: 6px;
      cursor: pointer;
      font-size: 13px;
      line-height: 1.45;
    }
    .cue-row:hover { background: #f1f5f9; }
    .cue-row.active-cue { background: var(--primary-bg); }
    .cue-time {
      flex: 0 0 58px;
      color: var(--primary);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      padding-top: 2px;
    }
    .cue-text {
      flex: 1;
      white-space: pre-line;
    }
    .empty-state {
      margin: auto;
      color: var(--muted);
      font-size: 14px;
      text-align: center;
      padding: 24px;
    }
    @media (max-width: 820px) {
      .sidebar {
        position: fixed;
        z-index: 200;
        height: 100vh;
        width: 85vw;
        max-width: 340px;
        box-shadow: 4px 0 20px rgba(0,0,0,0.15);
      }
      .sidebar.collapsed {
        margin-left: -90vw;
      }
    }
  </style>
</head>
<body>
  <div class="app">
    <aside id="sidebar" class="sidebar">
      <div class="sidebar-header">
        <h1 id="course-title-tr" class="course-title-tr"></h1>
        <div id="course-title-orig" class="course-title-orig"></div>
        <div class="progress-wrap">
          <div class="progress-text">
            <span>学习进度</span>
            <span id="progress-label">0 / 0</span>
          </div>
          <div class="progress-bar"><div id="progress-fill" class="progress-fill"></div></div>
        </div>
      </div>
      <div class="controls">
        <input id="search-input" class="search-input" type="search" placeholder="搜索章节 / 标题...">
        <div class="filters" id="filter-bar">
          <button type="button" class="filter-btn active" data-filter="all">全部</button>
          <button type="button" class="filter-btn" data-filter="video">🎬 视频</button>
          <button type="button" class="filter-btn" data-filter="reading">📖 阅读</button>
          <button type="button" class="filter-btn" data-filter="assignment">🛠️ 作业</button>
          <button type="button" class="filter-btn" data-filter="quiz">📝 测验</button>
          <button type="button" class="filter-btn" data-filter="todo">未学</button>
        </div>
      </div>
      <div id="tree" class="tree"></div>
    </aside>

    <main class="main">
      <div class="topbar">
        <button id="toggle-sidebar" class="btn" type="button" title="展开/收起目录">☰ 目录</button>
        <div class="topbar-title">
          <div id="cur-title-main" class="topbar-title-main"></div>
          <div id="cur-title-sub" class="topbar-title-sub"></div>
        </div>
        <button id="btn-done" class="btn" type="button">✓ 标记已学</button>
        <button id="btn-prev" class="btn" type="button">← 上一节</button>
        <button id="btn-next" class="btn" type="button">下一节 →</button>
        <a id="btn-orig-html" class="btn" target="_blank" style="display:none;">原文页</a>
        <a id="btn-open-new" class="btn" target="_blank" style="display:none;">新标签打开 ↗</a>
      </div>
      <div id="attachments-bar" class="attachments-bar"></div>
      <div id="viewer" class="viewer">
        <div class="empty-state">请从左侧选择一个课程内容开始学习。</div>
      </div>
    </main>
  </div>

  <script id="course-data" type="application/json">__COURSE_JSON__</script>
  <script>
    (function () {
      var data = JSON.parse(document.getElementById('course-data').textContent);
      var storageKey = 'dl_coursera_state::' + (data.slug || 'course');

      function loadState() {
        try {
          return JSON.parse(localStorage.getItem(storageKey) || '{}') || {};
        } catch (e) {
          return {};
        }
      }
      function saveState(st) {
        try {
          localStorage.setItem(storageKey, JSON.stringify(st));
        } catch (e) {}
      }

      var state = loadState();
      if (!state.done) state.done = {};

      var flatItems = [];
      (data.modules || []).forEach(function (mod) {
        (mod.lessons || []).forEach(function (les) {
          (les.items || []).forEach(function (item) {
            flatItems.push(item);
          });
        });
      });

      var itemById = {};
      flatItems.forEach(function (it, idx) {
        it._idx = idx;
        itemById[it.id] = it;
      });

      var currentId = null;
      var currentFilter = 'all';
      var currentQuery = '';
      var activeBlobUrls = [];
      var currentCues = [];

      function revokeBlobs() {
        activeBlobUrls.forEach(function (u) {
          try { URL.revokeObjectURL(u); } catch (e) {}
        });
        activeBlobUrls = [];
      }

      function kindIcon(kind) {
        if (kind === 'video') return '🎬';
        if (kind === 'assignment') return '🛠️';
        if (kind === 'quiz') return '📝';
        return '📖';
      }

      function displayTitle(obj) {
        if (obj.title_tr && obj.title_tr !== obj.title) {
          return { main: obj.title_tr, sub: obj.title };
        }
        return { main: obj.title || '', sub: '' };
      }

      // Render course header
      var cTitle = displayTitle(data);
      document.getElementById('course-title-tr').textContent = cTitle.main;
      document.getElementById('course-title-orig').textContent = cTitle.sub;

      function updateProgress() {
        var total = flatItems.length;
        var doneCount = 0;
        flatItems.forEach(function (it) {
          if (state.done[it.id]) doneCount++;
        });
        var pct = total ? Math.round((doneCount / total) * 100) : 0;
        document.getElementById('progress-label').textContent = doneCount + ' / ' + total + ' (' + pct + '%)';
        document.getElementById('progress-fill').style.width = pct + '%';
      }

      function matchesFilter(item) {
        if (currentFilter === 'todo' && state.done[item.id]) return false;
        if (currentFilter !== 'all' && currentFilter !== 'todo' && item.kind !== currentFilter) return false;
        if (currentQuery) {
          var hay = ((item.title || '') + ' ' + (item.title_tr || '')).toLowerCase();
          if (hay.indexOf(currentQuery) === -1) return false;
        }
        return true;
      }

      function renderTree() {
        var tree = document.getElementById('tree');
        tree.innerHTML = '';
        (data.modules || []).forEach(function (mod) {
          var modDet = document.createElement('details');
          modDet.className = 'mod';
          modDet.open = true;

          var modVisible = 0;
          var summary = document.createElement('summary');
          var mt = displayTitle(mod);
          summary.textContent = mt.main;
          if (mt.sub) {
            var spanOrig = document.createElement('span');
            spanOrig.className = 'mod-orig';
            spanOrig.textContent = mt.sub;
            summary.appendChild(spanOrig);
          }
          modDet.appendChild(summary);

          (mod.lessons || []).forEach(function (les) {
            var lesVisibleItems = (les.items || []).filter(matchesFilter);
            if (!lesVisibleItems.length) return;
            modVisible += lesVisibleItems.length;

            var lesDiv = document.createElement('div');
            var lt = displayTitle(les);
            var hasLessonTitle = !!(lt.main && lt.main.trim());
            lesDiv.className = hasLessonTitle ? 'lesson' : 'lesson lesson-flat';
            if (hasLessonTitle) {
              var lesTitle = document.createElement('div');
              lesTitle.className = 'lesson-title';
              lesTitle.textContent = lt.main;
              if (lt.sub) {
                var lOrig = document.createElement('span');
                lOrig.className = 'lesson-orig';
                lOrig.textContent = lt.sub;
                lesTitle.appendChild(lOrig);
              }
              lesDiv.appendChild(lesTitle);
            }

            lesVisibleItems.forEach(function (item) {
              var row = document.createElement('div');
              row.className = 'item-row' + (item.id === currentId ? ' active' : '') + (state.done[item.id] ? ' done' : '');
              row.setAttribute('data-id', item.id);

              var chk = document.createElement('input');
              chk.type = 'checkbox';
              chk.className = 'item-check';
              chk.checked = !!state.done[item.id];
              chk.addEventListener('click', function (ev) {
                ev.stopPropagation();
                state.done[item.id] = chk.checked;
                saveState(state);
                updateProgress();
                updateTopbarDone();
                row.classList.toggle('done', chk.checked);
                if (currentFilter === 'todo') renderTree();
              });

              var icon = document.createElement('span');
              icon.className = 'item-icon';
              icon.textContent = kindIcon(item.kind);

              var labels = document.createElement('div');
              labels.className = 'item-labels';
              var itT = displayTitle(item);
              var mainSpan = document.createElement('div');
              mainSpan.className = 'item-title-main';
              mainSpan.textContent = itT.main;
              labels.appendChild(mainSpan);
              if (itT.sub) {
                var subSpan = document.createElement('div');
                subSpan.className = 'item-title-sub';
                subSpan.textContent = itT.sub;
                labels.appendChild(subSpan);
              }

              row.appendChild(chk);
              row.appendChild(icon);
              row.appendChild(labels);
              row.addEventListener('click', function () {
                selectItem(item.id);
              });
              lesDiv.appendChild(row);
            });

            modDet.appendChild(lesDiv);
          });

          if (modVisible > 0) {
            tree.appendChild(modDet);
          }
        });
      }

      function parseVttCues(vttText) {
        var blocks = (vttText || '').replace(/\r\n/g, '\n').split(/\n\s*\n/);
        var cues = [];
        blocks.forEach(function (blk) {
          var lines = blk.trim().split('\n');
          for (var i = 0; i < lines.length; i++) {
            var m = lines[i].match(/^(\d{1,2}):(\d{2}):(\d{2})[\.,](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[\.,](\d{3})/);
            if (m) {
              var start = (+m[1]) * 3600 + (+m[2]) * 60 + (+m[3]) + (+m[4]) / 1000;
              var end = (+m[5]) * 3600 + (+m[6]) * 60 + (+m[7]) + (+m[8]) / 1000;
              var text = lines.slice(i + 1).join('\n').trim();
              if (text) cues.push({ start: start, end: end, text: text });
              break;
            }
          }
        });
        return cues;
      }

      function fmtTime(sec) {
        sec = Math.max(0, Math.floor(sec));
        var h = Math.floor(sec / 3600);
        var m = Math.floor((sec % 3600) / 60);
        var s = sec % 60;
        var mm = (m < 10 ? '0' : '') + m;
        var ss = (s < 10 ? '0' : '') + s;
        return h > 0 ? (h + ':' + mm + ':' + ss) : (mm + ':' + ss);
      }

      function updateTopbarDone() {
        var btn = document.getElementById('btn-done');
        var isDone = currentId && !!state.done[currentId];
        btn.classList.toggle('done-active', isDone);
        btn.textContent = isDone ? '✓ 已学完' : '✓ 标记已学';
      }

      function renderAttachments(item) {
        var bar = document.getElementById('attachments-bar');
        bar.innerHTML = '';
        var atts = item.attachments || [];
        if (!atts.length) {
          bar.classList.remove('show');
          return;
        }
        bar.classList.add('show');
        var label = document.createElement('span');
        label.style.color = '#64748b';
        label.textContent = '📎 附件：';
        bar.appendChild(label);

        atts.forEach(function (att) {
          var a = document.createElement('a');
          a.className = 'btn';
          a.href = att.url;
          a.target = '_blank';
          a.textContent = (att.is_pdf ? '📄 ' : '📎 ') + att.name;
          bar.appendChild(a);

          if (att.is_pdf) {
            var pv = document.createElement('button');
            pv.type = 'button';
            pv.className = 'btn';
            pv.textContent = '页内预览 PDF';
            pv.addEventListener('click', function () {
              var viewer = document.getElementById('viewer');
              revokeBlobs();
              viewer.innerHTML = '';
              var iframe = document.createElement('iframe');
              iframe.className = 'reading-frame';
              iframe.src = att.url;
              viewer.appendChild(iframe);
            });
            bar.appendChild(pv);
          }
        });
      }

      function renderTranscript(vttText, videoEl, listEl) {
        listEl.innerHTML = '';
        currentCues = parseVttCues(vttText);
        if (!currentCues.length) {
          listEl.innerHTML = '<div style="padding:10px;color:#64748b;font-size:13px;">无可用字幕</div>';
          return;
        }
        currentCues.forEach(function (cue, idx) {
          var row = document.createElement('div');
          row.className = 'cue-row';
          row.setAttribute('data-cue-idx', idx);
          var t = document.createElement('span');
          t.className = 'cue-time';
          t.textContent = fmtTime(cue.start);
          var tx = document.createElement('span');
          tx.className = 'cue-text';
          tx.textContent = cue.text;
          row.appendChild(t);
          row.appendChild(tx);
          row.addEventListener('click', function () {
            videoEl.currentTime = cue.start;
            videoEl.play().catch(function () {});
          });
          listEl.appendChild(row);
        });
      }

      function selectItem(id) {
        var item = itemById[id];
        if (!item) return;
        currentId = id;
        state.lastId = id;
        saveState(state);

        var t = displayTitle(item);
        document.getElementById('cur-title-main').textContent = kindIcon(item.kind) + ' ' + t.main;
        document.getElementById('cur-title-sub').textContent = t.sub;
        document.getElementById('btn-prev').disabled = item._idx <= 0;
        document.getElementById('btn-next').disabled = item._idx >= flatItems.length - 1;
        updateTopbarDone();

        var origLink = document.getElementById('btn-orig-html');
        var newLink = document.getElementById('btn-open-new');
        if (item.kind === 'video') {
          origLink.style.display = 'none';
          newLink.style.display = 'inline-flex';
          newLink.href = item.video_url;
        } else {
          newLink.style.display = 'inline-flex';
          newLink.href = item.html_url;
          if (item.orig_html_url) {
            origLink.style.display = 'inline-flex';
            origLink.href = item.orig_html_url;
          } else {
            origLink.style.display = 'none';
          }
        }

        renderAttachments(item);
        revokeBlobs();

        var viewer = document.getElementById('viewer');
        viewer.innerHTML = '';

        if (item.kind === 'video') {
          var pane = document.createElement('div');
          pane.className = 'video-pane';
          var box = document.createElement('div');
          box.className = 'video-box';

          var video = document.createElement('video');
          video.id = 'player';
          video.controls = true;
          video.playsInline = true;
          video.src = item.video_url;

          var tracks = item.tracks || [];
          tracks.forEach(function (tr) {
            var blob = new Blob([tr.vtt], { type: 'text/vtt;charset=utf-8' });
            var blobUrl = URL.createObjectURL(blob);
            activeBlobUrls.push(blobUrl);
            var trackEl = document.createElement('track');
            trackEl.kind = 'subtitles';
            trackEl.label = tr.label;
            trackEl.srclang = tr.lang;
            trackEl.src = blobUrl;
            if (tr.default) trackEl.default = true;
            video.appendChild(trackEl);
          });

          box.appendChild(video);

          var toolbar = document.createElement('div');
          toolbar.className = 'video-toolbar';

          var speedGroup = document.createElement('div');
          speedGroup.className = 'speed-group';
          var spLabel = document.createElement('span');
          spLabel.textContent = '倍速：';
          speedGroup.appendChild(spLabel);
          [0.75, 1, 1.25, 1.5, 2].forEach(function (rate) {
            var b = document.createElement('button');
            b.type = 'button';
            b.className = 'btn speed-btn' + (rate === 1 ? ' active' : '');
            b.textContent = rate + 'x';
            b.addEventListener('click', function () {
              video.playbackRate = rate;
              speedGroup.querySelectorAll('.speed-btn').forEach(function (x) {
                x.classList.toggle('active', x === b);
              });
            });
            speedGroup.appendChild(b);
          });
          toolbar.appendChild(speedGroup);

          var subGroup = document.createElement('div');
          subGroup.className = 'sub-group';
          var transcriptList = document.createElement('div');
          transcriptList.className = 'transcript-list';

          if (tracks.length) {
            var subLabel = document.createElement('span');
            subLabel.textContent = '字幕：';
            subGroup.appendChild(subLabel);
            var sel = document.createElement('select');
            sel.className = 'btn';
            tracks.forEach(function (tr, i) {
              var opt = document.createElement('option');
              opt.value = String(i);
              opt.textContent = tr.label;
              if (tr.default) opt.selected = true;
              sel.appendChild(opt);
            });
            var offOpt = document.createElement('option');
            offOpt.value = '-1';
            offOpt.textContent = '关闭字幕';
            sel.appendChild(offOpt);

            function applyTrackChoice(idxVal) {
              var tt = video.textTracks;
              for (var k = 0; k < tt.length; k++) {
                tt[k].mode = (k === idxVal) ? 'showing' : 'disabled';
              }
              if (idxVal >= 0 && tracks[idxVal]) {
                renderTranscript(tracks[idxVal].vtt, video, transcriptList);
              }
            }
            sel.addEventListener('change', function () {
              applyTrackChoice(parseInt(sel.value, 10));
            });
            video.addEventListener('loadedmetadata', function () {
              applyTrackChoice(parseInt(sel.value, 10));
            });
            subGroup.appendChild(sel);
            renderTranscript(tracks[0].vtt, video, transcriptList);
          }
          toolbar.appendChild(subGroup);
          box.appendChild(toolbar);

          if (tracks.length) {
            var tBox = document.createElement('div');
            tBox.className = 'transcript-box';
            var tHead = document.createElement('div');
            tHead.className = 'transcript-header';
            var tTitle = document.createElement('span');
            tTitle.textContent = '字幕全文（点击任意一句跳转视频）';
            tHead.appendChild(tTitle);

            var tActions = document.createElement('div');
            tActions.className = 'transcript-actions';

            var autoFollow = true;
            var hoveringTranscript = false;
            var btnFollow = document.createElement('button');
            btnFollow.type = 'button';
            btnFollow.className = 'btn speed-btn active';
            btnFollow.textContent = '字幕区跟随';
            btnFollow.title = '仅在字幕框内部滚动跟随，不会滚动视频画面';
            btnFollow.addEventListener('click', function () {
              autoFollow = !autoFollow;
              btnFollow.classList.toggle('active', autoFollow);
            });
            tActions.appendChild(btnFollow);

            var btnToggleTrans = document.createElement('button');
            btnToggleTrans.type = 'button';
            btnToggleTrans.className = 'btn';
            btnToggleTrans.textContent = '收起';
            btnToggleTrans.addEventListener('click', function () {
              var hidden = transcriptList.classList.toggle('hidden');
              btnToggleTrans.textContent = hidden ? '展开' : '收起';
            });
            tActions.appendChild(btnToggleTrans);

            tHead.appendChild(tActions);
            tBox.appendChild(tHead);
            tBox.appendChild(transcriptList);
            box.appendChild(tBox);

            transcriptList.addEventListener('mouseenter', function () {
              hoveringTranscript = true;
            });
            transcriptList.addEventListener('mouseleave', function () {
              hoveringTranscript = false;
            });

            var lastCueIdx = -1;
            video.addEventListener('timeupdate', function () {
              var now = video.currentTime;
              var found = -1;
              for (var c = 0; c < currentCues.length; c++) {
                if (now >= currentCues[c].start && now <= currentCues[c].end) {
                  found = c;
                  break;
                }
              }
              if (found !== lastCueIdx) {
                lastCueIdx = found;
                var rows = transcriptList.querySelectorAll('.cue-row');
                rows.forEach(function (r, idx) {
                  r.classList.toggle('active-cue', idx === found);
                });
                if (
                  found >= 0 &&
                  rows[found] &&
                  autoFollow &&
                  !hoveringTranscript &&
                  !transcriptList.classList.contains('hidden')
                ) {
                  // Scroll ONLY inside transcriptList; never call scrollIntoView()
                  // which would also scroll the outer .video-pane and push the video off-screen.
                  var listRect = transcriptList.getBoundingClientRect();
                  var rowRect = rows[found].getBoundingClientRect();
                  var targetTop =
                    transcriptList.scrollTop +
                    (rowRect.top - listRect.top) -
                    (listRect.height - rowRect.height) / 2;
                  transcriptList.scrollTo({
                    top: Math.max(0, targetTop),
                    behavior: 'smooth',
                  });
                }
              }
            });
          }

          pane.appendChild(box);
          viewer.appendChild(pane);
        } else {
          var iframe = document.createElement('iframe');
          iframe.className = 'reading-frame';
          iframe.src = item.html_url;
          viewer.appendChild(iframe);
        }

        // Update active highlight in sidebar
        document.querySelectorAll('.item-row').forEach(function (r) {
          r.classList.toggle('active', r.getAttribute('data-id') === id);
        });
      }

      document.getElementById('toggle-sidebar').addEventListener('click', function () {
        document.getElementById('sidebar').classList.toggle('collapsed');
      });
      document.getElementById('btn-done').addEventListener('click', function () {
        if (!currentId) return;
        state.done[currentId] = !state.done[currentId];
        saveState(state);
        updateProgress();
        updateTopbarDone();
        renderTree();
      });
      document.getElementById('btn-prev').addEventListener('click', function () {
        if (!currentId) return;
        var idx = itemById[currentId]._idx;
        if (idx > 0) selectItem(flatItems[idx - 1].id);
      });
      document.getElementById('btn-next').addEventListener('click', function () {
        if (!currentId) return;
        var idx = itemById[currentId]._idx;
        if (idx < flatItems.length - 1) selectItem(flatItems[idx + 1].id);
      });
      document.getElementById('search-input').addEventListener('input', function (e) {
        currentQuery = (e.target.value || '').trim().toLowerCase();
        renderTree();
      });
      document.getElementById('filter-bar').addEventListener('click', function (e) {
        if (!e.target.matches('button[data-filter]')) return;
        currentFilter = e.target.getAttribute('data-filter');
        document.querySelectorAll('#filter-bar button').forEach(function (b) {
          b.classList.toggle('active', b === e.target);
        });
        renderTree();
      });

      updateProgress();
      renderTree();
      if (state.lastId && itemById[state.lastId]) {
        selectItem(state.lastId);
      } else if (flatItems.length) {
        selectItem(flatItems[0].id);
      }
    })();
  </script>
</body>
</html>
"""


def _safe_json_for_script_tag(obj):
    raw = json.dumps(obj, ensure_ascii=False)
    return raw.replace('</', '<\\/')


def render_course_portal_html(manifest):
    page_title = (
        f'{manifest["title_tr"]} | {manifest["title"]}'
        if manifest.get('title_tr') and manifest['title_tr'] != manifest.get('title')
        else manifest.get('title', 'Course')
    )
    import html as html_lib

    html_out = _PORTAL_HTML_TEMPLATE.replace(
        '__PAGE_TITLE__', html_lib.escape(page_title)
    )
    html_out = html_out.replace('__COURSE_JSON__', _safe_json_for_script_tag(manifest))
    return html_out


def write_course_portal(
    course_dir,
    *,
    course=None,
    translator=None,
    target_lang=None,
    title_cache_path=None,
):
    """Build and write <course_dir>/index.html atomically."""
    course_dir = os.path.abspath(course_dir)
    if course is not None:
        manifest = build_course_manifest_from_soc(
            course, course_dir, target_lang=target_lang
        )
    else:
        manifest = build_course_manifest_from_dir(course_dir, target_lang=target_lang)

    if translator is not None and target_lang:
        cache_path = title_cache_path
        if cache_path is None:
            cache_dir = os.path.join(course_dir, '.cache')
            if os.path.isdir(cache_dir):
                cache_path = os.path.join(cache_dir, f'titles.{target_lang}.json')
        translate_manifest_titles(
            manifest, translator, target_lang, cache_path=cache_path
        )

    out_path = os.path.join(course_dir, 'index.html')
    tmp = out_path + '.part'
    with open(tmp, 'w', encoding='UTF-8') as ofs:
        ofs.write(render_course_portal_html(manifest))
    os.replace(tmp, out_path)
    logging.info('generated course portal: %s', out_path)
    return out_path, manifest


def write_spec_portal(spec_dir, *, spec_title, spec_title_tr, courses_info):
    """Write a clean Specialization index.html linking to each course portal."""
    import html as html_lib

    cards = []
    for idx, info in enumerate(courses_info, start=1):
        t_main = html_lib.escape(info.get('title_tr') or info.get('title') or '')
        t_sub = (
            html_lib.escape(info['title'])
            if info.get('title_tr') and info['title_tr'] != info.get('title')
            else ''
        )
        href = html_lib.escape(info['href'])
        sub_html = f'<div class="sub">{t_sub}</div>' if t_sub else ''
        cards.append(
            f'<a class="card" href="{href}">'
            f'<div class="num">Course {idx:02d}</div>'
            f'<div class="title">{t_main}</div>'
            f'{sub_html}'
            f'</a>'
        )

    main_title = html_lib.escape(spec_title_tr or spec_title)
    sub_title = (
        f'<p class="spec-sub">{html_lib.escape(spec_title)}</p>'
        if spec_title_tr and spec_title_tr != spec_title
        else ''
    )
    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{main_title}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; background:#f8fafc; color:#0f172a; margin:0; padding:32px 20px; }}
    .wrap {{ max-width: 860px; margin: 0 auto; }}
    h1 {{ margin: 0 0 6px; font-size: 24px; }}
    .spec-sub {{ margin: 0 0 24px; color: #64748b; font-size: 14px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 16px; margin-top: 20px; }}
    .card {{ display:block; text-decoration:none; color:inherit; background:#fff; border:1px solid #e2e8f0; border-radius:10px; padding:18px; transition:border-color .15s, transform .15s; }}
    .card:hover {{ border-color:#2563eb; transform:translateY(-2px); }}
    .num {{ font-size:12px; color:#2563eb; font-weight:600; margin-bottom:6px; }}
    .title {{ font-size:16px; font-weight:600; line-height:1.4; }}
    .sub {{ font-size:12px; color:#64748b; margin-top:6px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>{main_title}</h1>
    {sub_title}
    <div class="grid">{''.join(cards)}</div>
  </div>
</body>
</html>
"""
    out_path = os.path.join(os.path.abspath(spec_dir), 'index.html')
    tmp = out_path + '.part'
    with open(tmp, 'w', encoding='UTF-8') as ofs:
        ofs.write(html_doc)
    os.replace(tmp, out_path)
    logging.info('generated specialization portal: %s', out_path)
    return out_path


def generate_portals(
    outdir,
    *,
    soc=None,
    target_dir=None,
    translator=None,
    target_lang=None,
):
    """Generate offline index.html portal(s) for a Course, Spec, or local directory."""
    generated = []
    if soc is not None:
        if soc['type'] == 'Course':
            course_dir = os.path.join(outdir, soc['slug'])
            out_path, _ = write_course_portal(
                course_dir,
                course=soc,
                translator=translator,
                target_lang=target_lang,
            )
            generated.append(out_path)
        elif soc['type'] == 'Spec':
            spec_dir = os.path.join(outdir, soc['slug'])
            spec_cache_dir = os.path.join(spec_dir, '.cache')
            courses_info = []
            for idx, course in enumerate(soc.get('courses') or []):
                sub_name = '%02d@%s' % (idx + 1, course['slug'])
                course_dir = os.path.join(spec_dir, sub_name)
                title_cache_path = (
                    os.path.join(
                        spec_cache_dir, f'titles.{course["slug"]}.{target_lang}.json'
                    )
                    if target_lang and os.path.isdir(spec_cache_dir)
                    else None
                )
                out_path, manifest = write_course_portal(
                    course_dir,
                    course=course,
                    translator=translator,
                    target_lang=target_lang,
                    title_cache_path=title_cache_path,
                )
                generated.append(out_path)
                courses_info.append(
                    {
                        'title': manifest['title'],
                        'title_tr': manifest['title_tr'],
                        'href': quote(f'{sub_name}/index.html', safe='/'),
                    }
                )
            spec_title = soc.get('name') or soc['slug']
            spec_title_tr = ''
            if translator is not None and target_lang:
                try:
                    res = translator.translate_batch(
                        [spec_title],
                        target_lang=target_lang,
                        content_kind='specialization title',
                    )
                    if res and res[0] and res[0].strip() != spec_title:
                        spec_title_tr = res[0].strip()
                except Exception as e:
                    logging.warning('failed to translate spec title: %r', e)
            spec_index = write_spec_portal(
                spec_dir,
                spec_title=spec_title,
                spec_title_tr=spec_title_tr,
                courses_info=courses_info,
            )
            generated.append(spec_index)
        return generated

    # Directory-only mode (no soc passed in)
    if target_dir:
        target_dir = os.path.abspath(target_dir)
        # Try loading cached crawl.pkl if present inside target_dir/.cache
        pkl_path = os.path.join(target_dir, '.cache', 'crawl.pkl')
        if os.path.isfile(pkl_path):
            import pickle

            try:
                with open(pkl_path, 'rb') as ifs:
                    cached_soc = pickle.load(ifs)
                parent_dir = os.path.dirname(target_dir)
                if cached_soc.get('slug') == os.path.basename(target_dir):
                    return generate_portals(
                        parent_dir,
                        soc=cached_soc,
                        translator=translator,
                        target_lang=target_lang,
                    )
            except Exception as e:
                logging.warning('failed to load cached crawl.pkl for portal: %r', e)

        out_path, _ = write_course_portal(
            target_dir,
            course=None,
            translator=translator,
            target_lang=target_lang,
        )
        generated.append(out_path)
    return generated
